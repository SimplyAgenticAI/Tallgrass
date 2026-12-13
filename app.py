import io
import ipaddress
import json
import logging
import math
import threading
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from flask import (Flask, Response, g, jsonify, redirect, render_template, request,
                   send_file, send_from_directory, session, stream_with_context,
                   url_for)
from werkzeug.exceptions import HTTPException

import auth
import backup
import billing
import db
import comments
import messages
import mine
import pipeline
import tips
import today
import demo_snapshot
import funnel
import guide
import hooks
import images
import mailer
import outliers
import outreach
import patterns
import rating
import remix
import retention
import replies
import sage
import seasonal
import since
from demo_data import refresh_sample_accounts, seed_demo_data

app = Flask(__name__)


def _manifest_version(default="0.0.0"):
    """The version written in the extension manifest."""
    path = os.path.join(os.path.dirname(__file__), "extension", "manifest.json")
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle).get("version", default)
    except (OSError, json.JSONDecodeError):
        return default


# Two version numbers, because there are now two products.
#
# These were deliberately merged into one — the manifest's — after a constant
# here and a literal there drifted apart immediately. That was right while the
# extension and the dashboard shipped together as one thing.
#
# The Chrome Web Store listing ended that on 6 September 2026. The dashboard
# ships on a push and is live in two minutes; the extension ships through a
# review queue and is live in days. Forcing one number onto two release cycles
# made every dashboard-only change LOOK like an extension change, and the
# extension believed it: it polls /api/ping, compared the manifest version the
# server had on disk against its own, and told every store user an update was
# waiting that did not exist and that they could not have installed. Fourteen
# of the fifteen releases before this one never touched extension/ at all.
#
# So the rule this restores, which is readable straight off a diff:
#
#   APP_VERSION moves on every commit.
#   The manifest version moves ONLY when something in extension/ moves — and
#   when it does, that is the signal a store upload is owed.
APP_VERSION = "33.10"

# What is actually PUBLISHED on the Chrome Web Store right now.
#
# Not the same as the manifest on disk, and the difference is the point: the
# repo can be several extension versions ahead of what review has approved.
# This is the number a hosted browser can really obtain, so it is the one
# /api/ping reports. Bump it when a store submission goes live, and at no
# other time — see STORE_LISTING.md.
#
# The manifest is the only copy of the version in this repo (_manifest_version
# reads extension/manifest.json). This constant is the only copy of the
# published listing, because that number is not in the repo: it is whatever
# the store is currently serving. Reading the manifest here instead would
# advertise a build nobody can install yet.
#
# Confirmed against the public listing on 4 November 2026: version 30.1,
# updated 20 October 2026, still described as drafting comment and Messenger
# replies. The manifest in this repo is 31.1, which removes that, and it is
# not the listing. Before 30.1 the constant sat at 28.7 — and before that
# 22.9, which sat stale for three weeks. The cost was not cosmetic: every
# hosted visitor's install page concluded a submission was mid-review, opened
# the hand-install section and told them the store copy was behind, walking
# new users into the Developer-mode route the store listing exists to delete.
#
# Bumping this is the LAST step of a submission going live, and it is easy to
# forget because nothing breaks loudly when it is missed. It has now been missed
# more than once, so tests/consistency.test.py fails when this and the manifest
# disagree without an in-review version being named on purpose.
EXTENSION_STORE_VERSION = "30.1"

# The product name lives here and nowhere else. APP_SHORT_NAME is what prose
# uses on the second mention — spelling out the full name mid-sentence reads
# like boilerplate.
APP_NAME = "Tallgrass"

# The public site. Canonical URLs, the sitemap and robots.txt all point here
# even when the request arrived on the onrender.com hostname, so a second host
# does not become a second copy of the same pages.
PUBLIC_ORIGIN = "https://tallgrassapp.com"
APP_SHORT_NAME = "Tallgrass"

# The umbrella brand. Shown under the mark, not inside it.
APP_PARENT = "by MacRandle Acres"
APP_TAGLINE = "Find the standout posts in your Facebook groups, and write the next one."

# Printed on the privacy policy and terms as the address for deletion
# requests, so it has to be an inbox someone actually reads. Override it in
# the environment once there is a real support address to point at.
SUPPORT_EMAIL = os.environ.get("SUPPORT_EMAIL", "macrandleacres@gmail.com")

# The Chrome Web Store listing, approved 6 September 2026.
#
# This one string deletes the worst page in the product. Installing used to be
# six manual steps ending in Developer mode, and the numbers said what that
# cost: fifteen signups, not one of them ever captured a post. A store listing
# is a link and a button, and a link can go in an email.
#
# It lives here rather than in the template because two other places need it —
# the onboarding emails, and any future "you never finished installing" nudge
# — and a URL copied into three files is a URL that will be right in one of
# them after the next re-listing.
#
# The ID is the durable half. The slug in the path is decorative and Chrome
# ignores it, but it is kept verbatim as the store publishes it, because a
# hand-shortened store URL is exactly the kind of thing that works until it
# quietly doesn't.
EXTENSION_STORE_ID = "mjnnjgcfknpjddiglapjjgpkhpogccgg"
EXTENSION_STORE_URL = (
    "https://chromewebstore.google.com/detail/"
    "tallgrass-%E2%80%94-by-macrandle/" + EXTENSION_STORE_ID
)

# The date shown on the legal pages. Bump it when the terms change in a way
# that affects what is collected or who receives it — not for typos.
LEGAL_UPDATED = "16 September 2026"

# Extension 31.0 drops Messenger and comment saving. The live privacy page
# still describes both, because the store listing reviewers open is 30.1,
# which still does them. The replacement is templates/_privacy_31.html.
# extension/PRIVACY_AFTER_31.md says how to switch it on.
#
# Leave this False until 31.0 is approved. Privacy then shows
# PRIVACY_31_UPDATED. Terms stay on LEGAL_UPDATED, which this does not bump.
PRIVACY_EXTENSION_31 = False
PRIVACY_31_UPDATED = "13 November 2026"

# Under gunicorn the app's own logger is not configured by default, so
# anything it writes is discarded. Nothing here logged at all, which meant the
# only way to learn that production had failed was for a user to say so.
# INFO to stdout is what Render collects.
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("tallgrass")

db.init_db()
db.promote_sole_account()

# The share counts poisoned before V17.5, repaired once. See db.py for what
# was wrong and how narrowly this is scoped. Runs here rather than behind an
# admin button because it is wrong numbers underneath a ranking whose inputs
# nobody can see — waiting for somebody to notice and click is not a fix.
_repaired_shares = db.repair_poisoned_shares_once()
if _repaired_shares:
    log.info("repaired %d posts carrying a view count as their share count",
             _repaired_shares)

# Boost/insights notices saved as captions from your own profile. Once.
_repaired_notices = db.repair_owner_notices_once()
if _repaired_notices:
    log.info("blanked %d captions that were only a boost/insights notice",
             _repaired_notices)

# Captures and pricing views from before the funnel was tracked. Once.
funnel.backfill_once()


_backup_lock = threading.Lock()


def _daily_backup():
    """Start today's snapshot on a background thread, if one is due.

    The check is a stat. The copy itself used to run inside the request that
    happened to arrive first that day, so that visitor waited on a full
    database backup. Render's cron is a paid add-on, so the trigger is still
    a page view, and the work is not.
    """
    try:
        newest = backup.latest()
        if newest and (time.time() - os.path.getmtime(newest)) < 86400:
            return
    except Exception:                         # noqa: BLE001
        return
    if not _backup_lock.acquire(blocking=False):
        return

    def work():
        try:
            path, error = backup.run()
            if error:
                log.warning("automatic backup failed: %s", error)
            elif path:
                log.info("automatic daily backup: %s", os.path.basename(path))
        except Exception:                     # noqa: BLE001 - never break a page
            log.warning("automatic backup failed", exc_info=True)
        finally:
            _backup_lock.release()

    threading.Thread(target=work, name="tallgrass-backup", daemon=True).start()

# Signed sessions. Secure is off for localhost only — a Secure cookie is never
# sent over plain HTTP, which would break local development entirely.
app.secret_key = auth.get_secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,      # unreadable from JavaScript
    SESSION_COOKIE_SAMESITE="Lax",     # not sent on cross-site POSTs
    SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")),
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    MAX_CONTENT_LENGTH=8 * 1024 * 1024,   # cap capture payloads
    # Safe only because every static URL carries ?v=APP_VERSION, so a new
    # version is a new URL. Pages themselves stay no-store (see after_request).
    SEND_FILE_MAX_AGE_DEFAULT=timedelta(days=365),
)

# The extension posts cross-origin from facebook.com, so the ingest endpoints
# need permissive CORS. Everything else is same-origin.
INGEST_PATHS = ("/api/capture", "/api/ping", "/api/comments", "/api/comments/draft",
                "/api/messages/threads", "/api/messages/draft", "/api/today", "/api/today/done",
                "/api/messages/signal", "/api/messages/sort")


# Every page here renders text captured from strangers on Facebook. The
# templates escape it and the client uses textContent throughout, but those are
# rules a future edit can break silently. This is the layer that still holds if
# one of them slips.
#
# script-src is strict rather than 'unsafe-inline' because the app has no inline
# <script> anywhere — every page loads field.js and outlier.js by URL — so
# injected script has nothing to attach to. Inline style attributes DO exist
# (18 of them across the templates), hence 'unsafe-inline' for styles only:
# style injection cannot execute, and the alternative is rewriting working
# markup for a much smaller gain.
#
# img-src has to allow https: because post thumbnails are loaded straight from
# Facebook's CDN rather than re-hosted, and that CDN's hostnames are neither
# stable nor enumerable.
# Where the last SMTP rejection is kept, so the admin page can show it.
MAIL_ERROR_KEY = "last_mail_error"

# Same idea for ingest. A capture failing is reported to the extension as a
# bare status code, which is all the operator ever saw — the reason lived only
# in a traceback nobody reads.
CAPTURE_ERROR_KEY = "last_capture_error"

# Anything else that crashes, from any page.
UNHANDLED_ERROR_KEY = "last_unhandled_error"

CSP = "; ".join((
    "default-src 'self'",
    "base-uri 'self'",
    "object-src 'none'",
    "frame-ancestors 'none'",
    "form-action 'self'",
    "script-src 'self'",
    # The typeface is self-hosted, so no third-party style or font origin.
    # script-src is untouched and still strict, which is the half that
    # actually matters: a stylesheet or a font file cannot execute.
    "style-src 'self' 'unsafe-inline'",
    "font-src 'self'",
    "img-src 'self' data: https:",
    "connect-src 'self'",
))


@app.url_defaults
def _stamp_static(endpoint, values):
    """Put the app version on every static URL.

    The stylesheet and the script are a quarter of a megabyte together and were
    re-validated on every page load — a round trip each, before anything could
    be painted. With the version in the URL they can be cached hard (below),
    and a deploy changes the URL, so nobody is ever served yesterday's CSS.
    This relies on APP_VERSION being bumped with each change, which it is.
    """
    if endpoint == "static" and "filename" in values:
        # Font preloads have to match the URL inside the stylesheet exactly,
        # query string included, or the browser downloads the file twice.
        # The faces are referenced from CSS as a plain path, so they stay
        # unstamped. The stylesheet URL itself still changes with the version.
        name = values.get("filename") or ""
        if not str(name).startswith("fonts/"):
            values["v"] = APP_VERSION


@app.before_request
def _maybe_backup():
    # Only on real page loads, so static assets and the extension's capture
    # posts do not each pay for a stat call.
    if request.method == "GET" and not request.path.startswith(("/static", "/api")):
        _daily_backup()
        # Same idea, same reason: no scheduler on this plan, so the check
        # happens on the way past. It does nothing unless OUTREACH is on, and
        # the sending itself is on a thread — nobody's page waits for SMTP.
        outreach.maybe_sweep(request.url_root)


@app.errorhandler(Exception)
def record_unhandled(error):
    """Keep the reason for a 500 somewhere the operator will find it.

    A crash reached the extension as "Dashboard returned 500" and the browser
    as a blank error page, with the traceback going only to a log nobody
    opens. Both still happen — but the reason is now stored and shown on the
    admin page, so a failure in the field can be diagnosed by the person it
    happened to.
    """
    # HTTP errors are deliberate answers (404, 403, 413) and pass straight on.
    if isinstance(error, HTTPException):
        return error

    log.exception("unhandled error on %s %s", request.method, request.path)
    db.set_setting(
        CAPTURE_ERROR_KEY if request.path == "/api/capture" else UNHANDLED_ERROR_KEY,
        "%s: %s %s: %s: %s" % (
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            request.method, request.path, type(error).__name__, error),
    )

    if request.path.startswith("/api/"):
        return jsonify({
            "ok": False,
            "error": "The dashboard hit an unexpected error storing that "
                     "batch. The details are on the admin page.",
        }), 500
    return render_template("500.html", version=APP_VERSION), 500


@app.after_request
def add_cors_headers(response):
    if request.path in INGEST_PATHS:
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Outlier-Key"
        response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"

    # Pages reflect a database that changes while the tab sits open. Without
    # this the browser serves a cached copy and newly captured posts appear
    # to have vanished.
    if response.mimetype == "text/html":
        response.headers["Cache-Control"] = "no-store, must-revalidate"
    if response.status_code == 404:
        response.headers["X-Robots-Tag"] = "noindex"

    response.headers["Content-Security-Policy"] = CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # frame-ancestors already covers this for current browsers; kept for the
    # ones that only understand the older header.
    response.headers["X-Frame-Options"] = "DENY"

    # Only where HTTPS is actually terminated. Sending HSTS from localhost
    # would pin a developer's browser to https://localhost and break the app
    # for them until the max-age expired.
    if os.environ.get("RENDER"):
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains")
    return response


def _plausible_ip(value):
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def client_ip():
    """The caller's address, one bucket per visitor.

    Public traffic to a Render web service enters through Cloudflare, then
    Render's load balancer. The socket peer is that proxy, so remote_addr is
    shared by everyone and cannot be a per-visitor limit.

    Cloudflare sets CF-Connecting-IP to the single address that connected to
    its edge, and replaces a value the client sent. It also sets CF-Ray on
    that same request, which is how we know the header came from Cloudflare
    rather than from the caller. Render forwards both.

    X-Forwarded-For is a chain. Render's proxy sets the first entry to the
    client IP; addresses after it are proxy hops, and the last one is often
    Cloudflare itself. Using the last hop would put every visitor in one
    bucket. A client can also prepend to the chain before it reaches
    Cloudflare, which appends rather than replacing, so the first entry is
    only the fallback for when the Cloudflare visitor header is absent.

    Off Render nothing overwrites these headers, so they are ignored and the
    socket peer is used.
    """
    remote = request.remote_addr or ""
    if not os.environ.get("RENDER"):
        return remote

    # CF-Ray is present only once Cloudflare has handled the request.
    # Without it, a caller who can reach the process directly could invent
    # CF-Connecting-IP and pick their own bucket.
    if request.headers.get("CF-Ray"):
        connecting = (request.headers.get("CF-Connecting-IP") or "").strip()
        if _plausible_ip(connecting):
            return connecting

    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if _plausible_ip(first):
            return first
    return remote


def _uid():
    """Current owner id, or a value that matches nothing when signed out."""
    user = auth.current_user()
    return user["id"] if user else -1


# The columns scoring actually needs.
#
# Scoring reads counts, timestamps, source and item type — never `body` and
# never `image_text`, which are the two fields capped at 5,000 characters and
# therefore almost all of a post's weight in memory. Loading a whole account
# to work out a median meant carrying every word of every post to add up three
# integers: measured at 363MB for one request on a 20,000-post account.
#
# So the ranking is computed from these, and the words are fetched only for
# the handful of posts actually being shown.
# video_plays is here because a post with plays and nothing else was being
# counted as measured, with an engagement of zero - see outliers.plays_only.
# One integer per row, against the twelve already carried.
SCORING_COLUMNS = ("p.id, p.source_id, p.item_type, p.likes, p.comments, "
                   "p.shares, p.video_plays, p.engagement_read, "
                   "p.posted_at, p.captured_at, "
                   "p.is_demo, p.fb_post_id, p.parent_fb_id")


# Light rows and their scores, per account. A page load used to read and
# rank every post again. The stamp is a handful of aggregates, so a capture
# or a delete misses the cache and an unchanged account does not. The minute
# bucket keeps ages from freezing until the next write.
_LIGHT_CACHE = {}
_LIGHT_CACHE_MAX = 8


def _posts_stamp(user_id):
    with db.get_db() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n,
                   COALESCE(MAX(id), 0) AS max_id,
                   COALESCE(SUM(likes), 0) AS likes,
                   COALESCE(SUM(comments), 0) AS comments,
                   COALESCE(SUM(shares), 0) AS shares,
                   COALESCE(SUM(IFNULL(video_plays, 0)), 0) AS plays,
                   COALESCE(SUM(IFNULL(engagement_read, 0)), 0) AS readable,
                   COALESCE(SUM(IFNULL(is_demo, 0)), 0) AS demos,
                   COALESCE(MAX(posted_at), '') AS newest,
                   COALESCE(MIN(posted_at), '') AS oldest
            FROM posts WHERE user_id = ?
            """, (user_id,)).fetchone()
    return (row["n"], row["max_id"], row["likes"], row["comments"], row["shares"],
            row["plays"], row["readable"], row["demos"], row["newest"],
            row["oldest"], int(time.time() // 60))


def _query_scoring_rows(user_id):
    sql = ("SELECT %s FROM posts p WHERE p.user_id IS ? "
           "ORDER BY p.posted_at DESC" % SCORING_COLUMNS)
    with db.get_db() as conn:
        return [dict(r) for r in conn.execute(sql, (user_id,)).fetchall()]


def _light_bundle(user_id):
    """(rows, scored) for this account, reused until the posts change."""
    stamp = _posts_stamp(user_id)
    hit = _LIGHT_CACHE.get(user_id)
    if hit and hit[0] == stamp:
        return hit[1], hit[2]
    rows = _query_scoring_rows(user_id)
    scored = outliers.score_posts(rows)
    _LIGHT_CACHE[user_id] = (stamp, rows, scored)
    while len(_LIGHT_CACHE) > _LIGHT_CACHE_MAX:
        _LIGHT_CACHE.pop(next(iter(_LIGHT_CACHE)))
    return rows, scored


def _scoring_rows(source_id=None, user_id=None):
    """Everything needed to rank, and nothing else.

    Same rows as _fetch_posts and the same order, minus the text. Feed these
    to score_posts and the multiples are identical — scoring never looks at a
    post's words. Repeated calls for an unchanged account reuse the last read.
    """
    if user_id is None:
        user = auth.current_user()
        user_id = user["id"] if user else -1

    rows, _scored = _light_bundle(user_id)
    if source_id is None:
        return rows
    return [row for row in rows if row["source_id"] == source_id]


def _scored_light(source_id=None, user_id=None):
    """score_posts of the light rows, from the same cache as _scoring_rows."""
    if user_id is None:
        user = auth.current_user()
        user_id = user["id"] if user else -1
    _rows, scored = _light_bundle(user_id)
    if source_id is None:
        return scored
    return [row for row in scored if row["source_id"] == source_id]


def _hydrate(scored_rows):
    """Put the words back on the handful of posts being displayed.

    Takes scored light rows and returns them with every field the templates
    need, in the same order. One query for the page rather than one per post.
    """
    if not scored_rows:
        return []

    ids = [row["id"] for row in scored_rows]
    marks = ",".join("?" * len(ids))
    user = auth.current_user()
    user_id = user["id"] if user else -1

    with db.get_db() as conn:
        full = {r["id"]: dict(r) for r in conn.execute(
            """
            SELECT p.*, s.name AS source_name, s.kind AS source_kind,
                   s.fb_id AS source_fb_id, s.url AS source_url,
                   s.member_count AS source_member_count,
                   a.name AS author_name,
                   (SELECT COUNT(*) FROM saved
                     WHERE saved.post_id = p.id AND saved.user_id = p.user_id) AS is_saved
            FROM posts p
            LEFT JOIN sources s ON s.id = p.source_id
            LEFT JOIN authors a ON a.id = p.author_id
            WHERE p.user_id IS ? AND p.id IN (%s)
            """ % marks, [user_id] + ids).fetchall()}

    out = []
    for row in scored_rows:
        merged = dict(full.get(row["id"], {}))
        # The scored values win: they are what the ranking was computed from,
        # and the row carries fields the raw post has no idea about.
        merged.update(row)
        out.append(merged)
    return out


def _scored_post(post_id, scored=None):
    """One post, ranked against the whole account, with its text.

    The ranking has to consider every post — a multiple is meaningless without
    its group's median — but only this one needs its words. Four routes had
    the same three lines with the heavy query in them; this is the one place
    they can share.
    """
    scored = scored if scored is not None else _scored_light()
    row = next((s for s in scored if s["id"] == post_id), None)
    if not row:
        return None, scored
    return _hydrate([row])[0], scored


def _fetch_posts(source_id=None, limit=None, user_id=None):
    """Pull posts joined to their source and author, ready for scoring.

    Always scoped to one owner. The user_id filter is not optional — an
    unscoped variant would be one forgotten argument away from serving another
    account's captures.
    """
    if user_id is None:
        user = auth.current_user()
        user_id = user["id"] if user else -1

    sql = """
        SELECT p.*, s.name AS source_name, s.kind AS source_kind,
               s.fb_id AS source_fb_id, s.url AS source_url,
               s.member_count AS source_member_count, a.name AS author_name,
               (SELECT COUNT(*) FROM saved
                 WHERE saved.post_id = p.id AND saved.user_id = p.user_id) AS is_saved
        FROM posts p
        LEFT JOIN sources s ON s.id = p.source_id
        LEFT JOIN authors a ON a.id = p.author_id
        WHERE p.user_id = ?
    """
    params = [user_id]
    if source_id:
        sql += " AND p.source_id = ?"
        params.append(source_id)
    sql += " ORDER BY p.posted_at DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"

    with db.get_db() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _global_stats(scored):
    """Headline numbers. Posts and comments are counted apart — labelling a
    comment total as "posts captured" overstates what was actually collected."""
    posts = [s for s in scored if (s.get("item_type") or "post") == "post"]
    comments = [s for s in scored if (s.get("item_type") or "post") == "comment"]
    breakouts = [s for s in posts if s["tier"] == "breakout"]

    # Generated sample rows are not captures. Counting them under "posts
    # captured" reports work the user never did — and the number then
    # disagrees with the list below it, which hides samples by default.
    real_posts = [s for s in posts if not s["is_demo"]]
    real_comments = [s for s in comments if not s["is_demo"]]

    with db.get_db() as conn:
        user = auth.current_user()
        # Sources whose every post is generated sample data are not groups
        # the user tracks, so they don't belong in the headline count.
        source_count = conn.execute(
            """
            SELECT COUNT(*) AS n FROM sources s
            WHERE s.user_id = ?
              AND EXISTS (SELECT 1 FROM posts p
                           WHERE p.source_id = s.id AND p.is_demo = 0)
            """,
            (user["id"] if user else -1,),
        ).fetchone()["n"]

    scoreable = [s for s in posts if s["has_baseline"]]
    return {
        "post_count": len(real_posts),
        "comment_count": len(real_comments),
        "sample_post_count": len(posts) - len(real_posts),
        "source_count": source_count,
        "breakout_count": len(breakouts),
        # Scored posts only. Taking the max across every post printed a
        # headline multiple derived from a baseline the app had already
        # rejected as unusable — "Biggest outlier 99.9x" above "0 scored".
        "top_multiple": max(
            (s["outlier_multiple"] for s in posts
             if s["outlier_multiple"] is not None),
            default=None,
        ),
        # Zero breakouts is a legitimate result — it means nothing cleared 5x
        # its group median — but shown bare it reads as a broken feature. These
        # let the UI say which it is.
        "scored_count": len(scoreable),
        "strong_count": sum(1 for s in scoreable if s["tier"] in ("breakout", "strong")),
        "no_engagement_count": sum(
            1 for s in real_posts if s["total_engagement"] == 0
        ),
    }


# How many cards one page of the feed holds.
#
# Sixty, and dropped to twenty-five for the images rather than for the memory.
# Ranking is computed from light rows and only the page carries its text, so
# the page size barely moves memory at all — measured at 0.55MB for sixty
# against 0.23MB for twenty-five, out of a ~15MB request on an 8,000-post
# account. A page of zero would still cost 15MB.
#
# What it does move is the first paint. Every card with a picture is a request
# to /img/<id>, and a miss there fetches from Facebook and downscales before
# it can answer — so sixty cards can mean sixty fetches occupying threads on a
# box that has twelve. Twenty-five is a screenful and a half, which is as much
# as anybody reads before paging anyway.
PAGE_SIZE = 25


# ---------------------------------------------------------------- pages


def _extension_connected(user_id):
    """True once the extension has talked to this account.

    Signup mints a key, so api_key_prefix is not evidence of an install. The
    extension records `connected` the first time it asks for one.
    """
    with db.get_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM funnel_events WHERE user_id = ? AND step = 'connected' LIMIT 1",
            (user_id,)).fetchone()
    return row is not None


def _has_remix(user_id):
    with db.get_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM remixes WHERE user_id = ? LIMIT 1", (user_id,)
        ).fetchone()
    return row is not None


def _next_step(user, scored):
    """The one thing this account should do next, or None when there isn't one.

    Derived from the database rather than from a tour the user clicks through,
    so it cannot claim a step is undone after they have done it, and it
    disappears on its own instead of needing to be dismissed.

    The existing empty state already handles "nothing captured at all". This
    covers the stretch after that, which had no guidance anywhere: posts are
    arriving, and nobody has said what they are for or what to do next. That
    is the gap a user described as not knowing the best way to use it.

    Ordered by what blocks what. There is no point suggesting a remix to
    somebody whose group cannot score yet.
    """
    if not user:
        return None

    real = [s for s in scored if not s["is_demo"]]
    # A key exists from the moment of signup. Installed means the extension
    # connected, or a real capture arrived, which implies the same thing.
    if not (_extension_connected(user["id"]) or real):
        return {
            "key": "connect",
            "title": "Connect the extension",
            "body": ("Install it, then open this dashboard once while signed in. "
                     "It picks up your key automatically."),
            "cta": "Add to Chrome",
            "href": url_for("go_store"),
            "scan_demo": False,
        }

    if not real:
        return {
            "key": "scan",
            "title": "Scan your first group",
            "body": ("Open a Facebook group you're in, find the Tallgrass panel "
                     "in the corner, and press Start. Scroll, or let it scroll, "
                     "and posts arrive here as they're read."),
            "cta": "How scanning works",
            "href": url_for("capture"),
            "scan_demo": True,
        }

    # Captured, but nothing can be scored yet — a median needs a sample.
    if not any(s["has_baseline"] for s in real):
        need = max(outliers.MIN_SAMPLE - sum(1 for s in real if s.get("engagement_read")), 1)
        return {
            "key": "more",
            "title": "Keep scanning: nothing can be scored yet",
            "body": (f"A group needs about {outliers.MIN_SAMPLE} posts with readable "
                     f"engagement before a median means anything. Roughly {need} more "
                     "and this feed starts ranking properly."),
            "cta": "See what each group needs",
            "href": url_for("groups"),
            "scan_demo": True,
        }

    # Scored, but the second half of the product has never been touched.
    with db.get_db() as conn:
        remixed = conn.execute(
            "SELECT 1 FROM remixes WHERE user_id = ? LIMIT 1", (user["id"],)
        ).fetchone()
    if not remixed:
        best = max((s for s in real if s.get("outlier_multiple")),
                   key=lambda s: s["outlier_multiple"], default=None)
        if best:
            return {
                "key": "remix",
                "title": f"Your top post beat its group by {best['outlier_multiple']}×",
                "body": ("Finding it is half of this. The other half is writing your "
                         "own version. Open it and generate variants built on the "
                         "same mechanic."),
                "cta": "Open it and remix",
                "href": url_for("post_detail", post_id=best["id"]),
                "scan_demo": False,
            }

    return None


def _first_run(user, scored):
    """Three steps a new account still has in front of it, or None when done.

    Same facts as _next_step, shown together so the first job is obvious:
    install from the store, scan one group, remix the first breakout. A step
    ticks off from the database. It is not a tour and there is nothing to
    dismiss. Signup minting a key does not count as an install.
    """
    if not user:
        return None
    real = [s for s in scored if not s["is_demo"]]
    installed = _extension_connected(user["id"]) or bool(real)
    scanned = bool(real)
    remixed = _has_remix(user["id"])
    if installed and scanned and remixed:
        return None

    best = max((s for s in real if s.get("outlier_multiple")),
               key=lambda s: s["outlier_multiple"], default=None)
    has_baseline = any(s.get("has_baseline") for s in real)
    if scanned and not has_baseline:
        remix_body = (
            "A group needs about %d posts with readable engagement before a "
            "median means anything. Keep scanning, then remix the post that "
            "beats its group." % outliers.MIN_SAMPLE)
    elif best:
        remix_body = ("Finding it is half of this. The other half is writing "
                      "your own version of the post that beat its group.")
    else:
        remix_body = ("Once a group can be scored, open the post that beat "
                      "its median and generate your own version.")

    steps = [
        {
            "key": "install",
            "title": "Install from the Chrome Web Store",
            "body": ("Add it to Chrome, then open this dashboard once while "
                     "signed in. It picks up your key automatically."),
            "done": installed,
            "cta": "Add to Chrome",
            "href": url_for("go_store"),
            "external": True,
        },
        {
            "key": "scan",
            "title": "Scan your first group",
            "body": ("Open a Facebook group you're in, find the Tallgrass panel "
                     "in the corner, and press Start. Scroll, and posts arrive "
                     "here as they're read."),
            "done": scanned,
            "cta": "How scanning works",
            "href": url_for("capture"),
            "external": False,
        },
        {
            "key": "remix",
            "title": "Remix your first breakout",
            "body": remix_body,
            "done": remixed,
            "cta": "Open it and remix" if best else None,
            "href": url_for("post_detail", post_id=best["id"]) if best else None,
            "external": False,
        },
    ]
    current = next((s["key"] for s in steps if not s["done"]), None)
    for step in steps:
        step["current"] = step["key"] == current
    return steps


@app.route("/")
def feed():
    """Signed in: the outlier feed. Signed out: the product page.

    Deliberately NOT login_required. The front door used to redirect a
    signed-out visitor to /login, so the first thing a stranger saw was a
    password box — a fine page for somebody who already has an account and a
    bad one for somebody deciding whether to get one. The route keeps its name
    because url_for("feed") is spread across every template.
    """
    if not auth.current_user():
        return landing()

    tier_filter = request.args.get("tier", "all")
    show_samples = request.args.get("samples") == "1"

    # Posts only.
    #
    # Facebook previews one or two replies per post, chosen by "Most
    # relevant". Ranking those produced a "top comment" out of two samples
    # drawn from a hundred and ninety five by somebody else's algorithm.
    # Comment capture is gone; any comment rows still in the database are
    # from older versions and are shown on their post's page as what they
    # are — a partial preview — rather than ranked.
    kind = "post"

    # Ranked from the light rows: every count, filter and sort below reads
    # only scoring output, so the words are not needed to work out what goes
    # on the page or in what order. They are fetched for the page itself.
    scored = _scored_light()

    real_count = sum(1 for s in scored if not s["is_demo"])

    # What broke out since the last look.
    #
    # Read before anything is written, from the scoring pass above rather than
    # a query of its own. The mark then advances only as far as the newest post
    # actually announced - see since.py for why that is not "now".
    mark = sage.get_setting(since.MARK)
    fresh = since.whats_new(scored, mark)
    if fresh["watermark"]:
        sage.set_setting(since.MARK, fresh["watermark"])
    elif not mark:
        # First visit. The mark starts here so the next one has something to be
        # relative to, and nothing is announced now: a card naming forty-seven
        # posts to somebody who has just arrived is noise.
        sage.set_setting(since.MARK, since.now_mark())
    fresh_items = _hydrate(fresh["items"]) if fresh["items"] else []

    # The moment the product has shown them what it is for, on their own posts.
    if real_count and any(not s["is_demo"] and s["tier"] in ("breakout", "strong")
                          for s in scored):
        funnel.record(_uid(), "outlier_seen")

    # Everything of this kind, scored or not. Requiring a baseline here is
    # what made the feed useless: hundreds of captured posts sat in the
    # database while the page said "nothing in this band". Unscored posts are
    # ranked by whatever signal they carry and labelled with which one, which
    # is more honest than hiding them and far more useful.
    visible = [s for s in scored if (s.get("item_type") or "post") == kind]

    # Once there are real captures, sample posts stop being helpful and start
    # being noise you have to mentally filter — so hide them by default.
    if real_count and not show_samples:
        visible = [s for s in visible if not s["is_demo"]]
    if tier_filter != "all":
        visible = [s for s in visible if s["tier"] == tier_filter]

    scored_visible = sum(1 for s in visible if s["has_baseline"])

    # Paged, not truncated. The feed used to render visible[:60] and say
    # nothing about it, so 86 captured posts showed 60 cards and the page
    # looked like that was all of them.
    total_visible = len(visible)
    page = max(1, request.args.get("page", type=int) or 1)
    page_count = max(1, -(-total_visible // PAGE_SIZE))
    page = min(page, page_count)
    start = (page - 1) * PAGE_SIZE
    # The only rows that need their text.
    page_items = _hydrate(visible[start:start + PAGE_SIZE])

    # Counted over what is actually on this page, so the divider's number and
    # the cards under it agree.
    scored_here = sum(1 for s in page_items if s["has_baseline"])
    unscored_here = len(page_items) - scored_here

    return render_template(
        "feed.html",
        posts=page_items,
        # The card at the top. `since_mark` is what it was before this request
        # moved it, so the card can say how long it has been.
        fresh=fresh,
        fresh_items=fresh_items,
        since_mark=mark,
        stats=_global_stats(scored),
        tier_filter=tier_filter,
        tier_labels=outliers.TIER_LABELS,
        has_data=bool(scored),
        first_run=_first_run(auth.current_user(), scored),
        next_step=_next_step(auth.current_user(), scored),
        real_count=real_count,
        sample_count=len(scored) - real_count,
        show_samples=show_samples,
        # Distinguishes "nothing captured" from "captured, but not enough of
        # any one group to score" — completely different problems.
        unscored_count=sum(1 for s in scored if not s["has_baseline"]),
        # How much of what's on screen is actually scored, so the page can say
        # which ranking is in force instead of implying every row is a multiple.
        scored_visible=scored_here,
        unscored_visible=unscored_here,
        total_scored=scored_visible,
        total_unscored=total_visible - scored_visible,
        page=page,
        page_count=page_count,
        page_size=PAGE_SIZE,
        total_visible=total_visible,
        range_start=start + 1 if page_items else 0,
        range_end=start + len(page_items),
        rank_basis_labels=outliers.RANK_BASIS_LABELS,
        version=APP_VERSION,
        active="feed",
    )


def _sources_with_stats():
    """Sources plus their stats and whether they're sample data.

    is_demo is carried through so the UI can mark generated posts as such —
    mixing invented sample content into the same feed as real captures with
    no visible distinction is actively misleading.
    """
    user = auth.current_user()
    user_id = user["id"] if user else -1

    with db.get_db() as conn:
        sources = [dict(r) for r in conn.execute(
            """
            SELECT s.*,
                   COUNT(p.id) AS post_count,
                   SUM(CASE WHEN p.is_demo = 1 THEN 1 ELSE 0 END) AS demo_count
            FROM sources s LEFT JOIN posts p ON p.source_id = s.id
            WHERE s.user_id = ?
            GROUP BY s.id ORDER BY s.last_capture DESC
            """, (user_id,)
        ).fetchall()]

    # One light query for every post this account has, split by source here,
    # rather than a fetch-and-score per source.
    #
    # It used to call _fetch_posts per source — which pulls p.*, two joins and
    # a saved-count subquery per row — and then source_stats, which scores
    # again. Twenty groups meant twenty-one scoring passes over the same data
    # and the page took 2.3 seconds at twenty thousand posts. The numbers are
    # identical: scoring groups by source internally, so scoring one source's
    # rows alone and scoring all of them and reading one source's back are the
    # same arithmetic, and none of it ever looks at a post's words.
    by_source = {}
    for row in _scoring_rows(user_id=user_id):
        by_source.setdefault(row["source_id"], []).append(row)

    for source in sources:
        source["is_demo"] = bool(source["demo_count"])
        posts = by_source.get(source["id"]) or []
        source["stats"] = outliers.source_stats(posts) if posts else None
        # The newest post actually captured from here, which is what decides
        # whether a room is quiet. Measured off the POSTS, never off the last
        # scan: a group nobody has scanned in a month is not thereby dead.
        newest = max((p.get("posted_at") or "" for p in posts), default="")
        source["newest"] = newest or None
        source["verdict"] = rating.of(source, source["stats"], newest or None)

    # Real captures first, newest first. Sample data is a demonstration and
    # should never sit above the group the user just scanned.
    sources.sort(key=lambda s: (s["is_demo"], s["last_capture"] or ""), reverse=False)
    sources.sort(key=lambda s: s["is_demo"])
    real = [s for s in sources if not s["is_demo"]]
    demo = [s for s in sources if s["is_demo"]]
    real.sort(key=lambda s: s["last_capture"] or "", reverse=True)
    return real + demo


@app.route("/groups")
@auth.login_required
def groups():
    """The list, or one source by its Facebook id.

    The extension knows a source by its Facebook id and nothing else — it has
    no idea what row it became here. `?source=` lets it point at the page for
    the thing somebody just scanned without having to learn our ids.

    A miss falls through to the list rather than 404ing: the likeliest reason
    is that the batch is still in flight, and the list is where they were
    going anyway.
    """
    fb_id = request.args.get("source")
    if fb_id:
        with db.get_db() as conn:
            row = conn.execute(
                "SELECT id FROM sources WHERE fb_id = ? AND user_id = ?",
                (fb_id, _uid())).fetchone()
        if row:
            return redirect(url_for("group_detail", source_id=row["id"]))

    sources = _sources_with_stats()
    # Worst first, and only rooms with a real verdict — "can't tell yet" is
    # never quietly sorted in at the bottom as though it were bad news.
    leaving = [s for s in sources
               if not s["is_demo"] and (s.get("verdict") or {}).get("leave")]
    leaving.sort(key=lambda s: (s["verdict"]["numbers"].get("baseline") or 0))
    # What this account holds, so "am I keeping too much" has an answer and the
    # Delete button on each card reads as housekeeping rather than damage. The
    # 4KB is measured, not guessed — see db.biggest_accounts.
    real_posts = sum((s["post_count"] or 0) - (s["demo_count"] or 0) for s in sources)
    return render_template(
        "groups.html",
        sources=sources,
        held={
            "posts": real_posts,
            "sources": sum(1 for s in sources if not s["is_demo"]),
            "mb": max(round(real_posts * 4096 / 1048576, 1), 0.1) if real_posts else 0,
        },
        retention_months=billing.RETENTION_MONTHS,
        leaving=leaving,
        bands=rating.tally([s["verdict"] for s in sources
                            if not s["is_demo"] and s.get("verdict")]),
        band_labels=rating.LABELS,
        stale_days=rating.STALE_DAYS,
        version=APP_VERSION,
        active="groups",
    )


@app.route("/sage")
@auth.login_required
def sage_page():
    """Chat with Sage, the built-in analyst."""
    with db.get_db() as conn:
        history = [dict(r) for r in conn.execute(
            "SELECT role, content FROM sage_messages WHERE user_id = ? "
            "ORDER BY id ASC LIMIT 60", (_uid(),)
        ).fetchall()]

    config = sage.get_config()
    return render_template(
        "sage.html",
        history=history,
        configured=config["has_key"],
        provider=config["provider"],
        key_source=config["key_source"],
        suggested=sage.SUGGESTED,
        version=APP_VERSION,
        active="sage",
    )


@app.route("/ideas")
@auth.login_required
def ideas_page():
    """Kept as a redirect, because links to it exist in the wild.

    Post ideas was a strict subset of Write: the same engine, without the hook
    picker, the steer or the streaming. It was not even in the nav — reachable
    only from a button on Groups and from the extension. Two pages doing one
    job means the features you get depend on which one you opened, so there is
    one.
    """
    source_id = request.args.get("source_id", type=int)
    fb_id = request.args.get("source")
    if source_id:
        return redirect(url_for("write_page", source_id=source_id))
    if fb_id:
        return redirect(url_for("write_page", source=fb_id))
    return redirect(url_for("write_page"))


@app.route("/write")
@auth.login_required
def write_page():
    """One place to write, with every choice backed by this account's own data.

    Replaces asking the writer to describe their audience, pick from a wall of
    post types and choose a hook off a list somebody wrote once. The group is
    the audience, the pattern is measured, and the openings on offer are the
    ones that actually beat this group's median — with the number attached.
    """
    source_id = request.args.get("source_id", type=int)
    fb_id = request.args.get("source")

    with db.get_db() as conn:
        if fb_id:
            row = conn.execute(
                "SELECT * FROM sources WHERE fb_id = ? AND user_id = ?",
                (fb_id, _uid())).fetchone()
        elif source_id:
            row = conn.execute(
                "SELECT * FROM sources WHERE id = ? AND user_id = ?",
                (source_id, _uid())).fetchone()
        else:
            row = None

    sources = [s for s in _sources_with_stats()
               if s["stats"] and s["stats"]["has_baseline"]]

    # Default to the group with the most to teach, so the page is useful on
    # arrival rather than asking a question before it shows anything.
    source = dict(row) if row else (
        dict(sources[0]) if len(sources) == 1 else None)

    scored = []
    if source:
        scored = [p for p in outliers.score_posts(
            _fetch_posts(source_id=source["id"])) if p["has_baseline"]]
        scored.sort(key=lambda p: p["outlier_multiple"] or 0, reverse=True)

    return render_template(
        "write.html",
        source=source,
        sources=sources,
        scored_count=len(scored),
        top_posts=scored[:6],
        # Which of those posts left something to echo, so the graphic button
        # follows the selection rather than the page.
        graphic_briefs={p["id"] for p in scored[:6]
                        if remix.original_graphic_brief(p)},
        hook_set=hooks.for_source(scored),
        shape_labels=hooks.SHAPE_LABELS,
        has_brand=sage.has_brand(),
        configured=sage.is_configured(),
        version=APP_VERSION,
        active="write",
    )


def _ai_gate(kind):
    """Check, then record, one owner-funded generation. Returns None or a 402.

    One place, so a new AI endpoint cannot quietly be added without a ceiling
    — which is exactly how all four of them ended up without one.
    """
    user = auth.current_user()
    source = sage.get_config().get("key_source")
    allowed, reason = billing.ai_allowed(user, source)
    if not allowed:
        return jsonify({"ok": False, "error": reason, "upgrade": True}), 402
    if source == "environment":
        # The row id rides on `g` so the provider call downstream can attach
        # what it cost without every function in the chain having to pass it
        # along. aicost.note does nothing when it is absent, which is the case
        # for anybody spending their own key.
        g.ai_usage_id = db.record_ai_call(user["id"], kind)
    return None


@app.route("/api/write/stream", methods=["POST"])
@auth.login_required
def api_write_stream():
    """Write, with each finished post arriving as it is finished.

    The model returns one JSON object, so there is nothing readable in its raw
    tokens — but the array inside it is written in order. Each element is
    forwarded the moment its closing brace lands, which turns forty seconds of
    spinner into a page that fills in.
    """
    blocked = _ai_gate("write")
    if blocked:
        return blocked
    body = request.get_json(silent=True) or {}
    mode = body.get("mode")
    hook = (body.get("hook") or "").strip()[:200]
    instructions = (body.get("instructions") or "").strip()[:600]

    if mode == "beat":
        post_id = body.get("post_id")
        post, scored = _scored_post(post_id)
        if not post:
            return jsonify({"ok": False, "error": "Post not found"}), 404

        if hook:
            instructions = (
                'Open with this exact line, or something very close to it: '
                '"%s"\n%s' % (hook, instructions)).strip()

        events = remix.remix_post_stream(
            post, angles=body.get("angles") or None, instructions=instructions,
            # Anything unrecognised becomes the default, which is "another post
            # like this one" — the safe answer for a client that did not say.
            mode=remix.clean_mode(body.get("mode")))
        saved_post_id = post_id

    else:
        source_id = body.get("source_id")
        with db.get_db() as conn:
            row = conn.execute(
                "SELECT * FROM sources WHERE id = ? AND user_id = ?",
                (source_id, _uid())).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Group not found"}), 404

        scored = [p for p in outliers.score_posts(
            _fetch_posts(source_id=source_id)) if p["has_baseline"]]
        if not scored:
            return jsonify({
                "ok": False,
                "error": "This group has no scored posts yet. It needs 8+ "
                         "posts with engagement before there's a pattern.",
            }), 400

        events = sage.generate_ideas_stream(
            row["name"], scored, hook=hook, instructions=instructions)
        saved_post_id = None

    uid = _uid()

    def stream():
        result = None
        try:
            for event in events:
                if event["type"] == "done":
                    result = event["result"]
                yield "data: " + json.dumps(event) + "\n\n"
        finally:
            # Written after the stream, not during: the reader has already
            # seen it, so it belongs in the history whether or not they
            # stayed on the page.
            if result and saved_post_id:
                with db.get_db() as conn:
                    conn.execute(
                        "INSERT INTO remixes (post_id, user_id, angle, output, model) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (saved_post_id, uid, "write", json.dumps(result), remix.MODEL))

    return Response(
        stream_with_context(stream()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/sage", methods=["POST"])
@auth.login_required
def api_sage():
    body = request.get_json(silent=True) or {}
    question = (body.get("message") or "").strip()
    if not question:
        return jsonify({"ok": False, "error": "Ask something first"}), 400

    # Replay recent turns so follow-ups ("why that one?") have their referent.
    with db.get_db() as conn:
        prior = [dict(r) for r in conn.execute(
            "SELECT role, content FROM sage_messages WHERE user_id = ? "
            "ORDER BY id DESC LIMIT 12", (_uid(),)
        ).fetchall()][::-1]

    messages = [{"role": m["role"], "content": m["content"]} for m in prior]
    messages.append({"role": "user", "content": question})

    answer, error = sage.ask(messages)
    if error:
        return jsonify({"ok": False, "error": error}), 400

    with db.get_db() as conn:
        conn.execute("INSERT INTO sage_messages (user_id, role, content) "
                     "VALUES (?, 'user', ?)", (_uid(), question))
        conn.execute("INSERT INTO sage_messages (user_id, role, content) "
                     "VALUES (?, 'assistant', ?)", (_uid(), answer))

    return jsonify({"ok": True, "answer": answer})


@app.route("/api/sage/stream", methods=["POST"])
@auth.login_required
def api_sage_stream():
    """Same answer as /api/sage, delivered as it is written.

    Sage used to sit behind a spinner for the length of a whole Opus response.
    The words exist long before the request finishes, so they are sent as they
    arrive instead of being held back until the last one.
    """
    blocked = _ai_gate("sage")
    if blocked:
        return blocked
    body = request.get_json(silent=True) or {}
    question = (body.get("message") or "").strip()
    if not question:
        return jsonify({"ok": False, "error": "Ask something first"}), 400

    uid = _uid()
    with db.get_db() as conn:
        prior = [dict(r) for r in conn.execute(
            "SELECT role, content FROM sage_messages WHERE user_id = ? "
            "ORDER BY id DESC LIMIT 12", (uid,)
        ).fetchall()][::-1]

    messages = [{"role": m["role"], "content": m["content"]} for m in prior]

    # "Make me a graphic for the bee post" used to get a written concept and no
    # graphic. The generator has existed all along, behind a button on a post;
    # nothing connected it to the one place people actually ask for things.
    #
    # Two parts. The answer is asked to be a caption rather than a concept, and
    # the stream ends with an event telling the page what to draw. The drawing
    # itself goes through /api/graphic like every other graphic in the app, so
    # it is gated, costed and reported in exactly one place.
    drawing = sage.wants_picture(question)
    messages.append({
        "role": "user",
        "content": (question + "\n\n" + sage.PICTURE_NOTE) if drawing else question,
    })

    def events():
        parts = []
        failed = False
        try:
            for event in sage.ask_stream(messages):
                if event["type"] == "delta":
                    parts.append(event["text"])
                if event["type"] == "error":
                    failed = True
                yield "data: " + json.dumps(event) + "\n\n"

            # Only on a clean finish, and never from the finally below: a reader
            # who closed the tab must not be charged for a picture nobody will
            # see. An answer that errored has nothing to illustrate.
            if drawing and not failed and parts:
                # The answer carries its own image brief on a last SCENE line.
                # That brief is the subject, because the sentences above it are
                # a caption and a caption describes no scene.
                _prose, scene = sage.split_picture_brief("".join(parts))
                yield "data: " + json.dumps({
                    "type": "picture",
                    # The operator's own sentence, and ONLY as a fallback for a
                    # model that wrote no brief.
                    #
                    # It must not be sent as art direction when there is a
                    # brief. _graphic_prompt puts instructions first, under
                    # "follow these exactly, where they conflict they win" - so
                    # "make me a graphic for the Vibe Coding group" outranked
                    # every rule about showing a real specific scene, while
                    # containing no art direction at all. That is what made
                    # these generic.
                    "ask": "" if scene else question[:600],
                    "body": (scene or "".join(parts))[:2000],
                    "configured": remix.graphic_configured(),
                }) + "\n\n"
        finally:
            # Runs on a clean finish AND on a cancelled request, where Flask
            # closes this generator. Whatever the reader actually saw is what
            # gets stored, so the transcript never disagrees with the screen.
            answer = "".join(parts)
            if drawing:
                answer = sage.split_picture_brief(answer)[0]
            if answer:
                with db.get_db() as conn:
                    conn.execute(
                        "INSERT INTO sage_messages (user_id, role, content) "
                        "VALUES (?, 'user', ?)", (uid, question))
                    conn.execute(
                        "INSERT INTO sage_messages (user_id, role, content) "
                        "VALUES (?, 'assistant', ?)", (uid, answer))

    return Response(
        stream_with_context(events()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # Render sits behind a buffering proxy that would hold the whole
            # response and hand it over at the end — which is exactly the
            # behaviour this endpoint exists to avoid.
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/api/sage/clear", methods=["POST"])
@auth.login_required
def api_sage_clear():
    with db.get_db() as conn:
        conn.execute("DELETE FROM sage_messages WHERE user_id = ?", (_uid(),))
    return jsonify({"ok": True})


@app.route("/api/sage/config", methods=["POST"])
@auth.login_required
def api_sage_config():
    body = request.get_json(silent=True) or {}
    provider = body.get("provider")
    key = (body.get("key") or "").strip()
    model = (body.get("model") or "").strip()

    if provider not in ("anthropic", "openai"):
        return jsonify({"ok": False, "error": "Pick anthropic or openai"}), 400

    sage.set_setting("ai_provider", provider)
    if model:
        sage.set_setting("ai_model", model)
    # An empty key means "leave the stored one alone" rather than "erase it",
    # so re-saving the provider doesn't silently wipe a working key.
    if key:
        sage.set_setting("ai_key_" + provider, key)

    config = sage.get_config()
    return jsonify({
        "ok": True,
        "provider": config["provider"],
        "has_key": config["has_key"],
        "key_source": config["key_source"],
        "model": config["model"],
    })


@app.route("/api/brand", methods=["POST"])
@auth.login_required
def api_brand():
    """Save the operator's brand profile — used by Sage and the graphic prompt."""
    sage.set_brand(request.get_json(silent=True) or {})
    return jsonify({"ok": True, "has_brand": sage.has_brand()})


@app.route("/api/reply-kit", methods=["POST"])
@auth.login_required
def api_reply_kit():
    """Save the facts reply and message drafts may use instead of [blanks]."""
    sage.set_kit(request.get_json(silent=True) or {})
    return jsonify({"ok": True, "has_kit": bool(sage.kit_summary())})


@app.route("/settings")
@auth.login_required
def settings():
    # Four counts, not a scoring pass.
    #
    # This called _sources_with_stats(), which reads every post in the account,
    # scores all of them grouped by source and item type, and issues a verdict
    # per source - to add up four integers for the counters at the top. It made
    # Settings the slowest page in the app, slower than the feed, which at
    # least has something to show for the work. The table that needed the stats
    # moved to Groups; the call stayed behind.
    uid = _uid()
    with db.get_db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS posts, "
            "       COALESCE(SUM(CASE WHEN is_demo = 1 THEN 1 ELSE 0 END), 0) AS demo "
            "FROM posts WHERE user_id = ?", (uid,)).fetchone()
        source_count = conn.execute(
            "SELECT COUNT(*) FROM sources WHERE user_id = ?", (uid,)).fetchone()[0]
    return render_template(
        "settings.html",
        totals={
            "posts": row["posts"],
            "demo": row["demo"],
            "real": row["posts"] - row["demo"],
            "sources": source_count,
        },
        sage_config=sage.get_config(),
        anthropic_model=sage.ANTHROPIC_MODEL,
        openai_model=sage.OPENAI_MODEL,
        brand=sage.get_brand(),
        kit=sage.get_kit(),
        mine=mine.summary(_uid()),
        # The same link the emails carry. A plain link rather than a toggle
        # calling an endpoint: it reuses the one page that already does this
        # job, including the undo, and adds no JavaScript to a page whose
        # every other control has some.
        email_optout=bool((auth.current_user() or {}).get("email_optout")),
        unsubscribe_token=outreach.unsubscribe_token(_uid()),
        version=APP_VERSION,
        active="settings",
    )


@app.route("/groups/<int:source_id>")
@auth.login_required
def group_detail(source_id):
    with db.get_db() as conn:
        source = conn.execute(
            "SELECT * FROM sources WHERE id = ? AND user_id = ?",
            (source_id, _uid()),
        ).fetchone()
    if not source:
        return render_template("404.html", version=APP_VERSION), 404

    # Posts only, same reason as the feed. This page used to list posts and
    # comments in one stream under a heading that counted only the posts, so
    # a 25-post group rendered 31 cards.
    posts = _fetch_posts(source_id=source_id)
    scored = outliers.score_posts(posts)
    visible = [s for s in scored if (s.get("item_type") or "post") == "post"]

    blades, meadow_width = _meadow(visible)

    return render_template(
        "group_detail.html",
        source=dict(source),
        posts=visible,
        blades=blades,
        meadow_width=meadow_width,
        stats=outliers.source_stats(posts) if posts else None,
        # What works in THIS group, from this group's own measured posts. Built
        # from the already-fetched rows, so the page pays nothing for it.
        patterns=patterns.findings(posts),
        min_per_side=patterns.MIN_PER_SIDE,
        tier_labels=outliers.TIER_LABELS,
        version=APP_VERSION,
        active="groups",
    )


BLADE_STEP = 7          # horizontal gap between stalks
BLADE_MAX_H = 108       # tallest a blade may grow, inside a 150 tall canvas
BLADE_MIN_H = 7         # a scored post is never invisible


def _meadow(scored):
    """Turn scored posts into blades of grass standing on the median.

    Height is the multiple on a log scale. Linear would make one 60x post a
    skyscraper beside a field of stubble, which hides exactly the comparison
    this is drawn for — how the merely-good posts differ from each other.
    Doubling the multiple adds a fixed amount of height instead.

    Only posts with a baseline get a blade. Without one there is no multiple,
    so a stalk would be asserting a height the app cannot stand behind.
    """
    ranked = [s for s in scored
              if s.get("has_baseline") and s.get("outlier_multiple")]
    if not ranked:
        return [], 0

    # Oldest on the left, so the field reads left to right like the group did.
    ranked.sort(key=lambda s: (s.get("posted_at") or "", s["id"]))

    tallest = max(s["outlier_multiple"] for s in ranked)
    ceiling = math.log2(max(tallest, 2))

    blades = []
    for i, post in enumerate(ranked):
        share = math.log2(max(post["outlier_multiple"], 1) + 1) / (ceiling + 1)
        height = round(BLADE_MIN_H + share * (BLADE_MAX_H - BLADE_MIN_H), 1)

        body = (post.get("body") or "").strip()
        label = (body[:60] + "…") if len(body) > 60 else (body or "no caption")

        blades.append({
            "id": post["id"],
            "x": 6 + i * BLADE_STEP,
            "height": height,
            # Alternating lean, so a row of equal posts still looks like grass
            # rather than a comb.
            "lean": (2.2 if i % 2 else -2.2) + (0.9 if i % 3 == 0 else 0),
            "multiple": post["outlier_multiple"],
            "breakout": post.get("tier") == "breakout",
            "label": label,
        })

    return blades, 12 + len(blades) * BLADE_STEP


@app.route("/post/<int:post_id>")
@auth.login_required
def post_detail(post_id):
    # Score against the full set so the multiple matches what the feed showed.
    post, scored = _scored_post(post_id)
    if not post:
        return render_template("404.html", version=APP_VERSION), 404

    # A comment on its own is close to meaningless — what it replied to is
    # the point. Comments were opening a page that showed the reply and
    # nothing else, with no way to reach the post it belonged to.
    parent = None
    replies = []
    if (post.get("item_type") or "post") == "comment":
        if post.get("parent_fb_id"):
            parent = next((s for s in scored
                           if s["fb_post_id"] == post["parent_fb_id"]), None)
    else:
        replies = sorted(
            (s for s in scored
             if (s.get("item_type") or "post") == "comment"
             and s.get("parent_fb_id") == post["fb_post_id"]),
            key=lambda s: s["weighted_engagement"], reverse=True,
        )

    with db.get_db() as conn:
        remix_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM remixes WHERE post_id = ? AND user_id = ? "
            "ORDER BY created_at DESC", (post_id, _uid()),
        ).fetchall()]

    for row in remix_rows:
        try:
            row["parsed"] = json.loads(row["output"])
        except (json.JSONDecodeError, TypeError):
            row["parsed"] = None

    return render_template(
        "post_detail.html",
        post=post,
        parent=parent,
        replies=replies,
        remixes=remix_rows,
        angles=remix.ANGLES,
        remix_modes=[(key, remix.MODE_LABELS[key]) for key in remix.MODES],
        remix_default_mode=remix.DEFAULT_MODE,
        remix_ready=remix.is_configured(),
        # Whether this post's graphic left us anything to echo. None means no
        # words were read from the image and no description was captured, so
        # there is nothing to be "like" and the option is not offered.
        graphic_brief=remix.original_graphic_brief(post) is not None,
        # The same hook picker Write offers, from this post's own source — so
        # the two doorways to remixing carry the same features.
        hook_set=hooks.for_source(
            [s for s in scored
             if s["source_id"] == post["source_id"] and s["has_baseline"]]),
        shape_labels=hooks.SHAPE_LABELS,
        tier_labels=outliers.TIER_LABELS,
        version=APP_VERSION,
        active="feed",
    )


@app.route("/library")
@auth.login_required
def library():
    with db.get_db() as conn:
        saved_ids = [r["post_id"] for r in conn.execute(
            "SELECT post_id FROM saved WHERE user_id = ? ORDER BY created_at DESC",
            (_uid(),)
        ).fetchall()]
        remix_count = conn.execute(
            "SELECT COUNT(*) AS n FROM remixes WHERE user_id = ?", (_uid(),)
        ).fetchone()["n"]

    scored = _scored_light()
    by_id = {s["id"]: s for s in scored}
    # Only what is actually saved gets its text — the rest was needed for the
    # medians and nothing else.
    saved_posts = _hydrate([by_id[i] for i in saved_ids if i in by_id])

    return render_template(
        "library.html",
        posts=saved_posts,
        remix_count=remix_count,
        tier_labels=outliers.TIER_LABELS,
        version=APP_VERSION,
        active="library",
    )


def _diagnosis():
    """Everything needed to answer "is capture actually working right now".

    Built because answering that took a whole day once. Each check reports a
    state and the thing to do about it, so a scan that is quietly going
    nowhere is one page away from an explanation instead of a guess.
    """
    user = auth.current_user()
    checks = []

    with db.get_db() as conn:
        last = conn.execute(
            """
            SELECT c.created_at, c.post_count, c.new_count, s.name AS source_name
            FROM captures c LEFT JOIN sources s ON s.id = c.source_id
            WHERE c.user_id = ? ORDER BY c.created_at DESC LIMIT 1
            """, (user["id"],)
        ).fetchone()
        week = conn.execute(
            """
            SELECT COUNT(*) AS n FROM posts
            WHERE user_id = ? AND is_demo = 0
              AND captured_at >= datetime('now', '-7 days')
            """, (user["id"],)
        ).fetchone()["n"]
        total = conn.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE user_id = ? AND is_demo = 0",
            (user["id"],),
        ).fetchone()["n"]

    # An account key exists at all. Without one the extension cannot post,
    # and the failure surfaces on the page as a bare 401.
    checks.append({
        "name": "Account key",
        "ok": bool(user.get("api_key_prefix")),
        "detail": ("Issued. The extension picks it up automatically"
                   if user.get("api_key_prefix")
                   else "None issued. Open the Capture page while signed in."),
    })

    # Metering is the quiet one. A capped account is refused at ingest, so the
    # extension shows posts captured and nothing delivered, with the reason
    # buried in a panel.
    allowed, reason = billing.capture_allowed(user)
    if billing.is_admin(user):
        meter = "Owner: never metered"
    elif billing.is_pro(user):
        meter = "Pro: unlimited capture"
    else:
        meter = f"Free: {total:,} of {billing.FREE_LIMITS['posts']:,} posts stored"
    checks.append({
        "name": "Plan",
        "ok": bool(allowed),
        "detail": reason or meter,
    })

    # Something arrived, and when. A scan that reports sending while this
    # stays still is not sending.
    if last:
        checks.append({
            "name": "Last capture received",
            "ok": True,
            "detail": (f"{last['post_count']} posts from "
                       f"{last['source_name'] or 'a source'}: {age_of(last['created_at'])}"),
        })
    else:
        checks.append({
            "name": "Last capture received",
            "ok": False,
            "detail": "Nothing has ever arrived. Run a scan with the extension open.",
        })

    checks.append({
        "name": "Storage",
        "ok": not db.storage_is_ephemeral(),
        "detail": ("Captures survive restarts"
                   if not db.storage_is_ephemeral()
                   else "This host resets on deploy. Captures will be lost."),
    })

    return {"checks": checks, "week": week, "total": total,
            "endpoint": request.url_root.rstrip("/")}


def age_of(stamp):
    """'4 minutes ago', from a stored UTC timestamp."""
    if not stamp:
        return "never"
    try:
        then = datetime.fromisoformat(str(stamp).replace("Z", ""))
    except ValueError:
        return str(stamp)
    seconds = max(0, (datetime.utcnow() - then).total_seconds())
    for limit, div, word in ((60, 1, "second"), (3600, 60, "minute"),
                             (86400, 3600, "hour")):
        if seconds < limit:
            n = int(seconds // div) or 1
            return f"{n} {word}{'' if n == 1 else 's'} ago"
    n = int(seconds // 86400)
    return f"{n} day{'' if n == 1 else 's'} ago"


@app.route("/diagnostics")
@auth.login_required
def diagnostics():
    import capture_health

    # Evaluated on this page view rather than on a schedule, because there is
    # no scheduler. The alert is global and throttled to one per day per shape
    # of failure, so an admin opening Health is what makes the check run — and
    # an admin opening Health is exactly when it should.
    try:
        capture_health.check_and_alert()
    except Exception:            # never let monitoring take out the page
        app.logger.exception("capture health check failed")

    user = auth.current_user()
    return render_template(
        "diagnostics.html", version=APP_VERSION, active="diagnostics",
        health=capture_health.report(user["id"] if user else None),
        **_diagnosis(),
    )


@app.route("/capture")
@auth.login_required
def capture():
    with db.get_db() as conn:
        recent = [dict(r) for r in conn.execute(
            """
            SELECT c.*, s.name AS source_name
            FROM captures c LEFT JOIN sources s ON s.id = c.source_id
            WHERE c.user_id = ?
            ORDER BY c.created_at DESC LIMIT 10
            """, (_uid(),)
        ).fetchall()]

    return render_template(
        "capture.html",
        recent_captures=recent,
        # Absolute path to the folder Chrome should load, so the user can copy
        # it rather than hunting for it.
        extension_path=os.path.join(os.path.dirname(os.path.abspath(__file__)), "extension"),
        extension_version=_extension_version(),
        # The hand-install route stops being a curiosity and becomes the point
        # exactly while these two differ, so the page is told both numbers and
        # decides what to say from them.
        store_version=EXTENSION_STORE_VERSION,
        extension_ahead=_extension_ahead_of_store(),
        is_local=_is_local_dashboard(),
        has_data=db.has_any_posts(_uid()),
        # The name filter moved here from Settings: it is a rule about how
        # scanning behaves, not a personal detail.
        version=APP_VERSION,
        active="capture",
    )


@app.route("/favicon.ico")
def favicon_ico():
    """Browsers request this path whether or not a page links it."""
    return send_from_directory(
        app.static_folder, "favicon.ico", mimetype="image/vnd.microsoft.icon")


@app.route("/apple-touch-icon.png")
def apple_touch_icon():
    return send_from_directory(
        app.static_folder, "apple-touch-icon.png", mimetype="image/png")


@app.route("/go/store")
def go_store():
    """The Add to Chrome button, counted on its way out to the store.

    A plain link to the store left no trace, so "never installed" could not be
    split into "never tried" and "tried and it did not take". Signed-out
    visitors are redirected and not counted: there is no account to attach
    the click to. Signed-in clicks are counted, same as before.
    """
    user = auth.current_user()
    if user:
        funnel.record(user["id"], "store_click")
    return redirect(EXTENSION_STORE_URL)


# ---------------------------------------------------------------- pipeline


# The /pipeline route was here: it set a stage, a note or a snooze on a comment
# or a chat. Its controls were rendered only on the Comments and Messages pages,
# so nothing has reached it since those were removed. Taken out rather than left
# authenticated and callable with no caller.


# ------------------------------------------------- answering people: removed
#
# Today, Comments and Messages are gone. Answering comments and DMs is work
# Facebook already carries - its notifications, its apps, its inbox - and a
# second place to do it was a second place to check, always a little behind the
# first. This app ranks posts against their own group's median, which is the
# thing nothing else does.
#
# The paths answer with a redirect rather than a 404, and the /api/ endpoints
# under them keep working on purpose: see the module note in today.py.


@app.route("/today")
@app.route("/comments")
@app.route("/messages")
@auth.login_required
def replies_removed():
    """The pages for answering people. Removed; they land on the Feed."""
    return redirect(url_for("feed"))


def _panel_queue(_user_id):
    """Always empty now.

    The panel asks for this every minute, so answering with nothing empties its
    reply queue and clears the icon badge on every build already installed -
    without waiting for a store release. The shape is unchanged because an
    older panel reads these three keys by name.
    """
    return jsonify({"ok": True, "entries": [], "waiting_total": 0,
                    "messenger_ai": False})


@app.route("/api/today", methods=["POST", "OPTIONS"])
def api_today():
    """Who is waiting, for the reply queue in the extension's panel."""
    if request.method == "OPTIONS":
        return "", 204
    api_user = _api_user()
    if not api_user:
        return jsonify({"ok": False, "error": "Invalid or missing API key"}), 401
    return _panel_queue(api_user["id"])


@app.route("/api/today/done", methods=["POST", "OPTIONS"])
def api_today_done():
    """Set someone aside from the panel. Returns the queue as it now stands."""
    if request.method == "OPTIONS":
        return "", 204
    api_user = _api_user()
    if not api_user:
        return jsonify({"ok": False, "error": "Invalid or missing API key"}), 401
    body = request.get_json(silent=True) or {}
    try:
        if body.get("kind") == "comment":
            comments.set_status(api_user["id"], int(body.get("id")), "done")
        elif body.get("kind") == "message":
            messages.set_status(api_user["id"], int(body.get("id")), "done")
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Nothing to mark done"}), 400
    return _panel_queue(api_user["id"])


# The Comments page's own buttons - status, forget, draft - went with it.
# /api/comments below still receives from the extension.


@app.route("/api/comments", methods=["POST", "OPTIONS"])
def api_comments():
    """One read of one post's comments, from the extension.

    Authenticated by API key for the same reason capture is: it is called from
    the extension, and ambient browser authority must not be enough.
    """
    if request.method == "OPTIONS":
        return "", 204
    api_user = _api_user()
    if not api_user:
        return jsonify({"ok": False, "error": "Invalid or missing API key"}), 401
    try:
        result = comments.save_thread(api_user["id"], request.get_json(silent=True))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    _triage_comments(api_user, result["post_id"])
    # For the extension's icon badge: everyone waiting, comments and chats.
    return jsonify({"ok": True, **result, "waiting_total": today.waiting_count(api_user["id"])})


def _triage_comments(user, post_id):
    """Label the new comments on a post, in the background, when an AI is available.

    One call per save with anything new, counted like any other generation; a
    save at the monthly limit simply is not labelled. Never delays the save.
    """
    pending = comments.untriaged(user["id"], post_id)
    if not pending:
        return
    cfg = sage.get_config()
    if not cfg["has_key"] or _ai_gate("triage"):
        return
    brand = sage.brand_summary()

    def work():
        try:
            comments.store_intents(user["id"], replies.classify_comments(cfg, brand, pending))
        except Exception:                                   # noqa: BLE001
            log.exception("comment triage failed")

    if comments.TRIAGE_ASYNC:
        threading.Thread(target=work, daemon=True).start()
    else:
        work()


def _draft_for(ctx, instructions="", comment_id=None):
    """Draft one reply, metered like every other generation. Returns a response."""
    blocked = _ai_gate("reply")
    if blocked:
        return blocked
    text, error = replies.draft_reply(
        ctx.get("post_title"), ctx.get("author"), ctx.get("body") or ctx.get("text"),
        replies=ctx.get("replies"), instructions=instructions,
        relationship=pipeline.draft_context(ctx.get("stage"), ctx.get("note")))
    if error:
        return jsonify({"ok": False, "error": error}), 400
    if comment_id is not None:
        comments.store_draft(_uid(), comment_id, text)
    return jsonify({"ok": True, "reply": text})


@app.route("/api/comments/draft", methods=["POST", "OPTIONS"])
def api_comment_draft():
    """A reply drafted on Facebook, for the extension to put in the reply box.

    Tallgrass never posts it. The extension only fills Facebook's own box, and
    the user presses Enter — drafts only, by design.

    The comment is looked up by the extension's keys when it has been saved, so
    the draft is kept on the Comments page too; otherwise the text the
    extension sends is used as it is.
    """
    if request.method == "OPTIONS":
        return "", 204
    api_user = auth.user_for_api_key(request.headers.get("X-Outlier-Key", "").strip())
    if not api_user:
        return jsonify({"ok": False, "error": "Invalid or missing API key"}), 401
    # Everything downstream (AI key, brand voice, metering) reads the signed-in
    # user; for this request that is the key's owner.
    g.user = api_user

    body = request.get_json(silent=True) or {}
    sent = body.get("comment") or {}
    ctx = comments.context_for(api_user["id"], post_key=(body.get("post") or {}).get("key"),
                               comment_key=sent.get("key"))
    if not ctx:
        ctx = {
            "post_title": (body.get("post") or {}).get("title"),
            "author": sent.get("author"),
            "text": sent.get("text"),
            "replies": [r for r in (body.get("replies") or []) if isinstance(r, dict)],
        }
    return _draft_for(ctx, body.get("instructions", ""),
                      comment_id=ctx.get("id"))


# ---------------------------------------------------------------- messenger


def _api_user():
    """The extension's key owner, installed as this request's user, or None."""
    api_user = auth.user_for_api_key(request.headers.get("X-Outlier-Key", "").strip())
    if api_user:
        g.user = api_user
    return api_user


# The Messages page and its buttons went the same way.


@app.route("/api/messages/threads", methods=["POST", "OPTIONS"])
def api_message_threads():
    """The chat list, summarised in the browser. No message text arrives here."""
    if request.method == "OPTIONS":
        return "", 204
    api_user = _api_user()
    if not api_user:
        return jsonify({"ok": False, "error": "Invalid or missing API key"}), 401
    try:
        result = messages.save_threads(api_user["id"], request.get_json(silent=True))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    # With AI sorting on, which of these chats the extension should send the
    # preview line of, to be labelled. Off, nothing is asked for.
    ai = _messenger_ai_on()
    keys = [t.get("key") for t in (request.get_json(silent=True) or {}).get("threads") or []
            if isinstance(t, dict)]
    classify = messages.needs_sort(api_user["id"], keys, "preview") \
        if ai and sage.get_config()["has_key"] else []
    return jsonify({"ok": True, **result, "waiting_total": today.waiting_count(api_user["id"]),
                    "ai_sort": ai, "classify": classify})


def _messenger_ai_on():
    """Always off now, and there is no longer a switch for it.

    This sent the preview line of every waiting chat - and the recent messages
    of a chat somebody opened - to an AI provider to be labelled Opportunity,
    Question or Not now. The labels were read by the Messages page and the
    reply queue, both removed in V32.6, so what was left was private message
    text leaving the browser and AI allowance being spent for a feature with no
    screen.

    False here switches it off everywhere at once: /api/messages/threads stops
    advertising ai_sort, so an extension already installed never asks for a
    sort, and api_message_sort refuses on this same check. The stored setting
    is ignored rather than read, so an account that had it on is off too.
    """
    return False


@app.route("/api/messages/sort", methods=["POST", "OPTIONS"])
def api_message_sort():
    """Label waiting chats with the AI — only when the owner turned it on.

    The text arrives, is sent to the AI provider once, and is dropped; only the
    label, a short reason and the fingerprint it was judged on are kept. One
    AI call per sixty chats, each counted like any other generation.
    """
    if request.method == "OPTIONS":
        return "", 204
    api_user = _api_user()
    if not api_user:
        return jsonify({"ok": False, "error": "Invalid or missing API key"}), 401
    if not _messenger_ai_on():
        return jsonify({"ok": False, "error": "AI sorting for Messenger is off in Settings."}), 403
    cfg = sage.get_config()
    if not cfg["has_key"]:
        return jsonify({"ok": False, "error": "No AI provider is set up."}), 400
    body = request.get_json(silent=True) or {}
    basis = "conversation" if body.get("basis") == "conversation" else "preview"
    items = messages.sortable(api_user["id"], body.get("items"), basis)
    batches = []
    for start in range(0, len(items), messages.SORT_BATCH):
        if _ai_gate("chat_sort"):
            break                           # the allowance ran out: sort what fits
        batches.append(items[start:start + messages.SORT_BATCH])
    if not batches:
        return jsonify({"ok": True, "sorting": 0})
    brand = sage.brand_summary()
    user_id = api_user["id"]

    def work():
        for batch in batches:
            try:
                labels = replies.classify_chats(cfg, brand, batch)
                messages.store_sort(user_id, labels, {i["id"]: i["hash"] for i in batch}, basis)
            except Exception:                               # noqa: BLE001
                log.exception("chat sort failed")

    if messages.SORT_ASYNC:
        threading.Thread(target=work, daemon=True).start()
    else:
        work()
    return jsonify({"ok": True, "sorting": sum(len(b) for b in batches)})


def _guide_urls():
    """The routes the walkthrough points at. url_for lives here, so a renamed
    page cannot leave a step highlighting a link that no longer exists."""
    return {
        "feed": url_for("feed"),
        "capture": url_for("capture"),
        "groups": url_for("groups"),
        "write": url_for("write_page"),
        "playbook": url_for("playbook"),
    }


def _guide_run():
    """Whether this account has still to be shown the walkthrough."""
    user = auth.current_user()
    if not user:
        return False
    try:
        return not guide.seen(user["id"])
    except Exception:                         # noqa: BLE001 - never break a page
        return False


@app.route("/api/tips")
@auth.login_required
def api_tips():
    """What the dragonfly knows, worked out properly.

    The tips on the page itself are assembled from facts the page already had —
    cheap, and enough for a first tap. These are the deep ones: they read the
    same picture Sage reasons over, which means scoring every post the account
    holds. That is a page's worth of work, so it happens when somebody actually
    taps and never on a page load.

    Falls back to the cheap set rather than to nothing, because a tap that
    produces silence reads as broken.
    """
    user = auth.current_user()
    active = (request.args.get("page") or "").strip()[:40]
    urls = _guide_urls()
    urls["results"] = url_for("results_page")
    try:
        deep = tips.deep(user, active, urls)
    except Exception:                         # noqa: BLE001 - never a 500 for a hint
        log.warning("deep tips failed", exc_info=True)
        deep = []
    if not deep:
        deep = tips.for_page(active, _field_scores(), user, _tip_counts(user))
    return jsonify({"ok": True, "tips": deep})


@app.route("/api/guide")
@auth.login_required
def api_guide():
    """The steps for this account, fetched when the client decides to run."""
    return jsonify({"ok": True, **guide.state(auth.current_user(), _guide_urls())})


@app.route("/api/guide", methods=["POST"])
@auth.login_required
def api_guide_done():
    """Remember that it has been shown — or, from Settings, that it should run
    again. Stored per account rather than in the browser, so finishing it on a
    laptop does not mean sitting through it again on a phone."""
    payload = request.get_json(silent=True) or {}
    guide.mark_seen(_uid(), not payload.get("again"))
    return jsonify({"ok": True})


@app.route("/results")
@auth.login_required
def results_page():
    return render_template("results.html", r=mine.results(_uid()),
                           version=APP_VERSION, active="results")


@app.route("/settings/my-name", methods=["POST"])
@auth.login_required
def settings_my_name():
    mine.set_names(_uid(), request.form.get("names", ""))
    return redirect(url_for("settings") + "#my-posts")


# settings_messenger_ai was here: the switch for AI chat sorting. See
# _messenger_ai_on, which is now False and takes no setting.


@app.route("/api/messages/signal", methods=["POST", "OPTIONS"])
def api_message_signal():
    """A chat's opportunity label, judged in the browser on the open conversation."""
    if request.method == "OPTIONS":
        return "", 204
    api_user = _api_user()
    if not api_user:
        return jsonify({"ok": False, "error": "Invalid or missing API key"}), 401
    body = request.get_json(silent=True) or {}
    changed = messages.set_signal(api_user["id"], body.get("key"), body.get("signal"))
    return jsonify({"ok": True, "changed": changed,
                    "waiting_total": today.waiting_count(api_user["id"])})


@app.route("/api/messages/draft", methods=["POST", "OPTIONS"])
def api_message_draft():
    """The next message for an open conversation. Drafted, returned, not kept.

    The conversation is sent to the AI provider for this one draft and stored
    nowhere, and the extension only fills Messenger's own box — the user sends.
    """
    if request.method == "OPTIONS":
        return "", 204
    if not _api_user():
        return jsonify({"ok": False, "error": "Invalid or missing API key"}), 401
    blocked = _ai_gate("message")
    if blocked:
        return blocked
    body = request.get_json(silent=True) or {}
    # The chat's stage and note, when it has been saved, shape the message.
    relationship = ""
    if body.get("key"):
        with db.get_db() as conn:
            row = conn.execute("SELECT stage, note FROM message_threads WHERE user_id = ? AND thread_key = ?",
                               (g.user["id"], str(body.get("key"))[:200])).fetchone()
        if row:
            relationship = pipeline.draft_context(row["stage"], row["note"])
    text, error = replies.draft_message(
        (body.get("name") or "")[:200], body.get("messages"), body.get("instructions", ""),
        relationship=relationship, context=body.get("context"))
    if error:
        return jsonify({"ok": False, "error": error}), 400
    return jsonify({"ok": True, "reply": text})


# ---------------------------------------------------------------- ingest API


def _field_scores(limit=90, user=None):
    """The reader's own multiples, for the meadow in the background.

    The tall blades used to be picked arbitrarily — decoration in the shape of
    the idea. These are the real ones, so the field behind every page is a
    picture of what this account actually captured.

    Cheap on purpose: one indexed read of a single column, capped, and only
    for a signed-in reader. Nothing here is worth a slow page.
    """
    user = user or auth.current_user()
    if not user:
        return []
    try:
        with db.get_db() as conn:
            rows = conn.execute(
                "SELECT likes, comments, shares FROM posts "
                "WHERE user_id = ? AND is_demo = 0 AND engagement_read IS NOT 0 "
                "ORDER BY id DESC LIMIT ?", (user["id"], limit * 4)
            ).fetchall()
    except Exception:                     # noqa: BLE001 - never break a page
        return []

    weighted = sorted(
        (outliers.weighted_engagement(dict(r)) for r in rows), reverse=True)
    weighted = [w for w in weighted if w > 0][:limit]
    if len(weighted) < 8:
        return []

    # Expressed against the median of what is here, which is the same thing
    # the score means — so a blade's height and a post's multiple agree.
    middle = weighted[len(weighted) // 2] or 1
    return [round(w / middle, 2) for w in weighted]


app.add_template_filter(age_of, "ago")


@app.template_filter("initials")
def initials_filter(name):
    """"Dana Brooks" → "DB", "Cher" → "C", nothing readable → "?"."""
    words = [w for w in (name or "").split() if w[:1].isalnum()]
    if not words:
        return "?"
    return (words[0][0] + (words[-1][0] if len(words) > 1 else "")).upper()


@app.template_filter("avatar_hue")
def avatar_hue_filter(name):
    """A hue from the name, so a person is the same colour on every page."""
    return sum((i + 1) * ord(ch) for i, ch in enumerate(name or "")) % 360


@app.template_filter("audience")
def audience_filter(count, kind):
    """24,812 and a group → "24.8K members"; a page or profile → followers.

    Facebook itself abbreviates, so most stored counts are already rounded,
    and printing 24,000 would claim a precision nobody measured.
    """
    try:
        count = int(count or 0)
    except (TypeError, ValueError):
        return ""
    if count <= 0:
        return ""
    noun = "member" if kind == "group" else "follower"
    if count >= 1_000_000:
        figure = ("%.1f" % (count / 1e6)).rstrip("0").rstrip(".") + "M"
    elif count >= 10_000:
        figure = "%dK" % round(count / 1e3) if count >= 100_000 else \
            ("%.1f" % (count / 1e3)).rstrip("0").rstrip(".") + "K"
    else:
        figure = "{:,}".format(count)
    return "%s %s%s" % (figure, noun, "" if count == 1 else "s")


def _tip_counts(user):
    """The one number a tip might use. Cheap, indexed, and never fatal.

    A count on an indexed column. Anything that needed a scoring pass would be
    doing the work of a page to produce a sentence, so there is none here.

    It also carried a count of people waiting on a reply, until answering
    people left the product.
    """
    if not user:
        return {}
    counts = {}
    try:
        counts["posts"] = billing.usage(user["id"])["posts"]
    except Exception:                         # noqa: BLE001 - never break a page
        pass
    return counts


def _shared_ai():
    """True when this server pays for the model.

    False when the visitor brings their own Claude or OpenAI key. Pricing,
    the homepage and the signup page all read this, so they say the same thing.
    """
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("OPENAI_API_KEY"))


def _software_jsonld():
    """Offers taken from the prices the pricing page shows."""
    month = billing.PLANS["month"]["amount"] // 100
    year = billing.PLANS["year"]["amount"] // 100
    return {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": APP_NAME,
        "applicationCategory": "BusinessApplication",
        "operatingSystem": "Chrome",
        "url": PUBLIC_ORIGIN + "/",
        "description": APP_TAGLINE,
        "offers": [
            {"@type": "Offer", "name": "Free", "price": "0", "priceCurrency": "USD"},
            {
                "@type": "Offer",
                "name": "Pro",
                "price": str(month),
                "priceCurrency": "USD",
                "description": "Pro, per month",
            },
            {
                "@type": "Offer",
                "name": "Pro",
                "price": str(year),
                "priceCurrency": "USD",
                "description": "Pro, per year",
            },
        ],
    }


@app.context_processor
def inject_globals():
    """Values every page needs, so no route can forget them."""
    viewer = auth.current_user()
    # Computed once and shared: the meadow is drawn from these and so are the
    # tips, and two reads would be two different pictures. The viewer is handed
    # over rather than looked up again inside.
    scores = _field_scores(user=viewer)
    return {
        "ephemeral": db.storage_is_ephemeral(),
        # One cheap settings lookup, and only for a signed-in page. The steps
        # cost a few queries and are fetched by the client when it decides to
        # run, so a page load nobody is being walked through pays nothing.
        "guide_run": _guide_run(),
        "field_scores": json.dumps(scores),
        # What the dragonfly says when somebody taps it. A callable, because the
        # best tip depends on which page this is and `active` is a per-route
        # value the context processor cannot see. The scores are handed over
        # rather than queried again, so the hint and the blades agree.
        "tips_for": lambda active=None: json.dumps(
            tips.for_page(active, scores, viewer, _tip_counts(viewer))),
        "user": viewer,
        "csrf_token": auth.csrf_token,
        "app_name": APP_NAME,
        "app_short_name": APP_SHORT_NAME,
        "public_origin": PUBLIC_ORIGIN,
        "app_parent": APP_PARENT,
        "app_tagline": APP_TAGLINE,
        "support_email": SUPPORT_EMAIL,
        "store_url": EXTENSION_STORE_URL,
        "updated": LEGAL_UPDATED,
        "allow_signups": ALLOW_SIGNUPS,
        # Accent, button glow, and the mark. ?theme= previews this request.
        "theme": seasonal.current_theme(preview=request.args.get("theme")),
        # The Black Friday banner. offer_active() reads the env on each
        # request, so turning it off does not take a code change.
        "black_friday": billing.offer_active(),
        "offer_code": billing.OFFER_CODE,
        "pro_month_price": billing.PLANS["month"]["display"],
        # Same condition the pricing page uses. Homepage and register read it
        # from here so they cannot claim the opposite of that page.
        "shared_ai": _shared_ai(),
        "privacy_extension_31": PRIVACY_EXTENSION_31,
        "privacy_31_updated": PRIVACY_31_UPDATED,
        "software_jsonld": _software_jsonld(),
        # The scoring thresholds, so no template hardcodes "8" and quietly
        # disagrees with the engine when it changes.
        "min_sample": outliers.MIN_SAMPLE,
        "min_baseline": outliers.MIN_BASELINE,
        # The free plan's actual limits. Three pages described it as "one
        # group" long after the source limit was removed, and the pricing
        # page contradicted itself inside a single screen — its header said
        # one group while its own feature list said unlimited.
        "free_limits": billing.FREE_LIMITS,
    }


# _waiting_count_for_nav went with the badge it fed.

# Endpoints that legitimately have no session cookie to protect: the extension
# authenticates with an API key, and Stripe signs its webhooks.
# Endpoints that legitimately have no CSRF token: the extension authenticates
# with an API key or its own header, and Stripe signs its webhooks.
CSRF_EXEMPT = {"/api/capture", "/api/ping", "/api/stripe/webhook",
               "/api/extension/key", "/api/comments", "/api/comments/draft",
               "/api/messages/threads", "/api/messages/draft", "/api/today", "/api/today/done",
               "/api/messages/signal", "/api/messages/sort"}

# Signed-out forms that already carry a token. A cross-site post could
# otherwise create an account, request a reset email, or submit credentials
# from a page the visitor did not open. API-key routes stay exempt above.
CSRF_ANON = {"/login", "/register", "/forgot"}


@app.before_request
def enforce_csrf():
    """Reject state-changing requests that don't carry the session's token.

    SameSite=Lax already blocks cross-site form posts, but that is a single
    browser-enforced control. This is the second, and it is server-side.
    """
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    if request.path in CSRF_EXEMPT:
        return None
    if not auth.current_user() and request.path not in CSRF_ANON:
        return None
    if auth.check_csrf():
        return None

    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Invalid or missing CSRF token"}), 403
    return render_template("403.html", version=APP_VERSION), 403


# ------------------------------------------------------------------ visits

# Paths that are machinery rather than pages. Counting these would drown the
# real numbers: the extension polls /api/ constantly, and a page pulling four
# assets would read as five visits.
_VISIT_SKIP = ("/static/", "/api/", "/favicon", "/health")


def _visitor_hash():
    """A stable, non-reversible handle for one browser.

    Address and agent, salted with the app's own secret and truncated. It
    survives long enough to tell six page views by one person from six people,
    and it cannot be turned back into an address — which is the whole design.
    There is no third-party analytics script anywhere in this app.
    """
    import hashlib
    address = client_ip() or "?"
    raw = f"{address}|{request.headers.get('User-Agent', '')}|{app.secret_key}"
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:32]


@app.after_request
def track_visit(response):
    """Count real page views, after the page has already been produced.

    In after_request rather than before, so a counter can never be the reason
    a page fails to render, and only for HTML that actually succeeded — a 404
    or a redirect is not a visit.
    """
    try:
        if request.method != "GET":
            return response
        if response.status_code != 200:
            return response
        if not (response.content_type or "").startswith("text/html"):
            return response
        if any(request.path.startswith(p) for p in _VISIT_SKIP):
            return response

        user = auth.current_user()
        db.record_visit(
            request.path,
            visitor=_visitor_hash(),
            user_id=user["id"] if user else None,
            referrer=request.referrer,
        )
    except Exception:
        pass                                # never break a page over a metric
    return response


# ---------------------------------------------------------------- accounts


ALLOW_SIGNUPS = os.environ.get("ALLOW_SIGNUPS", "1") != "0"


def _safe_next(target):
    """True only for a same-site path.

    A next value of /\\evil.com starts with a slash and does not start with
    two, so the old check let it through. Browsers treat that backslash as
    a host. Encoded slashes and backslashes are decoded before the same
    rules run.
    """
    if not isinstance(target, str) or not target.startswith("/"):
        return False
    if target.startswith("//") or "\\" in target:
        return False
    if any(ch in target for ch in ("\t", "\r", "\n")):
        return False
    from urllib.parse import unquote
    decoded = unquote(target)
    if not decoded.startswith("/") or decoded.startswith("//") or "\\" in decoded:
        return False
    if any(ch in decoded for ch in ("\t", "\r", "\n")):
        return False
    head = decoded.split("?", 1)[0]
    if ":" in head:
        return False
    return True


@app.route("/login", methods=["GET", "POST"])
def login():
    if auth.current_user():
        return redirect(url_for("feed"))

    error = None
    if request.method == "POST":
        user, error = auth.verify_user(
            request.form.get("email"), request.form.get("password"),
            ip=client_ip(),
        )
        if user:
            auth.login_session(user)
            # Only a same-site path. ?next=/\evil.com is not one.
            target = request.args.get("next", "")
            if not _safe_next(target):
                target = url_for("feed")
            return redirect(target)

    return render_template(
        "login.html", error=error, allow_signups=ALLOW_SIGNUPS,
        verify_note=None,
        # Set by a completed reset, so the page says the password changed
        # rather than leaving somebody to guess whether it took.
        reset_done=session.pop("reset_done", False),
        version=APP_VERSION,
    ), (400 if error else 200)


@app.route("/register", methods=["GET", "POST"])
def register():
    if auth.current_user():
        return redirect(url_for("feed"))
    if not ALLOW_SIGNUPS:
        return render_template(
            "login.html", error="Registration is closed on this instance.",
            allow_signups=False, version=APP_VERSION,
        ), 403

    # Present only while the promo is live. A bookmarked offer link after
    # the end date falls through to an ordinary signup.
    signup_offer = billing.normalize_offer(request.values.get("offer"))

    error = None
    if request.method == "POST":
        password = request.form.get("password") or ""
        if auth.signup_throttled(client_ip()):
            error = "Too many accounts created from here. Try again later."
        elif password != (request.form.get("password_confirm") or ""):
            error = "Passwords don't match."
        else:
            user, error = auth.create_user(
                request.form.get("email"), password,
                username=request.form.get("username"))
            if user:
                auth.record_signup(client_ip())
                offered = billing.claim_offer(user["id"], signup_offer)
                # A pre-existing single-user install would otherwise find its
                # own captures invisible once everything is owner-scoped.
                claimed = db.claim_unowned_data(user["id"])
                auth.login_session(user)
                if (not user.get("is_admin")
                        and user["email"] in auth.admin_emails()):
                    auth.mail_admin_confirmation(user, request.url_root)
                session["fresh_api_key"] = user["api_key"]
                session["claimed_rows"] = claimed

                # A new account used to be completely empty, and signup landed
                # on the install page — so the first thing anybody saw was six
                # manual steps ending in Chrome's Developer mode, with no idea
                # what was on the other side of them. Almost nobody finished.
                #
                # Seeding the sample set means the product is working before
                # any of that: a ranked feed, real multiples, hooks with
                # numbers, and a Write page that generates. It costs one
                # transaction and it is the difference between asking somebody
                # to install an extension on faith and showing them what for.
                #
                # It never lingers. Every row carries is_demo=1, the feed hides
                # samples the moment a real capture lands, and Settings wipes
                # them in one call — so this cannot end up mistaken for their
                # own data.
                if not claimed:
                    try:
                        seed_demo_data(user["id"])
                        # Example comments and chats were seeded here too, for
                        # Today, Comments and Messages. Those pages are gone -
                        # answering people is work Facebook already carries -
                        # so there is nothing left for them to fill.
                    except Exception:         # noqa: BLE001
                        # Sample data is a courtesy. Failing to write it must
                        # never cost somebody the account they just made.
                        log.warning("could not seed sample data for new user %s",
                                    user["id"], exc_info=True)

                # Say hello. Not gated on OUTREACH: this one goes to somebody
                # who signed up seconds ago and is expecting to hear from the
                # thing they just signed up for. It is the sweep — which
                # reaches backwards over every dormant account at once — that
                # has to be switched on deliberately.
                outreach.welcome_async(user, request.url_root)

                # The offer's next step is the trial checkout. Everyone else
                # lands in the product, the way signup always has.
                if offered:
                    return redirect(url_for("pricing"))
                return redirect(url_for("feed"))

    return render_template(
        "register.html", error=error, min_length=auth.MIN_PASSWORD_LENGTH,
        form_email=(request.form.get("email") or "").strip(),
        form_username=(request.form.get("username") or "").strip(),
        signup_offer=signup_offer,
        version=APP_VERSION,
    ), (400 if error else 200)


@app.route("/unsubscribe/<token>")
def unsubscribe(token):
    """Stop sending this account onboarding email.

    A GET that changes something, which is normally the wrong shape — but the
    only thing a mail client offers is a link, and an unsubscribe that first
    demands you find a button is the reason people press "spam" instead. It is
    also the least harmful write in the app: nothing is lost, and the same page
    puts it back.

    No session needed. Somebody reading their email is not necessarily signed
    in here, and making them sign in to stop email is an unsubscribe in name
    only. The token is an HMAC, so it proves ownership on its own.
    """
    user_id = outreach.user_id_for_token(token)
    if not user_id:
        return render_template("unsubscribe.html", ok=False, resubscribed=False,
                               version=APP_VERSION), 404

    resubscribe = request.args.get("resubscribe") == "1"
    db.set_email_optout(user_id, not resubscribe)
    return render_template("unsubscribe.html", ok=True,
                           resubscribed=resubscribe, token=token,
                           version=APP_VERSION)


@app.route("/forgot", methods=["GET", "POST"])
def forgot_password():
    """Ask for a reset link.

    Always answers the same way. Saying "no account with that email" here would
    turn the form into a way to test which addresses have accounts, and the
    person who genuinely mistyped their own address is helped just as well by
    being told to check their inbox and try again.

    Where email is not configured the request is still recorded and the owner
    is notified, so somebody locked out is never left waiting on a message that
    was never going to be sent.
    """
    if auth.current_user():
        return redirect(url_for("feed"))

    sent = False
    delivery_failed = False
    if request.method == "POST":
        email = (request.form.get("email") or "").strip()
        raw, user = auth.create_reset_token(email)

        if raw and user:
            link = url_for("reset_password", token=raw, _external=True)
            delivered = False
            failure = None
            if mailer.is_configured():
                ok, error = mailer.send(
                    user["email"],
                    "Reset your %s password" % APP_NAME,
                    "Someone asked to reset the password for this "
                    "%s account.\n\n"
                    "Open this link to choose a new one:\n\n%s\n\n"
                    "The link works once and expires in %d minutes.\n\n"
                    "If this wasn't you, ignore this email — nothing has "
                    "changed and the link can simply go unused."
                    % (APP_NAME, link, auth.RESET_TTL_MINUTES),
                )
                if ok:
                    delivered = True
                    auth.mark_reset_delivered(raw)
                    db.set_setting(MAIL_ERROR_KEY, "")
                else:
                    failure = error
                    log.error("reset email FAILED for user %s: %s",
                              user["id"], error)
                    # Kept where the owner will actually look. Reading the
                    # provider's own rejection out of a hosting dashboard's
                    # log tab is a step too many when the app can just show
                    # it — and the message the user sees is deliberately
                    # generic, so without this the reason is nowhere.
                    db.set_setting(
                        MAIL_ERROR_KEY,
                        "%s: %s" % (
                            datetime.now(timezone.utc).strftime(
                                "%Y-%m-%d %H:%M UTC"),
                            error),
                    )
            else:
                # Names the exact variables rather than just reporting the
                # state, so the fix is readable from Render's log tab without
                # having to sign in to the admin page to find out which.
                summary = mailer.config_summary()
                log.warning(
                    "reset requested but email is NOT configured — missing %s "
                    "(host=%s, user=%s, from=%s). The link must be delivered "
                    "by the operator from /admin.",
                    ", ".join(summary["missing"]) or "nothing?",
                    summary["host"],
                    summary["authenticated"] and "set" or "EMPTY",
                    summary["from"] or "EMPTY",
                )

            # The owner is told what actually happened, not what was supposed
            # to happen. This said "An email was sent" whenever email was
            # merely CONFIGURED, so a send that failed at the SMTP server was
            # reported to the owner as a success while the user waited on an
            # email that did not exist. Configured is not the same as sent.
            if delivered:
                note = "An email was sent."
            elif failure:
                note = ("The email FAILED to send: %s. Open Admin to "
                        "generate a link and pass it on directly." % failure)
            else:
                note = ("Email is NOT configured on this instance. Open "
                        "Admin to copy their reset link.")

            db.notify_admins(
                "password-reset",
                "Password reset requested"
                + ("" if delivered else ": NOT DELIVERED"),
                body="%s asked to reset their password. %s"
                     % (user["email"], note),
                url="/admin",
            )
            delivery_failed = bool(failure)

        sent = True

    return render_template(
        "forgot.html", sent=sent, version=APP_VERSION,
        # So the page can be honest about how the link will arrive. A send
        # that failed is reported the same way as no email at all: from the
        # user's side those are the same event, and "check your inbox" is a
        # lie in both cases.
        email_configured=mailer.is_configured() and not delivery_failed,
        ttl_minutes=auth.RESET_TTL_MINUTES,
    )


@app.route("/reset/<token>", methods=["GET", "POST"])
def reset_password(token):
    """Spend a reset link on a new password."""
    if auth.current_user():
        return redirect(url_for("feed"))

    error = None
    if request.method == "POST":
        password = request.form.get("password") or ""
        if password != (request.form.get("password_confirm") or ""):
            error = "Passwords don't match."
        else:
            user_id, error = auth.consume_reset_token(token, password)
            if user_id:
                log.info("password reset completed for user %s", user_id)
                # Deliberately not signed in here. Reaching the sign-in page
                # with the new password is the proof it took, and it leaves
                # one clear place where the account is entered.
                session["reset_done"] = True
                return redirect(url_for("login"))

    return render_template(
        "reset.html",
        token=token,
        error=error,
        # A dead link says so on arrival rather than after a form is filled in.
        valid=auth.reset_token_valid(token),
        min_length=auth.MIN_PASSWORD_LENGTH,
        ttl_minutes=auth.RESET_TTL_MINUTES,
        version=APP_VERSION,
    ), (400 if error else 200)


@app.route("/img/<int:post_id>")
@auth.login_required
def post_image(post_id):
    """A post's picture, served from here rather than from Facebook.

    Copied on first view and kept afterwards. Facebook's links are signed and
    expire within a day or two, so a card was showing a broken box for every
    post older than that — the post survived and what it looked like did not,
    which is half of why it worked.

    Scoped to the owner: a post id is a small integer, and without this any
    account could walk the range and read another account's pictures.
    """
    # Ownership FIRST, before the cache is even consulted.
    #
    # This checked the cache first and only verified the owner on a miss — so
    # the moment a picture was cached, any signed-in account could read it by
    # asking for that id. Post ids are small integers, so that is a walk of
    # the range away from every picture in the database. A cache hit is not a
    # reason to skip the question of whose it is.
    with db.get_db() as conn:
        row = conn.execute(
            "SELECT image_url FROM posts WHERE id = ? AND user_id = ?",
            (post_id, _uid())).fetchone()
    if not row:
        return "", 404

    # A sample post's picture ships with the snapshot and is shared by every
    # account, so it is served straight from that directory. Fetching and
    # caching it per user would put ninety copies of the same image on the
    # disk for each person who signs up.
    #
    # Still behind the ownership query above: the marker decides WHERE the
    # bytes come from, never WHETHER this caller may have them.
    digest = demo_snapshot.marker_digest(row["image_url"])
    if digest:
        shared = demo_snapshot.image_path(digest)
        if not shared or not os.path.isfile(shared):
            return "", 404
        response = send_file(shared, mimetype="image/jpeg", conditional=True)
        response.headers["Cache-Control"] = "private, max-age=604800"
        return response

    path = images.cached(post_id)
    if not path:
        if not row["image_url"]:
            return "", 404

        path, error = images.fetch_and_store(post_id, row["image_url"])
        if not path:
            # Expected, not exceptional: the link has almost certainly expired.
            # The page turns a 404 here into "image expired", which is the
            # truth, so this is logged quietly rather than raised.
            log.info("image unavailable for post %s: %s", post_id, error)
            return "", 404

    # Long-lived: the file is content for one post and never changes, and the
    # id is already scoped to the owner.
    response = send_file(path, mimetype="image/jpeg", conditional=True)
    response.headers["Cache-Control"] = "private, max-age=604800"
    return response


@app.route("/api/admin/clear-errors", methods=["POST"])
@auth.login_required
def api_admin_clear_errors():
    """Dismiss the last recorded failures.

    They persist until something overwrites them, so a bug that has since been
    fixed keeps being reported as though it were current — which is how a
    panel meant to be read becomes one that is ignored.
    """
    if not _require_admin():
        return jsonify({"ok": False, "error": "Admins only"}), 403
    for key in (CAPTURE_ERROR_KEY, UNHANDLED_ERROR_KEY, MAIL_ERROR_KEY):
        db.set_setting(key, "")
    log.info("recorded errors cleared by admin")
    return jsonify({"ok": True})


@app.route("/api/admin/outreach", methods=["POST"])
@auth.login_required
def api_admin_outreach():
    """Switch the onboarding email on or off, and edit what it says.

    Both live in the database rather than the environment. A switch you want
    to flip the moment an email reads wrong should not need a redeploy, and
    copy you cannot change without one is copy nobody improves.
    """
    if not _require_admin():
        return jsonify({"ok": False, "error": "Admins only"}), 403

    payload = request.get_json(silent=True) or {}
    action = payload.get("action")

    if action == "toggle":
        outreach.set_enabled(bool(payload.get("on")))
    elif action == "toggle_kind":
        kind = payload.get("kind")
        if kind not in outreach.KINDS:
            return jsonify({"ok": False, "error": "Unknown email"}), 400
        outreach.set_kind_enabled(kind, bool(payload.get("on")))
    elif action == "test_brief":
        ok, error = outreach.send_test_brief(auth.current_user(), request.url_root)
        if not ok:
            return jsonify({"ok": False, "error": error or "Could not send it"}), 400
    elif action in ("save", "reset"):
        kind = payload.get("kind")
        if kind not in outreach.KINDS:
            return jsonify({"ok": False, "error": "Unknown email"}), 400
        if action == "reset":
            outreach.reset_template(kind)
        else:
            subject = (payload.get("subject") or "").strip()
            body = (payload.get("body") or "").strip()
            if not subject or not body:
                return jsonify({"ok": False,
                                "error": "Subject and body are both needed. "
                                         "Use Reset to restore the original."}), 400
            outreach.set_template(kind, subject, body)
    else:
        return jsonify({"ok": False, "error": "Unknown action"}), 400

    return jsonify({"ok": True, "outreach": outreach.status()})


@app.route("/api/admin/demo-sample", methods=["POST"])
@auth.login_required
def api_admin_demo_sample():
    """Make the ticked sources the sample set, immediately — including for
    accounts that already exist.

    No download, no commit, no deploy. The snapshot goes onto the persistent
    disk, which survives all three — needing a git push to change which posts
    a new user sees was three steps too many for something you want to try,
    look at and adjust.

    Saving used to change what the NEXT signup would be given and nothing
    else. Every account already created kept the sample set it was seeded
    with, for good, and the page said only "it takes effect on the next
    signup" — technically true and no help at all when you have just ticked
    new sources, pressed Save, opened an account and found the old posts.

    So the accounts still living entirely on samples are re-seeded here.
    Anybody with a real capture is left alone: their demo rows are already
    hidden by the feed, so rewriting them changes nothing anybody can see.
    """
    if not _require_admin():
        return jsonify({"ok": False, "error": "Admins only"}), 403

    payload = request.get_json(silent=True) or {}

    if payload.get("clear"):
        demo_snapshot.clear()
        # Going back to the written set is a change to the sample set like any
        # other, and has to reach the same accounts — otherwise "back to the
        # written set" leaves everybody looking at the snapshot just deleted.
        accounts, posts = refresh_sample_accounts()
        log.info("demo sample cleared; refreshed %d accounts (%d posts)",
                 accounts, posts)
        return jsonify({"ok": True, "cleared": True,
                        "snapshot": demo_snapshot.summary(),
                        "refreshed": {"accounts": accounts, "posts": posts}})

    ids = [int(i) for i in payload.get("source_ids", []) if str(i).isdigit()]
    if not ids:
        return jsonify({"ok": False,
                        "error": "Tick at least one group or page first."}), 400

    summary, skipped = demo_snapshot.publish(
        ids, _uid(),
        note=(payload.get("note") or "").strip(),
        limit=payload.get("limit") or demo_snapshot.DEFAULT_POSTS_PER_SOURCE)

    if not summary:
        # Every chosen source was unusable. Saying which, and why, beats
        # writing an empty snapshot and letting new accounts discover it.
        return jsonify({"ok": False, "skipped": skipped,
                        "error": "None of those has enough captured posts to "
                                 "score. Scan them first."}), 400

    # Only after the snapshot is safely on disk. Refreshing first would seed
    # everybody from the set being replaced.
    accounts, posts = refresh_sample_accounts()

    log.info("demo sample published: %d sources, %d posts; "
             "refreshed %d accounts (%d posts)",
             summary["sources"], summary["posts"], accounts, posts)
    return jsonify({"ok": True, "snapshot": summary, "skipped": skipped,
                    "refreshed": {"accounts": accounts, "posts": posts}})


@app.route("/admin/demo-snapshot", methods=["POST"])
@auth.login_required
def admin_demo_snapshot():
    """Freeze chosen sources into the sample set new accounts are seeded with.

    Downloads the file rather than writing it into place. The snapshot ships
    with the code — it has to be committed to the repository to reach a deploy
    — and a file written onto this instance's disk would exist here and
    nowhere else, which is the kind of thing that works until the next deploy
    and then quietly stops.

    Reads only the caller's own sources.
    """
    if not _require_admin():
        return jsonify({"ok": False, "error": "Admins only"}), 403

    ids = request.form.getlist("source_id", type=int)
    if not ids:
        return jsonify({"ok": False, "error": "Choose at least one source."}), 400

    snapshot = demo_snapshot.build(ids, _uid(),
                                   note=(request.form.get("note") or "").strip())
    posts = sum(len(s["posts"]) for s in snapshot["sources"])
    if not posts:
        return jsonify({"ok": False,
                        "error": "Those sources have no dated posts to export."}), 400

    body = json.dumps(snapshot, ensure_ascii=False, indent=1)
    log.info("demo snapshot built: %d sources, %d posts",
             len(snapshot["sources"]), posts)
    return Response(
        body, mimetype="application/json",
        headers={"Content-Disposition":
                 "attachment; filename=demo_snapshot.json"})


@app.route("/api/admin/retention", methods=["POST"])
@auth.login_required
def api_admin_retention():
    """Switch retention on or off, or run one sweep now.

    Off by default and deliberately: this is the only thing in the app that
    deletes somebody's captures, so it does nothing until an operator has read
    the dry run and decided.
    """
    if not _require_admin():
        return jsonify({"ok": False, "error": "Admins only"}), 403

    payload = request.get_json(silent=True) or {}
    action = payload.get("action")
    if action == "toggle":
        retention.set_enabled(bool(payload.get("on")))
    elif action == "sweep":
        removed, error = retention.sweep()
        if error:
            return jsonify({"ok": False, "error": error}), 400
        return jsonify({"ok": True, "removed": removed,
                        "retention": retention.report()})
    else:
        return jsonify({"ok": False, "error": "Unknown action"}), 400

    return jsonify({"ok": True, "retention": retention.report()})


@app.route("/api/admin/backup", methods=["POST"])
@auth.login_required
def api_admin_backup():
    """Take a snapshot of the database now."""
    if not _require_admin():
        return jsonify({"ok": False, "error": "Admins only"}), 403
    path, error = backup.run()
    if error:
        log.error("manual backup failed: %s", error)
        return jsonify({"ok": False, "error": error}), 500
    return jsonify({"ok": True, "name": os.path.basename(path),
                    "backups": backup.listing()})


@app.route("/admin/backup/<name>")
@auth.login_required
def admin_backup_download(name):
    """Hand a snapshot over, so a copy can exist somewhere that is not Render.

    A backup on the same disk survives corruption but not losing the disk.
    This is the offsite copy an operator can actually make today.
    """
    if not _require_admin():
        return render_template("403.html", version=APP_VERSION), 403
    path = backup.path_for(name)
    if not path:
        return render_template("404.html", version=APP_VERSION), 404
    return send_file(path, as_attachment=True, download_name=name)


@app.route("/api/admin/reset-link", methods=["POST"])
@auth.login_required
def api_admin_reset_link():
    """Mint a reset link for an account, for the owner to pass on directly.

    Stored tokens are hashed, so an existing link cannot be read back out of
    the database — not by an attacker and not by the owner either. The only
    thing anyone can do is issue a fresh one, which is what this does.

    This is the path that works with no email configured at all: somebody
    writes in saying they are locked out, the owner generates a link here and
    sends it however they already talk to them.
    """
    if not _require_admin():
        return jsonify({"ok": False, "error": "Admins only"}), 403

    body = request.get_json(silent=True) or {}
    email = (body.get("email") or "").strip().lower()
    if not email:
        return jsonify({"ok": False, "error": "Which account?"}), 400

    # The throttle protects the public form from being used to flood an inbox.
    # An owner deliberately helping one person is not that, and being told to
    # wait fifteen minutes mid-conversation would be its own bug.
    auth._RESETS.pop(email, None)

    raw, user = auth.create_reset_token(email)
    if not raw:
        # Admin-only, so naming the miss is fine here — the enumeration
        # concern applies to the public form, not to the owner's own console.
        return jsonify({"ok": False,
                        "error": "No account with that email."}), 404

    log.info("admin issued a reset link for user %s", user["id"])
    return jsonify({
        "ok": True,
        "email": user["email"],
        "link": url_for("reset_password", token=raw, _external=True),
        "minutes": auth.RESET_TTL_MINUTES,
    })


@app.route("/logout", methods=["POST"])
def logout():
    auth.logout_session()
    return redirect(url_for("login"))


@app.route("/account")
@auth.login_required
def account():
    user = auth.current_user()
    return render_template(
        "account.html",
        account=user,
        # Shown once, immediately after registration — never retrievable later.
        fresh_api_key=session.pop("fresh_api_key", None),
        claimed_rows=session.pop("claimed_rows", 0),
        version=APP_VERSION,
        active="account",
    )


@app.route("/admin/scoring")
@auth.login_required
def scoring_audit_page():
    """Is the ranking model actually sound? Read-only.

    Admin-gated not because the numbers are sensitive but because this is a
    question about the product rather than about anyone's posts, and it reads
    every row in the table to answer it.
    """
    if not _require_admin():
        return render_template("403.html", version=APP_VERSION), 403

    import scoring_audit
    return render_template(
        "scoring_audit.html",
        active="admin",
        report=scoring_audit.audit(_fetch_posts()),
        tier_labels=outliers.TIER_LABELS,
        max_multiple=outliers.MAX_MULTIPLE,
        min_baseline=outliers.MIN_BASELINE,
    )


@app.route("/playbook")
@auth.login_required
def playbook():
    """How to use the thing well — a different question from what it does.

    The app can rank posts and draft variants; it cannot tell you which winner
    suits your voice. Leaving that unsaid implies the top row is always the
    right row, which is the most common way to use this badly.
    """
    # The written advice is the same for everybody, which is exactly why their
    # own numbers go at the top of it: a comparison drawn from the groups they
    # actually scan outranks any general rule underneath it. Signed-out
    # visitors see the writing alone.
    own = {"findings": [], "measured": 0, "needed": 0}
    if auth.current_user():
        own = patterns.findings(_fetch_posts(), across=True)
    return render_template("playbook.html", patterns=own,
                           min_per_side=patterns.MIN_PER_SIDE,
                           active="playbook")


@app.route("/welcome")
def landing():
    """The product page, always — signed in or not.

    "/" only shows this to signed-out visitors, which makes it invisible to the
    one person most likely to want to look at it: the operator, who is signed
    in on every device they own. This is also the URL to put in an email or an
    ad, where the reader may well have an account already.
    """
    return render_template("landing.html", allow_signups=ALLOW_SIGNUPS,
                           version=APP_VERSION)


@app.route("/pricing")
def pricing():
    user = auth.current_user()
    if user:
        funnel.record(user["id"], "pricing_view")
    return render_template(
        "pricing.html",
        plans=billing.PLANS,
        pro_features=billing.PRO_FEATURES,
        free_features=billing.FREE_FEATURES,
        free_limits=billing.FREE_LIMITS,
        billing_ready=billing.is_configured(),
        is_pro=billing.is_pro(user),
        usage=billing.usage(user["id"]) if user else None,
        # Whether AI features run on an included key (metered by plan) or need
        # the user's own — the page says whichever is actually true here.
        shared_ai=_shared_ai(),
        ai_limits=billing.AI_LIMITS,
        offer_trial_days=billing.trial_days_for(user),
        version=APP_VERSION,
        active="pricing",
    )


@app.route("/privacy")
def privacy():
    """Public on purpose — the Chrome Web Store listing links straight here,
    and a reviewer hitting a login wall is a rejected submission."""
    return render_template("privacy.html", version=APP_VERSION, active="legal")


@app.route("/terms")
def terms():
    return render_template("terms.html", version=APP_VERSION, active="legal")


# Crawlers may read the marketing pages. The rest is the signed-in app, an
# account flow, or an API, and none of those belong in an index.
_ROBOTS_DISALLOW = (
    "/api/",
    "/admin",
    "/account",
    "/groups",
    "/sage",
    "/ideas",
    "/write",
    "/settings",
    "/library",
    "/capture",
    "/diagnostics",
    "/playbook",
    "/results",
    "/feedback",
    "/post/",
    "/img/",
    "/extension/",
    "/billing/",
    "/login",
    "/register",
    "/forgot",
    "/reset",
    "/unsubscribe",
    "/go/",
    "/today",
    "/comments",
    "/messages",
)

_SITEMAP_PATHS = ("/", "/welcome", "/pricing", "/privacy", "/terms")

# What the public pages actually say, and nothing they do not. The privacy
# policy is linked rather than summarised, because it is the page that lists
# what a scan collects.
_LLMS_TXT = """# Tallgrass

> Find the standout posts in your Facebook groups, and write the next one.

Tallgrass is a research tool from MacRandle Acres, and a browser extension. It scores every Facebook post against the median for its own group, so a quiet group's runaway hit stops being buried under a big group's ordinary day. It works on the groups you belong to, the pages you follow, and creator profiles, and puts them in one ranked feed.

It shows what the winners have in common and helps you write the next post. Remix takes a post that beat its group and drafts variants that reuse the mechanic that made it work. Sage answers questions from the posts you have captured, rather than from generic posting advice.

It only reads the posts on pages you visit, while you visit them. It does not sign in on your behalf, and it cannot reach a group you are not a member of. It never posts, comments, likes, or sends a message for you.

Free is the whole product, capped at 1,000 posts. Pro removes that cap, lets you re-scan as often as you like, keeps your own posts, saved posts and remixes, and keeps six months of everybody else's posts so the scores describe now. Payments are handled by Stripe. Captured data stays yours and stays exportable.

## Pages

- [Home](https://tallgrassapp.com/): What Tallgrass does
- [Pricing](https://tallgrassapp.com/pricing): Free and Pro
- [Privacy](https://tallgrassapp.com/privacy): What a scan collects, who else can see it, and how to delete it
- [Terms](https://tallgrassapp.com/terms): The service agreement
"""


@app.route("/robots.txt")
def robots_txt():
    lines = ["User-agent: *", "Allow: /"]
    lines.extend("Disallow: %s" % path for path in _ROBOTS_DISALLOW)
    lines.extend(["", "Sitemap: %s/sitemap.xml" % PUBLIC_ORIGIN, ""])
    return Response("\n".join(lines), mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap_xml():
    urls = "\n".join(
        "  <url><loc>%s%s</loc></url>" % (PUBLIC_ORIGIN, path)
        for path in _SITEMAP_PATHS)
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "%s\n</urlset>\n" % urls)
    return Response(body, mimetype="application/xml")


@app.route("/llms.txt")
def llms_txt():
    """A short description for agents. Only what the public pages say."""
    return Response(_LLMS_TXT, mimetype="text/plain")


@app.route("/billing/checkout/<interval>", methods=["POST"])
@auth.login_required
def billing_checkout(interval):
    user = auth.current_user()
    url, error = billing.create_checkout_session(
        user,
        interval,
        success_url=url_for("account", _external=True) + "?upgraded=1",
        cancel_url=url_for("pricing", _external=True),
    )
    if error:
        return jsonify({"ok": False, "error": error}), 400
    funnel.record(user["id"], "checkout")
    return jsonify({"ok": True, "url": url})


@app.route("/billing/portal", methods=["POST"])
@auth.login_required
def billing_portal():
    url, error = billing.create_portal_session(
        auth.current_user(), return_url=url_for("account", _external=True)
    )
    if error:
        return render_template("403.html", message=error, version=APP_VERSION), 400
    return redirect(url)


@app.route("/api/stripe/webhook", methods=["POST"])
def stripe_webhook():
    """Entitlement is granted here and nowhere else.

    The success redirect is attacker-controllable — anyone can visit it — so
    it only shows a confirmation. What a user is actually entitled to comes
    from this signature-verified call.
    """
    event, error = billing.verify_webhook(
        request.get_data(), request.headers.get("Stripe-Signature", "")
    )
    if error:
        # Worth a line in the log either way. A misconfigured secret and a
        # forged call look identical from here, and both are silent otherwise
        # — the first shows up as subscriptions that never activate, the
        # second as somebody trying to grant themselves one.
        log.warning("stripe webhook rejected: %s", error)
        return jsonify({"ok": False, "error": error}), 400

    kind = event["type"]
    obj = event["data"]["object"]
    log.info("stripe webhook accepted: %s", kind)

    if kind == "checkout.session.completed":
        user_id = (obj.get("client_reference_id")
                   or (obj.get("metadata") or {}).get("user_id"))
        if user_id:
            # A trial checkout has not been paid yet. trialing already
            # counts as Pro (see billing.is_pro). The charge, and the
            # "paid" step, happen when the trial ends and the subscription
            # moves to active.
            trialing = billing.checkout_is_trial(obj)
            billing.apply_subscription(
                int(user_id),
                plan="pro",
                billing_interval=(obj.get("metadata") or {}).get("interval"),
                stripe_customer_id=obj.get("customer"),
                stripe_subscription_id=obj.get("subscription"),
                subscription_status="trialing" if trialing else "active",
            )
            if not trialing:
                funnel.record(int(user_id), "paid")

    elif kind in ("customer.subscription.updated", "customer.subscription.deleted"):
        user_id = billing.user_id_for_customer(obj.get("customer"))
        if user_id:
            status = obj.get("status")
            ended = kind.endswith("deleted") or status in ("canceled", "unpaid")
            period_end = billing.subscription_period_end(obj)
            billing.apply_subscription(
                user_id,
                plan="free" if ended else "pro",
                subscription_status="canceled" if ended else status,
                current_period_end=(
                    datetime.fromtimestamp(period_end, tz=timezone.utc).isoformat()
                    if period_end else None
                ),
            )
            # Trial conversions land here, not on checkout.session.completed.
            # record() keeps the first timestamp, so a normal checkout that
            # already recorded paid is unchanged.
            if not ended and status == "active":
                funnel.record(user_id, "paid")

    return jsonify({"ok": True})


@app.route("/api/account/connect", methods=["POST"])
@auth.login_required
def api_connect_extension():
    """Issue a key for the one-click connect.

    Keys are stored hashed and cannot be read back, so connecting mints a
    fresh one. That keeps plaintext out of the database entirely; the cost is
    that connecting here disconnects any other browser using the old key,
    which the page says plainly.
    """
    new_key = auth.rotate_api_key(auth.current_user()["id"])
    funnel.record(auth.current_user()["id"], "connected")
    return jsonify({"ok": True, "api_key": new_key, "endpoint": request.url_root.rstrip("/")})


@app.route("/api/extension/key", methods=["POST"])
@auth.login_required
def api_extension_key():
    """Hand the extension a key using the session it already has.

    Nobody should ever type or paste a key. The extension runs in the same
    browser that is signed in here, and it holds a host permission for this
    origin — so it can ask for a key itself, with the session cookie, and get
    one without the user doing anything at all.

    Two things keep this from being a hole a web page could use:

      * the custom header. A page cannot send it cross-origin without a CORS
        preflight, and this route sends no Access-Control-Allow-Origin, so
        the browser refuses the response. The extension is exempt from CORS
        for origins in its host_permissions, which is exactly the asymmetry
        wanted here.
      * the session cookie is SameSite=Lax, so a cross-site POST from another
        page carries no session at all and lands on the login redirect.

    It only rotates when it has to. Keys are stored hashed and cannot be read
    back, so issuing one used to mean minting one — and minting revokes
    whatever was in use. That turned every concurrent call into a fight: two
    batches hitting a stale key both asked for a replacement, the second
    rotation invalidated the first, and the extension chased a key that was
    revoked before it could spend it. A scan of fifty delivered six.

    So a caller that already holds a working key gets that key back
    unchanged. The extension presents what it has; if it still verifies and
    belongs to this account, nothing rotates and no other browser is kicked
    off. Rotation is left for the case it was meant for — a caller with no
    valid key at all.
    """
    if request.headers.get("X-Tallgrass-Extension") != "1":
        return jsonify({"ok": False, "error": "Not an extension request"}), 403

    user = auth.current_user()
    presented = request.headers.get("X-Outlier-Key", "").strip()

    # Only the extension sends that header, so reaching here is the extension
    # installed and talking to a signed-in account.
    funnel.record(user["id"], "connected")

    if presented:
        owner = auth.user_for_api_key(presented)
        if owner and owner["id"] == user["id"]:
            return jsonify({
                "ok": True,
                "api_key": presented,
                "rotated": False,
                "endpoint": request.url_root.rstrip("/"),
            })

    return jsonify({
        "ok": True,
        "api_key": auth.rotate_api_key(user["id"]),
        "rotated": True,
        "endpoint": request.url_root.rstrip("/"),
    })


@app.route("/api/account/rotate-key", methods=["POST"])
@auth.login_required
def api_rotate_key():
    new_key = auth.rotate_api_key(auth.current_user()["id"])
    return jsonify({"ok": True, "api_key": new_key})


@app.route("/api/account/password", methods=["POST"])
@auth.login_required
def api_change_password():
    body = request.get_json(silent=True) or {}
    user = auth.current_user()

    # Re-authenticate before changing the credential, so a hijacked session
    # cannot lock the real owner out.
    _, error = auth.verify_user(
        user["email"], body.get("current") or "", ip=client_ip())
    if error:
        # A delay or an address cap is not a wrong password, and saying so
        # would send the owner off to reset a password that was fine.
        if error == "Email or password is incorrect.":
            error = "Current password is incorrect."
        return jsonify({"ok": False, "error": error}), 400

    error = auth.set_password(user["id"], body.get("new") or "")
    if error:
        return jsonify({"ok": False, "error": error}), 400
    return jsonify({"ok": True})


def _is_local_dashboard():
    """True when the browser is talking to a dashboard on its own machine.

    This decides which install route to show. Loading the extension from the
    project folder — and the self-update that depends on it — only works when
    the server's filesystem IS the user's filesystem. On a hosted deployment
    (Render) the only route is downloading a zip.
    """
    host = (request.host or "").split(":")[0].lower()
    return host in ("localhost", "127.0.0.1", "::1", "[::1]")


def _extension_version():
    """The version of the extension in THIS repo — what the zip contains.

    Read from disk on each call rather than reused from a constant, because
    it labels the download button and has to describe the bytes that button
    actually serves.
    """
    return _manifest_version(APP_VERSION)


def _version_tuple(text):
    """"23.10" -> (23, 10), for comparing. Never raises on odd input.

    Tuples rather than floats, because 23.10 as a float is smaller than 23.6
    and the whole point of this is deciding which of two versions is newer.
    A part that will not parse counts as 0, so a malformed version reads as
    old rather than blowing up a page render.
    """
    parts = []
    for chunk in str(text or "").split("."):
        try:
            parts.append(int(chunk))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _extension_ahead_of_store():
    """Is this dashboard serving a newer extension than the store has?

    True only while a submission is in review — the repo has moved on and the
    approved package has not caught up. That window is the entire reason the
    hand-install route still exists: an extraction fix cannot wait days for a
    review while captures come back empty, and a zip served from here reaches
    somebody in five minutes.

    Meaningless on a local dashboard, where the extension IS the project
    folder and there is no store copy in the picture at all.
    """
    if _is_local_dashboard():
        return False
    return _version_tuple(_extension_version()) > _version_tuple(
        EXTENSION_STORE_VERSION)


def _available_extension_version():
    """The newest extension version this browser can actually GET.

    A different question from _extension_version, and conflating the two is
    what told every store user to sideload an update they could not install.

    Hosted: whatever the Chrome Web Store has approved. The repo may be well
    ahead of it — today it is — but a version sitting in review is not a
    version anybody can install, and reporting it produces an update notice
    that can never be satisfied and never goes away.

    Local: the repo's own manifest. Here the extension is almost always the
    project folder loaded unpacked, so a newer copy on disk genuinely IS
    installable — reloading the card adopts it. That is the entire point of
    the self-update path and it stays exactly as it was.
    """
    if _is_local_dashboard():
        return _extension_version()
    return EXTENSION_STORE_VERSION


@app.route("/api/ping", methods=["GET", "POST", "OPTIONS"])
def api_ping():
    """The extension calls this to confirm the dashboard is reachable."""
    if request.method == "OPTIONS":
        return "", 204
    return jsonify({
        "ok": True,
        "version": APP_VERSION,
        "extension_version": _available_extension_version(),
        "is_local": _is_local_dashboard(),
    })


def _warn_approaching_cap(api_user):
    """Tell a free account it is nearing the cap, once, before it bites.

    Volume is the only difference between the tiers, so the moment somebody
    runs out is the entire upgrade conversation — and discovering it by having
    a scan refused halfway through is the worst possible way to have it. This
    lands while capture still works, with the number that matters.

    Fired once per account: the flag is a settings row, so a user who upgrades
    and later downgrades gets a fresh warning rather than silence.
    """
    try:
        if billing.is_pro(api_user) or billing.is_admin(api_user):
            return
        cap = billing.FREE_LIMITS.get("posts")
        if not cap:
            return

        stored = billing.usage(api_user["id"])["posts"]
        if stored < cap * 0.8 or stored >= cap:
            return                       # not yet, or already stopped

        with db.get_db() as conn:
            seen = conn.execute(
                "SELECT 1 FROM user_settings WHERE user_id = ? AND key = 'cap_warned'",
                (api_user["id"],),
            ).fetchone()
            if seen:
                return
            conn.execute(
                "INSERT OR REPLACE INTO user_settings (user_id, key, value) "
                "VALUES (?, 'cap_warned', '1')", (api_user["id"],),
            )

        db.notify(
            api_user["id"], "quota",
            f"{stored:,} of {cap:,} posts stored",
            body=("Capture stops at the cap. Everything else, Sage, remix, "
                  "ideas, and export, stays exactly as it is."),
            url="/pricing",
        )
    except Exception:
        pass                             # a nudge is never worth failing a capture


@app.route("/api/capture", methods=["POST", "OPTIONS"])
def api_capture():
    """Ingest a batch of posts scraped by the extension.

    Authenticated by API key rather than session cookie: this endpoint is
    called cross-origin from facebook.com, and accepting ambient browser
    authority there would let any page drive it for a signed-in user.
    """
    if request.method == "OPTIONS":
        return "", 204

    api_user = auth.user_for_api_key(request.headers.get("X-Outlier-Key", "").strip())
    if not api_user:
        return jsonify({
            "ok": False,
            "error": "Invalid or missing API key — copy it from your account "
                     "page into the extension.",
        }), 401

    payload = request.get_json(silent=True)
    if not payload:
        return jsonify({"ok": False, "error": "Expected a JSON body"}), 400

    source = payload.get("source") or {}
    posts = payload.get("posts") or []

    if not source.get("fb_id"):
        return jsonify({"ok": False, "error": "source.fb_id is required"}), 400
    if not isinstance(posts, list):
        return jsonify({"ok": False, "error": "posts must be a list"}), 400

    allowed, limit_reason = billing.capture_allowed(api_user)
    if allowed is False:
        return jsonify({"ok": False, "error": limit_reason, "upgrade": True}), 402

    # Runaway guards. Nothing rate-limited this at all, so a looping extension
    # or a retry storm could write until the disk filled and the first symptom
    # would have been every account's captures failing at once.
    #
    # A batch over the ceiling is TRUNCATED and the remainder reported, rather
    # than rejected whole: the same shape as the existing per-post failure
    # reporting, and it means a legitimate oversized scan still lands.
    throttled = 0
    if len(posts) > billing.INGEST_PER_REQUEST:
        throttled = len(posts) - billing.INGEST_PER_REQUEST
        posts = posts[:billing.INGEST_PER_REQUEST]

    # The free cap, applied to this batch rather than only to the moment
    # before it. Anything over the remaining allowance is reported back with
    # the upgrade prompt, so the number on the pricing page is the number.
    over_cap = 0
    allowance = billing.capture_room(api_user)
    if allowance is not None and len(posts) > allowance:
        over_cap = len(posts) - allowance
        posts = posts[:allowance]

    room, used_this_hour = billing.ingest_burst(api_user["id"], len(posts))
    if room < len(posts):
        throttled += len(posts) - room
        posts = posts[:room]
        log.warning("capture: throttled account %s — %d posts already sent this "
                    "hour", api_user["id"], used_this_hour)
    if not posts and over_cap:
        allowed_reason = (
            "Free covers %d posts and you've reached it, so these %d weren't "
            "stored. Upgrade and keep scanning — there's no total cap on Pro."
            % (billing.FREE_LIMITS["posts"], over_cap))
        return jsonify({"ok": False, "error": allowed_reason,
                        "upgrade": True, "over_cap": over_cap}), 402
    if not posts:
        return jsonify({
            "ok": False,
            "error": ("That's %d posts in an hour, which is far more than a scan "
                      "sends — so something is repeating. Nothing was stored. "
                      "Give it an hour, and tell us if it keeps happening."
                      % used_this_hour),
            "throttled": throttled,
        }), 429

    new_count = 0
    with db.get_db() as conn:
        # Cached: a feed batch carries a source object on most rows, and
        # several dozen of them resolve to the same handful of groups.
        source_ids = {}

        def resolve(spec):
            fb_id = str(spec["fb_id"])
            if fb_id not in source_ids:
                source_ids[fb_id] = db.upsert_source(
                    conn,
                    fb_id=fb_id,
                    kind=spec.get("kind", "group"),
                    name=spec.get("name") or "Untitled source",
                    url=spec.get("url"),
                    member_count=spec.get("member_count"),
                    user_id=api_user["id"],
                )
            return source_ids[fb_id]

        # Resolved lazily. On a feed capture every post carries its own
        # origin, so creating the page-level "Home feed" source would leave an
        # empty row cluttering /groups that the user never captured.
        source_id = None

        # The operator's own name, stripped here rather than in the extension.
        #
        # Every previous attempt at this tried to recognise the reader's name
        # from Facebook's markup, and every one of them missed. Doing it on
        # the server means it does not depend on finding the right container,
        # and it does not depend on which build of the extension is installed
        # — an old extension that still sends "Jeff" gets it stripped anyway.

        # How many authors each short caption in THIS batch has already
        # appeared under — asked once for the whole batch rather than once per
        # post, which grew with everything the account had ever captured.
        author_counts = db.caption_author_counts(
            conn, api_user["id"], [p.get("body") for p in posts])

        # The same tests the cleanup sweep runs, applied as posts arrive.
        # They only ever ran when the operator pressed "Clean captions", so a
        # scan re-imported the junk the last sweep had removed and the fix
        # lasted exactly until the next scroll.
        caption_context = db.ingest_caption_context(conn, api_user["id"])

        # The same tally, but for THIS batch.
        #
        # caption_author_counts reads stored posts, so when Facebook prints a
        # name as the caption on two people's posts and both arrive in the
        # same scan, neither is stored yet and the count is zero. It was
        # caught on the next scan, which is a lag nobody should have to know
        # about. Counting within the batch as well closes it.
        batch_authors = {}
        for _p in posts:
            _b = (_p.get("body") or "").strip()
            if _b and db.furniture_caption(_b):
                batch_authors.setdefault(_b, set()).add(
                    (_p.get("author_name") or "").strip().lower())

        capture_failure = None

        # One malformed post used to cost the whole batch.
        #
        # Anything raising inside this loop aborted the request with a 500, so
        # fifty good posts were rejected because of one — and the extension,
        # seeing a failed batch, put all fifty back on the queue to fail the
        # same way on the next sweep. The post that cannot be stored is now
        # skipped and named, and the other forty-nine land.
        failed = []

        for post in posts:
            if not post.get("fb_post_id"):
                continue

            try:
                # A post captured from the home or groups feed carries its own
                # origin, because the post above it came from somewhere else.
                # Filing a whole feed under one source would score unrelated
                # posts against a shared median, which is the one thing this
                # product must not do.
                post_source = post.get("source")
                if isinstance(post_source, dict) and post_source.get("fb_id"):
                    post_source_id = resolve(post_source)
                else:
                    if source_id is None:
                        source_id = resolve(source)
                    post_source_id = source_id

                author_id = db.upsert_author(
                    conn,
                    name=post.get("author_name"),
                    profile_url=post.get("author_url"),
                )

                # A caption that has already arrived under other people's names
                # is not a caption.
                #
                # This needs no setting and no knowledge of whose name it is.
                # Two different authors do not write the same one-word post, so
                # a single token already seen under two or more authors is page
                # furniture whatever it says — which is what catches the case
                # the name filter misses when nobody has filled the field in.
                _body = (post.get("body") or "").strip()
                # Stored history or this batch — either is evidence that no one
                # person wrote it. max(), not a sum: the same author can appear
                # in both, and over-counting would clear a real caption.
                _authors = max(author_counts.get(_body, 0),
                               len(batch_authors.get(_body, ())))
                if db.furniture_caption(_body) and _authors >= 2:
                    post["body"] = ""
                    post["body_from_image"] = 0

                # Generated ids and stray names, caught on the way in rather
                # than left for a sweep. A unique token can never be caught by
                # the multi-author test above — it appears exactly once, under
                # one author — so nothing was catching these at all.
                junk = db.caption_junk_kind(
                    post.get("body"),
                    bool(post.get("body_from_image")),
                    caption_context["known_names"],
                    caption_context["repeated"],
                )
                if junk:
                    post["body"] = ""
                    post["body_from_image"] = 0

                if db.upsert_post(conn, post_source_id, author_id, post,
                                  user_id=api_user["id"]):
                    new_count += 1

            except Exception as exc:              # noqa: BLE001 - recorded, not swallowed
                # Named and counted, never silently dropped. The traceback goes
                # to the log and the summary to the admin page, so a post that
                # cannot be stored is a visible fact rather than a number that
                # quietly fails to add up.
                #
                # The message is only BUILT here. Writing it needs its own
                # connection, which would queue behind the write lock this
                # block still holds — the same trap the capture-cap warning
                # below documents. set_setting never raises, so getting this
                # wrong loses the diagnostic silently.
                failed.append(post.get("fb_post_id"))
                capture_failure = "%s: %s on post %s: %s" % (
                    datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    type(exc).__name__, post.get("fb_post_id"), exc)
                log.exception("capture: post %s could not be stored",
                              post.get("fb_post_id"))

        # The capture log points at the page-level source when there is one;
        # for a feed scan it points at whichever source the batch touched.
        logged_source = source_id
        if logged_source is None and source_ids:
            logged_source = next(iter(source_ids.values()))
        conn.execute(
            "INSERT INTO captures (user_id, source_id, post_count, new_count) "
            "VALUES (?, ?, ?, ?)",
            (api_user["id"], logged_source, len(posts), new_count),
        )

    # AFTER the transaction closes, never inside it.
    #
    # This sat inside the `with` block and opened its own connection, so it
    # queued behind the write lock the block still held — eight seconds of
    # busy_timeout, then an exception, then swallowed. Every capture would
    # have paid that stall and the warning would never once have fired.
    _warn_approaching_cap(api_user)

    # Also after the transaction closes, for the same reason.
    if new_count:
        funnel.record(api_user["id"], "first_capture")

    # Outside the transaction, for the reason given at the failure site.
    if capture_failure:
        db.set_setting(CAPTURE_ERROR_KEY, capture_failure)
    if failed:
        log.warning("capture: %d of %d posts could not be stored (%s)",
                    len(failed), len(posts), ", ".join(str(f) for f in failed[:5]))

    return jsonify({
        "ok": True,
        "received": len(posts),
        "new": new_count,
        # Stated rather than left to be inferred from a count that does not
        # add up. The extension shows this so a partial batch is visible at
        # the moment it happens.
        "skipped": len(failed),
        # Accepted, but over a runaway ceiling — said out loud so a batch that
        # was cut short is never mistaken for one that all landed.
        "throttled": throttled,
        # Over the free allowance: stored what fitted, and says how many did
        # not, so a batch cut short by the cap is never mistaken for one that
        # all landed.
        "over_cap": over_cap,
        "upgrade": bool(over_cap),
        "source_id": logged_source,
        # WHOSE dashboard these landed in.
        #
        # The extension carries its own API key, so it delivers to whichever
        # account minted that key — not to whoever happens to be signed in on
        # the dashboard. When those differ the server accepts everything and
        # reports success, and the dashboard correctly shows nothing, because
        # the posts are not that account's. From the outside that is
        # indistinguishable from data being lost, and it is the third time
        # today something has been invisible rather than wrong.
        #
        # Saying the account name on every batch makes the mismatch obvious in
        # the moment: if that is not you, the key is the problem.
        "account": db.display_name(api_user),
        "sources_touched": len(source_ids),
    })


# ---------------------------------------------------------------- actions


@app.route("/verify-email/<token>")
def verify_email(token):
    """Confirm the mailbox, but only for the account that is signed in.

    The link proves the inbox. The session proves the password. Either one
    alone would let the wrong person finish the other's signup.
    """
    try:
        claimed = int((token or "").split(".", 1)[0])
    except ValueError:
        claimed = None
    user = auth.current_user()
    if not user or user["id"] != claimed:
        return render_template(
            "login.html", error=None, allow_signups=ALLOW_SIGNUPS,
            verify_note="Sign in with that account, then open the confirmation link again.",
            version=APP_VERSION,
        )
    confirmed, error = auth.confirm_email(token)
    if error or not confirmed:
        return render_template(
            "login.html", error=error or "That confirmation link is not valid.",
            allow_signups=ALLOW_SIGNUPS, verify_note=None, version=APP_VERSION,
        ), 400
    g.pop("user", None)
    return redirect(url_for("feed"))


@app.route("/api/save/<int:post_id>", methods=["POST"])
@auth.login_required
def api_save(post_id):
    with db.get_db() as conn:
        post = conn.execute(
            "SELECT id FROM posts WHERE id = ? AND user_id = ?",
            (post_id, _uid())).fetchone()
        if not post:
            return jsonify({"ok": False, "error": "Not found"}), 404
        existing = conn.execute(
            "SELECT id FROM saved WHERE post_id = ? AND user_id = ?", (post_id, _uid())
        ).fetchone()
        if existing:
            conn.execute("DELETE FROM saved WHERE post_id = ? AND user_id = ?",
                         (post_id, _uid()))
            saved = False
        else:
            conn.execute("INSERT INTO saved (post_id, user_id) VALUES (?, ?)",
                         (post_id, _uid()))
            saved = True
    return jsonify({"ok": True, "saved": saved})


@app.route("/api/remix/<int:post_id>", methods=["POST"])
@auth.login_required
def api_remix(post_id):
    blocked = _ai_gate("remix")
    if blocked:
        return blocked

    body = request.get_json(silent=True) or {}
    angles = body.get("angles") or None
    # The operator's own steer. Optional — with none supplied the variants are
    # assembled exactly as they were before.
    instructions = (body.get("instructions") or "").strip()

    # An opening line the operator picked, usually one that already beat this
    # group's median. Folded into the steer rather than added as a separate
    # argument, because it IS a steer — the strongest one available.
    hook = (body.get("hook") or "").strip()[:200]
    if hook:
        instructions = (
            'Open with this exact line, or something very close to it: "%s"\n%s'
            % (hook, instructions)).strip()

    post, scored = _scored_post(post_id)
    if not post:
        return jsonify({"ok": False, "error": "Post not found"}), 404

    result, error = remix.remix_post(post, angles=angles, instructions=instructions,
                                     mode=remix.clean_mode(body.get("mode")))
    if error:
        return jsonify({"ok": False, "error": error}), 400

    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO remixes (post_id, user_id, angle, output, model) "
            "VALUES (?, ?, ?, ?, ?)",
            (post_id, _uid(), ",".join(angles or []), json.dumps(result), remix.MODEL),
        )

    return jsonify({"ok": True, "result": result})


@app.route("/api/graphic", methods=["POST"])
@auth.login_required
def api_graphic():
    """Turn a remix variant's hook into a shareable illustration (OpenAI)."""
    blocked = _ai_gate("graphic")
    if blocked:
        return blocked
    body = request.get_json(silent=True) or {}
    hook = (body.get("hook") or body.get("text") or "").strip()
    # The operator's own art direction. Optional — with none supplied the
    # house style applies exactly as it did before.
    instructions = (body.get("instructions") or body.get("prompt") or "").strip()
    # The variant's full copy, not just its opening line. A hook describes no
    # scene, so illustrating one produced pictures unrelated to the post.
    copy = (body.get("body") or "").strip()

    # "Another like the one that worked." The brief comes from the post's own
    # captured image_text and image_desc — never from a picture we re-host,
    # and never invented: a post with neither yields None, and the button that
    # sends this is not offered in the first place.
    like_original = None
    note = ""
    if body.get("like_post_id"):
        original, scored = _scored_post(body["like_post_id"])
        if not original:
            return jsonify({"ok": False, "error": "Post not found"}), 404
        like_original = remix.original_graphic_brief(original)
        if not like_original:
            return jsonify({
                "ok": False,
                "error": "That post has no graphic to make another one like.",
            }), 400

        # Read the actual picture, once, the first time somebody asks.
        #
        # Facebook's alt text yields "2 people, ocean" — six words, which is
        # why echoes used to look nothing like the post they came from. This
        # looks at the image itself. Cached on the row: the picture does not
        # change, and it costs a call.
        if not like_original.get("image_style") and like_original.get("has_image"):
            described, describe_error = remix.describe_original_graphic(original)
            if described:
                like_original["image_style"] = described
                with db.get_db() as conn:
                    conn.execute(
                        "UPDATE posts SET image_style = ? WHERE id = ? AND user_id = ?",
                        (described, original["id"], _uid()))
            else:
                log.warning("could not read the original graphic on post %s: %s",
                            original["id"], describe_error)
                # Nothing left to be "like": no readable picture, no alt text,
                # no description. This used to refuse outright, which turned a
                # degraded result into no result — somebody who asked for a
                # picture got an error about expired Facebook links instead.
                #
                # The words are still worth illustrating, and since variants now
                # stay on the original's subject, a graphic built from them is
                # about the right thing. So it goes ahead and says what it could
                # not do, rather than dead-ending.
                if not like_original.get("image_text") and not like_original.get("image_desc"):
                    like_original = None
                    note = (
                        "Couldn't read the original picture, so this one "
                        "illustrates the words instead. " + (describe_error or "")
                    ).strip()

    if not hook and not instructions and not copy and not like_original:
        return jsonify({"ok": False, "error": "Nothing to illustrate."}), 400

    # The words to set into the picture, when the operator asked for that.
    # Capped in generate_graphic, because lettering is what image models are
    # worst at and a long line comes back as confident nonsense.
    caption_text = (body.get("caption_text") or "").strip()

    drew = {}
    image, error = remix.generate_graphic(
        hook, instructions=instructions, body=copy,
        like_original=like_original, caption_text=caption_text, detail=drew)
    if error:
        return jsonify({"ok": False, "error": error}), 400

    # The fallback to the older model is the one failure that looks like bad
    # taste rather than a fault: the picture arrives, and it is visibly worse.
    # Said out loud, with what to do about it.
    if drew.get("model") == "dall-e-3":
        note = (note + " " if note else "") + (
            "Drawn with DALL·E 3. Your OpenAI key cannot reach gpt-image-1, "
            "which makes noticeably better pictures. Verifying your "
            "organisation in the OpenAI dashboard unlocks it.")
    # `note` is how a partial success reports itself: the picture was made, but
    # not in the way that was asked for.
    return jsonify({"ok": True, "image": image, "note": note})


@app.route("/api/demo", methods=["POST", "DELETE"])
@auth.login_required
def api_demo():
    """Load or clear clearly-labelled sample data.

    Without the extension installed the app has nothing to show, which makes it
    impossible to tell a working install from a broken one. Demo posts are
    flagged is_demo=1 and can be wiped in one call.
    """
    if request.method == "DELETE":
        db.clear_demo_data(_uid())
        return jsonify({"ok": True, "cleared": True})

    count = seed_demo_data(_uid())
    return jsonify({"ok": True, "seeded": count})


@app.route("/api/source/<int:source_id>", methods=["DELETE", "PATCH"])
@auth.login_required
def api_source(source_id):
    """Rename or delete a single source and everything under it."""
    if request.method == "PATCH":
        body = request.get_json(silent=True) or {}
        fields, values = [], []

        if "name" in body:
            name = (body.get("name") or "").strip()
            if not name:
                return jsonify({"ok": False, "error": "Name cannot be empty"}), 400
            fields.append("name = ?")
            values.append(name[:120])

        if "kind" in body:
            kind = (body.get("kind") or "").strip().lower()
            if kind not in ("group", "profile", "page"):
                return jsonify({"ok": False, "error": "Invalid kind"}), 400
            fields.append("kind = ?")
            values.append(kind)

        if not fields:
            return jsonify({"ok": False, "error": "Nothing to update"}), 400

        with db.get_db() as conn:
            values.extend([source_id, _uid()])
            updated = conn.execute(
                f"UPDATE sources SET {', '.join(fields)} WHERE id = ? AND user_id = ?",
                values,
            )
            if not updated.rowcount:
                return jsonify({"ok": False, "error": "Not found"}), 404
        return jsonify({"ok": True})

    # Captures reference sources, and saved/remix rows reference posts, so the
    # dependents have to go before the source itself or the FK trips.
    with db.get_db() as conn:
        post_ids = [r["id"] for r in conn.execute(
            "SELECT id FROM posts WHERE source_id = ? AND user_id = ?",
            (source_id, _uid()),
        ).fetchall()]
        for post_id in post_ids:
            conn.execute("DELETE FROM remixes WHERE post_id = ? AND user_id = ?",
                         (post_id, _uid()))
            conn.execute("DELETE FROM saved WHERE post_id = ? AND user_id = ?",
                         (post_id, _uid()))
        conn.execute("DELETE FROM posts WHERE source_id = ? AND user_id = ?",
                     (source_id, _uid()))
        # Their cached pictures go with them, or the disk keeps paying for a
        # group the user deleted.
        images.forget(post_ids)
        conn.execute("DELETE FROM captures WHERE source_id = ? AND user_id = ?",
                     (source_id, _uid()))
        removed = conn.execute(
            "DELETE FROM sources WHERE id = ? AND user_id = ?", (source_id, _uid())
        )
        if not removed.rowcount:
            return jsonify({"ok": False, "error": "Not found"}), 404

    return jsonify({"ok": True, "deleted": len(post_ids)})


@app.route("/api/open-folder", methods=["POST"])
@auth.login_required
def api_open_folder():
    """Open the extension folder in the OS file manager.

    Loading an unpacked extension means handing Chrome a folder, and finding
    that folder is the step people get stuck on. The dashboard runs on the
    same machine as the folder, so it can just open it.

    The path is fixed in code and never taken from the request, and the route
    only answers local callers — this exists to save a person a file hunt, not
    to expose a file manager.
    """
    if request.remote_addr not in ("127.0.0.1", "::1", "localhost"):
        return jsonify({"ok": False, "error": "Local requests only"}), 403

    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "extension")
    if not os.path.isdir(folder):
        return jsonify({"ok": False, "error": "Extension folder not found"}), 404

    try:
        if sys.platform == "win32":
            # startfile takes no shell, so there is nothing to inject into.
            os.startfile(folder)  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.run(["open", folder], check=True)
        else:
            subprocess.run(["xdg-open", folder], check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        return jsonify({"ok": False, "error": f"Could not open it: {exc}"}), 500

    return jsonify({"ok": True, "path": folder})


def _require_admin():
    """The owner, or nothing. Returns the user or None."""
    user = auth.current_user()
    return user if (user and billing.is_admin(user)) else None


@app.route("/admin")
@auth.login_required
def admin():
    """Traffic and signups, for whoever owns the install."""
    if not _require_admin():
        return render_template("403.html", version=APP_VERSION), 403

    days = request.args.get("days", type=int) or 30
    days = max(1, min(days, 365))

    import user_health
    return render_template(
        "admin.html",
        health=user_health.report(),
        funnel=funnel.report(days),
        problem_labels=user_health.PROBLEM_LABELS,
        problem_advice=user_health.PROBLEM_ADVICE,
        traffic=db.traffic_summary(days),
        users=db.recent_users(50),
        # Who is locked out right now, and whether this instance can even
        # send them a link on its own.
        pending_resets=db.pending_reset_requests(),
        backups=backup.listing(),
        # The database, its snapshots, the picture cache and what is left —
        # three of those grow on their own and none of them was reported.
        storage=backup.storage(),
        keep_backups=backup.KEEP,
        # Who holds the most, so one runaway account is visible before it is
        # the reason nobody's captures work.
        biggest=db.biggest_accounts(8),
        ingest_per_hour=billing.INGEST_PER_HOUR,
        # A DRY RUN by default: what retention would remove, so the rule can be
        # read against real accounts before it is ever allowed to delete.
        retention=retention.report(),
        floor_per_source=retention.FLOOR_PER_SOURCE,
        image_cache=images.usage(),
        image_cache_max=images.MAX_CACHE_BYTES,
        # Who is spending the owner's key, so abuse is visible before it is
        # a bill rather than after.
        ai_usage=db.ai_usage_summary(),
        # What each feature costs, not just how often it ran.
        ai_cost=db.ai_cost_by_kind(30),
        ai_limits=billing.AI_LIMITS,
        shared_key=bool(os.environ.get("ANTHROPIC_API_KEY")
                        or os.environ.get("OPENAI_API_KEY")),
        email=mailer.config_summary(),
        # Whether the onboarding email is switched on, how much has gone out,
        # and how many dormant accounts are queued behind the switch.
        outreach=outreach.status(),
        # The operator's own sources, so a snapshot of real captures can be
        # exported into the sample set new accounts are seeded with.
        my_sources=[s for s in _sources_with_stats() if not s["is_demo"]],
        snapshot=demo_snapshot.summary(),
        min_sample=outliers.MIN_SAMPLE,
        default_per_source=demo_snapshot.DEFAULT_POSTS_PER_SOURCE,
        max_per_source=demo_snapshot.MAX_POSTS_PER_SOURCE,
        # The provider's own words about the last failed send, if any.
        mail_error=db.get_setting(MAIL_ERROR_KEY, ""),
        # And the last thing that crashed, which the extension can only ever
        # report to the operator as a status code.
        capture_error=db.get_setting(CAPTURE_ERROR_KEY, ""),
        unhandled_error=db.get_setting(UNHANDLED_ERROR_KEY, ""),
        # Presence only, never the values — an admin page is still a web page.
        stripe={
            "key": bool(os.environ.get("STRIPE_SECRET_KEY")),
            "webhook": bool(os.environ.get("STRIPE_WEBHOOK_SECRET")),
        },
        days=days,
        version=APP_VERSION,
        active="admin",
    )


# -------------------------------------------------------------- feedback


def _display_name(user):
    """What one account is called when another account sees it.

    This used to split the email at the @, which for most people publishes
    their actual name — jeffrandle@gmail.com reads as "jeffrandle" — and made
    two people called jeff at different providers into one handle. It is
    db.display_name now: the name they chose, or a member number, and never
    anything reconstructed out of an address.
    """
    return db.display_name(user)


@app.route("/feedback")
@auth.login_required
def feedback_board():
    user = auth.current_user()
    status = request.args.get("status")
    sort = "new" if request.args.get("sort") == "new" else "top"
    items = db.list_feedback(user["id"], status=status, sort=sort)
    for item in items:
        item["author"] = db.display_name(
            {"username": item.get("author_username"), "id": item.get("user_id")})
        item.pop("author_username", None)   # never reaches the template
    return render_template(
        "feedback.html",
        items=items,
        status=status or "",
        sort=sort,
        is_admin=bool(billing.is_admin(user)),
        statuses=db.FEEDBACK_STATUSES,
        version=APP_VERSION,
        active="feedback",
    )


@app.route("/api/username", methods=["POST"])
@auth.login_required
def api_username():
    user = auth.current_user()
    body = request.get_json(silent=True) or {}
    ok, error = db.set_username(user["id"], body.get("username"))
    if not ok:
        return jsonify({"ok": False, "error": error}), 400
    return jsonify({"ok": True, "username": (body.get("username") or "").strip()})


@app.route("/api/feedback", methods=["POST"])
@auth.login_required
def api_feedback_create():
    user = auth.current_user()
    body = request.get_json(silent=True) or {}
    title = (body.get("title") or "").strip()
    if not title:
        return jsonify({"ok": False, "error": "Give it a one-line summary."}), 400

    kind = body.get("kind") if body.get("kind") in ("bug", "idea") else "idea"
    fid = db.create_feedback(user["id"], kind, title, body.get("body"))

    # The owner hears about it immediately. This is the entire point of the
    # feature from their side — a report nobody sees is a report nobody fixes.
    db.notify_admins(
        "feedback",
        ("Bug report: " if kind == "bug" else "Idea: ") + title[:120],
        body="From " + _display_name(user),
        url="/feedback",
    )
    return jsonify({"ok": True, "id": fid})


@app.route("/api/feedback/<int:feedback_id>/vote", methods=["POST"])
@auth.login_required
def api_feedback_vote(feedback_id):
    user = auth.current_user()
    if not db.get_feedback(feedback_id):
        return jsonify({"ok": False, "error": "Not found"}), 404
    voted, total = db.toggle_vote(feedback_id, user["id"])
    return jsonify({"ok": True, "voted": voted, "votes": total})


@app.route("/api/feedback/<int:feedback_id>/status", methods=["POST"])
@auth.login_required
def api_feedback_status(feedback_id):
    """Owner only. Moving an item tells everyone who backed it."""
    if not _require_admin():
        return jsonify({"ok": False, "error": "Not allowed"}), 403

    item = db.get_feedback(feedback_id)
    if not item:
        return jsonify({"ok": False, "error": "Not found"}), 404

    body = request.get_json(silent=True) or {}
    status = (body.get("status") or "").strip()
    if not db.set_feedback_status(feedback_id, status, body.get("note")):
        return jsonify({"ok": False, "error": "Unknown status"}), 400

    # Told to everyone who asked for it, not just whoever filed it. Backing
    # something and then never hearing what happened to it is how a feedback
    # board turns into a place people stop bothering with.
    told = set(db.feedback_voters(feedback_id))
    told.add(item["user_id"])
    headline = {
        "planned": "Planned: ",
        "shipped": "Shipped: ",
        "declined": "Not planned: ",
        "open": "Reopened: ",
    }.get(status, "Updated: ")
    for uid in told:
        db.notify(uid, "feedback", headline + item["title"][:120],
                  body=body.get("note") or None, url="/feedback")

    return jsonify({"ok": True, "status": status, "notified": len(told)})


# ----------------------------------------------------------- notifications


@app.route("/api/notifications")
@auth.login_required
def api_notifications():
    user = auth.current_user()
    return jsonify({
        "ok": True,
        "unread": db.unread_count(user["id"]),
        "items": db.notifications_for(user["id"], limit=20),
    })


@app.route("/api/notifications/read", methods=["POST"])
@auth.login_required
def api_notifications_read():
    """Mark one as read, or all of them if no id is given."""
    user = auth.current_user()
    body = request.get_json(silent=True) or {}
    unread = db.mark_notifications_read(user["id"], body.get("id"))
    return jsonify({"ok": True, "unread": unread})


@app.route("/api/post/<int:post_id>", methods=["DELETE"])
@auth.login_required
def api_delete_post(post_id):
    """Delete one captured post, from the card it is on."""
    if not db.delete_post(post_id, _uid()):
        return jsonify({"ok": False, "error": "Not found"}), 404
    return jsonify({"ok": True, "deleted": post_id})


@app.route("/api/clean-captions", methods=["POST"])
@auth.login_required
def api_clean_captions():
    """Blank captions on stored posts that were never captions.

    The capture-side fixes only change rows written after them, so a dashboard
    full of posts titled with a name or a link-card domain stays that way
    forever without this. Deliberately not a reset: no post is deleted, no
    number moves, no baseline shifts.
    """
    body = request.get_json(silent=True) or {}
    raw = body.get("names") or body.get("name") or []
    names = [raw] if isinstance(raw, str) else list(raw)[:5]
    names = [n for n in (str(x).strip() for x in names) if n]

    # Remembered, not just used once. Cleaning the old rows and stopping new
    # ones are the same problem, and typing the name twice to solve both is a
    # trap — the second half quietly never gets done.
    if names:
        sage.set_setting(db.VIEWER_NAMES_KEY, ", ".join(names)[:200])

    result = db.clean_captions(_uid(), names=names)
    return jsonify({"ok": True, **result})


@app.route("/api/reset", methods=["POST"])
@auth.login_required
def api_reset():
    """Wipe every captured post, keeping nothing but an empty schema.

    Needed when a capture ran with broken extractors: those posts carry zeroed
    engagement and wrong source names, which poisons every baseline they touch.
    Re-capturing is the only fix, and that has to start from clean.
    """
    result = db.clear_all_captures(_uid())
    return jsonify({"ok": True, "reset": True, **result})


@app.route("/api/export/<fmt>")
@auth.login_required
def api_export(fmt):
    """Export scored posts for pasting into an LLM or a spreadsheet.

    STREAMED, not assembled. This used to build every row as a dict, serialise
    the lot into one string, and copy that into a BytesIO — three copies of an
    account's entire corpus resident at once, on a 512MB instance, triggered by
    a button. A large account pressing Export could take the worker down, and
    with it everybody's captures, because there is one worker by design.

    Scoring still needs every row (a multiple is meaningless without its
    group's median), but the serialisation no longer keeps a second and third
    copy of it.
    """
    source_id = request.args.get("source_id", type=int)
    scored = outliers.score_posts(_fetch_posts(source_id=source_id))

    FIELDS = ("author", "source", "posted_at", "type", "likes", "comments",
              "shares", "outlier_multiple", "tier", "permalink", "body")

    def row_of(p):
        return {
            "author": p.get("author_name"),
            "source": p.get("source_name"),
            "posted_at": p.get("posted_at"),
            "type": p.get("post_type"),
            "likes": p.get("likes"),
            "comments": p.get("comments"),
            "shares": p.get("shares"),
            "outlier_multiple": p.get("outlier_multiple"),
            "tier": p.get("tier"),
            "permalink": p.get("permalink"),
            "body": (p.get("body") or "").strip(),
        }

    def csv_safe(value):
        """Stop a cell being read as a formula when the file is opened.

        A body that starts with =, +, -, @, a tab or a carriage return is a
        spreadsheet formula. An apostrophe makes it text.
        """
        if value is None:
            return ""
        text = value if isinstance(value, str) else str(value)
        if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + text
        return text

    def download(generate, mimetype, name):
        return Response(
            stream_with_context(generate()), mimetype=mimetype,
            headers={"Content-Disposition": 'attachment; filename="%s"' % name,
                     # Chunked and generated as it goes, so there is no length
                     # to promise and nothing worth a proxy caching.
                     "Cache-Control": "no-store"})

    if fmt == "json":
        def generate():
            yield "[\n"
            first = True
            for p in scored:
                yield ("" if first else ",\n") + json.dumps(row_of(p), indent=2)
                first = False
            yield "\n]\n"
        return download(generate, "application/json", "outlier-export.json")

    if fmt == "csv":
        import csv

        class Echo:
            """csv writes here and the line comes straight back, so nothing
            accumulates in a buffer that grows with the account."""
            def write(self, text):
                return text

        def generate():
            writer = csv.DictWriter(Echo(), fieldnames=list(FIELDS))
            yield writer.writerow(dict(zip(FIELDS, FIELDS)))
            for p in scored:
                row = row_of(p)
                yield writer.writerow({key: csv_safe(row[key]) for key in FIELDS})
        return download(generate, "text/csv", "outlier-export.csv")

    if fmt == "markdown":
        def generate():
            yield "# %s export\n\n" % APP_NAME
            for p in scored:
                row = row_of(p)
                headline = ("%sx" % row["outlier_multiple"]
                            if row["outlier_multiple"] is not None else "unscored")
                yield "## %s: %s in %s\n" % (headline, row["author"], row["source"])
                yield ("*%s reactions · %s comments · %s shares · %s · %s*\n\n"
                       % (row["likes"], row["comments"], row["shares"],
                          row["type"], row["posted_at"]))
                yield row["body"] + "\n\n"
        return download(generate, "text/markdown", "outlier-export.md")

    return jsonify({"ok": False, "error": "Use json, csv, or markdown"}), 400


@app.route("/extension/outlier-extension.zip")
@auth.login_required
def download_extension():
    """Zip the extension folder on the fly so the install button works."""
    import zipfile

    ext_dir = os.path.join(os.path.dirname(__file__), "extension")
    if not os.path.isdir(ext_dir):
        return jsonify({"ok": False, "error": "Extension folder missing"}), 404

    # The dashboard serving this zip is the dashboard the extension should
    # talk to, so stamp this origin into it on the way out. Without this a
    # hosted install starts life pointed at a localhost that was never
    # running, reports itself offline, and asks the user to paste a URL the
    # server already knows.
    home = request.url_root.rstrip("/")

    # No key is stamped into the zip, and downloading no longer rotates one.
    #
    # Baking a key in removed a setup step, but keys are stored hashed and
    # cannot be read back — so stamping one meant MINTING one, and every
    # download silently revoked the key the extension was already using.
    # Fourteen downloads later the extension held a dead key, kept sending
    # with it, and none of the captures landed.
    #
    # The dashboard's auto-connect covers this anyway: opening it while
    # signed in hands the extension a key with nothing to click, and issues
    # one when it is actually needed rather than one per download.
    api_key = ""

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for root, _dirs, files in os.walk(ext_dir):
            for name in files:
                path = os.path.join(root, name)
                arcname = os.path.relpath(path, ext_dir)

                if arcname.replace("\\", "/") == "background.js":
                    with open(path, "r", encoding="utf-8") as handle:
                        source = handle.read()

                    stamped, home_hits = re.subn(
                        r'const DEFAULT_ENDPOINT = "[^"]*"; /\*@@TALLGRASS_HOME@@\*/',
                        'const DEFAULT_ENDPOINT = "%s"; /*@@TALLGRASS_HOME@@*/'
                        % home.replace("\\", ""),
                        source,
                        count=1,
                    )
                    stamped, key_hits = re.subn(
                        r'const DEFAULT_API_KEY = "[^"]*"; /\*@@TALLGRASS_KEY@@\*/',
                        'const DEFAULT_API_KEY = "%s"; /*@@TALLGRASS_KEY@@*/'
                        % api_key.replace("\\", ""),
                        stamped,
                        count=1,
                    )
                    # A silent miss would ship the localhost default and an
                    # unkeyed extension to every user — the exact two steps
                    # this removes.
                    if not (home_hits and key_hits):
                        app.logger.error(
                            "extension zip: stamp markers not found "
                            "(home=%s key=%s); shipping unconfigured background.js",
                            home_hits, key_hits,
                        )
                    archive.writestr(arcname, stamped)
                    continue

                archive.write(path, arcname)
    buffer.seek(0)
    return send_file(buffer, mimetype="application/zip",
                     as_attachment=True, download_name="tallgrass-extension.zip")


@app.errorhandler(404)
def not_found(_error):
    return render_template("404.html", version=APP_VERSION), 404


db.init_db()

if __name__ == "__main__":
    # Debug (and the Werkzeug interactive debugger, which is remote code
    # execution) is off unless explicitly asked for with FLASK_DEBUG=1. Render
    # runs under gunicorn and never reaches this line, but a direct
    # `python app.py` in the wrong place must not expose a console.
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1",
            port=int(os.environ.get("PORT", 5050)))
