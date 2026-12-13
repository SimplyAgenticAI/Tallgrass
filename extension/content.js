/* Tallgrass — Facebook capture.
 *
 * RESTORED from V1.7 (79fbd9f) at the operator's request: capture worked on
 * their real groups then and progressively stopped working through the
 * rewrites that followed. Everything after this point in the extension's
 * history was tuned against a reconstruction of Facebook's markup rather
 * than the real page, and each "fix" moved it further from working.
 *
 * Known trade-offs, deliberately accepted to get capture back:
 *   - Comments are captured again (they are stored but not ranked anywhere).
 *   - Engagement can occasionally read a number out of the post's own text.
 * Both are fixable once capture is confirmed working on a real group; the
 * order matters, because a correct number nobody ever captures is worth
 * nothing.
 *
 * Original header follows.
 *
 * Outlier content script.
 *
 * Facebook regenerates its class names per build, so nothing here keys off a
 * class — extraction hangs off ARIA roles, aria-labels, and visible text.
 * Those still drift, which is why this ships with an on-page HUD: when capture
 * goes quiet you can see whether the problem is "no posts matched", "matched
 * but no text", or "sent but the dashboard rejected it".
 */

(function () {
  "use strict";

  if (window.__outlierLoaded) return;   // survive SPA re-injection
  window.__outlierLoaded = true;

  var SEEN = new Set();
  var IMAGES_SEEN = {};   // one post per image; see the note at the assignment
  var QUEUE = [];
  var SCROLL_BUFFER = [];
  var SCROLL_INFLIGHT = null;
  var SCROLL_PERMALINKS = new Set();
  var SCROLL_FLUSH_TIMER = null;
  var SCROLL_RETRY_TIMER = null;
  var SCROLL_RETRY_MS = 500;
  var SCROLL_PERSIST_TIMER = null;
  var scrollCapturing = false;
  var scrollUsed = false;
  var scrollDupes = 0;
  var scrollSince = 0;
  var POS_SEEN = new Set();
  var POS_CAPTURED = new Set();
  var PENDING_KEY = "tallgrassScrollPending";
  var SCROLL_BATCH = 25;
  var lastPersisted = null;
  /* When the queue last went from empty to not, or 0 while it is empty.
   * A healthy scan always has a few posts waiting for the next send, so a
   * queue is only worth showing once it has been waiting a while. */
  var queueSince = 0;
  var QUEUE_STUCK_MS = 12 * 1000;

  function syncQueueClock() {
    if (!QUEUE.length) queueSince = 0;
    else if (!queueSince) queueSince = Date.now();
  }

  function queueStuck() {
    return QUEUE.length > 0 &&
           (!currentSourceId || Date.now() - queueSince >= QUEUE_STUCK_MS);
  }

  // The last page we could name. Posts are captured while the page is
  // identifiable and sent a moment later, by which time Facebook may have
  // pushed a URL we do not recognise.
  var lastKnownSource = null;
  var enabled = true;
  var autoScrolling = false;
  var scrollTimer = null;
  var idleScrolls = 0;
  var idleSince = 0;          // when the current quiet run at the bottom began
  var seenAtLastStep = 0;     // captures since the previous step, whoever made them
  var artsAtLastCheck = 0;    // article count last time we looked, across steps
  var activeScroller = null;  // the element stepScroll actually moved, if not the window
  // When something was last actually captured, and how many articles were on
  // the page at that moment. Together they separate the two faults that both
  // present as "it stopped about halfway": Facebook not loading more, and
  // Facebook loading plenty that cannot be read.
  var lastCaptureAt = 0;
  var artsAtLastCapture = 0;
  var currentSourceId = null;   // resets counters when you move to a new group

  // A scan needs a finish line. Left alone it would scroll until Facebook
  // stops serving posts, which in a large group is effectively forever, and
  // engagement on very old posts is not comparable to recent ones anyway.
  var DEFAULT_MAX_POSTS = 200;
  // A placeholder only, for the moment between this script running and the
  // stored target arriving. minutesFor() owns the real figure and overwrites
  // this before a scan can be started.
  var DEFAULT_MAX_MINUTES = 15;
  var maxPosts = DEFAULT_MAX_POSTS;
  var maxMinutes = DEFAULT_MAX_MINUTES;
  var scanStartedAt = 0;
  var endpointLabel = null;

  function hostOf(url) {
    try {
      var parsed = new URL(url);
      return parsed.hostname + (parsed.port ? ":" + parsed.port : "");
    } catch (e) {
      return url;
    }
  }

  function blankStats() {
    return {
      articles: 0,     // role="article" nodes on the page
      candidates: 0,   // top-level ones (comments excluded)
      skipped: 0,      // rejected as shells / author-name-only
      commentsSkipped: 0,  // replies seen and deliberately not captured
      usingFallback: false,
      fallbackNoted: false,
      queued: 0,
      sent: 0,
      added: 0,
      withEngagement: 0,
      withComments: 0,
      withShares: 0,
      withMedia: 0,
      refreshed: 0,     // re-sent once their numbers had loaded        // how many carried an image or video
      lastError: null,
      done: null,          // why the scan finished, once it has
      log: []
    };
  }

  var STATS = blankStats();

  // Counts belong to one group. Carrying them across a navigation makes it
  // look like posts were captured here that came from somewhere else.
  function resetForSource(source) {
    var id = source ? source.fb_id : null;
    if (id === currentSourceId) return false;

    /* Send what is already captured before the counters are thrown away.
     *
     * This cleared QUEUE outright, so every post read but not yet delivered
     * died the moment the source id changed — silently, since the counters
     * reset in the same breath and the panel then looked like a fresh start
     * rather than a loss. Facebook re-addresses one page by more than one URL
     * (a Page answers to /p/<name>-<id> and to its vanity), so this fired
     * without the user going anywhere at all.
     *
     * Sent under the OLD source explicitly. These posts were read there, and
     * the URL already says otherwise by the time this runs.
     */
    if (QUEUE.length && lastKnownSource) flush(lastKnownSource);
    var hadScroll = scrollUsed || SCROLL_BUFFER.length || SCROLL_INFLIGHT;
    if (SCROLL_BUFFER.length || SCROLL_INFLIGHT) flushScrollNow();

    currentSourceId = id;
    SEEN = new Set();
    SCROLL_PERMALINKS = new Set();
    POS_SEEN = new Set();
    POS_CAPTURED = new Set();
    scrollDupes = 0;
    scrollUsed = false;
    IMAGES_SEEN = {};
    QUEUE = [];
    queueSince = 0;
    STATS = blankStats();
    if (hadScroll) persistScrollNow();
    if (source) logLine("— " + source.name.slice(0, 30) + " —");
    return true;
  }

  function logLine(text) {
    STATS.log.unshift(new Date().toLocaleTimeString().slice(0, 8) + "  " + text);
    if (STATS.log.length > 40) STATS.log.pop();
  }

  /* Truncate without cutting a character in half.
   *
   * A capture died with:
   *   UnicodeEncodeError: 'utf-8' codec can't encode character '\ud835'
   *
   * U+D835 is half of a character. These groups write in "𝗯𝗼𝗹𝗱" text, which
   * lives outside the Basic Multilingual Plane, and a JavaScript string is
   * UTF-16 — so each of those is TWO code units and slice() can land between
   * them. The result is a string ending in an unpaired surrogate, which
   * cannot be encoded as UTF-8 at all, and the dashboard rejected the whole
   * batch rather than the one post.
   *
   * Dropping the trailing half keeps the other 4,999 characters.
   */
  function cut(text, limit) {
    var out = String(text == null ? "" : text).slice(0, limit);
    var last = out.charCodeAt(out.length - 1);
    // A high surrogate (D800-DBFF) in final position lost its partner to the
    // slice above; there is nothing to pair it with, so it goes.
    if (last >= 0xd800 && last <= 0xdbff) out = out.slice(0, -1);
    return out;
  }

  /* ------------------------------------------------------ number parsing */

  // No Facebook group post realistically clears this. A number above it came
  // from something that isn't a reaction count — a follower total, an id, a
  // year range — and one such value wrecks a group's median for every post
  // scored against it.
  var MAX_PLAUSIBLE_COUNT = 20000000;

  function parseCount(text) {
    if (!text) return 0;
    var match = String(text).replace(/,/g, "").match(/([\d.]+)\s*([KMB])?/i);
    if (!match) return 0;

    var value = parseFloat(match[1]);
    if (isNaN(value)) return 0;

    var suffix = (match[2] || "").toUpperCase();
    if (suffix === "K") value *= 1e3;
    else if (suffix === "M") value *= 1e6;
    else if (suffix === "B") value *= 1e9;

    value = Math.round(value);
    return value > MAX_PLAUSIBLE_COUNT ? 0 : value;
  }

  /* ------------------------------------------------------ source identity */

  // Facebook renders several <h1>s (nav landmarks like "Notifications" among
  // them), so reading the first one names every group the same thing. The
  // document title is the reliable source: "Frequency Healing | Facebook".
  function nameFromTitle(fallback) {
    var title = (document.title || "")
      // Unread badge: "(9) Neil deGrasse Tyson" — otherwise the same group
      // saves under a different name every time the count changes.
      .replace(/^\(\d+\+?\)\s*/, "")
      .replace(/\s*\|\s*Facebook\s*$/i, "")
      .trim();

    // A pipe still present means Facebook appended a post preview
    // ("Neil deGrasse Tyson | How do you feel about…"). Keep the group.
    if (title.indexOf("|") !== -1) title = title.split("|")[0].trim();

    // Facebook often still shows the previous page's title for a moment after
    // an in-app navigation, so a landing-page name here is stale, not real.
    var junk = ["", "Facebook", "Notifications", "Home", "Watch", "Marketplace",
                "Groups", "Feed", "Your Groups", "Groups Feed"];
    if (title && junk.indexOf(title) === -1) return cut(title, 120);
    return fallback;
  }

  /* A Page or a personal profile?
   *
   * Both are served from facebook.com/<vanity>, so the URL cannot tell them
   * apart — which is why a Page kept being labelled "profile". Facebook's App
   * Link meta tag can: a Page points its app link at fb://page/, a person's
   * timeline at fb://profile/ or fb://timeline/. That tag lives in <head>, so
   * it is locale-independent, unlike "Follow" vs "Add friend" button text.
   *
   * Anything unrecognised stays "profile", the safe default — this only ever
   * upgrades a clearly-identified Page, and never turns a person into a Page.
   * The kind is a label; it does not affect capture or scoring.
   */
  function detectProfileKind() {
    /* The URL first, because it is the one signal that survives.
     *
     * Facebook serves Pages from /p/<name>-<id>/ and the older /pages/<...>,
     * and it serves nothing else from either. That makes the path a stronger
     * signal than the meta tag below, which disappears entirely on in-app
     * navigation — which is why a Page kept being labelled "profile" no
     * matter how many times it was scanned.
     */
    if (/^\/(p|pages)\//i.test(location.pathname)) return "page";

    var metas = document.querySelectorAll(
      'meta[property="al:android:url"], meta[property="al:ios:url"], meta[property="al:web:url"]');
    for (var i = 0; i < metas.length; i++) {
      var content = metas[i].getAttribute("content") || "";
      if (/fb:\/\/page\b/i.test(content)) return "page";
      if (/fb:\/\/(profile|timeline|friends)\b/i.test(content)) return "profile";
    }
    return "profile";
  }

  /* One identity for a group however it was reached.
   *
   * A group captured from the feed is keyed on the link's id (/groups/<id>);
   * captured on the group page it is keyed on the URL's own segment. Facebook
   * URLs are case-insensitive and sometimes carry a trailing slash, so without
   * normalising, the same group could land as two sources with a split
   * baseline — the one thing the median must never suffer. (A group reached by
   * a numeric id one way and a vanity name the other still can't be reconciled
   * here; that residual case is handled by merging sources on the dashboard.)
   */
  function groupKey(id) {
    return String(id || "").trim().replace(/\/+$/, "").toLowerCase();
  }

  /* What to call whatever is being scanned.
   *
   * The panel said "Captured this group" everywhere, including on a Page and
   * on somebody's timeline, where it is simply the wrong word. The kind is
   * already resolved for the source being sent, so the label follows it
   * rather than being written once and hoped over.
   *
   * Read live rather than cached: Facebook is a single page app and the
   * answer changes underneath the panel as you navigate.
   */
  function sourceNoun() {
    // lastKnownSource FIRST, so the common case costs nothing.
    //
    // This called detectSource() on every render, and renderHud runs on every
    // sweep — so a label that changes about once a session was re-derived
    // several times a second, walking the DOM each time. The kind only
    // changes when the source does, and lastKnownSource already tracks that.
    var source = lastKnownSource || detectSource();
    var kind = source && source.kind;
    if (kind === "group") return "group";
    if (kind === "page") return "page";
    if (kind === "profile") return "profile";
    if (kind === "feed") return "feed";
    return "scan";      // nothing identified yet — never claim a kind
  }

  /* Paths under /groups/ that are not a group.
   *
   * Standing on one of these is not standing in a group. Only "feed" used to
   * be excluded, so /groups/joins/ resolved to a group called "joins" and a
   * scan started there filed posts under a group that does not exist.
   */
  var GROUP_LIST_SKIP = {
    feed: 1, create: 1, discover: 1, joins: 1, "your-groups": 1, browse: 1,
    search: 1, notifications: 1, invites: 1, requests: 1
  };


  function detectSource() {
    var url = location.href;

    var groupMatch = url.match(/\/groups\/([^/?#]+)/);
    if (groupMatch && !GROUP_LIST_SKIP[groupKey(groupMatch[1])]) {
      var slug = groupMatch[1];
      var name = nameFromTitle(null);

      // Second try: the group's own header link back to itself carries its name.
      if (!name) {
        var selfLink = document.querySelector('a[href*="/groups/' + slug + '"]');
        if (selfLink) {
          var text = (selfLink.textContent || "").trim();
          if (text && text.length < 120) name = text;
        }
      }

      return {
        fb_id: "group:" + groupKey(slug),
        kind: "group",
        name: name || ("Facebook group " + slug),
        url: location.origin + "/groups/" + slug
      };
    }

    /* The home feed has no single source — every post came from somewhere
     * different. Returning a marker (rather than null, which reads as
     * "unsupported") lets the scan run; each post then carries its own origin,
     * and any post whose origin can't be read is skipped, never filed here. So
     * this source is only a scan gate — the server never stores a "Home feed"
     * row because no post is ever attributed to it.
     */
    if (location.pathname === "/" || location.pathname === "" ||
        location.pathname === "/home.php") {
      return { fb_id: "feed:home", kind: "feed", name: "Home feed",
               isFeed: true, url: location.origin + "/" };
    }

    /* Pages, which Facebook serves from their own two prefixes.
     *
     * Checked BEFORE the reserved list below, and this is the whole bug: an
     * old-style Page lives at /pages/<name>/<id>, "pages" was reserved, so
     * detectSource returned null for it — and flush() holds the queue when it
     * cannot name the source. Captured climbed, nothing sent, no error. A
     * Page could not be captured at all.
     *
     * The newer /p/<name>-<id>/ form was worse in a quieter way: it fell
     * through to the vanity branch, which read the first path segment and
     * called it "p". Every Page on Facebook resolved to one source named p,
     * sharing a baseline with each other.
     *
     * The trailing id is what identifies a Page — Facebook rewrites the name
     * half freely — so it is preferred as the key when present.
     */
    var shortForm = location.pathname.match(/^\/p\/([^/?#]+)/i);
    var longForm = location.pathname.match(/^\/pages\/(.+)/i);
    var pageSlug = null;
    if (shortForm) {
      pageSlug = shortForm[1];
    } else if (longForm) {
      /* The LAST segment, not the first.
       *
       * /pages/ takes an optional category before the name —
       * /pages/category/Restaurant/Joes-99887766554 — and reading the first
       * segment filed every restaurant on Facebook under one source called
       * "Restaurant". The name and its id are always last.
       */
      var segments = longForm[1].split("/").filter(Boolean);
      pageSlug = segments.length ? segments[segments.length - 1] : null;
    }
    if (pageSlug) {
      var slug = decodeURIComponent(pageSlug);
      var trailingId = slug.match(/(\d{6,})$/);
      return {
        // Same "profile:" prefix as a personal timeline. It is the identity
        // key and nothing else; changing it per kind would split an existing
        // source in two and halve its baseline.
        fb_id: "profile:" + groupKey(trailingId ? trailingId[1] : slug),
        kind: "page",
        name: nameFromTitle(slug.replace(/-\d{6,}$/, "").replace(/-/g, " ")),
        url: location.origin + location.pathname.replace(/\/+$/, "")
      };
    }

    /* profile.php stays RESERVED. Do not "fix" this again.
     *
     * V15.1 resolved it to profile:<id>, reasoning that with ?id= it names
     * exactly one person. It does. That was not the problem.
     *
     * The problem is that the SAME person is addressed both ways. Facebook
     * rewrites the URL between /janedoe and /profile.php?id=123 as a scan
     * scrolls a timeline, so the source id flipped between two values that
     * mean one thing — and resetForSource wipes the queue and stops the
     * auto-scroll on any id change. Profiles stopped capturing mid-scan.
     *
     * Returning null here is not a gap, it is the design: flush() falls back
     * to lastKnownSource precisely because the URL moves under a scan that is
     * still on the same page. A second identity for one person is worse than
     * no identity at all.
     *
     * The cost is that a scan STARTED on a numeric URL has no source until
     * the user navigates to the vanity one. That is a real limitation and it
     * is the lesser one.
     */

    /* Facebook's own paths, which are not people.
     *
     * The list was short, and everything missing from it became a "profile"
     * named after the path. A scan that scrolled past a photo pushed
     * /photo/?fbid=... into the URL, and this returned profile:photo — so
     * resetForSource saw a new source and wiped the queue, the seen set and
     * the counters, and whatever did get sent was filed under a group called
     * "photo". That is posts vanishing mid-scan and a dashboard with no sign
     * of the group you were actually reading.
     *
     * These are the paths a scan genuinely walks through: the photo viewer,
     * reels, watch, stories and permalinks.
     */
    var reserved = ["watch", "marketplace", "groups", "home.php", "gaming",
                    "events", "notifications", "messages", "profile.php",
                    "photo", "photo.php", "reel", "reels", "stories",
                    "story.php", "permalink.php", "video.php", "search",
                    "bookmarks", "friends", "settings", "privacy", "policies",
                    "help", "sharer.php", "login.php", "pages", ""];
    var profileMatch = url.match(/facebook\.com\/([^/?#]*)/);
    if (profileMatch && reserved.indexOf(profileMatch[1]) === -1) {
      return {
        // fb_id keeps the "profile:" prefix for BOTH profiles and pages — it is
        // the stable identity key, and changing it to "page:" on the same
        // vanity would create a second source and split the baseline. Only the
        // kind label changes, and the server refreshes it on the next scan.
        fb_id: "profile:" + profileMatch[1],
        kind: detectProfileKind(),
        name: nameFromTitle(profileMatch[1]),
        url: location.origin + "/" + profileMatch[1]
      };
    }

    return null;
  }

  /* The reserved paths, hoisted so extractPostSource can reject a feed post
   * whose "author" link points at one of Facebook's own pages rather than a
   * person or a Page. Kept in sync with the list inside detectSource. */
  var RESERVED_PATHS = ["watch", "marketplace", "groups", "home.php", "gaming",
    "events", "notifications", "messages", "profile.php", "photo", "photo.php",
    "reel", "reels", "stories", "story.php", "permalink.php", "video.php",
    "search", "bookmarks", "friends", "settings", "privacy", "policies", "help",
    "sharer.php", "login.php", "pages", ""];

  /* Where a single FEED post came from — its own origin, not the page's.
   *
   * On the home feed every post is from somewhere different, so the source is
   * read per post rather than from the URL. A group post shows a link to the
   * group it was posted in; anything else is attributed to its author, which is
   * the Page or the person who posted it. This is deliberately STRICT: it
   * returns a source only when one can be read with confidence, and null
   * otherwise. The caller skips a null rather than guess — filing a post under
   * the wrong median is the one thing this product must never do, so capturing
   * fewer feed posts is the correct way to be wrong.
   */
  function extractPostSource(article, author, bar) {
    // A group post: a header link to /groups/<id> that carries the group name.
    var links = article.querySelectorAll('a[href*="/groups/"]');
    for (var i = 0; i < links.length; i++) {
      var link = links[i];
      if (!owned(article, link)) continue;
      if (isBelowBar(link, bar)) continue;                 // header, not a comment
      var href = link.href || link.getAttribute("href") || "";
      var m = href.match(/\/groups\/([^/?#]+)/);
      if (!m || m[1] === "feed" || m[1] === "search") continue;
      var name = (link.innerText || "").trim().replace(/\s+/g, " ");
      if (!name || name.length > 100 || /^\d+$/.test(name)) continue;  // need a real name
      return { fb_id: "group:" + groupKey(m[1]), kind: "group", name: name,
               url: location.origin + "/groups/" + m[1] };
    }

    // Otherwise the post's author IS the source — a Page or a person's profile.
    if (author && author.name && author.url) {
      var pm = author.url.match(/facebook\.com\/([^/?#]+)/);
      if (pm && pm[1] && RESERVED_PATHS.indexOf(pm[1]) === -1) {
        return { fb_id: "profile:" + pm[1], kind: "profile",
                 name: author.name, url: author.url };
      }
    }
    return null;                          // origin unknown — caller skips it
  }

  /* How many people a group, page or profile reaches.
   *
   * Members for a group, followers for a page or a profile, read from the
   * page's own header and nowhere else. Strict for the same reason every
   * count here is: a wrong number is worse than none. So a count is taken
   * only from
   *
   *   - a link to THIS source's own members/followers list, reading
   *     "24K members" or "1,204 followers" and nothing more. The right rail
   *     lists other groups with their member counts, and those links point
   *     at other groups, so they fail the path test.
   *   - for a group, the header line "Public group · 24K members", which
   *     appears for the group you are standing in and no other.
   *
   * Never from inside a post: "we just hit 10K followers" is copy.
   * Facebook abbreviates, so "24K" is stored as 24,000. Not capped like
   * parseCount: a Page with 80M followers is real.
   */
  var AUDIENCE_RE = /^(\d[\d,.]*\s*[KMB]?)\s+(members?|followers?)$/i;
  var GROUP_HEADER_RE =
    /^(?:public|private|visible|hidden)\s+group\s*·\s*(\d[\d,.]*\s*[KMB]?)\s+members?$/i;

  function parseAudience(text) {
    var match = String(text || "").replace(/,/g, "").match(/^([\d.]+)\s*([KMB])?$/i);
    if (!match) return 0;
    var value = parseFloat(match[1]);
    if (isNaN(value)) return 0;
    var suffix = (match[2] || "").toUpperCase();
    if (suffix === "K") value *= 1e3;
    else if (suffix === "M") value *= 1e6;
    else if (suffix === "B") value *= 1e9;
    value = Math.round(value);
    return value > 0 && value < 5e9 ? value : 0;
  }

  function readAudience(source) {
    if (!source || source.isFeed || !source.url) return 0;
    var word = source.kind === "group" ? "member" : "follower";
    var base;
    try {
      base = new URL(source.url).pathname.replace(/\/+$/, "").toLowerCase();
    } catch (e) { return 0; }
    if (!base) return 0;

    var links = document.querySelectorAll('a[href*="' + word + '"]');
    for (var i = 0; i < links.length; i++) {
      var link = links[i];
      if (link.closest && link.closest('[role="article"], [role="complementary"]')) continue;
      var target;
      try { target = new URL(link.getAttribute("href"), location.href); }
      catch (e) { continue; }
      var path = target.pathname.replace(/\/+$/, "").toLowerCase();
      // This source's own path, exactly or followed by a slash — so
      // /groups/cats is not mistaken for /groups/catsofinstagram.
      if (path !== base && path.indexOf(base + "/") !== 0) continue;
      if ((path.slice(base.length) + target.search).toLowerCase().indexOf(word) === -1) continue;
      var text = visibleText(link.innerText || "").replace(/\s+/g, " ").trim();
      var m = text.match(AUDIENCE_RE);
      if (!m || m[2].toLowerCase().indexOf(word) !== 0) continue;
      var n = parseAudience(m[1]);
      if (n) return n;
    }

    if (source.kind === "group") {
      var spans = document.querySelectorAll("span");
      for (var j = 0; j < spans.length; j++) {
        var span = spans[j];
        // The side rail suggests other groups in exactly this format.
        if (span.closest && span.closest('[role="article"], [role="complementary"]')) continue;
        var line = visibleText(span.innerText || "").replace(/\s+/g, " ").trim();
        if (!line || line.length > 60) continue;
        var g = line.match(GROUP_HEADER_RE);
        if (g && parseAudience(g[1])) return parseAudience(g[1]);
      }
    }
    return 0;
  }

  // Once read, kept for the source: the header scrolls out of view long
  // before a scan ends, and a later batch should still carry the count.
  var AUDIENCE_BY_SOURCE = {};

  /* An ad or an algorithmic suggestion, which must never be captured.
   *
   * Facebook obfuscates the "Sponsored" label to defeat blockers, so this is a
   * best-effort text scan, not a guarantee — the strict source read above is
   * the real safety net. Bounded to the top of the post so a comment that
   * happens to say "sponsored" doesn't trip it.
   */
  function isSponsoredOrSuggested(article) {
    var text = (article.innerText || "").slice(0, 400);
    return /\bsponsored\b|suggested for you|people you may know|suggested\s+(?:group|post|for you)/i.test(text);
  }

  /* ------------------------------------------------------ post extraction */

  /* The link back to this post on Facebook.
   *
   * Two things went wrong before. A preview comment carries its own
   * permalink, so the comment's link could be taken as the post's; and every
   * query parameter was thrown away, including comment_id — which is fine —
   * but story_fbid lives in the query too, so those links were reduced to a
   * bare path that goes nowhere useful. When nothing usable was found the
   * dashboard fell back to opening the group, which is what "it just takes
   * me to the group" was.
   */
  function extractPermalink(article) {
    var links = article.querySelectorAll(
      'a[href*="/posts/"], a[href*="permalink"], a[href*="story_fbid"], ' +
      'a[href*="/videos/"], a[href*="/reel/"]'
    );

    var fallback = null;
    var i, link, href, cleaned;

    for (i = 0; i < links.length; i++) {
      link = links[i];
      href = link.href || link.getAttribute("href") || "";
      if (href.indexOf("/posts/") === -1 && href.indexOf("permalink") === -1 &&
          href.indexOf("story_fbid") === -1 && href.indexOf("/videos/") === -1 &&
          href.indexOf("/reel/") === -1) {
        continue;
      }
      if (!owned(article, link)) continue;          // a reply's own permalink

      cleaned = cleanPermalink(absolute(href));
      if (!cleaned) continue;

      // A link carrying comment_id points at a reply inside the post. It
      // still lands on the right post, so keep it if nothing better turns up.
      if (/[?&]comment_id=/.test(href)) {
        if (!fallback) fallback = cleaned;
        continue;
      }
      return cleaned;
    }

    /* Still nothing, so drop the ownership test.
     *
     * A live page carried seven links to /posts/ while posts were landing in
     * the dashboard with no link at all — the ownership walk was rejecting
     * them, most likely because the container found by aria-posinset does
     * not always enclose the header the timestamp lives in. A link to the
     * wrong post is bad; no link at all was the actual complaint, and the
     * only alternative on offer was opening the group.
     */
    for (i = 0; i < links.length; i++) {
      href = links[i].href || links[i].getAttribute("href") || "";
      if (!href) continue;
      var owning = links[i].closest('div[role="article"]');
      if (owning && isCommentArticle(owning)) continue;
      cleaned = cleanPermalink(absolute(href));
      if (cleaned) return cleaned;
    }
    return fallback;
  }

  // Facebook renders these as root-relative hrefs, and a bare path is no use
  // to the dashboard.
  function absolute(href) {
    if (!href) return "";
    if (href.indexOf("http") === 0) return href;
    if (href.charAt(0) === "/") return location.origin + href;
    return href;
  }

  function cleanPermalink(href) {
    var base = href.split("?")[0];
    // story_fbid links carry the identity in the query, so the path alone is
    // useless — keep the two parameters that actually locate the post.
    var query = href.split("?")[1] || "";
    var keep = [];
    query.split("&").forEach(function (pair) {
      if (/^(story_fbid|id)=/.test(pair)) keep.push(pair);
    });
    return keep.length ? base + "?" + keep.join("&") : base;
  }

  function hashString(str) {
    var hash = 0;
    for (var i = 0; i < str.length; i++) {
      hash = ((hash << 5) - hash + str.charCodeAt(i)) | 0;
    }
    return Math.abs(hash).toString(36);
  }

  function extractPostId(article, permalink, body, author, extra) {
    if (permalink) {
      var idMatch = permalink.match(/(?:posts|permalink|videos|reel)\/(\d+)/);
      if (idMatch) return idMatch[1];
      return permalink;
    }

    /* No permalink — Facebook usually only exposes one on hover.
     *
     * Hashing author + body alone was survivable while a caption was
     * required, because the caption made posts distinct. Now that photo
     * posts and memes are captured too, a caption-less post contributes
     * nothing to the hash and every one by the same author collapses onto a
     * single id — which is precisely how a group of two hundred once deduped
     * down to three.
     *
     * The timestamp, the image and the counts differ between two posts by
     * the same person almost without exception. If fewer than two signals
     * exist at all, a sequence number is added: two rows for one post is a
     * visible, deletable problem, while a colliding id silently swallows a
     * whole scan.
     */
    extra = extra || {};
    var parts = [
      author || "",
      (body || "").slice(0, 200),
      extra.posted || "",
      extra.image || "",
      extra.counts || ""
    ];
    /* What actually distinguishes one post from another.
     *
     * An author plus a timestamp is not enough: Facebook shows relative times
     * ("2d"), so two caption-less posts by the same person on the same day
     * hash identically and the second silently overwrites the first. Only a
     * caption or an image is reliably unique, and without either the id gets
     * a sequence number.
     *
     * The cost is a possible duplicate row across separate scans. That is
     * visible and deletable; a collision silently swallows posts, which is
     * how two hundred once became three.
     */
    var distinguishing = (body ? 1 : 0) + (extra.image ? 1 : 0);
    if (!distinguishing && !author && !extra.posted) return null;
    if (!distinguishing) parts.push("s" + (idSequence++));
    return "h" + hashString(parts.join("|"));
  }

  // Tie-breaker for posts with nothing distinguishing about them.
  var idSequence = 0;

  // Names that are chrome, not people.
  var NOT_A_NAME = /^(like|comment|share|reply|see more|follow|join|group|admin|moderator|top contributor|author|·|\d+[hdwmy]|anonymous participant)$/i;

  function extractAuthor(article, bar) {
    // The author link lives in the post header, above the action bar. Casting
    // wider than that picks up commenters, tagged users, and link previews —
    // which is how posts ended up attributed to "Unknown" or to a commenter.
    var candidates = article.querySelectorAll(
      'h2 a[role="link"], h3 a[role="link"], h4 a[role="link"], ' +
      'h2 a, h3 a, h4 a, strong a, a[role="link"] strong, ' +
      'span a[role="link"], a[role="link"]'
    );

    for (var i = 0; i < candidates.length; i++) {
      var el = candidates[i];
      if (isBelowBar(el, bar)) continue;
      if (!owned(article, el)) continue;

      var text = (el.textContent || "").trim().replace(/\s+/g, " ");
      var anchor = el.tagName === "A" ? el : el.closest("a");
      var href = (anchor && anchor.href) || "";

      if (!text || text.length < 2 || text.length > 80) continue;
      if (NOT_A_NAME.test(text)) continue;
      if (text.charAt(0) === "#") continue;
      // A link into the group itself is the group name, not a person.
      if (href.indexOf("/groups/") !== -1 && href.indexOf("/user/") === -1) continue;
      // Reject anything that is plainly a timestamp or a bare number.
      if (/^\d[\d.,:\s]*$/.test(text)) continue;

      return { name: text, url: href ? href.split("?")[0] : null };
    }

    // Fallback: a profile URL in the header still identifies the author even
    // when the visible name is rendered in a way the selectors miss.
    var profile = article.querySelector(
      'a[href*="/user/"], a[href*="profile.php"], a[href*="facebook.com/"][role="link"]'
    );
    if (profile && !isBelowBar(profile, bar)) {
      var slug = (profile.href || "").split("?")[0].replace(/\/$/, "").split("/").pop();
      if (slug && !/^\d+$/.test(slug) && slug !== "groups") {
        return { name: slug.replace(/[._-]/g, " "), url: profile.href.split("?")[0] };
      }
    }

    return { name: "Unknown", url: null };
  }

  // "facebook" is in here because a caption-less post was arriving with a body
  // of exactly "Facebook" — the platform's own name, from an attribution or
  // embed label, winning the caption slot because nothing else was competing
  // for it. No post is ever really captioned with that one word alone, and
  // this only ever matches a block that is nothing but it.
  var CHROME_RE = /^(like|comment|share|reply|see more|see less|all reactions|most relevant|top comments|newest|write a comment|view more comments|facebook|\d+\s*(comments?|shares?|likes?|reactions?)|·|\d+[hdwmy])$/i;

  /* The post/comment boundary.
   *
   * Facebook gives comments role="article" too, and does not reliably nest
   * them inside the post's own article — so "exclude nested articles" let
   * every comment through as a post. Worse, a comment is often longer than
   * the caption, so picking the longest text block returned the comment even
   * for posts that were correctly identified.
   *
   * Two structural facts fix both: a post offers Share (a comment offers
   * Reply), and everything belonging to the post sits ABOVE the Like/Comment/
   * Share bar while comments sit below it.
   */

  /* The Like/Comment/Share bar. Everything below it belongs to the replies.
   *
   * Two passes, and the order matters. A real button whose visible text is
   * exactly "Like" is unambiguous; an aria-label beginning "Send this to
   * friends" is not — Facebook uses that wording on share controls that can
   * sit ABOVE the reaction summary. Matching it first made that control the
   * "bar", so the reaction count counted as below it and was thrown away,
   * and the post landed in the dashboard marked "not read".
   */
  function findActionBar(article) {
    var candidates = article.querySelectorAll('[role="button"], [aria-label]');
    var i, el;

    // Pass 1: an actual Like/Comment/Share button.
    for (i = 0; i < candidates.length; i++) {
      el = candidates[i];
      var text = (el.textContent || "").trim();
      if (/^(like|comment|share)$/i.test(text)) return el;
      var label = (el.getAttribute("aria-label") || "").trim();
      if (/^(like|comment|share)$/i.test(label)) return el;
    }

    // Pass 2: the looser wordings, and the LAST one rather than the first —
    // the action bar sits below the post's content, so when in doubt the
    // later candidate keeps more of the post above the cutoff.
    var fallback = null;
    for (i = 0; i < candidates.length; i++) {
      el = candidates[i];
      var lbl = (el.getAttribute("aria-label") || "").trim();
      if (/^(like|comment|share|leave a comment|send this to friends)/i.test(lbl)) {
        fallback = el;
      }
    }
    return fallback;
  }

  // Elements owned by THIS article, not by a reply nested inside it.
  // querySelector searches all descendants, and a post contains its own
  // comments — so an unscoped lookup finds the comments' media and buttons.
  function owned(article, el) {
    // Not "is the nearest article this one" — the post container often has
    // no role at all, and that test then excluded every element inside it.
    // What matters is only that the element is not part of a reply.
    // Walk up from the element. If a comment article is reached before the
    // post container, the element belongs to that reply; if the container is
    // reached first, it is the post's own.
    var node = el;
    while (node) {
      if (node === article) return true;
      if (node.getAttribute) {
        if (isCommentArticle(node)) return false;
        // A shared post nests the ORIGINAL inside the sharer's article, and its
        // viral counts must not be read as the sharer's (a share with 3
        // reactions came back with the original's 6,858 / 29,957). But Facebook
        // also WRAPS a real post in an outer article, where the nested one IS
        // the post — the two look identical, so a blanket exclusion drops real
        // posts. Only the embed identified during engagement reading (the nested
        // article the OUTER out-reacts) is excluded, and only there.
        if (engagementExcludeEmbed && node === engagementExcludeEmbed) return false;
      }
      node = node.parentElement;
    }
    return false;
  }

  // Set only while extractEngagement reads counts: the shared-post embed whose
  // tallies belong to the original, not to this post. Null the rest of the time
  // so body, author and discovery still see the whole article.
  var engagementExcludeEmbed = null;

  /* The nested shared post to ignore when reading THIS post's counts, or null.
   *
   * A nested article is an embed to exclude only when the outer post carries
   * its own reaction summary outside it — that is what separates "I shared a
   * viral post" (exclude the original's counts) from "Facebook wrapped my post"
   * (the nested article is the post; read it).
   */
  function sharedEmbed(article) {
    var nested = article.querySelectorAll('div[role="article"]');
    for (var i = 0; i < nested.length; i++) {
      var n = nested[i];
      if (n === article || isCommentArticle(n)) continue;
      if (outerReactsOutside(article, n)) return n;
    }
    return null;
  }

  // Does the post have its own reaction summary OUTSIDE the given embed? A bare
  // "Like" button is not a summary; a count-of-reactions or "reacted" is.
  function outerReactsOutside(article, embed) {
    var labelled = article.querySelectorAll("[aria-label]");
    for (var i = 0; i < labelled.length; i++) {
      var el = labelled[i];
      if (embed.contains(el) || isCommentArticle(el)) continue;
      var lab = el.getAttribute("aria-label") || "";
      if (/reacted|\d[\d.,]*\s*[KMB]?\s+(?:reactions?|likes?)\b/i.test(lab)) return true;
    }
    return false;
  }

  // True when `el` sits after the action bar — i.e. in the comments.
  /* Read a field, and never let reading it cost the post.
   *
   * These extractors run against a live page that changes under them. A post
   * without its type or its date is still worth having; a post that was never
   * queued because one of them threw is not. */
  function optional(read, fallback) {
    try {
      var value = read();
      return value === undefined ? fallback : value;
    } catch (err) {
      return fallback;
    }
  }

  function isBelowBar(el, bar) {
    if (!bar || !el) return false;
    return !!(bar.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING);
  }

  // Which post a comment belongs to. Nested comments have the post as an
  // ancestor; siblings are matched to the nearest preceding post instead.

  // Elements belonging to THIS article, excluding anything owned by a nested
  // article. querySelector searches all descendants, and a post contains its
  // own comments — so an unscoped lookup finds the comments' Reply buttons
  // and concludes the post is a comment.
  function ownQuery(article, selector) {
    var found = article.querySelectorAll(selector);
    for (var i = 0; i < found.length; i++) {
      if (owned(article, found[i])) return found[i];
    }
    return null;
  }

  /* Post vs comment.
   *
   * A previous version gated on a single signal — Reply present and Share
   * absent meant comment — which rejected every post the moment Share
   * detection missed, and Share detection misses often because that button's
   * label varies. Signals are weighed instead, so no single miss can zero out
   * a whole scan.
   */
  function classify(article) {
    var score = 0;
    var reasons = [];

    // Facebook labels comment containers explicitly. Strongest signal there is.
    var ownLabel = article.getAttribute("aria-label") || "";
    if (/^comment by/i.test(ownLabel) || /^reply by/i.test(ownLabel)) {
      return { isPost: false, confident: true, why: "aria-label says comment" };
    }

    /* Nested inside another article — but that is not proof on its own.
     *
     * Facebook wraps feed items, and a shared post renders the original
     * inside the sharer's article, so treating nesting as conclusive
     * discarded real posts. Now that only confident comments are skipped
     * entirely, a false "confident comment" costs the post itself.
     *
     * A post carries a Share control; a reply carries Reply and never Share.
     * Require that before calling it settled.
     */
    if (article.parentElement && article.parentElement.closest('div[role="article"]')) {
      var hasShare = ownQuery(article,
        '[aria-label*="Share" i], [aria-label*="Send this to friends" i]');
      var hasReply = ownQuery(article, '[aria-label*="Reply" i]');
      if (!hasShare && hasReply) {
        return { isPost: false, confident: true, why: "nested, Reply, no Share" };
      }
      if (!hasShare) {
        // Nested and unrecognisable: not captured as a comment, not
        // discarded either — let the scoring below decide.
        score -= 1; reasons.push("nested");
      }
    }

    // Feed items carry positional metadata; comments do not.
    if (article.hasAttribute("aria-posinset")) { score += 3; reasons.push("posinset"); }

    // A permalink to a post is definitional.
    var link = extractPermalink(article);
    if (link && /\/(posts|permalink|videos|reel)\//.test(link)) {
      score += 3; reasons.push("permalink");
    }

    // Share belongs to posts — but only this article's own Share button.
    if (ownQuery(article, '[aria-label*="Send this to friends" i], [aria-label*="Share" i]')) {
      score += 2; reasons.push("share");
    }

    // Reply belongs to comments — again, only its own.
    if (ownQuery(article, '[aria-label*="Reply" i]')) { score -= 2; reasons.push("reply"); }

    // Posts show a share/comment tally; comments almost never do.
    if (ownQuery(article, '[aria-label*="shares" i], [aria-label*="comments" i]')) {
      score += 1; reasons.push("tally");
    }

    return {
      isPost: score >= 2,
      confident: score >= 3 || score <= -1,
      why: reasons.join("+") || "no signals"
    };
  }

  function looksLikePost(article) {
    return classify(article).isPost;
  }

  /* Text made up entirely of Facebook's own controls.
   *
   * CHROME_RE only matches a control on its own; a run of them
   * ("Like Comment Share", "See more · Reply") slips through, and the loose
   * caption pass will take it as the post's body when there is no caption.
   */
  var CHROME_WORDS = /^(like|comment|comments|share|shares|reply|replies|see more|see less|all reactions|most relevant|top comments|newest|write a comment|view more comments|facebook|·|\||\d+|\d+[hdwmy])$/i;

  /* No upper bound on the run.
   *
   * This used to give up at more than eight words, which had the rule exactly
   * backwards: the LONGER a run of pure furniture is, the more certainly it is
   * furniture. A coloured-background post arrived with a caption of the word
   * "Facebook" repeated thirty-three times, and it survived precisely because
   * it was long. Real writing exits the loop on its first ordinary word, so
   * there is nothing to save by stopping early.
   */
  function isOnlyChrome(text) {
    var parts = String(text).split(/[\s·|]+/).filter(Boolean);
    if (!parts.length) return false;
    for (var i = 0; i < parts.length; i++) {
      if (!CHROME_WORDS.test(parts[i])) return false;
    }
    return true;
  }

  /* Notices Facebook shows only to the person who wrote the post.
   *
   * Scanning your own profile, a boosted post carries "Your last boost for this
   * post is now paused" or "See insights and ads" in the post body, and on a
   * short or captionless post that notice is the longest block, so it became
   * the caption. A block made of nothing but these phrases is never writing.
   * A real caption that merely mentions a boost has other words and survives.
   */
  var OWNER_NOTICE_RE = new RegExp(
    "your (?:last |latest )?boost(?: for this post)? (?:is|was|has been|has) " +
      "(?:now )?(?:paused|ended|finished|completed|active|running|rejected|" +
      "declined|not approved|in review|under review|scheduled)" +
    "|see (?:post )?insights(?: and ads)?|view insights" +
    "|boost (?:post|again|this post|unavailable)|this post (?:is|was) boosted",
    "gi");

  function isOwnerNotice(text) {
    var value = visibleText(text);
    if (!value.match(OWNER_NOTICE_RE)) return false;
    return value.replace(OWNER_NOTICE_RE, "").replace(/[\s·|.,:;!?\-–—]+/g, "") === "";
  }

  /* The comment section, wherever it starts.
   *
   * findActionBar is the usual cutoff, but it returns null whenever Facebook
   * renders the bar as bare icons — and with no bar every reply and the
   * composer become caption candidates. That is how a post came back with a
   * body of somebody else's comment, and how "Comment as Jeff" and the reader's
   * own name ended up as captions.
   *
   * These markers are a second, independent cutoff. Each one only ever appears
   * below the post, none of them depends on the bar being found, and the
   * composer is present even on a post with no replies yet.
   */
  var COMMENT_MARKER_RE =
    /^(comment as\b|write a (public )?comment\b|view more comments\b|view \d+ (more )?(compl|repl))/i;

  // The same markers found anywhere inside a block rather than at its start:
  // a block that CONTAINS the composer spans the whole article, so it is the
  // post rather than the post's caption.
  var COMMENT_SECTION_RE =
    /\b(comment as\b|write a (public )?comment\b|view more comments\b|view \d+ (more )?repl)/i;

  function findCommentBoundary(article) {
    var nodes = article.querySelectorAll('div, span, a, [role="button"], [aria-label]');
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      if (!owned(article, el)) continue;
      // Length-capped so this matches the control itself and not some wrapper
      // that merely contains it far below.
      var text = (el.innerText || "").trim();
      if (text && text.length <= 60 && COMMENT_MARKER_RE.test(text)) return el;
      var label = ((el.getAttribute && el.getAttribute("aria-label")) || "").trim();
      if (label && COMMENT_MARKER_RE.test(label)) return el;
    }
    return null;
  }

  function extractBody(article, authorName, bar) {
    // Computed once and handed to every pass, including the bar-less ones
    // below — it is the only cutoff those passes have.
    var commentsAt = findCommentBoundary(article);

    // The caption is the longest text block ABOVE the action bar. Without the
    // cutoff a long comment beats a short caption — which is how "that's
    // funny, flat earthers will think this is a real picture" got saved as
    // the body of a post captioned "Artemis 2 captures its first views".
    var strict = longestTextBlock(
      article, authorName, bar, 'div[dir="auto"], span[dir="auto"]', commentsAt);
    if (strict) return strict;

    /* dir="auto" is a convention, not a guarantee.
     *
     * A live page report showed articles with plenty of visible text and
     * dirAuto=0 — the selector matched nothing, the post was recorded as
     * having no caption, and it was dropped as a shell. This fallback only
     * runs when the strict pass found nothing, so it can add captures and
     * never remove them.
     */
    var loose = longestTextBlock(article, authorName, bar, "div, span, p", commentsAt);
    if (loose) return loose;

    /* Still nothing — so drop the action-bar cutoff entirely.
     *
     * Both passes above are bounded by the bar, which is correct when the
     * bar is where it looks. When findActionBar latches onto something near
     * the TOP of the article, every text block counts as "below" it and the
     * post reads as empty — which is the "skipped, no text" landing on posts
     * that plainly have text.
     *
     * Without the cutoff a reply's text can win instead of the caption. That
     * is the lesser failure by a wide margin: a post saved with the wrong
     * caption is visible and fixable, a post never saved at all is invisible.
     *
     * The comment boundary still applies here even though the bar does not.
     * Dropping BOTH cutoffs is what let a stranger's reply become the caption
     * on every post whose action bar rendered as bare icons.
     */
    return longestTextBlock(article, authorName, null, 'div[dir="auto"], span[dir="auto"]', commentsAt) ||
           longestTextBlock(article, authorName, null, "div, span, p", commentsAt);
  }

  /* Characters Facebook inserts between letters so text cannot be matched.
   *
   * A captured caption came back as 120 characters of which 60 were U+034F
   * COMBINING GRAPHEME JOINER — one after every visible letter. They render
   * as nothing and carry no meaning; they exist to break string matching.
   *
   * Deliberately NOT stripped: U+200D and U+200C. Those are structural in
   * real text — a zero-width joiner is what holds an emoji family together,
   * and removing it turns one glyph into four separate people.
   */
  var INVISIBLE_RE = /[͏​‎‏⁠-⁤﻿­]/g;

  function visibleText(value) {
    return String(value == null ? "" : value).replace(INVISIBLE_RE, "");
  }

  /* Is this block a decoy rather than a caption?
   *
   * Facebook plants text nodes of scrambled characters interleaved with those
   * joiners. The caption is chosen by length, so a decoy longer than the real
   * copy wins and the post arrives with gibberish where its words should be —
   * which is what "a lot of the posts have long numbers and letters next to
   * them" was.
   *
   * The test is the interleaving, not the content. Real writing does not come
   * one-invisible-character-per-letter; the observed decoys are exactly half
   * joiners. A fifth is far past anything punctuation or formatting produces,
   * and well under what a decoy shows.
   *
   * This only ever decides WHICH block becomes the caption. A post whose
   * every block is a decoy is still captured, with no caption — the same as
   * any post that never had one.
   */
  function isDecoyText(raw) {
    var text = String(raw || "");
    // Domain decoys are short, so this is tested before the length floor below.
    if (isDomainDecoy(text)) return true;
    if (text.length < 12) return false;
    var hidden = (text.match(/[͏​]/g) || []).length;
    if (hidden / text.length >= 0.2) return true;
    // A second decoy shape, this one with no joiners at all: a single unbroken
    // run of mixed-case letters and digits. Facebook plants these too, and on
    // a post with no real caption to outrank them one becomes the "caption" —
    // which is how a captionless photo landed with a body of
    // "Q60yj701njCNjxYWFmTQNtvVn5Dd0JNaaU09jgorkngXF3xsmjN". Detected on shape,
    // never on content, so it cannot be fooled by what the token happens to spell.
    return isTokenDecoy(text);
  }

  /* A joiner-free decoy: one long unbroken alphanumeric token.
   *
   * No human caption is a thirty-character word, so length plus the total
   * absence of whitespace already separates these from real copy. The one
   * kind of legitimate single-token caption is a link, a handle or a hashtag,
   * and each is carved out explicitly.
   *
   * Requiring all three character classes — an uppercase letter, a lowercase
   * letter AND a digit — is what keeps a genuinely long word safe: a German
   * compound runs long but never mixes numbers into its letters, so it is
   * left alone. A decoy that happened to omit digits would slip through, but
   * that only leaves the status quo in place; it never removes a real caption.
   *
   * Like every other branch here this decides only WHICH block becomes the
   * caption. A post whose lone text block is a token decoy is still captured,
   * with no caption — the same as any photo posted without words.
   */
  function isTokenDecoy(raw) {
    var text = String(raw || "").trim();
    // Twenty, not thirty. "kzfuqdTwMaj4osRaigGNJeAvHM" is twenty-six and was
    // arriving as a caption. The old floor was set by the length of the first
    // sample ever seen, not by anything about where real captions stop.
    if (text.length < 20) return false;
    if (/\s/.test(text)) return false;                        // one unbroken run
    if (/^(?:https?:\/\/|www\.)/i.test(text)) return false;   // a link is real copy
    if (text.charAt(0) === "@" || text.charAt(0) === "#") return false;  // handle / hashtag
    if (text.indexOf(".") !== -1 || text.indexOf("/") !== -1) return false;  // domains, paths
    // Mixed case is the shape of all of these; a shout or a slug is not one.
    if (!/[A-Z]/.test(text) || !/[a-z]/.test(text)) return false;
    // Thirty and over, a digit alone is damning — that was the original rule
    // and it never misfired. Between twenty and thirty the letters have to
    // spell nothing as well, so a real run-on like "iPhone15ProMaxUnlocked"
    // is not taken for a generated one.
    if (text.length >= 30 && /[0-9]/.test(text)) return true;
    return looksRandomLetters(text);
  }

  /* A decoy dressed as a domain: "Ghgb4e.com".
   *
   * The token-decoy test carves out anything with a dot to protect real links,
   * and Facebook plants exactly that — a short fake domain as the whole caption,
   * so a captionless post arrives reading "Ghgb4e.com". A domain people actually
   * type is lowercase; the signature here is a single bare domain (no scheme, no
   * path) whose label carries BOTH an uppercase letter and a digit, which no
   * ordinary domain does. Requiring both keeps clean links (mystore.com,
   * bit.ly), plain brand casing (MyStore.com) and worded promo domains
   * (promo2024.com) safe. Like every branch here it only decides the caption —
   * a post whose lone block is one of these is still captured, with none.
   *
   * Requiring a digit was tuned to that one sample. Casing was the second
   * guess and was tuned to the second sample. Both missed "mrukbzoeu.com",
   * which carries neither. The signal is not punctuation or case — it is that
   * the letters spell nothing. See looksRandomLetters.
   */

  /* Do these letters look typed, or generated?
   *
   * Two shapes give a random string away, and neither depends on case, digits
   * or length alone — which is what the previous two attempts leaned on, and
   * why each one only caught the sample it was written from.
   *
   * FIRST: the opening consonant cluster. Every language a domain gets named
   * in has a small set of clusters a word may begin with — "str", "ch", "pl".
   * "mr" is not among them, and neither is "kz". A generator does not know
   * that, so it produces openings no word has. Short labels are exempt because
   * acronyms are not words either and are perfectly real: NFL, ESPN, SHRM.
   *
   * SECOND: a run of five consonants with no vowel between them. "YjDuBghsl"
   * has "bghsl". Real names break for a vowel long before that. Five and not
   * four, because "TechCrunch" runs to four (chcr) and someone might paste it.
   *
   * y counts as a vowel throughout: it is the vowel in "MyStore", and calling
   * it a consonant would cost that real domain its caption.
   *
   * This is a heuristic about spelling, so it will never be perfect in either
   * direction. It is tuned to prefer a blank caption over a fabricated one,
   * which is the operator's explicit instruction: a post with nothing written
   * on it should arrive with nothing written on it.
   */
  var VALID_ONSETS = {
    bl: 1, br: 1, ch: 1, chr: 1, cl: 1, cr: 1, dr: 1, dw: 1, fl: 1, fr: 1,
    gh: 1, gl: 1, gn: 1, gr: 1, kl: 1, kn: 1, kr: 1, kw: 1, ph: 1, phl: 1,
    phr: 1, pl: 1, pn: 1, pr: 1, ps: 1, qu: 1, rh: 1, sc: 1, sch: 1, scr: 1,
    sh: 1, shr: 1, sk: 1, sl: 1, sm: 1, sn: 1, sp: 1, sph: 1, spl: 1, spr: 1,
    sq: 1, squ: 1, st: 1, str: 1, sv: 1, sw: 1, th: 1, thr: 1, tr: 1, ts: 1,
    tw: 1, vl: 1, wh: 1, wr: 1, zh: 1, zl: 1, zw: 1
  };

  function isVowel(ch) { return "aeiouy".indexOf(ch) !== -1; }

  function looksRandomLetters(raw) {
    var letters = String(raw || "").replace(/[^A-Za-z]/g, "").toLowerCase();
    if (letters.length < 6) return false;   // acronyms and short names are exempt

    // The opening cluster, up to the first vowel.
    var onset = "";
    for (var i = 0; i < letters.length && !isVowel(letters.charAt(i)); i++) {
      onset += letters.charAt(i);
    }
    if (onset.length >= 2 && !VALID_ONSETS[onset]) return true;

    var run = 0;
    for (var j = 0; j < letters.length; j++) {
      if (isVowel(letters.charAt(j))) { run = 0; continue; }
      run += 1;
      if (run >= 5) return true;
    }
    return false;
  }

  /* A caption that is nothing but a bare domain is not a caption.
   *
   * Three rules were written before this one, each catching the sample in
   * front of it and missing the next: a digit in the label (Ghgb4e.com), then
   * mixed case (YjDuBghsl.com), then unpronounceable spelling
   * (mrukbzoeu.com). KJYAC.com went through all three, and at that point the
   * pattern is the tell — the premise was wrong, not the thresholds.
   *
   * These are not random strings that happen to look like domains. They are
   * domains: the label Facebook prints on a link-preview card. That is why
   * they keep arriving, why they are always a lone token, and why no amount
   * of spelling analysis ever caught them all — some of them are real,
   * ordinary, well-spelled domain names.
   *
   * A card's domain label is never what the author wrote. Neither is a lone
   * URL sitting where copy should be. So the whole shape goes, real domains
   * included: a post captioned only "mystore.com" now arrives with no
   * caption, which is the operator's stated preference — a post with nothing
   * written on it should show nothing rather than something invented.
   *
   * Only a token ALONE is affected. "Check out mystore.com" has whitespace,
   * so it is writing, and it is kept whole.
   */
  function isDomainDecoy(raw) {
    var text = String(raw || "").trim();
    if (!text || /\s/.test(text)) return false;                 // a single token only
    if (text.indexOf("/") !== -1) return false;                 // a real URL with a path
    if (/^(?:https?:\/\/|www\.)/i.test(text)) return false;     // an explicit link
    // Bare domain shape: one or more labels then a TLD, nothing else.
    return /^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$/.test(text);
  }

  /* Is this "caption" just a piece of the author's name?
   *
   * The full-name check catches a header block reading "Jeff Randle". It does
   * not catch one reading "Jeff", because that is not the author's name — it
   * is part of it. Facebook renders the first name alone in several places
   * (the header on a narrow layout, tag lines, the composer), and on a post
   * with no caption of its own a lone first name is the longest thing left
   * standing, so it wins the caption slot and the post arrives titled with
   * somebody's name.
   *
   * Only exact, whole-name-part matches count. A caption that merely CONTAINS
   * the name is real copy — "Jeff was right about this" is a post — so this
   * compares the entire block against each part and nothing less.
   *
   * A name part under two characters is ignored: an initial is too close to
   * ordinary text to spend a caption on.
   */
  function isBareNamePart(text, authorName) {
    var body = String(text || "").trim().replace(/\s+/g, " ");
    var name = String(authorName || "").trim();
    if (!body || !name) return false;
    if (body.indexOf(" ") !== -1) return false;      // one word only

    var stripped = body.replace(/[.,:;!?'"“”‘’]+$/, "");
    var parts = name.split(/\s+/);
    for (var i = 0; i < parts.length; i++) {
      var part = parts[i].replace(/[.,]+$/, "");
      if (part.length < 2) continue;
      if (part.toLowerCase() === stripped.toLowerCase()) return true;
    }
    return false;
  }

  /* The reader's own name, learned from the page's furniture.
   *
   * Posts in a GROUP were arriving captioned "Jeff" — the operator's name,
   * on posts the operator did not write. isBareNamePart cannot help there:
   * it compares against the author, and the author is somebody else. The name
   * is arriving as viewer chrome — the comment composer, a tag line, a
   * reaction attribution — and on a caption-less post that lone word is the
   * longest thing left for the relaxed pass to find.
   *
   * Rather than hunt for the element that holds it, which means guessing at
   * Facebook's markup and has cost this project a day before, the name is
   * read from where it is unambiguous: the banner and navigation landmarks,
   * which sit OUTSIDE every article. Whatever a person's name is, Facebook
   * writes it up there for the account that is signed in.
   *
   * Only person-name-shaped strings contribute — two or three capitalised
   * words — and each of their parts is registered, so a block holding just
   * the first name is recognised. Nothing else from the chrome is collected:
   * a caption reading "Marketplace" is odd but it is not this bug, and the
   * narrower this is, the less real writing it can cost.
   *
   * ARIA landmarks are used because this file already relies on them
   * throughout and they survive Facebook's class-name churn. If neither
   * landmark exists the set is empty and nothing changes.
   */
  var VIEWER_NAMES = null;
  var VIEWER_NAMES_AT = 0;
  var PERSON_NAME_RE = /^[A-Z][A-Za-z'’\-]+(?: [A-Z][A-Za-z'’\-]+){1,2}$/;

  function viewerNames() {
    var now = Date.now();
    // The navigation does not change mid-scan, and rebuilding this per post
    // would walk the banner hundreds of times a sweep.
    if (VIEWER_NAMES && now - VIEWER_NAMES_AT < 60000) return VIEWER_NAMES;

    var set = Object.create(null);
    try {
      // Queried one at a time rather than as a group selector: this has to run
      // against whatever DOM it is handed, and a comma-separated selector is
      // the first thing a minimal implementation drops.
      var roots = [];
      var landmarks = ['[role="banner"]', '[role="navigation"]'];
      for (var L = 0; L < landmarks.length; L++) {
        var hits = document.querySelectorAll(landmarks[L]) || [];
        for (var h = 0; h < hits.length; h++) roots.push(hits[h]);
      }
      for (var i = 0; i < roots.length && i < 6; i++) {
        var els = roots[i].querySelectorAll("a, span, div, img, image");
        for (var j = 0; j < els.length && j < 500; j++) {
          var el = els[j];
          // The name lives in the label or the avatar's alt as often as it
          // does in visible text, so all three are read.
          var candidates = [
            el.getAttribute && el.getAttribute("aria-label"),
            el.getAttribute && el.getAttribute("alt"),
            el.innerText
          ];
          for (var c = 0; c < candidates.length; c++) {
            var raw = String(candidates[c] || "").trim().replace(/\s+/g, " ");
            if (!raw || raw.length > 40 || !PERSON_NAME_RE.test(raw)) continue;
            set[raw.toLowerCase()] = true;
            var parts = raw.split(" ");
            for (var p = 0; p < parts.length; p++) {
              if (parts[p].length >= 2) set[parts[p].toLowerCase()] = true;
            }
          }
        }
      }
    } catch (e) { /* no document, or a locked-down frame */ }

    VIEWER_NAMES = set;
    VIEWER_NAMES_AT = now;
    return set;
  }

  function isViewerName(text) {
    var body = String(text || "").trim().replace(/\s+/g, " ");
    if (!body || body.length > 40 || body.indexOf(" ") !== -1) {
      // Only a single bare word is judged here. A multi-word caption that
      // happens to contain a name is writing, and the full-name case is
      // already covered by the author guards.
      if (!PERSON_NAME_RE.test(body)) return false;
    }
    return !!viewerNames()[body.replace(/[.,:;!?]+$/, "").toLowerCase()];
  }

  function longestTextBlock(article, authorName, bar, selector, commentsAt) {
    var blocks = article.querySelectorAll(selector);
    var best = "";

    for (var i = 0; i < blocks.length; i++) {
      var el = blocks[i];
      if (isBelowBar(el, bar)) continue;          // comments live below it

      // And below the comment boundary, which holds even when the bar is null.
      if (commentsAt) {
        if (el === commentsAt) continue;
        if (commentsAt.contains && commentsAt.contains(el)) continue;
        if (isBelowBar(el, commentsAt)) continue;
      }

      // The action bar is not "above" itself, so the loose pass happily took
      // its own text — a caption-less post came back with a body of
      // "Like Comment Share", and every such post then hashed to the same id.
      if (bar && (el === bar || (bar.contains && bar.contains(el)))) continue;

      var raw = el.innerText ? el.innerText.trim() : "";
      // A decoy beats the real caption on length, so it has to be rejected
      // before length is compared — otherwise it wins and nothing else is
      // ever considered.
      if (isDecoyText(raw)) continue;

      var text = visibleText(raw).trim();
      if (!text || text.length <= best.length) continue;
      if (CHROME_RE.test(text)) continue;
      if (isOnlyChrome(text)) continue;
      if (isOwnerNotice(text)) continue;

      /* A block holding the post's own furniture is the POST, not its caption.
       *
       * When a wrapper survives the child-count guard below, its text is the
       * whole item — header, background layer, tallies, every reply and the
       * composer — and being the longest thing in the article it wins. That is
       * the "Facebook Facebook Facebook … Comment as Jeff" body. Both tests are
       * things a caption never contains: its own reaction tally or action bar,
       * and any part of the comment section.
       */
      if (looksLikePostChrome(text)) continue;
      if (COMMENT_SECTION_RE.test(text)) continue;

      // The header block is just the author's name, sometimes with a timestamp.
      if (authorName && text.replace(/\s+/g, " ") === authorName) continue;
      if (authorName && text.indexOf(authorName) === 0 && text.length < authorName.length + 25) continue;
      // Or one part of it standing alone — a lone first name is a header too.
      if (authorName && isBareNamePart(text, authorName)) continue;
      // The READER's name, which belongs to no author on the page.
      if (isViewerName(text)) continue;

      // A block whose text is entirely a link is navigation, not post copy.
      var link = el.querySelector('a[role="link"]');
      if (link && (link.innerText || "").trim().length >= text.length - 2) continue;

      // Belt and braces: anything owned by a different article isn't ours.
      if (!owned(article, el)) continue;

      // In the loose pass this would otherwise pick the article's own
      // wrapper, whose text is the whole post plus all of its chrome.
      if (el.children && el.children.length > 6) continue;

      best = text;
    }
    return cut(best, 5000);
  }

  /* Is this token a count rather than a timestamp or a year?
   *
   * parseCount turns "5h" into 5 and "2024" into 2024, so a post's age would
   * otherwise be stored as its reaction count. h/d/w/y are unambiguously
   * time; lowercase m is minutes, uppercase M is millions, and Facebook is
   * consistent about the case.
   */
  function looksLikeACount(token) {
    var text = String(token || "").trim();
    if (!text) return false;
    if (/^\d+\s*[hdwy]$/i.test(text)) return false;
    if (/^\d+\s*m$/.test(text)) return false;
    if (/^(19|20)\d{2}$/.test(text.replace(/,/g, ""))) return false;
    if (/^\d{1,2}:\d/.test(text)) return false;
    if (/^\d{1,2}\/\d/.test(text)) return false;
    return /^\d[\d.,]*\s*[KMB]?$/.test(text);
  }

  /* The reaction summary with no wording attached.
   *
   * Every pattern above needs a word — "reactions", "likes", "reacted".
   * Facebook frequently renders the summary as a bare number beside the
   * emoji icons, so on those layouts nothing matched and every post landed
   * in the dashboard marked "not read".
   *
   * Only elements whose ENTIRE text is a count are considered, which is what
   * keeps a number inside the caption out: a caption is never exactly "312".
   * Runs only when the worded patterns found nothing, so it can add reads
   * and never remove them.
   */
  /* The row of bare counts under a post, in document order.
   *
   * Deliberately narrow. Only leaf nodes whose ENTIRE text is a plausible
   * count, only within the post, and only when two or three of them sit
   * together — a lone number is the reaction summary and is handled
   * elsewhere, while four or more means this is not the counts row at all
   * and guessing would be worse than leaving the numbers alone.
   */
  function countsRow(article, bar) {
    var nodes = article.querySelectorAll('span, div[dir="auto"], div[role="button"], a');
    var found = [];

    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      if (!belongsToPost(article, el)) continue;
      if (el.children && el.children.length) continue;
      var text = (el.innerText || "").trim();
      if (!text || text.length > 12) continue;
      if (!looksLikeACount(text)) continue;
      var n = parseCount(text);
      if (n) found.push(n);
    }

    /* Two or three numbers is the footer. More than that means other counts
     * are rendered as bare text somewhere in the post — a per-reaction-type
     * breakdown, most often — and the footer is the LAST group of them,
     * because it sits at the bottom of the post. Abandoning the row entirely
     * when a fourth number appeared left comments and shares at zero on
     * exactly the posts that had the most going on.
     */
    if (found.length < 2) return [];
    if (found.length <= 3) return found;
    return found.slice(found.length - 3);
  }

  // Every bare count inside the post, in document order.
  function bareCounts(article, bar) {
    var nodes = article.querySelectorAll('span, div[dir="auto"], div[role="button"], a');
    var out = [];
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      if (!belongsToPost(article, el)) continue;
      if (el.children && el.children.length) continue;
      var text = (el.innerText || "").trim();
      if (!text || text.length > 12) continue;
      if (!looksLikeACount(text)) continue;
      var n = parseCount(text);
      if (n) out.push(n);
    }
    return out;
  }

  function bareCount(article, bar) {
    var nodes = article.querySelectorAll(
      'span, div[dir="auto"], span[dir="auto"], div[role="button"]');
    var best = 0;

    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      if (!belongsToPost(article, el)) continue;
      if (el.children && el.children.length) continue;   // a leaf, not a box

      var text = (el.innerText || "").trim();
      if (!text || text.length > 12) continue;
      if (!looksLikeACount(text)) continue;

      // The reaction total is the largest bare number above the bar; comment
      // and share tallies carry their own words and are matched separately.
      var n = parseCount(text);
      if (n > best) best = n;
    }
    return best;
  }

  /* Belongs to the post itself, rather than to a reply shown under it.
   *
   * This replaces the "is it above the action bar" test for counts. A page
   * report from a real group showed the reaction summary — aria-label
   * "1 reaction; see who reacted to this" — sitting AFTER the Like button,
   * so excluding everything below the bar threw away the very number the
   * scan exists to read.
   *
   * Comments are separately identifiable by their own label, which makes
   * this both simpler and more reliable: anything not inside a comment
   * belongs to the post.
   */
  function belongsToPost(article, el) {
    return owned(article, el);
  }

  // "54 comments", "54 comments · 22 shares", "1.2K views".
  var UNIT_TALLY_RE =
    /^\s*\d[\d.,]*\s*[KMB]?\s+(?:comments?|shares?|views?|plays?|reactions?)(?:\s*[·•|,]?\s*\d[\d.,]*\s*[KMB]?\s+(?:comments?|shares?|views?|plays?|reactions?))*\s*$/i;

  function extractEngagement(article, bar) {
    var result = { likes: 0, comments: 0, shares: 0, video_plays: 0 };

    // A shared post's nested original is scoped out of every count read below
    // (via owned), so its viral tallies are not mistaken for this post's. Null
    // again before returning — nothing outside engagement should be affected.
    engagementExcludeEmbed = sharedEmbed(article);

    // Facebook splits counts across text nodes and aria-labels inconsistently
    // between layouts, and often puts the number in an aria-label while the
    // visible text shows only an icon. Searching one combined haystack of
    // every aria-label plus the visible text catches all of those variants —
    // matching only innerText is why real captures came back as zeros.
    //
    // The haystack stops at the action bar. Below it are per-comment reaction
    // counts, and reading those gave posts their top comment's numbers.
    var labels = [];
    var labelled = article.querySelectorAll("[aria-label]");
    for (var i = 0; i < labelled.length; i++) {
      var el = labelled[i];
      if (!belongsToPost(article, el)) continue;
      labels.push(el.getAttribute("aria-label"));
    }

    var visible = article.innerText || "";
    // Drop the shared embed's own text from the haystack too — a "6,858
    // reactions" rendered as visible text inside it is not this post's count.
    if (engagementExcludeEmbed) {
      var embedText = engagementExcludeEmbed.innerText || "";
      var at = embedText ? visible.indexOf(embedText) : -1;
      if (at !== -1) visible = visible.slice(0, at) + visible.slice(at + embedText.length);
    }
    if (bar) {
      // Trim visible text at the action bar too, using the bar's own label as
      // the split point.
      var barText = (bar.textContent || "").trim();
      if (barText) {
        var cut = visible.indexOf(barText);
        if (cut > 0) visible = visible.slice(0, cut);
      }
    }
    var haystack = labels.join("\n") + "\n" + visible;

    /* The LARGEST match, not the first.
     *
     * Facebook renders the per-reaction-type counts alongside the total —
     * so many Likes, so many Loves — and taking whichever matched first
     * picked up one of the parts. A post with 265 reactions was recorded as
     * 142, which is a plausible-looking number and therefore worse than an
     * obvious failure. The total can never be smaller than one of its parts,
     * so the largest is the right one.
     */
    function bestMatch(patterns) {
      var best = 0;
      for (var p = 0; p < patterns.length; p++) {
        var re = new RegExp(patterns[p].source, "gi");
        var m;
        while ((m = re.exec(haystack)) !== null) {
          var n = parseCount(m[1]);
          if (n > best) best = n;
          if (m.index === re.lastIndex) re.lastIndex++;   // zero-length guard
        }
      }
      return best;
    }

    /* A tally and its number must sit on the SAME line — [^\S\r\n], never \s.
     *
     * The haystack is every aria-label joined with newlines, and \s matches a
     * newline. So "shares?:?\s*(\d…)" could begin on the Share BUTTON's own
     * label — which is the bare word "Share" — step over the join, and capture
     * the first number of whatever label happened to come next. A photo post
     * with 2,000 reactions and 39 comments was stored with 1,000,000 shares,
     * lifted straight out of the view count that followed it; the giveaway was
     * shares and video_plays landing on the identical number. The Like and
     * Comment buttons carry equally bare labels and had the same hole.
     *
     * This is the [^\d\n] rule from the "See who reacted" pattern below,
     * finally applied to the other three. A tally Facebook renders across two
     * lines is not readable here, and that is the correct trade: no count
     * beats a confidently wrong one.
     */
    result.likes = bestMatch([
      /([\d][\d.,]*[^\S\r\n]*[KMB]?)[^\S\r\n]*(?:people[^\S\r\n]+)?reacted/i,
      /(?:Like|reaction)s?:?[^\S\r\n]*([\d][\d.,]*[^\S\r\n]*[KMB]?)/i,
      /([\d][\d.,]*[^\S\r\n]*[KMB]?)[^\S\r\n]+reactions?/i,
      // [^\d\n] not [^\d]: the labels are joined with newlines into one
      // haystack, and [^\d]* would skip across that boundary — "…see who
      // reacted to this\n9,809 views" then read the VIEW count as the reaction
      // total. Confining the gap to a single line keeps it to this label.
      /See who reacted[^\d\n]*([\d][\d.,]*[^\S\r\n]*[KMB]?)/i,
      /([\d][\d.,]*[^\S\r\n]*[KMB]?)[^\S\r\n]+likes?\b/i
    ]);

    result.comments = bestMatch([
      /([\d][\d.,]*[^\S\r\n]*[KMB]?)[^\S\r\n]+comments?/i,
      /comments?:?[^\S\r\n]*([\d][\d.,]*[^\S\r\n]*[KMB]?)/i
    ]);

    result.shares = bestMatch([
      /([\d][\d.,]*[^\S\r\n]*[KMB]?)[^\S\r\n]+shares?/i,
      /shares?:?[^\S\r\n]*([\d][\d.,]*[^\S\r\n]*[KMB]?)/i
    ]);

    /* The counts row: bare numbers beside icons.
     *
     * A screenshot of a real group settled this. The footer reads
     * "👍 84   💬 169   ↗ 8" — three numbers with NO words anywhere near
     * them. Every pattern above needs a unit ("169 comments"), and the text
     * rule requires the node to be a chain of number-and-unit, so comments
     * and shares could never match and sat at zero on every post while
     * reactions came through from their own aria-label.
     *
     * Read positionally, because position is the only signal Facebook gives:
     * reactions, then comments, then shares, in that order — which is how
     * they are rendered and how a person reads them.
     */
    var row = countsRow(article, bar);
    if (row.length) {
      if (!result.likes && row.length >= 1) result.likes = row[0];
      if (!result.comments && row.length >= 2) result.comments = row[1];
      if (!result.shares && row.length >= 3) result.shares = row[2];
    }

    /* The reaction TOTAL, not one of its parts.
     *
     * A post with 2.5K reactions, 82 comments and 183 shares was recorded
     * with the comments and shares right and the reactions at 1.7K —
     * plainly one reaction type rather than the total, since Facebook shows
     * the per-type counts alongside it.
     *
     * Every bare count in the post is considered, minus the two that have
     * already been identified as the comment and share tallies, and the
     * largest of what remains wins. Removing them first is what makes this
     * safe: in the screenshot that settled the counts row, comments (169)
     * were larger than reactions (84), so an unfiltered maximum would have
     * reported the comment count as reactions.
     */
    /* Views and plays are read BEFORE the reaction total, so the total can
     * exclude them. On a video or reel the view count is the largest number on
     * the post by a wide margin — larger than the real reactions — so without
     * this it won the "largest bare count" contest below and overrode a
     * correctly-read total. A reel with three likes and 9,809 views was stored
     * as 9,809 reactions, which then scored it as a huge false outlier.
     */
    result.video_plays = bestMatch([
      /([\d][\d.,]*[^\S\r\n]*[KMB]?)[^\S\r\n]+(?:views|plays)/i
    ]);

    /* A bare number may only correct the reaction total UP to a plausible
     * multiple of what Facebook labelled in words.
     *
     * The bare-count pass exists for one case: Facebook shows the per-reaction
     * PARTS ("1.7K Likes") and matching read a part instead of the 2.5K total,
     * which is a bare number nearby. But a real total is at most the sum of its
     * parts — it is never HUNDREDS of times a value Facebook explicitly wrote
     * as "33 reactions". Without this cap any large unrelated number on the
     * post — a group's member count, a nested post's tally, a photo count —
     * won the "largest bare count" contest and was stored as the reactions. A
     * post with 33 reactions came back as 9,931. The cap keeps the total-recovery
     * (2.5K is well within 4x of a 1.7K part) and rejects the garbage (9,931 is
     * 300x of 33). When nothing was labelled at all (wordedLikes 0) there is no
     * trustworthy anchor, so the largest bare count is still the last resort.
     */
    var wordedLikes = result.likes;
    var reactionCandidates = bareCounts(article, bar).filter(function (n) {
      return n !== result.comments && n !== result.shares && n !== result.video_plays;
    });
    for (var r = 0; r < reactionCandidates.length; r++) {
      var cand = reactionCandidates[r];
      if (cand <= result.likes) continue;
      if (wordedLikes > 0 && cand > wordedLikes * 4) continue;   // implausible: not a reaction total
      result.likes = cand;
    }

    // Last resort for reactions: a bare number sitting alone on its own line
    // just above the Like/Comment/Share row.
    if (!result.likes) {
      var loose = (article.innerText || "").match(/(?:^|\n)\s*([\d][\d.,]*\s*[KMB]?)\s*\n(?=[\s\S]{0,80}(?:Like|Comment|Share))/i);
      if (loose) result.likes = parseCount(loose[1]);
    }

    engagementExcludeEmbed = null;   // scoped to this read only
    return result;
  }

  /* Visual content — restored after the V1.7 revert dropped it.
   *
   * What a post looked like is half of why it worked, and the dashboard has
   * rendered thumbnails all along while the extension stopped sending any.
   * Purely additive: this only fills extra fields on the payload and cannot
   * affect whether a post is captured.
   */
/* Words rendered into the graphic rather than typed.
   *
   * Facebook runs OCR for screen readers and publishes it in the image's
   * alt: "May be an image of text that says 'SALE ENDS FRIDAY'". A quote
   * card carries its whole message there, and discarding it meant capturing
   * the post as a caption-less shell.
   */
  var ALT_PREAMBLE_RE = /^(may be an image of|may be a graphic of|may be an? |image may contain:?|no photo description available)/i;

  function textFromAlt(alt) {
    var raw = String(alt || "").trim();
    if (!raw) return "";
    if (/^no photo description available/i.test(raw)) return "";
    if (/profile picture|avatar/i.test(raw)) return "";

    // "...and text that says 'WORDS'" — everything before the lead-in is
    // scene description, everything after is the transcription.
    var says = raw.match(/text that says[:\s]*([\s\S]+)/i);
    if (says) {
      var transcribed = says[1].trim().replace(/^["'‘’“”]+|["'‘’“”.]+$/g, "").trim();
      return transcribed.length >= 12 ? cut(transcribed, 5000) : "";
    }

    var quoted = raw.match(/["'‘’“”]([^"'‘’“”]{4,})["'‘’“”]/g);
    if (quoted && quoted.length) {
      var joined = quoted.map(function (chunk) {
        return chunk.replace(/^["'‘’“”]|["'‘’“”]$/g, "").trim();
      }).join(" ");
      if (joined.length >= 12) return cut(joined, 5000);
    }

    // What remains is either a generated scene description or one a person
    // wrote. Length is the only signal separating them.
    if (ALT_PREAMBLE_RE.test(raw)) return "";
    return raw.length >= 40 ? cut(raw, 5000) : "";
  }

  /* What the graphic DEPICTS, as opposed to what is written on it.
   *
   * Facebook generates a scene description for screen readers — "May be an
   * image of 2 people, ocean and text" — and textFromAlt deliberately throws
   * it away, correctly: it feeds the post BODY, and a machine's description of
   * a photo is not something the author wrote. Putting it there would invent a
   * caption for a post that has none.
   *
   * But remixing a photo post with no words was being done blind, off a body
   * that was empty or a single name, so the model had nothing to work from and
   * filled the gap itself. This is the cheapest possible fix for that: the
   * description already exists in the DOM, costs no API call to obtain, and
   * says roughly what the picture is about.
   *
   * Kept strictly separate from image_text and never allowed to become the
   * body. It is labelled as a machine description everywhere it is used, so
   * nothing downstream can mistake it for the author's own words.
   */
  function sceneFromAlt(alt) {
    var raw = String(alt || "").trim();
    if (!raw) return "";
    if (/^no photo description available/i.test(raw)) return "";
    if (/profile picture|avatar/i.test(raw)) return "";

    // Only Facebook's own generated form is a scene description. Alt text a
    // person wrote is not one, and is left to textFromAlt.
    if (!ALT_PREAMBLE_RE.test(raw)) return "";

    var scene = raw.replace(ALT_PREAMBLE_RE, "").trim();
    // "2 people, ocean and text that says 'SALE'" — the transcription is
    // textFromAlt's job, so the description stops where it begins.
    scene = scene.replace(/\s*(?:,|and)?\s*text that says[:\s][\s\S]*$/i, "").trim();
    // A trailing ", and text" with nothing transcribed is a dangling fragment.
    scene = scene.replace(/[\s,]*(?:and\s+)?text$/i, "").trim();
    scene = scene.replace(/^[\s,]+|[\s,.]+$/g, "").trim();

    return scene.length >= 3 ? cut(scene, 500) : "";
  }

  /* Is this transcription a screenshot of ANOTHER post, not a caption?
   *
   * textFromAlt reads Facebook's OCR of an image so a meme or quote card keeps
   * its words. But when someone posts a screenshot of someone else's post, that
   * OCR carries the other post's chrome — a reaction or comment tally, or the
   * Like/Comment/Share bar. Reading it as the caption made a plain re-share look
   * like the author had written "... 50K reactions ...". A meme does not contain
   * a reaction count or the whole action bar, so those two signals are safe to
   * treat as "this is a picture of a post" and drop. The post is still captured,
   * with no caption — the honest state for a wordless re-share.
   */
  function looksLikePostChrome(text) {
    var t = String(text || "");
    if (/\b\d[\d.,]*\s*[KMB]?\s+(?:reactions?|likes?|comments?|shares?)\b/i.test(t)) return true;
    if (/\blike\b[\s\S]{0,20}\bcomment\b[\s\S]{0,20}\bshare\b/i.test(t)) return true;
    return false;
  }

  /* -------------------------------------------------------------- media -- */

  var MIN_MEDIA_PX = 130;

  function extractMedia(article, bar) {
    var images = article.querySelectorAll("img");
    var found = [];

    for (var i = 0; i < images.length; i++) {
      var img = images[i];
      if (isBelowBar(img, bar)) continue;
      if (!owned(article, img)) continue;

      var src = img.currentSrc || img.src || "";
      if (!src || src.indexOf("data:") === 0) continue;
      if (!/scontent|fbcdn/i.test(src)) continue;

      // Avatars come from the same CDN; size is what separates them.
      var width = img.naturalWidth || img.width || 0;
      var height = img.naturalHeight || img.height || 0;
      if (width && width < MIN_MEDIA_PX) continue;
      if (height && height < MIN_MEDIA_PX) continue;

      var alt = img.getAttribute("alt") || "";
      if (/profile picture|avatar/i.test(alt)) continue;

      found.push({ src: src, alt: alt, area: (width || 0) * (height || 0) });
    }

    // Largest first: on an album the biggest render is the one on display.
    found.sort(function (a, b) { return b.area - a.area; });

    var video = article.querySelector("video");
    var hasVideo = !!(video && !isBelowBar(video, bar)) ||
                   !!article.querySelector('a[href*="/reel/"], a[href*="/videos/"]');

    /* A video's thumbnail, which is not an <img> and so was never collected.
     *
     * The sweep above reads img elements. A video or a reel puts its still
     * frame in the poster ATTRIBUTE of the <video> element, so every one of
     * them arrived with no picture at all — and a video post with no
     * thumbnail is close to unreadable on a card, since the caption is often
     * the only other thing it has.
     *
     * A fallback rather than a candidate: a real img in the post is a better
     * thumbnail than the poster when both exist, because Facebook sometimes
     * posters a video with a black first frame. This only fills the gap.
     */
    if (!found.length) {
      var posters = article.querySelectorAll("video[poster]");
      for (var v = 0; v < posters.length; v++) {
        if (isBelowBar(posters[v], bar)) continue;
        if (!owned(article, posters[v])) continue;
        var poster = posters[v].getAttribute("poster") || "";
        // Same origin test the images get: anything not from Facebook's CDN
        // is a player skin or a placeholder, not the post's own frame.
        if (!poster || !/scontent|fbcdn/i.test(poster)) continue;
        found.push({ src: poster, alt: "", area: 0 });
        break;
      }
    }

    // Any image's alt may carry the transcription, not only the largest. But
    // OCR that reads like a post's own chrome is a screenshot of someone else's
    // post, not this author's caption, so it is skipped.
    var altText = "";
    for (var k = 0; k < found.length && !altText; k++) {
      var transcribed = textFromAlt(found[k].alt);
      if (transcribed && !looksLikePostChrome(transcribed)) altText = transcribed;
    }

    // The scene description is read from the largest image only. On an album
    // the biggest render is the one on display, and concatenating a
    // description of every thumbnail would describe a collage nobody saw.
    var scene = found.length ? sceneFromAlt(found[0].alt) : "";

    return {
      image_url: found.length ? found[0].src : null,
      image_count: found.length,
      has_video: hasVideo,
      image_text: altText,
      image_desc: scene
    };
  }

  function extractPostType(article) {
    if (article.querySelector('a[href*="/reel/"]')) return "reel";
    if (article.querySelector("video")) return "video";

    var images = article.querySelectorAll('img[src*="scontent"], img[src*="fbcdn"]');
    if (images.length > 4) return "album";
    if (images.length > 1) return "photo";
    if (article.querySelector('a[href*="l.facebook.com/l.php"]')) return "link";
    return "text";
  }

  var MS_PER = { m: 6e4, h: 36e5, d: 864e5, w: 6048e5, y: 31536e6 };

  var MONTHS = ["january", "february", "march", "april", "may", "june", "july",
                "august", "september", "october", "november", "december"];

  /* Stored in UTC, because that is what reads it.
   *
   * outliers._hours_since parses the stored value and stamps it as UTC, so
   * writing local time here would shift every post by the reader's offset —
   * a browser four hours behind would record everything four hours early and
   * nothing would look wrong until the ages were compared with Facebook.
   * A named date like "August 3 at 10:14 AM" is a local wall clock reading,
   * and toISOString converts it properly because it was built as local.
   */
  function isoOf(date) {
    if (!date || isNaN(date.getTime())) return null;
    return date.toISOString().slice(0, 19);
  }

  /* When Facebook says a post was written.
   *
   * The old version understood "2h" and nothing else, so every other form
   * Facebook uses — and it uses several — fell through to a fallback that
   * stamped the current time. That is why a scan produced a page of posts all
   * claiming the same age: they were not carrying their own timestamps, they
   * were carrying the moment they were captured.
   *
   * These are the shapes it actually renders, in the compact header and in
   * the aria-label and title attributes behind it.
   */
  function parseRelativeTime(label) {
    var text = String(label || "").trim();
    if (!text) return null;

    if (/^(just now|now)\b/i.test(text)) return isoOf(new Date());

    // "2h", "45m", "3d", "1w", "2y" — the compact header form.
    var compact = text.match(/^(\d+)\s*(m|h|d|w|y)\b/i);
    if (compact) {
      return isoOf(new Date(Date.now() -
        parseInt(compact[1], 10) * MS_PER[compact[2].toLowerCase()]));
    }

    /* "2 hours ago", "15 minutes ago", "3 days ago".
     *
     * The old pattern required a word boundary right after the unit letter,
     * so every spelled-out unit failed on its own second character — "hours"
     * is h followed by o, not a boundary. This matches the word instead. */
    var spelled = text.match(
      /(\d+)\s*(minute|min|hour|hr|day|week|month|year)s?\s*ago/i);
    if (spelled) {
      var word = spelled[2].toLowerCase();
      var unit = { minute: "m", min: "m", hour: "h", hr: "h", day: "d",
                   week: "w", year: "y" }[word];
      var ms = unit ? MS_PER[unit] : 2592e6;          // month
      return isoOf(new Date(Date.now() - parseInt(spelled[1], 10) * ms));
    }

    if (/^an?\s+(minute|hour|day|week|month|year)\s+ago/i.test(text)) {
      var one = text.match(/^an?\s+(minute|hour|day|week|month|year)/i)[1].toLowerCase();
      var oneMs = { minute: 6e4, hour: 36e5, day: 864e5,
                    week: 6048e5, month: 2592e6, year: 31536e6 }[one];
      return isoOf(new Date(Date.now() - oneMs));
    }

    // "Yesterday at 7:30 PM"
    if (/^yesterday\b/i.test(text)) {
      var y = new Date(Date.now() - 864e5);
      applyClock(y, text);
      return isoOf(y);
    }
    if (/^today\b/i.test(text)) {
      var t = new Date();
      applyClock(t, text);
      return isoOf(t);
    }

    /* "August 3 at 10:14 AM", "3 August 2025", "August 3, 2025".
     *
     * A month with no year means this year — unless that would put the post
     * in the future, which means it was last year. */
    var named = text.match(
      /(?:(\d{1,2})\s+)?([A-Za-z]{3,9})\s+(?:(\d{1,2})\b)?[,]?\s*(\d{4})?/);
    if (named) {
      var monthIndex = -1;
      var name = (named[2] || "").toLowerCase();
      for (var m = 0; m < MONTHS.length; m++) {
        if (MONTHS[m].indexOf(name) === 0 && name.length >= 3) { monthIndex = m; break; }
      }
      var day = parseInt(named[1] || named[3], 10);
      if (monthIndex >= 0 && day >= 1 && day <= 31) {
        var now = new Date();
        var year = named[4] ? parseInt(named[4], 10) : now.getFullYear();
        var when = new Date(year, monthIndex, day, 12, 0, 0);
        if (!named[4] && when.getTime() > now.getTime() + 864e5) {
          when.setFullYear(year - 1);
        }
        applyClock(when, text);
        return isoOf(when);
      }
    }

    return null;                 // unreadable — say so rather than invent one
  }

  // "... at 10:14 AM" — applied when the text carries a clock time.
  function applyClock(date, text) {
    var clock = text.match(/(\d{1,2}):(\d{2})\s*(AM|PM)?/i);
    if (!clock) return;
    var hour = parseInt(clock[1], 10);
    var meridiem = (clock[3] || "").toUpperCase();
    if (meridiem === "PM" && hour < 12) hour += 12;
    if (meridiem === "AM" && hour === 12) hour = 0;
    date.setHours(hour, parseInt(clock[2], 10), 0, 0);
  }

  /* The post's own timestamp, or nothing.
   *
   * Nothing is a real answer. This used to fall through to the current time,
   * so a post whose date could not be read was recorded as having been
   * written at the moment of capture — which is how a whole scan came back
   * claiming every post was fifteen hours old. A missing time is shown as
   * missing; an invented one is a number the user cannot tell from a fact.
   */
  function extractTimestamp(article) {
    var abbr = article.querySelector("abbr[data-utime]");
    if (abbr && abbr.getAttribute("data-utime")) {
      return isoOf(new Date(parseInt(abbr.getAttribute("data-utime"), 10) * 1000));
    }

    var bar = findActionBar(article);
    var candidates = article.querySelectorAll(
      'a[href*="/posts/"], a[href*="/permalink/"], a[href*="story_fbid"], ' +
      'a[aria-label], abbr[title], span[title], a[title]'
    );

    for (var i = 0; i < candidates.length; i++) {
      var el = candidates[i];
      // Comments carry their own times, below the action bar. Reading one of
      // those would date the post by whenever somebody last replied to it.
      if (isBelowBar(el, bar)) continue;

      var texts = [el.getAttribute("aria-label"), el.getAttribute("title"),
                   el.textContent];
      for (var t = 0; t < texts.length; t++) {
        var parsed = parseRelativeTime((texts[t] || "").trim());
        if (parsed) return parsed;
      }
    }
    return null;
  }

  /* ------------------------------------------------------ scan */

  /* Chat bubbles carry role="article" too, so an open Messenger conversation
   * was captured as posts. Only the two containers that are unambiguously
   * not a feed are excluded — anything broader is a guess about Facebook's
   * layout, and guesses like that are what stopped this capturing at all.
   */
  /* Not the feed: an open chat, a dialog, and the right-hand column.
   *
   * A screenshot of a real group showed "Recent media" in the sidebar with
   * four images in it — captured as posts, because they are images with
   * links inside a container that looked plausible. The sidebar is the
   * page's complementary region, so naming it is enough.
   */
  var NOT_FEED = '[aria-label*="Messenger" i], [role="dialog"], ' +
                 '[role="complementary"], [role="banner"], [role="navigation"]';

  // A reply, by Facebook's own label. This is the only completely reliable
  // signal on the page: comments carry aria-label="Comment by <name> <when>".
  function isCommentArticle(el) {
    return /^(comment|reply) by/i.test(el.getAttribute("aria-label") || "");
  }

  var SHARE_SELECTOR =
    '[aria-label="Share"], [aria-label^="Send this to friends" i], ' +
    '[aria-label^="Send this to friends or post it" i]';

  /* Find the posts.
   *
   * A page report from a real group settled this: on that layout every
   * div[role="article"] on the page was a COMMENT — five of them, all
   * labelled "Comment by …" — and the posts carried no role at all. Hunting
   * posts with role="article" was hunting them with a selector that only
   * ever matches replies, which is why nothing was captured.
   *
   * So posts are found by the one control only a post has: Share. A comment
   * offers Reply and never Share. From each Share control, walk up until the
   * ancestor would contain a SECOND Share — at that point it wraps more than
   * one post — and take the largest container holding exactly one. That
   * depends on no class name and no role, only on what a post is.
   */
  /* Find the posts.
   *
   * Settled by page reports from two real groups rather than by guesswork:
   *
   *   - On one, EVERY div[role="article"] was a comment and the posts had no
   *     role at all.
   *   - On the other there were four articles: two comments and two empty
   *     "Loading..." skeletons Facebook renders while fetching. The old code
   *     took those two skeletons as posts, and because it found "some", it
   *     returned early and never tried anything else. Four articles on the
   *     page, none of them a post, and nothing captured.
   *
   * So: gather candidates from every strategy, then keep only the ones that
   * actually contain a post. aria-posinset comes first because it is
   * Facebook's own marker for a feed item — the second report showed five of
   * them on a page whose role="article" nodes were all comments or
   * placeholders.
   */
  /* Find the posts.
   *
   * Settled by page reports from three real groups.
   *
   * The last one had 27 div[role="article"] on a group page: 7 comments and a
   * pile of MESSENGER chat bubbles from an open conversation. Pooling every
   * strategy's candidates meant those bubbles were captured as posts, which
   * is why counts made no sense — a chat message has no comments and no
   * shares. The same page had aria-posinset exactly 7 times and exactly 7
   * links to /posts/: seven real posts, marked by Facebook itself.
   *
   * So the strategies are tried IN ORDER and the first one that yields real
   * posts wins, rather than everything being merged. aria-posinset first,
   * because it is Facebook's own marker for a feed item.
   */
  function feedArticles() {
    var strategies = [
      function () { return document.querySelectorAll("[aria-posinset]"); },
      function () { return nonCommentArticles(); },
      function () {
        return containersAround('a[href*="/posts/"], a[href*="/permalink/"], a[href*="story_fbid"]');
      },
      function () { return containersAround(SHARE_SELECTOR); },
      function () { return containersAroundShareText(); }
    ];

    for (var s = 0; s < strategies.length; s++) {
      var found = [];
      try {
        push(found, strategies[s]());
      } catch (err) {
        continue;                       // a strategy that throws is skipped
      }
      var kept = keepRealPosts(found);
      if (kept.length) return kept;
    }
    return [];
  }

  function keepRealPosts(found) {
    var out = [];
    // When Facebook marks the feed, nothing outside it is a post — a stronger
    // guarantee than any list of things to exclude. But a profile or Page
    // timeline renders MORE THAN ONE [role="feed"] region (an intro/reels strip
    // as well as the timeline), so a post must sit inside SOME feed, not inside
    // the FIRST one. Pinning querySelector to the first feed dropped every
    // timeline post on those pages and captured nothing from them.
    var hasFeed = !!document.querySelector('[role="feed"]');

    for (var i = 0; i < found.length; i++) {
      var el = found[i];
      try {
        // Already passed every check below on an earlier pass, and will not
        // be read again: only whether it still sits inside another candidate
        // can have changed.
        if (isSettled(el)) {
          if (!containedInAnother(el, found)) out.push(el);
          continue;
        }
        if (hasFeed && !el.closest('[role="feed"]')) continue;
        if (el.closest(NOT_FEED)) continue;
        if (isChatBubble(el)) continue;
        if (isCommentArticle(el)) continue;
        if (isLoadingShell(el)) continue;
        if (!looksLikeAPost(el)) continue;
        if (containedInAnother(el, found)) continue;
        out.push(el);
      } catch (err) {
        if (!STATS.lastError) {
          STATS.lastError = "post discovery failed: " +
            (err && err.message ? err.message : String(err)).slice(0, 60);
        }
      }
    }
    return out;
  }

  /* An open Messenger conversation.
   *
   * Chat bubbles carry role="article" like everything else, and the chat
   * panel does not always sit inside a container the NOT_FEED selector
   * catches. Facebook does label the bubbles themselves though — "Message
   * sent…", "Message actions" — and nothing in a feed post says that.
   */
  function isChatBubble(el) {
    var own = el.getAttribute("aria-label") || "";
    if (/message (sent|actions)/i.test(own)) return true;
    var labels = el.querySelectorAll("[aria-label]");
    for (var i = 0; i < labels.length && i < 30; i++) {
      if (/message (sent|actions)/i.test(labels[i].getAttribute("aria-label") || "")) {
        return true;
      }
    }
    return false;
  }

  function push(list, nodes) {
    var have = new Set(list);
    for (var i = 0; i < nodes.length; i++) {
      if (!have.has(nodes[i])) { have.add(nodes[i]); list.push(nodes[i]); }
    }
  }

  function nonCommentArticles() {
    var all = document.querySelectorAll('div[role="article"]');
    var out = [];
    for (var i = 0; i < all.length; i++) {
      if (!isCommentArticle(all[i])) out.push(all[i]);
    }
    return out;
  }

  /* A placeholder Facebook renders while a post is still loading: no text,
   * and its only accessible name is "Loading...". Treating one as a post
   * meant reporting a candidate that could never yield anything, and — worse
   * — satisfying the "we found posts" test so nothing else was tried.
   */
  function isLoadingShell(el) {
    var labels = el.querySelectorAll("[aria-label]");
    var i, label;

    // Facebook names the placeholder outright.
    for (i = 0; i < labels.length; i++) {
      label = labels[i].getAttribute("aria-label") || "";
      if (/^loading/i.test(label)) return true;
    }

    // Otherwise it is only a shell if there is nothing in it worth having.
    // A photo post has no caption and a caption-less post still carries its
    // counts, so text length alone would discard real posts — which it did.
    if ((el.innerText || "").trim().length >= 40) return false;
    if (el.querySelector("img")) return false;
    for (i = 0; i < labels.length; i++) {
      if (/\d/.test(labels[i].getAttribute("aria-label") || "")) return false;
    }
    return true;
  }

  /* Does this container actually hold a post?
   *
   * aria-posinset is Facebook's marker for an item in a list — and the feed
   * is not the only list on the page. Sidebar suggestions, navigation and
   * comment lists carry it too, so taking every one of them made the capture
   * count climb steadily while the page sat still, filling the dashboard
   * with things that were never posts.
   *
   * A post has an author, something to read or look at, and a control or
   * count of its own. Requiring all three costs nothing real: anything
   * missing them was not going to produce a usable row anyway.
   */
  /* Has the walk-up gone too far?
   *
   * The only stop condition used to be "a second anchor of the same kind".
   * When just one post's permalink was on screen, nothing stopped the climb
   * and it took a container holding a slab of the feed — which is why the
   * same picture appeared on post after post, and why the comment and share
   * counts were wrong: one "post" was reading its neighbours' numbers and
   * their media.
   *
   * A feed unit has ONE action bar and ONE reaction summary. More than one of
   * either means the container has swallowed the post below it.
   */
  function holdsMoreThanOnePost(el) {
    if ((el.innerText || "").length > 6000) return true;      // a slab of feed
    return countOutsideComments(el, '[aria-label*="reaction" i]') > 1 ||
           countOutsideComments(el, '[aria-label="Like" i]') > 1 ||
           countOutsideComments(el, '[aria-label*="Send this to friends" i]') > 1 ||
           countOutsideComments(el, 'a[href*="/posts/"], a[href*="/permalink/"]') > 1;
  }

  /* Count markers that belong to the post, not to the replies shown under it.
   *
   * A preview comment carries its own reaction summary and its own Like, so
   * counting those made a perfectly-sized container look like it already held
   * two posts, and the walk stopped before it had found the post at all.
   */
  function countOutsideComments(el, selector) {
    var nodes = el.querySelectorAll(selector);
    var n = 0;
    for (var i = 0; i < nodes.length; i++) {
      var owning = nodes[i].closest('div[role="article"]');
      if (owning && owning !== el && isCommentArticle(owning)) continue;
      n++;
    }
    return n;
  }

  function looksLikeAPost(el) {
    var hasAuthor = !!el.querySelector('a[role="link"], h2 a, h3 a, h4 a, strong');
    if (!hasAuthor) return false;

    // Substance is text, media, OR a real engagement count. A photo post has
    // no caption and a caption-less post may have neither text nor image,
    // yet still be the best-performing thing in the group.
    var hasSubstance = (el.innerText || "").trim().length >= 40 ||
                       !!el.querySelector("img") ||
                       !!el.querySelector('[aria-label*="reaction" i]');
    if (!hasSubstance) return false;

    // Something that only a post or its engagement would carry.
    if (el.querySelector('[aria-label*="reaction" i], [aria-label*="Like" i], ' +
                         '[aria-label*="Send this to friends" i], ' +
                         'a[href*="/posts/"], a[href*="/permalink/"], ' +
                         'a[href*="story_fbid"]')) {
      return true;
    }
    // Or Share as bare text, which is how one real layout renders it.
    var leaves = el.querySelectorAll("div, span");
    for (var i = 0; i < leaves.length; i++) {
      if (leaves[i].children && leaves[i].children.length) continue;
      if (/^share$/i.test((leaves[i].innerText || "").trim())) return true;
    }
    return false;
  }

  /* Finished with, one way or the other.
   *
   * A post read in full (complete) and a card given up on (see giveUp) are
   * never read again, so nothing about them needs re-checking on later
   * passes either: not its text, not whether it is a loading shell, not
   * whether it looks like a post. Re-checking them cost an innerText, and so
   * a forced layout of the whole page, per post per pass.
   */
  function isSettled(el) {
    if (!el || el.isConnected === false) return false;
    var cap = el.__tallgrassCaptured;
    return !!((cap && cap.complete) || el.__tallgrassDead);
  }

  /* Same answer as asking every candidate whether it contains this one, but
   * found by walking up from el instead. Asking all of them made each sweep
   * n x n: at 500 posts that is 250,000 contains() calls, every sweep.
   */
  function containedInAnother(el, all) {
    var set = all.__tallgrassSet;
    if (!set) {
      set = new Set();
      for (var i = 0; i < all.length; i++) set.add(all[i]);
      all.__tallgrassSet = set;
    }
    for (var node = el.parentElement; node; node = node.parentElement) {
      if (set.has(node)) return true;
    }
    return false;
  }

  /* Does node hold more than one of list, which is in document order and
   * contains list[i]? Everything inside a node is one unbroken run of the
   * document, so a second one is in there only if a neighbour of list[i] is.
   * Same answer as node.querySelectorAll(selector).length > 1, which walked
   * the whole feed once per post and made every sweep n x n.
   */
  function holdsAnotherOf(node, list, i) {
    var before = i - 1;
    if (before >= 0 && list[before] === node) before--;   // node is not inside itself
    if (before >= 0 && node.contains(list[before])) return true;
    return i + 1 < list.length && node.contains(list[i + 1]);
  }

  function containersAround(selector) {
    var anchors = document.querySelectorAll(selector);
    var out = [];
    var taken = new Set();
    for (var i = 0; i < anchors.length; i++) {
      var anchor = anchors[i];
      if (anchor.closest(NOT_FEED)) continue;
      var owning = anchor.closest('div[role="article"]');
      if (owning && isCommentArticle(owning)) continue;   // a reply's link

      // The container this link led to last time, if that post is settled:
      // the walk below would only find it again, at the cost of an innerText
      // and four subtree searches per step.
      var memo = anchor.__tallgrassBest;
      if (isSettled(memo) && memo.contains(anchor)) {
        if (!taken.has(memo)) { taken.add(memo); out.push(memo); }
        continue;
      }

      var node = anchor.parentElement;
      var best = null;
      for (var hop = 0; hop < 18 && node && node !== document.body; hop++) {
        if (holdsAnotherOf(node, anchors, i)) break;
        if (holdsMoreThanOnePost(node)) break;
        best = node;
        node = node.parentElement;
      }
      if (best) anchor.__tallgrassBest = best;
      if (best && !taken.has(best) && (best.innerText || "").length > 40) {
        taken.add(best);
        out.push(best);
      }
    }
    return out;
  }

  // Last resort: Share rendered as plain text with no label at all, which is
  // what the page report actually showed.
  function containersAroundShareText() {
    var candidates = document.querySelectorAll("div, span");
    // Every bare Share on the page, in document order, including the ones
    // outside the feed: the walk below counted those too, by re-reading the
    // innerText of every leaf under every ancestor, which was n x n.
    var allShares = [];
    var shares = [];
    var at = [];
    for (var i = 0; i < candidates.length; i++) {
      var el = candidates[i];
      if (el.children && el.children.length) continue;
      if (!/^share$/i.test((el.innerText || "").trim())) continue;
      allShares.push(el);
      if (el.closest(NOT_FEED)) continue;
      shares.push(el);
      at.push(allShares.length - 1);
    }

    var out = [];
    var taken = new Set();
    for (var s = 0; s < shares.length; s++) {
      var memo = shares[s].__tallgrassBest;
      if (isSettled(memo) && memo.contains(shares[s])) {
        if (!taken.has(memo)) { taken.add(memo); out.push(memo); }
        continue;
      }
      var node = shares[s].parentElement;
      var best = null;
      for (var hop = 0; hop < 18 && node && node !== document.body; hop++) {
        if (holdsAnotherOf(node, allShares, at[s])) break;
        if (holdsMoreThanOnePost(node)) break;
        best = node;
        node = node.parentElement;
      }
      if (best) shares[s].__tallgrassBest = best;
      if (best && !taken.has(best) && (best.innerText || "").length > 40) {
        taken.add(best);
        out.push(best);
      }
    }
    return out;
  }

  /* Look, but do not capture.
   *
   * Keeps the panel honest before a scan starts — the group name, and how
   * many posts are on screen — without putting a single row in the
   * dashboard. Resets the counters when the group changes, which scanPosts
   * used to do as a side effect of capturing.
   */
  function countPostsOnScreen() {
    try {
      var source = detectSource();
      if (!source) return;
      if (source.fb_id !== currentSourceId) resetForSource(source);
      STATS.articles = document.querySelectorAll('div[role="article"]').length;
      STATS.candidates = feedArticles().length;
    } catch (err) {
      // Looking must never be able to break the panel.
    }
  }

  /* Cards that will never be captured stop being read.
   *
   * An ad, a card with no readable origin or id, a second copy of a post
   * already captured, a card with nothing in it: each was skipped, and then
   * fully re-read on the next pass, and the next, for the rest of the scan.
   * A profile is full of them. A card is given a few reads and some seconds
   * first, because Facebook fills posts in late and a slow one must still be
   * caught, and a card already captured once is never given up on: that one
   * is waiting on its numbers.
   */
  var GIVE_UP_READS = 5;
  var GIVE_UP_MS = 9000;

  function giveUp(article) {
    if (article.__tallgrassCaptured) return;
    var tries = article.__tallgrassTries;
    if (!tries) tries = article.__tallgrassTries = { reads: 0, since: Date.now() };
    tries.reads++;
    if (tries.reads >= GIVE_UP_READS && Date.now() - tries.since >= GIVE_UP_MS) {
      article.__tallgrassDead = true;
    }
  }

  /* How long a pass takes, for the panel log.
   *
   * Written to the log every PASS_LOG_MS at most, never per pass: the log is
   * drawn inside the panel, which the mutation observer ignores, so this
   * cannot start the redraw-rescan loop again, and it does not flood the log.
   */
  var PASS_LOG_MS = 30 * 1000;
  var PASS = { n: 0, total: 0, max: 0, last: 0, loggedAt: 0 };

  function notePass(ms, onPage) {
    PASS.n++;
    PASS.total += ms;
    PASS.last = ms;
    if (ms > PASS.max) PASS.max = ms;
    if (!autoScrolling) return;
    var now = Date.now();
    if (!PASS.loggedAt) { PASS.loggedAt = now; return; }
    if (now - PASS.loggedAt < PASS_LOG_MS) return;
    PASS.loggedAt = now;
    logLine("pass " + Math.round(ms) + " ms (avg " + Math.round(PASS.total / PASS.n) +
            ", max " + Math.round(PASS.max) + ") · " + onPage + " on page");
  }

  function passSummary() {
    if (!PASS.n) return "";
    return " · passes avg " + Math.round(PASS.total / PASS.n) + " ms, max " +
           Math.round(PASS.max) + " ms";
  }

  function captureArticle(article, verdict, source, mode) {
    mode = mode === "scroll" ? "scroll" : "scan";
    if (!verdict || typeof verdict !== "object") {
      verdict = { isPost: true, confident: false, why: "unclassified" };
    }
    /* One element is one post — but "captured" is not always "captured
     * completely".
     *
     * Marking the element on the first read stopped eight posts becoming
     * forty-six rows. It also froze whatever was on screen at that instant:
     * a post read while Facebook was still filling in its reaction count
     * was marked done and never looked at again, so it stayed at zero
     * forever. Scrolling past quickly made that the common case.
     *
     * So a post that was captured WITHOUT its numbers is read again on
     * later sweeps, and re-sent if the second look is better. The id no
     * longer includes the counts, so the dashboard updates that row
     * instead of adding another.
     */
    var prior = article.__tallgrassCaptured;
    if (prior && prior.complete) return false;
    if (article.__tallgrassDead) return false;


    /* Comments are counted and skipped, never captured.
     *
     * Facebook previews one or two replies under a post, chosen by "Most
     * relevant" — its own algorithm, not an engagement ranking. Ranking
     * two samples drawn from a hundred and ninety five by someone else is
     * not a ranking, so they are of no use here.
     *
     * The test is "am I SURE this is a comment", not "am I sure this is a
     * post". classify needs a score of 2 to call something a post, and an
     * article with no recognisable signals scores 0 — requiring positive
     * proof of post-ness is what once discarded everything and captured
     * nothing at all. Skipping only CONFIDENT comments (nested in another
     * article, an aria-label saying so, or a clearly negative score) keeps
     * the ambiguous ones, which is the safe direction to be wrong in.
     */
    if (verdict.confident && !verdict.isPost) {
      STATS.commentsSkipped++;
      return false;
    }

    STATS.candidates++;

    var bar = findActionBar(article);
    var author = extractAuthor(article, bar);

    /* On the home feed each post is filed under its own origin, and posts
     * whose origin can't be read — or that are ads/suggestions — are skipped
     * rather than dumped under the feed. effectiveSource is what the post is
     * attributed to: its own origin on the feed, the page's source elsewhere.
     */
    var onFeed = !!(source && source.isFeed);
    var effectiveSource = source;
    if (onFeed) {
      if (isSponsoredOrSuggested(article)) {
        if (!article.__tallgrassSkipped) { article.__tallgrassSkipped = true; STATS.skipped++; }
        giveUp(article);
        return false;
      }
      effectiveSource = extractPostSource(article, author, bar);
      if (!effectiveSource) {
        if (!article.__tallgrassSkipped) { article.__tallgrassSkipped = true; STATS.skipped++; }
        giveUp(article);
        return false;
      }
    }

    var body = extractBody(article, author.name, bar);
    var permalink = extractPermalink(article);

    /* Everything is read BEFORE the keep-or-skip decision, because all of
     * it is part of that decision.
     *
     * Requiring a caption first threw away entire categories of real post:
     * photo posts with no words typed, and memes whose words are rendered
     * into the graphic — often a group's best performers, so it did not
     * merely lose rows, it biased the median the survivors were scored
     * against.
     */
    var engagement = extractEngagement(article, bar);
    var media = extractMedia(article, bar);

    // Whether anything was actually read, as opposed to defaulting to zero.
    // "0 reactions" claims the post got none; "not read" says nothing could
    // be found. Different facts, and the dashboard reports the difference.
    //
    // video_plays used to be in this list and must never be again. Plays are
    // not one of the three counts anything is scored on, and a video post
    // renders its plays line before its reaction bar - often instead of it.
    // So a reel with "52K plays" and no readable reactions was sent as a post
    // that HAD been read, carrying an engagement of zero. A video-first page
    // is mostly those, they dragged its median to nothing, and because they
    // claimed to have been read, the guard that withholds a verdict when too
    // little could be read stayed quiet. A page doing thousands of reactions
    // a post was reported as dead and offered up as one to leave.
    //
    // The play count is still captured and still sent. It is just not
    // evidence about reactions, comments or shares.
    var engagementRead = !!(engagement.likes || engagement.comments ||
                            engagement.shares);

    // Words rendered into the graphic rather than typed. Facebook runs OCR
    // for screen readers and publishes it in the image's alt, so a meme
    // carries its whole message there.
    var bodyFromImage = false;
    if ((!body || body.length < 12) && media.image_text) {
      body = media.image_text;
      bodyFromImage = true;
    }

    // "Text" that is only the author's name echoed out of the header is a
    // header, not a caption. Checked against the whole name and against each
    // part of it, because a block holding only the first name is not equal
    // to the name and was getting through.
    if (body && body.replace(/\s+/g, " ") === author.name) body = "";
    if (body && isBareNamePart(body, author.name)) body = "";
    // And the reader's own name, which arrives from Facebook's furniture
    // rather than from any author on the page.
    if (body && isViewerName(body)) body = "";

    var hasText = !!body && body.length >= 12;
    var hasMedia = !!(media.image_url || media.has_video);

    // A shell has none of the three.
    if (!hasText && !hasMedia && !engagementRead) {
      // Counted once per element, not once per sweep. The passive scan
      // re-reads the page every second or so, so an article skipped here
      // was re-counted every pass — the number climbed steadily while the
      // user was not even scrolling, which read as runaway activity.
      if (!article.__tallgrassSkipped) {
        article.__tallgrassSkipped = true;
        STATS.skipped++;
      }
      giveUp(article);
      return false;
    }

    /* Deliberately no counts in the id.
     *
     * They were included to tell two caption-less posts by the same author
     * apart — but Facebook fills counts in progressively, so the id changed
     * as the numbers arrived and the same post could not be recognised
     * across sweeps. The timestamp and the image do that job and hold
     * still. A stable id is what lets a post be re-sent with better numbers
     * and UPDATE its row rather than duplicate it.
     */
    var postId = extractPostId(article, permalink, body, author.name, {
      posted: extractTimestamp(article) || "",
      image: media.image_url || ""
    });
    // SEEN guards against capturing the same post twice from DIFFERENT
    // elements. A re-read of an element already captured is a deliberate
    // refresh, so it must not be blocked here.
    if (!postId) { giveUp(article); return false; }
    if (!prior && mode === "scroll" && permalink && SCROLL_PERMALINKS.has(permalink)) {
      scrollDupes++;
      giveUp(article);
      return false;
    }
    if (!prior && SEEN.has(postId)) {
      if (mode === "scroll") scrollDupes++;
      giveUp(article);
      return false;
    }

    /* The target is a target, not a suggestion.
     *
     * It was only ever checked in the auto-scroll loop, so the passive
     * sweep — which runs whether or not a scan is going — carried straight
     * past it. Setting 200 and watching it reach 700, still climbing with
     * nothing running, was this.
     */
    if (SEEN.size >= maxPosts) {
      if (autoScrolling) {
        stopAutoScroll(null, "Target reached — " + SEEN.size + " posts");
      }
      if (scrollCapturing) {
        stopScrollCapture(null, "Target reached. " + SEEN.size + " posts captured.");
      }
      return false;
    }

    /* One image cannot belong to several posts.
     *
     * When a container over-reached it took its neighbour's picture too,
     * and the same photograph appeared on post after post in the
     * dashboard. Containers are bounded properly now, but a repeat is
     * still evidence of an over-reach, so the image is dropped rather than
     * attached to a post it does not belong to.
     */
    if (media.image_url) {
      if (IMAGES_SEEN[media.image_url]) {
        media.image_url = null;
        media.image_count = 0;
        hasMedia = !!media.has_video;
      } else {
        IMAGES_SEEN[media.image_url] = true;
      }
    }

    /* Complete enough to stop looking.
     *
     * "Any count at all" was too lenient: Facebook often has the comment
     * tally rendered before the reaction summary arrives, so a post was
     * marked done while the number that matters most was still missing —
     * and it stayed at zero reactions forever. Reactions are the last to
     * appear and the heaviest in the score, so they are what settles it.
     *
     * Capped at three reads so a post that genuinely has no reactions is
     * not re-examined on every sweep for the rest of the scan.
     */
    var reads = (prior ? prior.reads : 0) + 1;
    var complete = (engagement.likes > 0 && (hasText || hasMedia)) || reads >= 3;

    /* Built BEFORE the post is counted as captured.
     *
     * SEEN.add used to run first, with the last two fields still being
     * extracted inside the object literal below it. Anything that threw in
     * there — and these read the live page, so they can — left the post
     * marked as captured and never queued. That is the captured counter
     * climbing while sent stays at zero, which is indistinguishable from a
     * delivery failure and is not one.
     *
     * The optional fields are also individually non-fatal now. A post is
     * worth keeping without its type or its date; it is worth nothing if
     * reading either can stop it being sent.
     */
    var payload = {
      // Keyed on the post's OWN origin, so the same post captured from its
      // group directly and from the feed lands on one row, not two.
      fb_post_id: effectiveSource.fb_id + "-" + postId,
      body: body,
      permalink: permalink,
      post_type: optional(function () { return extractPostType(article); }, "text"),
      posted_at: optional(function () { return extractTimestamp(article); }, null),
      author_name: author.name,
      author_url: author.url,
      likes: engagement.likes,
      comments: engagement.comments,
      shares: engagement.shares,
      video_plays: engagement.video_plays,
      item_type: "post",
      image_url: media.image_url,
      image_count: media.image_count,
      has_video: media.has_video,
      // Both were being computed and thrown away. They are what lets the
      // dashboard say something true about a photo post that carries no
      // typed words, instead of remixing off an empty body.
      image_text: cut(media.image_text || "", 5000),
      image_desc: cut(media.image_desc || "", 500),
      body_from_image: bodyFromImage ? 1 : 0,
      engagement_read: engagementRead ? 1 : 0,
      capture_mode: mode
    };

    // On the feed the server files each post under the origin it carries. Off
    // the feed there is one page-level source and no per-post source is sent.
    if (onFeed) {
      payload.source = {
        fb_id: effectiveSource.fb_id, kind: effectiveSource.kind,
        name: effectiveSource.name, url: effectiveSource.url
      };
    }

    var isNew = false;
    if (prior) {
      // Already in the dashboard. Only worth re-sending if this read is
      // genuinely better than the last one.
      var better = (engagement.likes > (prior.likes || 0)) ||
                   (engagementRead && !prior.engagementRead) ||
                   (body && body.length > prior.bodyLength + 40);
      article.__tallgrassCaptured = {
        complete: complete,
        reads: reads,
        likes: Math.max(engagement.likes, prior.likes || 0),
        engagementRead: engagementRead || prior.engagementRead,
        bodyLength: Math.max(body ? body.length : 0, prior.bodyLength)
      };
      if (!better) return false;
      STATS.refreshed++;
    } else {
      article.__tallgrassCaptured = {
        complete: complete,
        reads: reads,
        likes: engagement.likes,
        engagementRead: engagementRead,
        bodyLength: body ? body.length : 0
      };
      SEEN.add(postId);
      if (permalink) SCROLL_PERMALINKS.add(permalink);
      isNew = true;
    }
    if (engagementRead) STATS.withEngagement++;
    if (engagement.comments > 0) STATS.withComments++;
    if (engagement.shares > 0) STATS.withShares++;
    if (hasMedia) STATS.withMedia++;
    maybeAutoReport();
    logLine(engagement.likes + "r " +
            engagement.comments + "c " + engagement.shares + "s  " +
            body.slice(0, 30));

    holdCaptured(payload, mode, source);
    return isNew;
  }

  /* Manual scroll capture.
   *
   * Scan mode waits for the feed to settle, then reads whatever is still
   * mounted. A virtualized feed deletes posts as they leave the viewport, so
   * that wait drops anything the user scrolls past quickly. This mode reads
   * a post in the same turn the node is inserted, queues it locally, and
   * uploads in batches. The queue is also written to extension storage so a
   * closed tab or a failed request can be sent later.
   *
   * Only posts Facebook actually inserts can be captured. Holes in
   * aria-posinset, when Facebook numbers the feed in order, are reported
   * as likely gaps. They are not filled in.
   */

  function posinsetOf(el) {
    var node = el;
    for (var i = 0; node && i < 8; i++) {
      if (node.getAttribute) {
        var num = parseInt(node.getAttribute("aria-posinset"), 10);
        if (num > 0) return num;
      }
      node = node.parentElement;
    }
    return 0;
  }

  function nodeInDocument(el) {
    if (!el) return false;
    if (el.isConnected === true) return true;
    if (el.isConnected === false) return false;
    var node = el;
    while (node) {
      if (node === document.body || node === document.documentElement) return true;
      node = node.parentElement;
    }
    return false;
  }

  function gapInfo() {
    var nums = [];
    POS_SEEN.forEach(function (n) { nums.push(n); });
    if (nums.length < 2) {
      return { missing: [], seen: nums.length, captured: POS_CAPTURED.size, jumped: false };
    }
    nums.sort(function (a, b) { return a - b; });
    var min = nums[0];
    var max = nums[nums.length - 1];
    // A wild jump is a numbering reset or a different list, not 40,000
    // missed posts. Say the count is unreliable instead of inventing one.
    if (max - min > 5000) {
      return { missing: [], seen: nums.length, captured: POS_CAPTURED.size, jumped: true };
    }
    var have = {};
    for (var i = 0; i < nums.length; i++) have[nums[i]] = true;
    var missing = [];
    for (var n = min; n <= max; n++) if (!have[n]) missing.push(n);
    return { missing: missing, seen: nums.length, captured: POS_CAPTURED.size, jumped: false };
  }

  function gapWarning() {
    if (!scrollUsed) return "";
    var info = gapInfo();
    if (info.jumped) {
      return "Captured " + SEEN.size + ". Feed position numbers jumped, so missed posts could not be counted. Only posts Facebook actually draws are captured.";
    }
    if (!info.missing.length) return "";
    var shown = info.missing.slice(0, 6).join(", ");
    var tail = info.missing.length > 6 ? ", ..." : "";
    var positions = info.missing.length === 1
      ? "Feed position " + shown + " was not rendered"
      : "Feed positions " + shown + tail + " were not rendered";
    return "Captured " + SEEN.size + ". " + positions +
      ", so those posts were missed. Only posts Facebook actually draws are captured.";
  }

  function collectPendingItems() {
    var items = [];
    if (SCROLL_INFLIGHT && SCROLL_INFLIGHT.items) {
      for (var i = 0; i < SCROLL_INFLIGHT.items.length; i++) items.push(SCROLL_INFLIGHT.items[i]);
    }
    for (var j = 0; j < SCROLL_BUFFER.length; j++) items.push(SCROLL_BUFFER[j]);
    return items;
  }

  function pendingSnapshot() {
    var seenIds = [];
    SEEN.forEach(function (id) { seenIds.push(id); });
    var permalinks = [];
    SCROLL_PERMALINKS.forEach(function (p) { permalinks.push(p); });
    var posSeen = [];
    POS_SEEN.forEach(function (n) { posSeen.push(n); });
    var posCaptured = [];
    POS_CAPTURED.forEach(function (n) { posCaptured.push(n); });
    return {
      posts: collectPendingItems(),
      seenIds: seenIds,
      permalinks: permalinks,
      posSeen: posSeen,
      posCaptured: posCaptured,
      source: lastKnownSource || null,
      savedAt: Date.now()
    };
  }

  function scheduleScrollPersist() {
    if (SCROLL_PERSIST_TIMER) return;
    SCROLL_PERSIST_TIMER = setTimeout(function () {
      SCROLL_PERSIST_TIMER = null;
      persistScrollNow();
    }, 100);
  }

  function persistScrollNow() {
    if (SCROLL_PERSIST_TIMER) {
      clearTimeout(SCROLL_PERSIST_TIMER);
      SCROLL_PERSIST_TIMER = null;
    }
    if (!contextAlive()) return;
    var snap = pendingSnapshot();
    lastPersisted = snap;
    try {
      if (!snap.posts.length && !snap.seenIds.length) {
        if (chrome.storage.local.remove) chrome.storage.local.remove(PENDING_KEY, function () {});
        return;
      }
      var payload = {};
      payload[PENDING_KEY] = snap;
      chrome.storage.local.set(payload, function () {
        if (chrome.runtime && chrome.runtime.lastError && !STATS.lastError) {
          STATS.lastError = "Could not save unsent posts on this device. They are still queued in this tab.";
          renderHud();
        }
      });
    } catch (err) {
      if (!STATS.lastError) {
        STATS.lastError = "Could not save unsent posts on this device. They are still queued in this tab.";
      }
    }
  }

  function enqueueScroll(payload, source) {
    if (!payload || !payload.fb_post_id) return;
    var id = payload.fb_post_id;
    for (var i = 0; i < SCROLL_BUFFER.length; i++) {
      if (SCROLL_BUFFER[i].post.fb_post_id === id) {
        if ((payload.likes || 0) >= (SCROLL_BUFFER[i].post.likes || 0)) {
          SCROLL_BUFFER[i].post = payload;
          SCROLL_BUFFER[i].source = source || SCROLL_BUFFER[i].source;
        }
        scheduleScrollPersist();
        return;
      }
    }
    if (!scrollSince) scrollSince = Date.now();
    SCROLL_BUFFER.push({ post: payload, source: source || lastKnownSource || null });
    if (SCROLL_BUFFER.length % 10 === 0) persistScrollNow();
    else scheduleScrollPersist();
    if (SCROLL_BUFFER.length >= (SCROLL_BUFFER.length > 200 ? 100 : SCROLL_BATCH)) flushScrollNow();
    else scheduleScrollFlush(150);
  }

  function holdCaptured(payload, mode, source) {
    if (mode === "scroll") {
      enqueueScroll(payload, source);
      return;
    }
    QUEUE.push(payload);
    syncQueueClock();
  }

  function scheduleScrollFlush(delay) {
    if (SCROLL_FLUSH_TIMER) clearTimeout(SCROLL_FLUSH_TIMER);
    SCROLL_FLUSH_TIMER = setTimeout(function () {
      SCROLL_FLUSH_TIMER = null;
      flushScrollNow();
    }, delay == null ? 150 : delay);
  }

  function flushScrollNow() {
    if (SCROLL_FLUSH_TIMER) {
      clearTimeout(SCROLL_FLUSH_TIMER);
      SCROLL_FLUSH_TIMER = null;
    }
    var guard = 0;
    while (SCROLL_BUFFER.length && !SCROLL_INFLIGHT && guard < 40) {
      guard++;
      sendScrollBatch();
    }
  }

  function sendScrollBatch() {
    if (SCROLL_INFLIGHT || !SCROLL_BUFFER.length) return;
    if (!contextAlive()) return;
    var source = SCROLL_BUFFER[0].source || detectSource() || lastKnownSource;
    if (!source || !source.fb_id) return;
    var limit = SCROLL_BUFFER.length > 200 ? 100 : SCROLL_BATCH;
    var items = [];
    var keep = [];
    for (var i = 0; i < SCROLL_BUFFER.length; i++) {
      var item = SCROLL_BUFFER[i];
      var itemSource = item.source || source;
      var same = itemSource && itemSource.fb_id === source.fb_id;
      if (same && items.length < limit) items.push(item);
      else keep.push(item);
    }
    if (!items.length) return;
    SCROLL_BUFFER = keep;
    var posts = items.map(function (item) { return item.post; });
    SCROLL_INFLIGHT = { items: items, posts: posts };
    syncScrollClock();
    chrome.runtime.sendMessage(
      { type: "OUTLIER_CAPTURE", source: source, posts: posts },
      function (response) {
        var failed = !!(chrome.runtime && chrome.runtime.lastError) || !response || !response.ok;
        if (response && response.retryable === false) {
          SCROLL_INFLIGHT = null;
          syncScrollClock();
          stopScrollCapture(response.error || "Dashboard refused the batch.", null, { quiet: true, hold: true });
          persistScrollNow();
          return;
        }
        if (failed) {
          SCROLL_BUFFER = items.concat(SCROLL_BUFFER);
          SCROLL_INFLIGHT = null;
          syncScrollClock();
          var why = (response && response.error) ||
            (chrome.runtime && chrome.runtime.lastError && chrome.runtime.lastError.message) ||
            "Could not reach the dashboard. Saved on this device and retrying.";
          STATS.lastError = why;
          persistScrollNow();
          renderHud();
          if (SCROLL_RETRY_TIMER) clearTimeout(SCROLL_RETRY_TIMER);
          var wait = SCROLL_RETRY_MS;
          SCROLL_RETRY_MS = Math.min(SCROLL_RETRY_MS * 2, 15000);
          SCROLL_RETRY_TIMER = setTimeout(function () {
            SCROLL_RETRY_TIMER = null;
            flushScrollNow();
          }, wait);
          return;
        }
        SCROLL_RETRY_MS = 500;
        SCROLL_INFLIGHT = null;
        syncScrollClock();
        STATS.sent += posts.length;
        STATS.added += response.new || 0;
        STATS.lastError = null;
        var short = (response.over_cap || 0) + (response.throttled || 0);
        if (short) {
          STATS.lastError = short + " post" + (short === 1 ? "" : "s") +
            (response.over_cap ? " went past your plan's limit" : " were over the hourly limit") +
            " and weren't stored.";
        }
        logLine("sent " + posts.length + ", " + (response.new || 0) + " new");
        persistScrollNow();
        renderHud();
        if (SCROLL_BUFFER.length) scheduleScrollFlush(0);
      }
    );
  }

  function syncScrollClock() {
    var waiting = SCROLL_BUFFER.length || (SCROLL_INFLIGHT && SCROLL_INFLIGHT.items.length);
    if (!waiting) scrollSince = 0;
    else if (!scrollSince) scrollSince = Date.now();
  }

  function restorePending(snap) {
    if (!snap || typeof snap !== "object") return;
    var posts = snap.posts || [];
    for (var i = 0; i < posts.length; i++) {
      var item = posts[i];
      if (!item) continue;
      if (item.post && item.post.fb_post_id) SCROLL_BUFFER.push(item);
      else if (item.fb_post_id) SCROLL_BUFFER.push({ post: item, source: snap.source || null });
    }
    var here = null;
    try { here = detectSource(); } catch (err) { here = null; }
    if (here && snap.source && here.fb_id === snap.source.fb_id) {
      currentSourceId = here.fb_id;
      lastKnownSource = here;
      (snap.seenIds || []).forEach(function (id) { if (id) SEEN.add(id); });
      (snap.permalinks || []).forEach(function (p) { if (p) SCROLL_PERMALINKS.add(p); });
      (snap.posSeen || []).forEach(function (n) { if (n) POS_SEEN.add(n); });
      (snap.posCaptured || []).forEach(function (n) { if (n) POS_CAPTURED.add(n); });
      if (POS_SEEN.size) scrollUsed = true;
    } else if (snap.source) {
      lastKnownSource = lastKnownSource || snap.source;
    }
    if (SCROLL_BUFFER.length) {
      scrollSince = Date.now();
      flushScrollNow();
    }
  }

  function feedUnitOf(node) {
    var n = node;
    for (var i = 0; n && i < 12; i++) {
      if (n.getAttribute &&
          (n.hasAttribute("aria-posinset") ||
           (n.getAttribute("role") === "article" && !isCommentArticle(n)))) {
        return n;
      }
      n = n.parentElement;
    }
    return null;
  }

  function isElementNode(el) {
    if (!el) return false;
    if (el.nodeType === 3 || el.nodeType === 8) return false;
    if (el.nodeType === 1) return true;
    // The offline DOM stub has no nodeType. A tag is enough.
    return !!(el.tagName || el.getAttribute);
  }

  function ingestScrollElement(el) {
    if (!scrollCapturing || !enabled || !isElementNode(el)) return false;
    if (hud && hud.contains && hud.contains(el)) return false;
    if (el.__tallgrassDead) return false;
    try {
      if (isCommentArticle(el) || isChatBubble(el)) return false;
    } catch (err) { return false; }
    var pos = posinsetOf(el);
    if (pos) POS_SEEN.add(pos);
    if (nodeInDocument(el)) {
      try {
        if (document.querySelector && document.querySelector('[role="feed"]') &&
            el.closest && !el.closest('[role="feed"]')) return false;
        if (el.closest && el.closest(NOT_FEED)) return false;
      } catch (err) { /* keep going; a selector miss is not a drop */ }
    }
    var source = null;
    try { source = detectSource() || lastKnownSource; } catch (err) { source = lastKnownSource; }
    if (!source) {
      STATS.lastError = "Not on a group, page, or profile.";
      renderHud();
      return false;
    }
    lastKnownSource = source;
    if (source.fb_id && currentSourceId && source.fb_id !== currentSourceId) {
      resetForSource(source);
      if (scrollCapturing) scrollUsed = true;
    } else if (source.fb_id && !currentSourceId) {
      currentSourceId = source.fb_id;
    }
    var verdict = null;
    if (el.__tallgrassVerdict && isSettled(el)) verdict = el.__tallgrassVerdict;
    if (!verdict) {
      try { verdict = classify(el); }
      catch (err) { verdict = { isPost: true, confident: false, why: "classify failed" }; }
      el.__tallgrassVerdict = verdict;
    }
    var isNew = false;
    try {
      isNew = !!captureArticle(el, verdict, source, "scroll");
    } catch (err) {
      STATS.lastError = "Scroll capture failed: " +
        (err && err.message ? err.message : String(err)).slice(0, 70);
    }
    if (isNew && pos) POS_CAPTURED.add(pos);
    if (scrollIO && nodeInDocument(el)) {
      try { scrollIO.observe(el); } catch (err) {}
    }
    return isNew;
  }

  function considerInserted(node, seen) {
    if (!isElementNode(node) || seen.has(node)) return;
    if (hud && (node === hud || (hud.contains && hud.contains(node)))) return;
    seen.add(node);
    var units = [];
    if (node.getAttribute &&
        (node.hasAttribute("aria-posinset") ||
         (node.getAttribute("role") === "article" && !isCommentArticle(node)))) {
      units.push(node);
    }
    if (node.querySelectorAll) {
      try {
        var marked = node.querySelectorAll("[aria-posinset], div[role='article']");
        for (var i = 0; i < marked.length; i++) {
          if (!isCommentArticle(marked[i])) units.push(marked[i]);
        }
      } catch (err) {}
    }
    var ancestor = feedUnitOf(node);
    if (ancestor) units.push(ancestor);
    var ingested = new Set();
    for (var u = 0; u < units.length; u++) {
      if (!units[u] || ingested.has(units[u])) continue;
      ingested.add(units[u]);
      if (!seen.has(units[u])) seen.add(units[u]);
      ingestScrollElement(units[u]);
    }
  }

  function onScrollMutations(mutations) {
    if (!scrollCapturing || !enabled) return;
    var seen = new Set();
    for (var m = 0; m < mutations.length; m++) {
      var added = mutations[m].addedNodes;
      if (!added) continue;
      for (var j = 0; j < added.length; j++) considerInserted(added[j], seen);
    }
  }

  var scrollObserver = null;
  var scrollIO = null;

  function ensureScrollIO() {
    if (scrollIO || typeof IntersectionObserver !== "function") return;
    try {
      scrollIO = new IntersectionObserver(function (entries) {
        if (!scrollCapturing) return;
        for (var i = 0; i < entries.length; i++) {
          if (entries[i].isIntersecting) ingestScrollElement(entries[i].target);
        }
      }, { root: null, threshold: 0.01 });
    } catch (err) {
      scrollIO = null;
    }
  }

  function startScrollCapture() {
    if (scrollCapturing) return;
    if (!enabled) {
      STATS.lastError = "Capture is turned off.";
      renderHud();
      return;
    }
    if (!contextAlive()) { handleOrphaned(); return; }
    if (autoScrolling) stopAutoScroll(null);
    scrollCapturing = true;
    scrollUsed = true;
    STATS.lastError = null;
    STATS.done = null;
    try { chrome.storage.local.set({ capturing: true }); } catch (err) {}
    logLine("Scroll to capture is on.");
    var source = null;
    try { source = detectSource(); } catch (err) { source = null; }
    if (source) {
      if (currentSourceId && source.fb_id !== currentSourceId) resetForSource(source);
      else {
        currentSourceId = source.fb_id;
        lastKnownSource = source;
      }
      scrollUsed = true;
    }
    ensureScrollIO();
    var existing = [];
    try { existing = feedArticles(); } catch (err) { existing = []; }
    for (var i = 0; i < existing.length; i++) ingestScrollElement(existing[i]);
    renderHud();
  }

  function stopScrollCapture(reason, done, opts) {
    opts = opts || {};
    var was = scrollCapturing;
    scrollCapturing = false;
    if (SCROLL_FLUSH_TIMER) { clearTimeout(SCROLL_FLUSH_TIMER); SCROLL_FLUSH_TIMER = null; }
    if (SCROLL_RETRY_TIMER && opts.hold) { clearTimeout(SCROLL_RETRY_TIMER); SCROLL_RETRY_TIMER = null; }
    if (reason) STATS.lastError = reason;
    if (done) {
      STATS.done = done;
      logLine(done);
    } else if (was && !opts.quiet && !reason) {
      var line = "Scroll capture stopped. " + SEEN.size + " posts captured.";
      STATS.done = line;
      logLine(line);
    }
    try {
      if (!autoScrolling) chrome.storage.local.set({ capturing: false });
    } catch (err) {}
    if (!opts.hold) flushScrollNow();
    persistScrollNow();
    renderHud();
  }

  function scrollReport() {
    var info = gapInfo();
    return {
      captured: SEEN.size,
      duplicates: scrollDupes,
      gaps: info.missing.length,
      missing: info.missing,
      jumped: !!info.jumped,
      buffered: collectPendingItems().length,
      positionsSeen: info.seen,
      positionsCaptured: POS_CAPTURED.size,
      scrollCapturing: scrollCapturing,
      warning: gapWarning()
    };
  }

  function scanPosts() {
    var started = (window.performance && performance.now) ? performance.now() : Date.now();
    try {
      return scanPostsInner();
    } catch (err) {
      /* The sweep runs on a timer, so anything thrown outside the per-article
       * guard — finding the posts, reading the source, a selector Chrome
       * rejects — aborted this pass and every pass after it, silently.
       */
      STATS.lastError = "scan failed: " +
        (err && err.message ? err.message : String(err)).slice(0, 80);
      console.error("[Tallgrass] scan failed:", err);
      try { renderHud(); } catch (e) { /* nothing further to do */ }
      return 0;
    } finally {
      try {
        var ended = (window.performance && performance.now) ? performance.now() : Date.now();
        notePass(ended - started, STATS.articles);
      } catch (e) { /* timing must never break a pass */ }
    }
  }

  function scanPostsInner() {
    if (!enabled) return 0;

    var source = detectSource();
    if (source) lastKnownSource = source;   // remembered for the send, which happens later
    if (!source) {
      STATS.lastError = "Not on a group or profile page";
      renderHud();
      return 0;
    }

    // Facebook is a single-page app, so moving between groups never reloads
    // this script. The switch has to be noticed here.
    //
    // The first time a page is identified, currentSourceId is still null.
    // That is not a navigation. Treating it as one stopped the scan on its
    // first read, after the posts already on screen, and Start had to be
    // pressed again.
    var previousSourceId = currentSourceId;
    if (resetForSource(source) && previousSourceId && autoScrolling) {
      stopAutoScroll("Moved to a new group — counters reset");
    }

    var articles = feedArticles();
    STATS.articles = articles.length;

    // Classify everything first. If not a single article scores as a post
    // while plenty exist, the signals have drifted rather than the page being
    // pure comments — fall back to "top-level article = post" so a scan
    // degrades instead of silently returning nothing.
    var verdicts = [];
    var postCount = 0;
    for (var v = 0; v < articles.length; v++) {
      var verdict;
      try {
        /* A post already read in full is never looked at again (captureOne
         * returns straight away), so classifying it again on every sweep was
         * pure cost: at 500 posts, 500 classifications every couple of
         * seconds. Its first verdict stands.
         */
        // A confident comment stays a comment, so its verdict stands as well.
        var cached = articles[v].__tallgrassVerdict;
        if (cached && (isSettled(articles[v]) || (cached.confident && !cached.isPost))) {
          verdict = cached;
        } else {
          verdict = classify(articles[v]);
          articles[v].__tallgrassVerdict = verdict;
        }
      } catch (err) {
        // One malformed article must not abort the classification pass and
        // take the whole sweep with it.
        verdict = { isPost: true, confident: false, why: "classify failed" };
        STATS.lastError = "classify failed: " +
          (err && err.message ? err.message : String(err)).slice(0, 60);
      }
      verdicts.push(verdict);
      if (verdict.isPost) postCount++;
    }

    var fallback = false;
    if (postCount === 0 && articles.length >= 3) {
      fallback = true;
      for (var f = 0; f < articles.length; f++) {
        // Keep the confident comment verdicts; promote only the ambiguous.
        if (!verdicts[f].confident) verdicts[f] = { isPost: true, why: "fallback" };
      }
      if (!STATS.fallbackNoted) {
        STATS.fallbackNoted = true;
        logLine("⚠ post signals missing — treating top-level items as posts");
      }
    }
    STATS.usingFallback = fallback;

    var found = 0;
    STATS.candidates = 0;

    articles.forEach(function (article, articleIndex) {
      try {
        if (captureArticle(article, verdicts[articleIndex], source, "scan")) found++;
      } catch (err) {
        // scanPosts runs on a timer, so an exception here used to abort the
        // whole sweep and every sweep after it — silently, since the code
        // that would report it never ran.
        STATS.lastError = "article failed: " +
          (err && err.message ? err.message : String(err)).slice(0, 70);
        console.error("[Tallgrass] article failed:", err);
      }
    });

    sweeps++;
    STATS.queued = QUEUE.length;
    maybeAutoReport();
    renderHud();
    return found;

  }


  function flush(forceSource) {
    if (!QUEUE.length) return;

    /* Never throw the queue away for not knowing where we are.
     *
     * This read QUEUE = [] — if detectSource could not name the page at that
     * instant, every post waiting to be sent was deleted. Not held, not
     * reported: deleted. Facebook is a single page app and the URL moves
     * constantly while you scroll, through photo viewers, reels and post
     * permalinks, and any of those arriving between capture and send
     * destroyed the batch. Nothing was logged and no error shown, so the
     * captured counter climbed over an empty queue — which is exactly what a
     * working scan looks like.
     *
     * Every post in the queue was captured while the page WAS identifiable,
     * so the last source we resolved is the right one to file them under. If
     * even that is missing they wait rather than die.
     */
    /* forceSource is for the one caller that knows better than the URL:
     * resetForSource, sending what was captured on the page we are leaving.
     * By the time it runs the URL already names the new source, so asking
     * again here would file the old page's posts under the new one.
     */
    var source = forceSource || detectSource() || lastKnownSource;
    if (!source) return;
    if (!forceSource) lastKnownSource = source;

    var batch = QUEUE.splice(0, QUEUE.length);
    // Not sent yet, but no longer waiting on us: the clock restarts if the
    // batch has to come back.
    syncQueueClock();
    STATS.queued = 0;

    if (!contextAlive()) {
      QUEUE = batch.concat(QUEUE);
      syncQueueClock();
      handleOrphaned();
      return;
    }

    // The member or follower count, when this page shows one. A copy, so the
    // count never leaks into lastKnownSource or the source-change check.
    if (!source.isFeed && !AUDIENCE_BY_SOURCE[source.fb_id]) {
      var audience = readAudience(source);
      if (audience) AUDIENCE_BY_SOURCE[source.fb_id] = audience;
    }
    if (AUDIENCE_BY_SOURCE[source.fb_id]) {
      source = Object.assign({}, source, { member_count: AUDIENCE_BY_SOURCE[source.fb_id] });
    }

    chrome.runtime.sendMessage(
      { type: "OUTLIER_CAPTURE", source: source, posts: batch },
      function (response) {
        if (chrome.runtime.lastError) {
          STATS.lastError = "Extension worker asleep — retrying";
          QUEUE = batch.concat(QUEUE);   // don't lose the batch
          syncQueueClock();
          renderHud();
          return;
        }
        if (!response || !response.ok) {
          var why = (response && response.error) || "Dashboard rejected the batch";
          /* A "no" that will be a "no" next time as well.
           *
           * Every other failure is held and retried, which is right for a
           * dropped connection. A free account at its post cap, or an account
           * over the hourly ingest ceiling, refuses the same batch every time
           * — so re-queueing it means sending it again and again for as long
           * as the scan runs. The scan stops instead, and the dashboard's own
           * sentence is what gets shown.
           */
          if (response && response.retryable === false) {
            stopAutoScroll(why);
            logLine("✕ " + why);
            renderHud();
            return;
          }
          STATS.lastError = why;
          QUEUE = batch.concat(QUEUE);
          syncQueueClock();
          renderHud();
          return;
        }
        STATS.sent += batch.length;
        STATS.added += response.new || 0;
        STATS.lastError = null;
        /* Accepted, but not all of it.
         *
         * The dashboard trims a batch that would cross the free cap or the
         * hourly ceiling and says how many did not fit. Dropping that on the
         * floor left "sent 50, 30 new" on screen while twenty posts were gone,
         * which is the one thing this HUD must never do.
         */
        var short = (response.over_cap || 0) + (response.throttled || 0);
        if (short) {
          STATS.lastError = short + " post" + (short === 1 ? "" : "s") +
            (response.over_cap ? " went past your plan's limit" : " were over the hourly limit") +
            " and weren't stored.";
          logLine("! " + short + " not stored");
        }
        // The account name rides along, because delivering successfully to
        // the WRONG dashboard looks exactly like delivering to the right one.
        logLine("→ sent " + batch.length + ", " + (response.new || 0) + " new" +
                (response.account ? " → " + response.account : ""));
        renderHud();
      }
    );
  }

  /* ------------------------------------------------------ auto-scroll */

  // When the extension reloads (self-update), scripts already injected into
  // open tabs are orphaned — chrome.runtime.id goes undefined and every API
  // call throws. Without this the HUD just silently stops working.
  function contextAlive() {
    try {
      return !!(chrome.runtime && chrome.runtime.id);
    } catch (e) {
      return false;
    }
  }

  function handleOrphaned() {
    stopAutoScroll(null);
    if (!hud) return;
    STATS.lastError = "Extension updated. Reload this page to continue.";
    renderHud();

    if (hudBtn) {
      hudBtn.textContent = "Reload page";
      hudBtn.style.background = "linear-gradient(135deg, #d9b45f, #b8933f)";
      hudBtn.style.color = "#1a1305";
      hudBtn.onclick = function () { window.location.reload(); };
    }
  }

  /* ---------------------------------------- driving the scan while hidden
   *
   * A scan used to stop the moment the tab went to the background or the
   * window was minimised, and it looked like a freeze rather than a pause.
   *
   * Two separate things caused it, and fixing one without the other fixes
   * nothing:
   *
   *   Chrome clamps a hidden page's timers — about one tick a second at
   *   first, then ONE A MINUTE once the page has been hidden for five. The
   *   setInterval below is what drives the whole scan.
   *
   *   Smooth scrolling is animation-driven and does not run in a hidden tab
   *   at all. So even a tick that DID fire moved the page nowhere.
   *
   * Message handlers are not throttled — only timers are. So while the tab is
   * hidden the cadence comes from the service worker, which has no page
   * visibility to be throttled by, and this side only reacts. The step is
   * split in two because the pause between scrolling and reading is itself a
   * timer: keeping it here would put a clamped 1100ms wait in the middle of
   * every step and undo the point. The worker owns both halves.
   *
   * The local interval stays exactly as it was and stays in charge whenever
   * the tab is visible, so the ordinary path is unchanged.
   */
  var STEP_EVERY_MS = 2200;

  /* How long a scan may capture NOTHING before it is called stuck.
   *
   * This is the real end of a scan that has gone wrong, and it is what the
   * total clock was being used for by accident. idleScrolls below catches the
   * bottom of the feed - no new articles AND nothing captured - but it resets
   * on any step where the article count grew, so a feed that keeps rendering
   * posts the extractor refuses never trips it, and the scan ran on until the
   * clock ran out.
   *
   * Three minutes is about eighty steps. Far past any ordinary run of
   * unreadable posts, so this only fires on a genuine fault. */
  var NO_PROGRESS_MS = 3 * 60 * 1000;
  var SETTLE_MS = 1100;
  /* Quiet steps before a scan may call the feed finished.
   *
   * Six steps was about thirteen seconds. Facebook often spends that long
   * fetching the next batch, and a virtualized feed does not grow the article
   * count while it does, so a live scan was told it had reached the end.
   * The posts already on screen had been scrolled, and Start had to be
   * pressed again. Several quiet steps and a grace long enough for a slow
   * batch both have to be true, and only once the scroller is actually at
   * the bottom. A flat count on its own is not the end.
   */
  var END_IDLE_STEPS = 8;
  var END_GRACE_MS = 20 * 1000;
  var pendingBefore = 0;
  var scanPort = null;

  // One bad tick must not end the scan. The interval keeps firing either
  // way, but a throw used to skip the read that belongs to that scroll.
  function noteTickError(err) {
    var text = err && err.message ? err.message : String(err || "unknown");
    try { logLine("step error: " + String(text).slice(0, 80)); } catch (e) {}
  }

  function overflowYOf(node) {
    try {
      var style = window.getComputedStyle(node);
      if (!style) return "";
      return String(style.overflowY || style.overflow || "").toLowerCase();
    } catch (e) {
      return "";
    }
  }

  function scrollRoom(node) {
    return (node.scrollHeight || 0) - (node.clientHeight || 0);
  }

  /* The element that actually scrolls the feed, when it is not the window.
   *
   * Group timelines often live in an inner box. scrollIntoView on the last
   * article parks that article on the bottom edge of the box and leaves the
   * loader just below it, and window.scrollBy does not move the box at all.
   * The page twitched once, Facebook never asked for more posts, and six
   * quiet steps later the scan said the feed had ended.
   */
  function findFeedScroller(fromEl) {
    var node = fromEl && fromEl.parentElement;
    var feedBox = null;
    while (node && node !== document.body && node !== document.documentElement) {
      var oy = overflowYOf(node);
      if ((oy === "auto" || oy === "scroll" || oy === "overlay") && scrollRoom(node) > 40) {
        return node;
      }
      if (!feedBox) {
        var role = "";
        try { role = node.getAttribute("role") || ""; } catch (e) { role = ""; }
        if ((role === "feed" || role === "main") && scrollRoom(node) > 80) feedBox = node;
      }
      node = node.parentElement;
    }
    return feedBox;
  }

  function scrollNode(node, top, behavior) {
    if (!node) return;
    if (node.scrollBy) {
      try { node.scrollBy({ top: top, behavior: behavior }); return; }
      catch (e) { /* an options object this browser rejects; scrollTop still moves it */ }
    }
    try { node.scrollTop = (node.scrollTop || 0) + top; } catch (e2) {}
  }

  /* True when the thing we are scrolling has nowhere further to go.
   *
   * An infinite feed is at the bottom of what has loaded so far the whole
   * time it is waiting for the next batch, so this alone is not the end.
   * It only stops a quiet run from counting while we are still traveling.
   * A size we cannot read is "not at the bottom": guessing the end is how
   * the scan used to stop itself.
   */
  function feedAtBottom() {
    var node = activeScroller;
    var top, view, height;
    if (node) {
      top = node.scrollTop || 0;
      view = node.clientHeight || 0;
      height = node.scrollHeight || 0;
    } else {
      var root = document.scrollingElement || document.documentElement || document.body;
      if (root && root.scrollTop != null) top = root.scrollTop;
      else top = window.scrollY || 0;
      view = (root && root.clientHeight) || window.innerHeight || 0;
      height = (root && root.scrollHeight) || 0;
    }
    if (!height || height < 40) return false;
    if (height <= view + 8) return true;
    var slack = Math.max(120, Math.round((view || 0) * 0.25));
    return top + view >= height - slack;
  }

  // Scroll and read are one step. Both drivers call these two in order.
  // How far the page moves per step, in screens. 0.85 was the intent before,
  // and about 0.76 is what actually landed once two smooth scrolls collided.
  var WINDOW_STEP = 1.4;

  function stepScroll() {
    if (!autoScrolling) return;
    if (!contextAlive()) { handleOrphaned(); return; }

    try {
      pendingBefore = document.querySelectorAll('div[role="article"]').length;

      // Instant while hidden. "smooth" hands the scroll to an animation that a
      // background tab never runs, so the page simply would not move.
      var behavior = document.hidden ? "auto" : "smooth";

      var arts = document.querySelectorAll('div[role="article"]');
      var last = arts[arts.length - 1];
      activeScroller = findFeedScroller(last);

      /* One scroll per scroller, per step.
       *
       * This used to start a smooth scrollIntoView on the last article and
       * then, in the same tick, a smooth window.scrollBy. A new smooth scroll
       * cancels the one in flight, so the jump to the last article never
       * happened and each step moved the page about three quarters of a
       * screen: a 300-post scan took 300 or more steps. Now the page moves
       * once, by WINDOW_STEP of a screen, smoothly while visible so every
       * post still passes through view and Facebook renders it on the way.
       * A nested feed box keeps its own 0.85 of its height.
       */
      var view = (activeScroller && activeScroller.clientHeight) || window.innerHeight || 800;
      var delta = Math.round(view * 0.85) || 600;
      if (activeScroller) scrollNode(activeScroller, delta, behavior);
      window.scrollBy({ top: Math.round((window.innerHeight || view) * WINDOW_STEP), behavior: behavior });
    } catch (err) {
      noteTickError(err);
    }
  }

  function stepScan() {
    if (!autoScrolling) return;
    if (!contextAlive()) { handleOrphaned(); return; }
    try {
      stepScanBody();
    } catch (err) {
      noteTickError(err);
    }
  }

  function stepScanBody() {
    var beforeArts = pendingBefore;

    var found = scanPosts();
    flush();

    if (found > 0) {
      lastCaptureAt = Date.now();
      artsAtLastCapture = document.querySelectorAll('div[role="article"]').length;
    }

    // Four ways a scan ends, all of them deliberate.
    if (SEEN.size >= maxPosts) {
      stopAutoScroll(null, "Target reached — " + SEEN.size + " posts");
      return;
    }

    // Nothing captured for three minutes. This is what "stuck" is, and until
    // now nothing detected it: the scan carried on scrolling a feed it could
    // not read until the total clock expired, which on a 500-post target
    // happened around post 250 and looked like stopping halfway for no reason.
    if (Date.now() - lastCaptureAt >= NO_PROGRESS_MS) {
      var arts = document.querySelectorAll('div[role="article"]').length;
      var grew = arts - artsAtLastCapture;
      stopAutoScroll(null,
        "Stuck at " + SEEN.size + " of " + maxPosts + " — nothing new for " +
        Math.round(NO_PROGRESS_MS / 60000) + " min. " +
        (grew > 5
          // Facebook kept loading and the extractor refused all of it. The
          // scroll is working; the reading is not.
          ? "Facebook loaded " + grew + " more posts but none could be read — " +
            "please send this line in."
          // Nothing more arrived. Usually the feed has genuinely ended, or
          // the thing that scrolls on this page is not what we are scrolling.
          : "Facebook stopped loading more. Scroll down by hand once, then " +
            "scan again to carry on."));
      return;
    }

    var minutes = (Date.now() - scanStartedAt) / 60000;
    if (minutes >= maxMinutes) {
      // Still productive, just out of budget. Scanning again continues from
      // here rather than starting over, because SEEN survives on this page.
      stopAutoScroll(null, "Out of time at " + SEEN.size + " of " + maxPosts +
                           " posts (" + Math.round(minutes) + " min). " +
                           "Scan again to carry on.");
      return;
    }
    finishStep(beforeArts, found);
  }

  /* The worker's cadence, used only while the tab is hidden.
   *
   * Ignored when the page is visible: the interval is already stepping, and
   * two drivers on one scan would scroll twice as fast and read half as
   * carefully. Whichever one is not in charge does nothing at all.
   */
  function openScanPort() {
    if (scanPort || !contextAlive()) return;
    try {
      scanPort = chrome.runtime.connect({ name: "tallgrass-scan" });
    } catch (e) {
      scanPort = null;               // no worker: the interval still runs
      return;
    }
    scanPort.onMessage.addListener(function (message) {
      if (!autoScrolling || !document.hidden) return;
      try {
        if (message && message.type === "scroll") stepScroll();
        else if (message && message.type === "scan") stepScan();
      } catch (err) {
        noteTickError(err);
      }
    });
    scanPort.onDisconnect.addListener(function () {
      scanPort = null;
      // A service worker that was shut down takes the port with it. Reopening
      // is the whole recovery, and only while there is still a scan to drive.
      if (autoScrolling) setTimeout(openScanPort, 500);
    });
  }

  function closeScanPort() {
    if (!scanPort) return;
    try { scanPort.disconnect(); } catch (e) {}
    scanPort = null;
  }

  function startAutoScroll() {
    if (autoScrolling) return;
    if (!contextAlive()) { handleOrphaned(); return; }
    if (scrollCapturing) stopScrollCapture(null, null, { quiet: true });
    STATS.done = null;

    autoScrolling = true;
    idleScrolls = 0;
    idleSince = 0;
    seenAtLastStep = SEEN.size;
    activeScroller = null;
    scanStartedAt = Date.now();
    PASS = { n: 0, total: 0, max: 0, last: 0, loggedAt: 0 };
    // Counted from the start, so a scan that never captures anything at all
    // stops after NO_PROGRESS_MS rather than running the whole clock.
    lastCaptureAt = Date.now();
    artsAtLastCapture = document.querySelectorAll('div[role="article"]').length;
    artsAtLastCheck = artsAtLastCapture;
    STATS.lastError = null;
    STATS.done = null;
    // Tells the service worker not to self-update mid-capture.
    try { chrome.storage.local.set({ capturing: true }); } catch (e) {}
    renderHud();
    openScanPort();

    scrollTimer = setInterval(function () {
      // Hidden: the worker is driving, and this tick is a throttled straggler.
      if (document.hidden) return;
      try { stepScroll(); } catch (err) { noteTickError(err); }
      setTimeout(function () {
        try { stepScan(); } catch (err) { noteTickError(err); }
      }, SETTLE_MS);
    }, STEP_EVERY_MS);
  }

  // Did that step get anywhere, and is this the end of the feed?
  // Two drivers reach it, the in-page interval and the worker.
  function finishStep(beforeArts, found) {
    // New posts count even when the article total did not grow. Facebook
    // recycles the nodes on screen, and the mutation observer often reads a
    // batch before this step's own scan does, so `found` here is 0 for posts
    // that were in fact just captured. Either one is progress.
    var afterArts = document.querySelectorAll('div[role="article"]').length;
    var seenNow = SEEN.size;
    var progressed = found > 0 || seenNow > seenAtLastStep ||
                     afterArts > beforeArts || afterArts > artsAtLastCheck;
    seenAtLastStep = seenNow;
    artsAtLastCheck = afterArts;

    if (progressed || !feedAtBottom()) {
      // Not at the bottom: a flat count means we have not asked for more
      // yet, not that the feed is over. Reset so the grace starts when we
      // actually arrive and sit there.
      idleScrolls = 0;
      idleSince = 0;
      return;
    }

    idleScrolls++;
    if (!idleSince) idleSince = Date.now();

    /* Write down what a stall looked like, while it is happening.
     *
     * A scan that freezes and comes back after a page refresh has been
     * reported several times, and every report is consistent with two
     * completely different faults:
     *
     *   articles on screen stays low  — Facebook is not loading more,
     *                                   so the scroll is not reaching
     *                                   whatever actually scrolls here.
     *   articles climbing, kept at 0  — they ARE loading and the
     *                                   extractor is refusing them.
     *
     * Those need opposite fixes and the counters alone cannot tell them
     * apart after the fact. This is not a fix and does not pretend to
     * be one: it is the evidence, recorded once per stall, so the next
     * report names the branch instead of describing the symptom.
     */
    if (idleScrolls === 3) {
      logLine("Stalled: " + afterArts + " articles on page, " +
              STATS.candidates + " readable, " + SEEN.size + " captured");
    }

    if (idleScrolls >= END_IDLE_STEPS && Date.now() - idleSince >= END_GRACE_MS) {
      stopAutoScroll(null, "Reached the end — " + SEEN.size + " posts");
    }
  }

  function stopAutoScroll(reason, done) {
    var wasScanning = autoScrolling;
    autoScrolling = false;
    clearInterval(scrollTimer);
    scrollTimer = null;
    // Before anything else can fail: a port left open keeps the service
    // worker awake and stepping a scan that has ended.
    closeScanPort();
    if (reason) STATS.lastError = reason;
    var took = scanStartedAt ? " · " + ((Date.now() - scanStartedAt) / 60000).toFixed(1) + " min" : "";
    if (!wasScanning) took = "";
    if (done) {
      STATS.done = done;
      logLine("✓ " + done + took + (wasScanning ? passSummary() : ""));
    } else if (reason && wasScanning) {
      // A stop with no "done" line used to leave nothing in the log at all.
      logLine("■ Stopped: " + reason + took + passSummary());
    }
    try { chrome.storage.local.set({ capturing: false }); } catch (e) {}
    if (contextAlive()) flush();
    renderHud();
  }

  /* ------------------------------------------------------ HUD */

  var hud, hudBody, hudBtn, scrollBtn;
  var HUD_ID = "tallgrass-hud";

  function styleEl(el, styles) {
    // Assigning style properties directly rather than injecting a <style> tag,
    // because Facebook's CSP blocks stylesheet injection from content scripts.
    Object.keys(styles).forEach(function (key) { el.style[key] = styles[key]; });
  }

  var hudLog, hudEndpoint;

  function loadHudBox() {
    try {
      var saved = JSON.parse(localStorage.getItem("outlierHud") || "{}");
      return {
        width: saved.width || 380,
        height: saved.height || 460,
        right: saved.right !== undefined ? saved.right : 20,
        bottom: saved.bottom !== undefined ? saved.bottom : 20
      };
    } catch (e) {
      return { width: 380, height: 460, right: 20, bottom: 20 };
    }
  }

  function saveHudBox() {
    try {
      localStorage.setItem("outlierHud", JSON.stringify({
        width: parseInt(hud.style.width, 10),
        height: parseInt(hud.style.height, 10),
        right: parseInt(hud.style.right, 10),
        bottom: parseInt(hud.style.bottom, 10)
      }));
    } catch (e) { /* private mode — position just won't persist */ }
  }

  /* Ask the service worker to focus the dashboard rather than opening one.
   *
   * "_blank" always made a new tab, so every trip back from Facebook left
   * another dashboard behind. The worker looks at real tabs and reuses the one
   * that is already there — including a dashboard the user opened themselves,
   * which a named window target cannot see.
   *
   * The fallback still uses a NAME rather than "_blank": if the worker is
   * asleep or the message fails, one reused tab per browsing context group is
   * still better than one per click.
   */
  var DASH_WINDOW_NAME = "tallgrass_dashboard";

  function openDashboard(path) {
    var opened = false;
    function fallback() {
      if (opened) return;
      opened = true;
      chrome.storage.local.get(["endpoint"], function (state) {
        var base = (state.endpoint || "http://localhost:5050").replace(/\/+$/, "");
        window.open(base + path, DASH_WINDOW_NAME);
      });
    }
    try {
      chrome.runtime.sendMessage(
        { type: "OUTLIER_OPEN_DASHBOARD", path: path },
        function (response) {
          if (chrome.runtime.lastError || !response || !response.ok) fallback();
          else opened = true;
        }
      );
    } catch (error) {
      fallback();
    }
  }

  function buildHud() {
    // One HUD per page. buildHud appended unconditionally, so a second copy of
    // the extension — an unpacked build alongside an installed one — put two
    // panels on every page, each scanning and each sending.
    //
    // Two guards because they catch different things: `hud` covers this script
    // being asked twice, the id lookup covers a SECOND script. Wrapped, because
    // this runs against whatever DOM it is handed and getElementById is the
    // kind of thing a minimal one leaves out.
    if (hud) return;
    try {
      if (document.getElementById && document.getElementById(HUD_ID)) return;
    } catch (error) { /* no lookup available — the `hud` guard still holds */ }

    var box = loadHudBox();

    hud = document.createElement("div");
    hud.id = HUD_ID;
    styleEl(hud, {
      position: "fixed",
      bottom: box.bottom + "px", right: box.right + "px",
      width: box.width + "px", height: box.height + "px",
      minWidth: "300px", minHeight: "240px",
      zIndex: "2147483647",
      display: "flex", flexDirection: "column",
      padding: "0", borderRadius: "14px", overflow: "hidden",
      background: "rgba(7, 20, 13, 0.97)",
      border: "1px solid rgba(110,231,183,0.32)",
      boxShadow: "0 16px 48px rgba(0,0,0,0.6)", color: "#eafff3",
      fontFamily: "-apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif",
      fontSize: "13px", lineHeight: "1.5"
    });

    /* --- draggable header --- */
    var header = document.createElement("div");
    styleEl(header, {
      display: "flex", alignItems: "center", justifyContent: "space-between",
      padding: "0.9em 1.1em", cursor: "move", flexShrink: "0",
      background: "rgba(16,40,27,0.75)",
      borderBottom: "1px solid rgba(110,231,183,0.18)"
    });

    var title = document.createElement("span");
    styleEl(title, { display: "inline-flex", alignItems: "baseline", gap: "0.45em" });

    var titleMain = document.createElement("span");
    titleMain.textContent = "Tallgrass";
    styleEl(titleMain, { fontWeight: "700", fontSize: "1.2em", letterSpacing: "-0.2px" });
    title.appendChild(titleMain);

    // A hosted install does not self-update, so the running build has to be
    // visible — otherwise there is no way to tell a fix that did not work
    // from a fix that never loaded.
    var titleVer = document.createElement("span");
    try {
      titleVer.textContent = "v" + chrome.runtime.getManifest().version;
    } catch (e) {
      titleVer.textContent = "v?";
    }
    styleEl(titleVer, { fontWeight: "600", fontSize: "0.78em", color: "#6ee7b7" });
    title.appendChild(titleVer);

    var controls = document.createElement("span");
    styleEl(controls, { display: "flex", gap: "0.9em", alignItems: "center" });

    var collapse = document.createElement("span");
    collapse.textContent = "–";
    collapse.title = "Collapse";
    styleEl(collapse, { cursor: "pointer", opacity: "0.6", fontSize: "1.5em", lineHeight: "1" });

    var close = document.createElement("span");
    close.textContent = "×";
    close.title = "Hide until reload";
    styleEl(close, { cursor: "pointer", opacity: "0.6", fontSize: "1.5em", lineHeight: "1" });
    close.addEventListener("click", function () { hud.style.display = "none"; });

    controls.appendChild(collapse);
    controls.appendChild(close);
    header.appendChild(title);
    header.appendChild(controls);

    var content = document.createElement("div");
    styleEl(content, {
      display: "flex", flexDirection: "column", flex: "1",
      padding: "1em 1.1em", overflow: "hidden", minHeight: "0"
    });

    collapse.addEventListener("click", function () {
      var hidden = content.style.display === "none";
      content.style.display = hidden ? "flex" : "none";
      hud.style.height = hidden ? loadHudBox().height + "px" : "auto";
      collapse.textContent = hidden ? "–" : "+";
    });

    // Drag by the header. Position is kept in right/bottom so the panel stays
    // anchored the same way it was authored.
    var dragging = false, startX, startY, startRight, startBottom;
    header.addEventListener("mousedown", function (event) {
      if (event.target === close || event.target === collapse) return;
      dragging = true;
      startX = event.clientX; startY = event.clientY;
      startRight = parseInt(hud.style.right, 10);
      startBottom = parseInt(hud.style.bottom, 10);
      event.preventDefault();
    });
    document.addEventListener("mousemove", function (event) {
      if (!dragging) return;
      hud.style.right = Math.max(0, startRight - (event.clientX - startX)) + "px";
      hud.style.bottom = Math.max(0, startBottom - (event.clientY - startY)) + "px";
    });
    document.addEventListener("mouseup", function () {
      if (!dragging) return;
      dragging = false;
      saveHudBox();
    });

    // Resize from a grip in the bottom-right corner.
    //
    // The native CSS `resize` grip cannot work on this panel. It grows an
    // element right and down from its top-left, but the panel is pinned by
    // right/bottom, so the very corner being dragged is the one corner that
    // is not allowed to move: widening drove the *left* edge outwards while
    // the grip sat still under the cursor. That is what read as inverted.
    // Moving the offsets in step with the size keeps the grip under the
    // pointer instead — drag out to grow, drag in to shrink.
    var MIN_W = 300, MIN_H = 240;

    var grip = document.createElement("div");
    grip.title = "Drag to resize";
    styleEl(grip, {
      position: "absolute", right: "0", bottom: "0",
      width: "18px", height: "18px", cursor: "nwse-resize", zIndex: "2",
      // The two diagonal strokes of a conventional grip. Painted as a
      // gradient because Facebook's CSP blocks the stylesheet that a ::after
      // rule would need.
      background: "linear-gradient(135deg," +
        "transparent 0 44%, rgba(110,231,183,0.5) 44% 52%," +
        "transparent 52% 66%, rgba(110,231,183,0.5) 66% 74%, transparent 74%)"
    });

    var resizing = false, rsX, rsY, rsW, rsH, rsRight, rsBottom;
    grip.addEventListener("mousedown", function (event) {
      resizing = true;
      rsX = event.clientX; rsY = event.clientY;
      var rect = hud.getBoundingClientRect();
      rsW = rect.width; rsH = rect.height;
      rsRight = parseInt(hud.style.right, 10) || 0;
      rsBottom = parseInt(hud.style.bottom, 10) || 0;
      event.preventDefault();
      // The header drag and this share a mousedown path on some layouts.
      event.stopPropagation();
    });
    document.addEventListener("mousemove", function (event) {
      if (!resizing) return;
      // Growing past the offset would drive right/bottom negative and slide
      // the panel off the edge of the screen, so the viewport is the stop.
      var w = Math.max(MIN_W, Math.min(rsW + (event.clientX - rsX), rsW + rsRight));
      var h = Math.max(MIN_H, Math.min(rsH + (event.clientY - rsY), rsH + rsBottom));
      hud.style.width = w + "px";
      hud.style.height = h + "px";
      hud.style.right = (rsRight - (w - rsW)) + "px";
      hud.style.bottom = (rsBottom - (h - rsH)) + "px";
    });
    document.addEventListener("mouseup", function () {
      if (!resizing) return;
      resizing = false;
      saveHudBox();
    });
    // Resizing was only ever making the box bigger, not the text — which
    // defeats the point of resizing it. Everything inside is sized in em, so
    // scaling the root font-size scales the whole panel together.
    function rescale() {
      var rect = hud.getBoundingClientRect();
      // Scaling on width alone made the text grow when dragged wider, which
      // pushed the buttons past the bottom edge. Take whichever axis grew
      // least so the contents always still fit vertically.
      var scale = Math.min((rect.width || 380) / 380, (rect.height || 460) / 460);
      scale = Math.max(0.85, Math.min(scale, 2.1));
      hud.style.fontSize = (13 * scale).toFixed(2) + "px";
    }

    new ResizeObserver(function () {
      rescale();
      saveHudBox();
    }).observe(hud);
    rescale();

    /* --- stat rows --- */
    hudBody = document.createElement("div");
    styleEl(hudBody, { flexShrink: "0" });

    /* --- live log --- */
    var logLabel = document.createElement("div");
    logLabel.textContent = "Recent posts (reactions / comments / shares)";
    styleEl(logLabel, {
      fontSize: "0.85em", color: "#567a67", margin: "0.9em 0 0.45em", flexShrink: "0"
    });

    hudLog = document.createElement("div");
    styleEl(hudLog, {
      flex: "1", minHeight: "60px", overflowY: "auto",
      padding: "0.6em 0.75em", borderRadius: "9px",
      background: "rgba(4,14,9,0.7)", border: "1px solid rgba(110,231,183,0.14)",
      fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
      fontSize: "0.84em", lineHeight: "1.65", color: "#7fa693",
      whiteSpace: "pre",
      scrollbarWidth: "thin",
      scrollbarColor: "rgba(52,211,153,0.45) rgba(255,255,255,0.03)"
    });

    /* --- buttons --- */
    hudBtn = document.createElement("button");
    styleEl(hudBtn, {
      width: "100%", marginTop: "0.9em", padding: "0.8em", borderRadius: "9px",
      border: "none", cursor: "pointer", fontWeight: "700", fontSize: "1.05em",
      flexShrink: "0"
    });
    hudBtn.addEventListener("click", function () {
      if (autoScrolling) {
        // Not an error. Passing it as `reason` set STATS.lastError, so
        // pressing Stop raised a red failure block AND a done box — two
        // alarming bars for the most ordinary action in the panel.
        stopAutoScroll(null, "Stopped — " + SEEN.size + " posts captured");
      }
      else startAutoScroll();
    });

    scrollBtn = document.createElement("button");
    styleEl(scrollBtn, {
      width: "100%", marginTop: "0.5em", padding: "0.75em", borderRadius: "9px",
      border: "1px solid rgba(110,231,183,0.35)", cursor: "pointer",
      fontWeight: "700", fontSize: "1em", flexShrink: "0",
      background: "transparent", color: "#6ee7b7"
    });
    scrollBtn.addEventListener("click", function () {
      if (scrollCapturing) stopScrollCapture();
      else startScrollCapture();
    });

    var rowBtns = document.createElement("div");
    styleEl(rowBtns, { display: "flex", gap: "0.5em", marginTop: "0.5em", flexShrink: "0" });

    var manual = document.createElement("button");
    manual.textContent = "Scan visible";
    var dash = document.createElement("button");
    dash.textContent = "Open dashboard";

    [manual, dash].forEach(function (button) {
      styleEl(button, {
        flex: "1", padding: "0.65em", borderRadius: "8px",
        border: "1px solid rgba(110,231,183,0.24)", cursor: "pointer",
        background: "transparent", color: "#7fa693", fontSize: "0.9em"
      });
    });

    manual.addEventListener("click", function () { scanPosts(); flush(); });

    // Open the thing you just scanned, not the feed.
    //
    // This went to "/" always, so finishing a scan of one group dropped you
    // on a list of everything — the one view that does not answer the
    // question you just spent five minutes asking. The dashboard resolves the
    // Facebook id, so the extension does not need to know our row ids, and
    // falls back to the list if the batch has not landed yet.
    //
    // A feed scan touches several sources at once and has no single page to
    // open, so that case still goes to "/".
    dash.addEventListener("click", function () {
      openDashboard(currentSourceId
        ? "/groups?source=" + encodeURIComponent(currentSourceId)
        : "/");
    });

    rowBtns.appendChild(manual);
    rowBtns.appendChild(dash);



    // Stats and log share one scrollable region; the buttons are pinned below
    // it. Previously the stats block could not shrink, so as rows were added
    // it pushed the controls past the bottom edge of the panel.
    var scroller = document.createElement("div");
    styleEl(scroller, {
      flex: "1", minHeight: "0", overflowY: "auto", overflowX: "hidden",
      display: "flex", flexDirection: "column",
      // The bar sat directly over the right-hand column, clipping the very
      // numbers the panel exists to show.
      paddingRight: "0.7em",
      // Chrome's default bar is a wide light grey slab on a dark panel.
      // Set through element.style because Facebook's CSP rejects an
      // injected stylesheet, so ::-webkit-scrollbar rules are unavailable.
      scrollbarWidth: "thin",
      scrollbarColor: "rgba(52,211,153,0.6) rgba(255,255,255,0.04)"
    });

    scroller.appendChild(hudBody);
    scroller.appendChild(logLabel);
    scroller.appendChild(hudLog);

    content.appendChild(scroller);
    content.appendChild(hudBtn);
    content.appendChild(scrollBtn);
    content.appendChild(rowBtns);

    hud.appendChild(header);
    hud.appendChild(content);
    hud.appendChild(grip);
    document.body.appendChild(hud);
  }

  function row(label, value, accent) {
    var line = document.createElement("div");
    styleEl(line, {
      display: "flex", justifyContent: "space-between", alignItems: "baseline",
      gap: "0.8em", padding: "0.3em 0", fontSize: "1.02em"
    });

    var l = document.createElement("span");
    l.textContent = label;
    // Was #567a67 — a thin grey measuring under 3:1 against this panel and
    // hard to read at 13px.
    styleEl(l, { color: "#b8d4c6", fontWeight: "600", flexShrink: "0" });

    var v = document.createElement("span");
    v.textContent = value;
    // Truncate rather than overflow: a long group name must not push its own
    // value out past the edge of the panel.
    styleEl(v, {
      color: accent || "#ffffff", fontWeight: "700",
      minWidth: "0", overflow: "hidden",
      textOverflow: "ellipsis", whiteSpace: "nowrap", textAlign: "right"
    });

    line.appendChild(l);
    line.appendChild(v);
    return line;
  }


  /* Write what the scanner is looking at to a file.
   *
   * Every extractor here has been tuned against a reconstruction of
   * Facebook's markup rather than the page itself, because the page is only
   * reachable from the browser that is signed in. That is why engagement
   * kept reading as zero and each fix was a guess. One click, one file in
   * Downloads, nothing sent anywhere.
   */
  /* Say when extraction looks wrong. Do not save anything.
   *
   * This used to write the report straight to Downloads, unasked, on the
   * theory that debugging is the developer's problem rather than the user's.
   * The theory was fine and the execution was not: the tests below are
   * guesses, and one of them is wrong often. readPartially fires whenever
   * reactions are read but comments and shares are not — which is the normal
   * state of a group whose posts genuinely have no comments or shares. So a
   * perfectly healthy scan produced a file, on every single scan, into
   * somebody's Downloads folder.
   *
   * A diagnostic that fires on a guess and litters the user's disk is worse
   * than no diagnostic. The report is still one console call away and the HUD
   * now says so, once, instead of saving anything.
   */
  var autoReportDone = false;

  var sweeps = 0;

  function maybeAutoReport() {
    if (autoReportDone) return;

    /* Fires on either failure, and the second one was missing.
     *
     * The gate used to require five candidates, so a scan that found NO
     * posts at all — the case most in need of evidence — never produced a
     * report. That is exactly the state this spent days in.
     */
    var foundNothing = sweeps >= 6 && capturedNothing();
    var readNothing = STATS.candidates >= 5 && STATS.withEngagement === 0;

    /* Reactions arriving while comments and shares stay at zero is its own
     * failure, and the report never fired for it — a post recorded as "142
     * reactions, 0 comments, 0 shares" when it really had 265, 54 and 22
     * looked healthy enough to the old test. Partial counts are wrong
     * counts, and wrong counts feed the score.
     */
    var readPartially = STATS.withEngagement >= 5 &&
                        STATS.withComments === 0 && STATS.withShares === 0;

    if (!foundNothing && !readNothing && !readPartially) return;

    autoReportDone = true;
    logLine("Some posts may be reading wrong on this page.");
    logLine("For a report: press F12, then run __outlier.savePageReport()");
  }

  function capturedNothing() {
    return STATS.sent === 0 && QUEUE.length === 0;
  }

  function savePageReport() {
    var lines = [];
    var source = detectSource();
    var version = "?";
    try { version = chrome.runtime.getManifest().version; } catch (e) {}

    lines.push("TALLGRASS PAGE REPORT");
    lines.push("version : " + version);
    lines.push("url     : " + location.pathname);
    lines.push("source  : " + (source ? source.kind + " / " + source.name : "none"));
    /* What the page taught us about who is reading it.
     *
     * If a caption still comes back as the reader's name, the first question
     * is whether the name was learned at all — an empty set here and a name
     * in the caption means the banner did not carry it and somewhere else
     * must be read instead.
     */
    try {
      var learned = Object.keys(viewerNames());
      lines.push("viewer names: " + (learned.length
        ? JSON.stringify(learned.slice(0, 8))
        : "NONE LEARNED  <- banner/nav carried no name"));
    } catch (e) {
      lines.push("viewer names: unavailable");
    }

    // The signal detectProfileKind reads — so a mislabel can be diagnosed.
    var alMeta = [];
    var alTags = document.querySelectorAll('meta[property^="al:"], meta[property="og:type"]');
    for (var m = 0; m < alTags.length; m++) {
      alMeta.push(alTags[m].getAttribute("property") + "=" +
        (alTags[m].getAttribute("content") || "").slice(0, 70));
    }
    lines.push("app-links: " + (alMeta.length ? alMeta.join("  ") : "none"));
    lines.push("articles: " + document.querySelectorAll('div[role="article"]').length);
    lines.push("");

    /* A census of the page, because every report so far has contained only
     * comments — so what a POST looks like here is still unknown. These are
     * the signals post discovery could plausibly hang off.
     */
    function census(label, selector) {
      var n = 0;
      try { n = document.querySelectorAll(selector).length; } catch (e) { n = -1; }
      lines.push("  " + label + ": " + n);
    }
    lines.push("--- what this page contains ---");
    census('div[role="article"]        ', 'div[role="article"]');
    census('  of those, comments       ', 'div[role="article"][aria-label^="Comment by" i]');
    census('[role="feed"]              ', '[role="feed"]');
    census('[role="main"]              ', '[role="main"]');
    census('[aria-posinset]            ', '[aria-posinset]');
    census('[data-pagelet]             ', '[data-pagelet]');
    census('aria-label Share           ', '[aria-label="Share" i]');
    census('aria-label Send this to..  ', '[aria-label^="Send this to friends" i]');
    census('aria-label ..reactions;    ', '[aria-label*="reaction" i]');
    census('links to /posts/           ', 'a[href*="/posts/"]');
    census('links to /permalink/       ', 'a[href*="/permalink/"]');
    census('links with story_fbid      ', 'a[href*="story_fbid"]');
    census('links to /groups/..../user ', 'a[href*="/user/"]');
    // Feed and page/profile signals — for per-post origin attribution and for
    // telling a Page (Follow button, /pages/ link) from a personal profile.
    census('[role="feed"] articles       ', '[role="feed"] div[role="article"]');
    census('links to /groups/           ', 'a[href*="/groups/"]');
    census('links to /pages/            ', 'a[href*="/pages/"]');
    census('aria-label Follow           ', '[aria-label="Follow" i]');

    // Elements whose visible text is exactly "Share" — the report showed
    // Share present as text with no aria-label anywhere.
    var shareTexts = 0;
    var everything = document.querySelectorAll("div, span");
    for (var e = 0; e < everything.length; e++) {
      var node = everything[e];
      if (node.children && node.children.length) continue;
      if (/^share$/i.test((node.innerText || "").trim())) shareTexts++;
    }
    lines.push("  text exactly 'Share'       : " + shareTexts);
    lines.push("");

    /* A post, whatever it turns out to be.
     *
     * Take the timestamp permalinks — every post has one and comments do not
     * — and print the container around the first, so its actual shape is
     * visible for once.
     */
    var permalink = document.querySelector(
      'a[href*="/posts/"], a[href*="/permalink/"], a[href*="story_fbid"]');
    lines.push("--- a post, found by its permalink ---");
    if (!permalink) {
      lines.push("NO PERMALINK LINK ANYWHERE ON THE PAGE");
    } else {
      lines.push("permalink href: " + (permalink.getAttribute("href") || "").slice(0, 120));
      var box = permalink;
      for (var up = 0; up < 12 && box.parentElement; up++) {
        box = box.parentElement;
        if ((box.innerText || "").length > 120) break;
      }
      lines.push("container role : " + (box.getAttribute("role") || "(none)"));
      lines.push("container label: " + (box.getAttribute("aria-label") || "(none)"));
      lines.push("container text : " + (box.innerText || "").replace(/\s+/g, " ").slice(0, 400));
      lines.push("container aria-labels: " + JSON.stringify(
        Array.prototype.slice.call(box.querySelectorAll("[aria-label]"))
          .map(function (el) { return el.getAttribute("aria-label"); })
          .filter(function (l) { return l && l.length < 70; }).slice(0, 25)));
      lines.push("");
      lines.push("--- that container's markup ---");
      lines.push((box.outerHTML || "").slice(0, 40000));
    }
    lines.push("");

    var articles = feedArticles();
    var limit = Math.min(articles.length, 3);
    for (var i = 0; i < limit; i++) {
      var article = articles[i];
      var bar = findActionBar(article);
      var author = extractAuthor(article, bar);
      var body = extractBody(article, author.name, bar);
      var engagement = extractEngagement(article, bar);

      lines.push("======== ARTICLE " + (i + 1) + " ========");
      lines.push("verdict    : " + JSON.stringify(classify(article)));
      lines.push("action bar : " + (bar ? JSON.stringify(
        (bar.getAttribute("aria-label") || bar.textContent || "").slice(0, 40)) : "NOT FOUND"));
      lines.push("author     : " + (author.name || "NOT READ"));
      lines.push("caption    : " + (body ? body.length + " chars" : "NOT READ"));
      /* A short caption is printed in full, because the length alone cannot
       * say what is wrong with it.
       *
       * Posts kept arriving titled with a bare first name and the report said
       * only "caption : 4 chars", which is consistent with a working extractor
       * and with a broken one. Anything this short is not private writing —
       * it is a name, a label or a fragment of Facebook's own furniture — and
       * seeing the actual characters is the difference between fixing the
       * cause and guessing at it. Real copy stays redacted to its length.
       */
      if (body && body.length <= 40) {
        lines.push("  caption text: " + JSON.stringify(body));
        lines.push("  name echo?  : " + (isBareNamePart(body, author.name) ? "YES" : "no"));
      }
      lines.push("engagement : " + engagement.likes + "r " + engagement.comments +
                 "c " + engagement.shares + "s" +
                 (engagement.likes || engagement.comments || engagement.shares
                    ? "" : "   <- NOTHING READ"));
      lines.push("dir=auto   : " +
        article.querySelectorAll('div[dir="auto"], span[dir="auto"]').length);

      /* Where this post came from — the whole point of feed capture.
       *
       * On the feed every article has a different origin, shown in its header
       * as the actor's name and a link (a group link, a page link, a person).
       * This is what per-post source attribution will read, so the report has
       * to show exactly what is there. Sponsored and Suggested posts must be
       * skipped, so those markers are flagged too.
       */
      var originLinks = [];
      var hdrLinks = article.querySelectorAll('a[role="link"], a[href]');
      for (var h = 0; h < hdrLinks.length && originLinks.length < 8; h++) {
        var hl = hdrLinks[h];
        if (!owned(article, hl)) continue;
        var htxt = (hl.innerText || "").trim().replace(/\s+/g, " ").slice(0, 34);
        var href = (hl.getAttribute("href") || "").split("?")[0].slice(0, 80);
        if (!href) continue;
        originLinks.push((htxt || "(no text)") + "  ->  " + href);
      }
      lines.push("origin links:");
      originLinks.forEach(function (o) { lines.push("   " + o); });
      var atxt = (article.innerText || "").slice(0, 400);
      lines.push("sponsored/suggested?: " +
        /sponsored|suggested for you|people you may know|suggested\s*(?:group|post|for)/i.test(atxt));

      /* Exactly what the count extractors are looking at.
       *
       * This is the data that has been missing all along: every short string
       * above the action bar, which is where Facebook puts the reaction
       * summary. If the count is in here and was not read, the patterns are
       * wrong; if it is not in here, the bar or the ownership test is wrong.
       */
      var shorts = [];
      var nodes = article.querySelectorAll('span, div[dir="auto"], div[role="button"]');
      for (var s = 0; s < nodes.length && shorts.length < 30; s++) {
        var node = nodes[s];
        if (!owned(article, node)) continue;
        if (node.children && node.children.length) continue;
        var txt = (node.innerText || "").trim();
        if (!txt || txt.length > 40) continue;
        shorts.push((isBelowBar(node, bar) ? "[below] " : "") + txt);
      }
      /* Every string the count extractors evaluate, with a verdict.
       *
       * This is what settles a partial read: if "54 comments" is present and
       * was rejected, the shape test is wrong; if it is absent, the footer is
       * not being reached at all. Those need opposite fixes.
       */
      var considered = [];
      var textNodes = article.querySelectorAll('span, div[dir="auto"], div[role="button"], a');
      for (var c = 0; c < textNodes.length && considered.length < 40; c++) {
        var cand = textNodes[c];
        if (cand.children && cand.children.length) continue;
        var ctext = (cand.innerText || "").trim().replace(/\s+/g, " ");
        if (!ctext || ctext.length > 60 || !/\d/.test(ctext)) continue;
        considered.push((UNIT_TALLY_RE.test(ctext) ? "USED  " : "reject") +
                        " " + JSON.stringify(ctext));
      }
      lines.push("count candidates:");
      lines.push("  " + considered.join(String.fromCharCode(10) + "  "));
      lines.push("");

      lines.push("short text above/below the bar:");
      lines.push("  " + JSON.stringify(shorts));
      lines.push("aria-labels: " + JSON.stringify(
        Array.prototype.slice.call(article.querySelectorAll("[aria-label]"))
          .map(function (el) { return el.getAttribute("aria-label"); })
          .filter(function (l) { return l && l.length < 70; })
          .slice(0, 20)));
      lines.push("");
      lines.push("--- visible text ---");
      lines.push((article.innerText || "").slice(0, 700));
      lines.push("");
      lines.push("--- markup ---");
      lines.push((article.outerHTML || "").slice(0, 50000));
      lines.push("");
    }

    var text = lines.join(String.fromCharCode(10));
    try {
      var link = document.createElement("a");
      link.href = URL.createObjectURL(new Blob([text], { type: "text/plain" }));
      link.download = "tallgrass-page-report.txt";
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      logLine("Saved tallgrass-page-report.txt to Downloads");
    } catch (e) {
      console.log(text);
      STATS.lastError = "Could not save the file — the report is in the console (F12).";
    }
    renderHud();
  }

  /* Comments and Messenger: removed.
   *
   * This file used to read the comment thread under a post, inject a Suggest
   * reply link into Facebook's own comment UI, scan the Messenger chat list,
   * draft a message in an open chat, and carry a reply queue in the panel.
   *
   * The dashboard stopped showing any of it in V32.6 - answering people is
   * work Facebook already carries, and a second place to do it was a second
   * place to check. What was left here was reading somebody's private messages
   * and the comments on their posts to send them where nothing could be seen,
   * which at review time is personal communications read for a feature with no
   * interface. The manifest now also excludes /messages outright, so none of
   * this code running is a thing that can come back by accident.
   *
   * The post extractor's own comment logic is NOT here and must stay:
   * isCommentArticle, findCommentBoundary, nonCommentArticles and
   * countOutsideComments are how a post is told apart from the comments under
   * it. Without them a comment gets read as the post body.
   */

  function hudPicker(labelText, options, current, onPick) {
    var picker = document.createElement("div");
    styleEl(picker, { display: "flex", alignItems: "center", gap: "0.35em",
                      marginTop: "0.65em", fontSize: "0.88em", color: "#9fc3b1" });
    var label = document.createElement("span");
    label.textContent = labelText;
    styleEl(label, { marginRight: "0.2em", whiteSpace: "nowrap" });
    picker.appendChild(label);
    options.forEach(function (n) {
      var choice = document.createElement("button");
      choice.textContent = String(n);
      var on = n === current;
      styleEl(choice, {
        flex: "1", padding: "0.35em 0", borderRadius: "6px", cursor: "pointer",
        fontSize: "0.95em", fontWeight: on ? "700" : "500",
        border: "1px solid " + (on ? "rgba(110,231,183,0.7)" : "rgba(110,231,183,0.2)"),
        background: on ? "rgba(52,211,153,0.22)" : "transparent",
        color: on ? "#6ee7b7" : "#7fa693"
      });
      choice.addEventListener("click", function () { onPick(n); renderHud(); });
      picker.appendChild(choice);
    });
    return picker;
  }

  /* How many posts a group, page or profile scan stops at, from the panel.
   *
   * The limit always existed, but only as a slider in the toolbar popup that
   * most people never open — the panel just showed "0 / 200" with no way to
   * change the 200. Same setting as that slider (maxPosts, with the time
   * ceiling scaled the same way), so the two always agree, and a change
   * applies to a scan already running.
   */
  var POST_TARGETS = [100, 200, 300];

  /* Any saved target becomes one of the choices on offer.
   *
   * Earlier builds offered 50 and 500 here and any multiple of 25 from 50 to
   * 500 on the popup slider, and that number is still sitting in storage for
   * everybody who picked one. It snaps to the nearest choice, the larger one
   * on a tie, so 50 reads as 100 and 500 as 300. Nothing saved, or nonsense,
   * is the default.
   */
  function snapPostTarget(n) {
    n = Number(n);
    if (!isFinite(n) || n <= 0) return DEFAULT_MAX_POSTS;
    var best = POST_TARGETS[0];
    for (var i = 1; i < POST_TARGETS.length; i++) {
      if (Math.abs(POST_TARGETS[i] - n) <= Math.abs(best - n)) best = POST_TARGETS[i];
    }
    return best;
  }

  /* Seconds of budget per post asked for.
   *
   * This was n / 20 - three seconds a post - and that is not survivable: one
   * step costs STEP_EVERY_MS (2.2s) and yields at most ONE new post, usually
   * well under one once duplicates, shells, comments and tall video posts come
   * out. So a 500-post scan was given 25 minutes for work that cannot be done
   * in under 18 even in the best case, and in practice it ran out at about
   * half - which is exactly how it was reported.
   *
   * Two steps per captured post is the honest figure, with the no-progress
   * timeout above as the thing that actually ends a scan that has gone wrong.
   * The clock is a backstop now, not the mechanism. */
  var SECONDS_PER_POST = (STEP_EVERY_MS / 1000) * 2;

  // Pure, and the only place the ceiling is worked out. Separate from the
  // setter below because the setter PERSISTS, and the two places that adopt a
  // target they were handed must not write it back — storage.onChanged fires on
  // every set, including one that changed nothing, so a setter calling itself
  // through it would never stop.
  function minutesFor(n) {
    return Math.max(5, Math.ceil(n * SECONDS_PER_POST / 60));
  }

  function setPostTarget(n) {
    n = snapPostTarget(n);
    maxPosts = n;
    maxMinutes = minutesFor(n);
    try { chrome.storage.local.set({ maxPosts: n, maxMinutes: maxMinutes }); } catch (e) {}
  }

  function hudButton(label, onClick) {
    var b = document.createElement("button");
    b.textContent = label;
    styleEl(b, {
      width: "100%", marginTop: "0.55em", padding: "0.65em", borderRadius: "8px",
      border: "1px solid rgba(110,231,183,0.4)", cursor: "pointer",
      background: "rgba(52,211,153,0.14)", color: "#6ee7b7",
      fontSize: "0.95em", fontWeight: "650"
    });
    b.addEventListener("click", onClick);
    return b;
  }

  function hudNote(text) {
    var note = document.createElement("div");
    note.textContent = text;
    styleEl(note, { marginTop: "0.4em", fontSize: "0.88em", color: "#9fc3b1" });
    return note;
  }

  /* saveMessengerReport and saveCommentReport were here: console tools for
   * debugging the chat and comment readers, which are gone. savePageReport
   * stays - it debugs the post extractor. */

  function renderHud() {
    if (!hud) return;
    syncQueueClock();
    /* Built off to the side and swapped in only if it changed.
     *
     * This runs after every pass and every send. Tearing the rows down and
     * putting identical ones back each time restyled and re-laid-out the
     * panel for nothing, on the same main thread Facebook is scrolling on.
     */
    var live = hudBody;
    hudBody = document.createElement("div");
    try {
      renderHudBody();
    } finally {
      var next = hudBody;
      hudBody = live;
      var html = typeof next.innerHTML === "string" ? next.innerHTML : null;
      if (html === null || html !== live.__tallgrassLast) {
        var kids = Array.prototype.slice.call(next.childNodes || next.children || []);
        live.textContent = "";
        for (var k = 0; k < kids.length; k++) live.appendChild(kids[k]);
        live.__tallgrassLast = html;
      }
    }
    var logText = STATS.log.length
      ? STATS.log.join("\n")
      : "Nothing captured yet.\nScan and walk away, or scroll to capture.";
    if (hudLog.textContent !== logText) hudLog.textContent = logText;

    var btnText = autoScrolling ? "Stop scanning" : "Scan and walk away";
    if (hudBtn.textContent !== btnText) {
      hudBtn.textContent = btnText;
      hudBtn.style.background = autoScrolling
        ? "rgba(224,122,95,0.92)" : "linear-gradient(135deg, #34d399, #10b981)";
      hudBtn.style.color = autoScrolling ? "#fff" : "#04150c";
    }
    if (scrollBtn) {
      var scrollText = scrollCapturing ? "Stop scroll capture" : "Scroll to capture";
      if (scrollBtn.textContent !== scrollText) {
        scrollBtn.textContent = scrollText;
        scrollBtn.style.background = scrollCapturing ? "rgba(224,122,95,0.92)" : "transparent";
        scrollBtn.style.color = scrollCapturing ? "#fff" : "#6ee7b7";
      }
    }
  }

  function renderHudBody() {

    // The reply queue was at the top here, whenever a scan was not running.

    /* What this page is, by its real name.
     *
     * This asked one question — group or not — and answered "Profile" to
     * everything else, so the home feed read as "Profile: Home feed" and a
     * Page as "Profile: <page name>". Wrong in the one place whose job is
     * telling you the panel understood where you are.
     */
    var source = detectSource();
    var KINDS = { group: "Group", page: "Page", profile: "Profile",
                  feed: "Home feed" };
    hudBody.appendChild(row(
      source ? (KINDS[source.kind] || source.kind) : "Page",
      source ? source.name.slice(0, 24) : "unsupported",
      source ? "#6ee7b7" : "#e07a5f"
    ));
    // Which dashboard this is feeding. Without it you can scan happily into
    // localhost while reading a hosted dashboard and never see your posts.
    /* No "Sending to <address>" row.
     *
     * The dashboard's address is fixed and configures itself; showing it on
     * every scan answered a question nobody was asking. If sending actually
     * fails, the error block says so and names the address then — which is
     * the only moment it is worth a line.
     */
    // This is how many posts are rendered right now, which is a handful at
    // any moment — labelling it "posts in this group" read as a claim about
    // the group's size, and "2" was plainly wrong as one.
    // Captured, and how many of those were new, in one line — shown once a
    // scan has captured something rather than as a column of zeros.
    if (autoScrolling || scrollCapturing || SEEN.size) {
      hudBody.appendChild(row(
        "Captured",
        SEEN.size + " / " + maxPosts + (STATS.added ? " · " + STATS.added + " new" : ""),
        SEEN.size >= maxPosts ? "#6ee7b7" : null
      ));
    }
    var gapText = gapWarning();
    if (gapText) hudBody.appendChild(hudNote(gapText));
    // The number after the slash, changeable right here. It used to be hidden
    // on Messenger, which had a picker of its own for chats; the extension no
    // longer runs there at all.
    hudBody.appendChild(hudPicker("Posts to scan:", POST_TARGETS, maxPosts, setPostTarget));

    /* Waiting, and where it would go.
     *
     * "Captured 7, nothing arrived" is two completely different faults wearing
     * one number, and the panel could not tell them apart:
     *
     *   waiting 7 — the posts were read and delivery is failing.
     *   waiting 0 — they were delivered, or were never captured, and the
     *               problem is upstream in the scan.
     *
     * Filed under is the other half. flush() refuses to send when it cannot
     * name the source, so a blank here IS the explanation for a queue that
     * never drains — and that state was previously invisible.
     *
     * Both are shown only when there is something to say, so a healthy scan
     * is not made noisier by diagnostics for a problem it does not have.
     *
     * "Something to say" used to be any post in the queue at all, which a
     * healthy scan has between every send: the two rows appeared after each
     * pass and vanished at each send four seconds later, and the panel
     * bounced the whole way through. Now it is an error, a page that cannot
     * be named, or posts that have sat unsent for QUEUE_STUCK_MS.
     */
    var stuck = queueStuck();
    if (stuck || (QUEUE.length && STATS.lastError)) {
      hudBody.appendChild(row(
        "Waiting to send", String(QUEUE.length),
        QUEUE.length >= 5 ? "#d9b45f" : null
      ));
    }
    if (stuck || STATS.lastError) {
      hudBody.appendChild(row(
        "Filed under",
        currentSourceId || "NOT IDENTIFIED",
        currentSourceId ? null : "#e07a5f"
      ));
    }

    if (autoScrolling) {
      var elapsed = Math.round((Date.now() - scanStartedAt) / 60000 * 10) / 10;
      hudBody.appendChild(row("Elapsed", elapsed + " / " + maxMinutes + " min"));
    }

    /* Deliberately no coverage percentage, no queue depth, no skip tally.
     *
     * They were instrumentation for my own debugging sitting in the middle
     * of the product, and they answered questions the user never asked. What
     * matters here is how many posts were captured and whether they reached
     * the dashboard; the coverage figure lives on the Groups page, where it
     * describes a source rather than a scan in progress.
     */
    var coverage = STATS.sent ? Math.round(STATS.withEngagement / STATS.sent * 100) : 0;
    if (STATS.sent >= 10 && coverage < 30) {
      hudBody.appendChild(row("⚠ engagement", "not reading on this page", "#d9b45f"));
    }

    // A finished scan should hand you the next action, not just stop.
    if (STATS.done && !autoScrolling) {
      var doneBox = document.createElement("div");
      doneBox.textContent = STATS.done;
      styleEl(doneBox, {
        marginTop: "0.65em", padding: "0.6em 0.75em", fontSize: "0.92em",
        color: "#6ee7b7", borderRadius: "8px",
        background: "rgba(52,211,153,0.12)",
        border: "1px solid rgba(110,231,183,0.35)"
      });
      hudBody.appendChild(doneBox);

      var ideas = document.createElement("button");
      ideas.textContent = "Write from this scan →";
      styleEl(ideas, {
        width: "100%", marginTop: "0.5em", padding: "0.7em", borderRadius: "8px",
        border: "1px solid rgba(110,231,183,0.4)", cursor: "pointer",
        background: "rgba(52,211,153,0.14)", color: "#6ee7b7",
        fontSize: "0.95em", fontWeight: "650"
      });
      ideas.addEventListener("click", function () {
        openDashboard("/write?source=" + encodeURIComponent(currentSourceId));
      });
      hudBody.appendChild(ideas);
    }

    /* Reading an open post's comments (testing, Phase 0 of reply drafting).
     *
     * Offered only while a post with comments is open — which is where you
     * are when you want it, and not in the way of a scan the rest of the time.
     */
    /* The Messenger panel and the "Save comments to Tallgrass" button were
     * here. Both read what people had written to the operator and sent it to
     * the dashboard, which has shown none of it since V32.6. */

    // Captures that cannot be sent are the worst silent failure in the
    // product: the counter climbs, everything looks healthy, and the
    // dashboard stays empty.
    if (STATS.lastError) {
      var errBox = document.createElement("div");
      errBox.textContent = STATS.lastError;
      styleEl(errBox, {
        margin: "0.6em 0 0", padding: "0.55em 0.7em", borderRadius: "8px",
        background: "rgba(224,122,95,0.16)",
        border: "1px solid rgba(224,122,95,0.4)",
        color: "#ffb59d", fontSize: "0.92em", lineHeight: "1.45"
      });
      hudBody.appendChild(errBox);
    } else if (STATS.queued > 0 && STATS.sent === 0 && stuck) {
      hudBody.appendChild(row("⚠ waiting to send", String(STATS.queued), "#d9b45f"));
    }
  }

  /* ------------------------------------------------------ wiring */

  chrome.storage.local.get(
    ["enabled", "maxPosts", "maxMinutes", "endpoint", "tallgrassScrollPending"],
    function (state) {
      enabled = state.enabled !== false;
      maxPosts = snapPostTarget(state.maxPosts);
      // Derived, never read back from storage.
      //
      // It is a pure function of the target, and the stored copy is whatever
      // the version that wrote it believed. Somebody who had already picked
      // 500 had 25 minutes saved against it - the too-tight figure this
      // release exists to correct - and reading that back would have kept the
      // bug for exactly the people who hit it.
      maxMinutes = minutesFor(maxPosts);
      endpointLabel = hostOf(state.endpoint || "http://localhost:5050");
      try { restorePending(state && state.tallgrassScrollPending); } catch (err) {}
      renderHud();
    }
  );

  chrome.storage.onChanged.addListener(function (changes) {
    if (changes.enabled) {
      enabled = changes.enabled.newValue !== false;
      if (!enabled && autoScrolling) stopAutoScroll("Capture turned off");
      if (!enabled && scrollCapturing) stopScrollCapture("Capture turned off.");
    }
    // The target carries its own time ceiling with it, here as on load, so a
    // change made in the popup cannot leave the two disagreeing.
    if (changes.maxPosts) {
      maxPosts = snapPostTarget(changes.maxPosts.newValue);
      maxMinutes = minutesFor(maxPosts);
    }
    if (changes.endpoint) endpointLabel = hostOf(changes.endpoint.newValue || "");
    /* The worker writes totalCaptured and lastCapture after every batch it
     * delivers, and this used to redraw the panel for each of those writes,
     * none of which it shows. */
    if (changes.enabled || changes.maxPosts || changes.endpoint) renderHud();
  });

  chrome.runtime.onMessage.addListener(function (message, _sender, sendResponse) {
    if (message.type === "OUTLIER_START") { startAutoScroll(); sendResponse({ ok: true }); }
    if (message.type === "OUTLIER_STOP")  {
      stopAutoScroll(null, "Stopped — " + SEEN.size + " posts captured");
      sendResponse({ ok: true });
    }
    if (message.type === "OUTLIER_SCROLL_START") { startScrollCapture(); sendResponse({ ok: true }); }
    if (message.type === "OUTLIER_SCROLL_STOP")  { stopScrollCapture(); sendResponse({ ok: true }); }
    if (message.type === "OUTLIER_SCAN")  { scanPosts(); flush(); sendResponse({ ok: true, stats: STATS }); }
    if (message.type === "OUTLIER_STATS") {
      sendResponse({
        ok: true,
        stats: STATS,
        scrolling: autoScrolling,
        scrollCapturing: scrollCapturing,
        captured: SEEN.size,
        gapWarning: gapWarning()
      });
    }
  });

  /* Capture only while a scan is running.
   *
   * This used to scan on every DOM mutation, so simply opening a group put
   * twenty-odd posts in the dashboard before Start had been pressed — and
   * the counter carried on climbing with nothing running, which looked
   * exactly like a runaway. Capture is an action the user takes, not
   * something that happens to them for visiting a page.
   *
   * The observer still runs, because auto-scroll depends on posts being read
   * as Facebook renders them, but it does nothing until a scan is live.
   */
  var scanTimer;
  new MutationObserver(function (mutations) {
    if (!autoScrolling) return;
    /* The panel's own redraw is not Facebook loading posts.
     *
     * renderHud rebuilds the panel, which lives in document.body, at the end
     * of every sweep. That woke this observer, which queued another sweep,
     * which redrew the panel: a scan that never paused, with each sweep
     * costing more as the feed grew. Only a change outside the panel counts.
     */
    if (hud && mutations && mutations.length) {
      var outside = false;
      for (var m = 0; m < mutations.length && !outside; m++) {
        if (!hud.contains(mutations[m].target)) outside = true;
      }
      if (!outside) return;
    }
    clearTimeout(scanTimer);
    scanTimer = setTimeout(scanPosts, 800);
  }).observe(document.body, { childList: true, subtree: true });

  // Separate from the scan observer. It reads inserted nodes immediately,
  // including ones Facebook removes before the next paint.
  if (typeof MutationObserver === "function") {
    scrollObserver = new MutationObserver(onScrollMutations);
    try {
      scrollObserver.observe(document.body || document.documentElement, {
        childList: true, subtree: true
      });
    } catch (err) { scrollObserver = null; }
  }
  ensureScrollIO();

  function leavePage() {
    persistScrollNow();
    try {
      chrome.runtime.sendMessage({ type: "OUTLIER_FLUSH_PENDING" }, function () {});
    } catch (err) {}
  }
  window.addEventListener("pagehide", leavePage);
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) persistScrollNow();
  });

  setInterval(flush, 4000);

  // Poll for orphaning even when idle, so a tab left open across an update
  // shows the reload prompt rather than looking alive but doing nothing.
  setInterval(function () {
    if (!contextAlive()) handleOrphaned();
  }, 5000);

  buildHud();

  /* On load, and whenever the group changes, show what page this is without
   * capturing anything from it. countPostsOnScreen only looks.
   */
  setTimeout(function () { countPostsOnScreen(); renderHud(); }, 1500);
  setInterval(function () {
    if (!autoScrolling) { countPostsOnScreen(); renderHud(); }
    // Quick respond links on an open post. Never allowed to break the tick.
    // injectQuickRespond, watchConversation and refreshReplyQueue ran here:
    // a Suggest reply link in Facebook's comment UI, a watcher for a reply
    // sent in an open chat, and the panel's reply queue. All removed.


  }, 2500);

  // Exposed for debugging against live Facebook: select a post in devtools and
  // run __outlier.extractBody($0) to see exactly what the extractors read.
  // Also what the offline fixture tests drive.
  window.__outlier = {
    detectSource: detectSource,
    looksLikePost: looksLikePost,
    classify: classify,
    ownQuery: ownQuery,
    findActionBar: findActionBar,
    isBelowBar: isBelowBar,
    extractBody: extractBody,
    extractAuthor: extractAuthor,
    extractPostSource: extractPostSource,
    isSponsoredOrSuggested: isSponsoredOrSuggested,
    looksLikePostChrome: looksLikePostChrome,
    isOnlyChrome: isOnlyChrome,
    isOwnerNotice: isOwnerNotice,
    readAudience: readAudience,
    parseAudience: parseAudience,
    findCommentBoundary: findCommentBoundary,
    textFromAlt: textFromAlt,
    sceneFromAlt: sceneFromAlt,
    isBareNamePart: isBareNamePart,
    isViewerName: isViewerName,
    // The learned set is cached for a minute, which is right during a scan and
    // wrong across tests that each stand up their own page.
    resetViewerNames: function () { VIEWER_NAMES = null; VIEWER_NAMES_AT = 0; },
    extractEngagement: extractEngagement,
    extractPostType: extractPostType,
    extractPermalink: extractPermalink,
    extractTimestamp: extractTimestamp,
    parseRelativeTime: parseRelativeTime,
    visibleText: visibleText,
    isDecoyText: isDecoyText,
    optional: optional,
    parseCount: parseCount,
    scanPosts: scanPosts,
    flush: flush,
    startScrollCapture: startScrollCapture,
    stopScrollCapture: stopScrollCapture,
    flushScrollNow: flushScrollNow,
    persistScrollNow: persistScrollNow,
    ingestInserted: function (node) {
      if (!scrollCapturing) return 0;
      var before = SEEN.size;
      onScrollMutations([{ addedNodes: node ? [node] : [], target: node }]);
      return SEEN.size - before;
    },
    scrollReport: scrollReport,
    pendingSnapshot: pendingSnapshot,
    lastPersisted: function () { return lastPersisted; },
    detectSource: detectSource,
    lastSource: function () { return lastKnownSource; },
    // The two halves of a scan step, and the switch between the driver that
    // runs while the tab is visible and the one that runs while it is not.
    // Exposed so the rule can actually be tested — that exactly one of them
    // is ever in charge, which is the whole correctness of running hidden.
    stepScroll: stepScroll,
    stepScan: stepScan,
    startAutoScroll: startAutoScroll,
    stopAutoScroll: stopAutoScroll,
    scanning: function () { return autoScrolling; },
    // Not in the UI — a developer tool belongs in the console, not in the
    // product. Run __outlier.savePageReport() if the extractors need
    // debugging against a real page.
    savePageReport: savePageReport,
    perf: function () { return PERF; },
    setPostTarget: setPostTarget,
    postLimits: function () { return { maxPosts: maxPosts, maxMinutes: maxMinutes }; },
    // A function, not the object: STATS is reassigned when the source
    // changes, so a captured reference goes stale and reads as all zeros.
    stats: function () { return STATS; },
    queue: function () { return QUEUE; }
  };
})();
