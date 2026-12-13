"""SQLite storage for captured Facebook posts.

Data only ever arrives from the Chrome extension as the user scrolls groups
and profiles they already have access to. There is no Facebook API that
exposes group post engagement, so the extension is the only ingest path.
"""

import logging
import os
import re
import sqlite3
from contextlib import contextmanager

log = logging.getLogger("tallgrass.db")

# Render's free tier has an ephemeral filesystem — set DATA_DIR to a mounted
# persistent disk in production or the database resets on every deploy.
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(__file__), "data"))
DB_PATH = os.path.join(DATA_DIR, "outlier.db")


def storage_is_ephemeral():
    """True when the database will not survive the next deploy.

    Render (and most PaaS free tiers) give each deploy a fresh filesystem.
    A SQLite file written there is destroyed on every push — captures simply
    vanish, with nothing in the UI to explain where they went. Detecting it
    lets the app say so instead of silently losing a user's work.
    """
    if os.environ.get("DATA_DIR"):
        return False   # explicitly pointed at a mounted disk
    # RENDER is set on every Render instance; the generic PORT+no-DATA_DIR
    # combination catches other PaaS hosts running the same way.
    return bool(os.environ.get("RENDER") or os.environ.get("DYNO"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    email                 TEXT UNIQUE NOT NULL,
    password_hash         TEXT NOT NULL,
    -- Bearer token for the extension. Only the hash is kept; the prefix is a
    -- lookup handle so a presented key resolves in one indexed query.
    api_key_prefix        TEXT UNIQUE,
    api_key_hash          TEXT,
    plan                  TEXT DEFAULT 'free',        -- free | pro
    billing_interval      TEXT,                       -- month | year
    stripe_customer_id    TEXT,
    stripe_subscription_id TEXT,
    subscription_status   TEXT,                       -- active | past_due | canceled
    current_period_end    TEXT,
    is_admin              INTEGER DEFAULT 0,
    -- 1 only after this person has opened a confirmation link while signed
    -- in. An address in ADMIN_EMAILS is not an admin until then.
    email_verified        INTEGER DEFAULT 0,
    -- Bumped when the password changes, so other browsers' cookies stop
    -- working. The browser that made the change stores the new value.
    session_version       INTEGER DEFAULT 0,
    created_at            TEXT DEFAULT CURRENT_TIMESTAMP,
    -- Set when the account was created through a promo (see billing.py).
    -- Checkout reads it to attach a trial. Null for everyone else.
    signup_offer          TEXT
);

CREATE INDEX IF NOT EXISTS idx_users_keyprefix ON users(api_key_prefix);

-- Password resets. Only the hash of the token is kept, for the same reason
-- only the hash of an API key is: a database read must not hand somebody a
-- working link into every account. `delivered` records whether an email
-- actually went out, so an operator can see which requests still need a hand.
CREATE TABLE IF NOT EXISTS password_resets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    token_hash  TEXT NOT NULL,
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP,
    expires_at  TEXT NOT NULL,
    used_at     TEXT,
    delivered   INTEGER DEFAULT 0,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

-- One row per lifecycle email actually sent to somebody.
--
-- The primary key is the whole point. Sending is decided by a sweep that any
-- page load can trigger, so without a uniqueness constraint two overlapping
-- requests would each read "not sent yet" and each send one — and the failure
-- mode of onboarding email is not a missing message, it is the same message
-- twice. INSERT OR IGNORE against this key is the claim: exactly one caller
-- gets the row, and it is the one that sends.
--
-- Deleted again if the send fails, so a temporary SMTP outage does not burn
-- somebody's only welcome.
CREATE TABLE IF NOT EXISTS outreach (
    user_id     INTEGER NOT NULL,
    kind        TEXT NOT NULL,          -- welcome | nudge
    sent_at     TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, kind),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

-- Generation calls, one row each.
--
-- Recorded ONLY when the call was billed to the instance owner's key. A user
-- who saved their own key is spending their own money and is nobody else's
-- problem, so metering them would be charging rent on their own petrol.
--
-- Exists because there was no record at all: an account could generate
-- unlimited images and the only way to find out was the bill.
CREATE TABLE IF NOT EXISTS ai_usage (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    kind        TEXT NOT NULL,          -- graphic | write | remix | sage | vision
    -- What the call actually cost, filled in when the provider answers.
    --
    -- The row used to be a kind and a timestamp, so "what does a remix cost"
    -- had no answer while every feature ran on the dearest model available.
    -- NULL means the call never reported back: an older row, a failure, or a
    -- path that does not record yet. Never read as zero cost.
    model            TEXT,
    input_tokens     INTEGER,
    output_tokens    INTEGER,
    cached_tokens    INTEGER,
    images           INTEGER,
    cost_usd         REAL,
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_ai_usage_user ON ai_usage(user_id, created_at);

CREATE INDEX IF NOT EXISTS idx_resets_hash ON password_resets(token_hash);
CREATE INDEX IF NOT EXISTS idx_resets_user ON password_resets(user_id);

CREATE TABLE IF NOT EXISTS sources (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    fb_id         TEXT UNIQUE NOT NULL,
    kind          TEXT NOT NULL,          -- 'group' | 'profile' | 'page'
    name          TEXT NOT NULL,
    url           TEXT,
    member_count  INTEGER,
    tracked       INTEGER DEFAULT 1,
    first_seen    TEXT DEFAULT CURRENT_TIMESTAMP,
    last_capture  TEXT
);

CREATE TABLE IF NOT EXISTS authors (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    fb_id         TEXT UNIQUE,
    name          TEXT NOT NULL,
    profile_url   TEXT
);

CREATE TABLE IF NOT EXISTS posts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    fb_post_id    TEXT UNIQUE NOT NULL,
    source_id     INTEGER REFERENCES sources(id),
    author_id     INTEGER REFERENCES authors(id),
    body          TEXT,
    permalink     TEXT,
    post_type     TEXT,                   -- reel | photo | video | album | link | text
    posted_at     TEXT,
    likes         INTEGER DEFAULT 0,
    comments      INTEGER DEFAULT 0,
    shares        INTEGER DEFAULT 0,
    video_plays   INTEGER DEFAULT 0,
    captured_at   TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at    TEXT DEFAULT CURRENT_TIMESTAMP,
    is_demo       INTEGER DEFAULT 0,
    -- 'post' or 'comment'. Comments are worth collecting — a reply that
    -- outperforms other replies says what the room actually responds to —
    -- but they must never share a baseline with posts, since their
    -- engagement is an order of magnitude smaller.
    item_type     TEXT DEFAULT 'post',
    parent_fb_id  TEXT,                   -- for comments: the post they sit under
    image_url     TEXT,                   -- primary visual, for the card thumbnail
    image_count   INTEGER DEFAULT 0,
    has_video     INTEGER DEFAULT 0,
    -- How the post was read. 'scan' is auto-scroll or a visible-post pass.
    -- 'scroll' is the user moving the page themselves. Scoring ignores it.
    capture_mode  TEXT DEFAULT 'scan'
);

CREATE TABLE IF NOT EXISTS saved (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id       INTEGER UNIQUE REFERENCES posts(id) ON DELETE CASCADE,
    note          TEXT,
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS remixes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id       INTEGER REFERENCES posts(id) ON DELETE CASCADE,
    angle         TEXT,
    output        TEXT NOT NULL,
    model         TEXT,
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS captures (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id     INTEGER REFERENCES sources(id),
    post_count    INTEGER DEFAULT 0,
    new_count     INTEGER DEFAULT 0,
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Key/value app settings, including the user's AI provider choice and key.
-- Keys are stored as supplied; this database is local and gitignored, but it
-- is plaintext on disk, which the Settings UI states explicitly.
CREATE TABLE IF NOT EXISTS settings (
    key           TEXT PRIMARY KEY,
    value         TEXT,
    updated_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Per-user configuration (AI provider, key, model). Separate from `settings`,
-- which stays global and holds app-level values such as the session secret.
CREATE TABLE IF NOT EXISTS user_settings (
    user_id       INTEGER NOT NULL,
    key           TEXT NOT NULL,
    value         TEXT,
    updated_at    TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, key)
);

CREATE TABLE IF NOT EXISTS sage_messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    role          TEXT NOT NULL,
    content       TEXT NOT NULL,
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

-- One row per page view, for the owner's own traffic numbers.
--
-- Deliberately not an analytics product. There is no third-party script, no
-- cookie beyond the session that already exists, and no raw address stored:
-- the visitor column is a salted hash, which is enough to count people twice
-- as one and not enough to identify anybody.
CREATE TABLE IF NOT EXISTS visits (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER,               -- NULL for signed-out visitors
    path          TEXT NOT NULL,
    visitor       TEXT,                  -- salted hash of address + agent
    referrer      TEXT,
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Things worth telling somebody about, for the owner and for users alike.
--
-- user_id is who it is FOR, never who caused it. A signup notifies every
-- admin, so one event writes several rows — which is what makes read state
-- per-person rather than global.
CREATE TABLE IF NOT EXISTS notifications (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL,
    kind          TEXT NOT NULL,         -- signup | capture | quota | system
    title         TEXT NOT NULL,
    body          TEXT,
    url           TEXT,
    read_at       TEXT,
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Bug reports and ideas, written by users about the product.
--
-- Deliberately NOT captured Facebook content. Everything here is the author's
-- own words about the software, which is what makes it safe to show to other
-- accounts — captured posts belong to strangers in private groups and never
-- leave the account that captured them.
CREATE TABLE IF NOT EXISTS feedback (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'idea',   -- bug | idea
    title         TEXT NOT NULL,
    body          TEXT,
    status        TEXT NOT NULL DEFAULT 'open',   -- open | planned | shipped | declined
    admin_note    TEXT,
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

-- One vote per person per item, enforced by the key rather than by care.
CREATE TABLE IF NOT EXISTS feedback_votes (
    feedback_id   INTEGER NOT NULL REFERENCES feedback(id) ON DELETE CASCADE,
    user_id       INTEGER NOT NULL,
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (feedback_id, user_id)
);

-- Groups the user already belongs to, harvested from their own sidebar.
--
-- Kept OUT of `sources` deliberately. A source drives a baseline and gets
-- scored against; a candidate is a group nobody has scanned yet and must
-- never enter that maths. They meet on fb_id, so a candidate lights up as
-- scanned the moment a real capture lands under the same id.
--
-- Nothing here is ever shown to another account. Group membership says what a
-- person cares about — their politics, their health, their money — and it is
-- the one thing this table would be worth sharing and must not be.
CREATE TABLE IF NOT EXISTS group_candidates (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL,
    fb_id         TEXT NOT NULL,
    name          TEXT,
    url           TEXT,
    relevance     INTEGER,           -- 0-100, from the user's own AI. NULL = unranked
    reason        TEXT,              -- one line, why it scored that
    dismissed     INTEGER DEFAULT 0,
    seen_at       TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, fb_id)
);

-- Comments on the user's own posts, read by the extension from an open post.
-- See comments.py. comment_key is Facebook's comment_id when the page gives
-- one, otherwise a hash of author and text. status is the user's ("done")
-- and a re-read never resets it; verdict is the extension's and always does.
CREATE TABLE IF NOT EXISTS comment_posts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL,
    post_key      TEXT NOT NULL,
    url           TEXT,
    title         TEXT,
    more_comments INTEGER DEFAULT 0,
    read_at       TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, post_key),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS post_comments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL,
    post_id        INTEGER NOT NULL,
    comment_key    TEXT NOT NULL,
    parent_key     TEXT,              -- NULL for a top-level comment
    author         TEXT,
    body           TEXT,
    url            TEXT,
    is_mine        INTEGER DEFAULT 0,
    verdict        TEXT,              -- top-level: unanswered|unknown|answered|yours
    hidden_replies INTEGER DEFAULT 0,
    position       INTEGER,
    status         TEXT DEFAULT 'open',
    first_seen_at  TEXT DEFAULT CURRENT_TIMESTAMP,
    seen_at        TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, post_id, comment_key),
    FOREIGN KEY (post_id) REFERENCES comment_posts(id) ON DELETE CASCADE
);

-- Messenger chats, as the chat list shows them. Deliberately no message text:
-- who the chat is with, its link, who spoke last, roughly when, and whether
-- the last message looked like an opportunity (decided in the browser). The
-- text itself goes to the AI only when a draft is asked for, and is never
-- kept. last_hash is a hash of the last message, so a new message can reopen
-- a chat marked done without the message being stored. See messages.py.
CREATE TABLE IF NOT EXISTS message_threads (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL,
    thread_key    TEXT NOT NULL,
    name          TEXT,
    url           TEXT,
    last_from     TEXT,              -- me | them
    last_at       TEXT,              -- approximate, UTC
    signal        TEXT,              -- opportunity | question | NULL
    unread        INTEGER DEFAULT 0,
    last_hash     TEXT,
    status        TEXT DEFAULT 'open',
    done_hash     TEXT,
    first_seen_at TEXT DEFAULT CURRENT_TIMESTAMP,
    seen_at       TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, thread_key),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

-- The first time each account reached each step between signing up and paying.
-- The primary key is the "first time only": later repeats are ignored. first_at
-- is NULL only for a step recovered from history with no known time. See
-- funnel.py.
CREATE TABLE IF NOT EXISTS funnel_events (
    user_id     INTEGER NOT NULL,
    step        TEXT NOT NULL,
    first_at    TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, step),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_posts_source ON posts(source_id);
CREATE INDEX IF NOT EXISTS idx_posts_captured ON posts(captured_at);
CREATE INDEX IF NOT EXISTS idx_posts_posted ON posts(posted_at);
CREATE INDEX IF NOT EXISTS idx_visits_created ON visits(created_at);
CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, read_at);
CREATE INDEX IF NOT EXISTS idx_feedback_status ON feedback(status, id);
"""


@contextmanager
def get_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    # A fresh connection per call, so each server thread owns its own and
    # never trips sqlite3's same-thread check.
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL lets the dashboard keep reading while the extension is writing.
    # Under the default rollback journal a capture batch blocks every page
    # load for its duration, which during a scan is most of the time.
    conn.execute("PRAGMA journal_mode = WAL")
    # NORMAL is the correct durability level under WAL for a web app: it drops a
    # disk sync on every commit — a large throughput gain for the write-heavy
    # capture path when many users scan at once — and cannot corrupt the file.
    # The only exposure is losing the last transaction on a power loss, and
    # captured posts are re-capturable, so that trade is right.
    conn.execute("PRAGMA synchronous = NORMAL")
    # Keep the scoring reads (which scan every post) off disk under load: a
    # larger page cache, memory-mapped reads, and in-memory temp sorts.
    conn.execute("PRAGMA cache_size = -16000")        # ~16 MB per connection
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA mmap_size = 134217728")      # 128 MB, shared mapping
    # Wait for a held write lock rather than failing instantly.
    conn.execute("PRAGMA busy_timeout = 8000")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def _columns(conn, table):
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


# Columns added to `posts` after the original schema. One definition, used
# twice in _migrate for the reason documented there.
_POST_COLUMNS = (
        ("image_url", "TEXT"),
        ("image_count", "INTEGER DEFAULT 0"),
        ("has_video", "INTEGER DEFAULT 0"),
        # Set when the body was read out of the graphic's alt text rather than
        # typed by the author, so the card can say so instead of implying the
        # poster wrote it.
        ("body_from_image", "INTEGER DEFAULT 0"),
        # 1 = a count was actually found, 0 = none were. NULL for rows captured
        # before the flag existed, whose provenance genuinely isn't known.
        ("engagement_read", "INTEGER"),
        # Words rendered INTO the graphic, from Facebook's own OCR. Kept even
        # when the post also has a typed caption, which the body cannot do —
        # body holds one or the other, and a meme with a caption used to lose
        # its lettering entirely.
        ("image_text", "TEXT"),
        # What the graphic DEPICTS, from Facebook's generated alt description.
        # A machine's words, never the author's, so this must never be shown
        # or used as the body. It exists so remixing a wordless photo post has
        # something true to work from instead of an empty string.
        ("image_desc", "TEXT"),
        # A real description of what the post's graphic LOOKS like, written by
        # a vision model that actually saw it. Facebook's alt text yields
        # "2 people, ocean" — six words, from which no image model could make
        # a sibling. Cached because it costs a call and the picture never
        # changes.
        ("image_style", "TEXT"),
        # scan or scroll. Missing on rows captured before the column existed,
        # which are scans. Scoring does not read it.
        ("capture_mode", "TEXT DEFAULT 'scan'"),
)


def _migrate(conn):
    """Bring an existing database up to the current schema.

    CREATE TABLE IF NOT EXISTS silently does nothing for a table that already
    exists, so anything added later has to be applied here or an upgraded
    install breaks on the first query that mentions it.
    """
    # A name the user picks for themselves.
    #
    # The feedback board needed something to show beside an item, and it was
    # deriving one from the email's local part. For a great many people that
    # IS their name — jeffrandle@gmail.com reads as "jeffrandle" — so the
    # board was publishing a thin disguise of an address nobody agreed to
    # share. It also collides: two people called jeff at different providers
    # were one handle. Until a name is chosen the display falls back to a
    # number, which is nobody's anything.
    if "username" not in _columns(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN username TEXT")

    # What each AI call cost. Added V29.9; before it the table counted calls
    # and nothing else.
    for column, kind in (("model", "TEXT"), ("input_tokens", "INTEGER"),
                         ("output_tokens", "INTEGER"), ("cached_tokens", "INTEGER"),
                         ("images", "INTEGER"), ("cost_usd", "REAL")):
        if column not in _columns(conn, "ai_usage"):
            conn.execute("ALTER TABLE ai_usage ADD COLUMN %s %s" % (column, kind))

    # Whether this person has asked not to be emailed about the product.
    #
    # Password resets ignore it, and must: a reset is something they asked for
    # in that moment, not something the app decided to tell them. Everything
    # in outreach.py checks it.
    if "email_optout" not in _columns(conn, "users"):
        conn.execute(
            "ALTER TABLE users ADD COLUMN email_optout INTEGER DEFAULT 0")

    # Which promo this account signed up through, if any. Checkout attaches a
    # trial from it. Added for the Black Friday 2026 month; null on every
    # account that existed before, which is what keeps their price unchanged.
    if "signup_offer" not in _columns(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN signup_offer TEXT")

    # Existing installs predate both columns. Fresh databases get them from
    # CREATE TABLE; this is the path an upgraded disk takes.
    user_cols = _columns(conn, "users")
    if "email_verified" not in user_cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN email_verified INTEGER DEFAULT 0")
    if "session_version" not in user_cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN session_version INTEGER DEFAULT 0")
    # Case-insensitive uniqueness, in the index rather than in a check that
    # has to be remembered at every call site.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username "
        "ON users(LOWER(username)) WHERE username IS NOT NULL"
    )

    # The Opportunities feature, removed. Keyword search turned out to dilute
    # what this product is — finding what broke out in groups you follow — and
    # it never worked well enough to earn the confusion.
    #
    # Dropped rather than left orphaned, so the schema says what the product
    # does. The daily backup on the persistent disk still contains the table
    # for as long as those are kept, which is the only copy of that data now.
    conn.execute("DROP TABLE IF EXISTS opportunities")

    # The last reply drafted for a comment, so a draft asked for on Facebook is
    # still there on the Comments page. Added after the table first shipped.
    # Sample rows, so a new account's Comments, Messages and Today show what
    # they are for. Removed the moment real ones are saved. See reply_samples.py.
    for table in ("comment_posts", "message_threads"):
        if "is_demo" not in _columns(conn, table):
            conn.execute("ALTER TABLE %s ADD COLUMN is_demo INTEGER DEFAULT 0" % table)

    # Where each relationship stands, the owner's note on it, and a snooze.
    # See pipeline.py. On comments and on chats alike.
    for table in ("post_comments", "message_threads"):
        cols = _columns(conn, table)
        for column in ("stage", "note", "snooze_until"):
            if column not in cols:
                conn.execute("ALTER TABLE %s ADD COLUMN %s TEXT" % (table, column))

    # The AI's label for a chat, when Messenger AI sorting is on: a few-word
    # reason, and the last-message fingerprint and basis it was judged on, so
    # a rescan's keyword guess never overwrites it until they write again.
    thread_cols = _columns(conn, "message_threads")
    for column in ("signal_reason", "ai_hash", "ai_basis"):
        if column not in thread_cols:
            conn.execute("ALTER TABLE message_threads ADD COLUMN %s TEXT" % column)

    comment_cols = _columns(conn, "post_comments")
    if "draft" not in comment_cols:
        conn.execute("ALTER TABLE post_comments ADD COLUMN draft TEXT")
    # They wrote again after your last reply — shown so "unanswered" on a
    # comment you did answer once is explained, not a mystery.
    # What an AI read of the comment makes of it: hot_lead, question, praise,
    # tag, spam or other, and why in a few words. See comments.triage.
    if "intent" not in comment_cols:
        conn.execute("ALTER TABLE post_comments ADD COLUMN intent TEXT")
    if "intent_reason" not in comment_cols:
        conn.execute("ALTER TABLE post_comments ADD COLUMN intent_reason TEXT")
    # The commenter's profile link, for Message them. Never the comment's link.
    if "author_url" not in comment_cols:
        conn.execute("ALTER TABLE post_comments ADD COLUMN author_url TEXT")
    if "came_back" not in comment_cols:
        conn.execute("ALTER TABLE post_comments ADD COLUMN came_back INTEGER DEFAULT 0")
    if "drafted_at" not in comment_cols:
        conn.execute("ALTER TABLE post_comments ADD COLUMN drafted_at TEXT")

    post_cols = _columns(conn, "posts")

    if "item_type" not in post_cols:
        conn.execute("ALTER TABLE posts ADD COLUMN item_type TEXT DEFAULT 'post'")
        conn.execute("UPDATE posts SET item_type = 'post' WHERE item_type IS NULL")
    if "parent_fb_id" not in post_cols:
        conn.execute("ALTER TABLE posts ADD COLUMN parent_fb_id TEXT")
    for column, ddl in _POST_COLUMNS:
        if column not in post_cols:
            conn.execute(f"ALTER TABLE posts ADD COLUMN {column} {ddl}")

    _migrate_multi_user(conn)

    # Again, afterwards, and deliberately.
    #
    # _migrate_multi_user rebuilds `posts` from a column list of its own, so
    # anything added by the loop above is dropped the moment that runs — which
    # is exactly what happened to image_style, silently, on every fresh
    # install. Re-checking against the rebuilt table means the loop is the
    # authority on which columns exist, and the next column added there cannot
    # fall into the same hole.
    post_cols = _columns(conn, "posts")
    for column, ddl in _POST_COLUMNS:
        if column not in post_cols:
            conn.execute(f"ALTER TABLE posts ADD COLUMN {column} {ddl}")


# Tables that gained an owner when the app became multi-user.
_OWNED_TABLES = ("sources", "posts", "saved", "remixes", "sage_messages", "captures")


def _migrate_multi_user(conn):
    """Scope every row to a user, and make identity uniqueness per-user.

    fb_id and fb_post_id were globally unique, which is wrong the moment two
    accounts exist: both may legitimately capture the same public group, and
    the second insert would be treated as a duplicate of the first — silently
    overwriting another account's row. Uniqueness has to be (user_id, fb_id).

    Each table is checked on its own. An earlier version short-circuited the
    whole function when `sources` already had user_id, so any table added to
    _OWNED_TABLES afterwards never got its column on a database that had
    already migrated — `captures` shipped that way and every /capture load
    died on "no such column: c.user_id".
    """
    existing = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}

    added = []
    for table in _OWNED_TABLES:
        if table in existing and "user_id" not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN user_id INTEGER")
            added.append(table)

    # Pre-existing data belongs to whoever was already using this install, so
    # it is handed to the first account rather than orphaned. If no account
    # exists yet, the first registration claims it (see claim_unowned_data).
    if added:
        owner = conn.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
        if owner:
            for table in added:
                conn.execute(
                    f"UPDATE {table} SET user_id = ? WHERE user_id IS NULL",
                    (owner["id"],)
                )

    if _needs_scoped_uniqueness(conn):
        _rebuild_with_scoped_uniqueness(conn)


def _needs_scoped_uniqueness(conn):
    """True while sources/posts still carry the old global UNIQUE constraint.

    Read from the stored DDL rather than a column check — the column can exist
    (ALTER TABLE above adds it) while the constraint is still global.
    """
    for table in ("sources", "posts"):
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name = ?", (table,)
        ).fetchone()
        if not row or not row["sql"]:
            continue
        ddl = re.sub(r"\s+", "", row["sql"]).upper()
        if "UNIQUE(USER_ID," not in ddl:
            return True
    return False


def _rebuild_with_scoped_uniqueness(conn):
    """Recreate sources and posts so their unique keys include user_id.

    SQLite cannot drop a UNIQUE constraint in place, so the table is rebuilt
    and the rows copied across.
    """
    conn.execute("PRAGMA foreign_keys = OFF")

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sources_new (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER,
            fb_id         TEXT NOT NULL,
            kind          TEXT NOT NULL,
            name          TEXT NOT NULL,
            url           TEXT,
            member_count  INTEGER,
            tracked       INTEGER DEFAULT 1,
            first_seen    TEXT DEFAULT CURRENT_TIMESTAMP,
            last_capture  TEXT,
            UNIQUE(user_id, fb_id)
        );
        INSERT INTO sources_new (id, user_id, fb_id, kind, name, url, member_count,
                                 tracked, first_seen, last_capture)
            SELECT id, user_id, fb_id, kind, name, url, member_count,
                   tracked, first_seen, last_capture FROM sources;
        DROP TABLE sources;
        ALTER TABLE sources_new RENAME TO sources;

        CREATE TABLE IF NOT EXISTS posts_new (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER,
            fb_post_id    TEXT NOT NULL,
            source_id     INTEGER,
            author_id     INTEGER,
            body          TEXT,
            permalink     TEXT,
            post_type     TEXT,
            posted_at     TEXT,
            likes         INTEGER DEFAULT 0,
            comments      INTEGER DEFAULT 0,
            shares        INTEGER DEFAULT 0,
            video_plays   INTEGER DEFAULT 0,
            captured_at   TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at    TEXT DEFAULT CURRENT_TIMESTAMP,
            is_demo       INTEGER DEFAULT 0,
            item_type     TEXT DEFAULT 'post',
            parent_fb_id  TEXT,
            image_url     TEXT,
            image_count   INTEGER DEFAULT 0,
            has_video     INTEGER DEFAULT 0,
            body_from_image INTEGER DEFAULT 0,
            engagement_read INTEGER,
            image_text    TEXT,
            image_desc    TEXT,
            image_style   TEXT,
            UNIQUE(user_id, fb_post_id)
        );
        INSERT INTO posts_new (id, user_id, fb_post_id, source_id, author_id, body,
                               permalink, post_type, posted_at, likes, comments,
                               shares, video_plays, captured_at, updated_at,
                               is_demo, item_type, parent_fb_id)
            SELECT id, user_id, fb_post_id, source_id, author_id, body,
                   permalink, post_type, posted_at, likes, comments,
                   shares, video_plays, captured_at, updated_at,
                   is_demo, COALESCE(item_type,'post'), parent_fb_id FROM posts;
        DROP TABLE posts;
        ALTER TABLE posts_new RENAME TO posts;

        CREATE INDEX IF NOT EXISTS idx_posts_source ON posts(source_id);
        CREATE INDEX IF NOT EXISTS idx_posts_user ON posts(user_id);
        CREATE INDEX IF NOT EXISTS idx_sources_user ON sources(user_id);
    """)

    conn.execute("PRAGMA foreign_keys = ON")


def promote_sole_account():
    """Make sure somebody owns this instance, and is not metered by it.

    create_user flags the first account as owner, but an install where that
    never happened — accounts made before admin existed, or a database
    restored from one — ends up with nobody flagged. Every account is then
    metered, including the person running the thing, and the free plan's post
    cap starts rejecting their own captures at ingest. That looks exactly like
    a broken extension: the scan captures, the dashboard receives nothing, and
    the only clue is a plan message in a panel nobody reads.

    Restricting it to single-account installs was too narrow, because two
    accounts are enough to leave the owner metered. It applies whenever NO
    account is an admin, and promotes the earliest one — which is the account
    create_user would have flagged. It cannot promote a second person, and it
    does nothing once an owner exists.
    """
    with get_db() as conn:
        if conn.execute("SELECT COUNT(*) AS n FROM users WHERE is_admin = 1").fetchone()["n"]:
            return False
        first = conn.execute(
            "SELECT id FROM users ORDER BY id LIMIT 1"
        ).fetchone()
        if not first:
            return False
        conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (first["id"],))
        return True


def claim_unowned_data(user_id):
    """Hand pre-multi-user rows to the first account created.

    A single-user install that later signs up would otherwise find its own
    captures invisible, since every query is now scoped by owner.
    """
    with get_db() as conn:
        others = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE id != ?", (user_id,)
        ).fetchone()["n"]
        if others:
            return 0                       # not the first account; claim nothing

        claimed = 0
        for table in _OWNED_TABLES:
            cur = conn.execute(
                f"UPDATE {table} SET user_id = ? WHERE user_id IS NULL", (user_id,)
            )
            claimed += cur.rowcount or 0
    return claimed


# The only labels a source may carry.
#
# "feed" is in here and must stay: the extension sends it for a Home-feed
# capture, and the manual re-label control does NOT offer it — so a whitelist
# copied from that control would reject every feed scan.
SOURCE_KINDS = ("group", "page", "profile", "feed")


def upsert_source(conn, fb_id, kind, name, url=None, member_count=None, user_id=None):
    """Insert or refresh a group/profile we're capturing from.

    Keyed on (user_id, fb_id): two accounts may track the same public group
    without either one overwriting the other.
    """
    # The manual re-label endpoint has always checked this against a list.
    # Capture never did — it took whatever the payload said and stored it, and
    # kind is set once on insert and deliberately never refreshed, so a bad
    # value would outlive every later scan. It also reaches innerHTML in the
    # score explainer. The honest extension only ever sends one of these four
    # literals, so nothing legitimate is turned away by requiring it.
    if kind not in SOURCE_KINDS:
        kind = "group"
    # Same exposure as a post body, and more likely than it sounds: a group
    # called "𝗖𝗘𝗢 𝗠𝗶𝗻𝗱𝘀𝗲𝘁" is scraped, truncated in the extension, and
    # arrives holding half a character.
    name = clean_text(name, 300)
    # Members or followers, from the page header. Anything that is not a
    # plausible positive whole number is no reading at all, so the last good
    # one is kept rather than overwritten.
    try:
        member_count = int(member_count) if member_count is not None else None
    except (TypeError, ValueError):
        member_count = None
    if member_count is not None and not 0 < member_count < 5_000_000_000:
        member_count = None
    conn.execute(
        """
        INSERT INTO sources (user_id, fb_id, kind, name, url, member_count, last_capture)
        VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(user_id, fb_id) DO UPDATE SET
            -- kind is deliberately NOT refreshed here. Auto-detection is
            -- best-effort (Facebook's SPA hides the page/profile signal on
            -- in-app navigation), so a later scan must not overwrite a label
            -- the user has corrected by hand. Kind is set once on insert and
            -- changed only through the manual control on the source card.
            name         = excluded.name,
            url          = COALESCE(excluded.url, sources.url),
            member_count = COALESCE(excluded.member_count, sources.member_count),
            last_capture = CURRENT_TIMESTAMP
        """,
        (user_id, fb_id, kind, name, url, member_count),
    )
    row = conn.execute(
        "SELECT id FROM sources WHERE user_id IS ? AND fb_id = ?", (user_id, fb_id)
    ).fetchone()
    return row["id"]


def upsert_author(conn, name, fb_id=None, profile_url=None):
    """Store an author, or None when the extractor could not read one.

    Substituting "Unknown" made an extraction failure indistinguishable from a
    real byline — the card printed it in the author slot exactly like a name.
    A missing author is now genuinely missing, and the UI says so.
    """
    if not name or not str(name).strip():
        return None
    name = clean_text(name, 300)
    if not name.strip():
        return None
    # Authors inside groups often have no stable id exposed in the DOM, so fall
    # back to name-keyed identity rather than creating a row per capture.
    key = fb_id or f"name:{name}"
    conn.execute(
        """
        INSERT INTO authors (fb_id, name, profile_url)
        VALUES (?, ?, ?)
        ON CONFLICT(fb_id) DO UPDATE SET
            name        = excluded.name,
            profile_url = COALESCE(excluded.profile_url, authors.profile_url)
        """,
        (key, name, profile_url),
    )
    row = conn.execute("SELECT id FROM authors WHERE fb_id = ?", (key,)).fetchone()
    return row["id"]


def _count(value):
    """A non-negative integer, whatever arrived.

    Counts come from an extension we don't fully control, and /api/capture is
    reachable directly with an API key, so a count could be a string, negative,
    or absurd. SQLite would store it verbatim and score_posts — which multiplies
    and sums these — would then crash on every dashboard load for that account,
    or produce a garbage baseline. Clamp at the single write path so nothing
    downstream has to defend against it.
    """
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 0
    if n < 0:
        return 0
    return n if n < 1_000_000_000 else 999_999_999


def clean_text(value, limit=None):
    """Text that can actually be stored. Truncates, and drops half-characters.

    A capture died on this, and it will keep happening because of what these
    groups write like:

        UnicodeEncodeError: 'utf-8' codec can't encode character '\\ud835'
        ... surrogates not allowed

    U+D835 is half of a character. Facebook marketing posts are full of
    "𝗯𝗼𝗹𝗱" text, which lives outside the Basic Multilingual Plane, and a
    JavaScript string is UTF-16 — so each of those characters is TWO code
    units and `.slice(0, 5000)` can cut between them. What arrives is a string
    ending in an unpaired surrogate, which is not encodable as UTF-8 at all,
    and the insert takes the whole batch down with it.

    The extension is fixed too, but that fix only reaches people who reinstall
    it — and nobody reinstalls an extension. This is the layer that holds for
    the build already on somebody's machine.

    Any surrogate in a Python string is unpaired by definition: a real astral
    character is a single code point by the time json has decoded it. So they
    can be dropped without losing anything except the character that was
    already truncated in half.
    """
    if not isinstance(value, str):
        return ""
    if limit is not None:
        value = value[:limit]
    if not value:
        return value
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        # 'ignore' skips exactly the unencodable code points, which here are
        # the lone surrogates and nothing else.
        return value.encode("utf-8", "ignore").decode("utf-8")


def normalize_capture_mode(post):
    """'scan' or 'scroll'. Anything else, including a missing field, is scan.

    Older extensions do not send the field. Those captures are scans.
    """
    mode = str((post or {}).get("capture_mode") or "").strip().lower()
    if mode in ("scan", "scroll"):
        return mode
    return "scan"


def upsert_post(conn, source_id, author_id, post, user_id=None):
    """Insert a post, or update its engagement counts if we've seen it before.

    Returns True when the post is new — the caller reports this back to the
    extension so the user can see capture progress.
    """
    # Normalise attacker-reachable fields before anything is stored.
    for _field in ("likes", "comments", "shares", "video_plays", "image_count"):
        post[_field] = _count(post.get(_field, 0))
    _body = post.get("body")
    if isinstance(_body, str):
        post["body"] = clean_text(_body, 10000)
    elif _body is not None:
        post["body"] = ""
    # Both arrive from scraped alt attributes, so they are attacker-reachable
    # in exactly the way the body is and get the same treatment.
    for _field, _cap in (("image_text", 5000), ("image_desc", 500)):
        _value = post.get(_field)
        if isinstance(_value, str):
            post[_field] = clean_text(_value, _cap)
        elif _value is not None:
            post[_field] = ""

    existing = conn.execute(
        "SELECT id FROM posts WHERE user_id IS ? AND fb_post_id = ?",
        (user_id, post["fb_post_id"]),
    ).fetchone()

    if existing:
        conn.execute(
            """
            UPDATE posts SET
                likes = ?, comments = ?, shares = ?, video_plays = ?,
                body = COALESCE(NULLIF(?, ''), body),
                image_url = COALESCE(image_url, ?),
                image_count = MAX(image_count, ?),
                -- Filled in by a later scan if the first one missed them, but
                -- never blanked: a re-read that fails to find the alt text
                -- should not delete what an earlier read did find.
                image_text = COALESCE(NULLIF(?, ''), image_text),
                image_desc = COALESCE(NULLIF(?, ''), image_desc),
                engagement_read = CASE
                    WHEN ? = 1 THEN 1 ELSE engagement_read END,
                body_from_image = CASE
                    WHEN NULLIF(?, '') IS NOT NULL AND ? = 0 THEN 0
                    ELSE body_from_image END,
                capture_mode = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id IS ? AND fb_post_id = ?
            """,
            (
                post.get("likes", 0),
                post.get("comments", 0),
                post.get("shares", 0),
                post.get("video_plays", 0),
                post.get("body", ""),
                post.get("image_url"),
                post.get("image_count", 0),
                post.get("image_text") or "",
                post.get("image_desc") or "",
                1 if post.get("engagement_read") else 0,
                post.get("body", ""),
                1 if post.get("body_from_image") else 0,
                normalize_capture_mode(post),
                user_id,
                post["fb_post_id"],
            ),
        )
        return False

    conn.execute(
        """
        INSERT INTO posts (
            user_id, fb_post_id, source_id, author_id, body, permalink, post_type,
            posted_at, likes, comments, shares, video_plays, is_demo,
            item_type, parent_fb_id, image_url, image_count, has_video,
            body_from_image, engagement_read, image_text, image_desc, capture_mode
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            post["fb_post_id"],
            source_id,
            author_id,
            post.get("body", ""),
            post.get("permalink"),
            post.get("post_type", "text"),
            post.get("posted_at"),
            post.get("likes", 0),
            post.get("comments", 0),
            post.get("shares", 0),
            post.get("video_plays", 0),
            post.get("is_demo", 0),
            post.get("item_type", "post"),
            post.get("parent_fb_id"),
            post.get("image_url"),
            post.get("image_count", 0),
            1 if post.get("has_video") else 0,
            1 if post.get("body_from_image") else 0,
            None if post.get("engagement_read") is None
                 else (1 if post.get("engagement_read") else 0),
            post.get("image_text") or "",
            post.get("image_desc") or "",
            normalize_capture_mode(post),
        ),
    )
    return True


def has_any_posts(user_id=None):
    with get_db() as conn:
        if user_id is None:
            row = conn.execute("SELECT COUNT(*) AS n FROM posts").fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM posts WHERE user_id = ?", (user_id,)
            ).fetchone()
        return row["n"] > 0


# The share counts poisoned before V17.5, and the one-time repair for them.
#
# extractEngagement joined every aria-label with newlines and matched the
# share tally with \s, which matches a newline — so the match could start on
# the Share BUTTON's bare label, step over the join, and capture the leading
# number of whatever label came next. On video posts that was the view tally.
# A photo post with 2,000 reactions and 39 comments was stored with 1,000,000
# shares and ranked as a 99.9x breakout on a number nobody had.
#
# V17.5 fixed the extractor and said plainly that already-stored rows were
# still poisoned and untouched. They still were, three weeks later. A wrong
# share count is not cosmetic: shares carry a 5x weight, so it inflates the
# post's own score AND drags its group's median, which changes the ranking of
# every other post in that group. It is wrong in the exact place the product
# exists to be right.
#
# The signature is shares == video_plays with both above zero — the two landed
# on the identical number because one was copied from the other.
#
# Two guards against repairing something that was never broken:
#
#   COALESCE(updated_at, captured_at) < the fix date, so a row whose counts
#   were last WRITTEN by the fixed extractor is never touched, even if it was
#   first captured long before.
#
#   A floor, because a video with 2 shares and 2 views is an ordinary
#   coincidence while 1,000,000 of each is not. Set low enough to catch real
#   poison and high enough that small honest ties survive.
#
# Zeroed rather than guessed at: no count beats a confidently wrong one, which
# is the same rule the extractor now follows.
SHARES_FIX_DATE = "2026-08-19"        # V17.5 shipped 2026-08-17; a margin
SHARES_POISON_FLOOR = 25
SHARES_REPAIRED_KEY = "shares_poison_repaired"

_POISONED_SHARES_WHERE = """
    shares > 0
    AND shares = video_plays
    AND shares >= ?
    AND COALESCE(updated_at, captured_at) < ?
"""


def count_poisoned_shares():
    """How many stored rows still carry a view count as their share count."""
    with get_db() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE" + _POISONED_SHARES_WHERE,
            (SHARES_POISON_FLOOR, SHARES_FIX_DATE)).fetchone()["n"]


def repair_poisoned_shares():
    """Zero the fabricated share counts. Returns how many rows changed.

    Never deletes a post and never touches likes, comments or video_plays —
    those were read correctly. Scores are computed on read, so clearing the
    column is the whole repair: every multiple and every median recomputes
    from the corrected numbers on the next page load.
    """
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE posts SET shares = 0 WHERE" + _POISONED_SHARES_WHERE,
            (SHARES_POISON_FLOOR, SHARES_FIX_DATE))
        return cursor.rowcount


def repair_poisoned_shares_once():
    """Run the repair a single time, ever, and remember that it ran.

    At startup rather than behind a button: these are wrong numbers on a
    ranking nobody can see the inputs to, so waiting for somebody to notice
    and click is not a fix. Guarded by a stored flag so a restart cannot
    repeat it, and the flag is written even when nothing matched — an install
    with no poisoned rows has still answered the question.
    """
    if get_setting(SHARES_REPAIRED_KEY, ""):
        return 0
    try:
        fixed = repair_poisoned_shares()
        set_setting(SHARES_REPAIRED_KEY, SHARES_FIX_DATE)
        return fixed
    except Exception:                              # noqa: BLE001
        # A failed repair must never stop the app booting. It stays unflagged
        # and is retried on the next start.
        log.exception("share-count repair failed")
        return 0


OWNER_NOTICES_REPAIRED_KEY = "owner_notices_repaired"


def repair_owner_notices_once():
    """Blank stored captions that are only a boost/insights notice. Once.

    Needed at all because a re-scan cannot fix them: an update only replaces
    the body with a non-empty one, so a notice stays until a scan finds a real
    caption — and a post with no caption never gives it one. Blanked, never
    deleted; the post, its numbers and its score are untouched.
    """
    if get_setting(OWNER_NOTICES_REPAIRED_KEY, ""):
        return 0
    try:
        fixed = 0
        with get_db() as conn:
            rows = conn.execute(
                "SELECT id, body FROM posts WHERE body LIKE '%boost%' "
                "OR body LIKE '%insights%'").fetchall()
            for row in rows:
                if owner_notice(row["body"]):
                    conn.execute("UPDATE posts SET body = '', body_from_image = 0 "
                                 "WHERE id = ?", (row["id"],))
                    fixed += 1
        set_setting(OWNER_NOTICES_REPAIRED_KEY, "1")
        return fixed
    except Exception:                              # noqa: BLE001
        log.exception("owner-notice repair failed")
        return 0


def users_holding_only_samples(limit=500):
    """Accounts whose entire feed is sample data, oldest first.

    The set that a change to the sample set should actually reach. They have
    demo rows and not one real capture, so what they are looking at IS the
    sample set — if it is out of date, so is everything they have ever seen of
    this product.

    Anybody with a real capture is deliberately excluded. Their demo rows are
    already hidden by the feed, so rewriting them changes nothing visible and
    is work done on a live account for no reason.

    Same "no real posts" test outreach.dormant uses, and it must stay the
    same: two definitions of "never captured anything" drifting apart is how
    the feed and the groups list ended up disagreeing about scoring.
    """
    with get_db() as conn:
        return [r["id"] for r in conn.execute(
            """
            SELECT u.id
            FROM users u
            WHERE EXISTS (SELECT 1 FROM posts p
                           WHERE p.user_id = u.id AND p.is_demo = 1)
              AND NOT EXISTS (SELECT 1 FROM posts p
                               WHERE p.user_id = u.id AND p.is_demo = 0)
            ORDER BY u.id
            LIMIT ?
            """, (int(limit),)).fetchall()]


def prune_demo_posts(user_id, keep_fb_post_ids):
    """Drop this account's demo posts that are not in the current sample set.

    The second half of a re-seed. Called only after the seed has written, so a
    seed that failed cannot take an account's sample data with it — the worst
    case is the old set surviving, not an empty product.

    Real captures are never in scope: is_demo = 1 is the whole filter, and a
    post stops being demo the moment the account captures it for real.
    """
    keep = set(keep_fb_post_ids or ())
    if not keep:
        return 0

    with get_db() as conn:
        # The difference is computed here rather than in SQL, deliberately.
        # "NOT IN (…)" over the kept ids has to see ALL of them in one
        # statement, so it cannot be chunked to stay under SQLite's parameter
        # limit — chunking a NOT IN deletes everything the other chunks were
        # keeping. Reading the account's own demo ids and deleting the
        # difference is chunkable, because deleting an explicit list of rows
        # is the same answer however it is split up.
        stale = [r["id"] for r in conn.execute(
            "SELECT id, fb_post_id FROM posts WHERE is_demo = 1 AND user_id IS ?",
            (user_id,)).fetchall() if r["fb_post_id"] not in keep]

        removed = 0
        for start in range(0, len(stale), 400):
            chunk = stale[start:start + 400]
            cursor = conn.execute(
                "DELETE FROM posts WHERE id IN (%s)" % ",".join("?" * len(chunk)),
                chunk)
            removed += cursor.rowcount

        # A source the old set used and the new one does not is left behind
        # holding nothing, and would show on /groups as an empty group the
        # user never captured.
        orphans = [
            r["id"] for r in conn.execute(
                "SELECT id FROM sources WHERE user_id IS ? AND id NOT IN "
                "(SELECT DISTINCT source_id FROM posts WHERE source_id IS NOT NULL)",
                (user_id,)).fetchall()
        ]
        for source_id in orphans:
            conn.execute("DELETE FROM captures WHERE source_id = ?", (source_id,))
            conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
        return removed


def clear_demo_data(user_id=None):
    """Remove demo posts and any source left with nothing behind it.

    Capture-log rows reference sources, so they have to go first or the source
    delete trips the foreign key. Saved/remix rows hang off posts and cascade
    on their own.
    """
    with get_db() as conn:
        conn.execute("DELETE FROM posts WHERE is_demo = 1 AND user_id IS ?",
                     (user_id,))

        orphans = [
            r["id"] for r in conn.execute(
                "SELECT id FROM sources WHERE user_id IS ? AND id NOT IN "
                "(SELECT DISTINCT source_id FROM posts WHERE source_id IS NOT NULL)",
                (user_id,),
            ).fetchall()
        ]
        for source_id in orphans:
            conn.execute("DELETE FROM captures WHERE source_id = ?", (source_id,))
            conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))


# Shapes that were never the author's writing, for rows already stored.
#
# Every capture-side fix for these only changes what gets written afterwards.
# The dashboard kept showing the old rows, which is the version actually being
# looked at — four fixes shipped and the screen did not change once. Cleaning
# the stored rows is the half that was missing.
_BARE_DOMAIN_RE = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
_LONG_TOKEN_RE = re.compile(r"^\S{20,}$")
_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z'’‘-]{1,29}$")

# The operator's own name, as they typed it.
#
# Three attempts were made to work out where Facebook prints the reader's name
# and to recognise it from the markup. All three were guesses at a page nobody
# here can see, and the name kept arriving anyway. This stops guessing: the
# name is asked for once, stored, and stripped on the way in — which works
# whatever Facebook renames its containers to, and whatever build of the
# extension is installed, because it happens on the server after the post has
# already been sent.
VIEWER_NAMES_KEY = "viewer_names"


def posts_ingested_since(user_id, hours=1):
    """How many posts this account has sent in the last `hours`.

    Read from `captures`, which has logged every batch all along — the numbers
    were only ever used for the health page. Counting the posts table instead
    would miss re-sends of posts already stored, which is exactly what a retry
    storm looks like.
    """
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(post_count), 0) AS n FROM captures "
                "WHERE user_id = ? AND created_at >= datetime('now', ?)",
                (user_id, "-%d hours" % int(hours))).fetchone()
        return int(row["n"] or 0)
    except Exception:                         # noqa: BLE001 - never block ingest
        return 0


def biggest_accounts(limit=10):
    """Who holds the most captured posts, and roughly what that costs on disk.

    4KB a post is measured, not guessed: a realistic row carries a caption, a
    long signed CDN URL, Facebook's image description and — once a graphic has
    been read for an echo — a couple of thousand characters of vision
    description.
    """
    try:
        with get_db() as conn:
            return [dict(r) for r in conn.execute(
                """
                SELECT u.id, u.email, u.plan,
                       COUNT(p.id) AS posts,
                       COUNT(p.id) * 4096 AS approx_bytes
                FROM users u JOIN posts p ON p.user_id = u.id AND p.is_demo = 0
                GROUP BY u.id ORDER BY posts DESC LIMIT ?
                """, (limit,)).fetchall()]
    except Exception:                         # noqa: BLE001
        return []


def record_ai_call(user_id, kind):
    """Note one generation, returning its row id, or None.

    The id is how the cost gets attached once the provider answers — see
    aicost.note. Never raises: a counter must not break a feature.
    """
    try:
        with get_db() as conn:
            cursor = conn.execute(
                "INSERT INTO ai_usage (user_id, kind) VALUES (?, ?)",
                (user_id, kind))
            return cursor.lastrowid
    except Exception:                         # noqa: BLE001
        return None


def note_ai_cost(row_id, model="", input_tokens=0, output_tokens=0,
                 cached_tokens=0, images=0, cost=0.0):
    """Fill in what one recorded call cost. Never raises."""
    try:
        with get_db() as conn:
            conn.execute(
                "UPDATE ai_usage SET model = ?, input_tokens = ?, "
                "output_tokens = ?, cached_tokens = ?, images = ?, cost_usd = ? "
                "WHERE id = ?",
                (model, int(input_tokens), int(output_tokens), int(cached_tokens),
                 int(images), float(cost), row_id))
        return True
    except Exception:                         # noqa: BLE001
        return False


def ai_cost_by_kind(days=30):
    """What each feature cost over the window, dearest first.

    `unpriced` is how many calls of that kind never reported a cost — an older
    row or a path that does not record yet. Shown rather than hidden, because a
    total that quietly omits half the calls is worse than no total.
    """
    try:
        with get_db() as conn:
            return [dict(r) for r in conn.execute(
                """
                SELECT kind,
                       COUNT(*) AS calls,
                       SUM(COALESCE(cost_usd, 0)) AS cost,
                       SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced,
                       SUM(COALESCE(input_tokens, 0)) AS input_tokens,
                       SUM(COALESCE(output_tokens, 0)) AS output_tokens,
                       SUM(COALESCE(cached_tokens, 0)) AS cached_tokens
                FROM ai_usage
                WHERE created_at >= datetime('now', ?)
                GROUP BY kind ORDER BY cost DESC
                """, ("-%d days" % int(days),)).fetchall()]
    except Exception:                         # noqa: BLE001
        return []


def ai_calls_this_month(user_id):
    """How many owner-funded generations this account has made in 30 days."""
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM ai_usage "
                "WHERE user_id = ? AND created_at >= datetime('now', '-30 days')",
                (user_id,)).fetchone()
        return row["n"] if row else 0
    except Exception:                         # noqa: BLE001
        return 0


def ai_usage_summary(limit=20):
    """Who is spending the owner's key, worst first. For the admin page."""
    try:
        with get_db() as conn:
            return [dict(r) for r in conn.execute(
                """
                SELECT u.email, u.plan, COUNT(a.id) AS calls,
                       SUM(COALESCE(a.cost_usd, 0)) AS cost
                FROM ai_usage a JOIN users u ON u.id = a.user_id
                WHERE a.created_at >= datetime('now', '-30 days')
                GROUP BY a.user_id ORDER BY calls DESC LIMIT ?
                """, (limit,)).fetchall()]
    except Exception:                         # noqa: BLE001
        return []


# ------------------------------------------------------------------- outreach

def claim_outreach(user_id, kind):
    """Reserve the right to send this person this email. True if it is yours.

    The claim happens BEFORE the send, not after, because the sweep can be
    started by any page load and two of them can overlap. Writing the row
    afterwards would let both read "not sent" and both send.

    False means somebody already has it — either a concurrent request or a
    previous day. Either way, do not send.
    """
    try:
        with get_db() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO outreach (user_id, kind) VALUES (?, ?)",
                (user_id, kind))
            return cursor.rowcount == 1
    except Exception:                         # noqa: BLE001
        # Unable to claim it means unable to guarantee it is sent once, and
        # sending twice is the worse outcome.
        return False


def release_outreach(user_id, kind):
    """Give the claim back after a failed send, so it can be retried."""
    try:
        with get_db() as conn:
            conn.execute(
                "DELETE FROM outreach WHERE user_id = ? AND kind = ?",
                (user_id, kind))
    except Exception:                         # noqa: BLE001
        pass


def outreach_summary():
    """How many of each kind have gone out, plus opt-outs. For the admin page."""
    try:
        with get_db() as conn:
            sent = {r["kind"]: r["n"] for r in conn.execute(
                "SELECT kind, COUNT(*) AS n FROM outreach GROUP BY kind")}
            optouts = conn.execute(
                "SELECT COUNT(*) AS n FROM users WHERE email_optout = 1"
            ).fetchone()["n"]
        return {"sent": sent, "optouts": optouts}
    except Exception:                         # noqa: BLE001
        return {"sent": {}, "optouts": 0}


def set_email_optout(user_id, optout):
    try:
        with get_db() as conn:
            conn.execute("UPDATE users SET email_optout = ? WHERE id = ?",
                         (1 if optout else 0, user_id))
        return True
    except Exception:                         # noqa: BLE001
        return False


def get_viewer_names(conn, user_id):
    """The names this account has declared as its own. Comma separated.

    Nothing writes this any more. The setting that did was removed once the
    automatic detection landed: a caption that is nothing but a name is caught
    because that name is already an author in the captured data, or because it
    turned up under two different authors, and neither needs telling. It is
    still READ, by _name_parts, so an account that filled it in before keeps
    the benefit without having to know it once existed.
    """
    row = conn.execute(
        "SELECT value FROM user_settings WHERE user_id = ? AND key = ?",
        (user_id, VIEWER_NAMES_KEY),
    ).fetchone()
    raw = (row["value"] if row else "") or ""
    return [n.strip() for n in raw.split(",") if n.strip()]



def repeated_caption_bodies(conn, user_id, min_authors=2):
    """Short captions that appear under more than one author's name.

    The evidence nobody had to configure. "Jeff" arrived as the caption on a
    post by Doug Hensley and on a post by Kaylee Merry, in the same group, on
    the same scan — and two different people did not write the same one-word
    post. Anything Facebook prints on every post lands like this, whoever it
    belongs to, which is what makes the shape detectable without knowing whose
    name it is or where on the page it came from.

    Deliberately narrow. A single token only, which is what keeps it safe:
    real captions that genuinely repeat across authors have spaces in them.
    "Happy Birthday!" from three different people in a group is ordinary and
    is never touched; "Jeff" from two is not a coincidence worth protecting.

    Two authors rather than three, because this runs over stored rows where
    the evidence is already complete, and the ingest-time check has usually
    blanked the later copies by the time anyone presses the button — leaving
    exactly the early stragglers this needs to catch.
    """
    return [r["body"] for r in conn.execute(
        """
        SELECT body
        FROM posts
        WHERE user_id IS ?
          AND body IS NOT NULL AND body != ''
          AND LENGTH(body) <= 30
          AND body NOT LIKE '% %'
          AND author_id IS NOT NULL
        GROUP BY body
        HAVING COUNT(DISTINCT author_id) >= ?
        """, (user_id, int(min_authors)))]


def furniture_caption(body):
    """Is this body short and plain enough to be worth asking about at all?

    The gate that keeps the ordinary case — a post with real writing in it —
    away from the query entirely.
    """
    text = (body or "").strip()
    return bool(text) and " " not in text and len(text) <= 30


def caption_author_counts(conn, user_id, bodies):
    """How many distinct authors each of these captions has appeared under.

    ONE query for a whole batch, not one per post.
    ​
    The first version asked per post, and measured at 40,000 stored posts that
    cost about 17ms each — a capture batch carrying twenty such captions added
    a third of a second to the request, growing linearly with everything the
    account had ever captured. A partial index does not rescue it: the NULL-safe
    `user_id IS ?` comparison stops the planner using one. Asking once for the
    whole batch removes the problem rather than optimising it.
    """
    wanted = sorted({(b or "").strip() for b in bodies if furniture_caption(b)})
    if not wanted:
        return {}
    marks = ",".join("?" * len(wanted))
    rows = conn.execute(
        f"""
        SELECT body, COUNT(DISTINCT author_id) AS n FROM posts
        WHERE user_id IS ? AND author_id IS NOT NULL AND body IN ({marks})
        GROUP BY body
        """, [user_id] + wanted,
    )
    return {r["body"]: r["n"] for r in rows}



def _name_parts(conn, user_id, names):
    """Every word that is known to be somebody's name, lowercased.

    A one-word caption cannot be judged on its shape — "Jeff" and
    "Congratulations" are the same shape, and clearing every capitalised word
    would delete real one-word captions with no way to get them back short of
    re-scanning. So only words that are demonstrably names are cleared: the
    ones the operator supplies, and every part of every author name already
    captured. Anything else is left exactly as it is.
    """
    parts = set()
    # Whatever was typed now, plus whatever was declared earlier — so a
    # cleanup run without retyping the name still knows it.
    for name in list(names or []) + get_viewer_names(conn, user_id):
        for part in str(name or "").split():
            part = part.strip(".,:;!?'\"").lower()
            if len(part) >= 2:
                parts.add(part)

    # Joined through posts, not filtered on authors.user_id — that column does
    # not exist. `authors` is shared across accounts (it is not in
    # _OWNED_TABLES), so this threw "no such column: user_id" on every run, and
    # the whole cleanup failed before it cleared a single caption. Which is why
    # pressing the button never reported a count.
    for row in conn.execute(
        "SELECT DISTINCT a.name FROM authors a "
        "JOIN posts p ON p.author_id = a.id "
        "WHERE p.user_id IS ? AND a.name IS NOT NULL", (user_id,)
    ):
        for part in str(row["name"] or "").split():
            part = part.strip(".,:;!?'\"").lower()
            if len(part) >= 2:
                parts.add(part)
    return parts


# Notices Facebook shows only to a post's author — on your own profile, a
# boosted post carries these where the caption goes. The same phrases the
# extension skips (isOwnerNotice in content.js); this copy catches every
# extension build already installed, and rows already stored.
_OWNER_NOTICE_RE = re.compile(
    r"your (?:last |latest )?boost(?: for this post)? (?:is|was|has been|has) "
    r"(?:now )?(?:paused|ended|finished|completed|active|running|rejected|"
    r"declined|not approved|in review|under review|scheduled)"
    r"|see (?:post )?insights(?: and ads)?|view insights"
    r"|boost (?:post|again|this post|unavailable)|this post (?:is|was) boosted",
    re.IGNORECASE)


def owner_notice(body):
    """Is this body nothing but Facebook's boost/insights notices?"""
    text = (body or "").strip()
    if not text or not _OWNER_NOTICE_RE.search(text):
        return False
    return re.sub(r"[\s·|.,:;!?\-–—]+", "", _OWNER_NOTICE_RE.sub("", text)) == ""


def caption_junk_kind(body, from_image, known_names, repeated):
    """Why this caption is chrome rather than writing, or None if it is real.

    One definition, used at ingest AND by the cleanup sweep. It lived only
    inside clean_captions, so every one of these tests ran when the operator
    pressed a button and none of them ran when a post arrived — which meant a
    scan re-imported exactly the captions the last sweep had removed, and the
    junk was only ever as gone as the last time somebody remembered to clear
    it. Two copies of this logic would drift; there is one.

    Returns "owner" | "repeated" | "domain" | "token" | "name" | None.
    """
    body = (body or "").strip()

    # Before the space rule: these notices are whole sentences.
    if owner_notice(body):
        return "owner"

    # Anything with a space is writing and is never touched here.
    if not body or " " in body:
        return None

    # An explicit link is something a person chose to post. Only a BARE domain
    # is a preview-card label.
    low = body.lower()
    if "/" in body or low.startswith("www.") or low.startswith("http"):
        return None

    # Checked before the shape tests, and regardless of body_from_image: a word
    # that appeared under several different authors is furniture even if it was
    # read out of a graphic.
    if low in (repeated or ()):
        return "repeated"

    if _BARE_DOMAIN_RE.match(body):
        return "domain"

    # Words read out of a graphic are the author's own, whatever shape they
    # take. A quote card transcribed as one long unbroken run of capitals is
    # real copy and must survive this.
    if from_image:
        return None

    if (_LONG_TOKEN_RE.match(body)
            and body[0] not in "@#"
            # Mixed case is the signature. All-caps is a shout or a
            # transcription, never one of these.
            and re.search(r"[A-Z]", body) and re.search(r"[a-z]", body)):
        return "token"

    if (_WORD_RE.match(body)
            and body.strip(".,:;!?").lower() in (known_names or ())):
        return "name"

    return None


def ingest_caption_context(conn, user_id):
    """The two sets caption_junk_kind needs, fetched once for a whole batch.

    Both are queries over everything the account has captured, so they are
    asked once per request rather than once per post — the same reason
    caption_author_counts exists.
    """
    return {
        "known_names": _name_parts(conn, user_id, []),
        "repeated": {b.strip().lower()
                     for b in repeated_caption_bodies(conn, user_id)},
    }


def clean_captions(user_id, names=None):
    """Blank stored bodies that are chrome rather than writing.

    Never deletes a post, never touches engagement, never changes a score. A
    post with a bad caption is still a real post with real numbers; clearing
    the body puts it in exactly the state a genuinely caption-less post has
    always been in.

    Scoped to one owner, like everything else that touches posts.
    """
    if user_id is None:
        raise ValueError("clean_captions requires a user_id")

    counts = {"domain": 0, "token": 0, "name": 0, "repeated": 0, "owner": 0}
    with get_db() as conn:
        known_names = _name_parts(conn, user_id, names)
        # Captions already proven to belong to nobody, by having shown up
        # under three different authors. Computed once for the whole sweep.
        repeated = {b.strip().lower() for b in repeated_caption_bodies(conn, user_id)}
        rows = conn.execute(
            "SELECT id, body, body_from_image FROM posts "
            "WHERE user_id IS ? AND body IS NOT NULL AND body != ''",
            (user_id,),
        ).fetchall()

        for row in rows:
            kind = caption_junk_kind(
                row["body"], bool(row["body_from_image"]), known_names, repeated)
            if not kind:
                continue

            conn.execute(
                "UPDATE posts SET body = '', body_from_image = 0 "
                "WHERE id = ? AND user_id IS ?",
                (row["id"], user_id),
            )
            counts[kind] += 1

    counts["total"] = (counts["domain"] + counts["token"]
                       + counts["name"] + counts["repeated"] + counts["owner"])
    return counts


# --------------------------------------------------------------- analytics

def record_visit(path, visitor=None, user_id=None, referrer=None):
    """Log one page view. Never raises — a counter must not break a page."""
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO visits (user_id, path, visitor, referrer) "
                "VALUES (?, ?, ?, ?)",
                (user_id, path[:200], visitor, (referrer or "")[:300] or None),
            )
    except Exception:
        pass


VISIT_RETENTION_DAYS = 400


def prune_visits(conn):
    """Drop page views older than the retention window.

    One row per page view, forever, on a 1GB disk was a slow leak with no
    ceiling — the kind that is invisible for a year and then fills the volume
    that also holds every captured post. Four hundred days keeps a full
    year-on-year comparison and throws away the rest.

    Run from the admin page rather than on a schedule: it is the only reader
    of this table, nothing else depends on the pruning being timely, and a
    delete on every page view would be a write nobody asked for.
    """
    conn.execute(
        "DELETE FROM visits WHERE created_at < datetime('now', ?)",
        (f"-{VISIT_RETENTION_DAYS} days",),
    )


def traffic_summary(days=30):
    """Totals the owner actually asks about, in one round trip each.

    "Visitors" counts distinct hashes, so one person reading six pages is one
    visitor. "Views" counts rows. Both are reported because the ratio is the
    interesting part.
    """
    since = f"-{int(days)} days"
    with get_db() as conn:
        prune_visits(conn)

        def one(sql, *params):
            row = conn.execute(sql, params).fetchone()
            return (row[0] if row else 0) or 0

        return {
            "days": int(days),
            "views": one("SELECT COUNT(*) FROM visits WHERE created_at >= datetime('now', ?)", since),
            "visitors": one("SELECT COUNT(DISTINCT visitor) FROM visits WHERE created_at >= datetime('now', ?)", since),
            "views_today": one("SELECT COUNT(*) FROM visits WHERE date(created_at) = date('now')"),
            "visitors_today": one("SELECT COUNT(DISTINCT visitor) FROM visits WHERE date(created_at) = date('now')"),
            "signed_out_views": one(
                "SELECT COUNT(*) FROM visits WHERE user_id IS NULL "
                "AND created_at >= datetime('now', ?)", since),
            "users": one("SELECT COUNT(*) FROM users"),
            "users_new": one(
                "SELECT COUNT(*) FROM users WHERE created_at >= datetime('now', ?)", since),
            "daily": [dict(r) for r in conn.execute(
                "SELECT date(created_at) AS day, COUNT(*) AS views, "
                "       COUNT(DISTINCT visitor) AS visitors "
                "FROM visits WHERE created_at >= datetime('now', ?) "
                "GROUP BY day ORDER BY day DESC LIMIT 30", (since,))],
            "top_paths": [dict(r) for r in conn.execute(
                "SELECT path, COUNT(*) AS views FROM visits "
                "WHERE created_at >= datetime('now', ?) "
                "GROUP BY path ORDER BY views DESC LIMIT 10", (since,))],
        }


def pending_reset_requests(limit=20):
    """Reset requests that were never spent, newest first.

    `delivered` is 0 when no email went out — on an instance with no SMTP
    configured that is every one of them, and this list is the only place the
    request surfaces at all.
    """
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            """
            SELECT r.id, r.user_id, r.created_at, r.expires_at, r.delivered,
                   u.email
            FROM password_resets r
            JOIN users u ON u.id = r.user_id
            WHERE r.used_at IS NULL
            ORDER BY r.id DESC LIMIT ?
            """, (limit,)
        ).fetchall()]


def recent_users(limit=25):
    """Who signed up, newest first, with what they have actually done.

    A signup count on its own cannot tell a real user from an empty account,
    so the post count travels with the row.
    """
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            """
            SELECT u.id, u.email, u.plan, u.is_admin, u.created_at,
                   (SELECT COUNT(*) FROM posts p WHERE p.user_id = u.id) AS posts,
                   (SELECT COUNT(*) FROM sources s WHERE s.user_id = u.id) AS sources
            FROM users u ORDER BY u.id DESC LIMIT ?
            """, (int(limit),))]


# -------------------------------------------------------------- usernames

# Letters, numbers, underscore and hyphen. No spaces, no dots, no unicode
# lookalikes — a name that can be typed back exactly is worth more here than
# a name that can be decorated.
USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{3,20}$")

# Words that would let a name impersonate the product or a role. Checked
# lowercased, so Admin and ADMIN are covered by "admin".
RESERVED_USERNAMES = {
    "admin", "administrator", "owner", "root", "staff", "team", "support",
    "help", "moderator", "mod", "system", "official", "tallgrass",
    "macrandle", "macrandleacres", "sage", "null", "undefined", "anonymous",
    "me", "you", "everyone", "here", "all",
}


def display_name(user):
    """What to show other people. Never derived from the address.

    A member number until they choose otherwise: unhelpful, but it belongs to
    nobody and reveals nothing, which beats a handle assembled out of somebody
    else's email.
    """
    if not user:
        return "someone"
    name = (user.get("username") if isinstance(user, dict) else user["username"])
    if name:
        return name
    uid = user["id"] if not isinstance(user, dict) else user.get("id")
    return "member-" + str(uid or "?")


def username_error(name):
    """Why this name cannot be used, or None if it can."""
    name = (name or "").strip()
    if not name:
        return "Pick a username."
    if not USERNAME_RE.match(name):
        return ("3–20 characters, letters, numbers, underscore or hyphen only.")
    if name.lower() in RESERVED_USERNAMES:
        return "That name is reserved."
    # A name that is only digits reads as the member-<id> fallback and could
    # be used to pass as somebody else's account number.
    if name.isdigit():
        return "Usernames need at least one letter."
    return None


def set_username(user_id, name):
    """Claim a name. Returns (ok, error).

    Uniqueness is the index's job — checking first and inserting after is a
    race between two people picking the same name at the same moment, and the
    loser should see a message rather than a stack trace.
    """
    name = (name or "").strip()
    problem = username_error(name)
    if problem:
        return False, problem
    try:
        with get_db() as conn:
            conn.execute("UPDATE users SET username = ? WHERE id = ?", (name, user_id))
    except sqlite3.IntegrityError:
        return False, "That username is taken."
    return True, None


# -------------------------------------------------------------- feedback

FEEDBACK_STATUSES = ("open", "planned", "shipped", "declined")


def create_feedback(user_id, kind, title, body=None):
    """File a bug report or an idea. Returns the new row's id."""
    kind = kind if kind in ("bug", "idea") else "idea"
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO feedback (user_id, kind, title, body) VALUES (?, ?, ?, ?)",
            (user_id, kind, title.strip()[:160], (body or "").strip()[:4000] or None),
        )
        return cur.lastrowid


def list_feedback(viewer_id, status=None, sort="top", limit=100):
    """The board, with each item's vote count and whether the viewer voted.

    Sorted by votes for "top" and by recency for "new". Both are one query —
    counting votes per row in Python would be a query per item.
    """
    where, params = [], []
    if status in FEEDBACK_STATUSES:
        where.append("f.status = ?")
        params.append(status)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    order = "votes DESC, f.id DESC" if sort == "top" else "f.id DESC"

    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            f"""
            SELECT f.*,
                   u.username AS author_username,
                   (SELECT COUNT(*) FROM feedback_votes v
                     WHERE v.feedback_id = f.id) AS votes,
                   (SELECT COUNT(*) FROM feedback_votes v
                     WHERE v.feedback_id = f.id AND v.user_id = ?) AS voted
            FROM feedback f
            LEFT JOIN users u ON u.id = f.user_id
            {clause}
            ORDER BY {order}
            LIMIT ?
            """, [viewer_id] + params + [int(limit)])]


def get_feedback(feedback_id):
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM feedback WHERE id = ?", (int(feedback_id),)
        ).fetchone()
    return dict(row) if row else None


def toggle_vote(feedback_id, user_id):
    """Vote or take it back. Returns (voted, total).

    A second press removes the vote rather than erroring — a button that can
    only ever be pressed once is a trap, and the primary key makes double
    voting impossible regardless of what the interface does.
    """
    with get_db() as conn:
        existing = conn.execute(
            "SELECT 1 FROM feedback_votes WHERE feedback_id = ? AND user_id = ?",
            (int(feedback_id), user_id),
        ).fetchone()
        if existing:
            conn.execute(
                "DELETE FROM feedback_votes WHERE feedback_id = ? AND user_id = ?",
                (int(feedback_id), user_id),
            )
            voted = False
        else:
            conn.execute(
                "INSERT OR IGNORE INTO feedback_votes (feedback_id, user_id) VALUES (?, ?)",
                (int(feedback_id), user_id),
            )
            voted = True
        total = conn.execute(
            "SELECT COUNT(*) FROM feedback_votes WHERE feedback_id = ?",
            (int(feedback_id),),
        ).fetchone()[0]
    return voted, total


def feedback_voters(feedback_id):
    """Everyone who backed an item — the people a status change is news to."""
    with get_db() as conn:
        return [r["user_id"] for r in conn.execute(
            "SELECT user_id FROM feedback_votes WHERE feedback_id = ?",
            (int(feedback_id),))]


def set_feedback_status(feedback_id, status, note=None):
    if status not in FEEDBACK_STATUSES:
        return False
    with get_db() as conn:
        conn.execute(
            "UPDATE feedback SET status = ?, admin_note = COALESCE(?, admin_note), "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (status, (note or None), int(feedback_id)),
        )
    return True


# ----------------------------------------------------------- notifications

def notify(user_id, kind, title, body=None, url=None):
    """Leave a message for one person. Never raises."""
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO notifications (user_id, kind, title, body, url) "
                "VALUES (?, ?, ?, ?, ?)",
                (user_id, kind, title[:200], (body or None), (url or None)),
            )
    except Exception:
        pass


def notify_admins(kind, title, body=None, url=None):
    """The same message to everyone who owns the place."""
    try:
        with get_db() as conn:
            admins = [r["id"] for r in conn.execute(
                "SELECT id FROM users WHERE is_admin = 1")]
    except Exception:
        return
    for admin_id in admins:
        notify(admin_id, kind, title, body, url)


def notifications_for(user_id, limit=20, unread_only=False):
    sql = "SELECT * FROM notifications WHERE user_id = ?"
    if unread_only:
        sql += " AND read_at IS NULL"
    sql += " ORDER BY id DESC LIMIT ?"
    with get_db() as conn:
        return [dict(r) for r in conn.execute(sql, (user_id, int(limit)))]


def unread_count(user_id):
    with get_db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND read_at IS NULL",
            (user_id,),
        ).fetchone()
    return (row[0] if row else 0) or 0


def mark_notifications_read(user_id, notification_id=None):
    """Mark one as read, or all of them. Scoped to the owner either way."""
    with get_db() as conn:
        if notification_id:
            conn.execute(
                "UPDATE notifications SET read_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND user_id = ? AND read_at IS NULL",
                (int(notification_id), user_id),
            )
        else:
            conn.execute(
                "UPDATE notifications SET read_at = CURRENT_TIMESTAMP "
                "WHERE user_id = ? AND read_at IS NULL", (user_id,),
            )
    return unread_count(user_id)


def _forget_pictures(post_ids):
    """Drop the cached pictures of posts that have just been deleted.

    Every path that deletes a post calls this. Without it the files sat in the
    cache until the LRU cap evicted them — months of a small disk held by
    pictures of posts that no longer existed, reported on /admin as if they were
    still somebody's data.
    """
    try:
        import images
        return images.forget(post_ids)
    except Exception:                         # noqa: BLE001 - never fail a delete
        return 0


def delete_post(post_id, user_id):
    """Remove one post outright. Returns True if a row went.

    The whole row, not just its caption. A post the user has looked at and
    rejected should not go on setting the median every other post in that
    group is measured against — leaving it in with the text blanked would keep
    it in the baseline, which is the part that actually matters.

    Scoped to the owner: a post id from another account matches nothing.
    """
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM posts WHERE id = ? AND user_id IS ?",
            (int(post_id), user_id),
        )
        gone = cur.rowcount > 0
    if gone:
        _forget_pictures([post_id])
    return gone


def clear_all_captures(user_id):
    """Delete every source, post and capture belonging to one account.

    A hard reset, offered because data captured by a broken extractor is worse
    than no data: it sets baselines, it is indistinguishable on a card from a
    correct reading, and re-scanning updates existing rows rather than
    replacing them — so a bad number can survive a re-scan that no longer
    produces it. Saved and remix rows cascade from posts; captures reference
    sources and have to go first or the foreign key trips.

    Scoped to one owner. Never call this without a user_id.
    """
    if user_id is None:
        raise ValueError("clear_all_captures requires a user_id")

    with get_db() as conn:
        removed = conn.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE user_id IS ?", (user_id,)
        ).fetchone()["n"]
        sources = conn.execute(
            "SELECT COUNT(*) AS n FROM sources WHERE user_id IS ?", (user_id,)
        ).fetchone()["n"]

        doomed = [r["id"] for r in conn.execute(
            "SELECT id FROM posts WHERE user_id IS ?", (user_id,)).fetchall()]
        conn.execute("DELETE FROM captures WHERE user_id IS ?", (user_id,))
        conn.execute("DELETE FROM saved WHERE user_id IS ?", (user_id,))
        conn.execute("DELETE FROM remixes WHERE user_id IS ?", (user_id,))
        conn.execute("DELETE FROM posts WHERE user_id IS ?", (user_id,))
        conn.execute("DELETE FROM sources WHERE user_id IS ?", (user_id,))

        # Authors are shared across owners by name-keyed identity, so only the
        # ones nothing points at any more are removed.
        conn.execute(
            "DELETE FROM authors WHERE id NOT IN "
            "(SELECT author_id FROM posts WHERE author_id IS NOT NULL)"
        )

    _forget_pictures(doomed)
    return {"posts": removed, "sources": sources}


# ------------------------------------------------------------ instance settings

def get_setting(key, default=""):
    """A value for the whole install, not for one person.

    The per-user equivalent lives in sage.py against user_settings. This one
    backs the settings table, which had a schema and no accessors.
    """
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row and row["value"] is not None else default
    except Exception:
        return default


def set_setting(key, value):
    """Never raises — callers are alert throttles, not the request path."""
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(key) DO UPDATE SET "
                "value = excluded.value, updated_at = CURRENT_TIMESTAMP",
                (key, value))
    except Exception:
        pass
