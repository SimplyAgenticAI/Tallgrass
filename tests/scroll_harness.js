/* Headless virtualized feed.
 *
 * Serves a Facebook-shaped feed, drives it in headless Chrome at several
 * scroll speeds, and prints captured / rendered / duplicates / gaps.
 * Nodes are added and removed the way a virtualized feed does, including a
 * pass back up the posts already seen. One run skips positions on purpose
 * so a gap has to be reported rather than invented as a capture.
 *
 * Run: node tests/scroll_harness.js
 */
var http = require("http");
var fs = require("fs");
var path = require("path");
var child = require("child_process");

var ROOT = path.join(__dirname, "..");
var HTML = fs.readFileSync(path.join(__dirname, "scroll_feed.html"));
var CONTENT = fs.readFileSync(path.join(ROOT, "extension", "content.js"));
var CHROME = process.env.CHROME || "/usr/bin/google-chrome";

function sleep(ms) {
  return new Promise(function (r) { setTimeout(r, ms); });
}

function serve() {
  return new Promise(function (resolve) {
    var server = http.createServer(function (req, res) {
      var url = req.url.split("?")[0];
      if (url === "/extension/content.js") {
        res.writeHead(200, { "Content-Type": "text/javascript" });
        res.end(CONTENT);
        return;
      }
      res.writeHead(200, { "Content-Type": "text/html" });
      res.end(HTML);
    });
    server.listen(0, "127.0.0.1", function () {
      resolve({ server: server, port: server.address().port });
    });
  });
}

function cdp(ws) {
  var next = 1;
  var pending = {};
  ws.addEventListener("message", function (ev) {
    var msg = JSON.parse(ev.data);
    if (msg.id && pending[msg.id]) {
      var done = pending[msg.id];
      delete pending[msg.id];
      if (msg.error) done.reject(new Error(JSON.stringify(msg.error)));
      else done.resolve(msg.result || {});
    }
  });
  return {
    send: function (method, params) {
      var id = next++;
      return new Promise(function (resolve, reject) {
        pending[id] = { resolve: resolve, reject: reject };
        ws.send(JSON.stringify({ id: id, method: method, params: params || {} }));
      });
    }
  };
}

async function waitForTarget(debugBase) {
  for (var i = 0; i < 50; i++) {
    try {
      var list = await fetch(debugBase + "/json/list").then(function (r) { return r.json(); });
      var page = (list || []).filter(function (t) {
        return t.type === "page" && t.webSocketDebuggerUrl;
      })[0];
      if (page) return page;
    } catch (err) { /* chrome is still booting */ }
    await sleep(100);
  }
  throw new Error("headless Chrome did not open a page");
}

async function runOnce(client, pageUrl, spec) {
  await client.send("Page.navigate", { url: pageUrl + "?run=" + encodeURIComponent(spec.name) });
  var result = await client.send("Runtime.evaluate", {
    expression: "(async function () {\n" +
      "  for (var i = 0; i < 50; i++) {\n" +
      "    if (window.__runVirtual && window.__outlier && window.__outlier.startScrollCapture) break;\n" +
      "    await new Promise(function (r) { setTimeout(r, 100); });\n" +
      "  }\n" +
      "  if (!window.__runVirtual) throw new Error('page did not boot');\n" +
      "  return await window.__runVirtual(" + JSON.stringify(spec) + ");\n" +
      "})()",
    awaitPromise: true,
    returnByValue: true
  });
  if (result.exceptionDetails) {
    throw new Error(spec.name + ": " + JSON.stringify(result.exceptionDetails));
  }
  return result.result && result.result.value;
}

function line(cells) {
  return cells.map(function (c, i) {
    var s = String(c);
    var w = [22, 10, 10, 12, 8][i] || 10;
    while (s.length < w) s += " ";
    return s;
  }).join("");
}

async function main() {
  var served = await serve();
  var debugPort = 9334;
  var userDir = fs.mkdtempSync("/tmp/tallgrass-scroll-");
  var pageUrl = "http://127.0.0.1:" + served.port + "/groups/growth";
  var chrome = child.spawn(CHROME, [
    "--headless=new",
    "--no-sandbox",
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--remote-debugging-port=" + debugPort,
    "--user-data-dir=" + userDir,
    pageUrl
  ], { stdio: "ignore" });

  var rows = [];
  var failed = false;
  try {
    var target = await waitForTarget("http://127.0.0.1:" + debugPort);
    var ws = new WebSocket(target.webSocketDebuggerUrl);
    await new Promise(function (resolve, reject) {
      ws.addEventListener("open", resolve);
      ws.addEventListener("error", reject);
    });
    var client = cdp(ws);
    await client.send("Page.enable");
    await client.send("Runtime.enable");

    var skip = {};
    for (var s = 21; s <= 25; s++) skip[s] = true;
    var specs = [
      { name: "30/s", perSec: 30, total: 80, back: 15 },
      { name: "120/s", perSec: 120, total: 80, back: 15 },
      { name: "burst", perSec: 600, burst: true, total: 80, back: 15 },
      { name: "120/s with gaps", perSec: 120, total: 80, back: 15, skip: skip }
    ];
    for (var i = 0; i < specs.length; i++) {
      var row = await runOnce(client, pageUrl, specs[i]);
      rows.push(row);
      var expectGaps = specs[i].skip ? Object.keys(specs[i].skip).length : 0;
      var expectRendered = (specs[i].total || 80) - expectGaps;
      if (row.captured !== expectRendered || row.rendered !== expectRendered ||
          row.duplicates !== 15 || row.gaps !== expectGaps ||
          row.uploaded !== expectRendered || row.duplicateUploads !== 0) {
        failed = true;
      }
    }
    ws.close();
  } finally {
    chrome.kill("SIGKILL");
    served.server.close();
  }

  console.log(line(["run", "rendered", "captured", "duplicates", "gaps"]));
  rows.forEach(function (row) {
    console.log(line([row.name, row.rendered, row.captured, row.duplicates, row.gaps]));
    if (row.warning) console.log("  " + row.warning);
  });
  if (failed || rows.length !== 4) {
    console.log("HARNESS FAILURE");
    console.log(JSON.stringify(rows, null, 2));
    process.exit(1);
  }
  console.log("fast scroll harness holds up");
}

main().catch(function (err) {
  console.error(err && err.stack || err);
  process.exit(1);
});
