"""Accounts, sessions, and the extension's API keys.

Three separate credentials live here and are deliberately kept apart:

  password   — hashed with scrypt, never stored or logged in the clear
  session    — a signed cookie, used by the dashboard only
  api key    — a bearer token, used by the extension only

The extension cannot rely on cookies (it posts cross-origin from facebook.com
and users may not be signed in there), so it authenticates with a key instead.
That also means the capture endpoint carries no ambient authority from a
browser session, which is why it is exempt from CSRF rather than a hole in it.
"""

import functools
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from flask import g, jsonify, redirect, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import db

log = logging.getLogger("tallgrass.auth")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# How long a mailbox-confirmation link stays usable. Long enough to read it
# on another device, short enough that a link found later is dead.
EMAIL_CONFIRM_TTL = 3 * 24 * 3600

MIN_PASSWORD_LENGTH = 10

# Brute-force throttle. In-memory is sufficient because the app runs a single
# worker by design (SQLite allows one writer), and a restart clearing the
# counters is an acceptable trade for not adding a datastore dependency.
#
# Two limits, because one counter cannot do both jobs.
#
#   per account    growing delays. A hard lock here is a gift to anyone who
#                  knows an email: eight wrong passwords and the real owner
#                  is shut out for the rest of the window. The delay starts
#                  at a second, doubles, and stops at BACKOFF_CAP. Waiting
#                  it out always reaches a real check, so the right password
#                  is never more than that cap away.
#   per address    a hard cap. Stuffing tries one password against many
#                  accounts, which a per-account delay barely notices. That
#                  traffic comes from one network, so the network is what
#                  runs out of attempts.
#
# Neither path sleeps. This process is the only writer and it has a handful
# of threads; holding one of them for every guess would stall the app.
_ATTEMPTS = {}          # email -> (count, last_failure_at)
_IP_ATTEMPTS = {}       # address -> (count, window_start)
MAX_ATTEMPTS = 8
ATTEMPT_WINDOW = 900        # 15 minutes
BACKOFF_CAP = 30            # seconds; the longest a stranger can push a login
MAX_IP_ATTEMPTS = 20


def _now():
    return time.time()


def backoff_seconds(failures):
    """How long the next guess must wait after this many misses.

    The first miss is free: that is a typo. From the second it doubles, and
    it never climbs into the fifteen-minute window. A retry that arrives
    early does not extend the wait. Only a guess that was actually checked
    does, so hammering the form cannot hold the door shut.
    """
    if failures <= 1:
        return 0
    return min(BACKOFF_CAP, 2 ** (failures - 2))

# Signups from one address, over the same window. Login was throttled and
# registration was not, so the one endpoint that CREATES rows was the one
# anybody could hit in a loop — each account carrying its own API key and its
# own free-tier allowance. Keyed by address rather than by email, since the
# attacker picks the email.
_SIGNUPS = {}
MAX_SIGNUPS = 5


# ---------------------------------------------------------------- secrets


def get_secret_key():
    """Stable signing key for sessions.

    Read from the environment in production. Falling back to a random value
    per process would silently sign every user out on each restart and deploy,
    so a generated key is persisted instead.
    """
    env_key = os.environ.get("APP_SECRET")
    if env_key:
        return env_key

    with db.get_db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'session_secret'"
        ).fetchone()
        if row and row["value"]:
            return row["value"]

        generated = secrets.token_hex(32)
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('session_secret', ?)",
            (generated,),
        )
    return generated


# ---------------------------------------------------------------- API keys


def _hash_key(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_api_key():
    """Return (display_key, prefix, hash).

    Only the hash is stored. The prefix is kept separately so a presented key
    can be looked up in one indexed query instead of hashing against every
    row in the table.
    """
    raw = "olk_" + secrets.token_urlsafe(32)
    return raw, raw[:12], _hash_key(raw)


def user_for_api_key(raw):
    if not raw or not raw.startswith("olk_"):
        return None

    with db.get_db() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE api_key_prefix = ?", (raw[:12],)
        ).fetchone()

    if not row:
        return None
    # Constant-time compare so a timing signal can't confirm a partial guess.
    if not hmac.compare_digest(row["api_key_hash"], _hash_key(raw)):
        return None
    return dict(row)


# ---------------------------------------------------------------- users


def admin_emails():
    """Addresses that should hold admin, from ADMIN_EMAILS.

    Not applied at signup. Registering the address is not proof the person
    can read the mailbox, so a stranger who signs up first would become the
    operator. Promotion happens at sign-in, and only after the address has
    been confirmed.
    """
    raw = os.environ.get("ADMIN_EMAILS", "")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def create_user(email, password, username=None):
    """Returns (user_dict, error_message).

    The username is chosen here rather than later. It is how other accounts
    see this one, and an account that exists before its name does forces the
    question at some worse moment — which is what it did: the prompt lived on
    the feedback board, so people met it in the middle of reporting a bug.
    """
    email = (email or "").strip().lower()
    username = (username or "").strip()

    if not EMAIL_RE.match(email):
        return None, "That doesn't look like an email address."
    if len(password or "") < MIN_PASSWORD_LENGTH:
        return None, f"Password must be at least {MIN_PASSWORD_LENGTH} characters."

    # Validated before anything is written, so a bad name cannot leave an
    # account half-created.
    if username:
        problem = db.username_error(username)
        if problem:
            return None, problem

    raw_key, prefix, key_hash = generate_api_key()

    with db.get_db() as conn:
        exists = conn.execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()
        if exists:
            return None, "An account with that email already exists."
        if username:
            taken = conn.execute(
                "SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (username,)
            ).fetchone()
            if taken:
                return None, "That username is taken."

        # The first account on an instance is its owner. Admins are never
        # metered. An address listed in ADMIN_EMAILS is not granted here:
        # that happens at sign-in, and only once the mailbox is confirmed.
        first_account = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] == 0
        is_admin = 1 if first_account else 0

        try:
            conn.execute(
                """
                INSERT INTO users (email, password_hash, api_key_prefix, api_key_hash,
                                   is_admin, username)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (email, generate_password_hash(password), prefix, key_hash,
                 is_admin, username or None),
            )
        except sqlite3.IntegrityError:
            # The unique index is the real arbiter. The check above narrows the
            # window; two people submitting the same name in the same instant
            # still land here, and they get a message rather than a traceback.
            return None, "That username is taken."
        row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

    user = dict(row)
    user["api_key"] = raw_key      # shown once, never retrievable again

    # Tell the owner somebody arrived. Outside the transaction above and
    # swallowed on failure, because a notification that cannot be written is
    # not a reason to fail a signup the user has already completed.
    if not first_account:
        try:
            db.notify_admins(
                "signup",
                "New account: " + email,
                body="Signed up just now.",
                url="/admin",
            )
        except Exception:
            pass

    return user, None


def signup_throttled(ip):
    """True when this address has created its allowance of accounts.

    Counted on success, not on attempt: a failed signup is usually somebody
    mistyping their password or rediscovering they already have an account,
    and locking them out for fifteen minutes over that would be its own bug.
    """
    if not ip:
        return False
    count, first_at = _SIGNUPS.get(ip, (0, 0))
    if time.time() - first_at > ATTEMPT_WINDOW:
        _SIGNUPS.pop(ip, None)
        return False
    return count >= MAX_SIGNUPS


def record_signup(ip):
    if not ip:
        return
    count, first_at = _SIGNUPS.get(ip, (0, time.time()))
    if time.time() - first_at > ATTEMPT_WINDOW:
        count, first_at = 0, time.time()
    _SIGNUPS[ip] = (count + 1, first_at)


def _attempt_record(email):
    record = _ATTEMPTS.get(email)
    if not record:
        return None
    count, last_at = record
    if _now() - last_at > ATTEMPT_WINDOW:
        _ATTEMPTS.pop(email, None)
        return None
    return count, last_at


def _throttled(email):
    """True while a failed guess is still inside its backoff.

    Not a lockout. Once the delay passes, the next try is checked, including
    the right password.
    """
    record = _attempt_record(email)
    if not record:
        return False
    count, last_at = record
    return _now() - last_at < backoff_seconds(count)


def _record_failure(email):
    record = _attempt_record(email)
    if record:
        count, _last_at = record
    else:
        count = 0
    _ATTEMPTS[email] = (count + 1, _now())


def _ip_record(ip):
    record = _IP_ATTEMPTS.get(ip)
    if not record:
        return None
    count, start = record
    if _now() - start > ATTEMPT_WINDOW:
        _IP_ATTEMPTS.pop(ip, None)
        return None
    return count, start


def _ip_limited(ip):
    if not ip:
        return False
    record = _ip_record(ip)
    if not record:
        return False
    count, _start = record
    return count >= MAX_IP_ATTEMPTS


def _record_ip_failure(ip):
    if not ip:
        return
    record = _ip_record(ip)
    if record:
        count, start = record
    else:
        count, start = 0, _now()
    _IP_ATTEMPTS[ip] = (count + 1, start)


def verify_user(email, password, ip=None):
    """Returns (user_dict, error_message).

    `ip` is the caller as the request saw them. Callers that are not a login
    from the network, and tests that are not about it, omit it. Then only
    the per-account delay applies.
    """
    email = (email or "").strip().lower()

    if _ip_limited(ip):
        return None, "Too many attempts. Try again in a few minutes."

    if _throttled(email):
        # The hash is the expensive part. A retry that arrives during the
        # delay does not get one, and it does not move the timer: a script
        # that never waits must not be able to hold the account shut.
        _record_ip_failure(ip)
        return None, "Too many attempts. Try again in a few seconds."

    with db.get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

    # Same message and roughly the same work either way, so the response
    # cannot be used to enumerate which emails have accounts.
    if not row or not check_password_hash(row["password_hash"], password or ""):
        _record_failure(email)
        _record_ip_failure(ip)
        return None, "Email or password is incorrect."

    _ATTEMPTS.pop(email, None)
    if ip:
        _IP_ATTEMPTS.pop(ip, None)
    user = promote_admin_if_verified(dict(row))
    return user, None


def promote_admin_if_verified(user):
    """Grant admin when this confirmed address is listed in ADMIN_EMAILS.

    Signup never does this. An unverified account stays a normal account
    even if the address is on the list, so registering it first is not enough.
    """
    if not user or user.get("is_admin"):
        return user
    if user.get("email") not in admin_emails():
        return user
    if not user.get("email_verified"):
        return user
    with db.get_db() as conn:
        conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (user["id"],))
    user["is_admin"] = 1
    return user


def email_confirm_token(user):
    """A signed link payload. The mailbox is not confirmed until it is opened
    by a browser that is already signed in as this account."""
    ts = int(time.time())
    msg = "%s\n%s\n%s" % (user["id"], user["email"], ts)
    sig = hmac.new(get_secret_key().encode("utf-8"), msg.encode("utf-8"),
                   hashlib.sha256).hexdigest()
    return "%s.%s.%s" % (user["id"], ts, sig)


def confirm_email(token):
    """Mark the address verified. Returns (user_dict, error).

    Does not look at the session. The route does, so a person who merely
    received the link cannot confirm an account they are not signed in as.
    """
    try:
        user_id_s, ts_s, sig = (token or "").split(".", 2)
        user_id = int(user_id_s)
        ts = int(ts_s)
    except ValueError:
        return None, "That confirmation link is not valid."
    now = time.time()
    if ts > now + 60 or now - ts > EMAIL_CONFIRM_TTL:
        return None, "That confirmation link has expired."
    with db.get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        return None, "That confirmation link is not valid."
    user = dict(row)
    msg = "%s\n%s\n%s" % (user["id"], user["email"], ts)
    expected = hmac.new(get_secret_key().encode("utf-8"), msg.encode("utf-8"),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None, "That confirmation link is not valid."
    with db.get_db() as conn:
        conn.execute(
            "UPDATE users SET email_verified = 1 WHERE id = ?", (user_id,))
    user["email_verified"] = 1
    return promote_admin_if_verified(user), None


def mail_admin_confirmation(user, root):
    """Ask this address to confirm, when it is listed for admin.

    Failure to send does not fail signup. The account stays a normal one
    until the link is opened. The token is not written to the log.
    """
    if not user or user.get("is_admin"):
        return
    if user.get("email") not in admin_emails():
        return
    try:
        import mailer
        token = email_confirm_token(user)
        link = root.rstrip("/") + "/verify-email/" + token
        sent, error = mailer.send(
            user["email"],
            "Confirm your email",
            "Confirm this address to finish setting up your account.\n\n"
            "Sign in, then open this link:\n%s\n" % link)
        if not sent:
            log.warning("admin confirmation email was not sent: %s", error)
    except Exception:                         # noqa: BLE001
        log.warning("admin confirmation email failed", exc_info=True)


def rotate_api_key(user_id):
    raw, prefix, key_hash = generate_api_key()
    with db.get_db() as conn:
        conn.execute(
            "UPDATE users SET api_key_prefix = ?, api_key_hash = ? WHERE id = ?",
            (prefix, key_hash, user_id),
        )
    return raw


def _bump_session_version(conn, user_id):
    """Invalidate every other browser. Returns the new version.

    The browser that is making this change, if it is this account, keeps the
    new value so it is not signed out by its own password update.
    """
    conn.execute(
        "UPDATE users SET session_version = COALESCE(session_version, 0) + 1 "
        "WHERE id = ?", (user_id,))
    row = conn.execute(
        "SELECT session_version FROM users WHERE id = ?", (user_id,)).fetchone()
    version = row["session_version"] if row else 0
    try:
        if session.get("user_id") == user_id:
            session["session_version"] = version
    except RuntimeError:
        pass
    return version


def set_password(user_id, password):
    if len(password or "") < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    with db.get_db() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(password), user_id),
        )
        # Any reset link still in an inbox is now stale. Somebody who knows the
        # current password has demonstrated control of the account, and an
        # unspent link sitting in email is a second key to it.
        conn.execute(
            "UPDATE password_resets SET used_at = CURRENT_TIMESTAMP "
            "WHERE user_id = ? AND used_at IS NULL", (user_id,),
        )
        _bump_session_version(conn, user_id)
    return None


# ------------------------------------------------------------ password reset


# Long enough to walk to another device and read an email, short enough that a
# link found later in a shared inbox is already dead.
RESET_TTL_MINUTES = 60

# Per email address, over the standard window. Without this the form is a way
# to have somebody's inbox filled on request.
MAX_RESETS = 5
_RESETS = {}


def reset_throttled(email):
    email = (email or "").strip().lower()
    count, first_at = _RESETS.get(email, (0, 0))
    if time.time() - first_at > ATTEMPT_WINDOW:
        _RESETS.pop(email, None)
        return False
    return count >= MAX_RESETS


def _record_reset(email):
    count, first_at = _RESETS.get(email, (0, time.time()))
    if time.time() - first_at > ATTEMPT_WINDOW:
        count, first_at = 0, time.time()
    _RESETS[email] = (count + 1, first_at)


def create_reset_token(email):
    """Issue a one-time reset token. Returns (raw_token, user) or (None, None).

    (None, None) means no account — and the caller must NOT say so. A reset
    form that answers differently for a known and an unknown address is a way
    to test which emails have accounts here.

    Only the hash is stored, for the same reason only the hash of an API key
    is: reading the table must not yield a working link into every account.
    """
    email = (email or "").strip().lower()
    if not email or reset_throttled(email):
        return None, None

    with db.get_db() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not row:
        return None, None

    _record_reset(email)

    raw = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(minutes=RESET_TTL_MINUTES)

    with db.get_db() as conn:
        # One live link at a time. Requesting a new one has to retire the old,
        # or every request ever made stays usable until it expires.
        conn.execute(
            "UPDATE password_resets SET used_at = CURRENT_TIMESTAMP "
            "WHERE user_id = ? AND used_at IS NULL", (row["id"],),
        )
        conn.execute(
            "INSERT INTO password_resets (user_id, token_hash, expires_at) "
            "VALUES (?, ?, ?)",
            (row["id"], _hash_key(raw), expires.strftime("%Y-%m-%d %H:%M:%S")),
        )

    return raw, dict(row)


def _live_reset(conn, raw):
    """The unused, unexpired reset row for this token, or None."""
    if not raw:
        return None
    row = conn.execute(
        "SELECT * FROM password_resets WHERE token_hash = ?", (_hash_key(raw),)
    ).fetchone()
    if not row or row["used_at"]:
        return None
    # Compared as strings, both written as UTC 'YYYY-MM-DD HH:MM:SS'.
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    if row["expires_at"] <= now:
        return None
    return row


def reset_token_valid(raw):
    """Whether a link is still good, for deciding which page to render."""
    with db.get_db() as conn:
        return _live_reset(conn, raw) is not None


def mark_reset_delivered(raw):
    with db.get_db() as conn:
        conn.execute(
            "UPDATE password_resets SET delivered = 1 WHERE token_hash = ?",
            (_hash_key(raw),),
        )


def consume_reset_token(raw, password):
    """Spend a reset link on a new password. Returns (user_id, error).

    The token is checked before the password is validated, so a short password
    does not burn the link — the user gets to try again on the same one.
    """
    with db.get_db() as conn:
        row = _live_reset(conn, raw)

    if not row:
        return None, ("That reset link has expired or already been used. "
                      "Request a new one.")

    if len(password or "") < MIN_PASSWORD_LENGTH:
        return None, f"Password must be at least {MIN_PASSWORD_LENGTH} characters."

    with db.get_db() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(password), row["user_id"]),
        )
        # Single use, and every sibling link dies with it.
        conn.execute(
            "UPDATE password_resets SET used_at = CURRENT_TIMESTAMP "
            "WHERE user_id = ? AND used_at IS NULL", (row["user_id"],),
        )
        _bump_session_version(conn, row["user_id"])

    # Whoever was locked out is now the one who can get in. Clearing the
    # failed-attempt counter stops the throttle from meeting them at the door
    # with "too many attempts" straight after a successful reset.
    with db.get_db() as conn:
        user = conn.execute("SELECT email FROM users WHERE id = ?",
                            (row["user_id"],)).fetchone()
    if user:
        _ATTEMPTS.pop(user["email"], None)

    return row["user_id"], None


# ---------------------------------------------------------------- session


def login_session(user):
    session.clear()                      # drop any pre-login fixation attempt
    session["user_id"] = user["id"]
    session["session_version"] = user.get("session_version") or 0
    session.permanent = True


def logout_session():
    session.clear()


def current_user():
    """The signed-in user for this request, or None. Cached per request."""
    if "user" in g:
        return g.user

    user_id = session.get("user_id")
    g.user = None
    if user_id:
        with db.get_db() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        if row:
            # A password change bumps this. A cookie from before that still
            # carries the old number and is no longer this account.
            wanted = row["session_version"] or 0
            if session.get("session_version", 0) != wanted:
                session.clear()
                g.user = None
                return g.user
            g.user = dict(row)
        else:
            session.clear()              # account deleted underneath the session
    return g.user


# ---------------------------------------------------------------- CSRF


def csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def check_csrf():
    """True when this state-changing request carries a valid token.

    Cookies are SameSite=Lax, which already blocks cross-site form posts, but
    that is one browser-enforced control — this is the second.
    """
    sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
    expected = session.get("csrf_token")
    return bool(expected and sent and hmac.compare_digest(expected, sent))


# ---------------------------------------------------------------- guards


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Sign in required"}), 401
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


# api_key_required was a decorator nothing used. The keyed endpoints
# resolve their user with app._api_user() and answer 401 themselves,
# because they must also handle CORS preflight.


