/* Scroll to capture.
 *
 * Scan mode re-reads the mounted feed on a timer. Facebook removes posts as
 * they leave the viewport, so this mode reads a node when it is inserted,
 * dedupes it if it comes back, and keeps the unsent batch in extension
 * storage. Gaps in aria-posinset are reported. They are not papered over.
 *
 * Run: node tests/scroll.test.js
 */
var H = require("./harness");

var FAILURES = [];
function check(name, got, want) {
  if (arguments.length === 2) want = true;
  var ok = JSON.stringify(got) === JSON.stringify(want);
  console.log((ok ? "  ok   " : " FAIL  ") + name +
    (ok ? "" : "   got " + JSON.stringify(got) + ", want " + JSON.stringify(want)));
  if (!ok) FAILURES.push(name);
}

function specs(n, offset) {
  var out = [];
  for (var i = 0; i < n; i++) {
    var k = (offset || 0) + i + 1;
    out.push({
      author: "Author Person " + k,
      body: "Scroll post number " + k + " with enough caption text to keep.",
      likes: 10 + k
    });
  }
  return out;
}

function tag(page, positions) {
  var arts = page.root.children.filter(function (el) {
    return el.getAttribute && el.getAttribute("role") === "article";
  });
  arts.forEach(function (art, i) {
    var n = positions ? positions[i] : (i + 1);
    art.setAttribute("aria-posinset", String(n));
    var link = page.doc.el("a");
    link.setAttribute("href", "/groups/growth/posts/" + (5000 + n));
    link.textContent = n + "h";
    art.appendChild(link);
  });
  return arts;
}

function detach(art) {
  var parent = art.parentElement;
  if (parent && parent.children) {
    var at = parent.children.indexOf(art);
    if (at >= 0) parent.children.splice(at, 1);
  }
  art.parentElement = null;
  art.isConnected = false;
}

console.log("nothing is captured until scroll mode is started");
var idlePage = H.buildPage(specs(2));
tag(idlePage);
var idle = H.runScan(idlePage, "/groups/growth");
idle.ingestInserted(idlePage.root.children[0]);
check("queue stays empty", idle.queue().length, 0);
check("nothing seen", idle.scrollReport().captured, 0);

console.log("posts already on screen are read when the mode starts");
idle.startScrollCapture();
check("both posts captured", idle.scrollReport().captured, 2);
check("marked as scroll", idle.pendingSnapshot().posts[0].post.capture_mode, "scroll");
check("no gaps when positions are contiguous", idle.scrollReport().gaps, 0);

console.log("a node removed before the callback still counts, and coming back does not");
var fastPage = H.buildPage(specs(4));
var fastArts = tag(fastPage);
var fast = H.runScan(fastPage, "/groups/growth");
fast.startScrollCapture();
check("started from the mounted feed", fast.scrollReport().captured, 4);
fastArts.forEach(detach);
// New elements, same permalinks, already detached. This is scroll-back.
fastArts.forEach(function (art) {
  var copy = fastPage.doc.el("div");
  copy.setAttribute("role", "article");
  copy.setAttribute("aria-posinset", art.getAttribute("aria-posinset"));
  art.children.forEach(function (child) { copy.appendChild(child); });
  detach(copy);
  fast.ingestInserted(copy);
});
check("scroll-back does not add posts", fast.scrollReport().captured, 4);
check("each return is counted as a duplicate", fast.scrollReport().duplicates, 4);
check("the buffer does not grow a second copy", fast.pendingSnapshot().posts.length, 4);

console.log("holes in aria-posinset are flagged, not filled");
var gapPage = H.buildPage(specs(3));
tag(gapPage, [1, 2, 4]);
var gaps = H.runScan(gapPage, "/groups/growth");
gaps.startScrollCapture();
check("three rendered posts captured", gaps.scrollReport().captured, 3);
check("one position was never rendered", gaps.scrollReport().gaps, 1);
check("that position is 3", gaps.scrollReport().missing, [3]);
check("the warning names the hole",
  gaps.scrollReport().warning.indexOf("Feed position 3 was not rendered") !== -1);
check("and does not promise the missing post",
  gaps.scrollReport().warning.indexOf("were missed") !== -1 ||
  gaps.scrollReport().warning.indexOf("was missed") !== -1);

console.log("a burst of detached inserts is buffered and uploaded in batches");
global.__testSends = [];
var burstPage = H.buildPage(specs(30));
var burstArts = tag(burstPage, null);
var burst = H.runScan(burstPage, "/groups/growth");
// Capture only via insertion of detached nodes, not via the mounted pass.
burstArts.forEach(detach);
burst.startScrollCapture();
check("an empty feed captures nothing by itself", burst.scrollReport().captured, 0);
burstArts.forEach(function (art) { burst.ingestInserted(art); });
burst.flushScrollNow();
var sizes = (global.__testSends || []).filter(function (m) {
  return m.type === "OUTLIER_CAPTURE";
}).map(function (m) { return m.posts.length; });
check("batches of 25 then the remainder", sizes, [25, 5]);
check("all 30 counted once", burst.scrollReport().captured, 30);
check("every uploaded post is scroll mode",
  (global.__testSends || []).every(function (m) {
    return (m.posts || []).every(function (p) { return p.capture_mode === "scroll"; });
  }));

console.log("unsent posts survive a new page load and are not captured twice");
var keepPage = H.buildPage(specs(1));
tag(keepPage, [7]);
var keep = H.runScan(keepPage, "/groups/growth");
keep.startScrollCapture();
keep.persistScrollNow();
var snap = keep.pendingSnapshot();
check("the snapshot has the post", snap.posts.length, 1);
check("and the id to dedupe with", snap.seenIds.length > 0);
global.__testSends = [];
var reloaded = H.runScan(H.buildPage([]), "/groups/growth", { pending: snap });
var resent = (global.__testSends || []).filter(function (m) {
  return m.type === "OUTLIER_CAPTURE";
});
check("reload flushes the saved post", resent.length > 0 && resent[0].posts.length === 1);
var before = reloaded.scrollReport().captured;
reloaded.startScrollCapture();
var backPage = H.buildPage(specs(1));
tag(backPage, [7]);
var back = backPage.root.children[0];
detach(back);
reloaded.ingestInserted(back);
check("the reloaded post is not captured again", reloaded.scrollReport().captured, before);
check("the return is a duplicate", reloaded.scrollReport().duplicates >= 1);

console.log("scan mode still tags its own posts and does not start scroll mode");
var scanPage = H.buildPage(specs(2));
var scan = H.runScan(scanPage, "/groups/growth");
check("idle scan queue", scan.queue().length, 0);
scan.scanPosts();
check("scan captured both", scan.queue().length, 2);
check("scan mode field", scan.queue()[0].capture_mode, "scan");
check("scroll mode stayed off", scan.scrollReport().scrollCapturing, false);

console.log();
if (FAILURES.length) {
  console.log(FAILURES.length + " FAILURES");
  process.exit(1);
}
console.log("scroll to capture holds up");
process.exit(0);
