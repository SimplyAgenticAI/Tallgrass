"""One bad post must not cost the whole batch.

Reported from a real scan: 197 posts captured, 147 delivered, then
"Dashboard returned 500". A 500 from /api/capture rejects everything in the
request, and the extension puts the whole batch back on the queue to fail the
same way next sweep — so a single unstorable post could strand fifty good ones
indefinitely.

These tests do not assert that capture works. They manufacture a post that
cannot be stored and insist the rest of the batch still lands, that the
failure is counted rather than hidden, and that the reason is recorded
somewhere the operator can read it.

Run: python tests/capture.test.py
"""
import os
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


def post(n, body=None):
    return {
        "fb_post_id": "p%d" % n,
        "body": body if body is not None else "post number %d" % n,
        "author_name": "Author %d" % n,
        "post_type": "text",
        "posted_at": "2026-08-01T00:00:00",
        "likes": 10 + n, "comments": n, "shares": 0,
        "engagement_read": 1,
    }


SOURCE = {"fb_id": "group:ceomindsetgroup", "kind": "group",
          "name": "CEO Mindset Group"}


def main():
    tmp = tempfile.mkdtemp()
    os.environ["DATA_DIR"] = tmp
    os.environ["APP_SECRET"] = "test-only-secret"

    import db
    import auth
    import app as appmod

    db.init_db()
    user, _ = auth.create_user("owner@example.com", "a-long-enough-passphrase",
                               "birchwood")
    key = user["api_key"]
    client = appmod.app.test_client()

    def send(posts):
        return client.post("/api/capture",
                           json={"source": SOURCE, "posts": posts},
                           headers={"X-Outlier-Key": key})

    print("a healthy batch lands whole")
    response = send([post(n) for n in range(10)])
    check("accepted", response.status_code, 200)
    body = response.get_json()
    check("all ten received", body["received"], 10)
    check("all ten new", body["new"], 10)
    check("none skipped", body["skipped"], 0)

    print()
    print("the same batch again is all duplicates, not an error")
    # This is what makes the extension's retry safe: a batch that landed
    # before a connection dropped comes back counted, not inserted twice.
    body = send([post(n) for n in range(10)]).get_json()
    check("received again", body["received"], 10)
    check("but nothing is new", body["new"], 0)
    with db.get_db() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM posts").fetchone()["n"]
    check("and nothing was duplicated in the table", total, 10)

    print()
    print("one unstorable post does not reject the other forty-nine")
    # The failure is forced at the storage layer, which is where anything
    # unexpected in a real batch would surface.
    real_upsert = db.upsert_post

    def explode_on_p25(conn, source_id, author_id, p, user_id=None):
        if p.get("fb_post_id") == "p25":
            raise ValueError("simulated bad row")
        return real_upsert(conn, source_id, author_id, p, user_id=user_id)

    db.upsert_post = explode_on_p25
    try:
        response = send([post(n) for n in range(20, 70)])   # 50 posts, p25 bad
    finally:
        db.upsert_post = real_upsert

    check("the batch is NOT rejected", response.status_code, 200)
    body = response.get_json()
    check("all fifty were received", body["received"], 50)
    check("forty-nine stored", body["new"], 49)
    check("the one failure is counted", body["skipped"], 1)

    with db.get_db() as conn:
        stored = {r["fb_post_id"] for r in conn.execute(
            "SELECT fb_post_id FROM posts").fetchall()}
    check("the bad post is absent", "p25" in stored, False)
    check("its neighbours are present",
          "p24" in stored and "p26" in stored, True)

    print()
    print("and the reason is recorded where the operator will see it")
    recorded = db.get_setting("last_capture_error", "")
    check("something was recorded", bool(recorded), True)
    check("it names the exception type", "ValueError" in recorded, True)
    check("and the post it happened on", "p25" in recorded, True)

    print()
    print("junk captions are blanked on the way in, not left for a sweep")
    # Every one of these tests already existed — in clean_captions, which only
    # runs when the operator presses a button. So a scan re-imported exactly
    # what the last sweep removed, and the fix lasted until the next scroll.
    def body_of(fb_id):
        with db.get_db() as conn:
            row = conn.execute("SELECT body FROM posts WHERE fb_post_id = ?",
                               (fb_id,)).fetchone()
        return row["body"] if row else None

    junk = post(200)
    junk["body"] = "madgz4okPuJ2eku32l0HaoXRzutZH"
    real = post(201)
    real["body"] = "Three things I stopped doing that doubled my referrals"
    oneword = post(202)
    oneword["body"] = "Congratulations"
    domain = post(203)
    domain["body"] = "eventbrite.com"
    link = post(204)
    link["body"] = "https://example.com/a-real-link"
    send([junk, real, oneword, domain, link])

    check("a generated id is cleared", body_of("p200"), "")
    check("real writing is untouched", body_of("p201"),
          "Three things I stopped doing that doubled my referrals")
    # A one-word caption cannot be judged on shape alone — "Congratulations"
    # and "Jeff" are the same shape, and only one of them is a name.
    check("an ordinary one-word caption survives", body_of("p202"),
          "Congratulations")
    check("a bare domain is cleared", body_of("p203"), "")
    check("a link somebody chose to post survives", body_of("p204"),
          "https://example.com/a-real-link")

    print()
    print("boost and insights notices from your own profile are not captions")
    paused = post(210)
    paused["body"] = "Your last boost for this post is now paused"
    insights = post(211)
    insights["body"] = "See insights and ads"
    mentions = post(212)
    mentions["body"] = "Should I boost this post? It did 3x my usual reach"
    send([paused, insights, mentions])
    check("a paused-boost notice is cleared", body_of("p210"), "")
    check("an insights link is cleared", body_of("p211"), "")
    check("a caption that talks about boosting survives", body_of("p212"),
          "Should I boost this post? It did 3x my usual reach")

    # Rows saved before this existed. A re-scan cannot blank them, because an
    # update only ever replaces the body with a non-empty one.
    with db.get_db() as conn:
        conn.execute("UPDATE posts SET body = 'See insights and ads' "
                     "WHERE fb_post_id = 'p211'")
    db.set_setting(db.OWNER_NOTICES_REPAIRED_KEY, "")
    check("stored notices are repaired", db.repair_owner_notices_once(), 1)
    check("  blanked", body_of("p211"), "")
    check("  and the writing is still there", body_of("p212"),
          "Should I boost this post? It did 3x my usual reach")
    check("the repair runs once", db.repair_owner_notices_once(), 0)

    print()
    print("members and followers are stored, and only as a real number")

    def audience_of(fb_id, count):
        client.post("/api/capture", json={
            "source": {"fb_id": fb_id, "kind": "page", "name": "Joe's Diner",
                       "member_count": count},
            "posts": [post(300 + len(fb_id))]}, headers={"X-Outlier-Key": key})
        with db.get_db() as conn:
            return conn.execute("SELECT member_count FROM sources WHERE fb_id = ?",
                                (fb_id,)).fetchone()["member_count"]

    check("a follower count is stored", audience_of("profile:joes", 12000), 12000)
    check("a later scan without one keeps it", audience_of("profile:joes", None), 12000)
    check("text is not a count", audience_of("profile:joes", "24K"), 12000)
    check("nor is a negative", audience_of("profile:joes", -5), 12000)
    check("a new reading replaces it", audience_of("profile:joes", 12500), 12500)

    audience = appmod.app.jinja_env.filters["audience"]
    check("a group reads as members", audience(24812, "group"), "24.8K members")
    check("a page reads as followers", audience(12000, "page"), "12K followers")
    check("a profile too", audience(1204, "profile"), "1,204 followers")
    check("big numbers abbreviate", audience(1260000, "page"), "1.3M followers")
    check("hundreds of thousands round", audience(310400, "group"), "310K members")
    check("one is singular", audience(1, "group"), "1 member")
    check("nothing prints nothing", audience(None, "group"), "")

    print()
    print("words read out of a graphic are the author's own")
    graphic = post(205)
    graphic["body"] = "madgz4okPuJ2eku32l0HaoXRzutZH"
    graphic["body_from_image"] = 1
    send([graphic])
    check("a long token from an image is NOT cleared",
          body_of("p205"), "madgz4okPuJ2eku32l0HaoXRzutZH")

    print()
    print("a name that is already a known author is cleared")
    # "Jeff" arrives as a caption because Facebook prints it, not because
    # anybody wrote it. The evidence is that Jeff is already an author here.
    authored = post(206)
    authored["author_name"] = "Jeff Randle"
    authored["body"] = "A real post with actual writing in it"
    send([authored])

    stray = post(207)
    stray["author_name"] = "Someone Else"
    stray["body"] = "Jeff"
    send([stray])
    check("the stray name is cleared", body_of("p207"), "")
    check("  while the post itself is kept",
          body_of("p206"), "A real post with actual writing in it")

    print()
    print("a name printed by Facebook is caught with nothing configured")
    # There used to be a setting where you typed your own name in. It is gone:
    # a caption that is nothing but a name is evidence on its own, and asking
    # somebody to configure their way out of a bug is not a fix.
    def named(n, author, text):
        p = post(n)
        p["author_name"] = author
        p["body"] = text
        return p

    # Same short caption under two different authors, in ONE batch — the case
    # that used to need a second scan, because the tally read stored rows only.
    send([named(300, "Doug Hensley", "Jeff"), named(301, "Kaylee Merry", "Jeff")])
    check("cleared on both, same batch",
          body_of("p300") == "" and body_of("p301") == "", True)

    # And where the name is simply a known author in the data.
    send([named(310, "Marcus Vane", "A real post with actual writing in it")])
    send([named(311, "Someone Else", "Marcus")])
    check("a known author's name is cleared", body_of("p311"), "")

    send([named(320, "Someone Else", "Marcus was right about the roof"),
          named(321, "A Person", "Congratulations")])
    check("a post ABOUT them keeps every word",
          body_of("p320"), "Marcus was right about the roof")
    check("an ordinary one-word caption survives",
          body_of("p321"), "Congratulations")

    print()
    print("a crash outside the loop is still an answer, not a blank 500")
    real_counts = db.caption_author_counts
    db.caption_author_counts = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("simulated failure before the loop"))
    try:
        response = send([post(n) for n in range(100, 105)])
    finally:
        db.caption_author_counts = real_counts

    check("it is a 500", response.status_code, 500)
    body = response.get_json()
    check("but it is JSON, not an HTML error page", body is not None, True)
    check("  and says so plainly", body["ok"], False)
    check("  pointing at where the detail is",
          "admin" in body["error"], True)
    recorded = db.get_setting("last_capture_error", "")
    check("the reason is recorded", "RuntimeError" in recorded, True)

    print()
    print("the server will not fetch a link into its own network")
    # image_url arrives in the capture payload, so it is whatever the caller
    # put there — and the server fetches it to read the graphic. Without this
    # guard, storing a post whose image_url is the cloud metadata endpoint and
    # then pressing a button makes the server read it, and the description
    # hands the contents straight back.
    import remix
    for bad in ("http://169.254.169.254/latest/meta-data/",
                "http://127.0.0.1:5050/admin",
                "http://localhost/",
                "http://10.0.0.5/",
                "http://192.168.1.1/",
                "file:///etc/passwd",
                "gopher://evil/",
                "http://[::1]/"):
        blocked = False
        try:
            remix._check_public_url(bad)
        except Exception:
            blocked = True
        check("refuses %s" % bad[:38], blocked, True)

    # The allow path is "a public address is fine". Resolving the real CDN
    # needs live DNS, which a laptop off the network and a locked-down CI
    # both lack, so the lookup is stubbed with a public address. The checker
    # still has to accept that answer. The refusals above are unchanged.
    import socket as socketmod_cdn
    looked_up = []

    def public_cdn(host, port, *args, **kwargs):
        looked_up.append(host)
        return [(socketmod_cdn.AF_INET, socketmod_cdn.SOCK_STREAM, 0, "",
                 ("157.240.13.35", port or 0))]

    real_lookup = socketmod_cdn.getaddrinfo
    socketmod_cdn.getaddrinfo = public_cdn
    ok = True
    try:
        remix._check_public_url("https://scontent.xx.fbcdn.net/v/t1.jpg")
    except Exception:
        ok = False
    finally:
        socketmod_cdn.getaddrinfo = real_lookup
    check("but still reads a real CDN link", ok, True)
    check("  and it resolved that host", looked_up, ["scontent.xx.fbcdn.net"])

    print()
    print("the fetch connects to the address it already checked")
    # A name can answer with a public address for the check and a private
    # one for the connection. The socket has to use the first answer.
    import socket as socketmod
    seen = []
    lookups = {"n": 0}

    def fake_getaddrinfo(host, port, *args, **kwargs):
        lookups["n"] += 1
        # 203.0.113.0/24 is reserved, so the checker would refuse it before
        # any socket exists. 8.8.8.8 is a public address.
        ip = "8.8.8.8" if lookups["n"] == 1 else "127.0.0.1"
        return [(socketmod.AF_INET, socketmod.SOCK_STREAM, 0, "", (ip, port))]

    def fake_connect(address, timeout=None):
        seen.append(address)
        raise TimeoutError("stop before the request is sent")

    real_getaddrinfo = socketmod.getaddrinfo
    real_connect = socketmod.create_connection
    socketmod.getaddrinfo = fake_getaddrinfo
    socketmod.create_connection = fake_connect
    try:
        try:
            remix._fetch_image("https://cdn.example/pic.jpg")
        except (remix._BlockedURL, TimeoutError, OSError):
            pass
        except Exception as exc:
            # urllib wraps the socket error. The address was still the one
            # we pinned, which is what the assertions below check.
            if "stop before the request" not in str(exc):
                raise
    finally:
        socketmod.getaddrinfo = real_getaddrinfo
        socketmod.create_connection = real_connect
    check("it connected to the public address from the first lookup",
          seen[:1], [("8.8.8.8", 443)])
    check("and did not look the name up again", lookups["n"], 1)

    print()
    print("deliberate HTTP answers are not swallowed as crashes")
    # The handler must pass HTTPExceptions straight through, or every 404 and
    # 401 in the app would start reporting itself as an internal error.
    check("a bad key is still 401",
          client.post("/api/capture", json={"source": SOURCE, "posts": []},
                      headers={"X-Outlier-Key": "olk_wrong"}).status_code, 401)
    check("an unknown URL is still 404",
          client.get("/no-such-page-at-all").status_code, 404)

    print()
    print("a post written in bold Unicode does not kill the batch")
    # Reported from a live capture:
    #   UnicodeEncodeError: 'utf-8' codec can't encode character '\ud835'
    #
    # U+D835 is HALF of a character. These groups write in mathematical
    # "bold" text, which lives outside the BMP, and a JavaScript string is
    # UTF-16 — so each of those is two code units and slice() can cut between
    # them. What arrives ends in an unpaired surrogate, which cannot be
    # encoded as UTF-8 at all, and it took the whole insert down rather than
    # the one post.
    #
    # Built with chr() rather than written literally: a source file cannot
    # contain a lone surrogate, which is the same reason this crashed.
    half = chr(0xD835)
    bold_a = chr(0x1D5D4)          # a whole one, which must survive
    broken = "Bold post " + bold_a + ("x" * 20) + half

    check("the half-character is really there",
          any(0xD800 <= ord(c) <= 0xDFFF for c in broken), True)
    cleaned = db.clean_text(broken)
    check("cleaning drops it",
          any(0xD800 <= ord(c) <= 0xDFFF for c in cleaned), False)
    check("  keeping the whole character beside it", bold_a in cleaned, True)
    check("  and the words", cleaned.startswith("Bold post "), True)
    check("  so it encodes at all", bool(cleaned.encode("utf-8")), True)

    # The path that actually broke. The source and author names carry one too,
    # because they are scraped from the same page and truncated the same way.
    response = client.post("/api/capture", json={
        "source": {"fb_id": "group:bold", "kind": "group",
                   "name": "Bold Group " + half},
        "posts": [{"fb_post_id": "bold-1", "body": broken,
                   "author_name": "Author " + half,
                   "likes": 10, "comments": 1, "shares": 0,
                   "posted_at": "2026-09-01T00:00:00", "engagement_read": 1}],
    }, headers={"X-Outlier-Key": key})
    check("the capture is accepted", response.status_code, 200)

    with db.get_db() as conn:
        stored = conn.execute(
            "SELECT body FROM posts WHERE fb_post_id = 'bold-1'").fetchone()
    check("the post is stored", bool(stored), True)
    if stored:
        check("  and can be read back out", bool(stored["body"].encode("utf-8")),
              True)
        check("  with its real characters intact", bold_a in stored["body"], True)

    # -------------------------------------- a source kind is a label, not text
    #
    # The manual re-label endpoint always checked kind against a list. Capture
    # never did — it stored whatever the payload said. That column is set once
    # on insert and deliberately never refreshed by a later scan, so a bad
    # value would have outlived every rescan, and it reaches innerHTML in the
    # score explainer. Reachable only with an account's own API key, so it was
    # a way to attack yourself rather than a way in — which is a reason to
    # close it cheaply, not a reason to leave it.
    print()
    print("a source kind is one of four labels or it is not stored")

    with db.get_db() as conn:
        for i, (given, want) in enumerate([
            ("group", "group"),
            ("page", "page"),
            ("profile", "profile"),
            # Sent for a Home-feed capture. A whitelist copied from the manual
            # re-label control would not have it, and every feed scan would
            # silently become a group.
            ("feed", "feed"),
            ("<img src=x onerror=alert(1)>", "group"),
            ("", "group"),
            (None, "group"),
        ]):
            source_id = db.upsert_source(conn, fb_id="kind-%d" % i, kind=given,
                                         name="S%d" % i, user_id=1)
            stored = conn.execute("SELECT kind FROM sources WHERE id = ?",
                                  (source_id,)).fetchone()["kind"]
            check("  %r is stored as %r" % (given, want), stored, want)

    # ----------------------------------------------- scan and scroll, one table
    #
    # Scroll capture posts to the same endpoint and the same posts table.
    # capture_mode is the only extra field. Both rows are scored together.
    print()
    print("scroll capture lands beside scan capture and is scored with it")

    response = send([
        post(801, body="A post read while auto-scroll walked the feed itself."),
        dict(post(802, body="A post read because the user scrolled past it."),
             capture_mode="scroll"),
        dict(post(803, body="A post whose mode was not a real mode at all."),
             capture_mode="nope"),
    ])
    # post() ids are p801 etc. The helper uses fb_post_id "p%d" % n.
    check("the mixed batch is accepted", response.status_code, 200)
    with db.get_db() as conn:
        modes = {r["fb_post_id"]: r["capture_mode"] for r in conn.execute(
            "SELECT fb_post_id, capture_mode, source_id, likes, comments, shares, "
            "posted_at, item_type, id FROM posts WHERE fb_post_id IN "
            "('p801', 'p802', 'p803')")}
        full = [dict(r) for r in conn.execute(
            "SELECT * FROM posts WHERE fb_post_id IN ('p801', 'p802', 'p803')")]
    check("a scan post defaults to scan", modes.get("p801"), "scan")
    check("a scroll post is stored as scroll", modes.get("p802"), "scroll")
    check("an unknown mode is stored as scan", modes.get("p803"), "scan")
    import outliers
    scored = outliers.score_posts(full)
    scored_ids = sorted(s["fb_post_id"] for s in scored)
    check("both modes go through the same scorer", scored_ids, ["p801", "p802", "p803"])
    by_mode = {s["fb_post_id"]: s.get("capture_mode") for s in scored}
    check("  and the mode is still on the scored row", by_mode.get("p802"), "scroll")

    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILURES:
        print("%d FAILURES: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("a bad post costs one post")
    return 0


if __name__ == "__main__":
    sys.exit(main())
