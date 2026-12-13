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
var net = require("net");
var crypto = require("crypto");

var ROOT = path.join(__dirname, "..");
var HTML = fs.readFileSync(path.join(__dirname, "scroll_feed.html"));
var CONTENT = fs.readFileSync(path.join(ROOT, "extension", "content.js"));
function findChrome() {
  var listed = [];
  if (process.env.CHROME) listed.push(process.env.CHROME);
  listed.push(
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium-browser",
    "/usr/bin/chromium",
    "/opt/google/chrome/chrome"
  );
  for (var i = 0; i < listed.length; i++) {
    try {
      if (listed[i] && fs.existsSync(listed[i])) return listed[i];
    } catch (err) { /* try the next path */ }
  }
  return null;
}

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

/* A tiny websocket client.
 *
 * CI runs this file on Node 20, which has no global WebSocket. Node 22 does.
 * Chrome's debugging port only speaks websockets, so the handshake and the
 * frames live here rather than in a dependency the rest of the suite does
 * not use.
 */
function wsFrame(data, opcode) {
  var payload = Buffer.isBuffer(data) ? data : Buffer.from(String(data));
  var op = opcode == null ? 0x1 : opcode;
  var head;
  if (payload.length < 126) {
    head = Buffer.alloc(2);
    head[1] = 0x80 | payload.length;
  } else if (payload.length < 65536) {
    head = Buffer.alloc(4);
    head[1] = 0x80 | 126;
    head.writeUInt16BE(payload.length, 2);
  } else {
    head = Buffer.alloc(10);
    head[1] = 0x80 | 127;
    head.writeUInt32BE(payload.length, 6);
  }
  head[0] = 0x80 | op;
  var mask = crypto.randomBytes(4);
  var masked = Buffer.alloc(payload.length);
  for (var i = 0; i < payload.length; i++) masked[i] = payload[i] ^ mask[i % 4];
  return Buffer.concat([head, mask, masked]);
}

function openWebSocket(wsUrl) {
  var parsed = new URL(wsUrl);
  return new Promise(function (resolve, reject) {
    var socket = net.connect(Number(parsed.port) || 80, parsed.hostname);
    var listeners = {};
    var buf = Buffer.alloc(0);
    var upgraded = false;
    var settled = false;
    function emit(type, ev) {
      (listeners[type] || []).forEach(function (fn) { fn(ev); });
    }
    function fail(err) {
      if (!settled) {
        settled = true;
        reject(err);
      }
      emit("error", err);
      socket.destroy();
    }
    var api = {
      addEventListener: function (type, fn) {
        (listeners[type] || (listeners[type] = [])).push(fn);
      },
      send: function (text) { socket.write(wsFrame(text)); },
      close: function () { try { socket.end(); } catch (err) {} }
    };
    socket.on("error", fail);
    socket.on("connect", function () {
      var key = crypto.randomBytes(16).toString("base64");
      socket.write(
        "GET " + (parsed.pathname || "/") + (parsed.search || "") + " HTTP/1.1\r\n" +
        "Host: " + parsed.host + "\r\n" +
        "Upgrade: websocket\r\n" +
        "Connection: Upgrade\r\n" +
        "Sec-WebSocket-Key: " + key + "\r\n" +
        "Sec-WebSocket-Version: 13\r\n\r\n"
      );
    });
    socket.on("data", function (chunk) {
      buf = Buffer.concat([buf, chunk]);
      if (!upgraded) {
        var split = buf.indexOf("\r\n\r\n");
        if (split < 0) return;
        var head = buf.slice(0, split).toString("utf8");
        buf = buf.slice(split + 4);
        if (head.indexOf("101") < 0) {
          fail(new Error("Chrome refused the debugging socket"));
          return;
        }
        upgraded = true;
        settled = true;
        resolve(api);
        emit("open", {});
      }
      while (buf.length >= 2) {
        var op = buf[0] & 0x0f;
        var masked = buf[1] & 0x80;
        var len = buf[1] & 0x7f;
        var offset = 2;
        if (len === 126) {
          if (buf.length < 4) return;
          len = buf.readUInt16BE(2);
          offset = 4;
        } else if (len === 127) {
          if (buf.length < 10) return;
          len = buf.readUInt32BE(6);
          offset = 10;
        }
        if (masked) {
          if (buf.length < offset + 4) return;
          offset += 4;
        }
        if (buf.length < offset + len) return;
        var payload = Buffer.from(buf.slice(offset - (masked ? 4 : 0), offset + len));
        var maskKey = masked ? buf.slice(offset - 4, offset) : null;
        buf = buf.slice(offset + len);
        if (maskKey) {
          var body = payload.slice(4);
          for (var i = 0; i < body.length; i++) body[i] ^= maskKey[i % 4];
          payload = body;
        }
        if (op === 0x8) { socket.end(); return; }
        if (op === 0x9) { socket.write(wsFrame(payload, 0xA)); continue; }
        if (op === 0x1) emit("message", { data: payload.toString("utf8") });
      }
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

function debugBases(port, userDir) {
  var bases = ["http://127.0.0.1:" + port];
  try {
    var active = fs.readFileSync(path.join(userDir, "DevToolsActivePort"), "utf8");
    var heard = parseInt(String(active).split("\n")[0], 10);
    if (heard && heard !== port) bases.unshift("http://127.0.0.1:" + heard);
  } catch (err) { /* file appears once Chrome has bound the port */ }
  return bases;
}

async function waitForTarget(port, userDir, chrome) {
  var deadline = Date.now() + 20000;
  var lastErr = "debug port not open";
  while (Date.now() < deadline) {
    var bases = debugBases(port, userDir);
    for (var i = 0; i < bases.length; i++) {
      try {
        var list = await fetch(bases[i] + "/json/list").then(function (r) { return r.json(); });
        var page = (list || []).filter(function (t) {
          return t.type === "page" && t.webSocketDebuggerUrl;
        })[0];
        if (page) return page;
        lastErr = "debug port up, no page yet";
      } catch (err) {
        lastErr = (err && err.message) ? err.message : String(err);
      }
    }
    await sleep(200);
  }
  var gone = chrome.exited ? chrome.exited() : null;
  var detail = chrome.stderrText ? chrome.stderrText() : "";
  throw new Error("headless Chrome did not open a page"
    + (gone ? " (exited " + JSON.stringify(gone) + ")" : "")
    + "\nlast: " + lastErr
    + (detail ? "\n" + detail.slice(-1500) : ""));
}

function launchChrome(bin, port, userDir) {
  var errChunks = [];
  var proc = child.spawn(bin, [
    "--headless=new",
    "--ozone-platform=headless",
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-background-networking",
    "--remote-debugging-address=127.0.0.1",
    "--remote-debugging-port=" + port,
    "--remote-allow-origins=*",
    "--user-data-dir=" + userDir,
    "about:blank"
  ], {
    env: Object.assign({}, process.env, { HOME: userDir }),
    stdio: ["ignore", "ignore", "pipe"]
  });
  var exited = null;
  proc.on("exit", function (code, signal) { exited = { code: code, signal: signal }; });
  proc.on("error", function (err) { exited = { error: String(err && err.message || err) }; });
  if (proc.stderr) {
    proc.stderr.on("data", function (buf) {
      errChunks.push(buf);
      var total = 0;
      for (var i = 0; i < errChunks.length; i++) total += errChunks[i].length;
      while (total > 8000 && errChunks.length) total -= errChunks.shift().length;
    });
  }
  proc.exited = function () { return exited; };
  proc.stderrText = function () { return Buffer.concat(errChunks).toString("utf8"); };
  return proc;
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
  var bin = findChrome();
  if (!bin) throw new Error("no Chrome or Chromium binary on PATH");
  var chrome = launchChrome(bin, debugPort, userDir);

  var rows = [];
  var failed = false;
  try {
    var target = await waitForTarget(debugPort, userDir, chrome);
    var ws = await openWebSocket(target.webSocketDebuggerUrl);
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
