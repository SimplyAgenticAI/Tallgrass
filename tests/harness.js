/* Shared test harness: a DOM stub good enough to load content.js and
 * exercise its real exported functions.
 *
 * The tests used to slice content.js by text markers and eval the
 * fragments. That is how a hundred and fifty duplicated lines hid in the
 * file for days -- the tests were reading a substring, not the module the
 * browser runs. Everything now loads the actual file.
 */
var path = require("path");
var SRC = path.join(__dirname, "..", "extension", "content.js");

function makeDoc() {
  var all = [];

  function el(tag) {
    var e = {
      tagName: String(tag).toUpperCase(), attrs: {}, children: [],
      parentElement: null, style: {}, _text: "", clicked: 0, onClick: null
    };
    e.setAttribute = function (k, v) { e.attrs[k] = String(v); };
    e.getAttribute = function (k) {
      return e.attrs[k] === undefined ? null : e.attrs[k];
    };
    e.hasAttribute = function (k) { return e.attrs[k] !== undefined; };
    e.appendChild = function (c) {
      c.parentElement = e; e.children.push(c); all.push(c); return c;
    };
    // Placed among its siblings, and in document order right after `ref` —
    // injected controls must not read as coming at the end of the page.
    e.insertBefore = function (c, ref) {
      var at = ref ? e.children.indexOf(ref) : -1;
      c.parentElement = e;
      if (at < 0) { e.children.push(c); all.push(c); return c; }
      e.children.splice(at, 0, c);
      all.splice(all.indexOf(ref), 0, c);
      return c;
    };
    e.addEventListener = function () {};
    e.click = function () { e.clicked += 1; if (e.onClick) e.onClick(); };
    Object.defineProperty(e, "textContent", {
      get: function () {
        var kids = e.children.map(function (c) { return c.textContent; }).join(" ");
        return (e._text + " " + kids).trim();
      },
      // As in a browser: setting it replaces the children too. Without that a
      // panel redraw here piled new rows on top of the old ones.
      set: function (v) { e._text = String(v); e.children.length = 0; }
    });
    Object.defineProperty(e, "innerText", {
      get: function () { return e.textContent; },
      set: function (v) { e._text = String(v); }
    });
    // Enough serialization to tell one subtree from another: tag, attributes,
    // inline style, own text and children. A browser's is fuller; what
    // content.js compares is only whether two of them differ.
    Object.defineProperty(e, "innerHTML", {
      get: function () {
        return e.children.map(function (c) {
          return "<" + c.tagName + " " + JSON.stringify(c.attrs) + " " +
                 JSON.stringify(c.style) + ">" + c._text + c.innerHTML + "</>";
        }).join("");
      }
    });
    e.descendants = function () {
      return e.children.reduce(function (acc, c) {
        return acc.concat([c], c.descendants());
      }, []);
    };
    // Selector support matching what content.js actually uses, including
    // the substring form ([aria-label*="Messenger" i]) -- without it this
    // harness silently passes selectors it cannot evaluate.
    e.matchesSel = function (sel) {
      return String(sel).split(",").some(function (part) {
        part = part.trim();
        var m = part.match(
          /^([a-zA-Z][a-zA-Z0-9]*)?(?:\[([^\]~^$*|=]+)(?:([~^$*|]?=)"([^"]*)")?(\s+i)?\])?$/
        );
        if (!m || (!m[1] && !m[2])) { return false; }
        if (m[1] && e.tagName !== m[1].toUpperCase()) { return false; }
        if (m[2]) {
          var v = e.getAttribute(m[2].trim());
          if (v === null) { return false; }
          if (m[4] !== undefined) {
            var want = m[4], have = v;
            if (m[5]) { want = want.toLowerCase(); have = have.toLowerCase(); }
            if (m[3] === "*=") { return have.indexOf(want) !== -1; }
            return have === want;
          }
        }
        return true;
      });
    };
    e.querySelectorAll = function (sel) {
      return e.descendants().filter(function (d) { return d.matchesSel(sel); });
    };
    e.querySelector = function (sel) { return e.querySelectorAll(sel)[0] || null; };
    e.closest = function (sel) {
      var n = e;
      while (n) {
        if (n.matchesSel && n.matchesSel(sel)) { return n; }
        n = n.parentElement;
      }
      return null;
    };
    e.contains = function (other) {
      var n = other;
      while (n) { if (n === e) { return true; } n = n.parentElement; }
      return false;
    };
    e.compareDocumentPosition = function (other) {
      return all.indexOf(other) > all.indexOf(e) ? 4 : 0;   // FOLLOWING
    };
    e.getBoundingClientRect = function () {
      return { top: 0, left: 0, width: 600, height: 400, bottom: 400, right: 600 };
    };
    e.remove = function () {};
    all.push(e);
    return e;
  }

  return { el: el, all: all };
}

/* A page of Facebook-shaped articles. */
function buildPage(specs) {
  var D = makeDoc();
  var root = D.el("div");

  specs.forEach(function (spec, i) {
    var art = D.el("div");
    art.setAttribute("role", "article");

    var head = D.el("a");
    head.setAttribute("role", "link");
    head.textContent = spec.author || ("Author Person " + i);
    art.appendChild(head);

    var body = D.el("div");
    body.setAttribute("dir", "auto");
    body.textContent = spec.body;
    art.appendChild(body);

    if (spec.seeMore) {
      var more = D.el("div");
      more.setAttribute("role", "button");
      more.textContent = "See more";
      // sticky = a control that survives the click. The V3.6 killer.
      if (!spec.sticky) { more.onClick = function () { more._text = ""; }; }
      art.appendChild(more);
    }

    // Post media sits above the action bar, and must be CREATED before it
    // too — document order in this stub is creation order, which is what
    // isBelowBar compares.
    if (spec.image) {
      var img = D.el("img");
      img.setAttribute("src", spec.image);
      img.src = spec.image;                     // the property, as a real img has
      if (spec.alt) { img.setAttribute("alt", spec.alt); }
      img.naturalWidth = 800;
      img.naturalHeight = 600;
      art.appendChild(img);
    }

    // A reel or video post: the still frame lives in the poster ATTRIBUTE of
    // a <video>, not in an <img>, so it has to be created here — above the
    // action bar, like the real thing — for isBelowBar to see it correctly.
    if (spec.video) {
      var vid = D.el("video");
      vid.setAttribute("poster", spec.video);
      art.appendChild(vid);
    }

    var counts = D.el("div");
    counts.setAttribute("aria-label", spec.likes + " reactions");
    art.appendChild(counts);

    // Real posts expose a Share control and a tally; a fixture without them
    // is the "no signals" case, which must still be captured.
    if (!spec.bare) {
      var share = D.el("div");
      share.setAttribute("aria-label", "Send this to friends or post it on your profile");
      art.appendChild(share);
      var tally = D.el("div");
      tally.setAttribute("aria-label", "12 comments");
      art.appendChild(tally);
    }

    var bar = D.el("div");
    bar.setAttribute("role", "button");
    bar.setAttribute("aria-label", "Like");
    bar.textContent = "Like Comment Share";
    art.appendChild(bar);

    root.appendChild(art);
  });

  return { doc: D, root: root };
}

/* -------------------------------------------------------------- harness -- */

function runScan(page, urlPath, opts) {
  var stored = { enabled: true, endpoint: "https://dash.test", apiKey: "olk_x" };
  if (opts && opts.pending) stored.tallgrassScrollPending = opts.pending;
  if (opts && opts.maxPosts) { stored.maxPosts = opts.maxPosts; }
  // A ceiling an older build saved. It must NOT be adopted — it is derived
  // from the target now, and the stale copy is the too-tight figure that made
  // a 500-post scan stop at about 250.
  if (opts && opts.maxMinutes) { stored.maxMinutes = opts.maxMinutes; }

  global.chrome = {
    runtime: {
      getManifest: function () { return { version: "0.27.0" }; },
      lastError: null, id: "x",
      sendMessage: function (m, cb) {
        // opts.reply lets a test answer a capture the way the dashboard would
        // — a refusal, or an acceptance that stored less than it was sent.
        // Recorded, so a test can count how many times a batch was offered.
        global.__testSends = (global.__testSends || []).concat([m]);
        var reply = (opts && opts.reply) || null;
        if (typeof reply === "function") { reply = reply(m); }
        if (cb) { cb(reply || { ok: true, new: (m.posts || []).length }); }
      },
      onMessage: { addListener: function () {} },
      // The port a scan opens so the service worker can step it while the tab
      // is hidden, where page timers are throttled to a crawl. Recorded rather
      // than stubbed away so a test can drive the worker's side of it.
      connect: function (info) {
        var port = {
          name: info && info.name,
          messages: [],
          handlers: [],
          disconnected: false,
          postMessage: function (m) { port.messages.push(m); },
          disconnect: function () { port.disconnected = true; },
          onMessage: { addListener: function (fn) { port.handlers.push(fn); } },
          onDisconnect: { addListener: function () {} },
          // What the worker would send.
          send: function (type) {
            port.handlers.forEach(function (fn) { fn({ type: type }); });
          }
        };
        global.__testScanPort = port;
        return port;
      }
    },
    storage: {
      local: {
        get: function (keys, cb) { cb(stored); },
        set: function (o, cb) { Object.assign(stored, o); if (cb) { cb(); } },
        remove: function (keys, cb) {
          var list = Array.isArray(keys) ? keys : [keys];
          list.forEach(function (k) { delete stored[k]; });
          if (cb) cb();
        }
      },
      onChanged: { addListener: function () {} }
    },
    alarms: { create: function () {}, onAlarm: { addListener: function () {} } },
    permissions: { contains: function (o, cb) { cb(true); } }
  };

  global.document = {
    title: "Audience Growth Lab | Facebook",
    body: page.root, documentElement: page.root, readyState: "complete",
    // Whether the tab is in the background. Real, because a scan is driven
    // from a different place depending on it.
    hidden: false,
    createElement: page.doc.el,
    createElementNS: function (ns, t) { return page.doc.el(t); },
    querySelector: function (s) { return page.root.querySelector(s); },
    querySelectorAll: function (s) { return page.root.querySelectorAll(s); },
    // Elements set an id by property (el.id = "x") as often as by attribute,
    // so both are checked — a lookup that only read attributes would report
    // "no HUD here" every time and the duplicate guard would never fire.
    getElementById: function (id) {
      var all = (page.doc && page.doc.all) || [];
      for (var i = 0; i < all.length; i++) {
        var el = all[i];
        if (el.id === id) return el;
        if (el.getAttribute && el.getAttribute("id") === id) return el;
      }
      return null;
    },
    addEventListener: function () {}, removeEventListener: function () {}
  };

  global.location = new URL("https://www.facebook.com" + urlPath);
  global.window = {
    location: global.location, innerWidth: 1440, innerHeight: 900,
    scrollY: 0, scrollX: 0,
    matchMedia: function () {
      return { matches: false, addEventListener: function () {} };
    },
    addEventListener: function () {}, removeEventListener: function () {},
    dispatchEvent: function () {}, scrollTo: function () {},
    // Counted and remembered: which driver moved the page, and whether it
    // asked for a smooth scroll that a hidden tab would never animate.
    scrollBy: (function () {
      function scrollBy(opts) {
        scrollBy.calls += 1;
        scrollBy.last = opts || {};
      }
      scrollBy.calls = 0;
      scrollBy.last = null;
      return scrollBy;
    })(),
    getComputedStyle: function () { return {}; }
  };
  global.navigator = {
    clipboard: { writeText: function () { return Promise.resolve(); } }
  };
  global.MutationObserver = function () {
    return { observe: function () {}, disconnect: function () {} };
  };
  global.ResizeObserver = global.MutationObserver;
  global.IntersectionObserver = global.MutationObserver;
  global.requestAnimationFrame = function (fn) { return setTimeout(fn, 0); };
  global.CustomEvent = function (t, o) { this.type = t; Object.assign(this, o); };
  global.Node = { DOCUMENT_POSITION_FOLLOWING: 4 };
  global.URL = URL;
  global.matchMedia = global.window.matchMedia;

  delete require.cache[require.resolve(SRC)];
  require(SRC);
  return global.window.__outlier;
}

/* ---------------------------------------------------------------- tests -- */


module.exports = { makeDoc: makeDoc, buildPage: buildPage, runScan: runScan, SRC: SRC };
