"""Three credentials, kept apart.

auth.py holds passwords, session cookies and the extension's API keys, and
until now none of it was tested. These are not tests that sign-in works —
they are tests that the specific ways it could stop being safe are caught:
a key stored in the clear, a throttle that a correct password walks through,
an error message that tells an attacker which emails exist, a capture endpoint
that quietly starts accepting a browser session.

Run: python tests/auth.test.py
"""
import os
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

FAILURES = []


def check(name, got, want=True):
    ok = got == want
    print(("  ok   " if ok else " FAIL  ") + name +
          ("" if ok else "   got %r, want %r" % (got, want)))
    if not ok:
        FAILURES.append(name)


GOOD_PASSWORD = "correct-horse-battery"


def main():
    tmp = tempfile.mkdtemp()
    os.environ["DATA_DIR"] = tmp
    os.environ["APP_SECRET"] = "test-only-secret"
    os.environ.pop("ADMIN_EMAILS", None)

    import db
    import auth
    import app as appmod

    db.init_db()

    print("an account is created, and the password is not kept")
    user, error = auth.create_user("owner@example.com", GOOD_PASSWORD, "birchwood")
    check("no error", error, None)
    check("the account exists", bool(user), True)
    check("the password is nowhere in the row",
          GOOD_PASSWORD in str(dict(user)).replace("api_key", ""), False)
    check("the stored hash is not the password",
          user["password_hash"] == GOOD_PASSWORD, False)
    check("and it is a scrypt hash", user["password_hash"].startswith("scrypt:"), True)

    print()
    print("the first account owns the instance, later ones do not")
    check("first account is admin", bool(user["is_admin"]), True)
    second, _ = auth.create_user("member@example.com", GOOD_PASSWORD, "member")
    check("the second is not", bool(second["is_admin"]), False)

    print()
    print("registration refuses what it should")
    _, error = auth.create_user("not-an-email", GOOD_PASSWORD)
    check("a malformed address", error is not None, True)
    _, error = auth.create_user("short@example.com", "abc")
    check("a password under the minimum", error is not None, True)
    _, error = auth.create_user("OWNER@example.com", GOOD_PASSWORD)
    check("a duplicate email, case-insensitively", error is not None, True)
    _, error = auth.create_user("other@example.com", GOOD_PASSWORD, "Birchwood")
    check("a taken username, case-insensitively", error is not None, True)
    _, error = auth.create_user("other@example.com", GOOD_PASSWORD, "admin")
    check("a reserved username", error, "That name is reserved.")
    _, error = auth.create_user("other@example.com", GOOD_PASSWORD, "12345")
    check("a username that could pass as a member number", error is not None, True)

    print()
    print("only the hash of an API key is stored")
    raw = user["api_key"]
    check("the key is shown once on creation", raw.startswith("olk_"), True)
    with db.get_db() as conn:
        row = dict(conn.execute(
            "SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone())
    check("the raw key is not in the row", raw in str(row), False)
    check("only its prefix is", row["api_key_prefix"], raw[:12])
    check("a stored hash is not the key", row["api_key_hash"] == raw, False)

    print()
    print("a key is only accepted if it is the real one")
    found = auth.user_for_api_key(raw)
    check("the real key resolves to its owner", found["id"], user["id"])
    check("a key with no prefix is refused", auth.user_for_api_key("nope"), None)
    check("an empty key is refused", auth.user_for_api_key(""), None)
    # Right prefix, wrong secret — the case a prefix-only lookup would pass.
    forged = raw[:12] + "x" * (len(raw) - 12)
    check("the right prefix with the wrong body is refused",
          auth.user_for_api_key(forged), None)

    print()
    print("rotating a key invalidates the old one")
    fresh = auth.rotate_api_key(user["id"])
    check("a new key is issued", fresh != raw, True)
    check("the new one works", auth.user_for_api_key(fresh)["id"], user["id"])
    check("the old one no longer does", auth.user_for_api_key(raw), None)

    print()
    print("sign-in does not reveal which emails exist")
    _, unknown = auth.verify_user("nobody@example.com", GOOD_PASSWORD)
    _, wrong = auth.verify_user("member@example.com", "not-the-password")
    check("an unknown account and a wrong password read the same",
          unknown, wrong)
    auth._ATTEMPTS.clear()

    print()
    print("a wrong guess slows the next one, and does not lock the account")
    # Frozen clock: scrypt is slow enough that a real wait would make the
    # "still inside the delay" case depend on how busy the machine is.
    clock = {"t": 1_700_000_000.0}
    real_now = auth._now
    auth._now = lambda: clock["t"]
    try:
        auth._ATTEMPTS.clear()
        auth._IP_ATTEMPTS.clear()
        for _ in range(auth.MAX_ATTEMPTS):
            auth.verify_user("member@example.com", "wrong")
        ok, error = auth.verify_user("member@example.com", GOOD_PASSWORD)
        check("during the delay the right password waits too", ok, None)
        check("and it says so rather than 'incorrect'", "Too many" in (error or ""), True)
        count, last_at = auth._ATTEMPTS["member@example.com"]
        wait = auth.backoff_seconds(count)
        check("the wait is a few seconds, not the old fifteen minutes",
              0 < wait <= auth.BACKOFF_CAP < auth.ATTEMPT_WINDOW, True)
        for _ in range(5):
            auth.verify_user("member@example.com", "wrong")
        check("retries during the delay do not push the timer out",
              auth._ATTEMPTS["member@example.com"][1], last_at)
        check("nor do they pile on more failures",
              auth._ATTEMPTS["member@example.com"][0], count)
        # A different account is not caught in this delay.
        other, other_error = auth.verify_user("owner@example.com", GOOD_PASSWORD)
        check("another account signs in immediately", other is not None, True)
        check("and is not told to wait", other_error, None)
        clock["t"] += wait
        ok, error = auth.verify_user("member@example.com", GOOD_PASSWORD)
        check("once that short wait passes, the right password works",
              ok is not None, True)
        check("without waiting out the whole window",
              clock["t"] - last_at < auth.ATTEMPT_WINDOW, True)
    finally:
        auth._now = real_now
        auth._ATTEMPTS.clear()
        auth._IP_ATTEMPTS.clear()

    print()
    print("the delay grows, and it stops growing")
    clock = {"t": 1_800_000_000.0}
    auth._now = lambda: clock["t"]
    try:
        auth._ATTEMPTS.clear()
        previous = 0
        for _ in range(6):
            auth.verify_user("member@example.com", "wrong")
            clock["t"] += auth.BACKOFF_CAP + 1
            count = auth._ATTEMPTS["member@example.com"][0]
            current = auth.backoff_seconds(count)
            check("  after %d misses the wait is %ss and still capped" % (count, current),
                  current <= auth.BACKOFF_CAP and current >= previous, True)
            previous = current
        check("it did actually grow", previous > 1, True)
    finally:
        auth._now = real_now
        auth._ATTEMPTS.clear()

    print()
    print("a successful sign-in resets the counter")
    clock = {"t": 1_900_000_000.0}
    auth._now = lambda: clock["t"]
    try:
        for _ in range(auth.MAX_ATTEMPTS - 1):
            auth.verify_user("member@example.com", "wrong")
            clock["t"] += auth.BACKOFF_CAP + 1
        auth.verify_user("member@example.com", GOOD_PASSWORD)
        for _ in range(auth.MAX_ATTEMPTS - 1):
            auth.verify_user("member@example.com", "wrong")
            clock["t"] += auth.BACKOFF_CAP + 1
        ok, _ = auth.verify_user("member@example.com", GOOD_PASSWORD)
        check("so near-misses do not accumulate across sessions", ok is not None, True)
    finally:
        auth._now = real_now
        auth._ATTEMPTS.clear()
        auth._IP_ATTEMPTS.clear()

    print()
    print("one network can be stopped without stopping the account")
    clock = {"t": 2_000_000_000.0}
    auth._now = lambda: clock["t"]
    try:
        auth._IP_ATTEMPTS.clear()
        auth._ATTEMPTS.clear()
        for i in range(auth.MAX_IP_ATTEMPTS):
            auth.verify_user("nobody%d@example.com" % i, "wrong-password",
                             ip="203.0.113.8")
        ok, error = auth.verify_user("member@example.com", GOOD_PASSWORD,
                                     ip="203.0.113.8")
        check("that address is stopped, even with the right password", ok, None)
        check("and the message is the same shape as a delay",
              "Too many" in (error or ""), True)
        ok, error = auth.verify_user("member@example.com", GOOD_PASSWORD,
                                     ip="198.51.100.4")
        check("a different address still signs in", ok is not None, True)
        # The banned address does not expire just because someone else got in.
        ok, _ = auth.verify_user("owner@example.com", GOOD_PASSWORD,
                                 ip="203.0.113.8")
        check("the first address is still stopped", ok, None)
        clock["t"] += auth.ATTEMPT_WINDOW + 1
        ok, _ = auth.verify_user("member@example.com", GOOD_PASSWORD,
                                 ip="203.0.113.8")
        check("the address limit expires with the window", ok is not None, True)
    finally:
        auth._now = real_now
        auth._ATTEMPTS.clear()
        auth._IP_ATTEMPTS.clear()

    print()
    print("the address we limit is the visitor, not a spoofed or shared hop")
    def seen_ip(headers):
        # The socket peer is set explicitly. A bare test context does not
        # promise 127.0.0.1, and the assertion is about which header wins.
        with appmod.app.test_request_context(
                "/", headers=headers,
                environ_overrides={"REMOTE_ADDR": "127.0.0.1"}):
            return appmod.client_ip()

    os.environ.pop("RENDER", None)
    spoofed = {
        "X-Forwarded-For": "203.0.113.9, 198.51.100.8",
        "CF-Connecting-IP": "203.0.113.9",
        "CF-Ray": "abc123-SJC",
    }
    check("off Render, forwarding headers are ignored",
          seen_ip(spoofed), "127.0.0.1")

    os.environ["RENDER"] = "true"
    try:
        check("through Cloudflare, CF-Connecting-IP is the visitor",
              seen_ip({
                  "CF-Ray": "abc123-SJC",
                  "CF-Connecting-IP": "203.0.113.50",
                  # Left is a client-supplied spoof. Right is a shared proxy.
                  "X-Forwarded-For": "1.1.1.1, 198.51.100.8",
              }),
              "203.0.113.50")
        check("without Cloudflare, Render's first forwarded address is used",
              seen_ip({"X-Forwarded-For": "203.0.113.50, 172.70.0.1"}),
              "203.0.113.50")
        check("and the last hop is not",
              seen_ip({"X-Forwarded-For": "203.0.113.50, 172.70.0.1"})
              == "172.70.0.1",
              False)
        check("a connecting-ip header with no CF-Ray is not trusted",
              seen_ip({
                  "CF-Connecting-IP": "203.0.113.9",
                  "X-Forwarded-For": "198.51.100.20, 172.70.0.1",
              }),
              "198.51.100.20")
        check("a garbage chain falls back to the socket",
              seen_ip({"X-Forwarded-For": "not-an-ip, also-bad"}),
              "127.0.0.1")

        # Through the login form, so the limit is keyed on the address
        # client_ip() returns and not on a header the route forgot to read.
        auth._IP_ATTEMPTS.clear()
        auth._ATTEMPTS.clear()
        client = appmod.app.test_client()
        form = client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', form).group(1)
        banned = {
            "CF-Ray": "ray1-SJC",
            "CF-Connecting-IP": "203.0.113.77",
            "X-Forwarded-For": "1.2.3.4, 198.51.100.8",
        }
        for i in range(auth.MAX_IP_ATTEMPTS):
            client.post("/login", data={
                "email": "nope%d@example.com" % i,
                "password": "wrong-password-xx",
                "csrf_token": token,
            }, headers=banned)
        blocked = client.post("/login", data={
            "email": "member@example.com",
            "password": GOOD_PASSWORD,
            "csrf_token": token,
        }, headers=banned)
        check("the login form stops that visitor", blocked.status_code, 400)
        check("and says so", b"Too many" in blocked.data, True)
        allowed = client.post("/login", data={
            "email": "member@example.com",
            "password": GOOD_PASSWORD,
            "csrf_token": token,
        }, headers={
            "CF-Ray": "ray2-SJC",
            "CF-Connecting-IP": "203.0.113.88",
            # Same spoofed left hop and same shared proxy as the banned visitor.
            "X-Forwarded-For": "1.2.3.4, 198.51.100.8",
        })
        check("a different visitor with the same chain is not stopped",
              allowed.status_code, 302)
    finally:
        os.environ.pop("RENDER", None)
        auth._ATTEMPTS.clear()
        auth._IP_ATTEMPTS.clear()

    print()
    print("signups are throttled per address, counted on success")
    auth._SIGNUPS.clear()
    check("a fresh address is allowed", auth.signup_throttled("1.2.3.4"), False)
    for _ in range(auth.MAX_SIGNUPS):
        auth.record_signup("1.2.3.4")
    check("its allowance runs out", auth.signup_throttled("1.2.3.4"), True)
    check("a different address is unaffected", auth.signup_throttled("5.6.7.8"), False)
    auth._SIGNUPS.clear()

    print()
    print("ADMIN_EMAILS does not grant admin until the mailbox is confirmed")
    check("member is not admin yet",
          bool(auth.verify_user("member@example.com", GOOD_PASSWORD)[0]["is_admin"]),
          False)
    os.environ["ADMIN_EMAILS"] = "listed@example.com, someone@else.com"
    created, create_error = auth.create_user(
        "listed@example.com", GOOD_PASSWORD, "listedname")
    check("signing up as a listed address works", create_error, None)
    check("but the new account is not admin", bool(created["is_admin"]), False)
    listed, _ = auth.verify_user("listed@example.com", GOOD_PASSWORD)
    check("and signing in does not promote it either", bool(listed["is_admin"]), False)
    unsigned = appmod.app.test_client()
    token = auth.email_confirm_token(listed)
    waiting = unsigned.get("/verify-email/" + token)
    check("opening the link signed out does not confirm it",
          b"Sign in with that account" in waiting.data, True)
    check("the account is still not admin",
          bool(auth.verify_user("listed@example.com", GOOD_PASSWORD)[0]["is_admin"]),
          False)
    holder = appmod.app.test_client()
    with holder.session_transaction() as sess:
        sess["user_id"] = listed["id"]
        sess["session_version"] = listed.get("session_version") or 0
    opened = holder.get("/verify-email/" + token)
    check("opening it while signed in is accepted", opened.status_code, 302)
    promoted, _ = auth.verify_user("listed@example.com", GOOD_PASSWORD)
    check("signing in after that promotes the account", bool(promoted["is_admin"]), True)
    with db.get_db() as conn:
        stored = conn.execute("SELECT is_admin FROM users WHERE email = ?",
                              ("listed@example.com",)).fetchone()["is_admin"]
    check("and it is persisted, not just returned", bool(stored), True)
    os.environ.pop("ADMIN_EMAILS", None)

    print()
    print("a password change signs out the other sessions")
    first = appmod.app.test_client()
    other_browser = appmod.app.test_client()
    with first.session_transaction() as sess:
        sess["user_id"] = user["id"]
        sess["session_version"] = 0
        sess["csrf_token"] = "pw-token"
    with other_browser.session_transaction() as sess:
        sess["user_id"] = user["id"]
        sess["session_version"] = 0
    changed = first.post("/api/account/password",
                         json={"current": GOOD_PASSWORD,
                               "new": "another-long-passphrase"},
                         headers={"X-CSRF-Token": "pw-token"})
    check("the change is accepted", changed.status_code, 200)
    check("this browser stays signed in", first.get("/settings").status_code, 200)
    check("the other browser does not", other_browser.get("/settings").status_code, 302)
    # Put the original password back so the rest of the file still knows it.
    auth._ATTEMPTS.clear()
    auth.set_password(user["id"], GOOD_PASSWORD)

    print()
    print("login will not bounce to another site")

    def login_next(target):
        client = appmod.app.test_client()
        form = client.get("/login").get_data(as_text=True)
        tok = re.search(r'name="csrf_token" value="([^"]+)"', form).group(1)
        return client.post("/login", data={
            "email": "member@example.com",
            "password": GOOD_PASSWORD,
            "csrf_token": tok,
        }, query_string={"next": target})

    bounced = login_next("/\\evil.com")
    check("a backslash host is not followed",
          "evil.com" in bounced.headers.get("Location", ""), False)
    check("it stays on this site",
          bounced.headers.get("Location", "").startswith("/"), True)
    encoded = login_next("/%2f%2fevil.com")
    check("an encoded protocol-relative path is not followed",
          "evil.com" in encoded.headers.get("Location", ""), False)
    plain = login_next("//evil.com")
    check("a protocol-relative path is not followed",
          "evil.com" in plain.headers.get("Location", ""), False)
    home = login_next("/settings")
    check("a normal path is followed",
          home.headers.get("Location", "").endswith("/settings"), True)

    print()
    print("saving a post requires that it be yours")
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO posts (user_id, fb_post_id, body) VALUES (?, ?, ?)",
            (user["id"], "owner-post-1", "hello"))
        post_id = conn.execute(
            "SELECT id FROM posts WHERE fb_post_id = ?",
            ("owner-post-1",)).fetchone()["id"]
        owner_version = conn.execute(
            "SELECT session_version FROM users WHERE id = ?",
            (user["id"],)).fetchone()["session_version"]
    member_id = auth.verify_user("member@example.com", GOOD_PASSWORD)[0]["id"]
    stranger = appmod.app.test_client()
    with stranger.session_transaction() as sess:
        sess["user_id"] = member_id
        sess["session_version"] = 0
        sess["csrf_token"] = "save-token"
    stolen = stranger.post("/api/save/%d" % post_id,
                           headers={"X-CSRF-Token": "save-token"})
    check("someone else's post is not saved", stolen.status_code, 404)
    owner_client = appmod.app.test_client()
    with owner_client.session_transaction() as sess:
        sess["user_id"] = user["id"]
        sess["session_version"] = owner_version or 0
        sess["csrf_token"] = "save-token"
    kept = owner_client.post("/api/save/%d" % post_id,
                             headers={"X-CSRF-Token": "save-token"})
    check("the owner can save it", kept.status_code, 200)
    check("and it is marked saved", kept.get_json()["saved"], True)

    print()
    print("changing a password replaces the hash and enforces the minimum")
    def stored_hash():
        with db.get_db() as conn:
            return conn.execute("SELECT password_hash FROM users WHERE id = ?",
                                (user["id"],)).fetchone()["password_hash"]

    before = stored_hash()
    error = auth.set_password(user["id"], "short")
    check("a short password is refused", error is not None, True)
    check("nothing changed", stored_hash(), before)
    check("a long one is accepted", auth.set_password(user["id"], "a-brand-new-passphrase"), None)
    check("the old password stops working",
          auth.verify_user("owner@example.com", GOOD_PASSWORD)[0], None)
    auth._ATTEMPTS.clear()
    check("the new one works",
          auth.verify_user("owner@example.com", "a-brand-new-passphrase")[0] is not None,
          True)

    print()
    print("CSRF needs a token that matches the session")
    with appmod.app.test_request_context("/", method="POST"):
        token = auth.csrf_token()
        check("a token is issued", bool(token), True)
        check("the same token is reused within a session", auth.csrf_token(), token)
    with appmod.app.test_request_context(
            "/", method="POST", headers={"X-CSRF-Token": "wrong"}):
        auth.csrf_token()
        check("a wrong token fails", auth.check_csrf(), False)
    with appmod.app.test_request_context("/", method="POST"):
        auth.csrf_token()
        check("a missing token fails", auth.check_csrf(), False)
    # Through the real request path, since the guard runs as a before_request
    # rather than inside the view. The client has to be signed in first, or
    # login_required answers 401 and the CSRF check never runs — which is a
    # perfectly good answer, but not the one under test here.
    client = appmod.app.test_client()
    with db.get_db() as conn:
        owner_version = conn.execute(
            "SELECT session_version FROM users WHERE id = ?",
            (user["id"],)).fetchone()["session_version"]
    with client.session_transaction() as sess:
        sess["user_id"] = user["id"]
        sess["session_version"] = owner_version or 0
        sess["csrf_token"] = "known-token"
    posted = client.post("/api/username", json={"username": "hollowmere"},
                         headers={"X-CSRF-Token": "known-token"})
    check("a matching token is not rejected as CSRF",
          posted.status_code != 403, True)
    blocked = client.post("/api/username", json={"username": "hollowmere"},
                          headers={"X-CSRF-Token": "not-it"})
    check("a mismatched one is blocked", blocked.status_code, 403)
    missing = client.post("/api/username", json={"username": "hollowmere"})
    check("no token at all is blocked", missing.status_code, 403)

    print()
    print("login, register and forgot require the token even when signed out")
    # These three forms already sent a token. The guard used to skip the
    # check whenever nobody was signed in, so the token was decoration.

    def token_from(client, path):
        html = client.get(path).get_data(as_text=True)
        return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

    guest = appmod.app.test_client()
    check("login without a token is rejected",
          guest.post("/login", data={"email": "a@b.c", "password": "x"}).status_code, 403)
    check("register without a token is rejected",
          guest.post("/register", data={
              "email": "new@example.com", "password": "a-long-enough-pass",
              "password_confirm": "a-long-enough-pass", "username": "newperson",
          }).status_code, 403)
    check("forgot without a token is rejected",
          guest.post("/forgot", data={"email": "a@b.c"}).status_code, 403)

    guest2 = appmod.app.test_client()
    tok = token_from(guest2, "/login")
    bad = guest2.post("/login", data={
        "email": "owner@example.com", "password": "wrong-password-here",
        "csrf_token": "not-the-token"})
    check("login with the wrong token is rejected", bad.status_code, 403)
    wrong_pw = guest2.post("/login", data={
        "email": "owner@example.com", "password": "wrong-password-here",
        "csrf_token": tok})
    check("login with the right token reaches the view", wrong_pw.status_code, 400)

    reg = appmod.app.test_client()
    made = reg.post("/register", data={
        "email": "csrf-ok@example.com", "password": "a-long-enough-pass",
        "password_confirm": "a-long-enough-pass", "username": "csrftest",
        "csrf_token": token_from(reg, "/register")})
    check("register with the token still creates the account", made.status_code, 302)

    forgot = appmod.app.test_client()
    sent = forgot.post("/forgot", data={
        "email": "nobody@example.com", "csrf_token": token_from(forgot, "/forgot")})
    check("forgot with the token still renders", sent.status_code, 200)

    print()
    print("API-key routes stay exempt from that check")
    ping = appmod.app.test_client().post("/api/ping")
    check("ping without a token is not a CSRF failure", ping.status_code != 403, True)
    capture = appmod.app.test_client().post(
        "/api/capture", json={"posts": []}, headers={"X-Outlier-Key": fresh})
    check("a keyed capture is not a CSRF failure", capture.status_code != 403, True)
    comments = appmod.app.test_client().post("/api/comments", json={})
    check("comment ingest without a session is not a CSRF failure",
          comments.status_code != 403, True)
    threads = appmod.app.test_client().post("/api/messages/threads", json={})
    check("message ingest without a session is not a CSRF failure",
          threads.status_code != 403, True)

    print()
    print("signing in clears whatever was in the session first")
    with appmod.app.test_request_context("/"):
        from flask import session as flask_session
        flask_session["planted"] = "session-fixation"
        auth.login_session({"id": user["id"]})
        check("planted values do not survive", "planted" in flask_session, False)
        check("the user is signed in", flask_session["user_id"], user["id"])
        auth.logout_session()
        check("logging out empties it", dict(flask_session), {})

    print()
    print("the capture endpoint never accepts a browser session")
    # The whole reason it is exempt from CSRF: it must carry no ambient
    # authority. A cookie-authenticated caller has to be refused.
    signed_in = appmod.app.test_client()
    with signed_in.session_transaction() as sess:
        sess["user_id"] = user["id"]
    response = signed_in.post("/api/capture", json={"posts": []})
    check("a signed-in session alone is refused", response.status_code, 401)
    keyed = appmod.app.test_client().post(
        "/api/capture", json={"posts": []}, headers={"X-Outlier-Key": fresh})
    check("a valid API key is accepted", keyed.status_code != 401, True)

    print()
    print("dashboard endpoints refuse anonymous callers")
    anon = appmod.app.test_client()
    check("an API path answers 401, not a redirect",
          anon.get("/api/notifications").status_code, 401)
    page = anon.get("/settings")
    check("a page redirects to sign-in", page.status_code, 302)
    check("  and remembers where you were going",
          "next=/settings" in page.headers.get("Location", ""), True)

    print()
    print("every response carries its security headers")
    # These are the layer that still holds if the escaping discipline in the
    # templates or the client ever slips, so they have to be present on the
    # pages that render captured text — not just configured somewhere.
    headers = anon.get("/login").headers
    csp = headers.get("Content-Security-Policy", "")
    check("a CSP is sent", bool(csp), True)
    check("script-src is strict — no 'unsafe-inline'",
          "script-src 'self'" in csp and "unsafe-inline' 'self'" not in csp, True)
    check("  and no inline script is allowed anywhere",
          "script-src 'self' 'unsafe-inline'" in csp, False)
    check("objects are blocked", "object-src 'none'" in csp, True)
    check("framing is blocked", "frame-ancestors 'none'" in csp, True)
    check("forms cannot post off-origin", "form-action 'self'" in csp, True)
    # Post thumbnails come straight from Facebook's CDN and are not re-hosted.
    check("images may still come from https", "img-src 'self' data: https:" in csp, True)
    check("MIME sniffing is off", headers.get("X-Content-Type-Options"), "nosniff")
    check("referrers are trimmed cross-origin",
          headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
    check("legacy framing header is set", headers.get("X-Frame-Options"), "DENY")
    check("HSTS is NOT sent off-Render",
          "Strict-Transport-Security" in headers, False)

    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILURES:
        print("%d FAILURES: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("the credentials stay apart")
    return 0


if __name__ == "__main__":
    sys.exit(main())
