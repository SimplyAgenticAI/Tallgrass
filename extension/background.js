/* Service worker — the only thing that talks to the dashboard.
 * Content scripts hand batches here so the cross-origin POST happens from an
 * extension context rather than from facebook.com.
 */

/* Where this copy of the extension came from.
 *
 * The dashboard builds the zip, so it stamps its own origin in here on the way
 * out — the download from tallgrass.example already knows to talk to
 * tallgrass.example. Nobody types a URL, and a hosted install never sits there
 * pointing at a localhost that was never running.
 *
 * The literal below is the development default and is rewritten verbatim by
 * download_extension() in app.py; the marker is what it matches on, so don't
 * reformat this line.
 */
const DEFAULT_ENDPOINT = "http://localhost:5050"; /*@@TALLGRASS_HOME@@*/

/* The account key, stamped in alongside the origin.
 *
 * You were signed in when you downloaded this, so the server minted a key and
 * baked it in. There is nothing to copy and nothing to paste — the extension
 * works the moment Chrome loads it. Left empty in the repo copy and in the
 * shareable zip, which deliberately carries no credentials.
 */
const DEFAULT_API_KEY = ""; /*@@TALLGRASS_KEY@@*/

function toOrigin(url) {
  try {
    return new URL(url).origin;
  } catch (error) {
    return String(url || "").replace(/\/+$/, "");
  }
}

async function getEndpoint() {
  const stored = await chrome.storage.local.get(["endpoint"]);
  // Normalised to an origin: a pasted page URL such as ".../pricing" would
  // otherwise produce ".../pricing/api/capture" and 404 on every batch.
  return toOrigin(stored.endpoint || DEFAULT_ENDPOINT);
}

// The dashboard is multi-account now, so a capture has to say whose it is.
// The key is a bearer token: it is the only credential the extension holds.
async function getApiKey() {
  const stored = await chrome.storage.local.get(["apiKey"]);
  const existing = (stored.apiKey || "").trim();
  if (existing) return existing;

  // Nothing stored — go through the shared refresh, so a cold start holding
  // several batches cannot mint several keys at once.
  return await refreshKey();
}

/* Get a key without the user doing anything.
 *
 * They are already signed in to the dashboard in this browser, and this
 * extension holds a host permission for that origin — so it can make the
 * request itself, with the session cookie, and store the result. There is
 * nothing to copy, nothing to paste, and no "no account key set" to hit.
 *
 * The custom header is what stops a web page doing the same: a page cannot
 * send it cross-origin without a CORS preflight, and the route sends no
 * Access-Control-Allow-Origin, so the browser refuses the response. An
 * extension with host permissions is exempt from CORS, which is the
 * asymmetry this relies on.
 */
async function fetchKeyFromDashboard() {
  const endpoint = await getEndpoint();
  if (!endpoint) return "";

  try {
    /* Present the key we already hold.
     *
     * Keys are stored hashed, so the dashboard cannot read one back: asking
     * without presenting one is asking for a rotation, and a rotation revokes
     * whatever is in use. Batches run concurrently, so when a key goes stale
     * they all discover it together and all ask — and each replacement kills
     * the one before it. That is "Key refreshed — retrying" on repeat, with a
     * fraction of the scan delivered.
     *
     * Presenting it lets the dashboard verify it and return the same one, so
     * nothing is revoked and no other batch is disturbed.
     */
    const held = await chrome.storage.local.get(["apiKey"]);
    const headers = { "X-Tallgrass-Extension": "1" };
    if (held.apiKey) headers["X-Outlier-Key"] = held.apiKey;

    const response = await fetch(`${endpoint}/api/extension/key`, {
      method: "POST",
      credentials: "include",
      headers: headers
    });
    if (!response.ok) return "";          // not signed in, or not our server

    const data = await response.json();
    if (!data || !data.api_key) return "";

    await chrome.storage.local.set({ apiKey: data.api_key });
    return data.api_key;
  } catch (error) {
    return "";                            // offline, or no permission yet
  }
}

async function bumpCounter(newCount) {
  const stored = await chrome.storage.local.get(["totalCaptured", "waitingTotal"]);
  const total = (stored.totalCaptured || 0) + newCount;
  await chrome.storage.local.set({ totalCaptured: total, lastCapture: Date.now() });

  // Once replies are in use, the badge belongs to the people waiting on an
  // answer — a number worth acting on — and a capture does not overwrite it.
  if (typeof stored.waitingTotal === "number") return;
  // Badge shows the running total so progress is visible without opening the popup.
  chrome.action.setBadgeText({ text: total > 999 ? "999+" : String(total) });
  chrome.action.setBadgeBackgroundColor({ color: "#10b981" });
}

/* How many people are waiting on an answer, on the toolbar icon.
 * Updated whenever comments or chats are saved, which is when it can change. */
async function showWaiting(count) {
  if (typeof count !== "number") return;
  await chrome.storage.local.set({ waitingTotal: count });
  chrome.action.setBadgeText({ text: count ? (count > 99 ? "99+" : String(count)) : "" });
  chrome.action.setBadgeBackgroundColor({ color: "#e07a5f" });
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message.type === "OUTLIER_CAPTURE") {
    handleCapture(message).then(sendResponse);
    return true;  // keep the channel open for the async reply
  }

  // A tab that closed still has its scroll-capture queue in storage.
  // Uploading it here is what makes that queue survive the tab.
  if (message.type === "OUTLIER_FLUSH_PENDING") {
    flushPendingCaptures(true).then(sendResponse);
    return true;
  }

  /* Eight handlers were here, relaying to /api/comments, /api/comments/draft,
   * /api/messages/threads, /api/messages/draft, /api/messages/sort,
   * /api/messages/signal, /api/today and /api/today/done.
   *
   * Nothing in the page sends those messages any more: reading comments and
   * Messenger chats was removed from the content script. The dashboard keeps
   * answering those paths, because a build older than this one is still out
   * there posting to them and a 404 would be a broken capture rather than a
   * retired feature - but this build does not ask. */

  if (message.type === "OUTLIER_PING") {
    testConnection().then(sendResponse);
    return true;
  }

  if (message.type === "OUTLIER_OPEN_DASHBOARD") {
    openDashboard(message.path || "/").then(sendResponse);
    return true;
  }

  if (message.type === "OUTLIER_OPEN_FACEBOOK") {
    // Message them: remember who and why, for the draft in the chat it opens.
    if (message.handoff && typeof message.handoff === "object") {
      const h = message.handoff;
      chrome.storage.local.set({ pendingHandoff: {
        name: String(h.name || "").slice(0, 120), text: String(h.text || "").slice(0, 600),
        title: String(h.title || "").slice(0, 200), at: Date.now() } });
    }
    openFacebook(message.url).then(sendResponse, (error) =>
      sendResponse({ ok: false, error: String((error && error.message) || error) }));
    return true;
  }
});


/* Focus the dashboard tab, or open one. Never a second copy.
 *
 * The HUD buttons used to call window.open(url, "_blank"), and "_blank" means
 * "a brand new tab, always" — so every trip back from Facebook left another
 * dashboard behind. Eight of them by lunchtime.
 *
 * A named window target (window.open(url, "tallgrass")) fixes it only when the
 * existing tab was opened BY the extension: named targeting is scoped to the
 * browsing context group, so a dashboard the user opened themselves by typing
 * the address is invisible to it and gets duplicated anyway. Asking the
 * service worker means the lookup is over real tabs and that distinction stops
 * mattering.
 *
 * No new permission. tabs.query's url filter is allowed by host permissions
 * for the origins being matched, and the manifest already lists every endpoint
 * the dashboard is served from.
 */
async function openDashboard(path) {
  const endpoint = (await getEndpoint()).replace(/\/+$/, "");
  const target = endpoint + path;

  let origin;
  try {
    origin = new URL(endpoint).origin;
  } catch (error) {
    return { ok: false, error: "Dashboard address is not a URL: " + endpoint };
  }

  try {
    const tabs = await chrome.tabs.query({ url: origin + "/*" });
    if (tabs.length) {
      // The oldest one. Reusing the most recent would hop between tabs when
      // more than one is somehow open, which reads as randomness.
      const tab = tabs[0];
      await chrome.tabs.update(tab.id, { active: true, url: target });
      if (tab.windowId !== undefined) {
        // The tab may be in a window that is not on top.
        try { await chrome.windows.update(tab.windowId, { focused: true }); }
        catch (error) { /* single-window setups, or the API is unavailable */ }
      }
      return { ok: true, reused: true, tabId: tab.id };
    }
  } catch (error) {
    // Query refused: fall through and open one rather than doing nothing.
  }

  const created = await chrome.tabs.create({ url: target });
  return { ok: true, reused: false, tabId: created && created.id };
}


/* One key refresh at a time, shared by everyone who asks. Batches run
 * concurrently and discover a stale key together; each asking separately
 * produced a rotation each, and every rotation revoked the one before it. */
let keyRefresh = null;

function refreshKey() {
  if (!keyRefresh) {
    keyRefresh = fetchKeyFromDashboard().finally(() => { keyRefresh = null; });
  }
  return keyRefresh;
}

async function handleCapture(message) {
  const endpoint = await getEndpoint();

  if (!(await hasHostPermission(endpoint))) {
    return {
      ok: false,
      error: "No Chrome permission for " + endpoint + " — re-save it in the popup"
    };
  }

  const postBatch = (key) => fetch(`${endpoint}/api/capture`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Outlier-Key": key },
    body: JSON.stringify({ source: message.source, posts: message.posts })
  });

  /* One dropped connection should not strand a batch until the next sweep.
   *
   * A rejected fetch is a network-level failure — the request never completed,
   * so the server either never saw it or never answered. Both are worth
   * another go: capture is idempotent on fb_post_id, so a batch that did land
   * before the connection dropped comes back counted as duplicates rather
   * than inserted twice.
   *
   * This matters most late in a long scan, which is exactly when it was seen:
   * an MV3 service worker can be evicted mid-request, and the fetch rejects
   * with no status to react to.
   */
  const postBatchWithRetry = async (key) => {
    let lastError;
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        return await postBatch(key);
      } catch (error) {
        lastError = error;
        if (attempt < 2) {
          await new Promise((r) => setTimeout(r, 500 * (attempt + 1)));
        }
      }
    }
    throw lastError;
  };

  try {
    const apiKey = await getApiKey();
    if (!apiKey) {
      return {
        ok: false,
        error: "Sign in at " + endpoint + " in this browser — the key is then automatic."
      };
    }

    let response = await postBatchWithRetry(apiKey);

    /* A stale key is recoverable, so recover from it here and now.
     *
     * This deleted the key, asked for another, and returned "Key refreshed —
     * retrying". None of that held up. Deleting it made the extension look
     * disconnected, and the dashboard's auto-connect mints a key whenever it
     * believes that — so an open dashboard tab rotated the key out from under
     * the scan. And nothing retried: the batch waited for a later sweep, by
     * which time another batch had usually rotated the key again.
     *
     * The key is kept until a better one exists, the refresh is shared so
     * twenty batches produce one replacement rather than twenty, and the same
     * batch goes again immediately on the new key.
     */
    if (response.status === 401) {
      const fresh = await refreshKey();
      if (fresh) response = await postBatch(fresh);

      if (!fresh || response.status === 401) {
        return {
          ok: false,
          error: "Sign in at " + endpoint + " in this browser to reconnect."
        };
      }
    }
    /* Two answers that mean "stop", not "try again".
     *
     * A rejected batch is put back at the front of the queue by the content
     * script, so anything reported as an ordinary failure is retried for as
     * long as the scan runs. That is right for a dropped connection and wrong
     * for both of these: a free account at its post cap and an account over
     * the hourly ingest ceiling will refuse the same batch every time, so
     * retrying is a tight loop against a server that has already said no —
     * and the guard meant to stop runaway ingest would have caused one.
     *
     * retryable:false is the flag the content script reads to stop the scan
     * and show the dashboard's own words instead of a status code.
     */
    if (response.status === 402 || response.status === 429) {
      const body = await response.json().catch(() => ({}));
      return {
        ok: false,
        retryable: false,
        upgrade: response.status === 402 || !!body.upgrade,
        error: body.error || (response.status === 402
          ? "Plan limit reached"
          : "Too many posts sent in the last hour — give it an hour.")
      };
    }
    if (!response.ok) {
      return { ok: false, error: `Dashboard returned ${response.status}` };
    }

    const data = await response.json();
    if (data.new) await bumpCounter(data.new);
    return data;
  } catch (error) {
    /* Say what actually went wrong.
     *
     * This reported only "could not reach the dashboard", discarding the
     * exception entirely — so a batch that failed 150 posts into a scan gave
     * the operator nothing to act on, and no way to tell a dropped connection
     * from a blocked request or an evicted worker. The reason the browser
     * gives is short and it is the only evidence there is.
     */
    const reason = (error && error.message) ? error.message : String(error);
    return {
      ok: false,
      error: "Could not reach the dashboard at " + endpoint +
             " — " + reason + " (tried 3 times)"
    };
  }
}

/* The one tab the dashboard's Facebook links open in.
 *
 * Remembered by id. When that tab still exists and is still on Facebook it is
 * pointed at the new address and brought forward; otherwise a tab is opened
 * and remembered in its place. Other Facebook tabs are never touched — the one
 * you are reading in stays where it is.
 *
 * Nor is the remembered tab taken over while it is running a scan: navigating
 * it would end the scan, so a scanning tab is left alone and a new one opened.
 */
const FACEBOOK_TAB_KEY = "facebookTabId";
const FACEBOOK_HOST_RE = /^(?:www|web|m)\.facebook\.com$/;

function tabIsScanning(tabId) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (value) => { if (!settled) { settled = true; resolve(value); } };
    setTimeout(() => done(false), 700);
    try {
      chrome.tabs.sendMessage(tabId, { type: "OUTLIER_STATS" }, (response) => {
        void chrome.runtime.lastError;
        done(!!(response && response.scrolling));
      });
    } catch (error) {
      done(false);
    }
  });
}

async function openFacebook(url) {
  let target;
  try {
    target = new URL(url);
  } catch (error) {
    return { ok: false, error: "Not an address" };
  }
  if (target.protocol !== "https:" || !FACEBOOK_HOST_RE.test(target.hostname)) {
    return { ok: false, error: "Only Facebook addresses open here" };
  }

  const area = chrome.storage.session || chrome.storage.local;
  const stored = await area.get(FACEBOOK_TAB_KEY);
  const tabId = stored[FACEBOOK_TAB_KEY];

  if (typeof tabId === "number") {
    try {
      const tab = await chrome.tabs.get(tabId);
      let onFacebook = false;
      try { onFacebook = FACEBOOK_HOST_RE.test(new URL(tab.url || tab.pendingUrl || "").hostname); }
      catch (error) { onFacebook = false; }
      if (onFacebook && !(await tabIsScanning(tabId))) {
        await chrome.tabs.update(tabId, { url: target.href, active: true });
        try { await chrome.windows.update(tab.windowId, { focused: true }); }
        catch (error) { /* single-window setups */ }
        return { ok: true, reused: true };
      }
    } catch (error) {
      // Closed since: fall through and open one.
    }
  }

  const created = await chrome.tabs.create({ url: target.href });
  await area.set({ [FACEBOOK_TAB_KEY]: created.id });
  return { ok: true, reused: false };
}

/* One request pressed by hand — saving a post's comments, or asking for a reply
 * draft. None of capture's batching or retry loop: the same key recovery, and
 * a plain answer either way. Saving twice is safe; the server updates a thread
 * it has already seen.
 */
async function postToDashboard(path, body) {
  const endpoint = await getEndpoint();
  if (!(await hasHostPermission(endpoint))) {
    return { ok: false, error: "No Chrome permission for " + endpoint + " — re-save it in the popup" };
  }
  const send = (key) => fetch(endpoint + path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Outlier-Key": key },
    body: JSON.stringify(body)
  });
  try {
    const apiKey = await getApiKey();
    if (!apiKey) return { ok: false, error: "Sign in at " + endpoint + " in this browser first." };
    let response = await send(apiKey);
    if (response.status === 401) {
      const fresh = await refreshKey();
      if (fresh) response = await send(fresh);
      if (!fresh || response.status === 401) {
        return { ok: false, error: "Sign in at " + endpoint + " in this browser to reconnect." };
      }
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) return { ok: false, error: data.error || `Dashboard returned ${response.status}` };
    if (typeof data.waiting_total === "number") await showWaiting(data.waiting_total);
    return data;
  } catch (error) {
    return { ok: false, error: "Could not reach the dashboard at " + endpoint +
                               " — " + ((error && error.message) || error) };
  }
}

// A blocked origin and an unreachable server both surface as a TypeError from
// fetch, which is why "could not reach the dashboard" was being reported for
// what was actually a missing permission. Check the permission explicitly so
// the two can be told apart.
function hasHostPermission(endpoint) {
  return new Promise((resolve) => {
    let origin;
    try {
      origin = new URL(endpoint).origin + "/*";
    } catch (error) {
      return resolve(false);
    }
    chrome.permissions.contains({ origins: [origin] }, (has) => resolve(!!has));
  });
}

async function testConnection() {
  const endpoint = await getEndpoint();

  if (!(await hasHostPermission(endpoint))) {
    return {
      ok: false,
      endpoint,
      error: "Chrome hasn't granted access to " + endpoint +
             ". Re-save it in the popup and approve the prompt."
    };
  }

  try {
    const response = await fetch(`${endpoint}/api/ping`);
    const data = await response.json();
    return {
      ok: true,
      version: data.version,
      extension_version: data.extension_version,
      is_local: data.is_local,
      endpoint
    };
  } catch (error) {
    return { ok: false, endpoint, error: "No response from " + endpoint };
  }
}

chrome.runtime.onInstalled.addListener(async (details) => {
  // Only seed defaults on a genuine first install. This handler also fires on
  // update and on every chrome.runtime.reload(), and writing the endpoint back
  // each time is how a configured dashboard kept reverting to localhost.
  if (details.reason !== "install") return;

  const stored = await chrome.storage.local.get(["enabled", "endpoint", "apiKey"]);
  const seed = { enabled: stored.enabled !== false };
  if (!stored.endpoint) seed.endpoint = DEFAULT_ENDPOINT;
  if (!stored.apiKey && DEFAULT_API_KEY) seed.apiKey = DEFAULT_API_KEY;
  await chrome.storage.local.set(seed);
});

/* ------------------------------------------------- stepping a hidden scan
 *
 * Chrome clamps a hidden page's timers to about one tick a second, and to one
 * a MINUTE once it has been hidden five. The scan is driven by a timer, so
 * backgrounding the tab or minimising the window stopped it — and it read as
 * a freeze, not a pause.
 *
 * Timers here are not clamped: a service worker has no page visibility to be
 * throttled by. So while a tab is hidden the cadence comes from this side and
 * the content script only reacts, because message handlers were never
 * throttled — only timers were.
 *
 * Both halves of a step are sent from here. The wait between scrolling and
 * reading is itself a timer, and leaving it in the page would have put a
 * clamped 1100ms pause in the middle of every step and undone the point.
 *
 * The port doubles as the keep-alive. A worker with no events is shut down
 * after about thirty seconds, and traffic on a connected port is what resets
 * that — which this produces anyway, twice a step. If it is shut down
 * regardless, the port drops and the content script reconnects; nothing is
 * lost, because the page holds the scan state and this holds none of it.
 */

const SCAN_STEP_MS = 2200;      // one step, matching the in-page interval
const SCAN_SETTLE_MS = 1100;    // Facebook's beat to render what was scrolled to

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "tallgrass-scan") return;

  let stopped = false;
  let timer = null;

  const send = (type) => {
    if (stopped) return false;
    try {
      port.postMessage({ type });
      return true;
    } catch (error) {
      // The tab navigated or closed between scheduling and sending.
      stopped = true;
      return false;
    }
  };

  const step = () => {
    if (!send("scroll")) return;
    timer = setTimeout(() => {
      if (!send("scan")) return;
      timer = setTimeout(step, SCAN_STEP_MS - SCAN_SETTLE_MS);
    }, SCAN_SETTLE_MS);
  };

  port.onDisconnect.addListener(() => {
    stopped = true;
    if (timer) clearTimeout(timer);
    timer = null;
  });

  step();
});


/* ------------------------------------------------------------ self-update
 *
 * Chrome Web Store extensions update themselves. An unpacked one does not —
 * but chrome.runtime.reload() re-reads the extension folder from disk, so if
 * that folder IS the repo, reloading picks up whatever changed.
 *
 * The dashboard reports the version in extension/manifest.json. When that
 * differs from the version actually running, the files on disk are newer
 * than this process and a reload will adopt them.
 */

const UPDATE_ALARM = "outlier-update-check";


/* Is `offered` actually newer than `running`? See popup.js — same function,
 * same reasons, duplicated because these are separate contexts with no shared
 * module and this extension deliberately has no build step.
 *
 * Tuples, never floats: 23.10 is a smaller NUMBER than 23.6. And strictly
 * newer, never merely different: a hand-loaded copy running ahead of the
 * dashboard it points at was being offered an older build as an update.
 */
function isNewer(offered, running) {
  const parts = (value) => String(value || "").split(".").map((chunk) => {
    const n = parseInt(chunk, 10);
    return isNaN(n) ? 0 : n;
  });
  const a = parts(offered);
  const b = parts(running);
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const x = a[i] || 0;
    const y = b[i] || 0;
    if (x !== y) return x > y;
  }
  return false;
}


/* A store copy updates itself and must never be told to do anything about a
 * version. update_url is in an installed store extension's manifest and
 * absent from an unpacked one, and reading it costs no permission — which is
 * the point, since a new permission is what makes a review take weeks. */
function installedFromStore() {
  return Boolean(chrome.runtime.getManifest().update_url);
}


async function checkForUpdate() {
  // Chrome keeps a store copy current on its own. Comparing versions here
  // could only ever produce a notice the user can do nothing with, and the
  // notice told them to sideload — the one thing the store listing exists to
  // make unnecessary.
  if (installedFromStore()) return;

  const stored = await chrome.storage.local.get([
    "autoUpdate", "capturing", "updateAttemptedFor"
  ]);
  if (stored.autoUpdate === false) return;

  // Reloading mid-scroll would drop the in-memory queue and orphan the
  // content script while the user is watching it work. Wait for idle.
  if (stored.capturing) return;

  const endpoint = await getEndpoint();
  let data;
  try {
    const response = await fetch(`${endpoint}/api/ping`, { cache: "no-store" });
    data = await response.json();
  } catch (error) {
    return;   // dashboard down — nothing to compare against
  }

  const latest = data.extension_version;
  const running = chrome.runtime.getManifest().version;
  // Strictly newer, not merely different. A hand-loaded copy running AHEAD of
  // the dashboard it points at — which is the normal state during a review
  // wait — was being offered the older build as an update.
  if (!latest || !isNewer(latest, running)) {
    // Nothing to install — clear any stale "update pending" state.
    if (stored.updateAttemptedFor) {
      await chrome.storage.local.remove(["updateAttemptedFor", "updateStuck"]);
    }
    return;
  }

  /* Reported, never installed.
   *
   * This called chrome.runtime.reload() whenever the dashboard advertised a
   * newer version and the folder was local. Reloading the extension orphans
   * the content script in every open Facebook tab — captured climbing, sent
   * stuck at zero, nothing in the dashboard. It ran on a one minute alarm AND
   * on every service worker startup, and MV3 starts the worker constantly, so
   * on any day the dashboard's version moved ahead it fired again and again,
   * killing the tab doing the delivering. No extension update justifies
   * pulling the floor out from under a running scan.
   *
   * The popup shows that a newer version exists. Installing it is a decision
   * made when not mid-scan.
   */
  await chrome.storage.local.set({ updateStuck: latest });
  console.log(`[Tallgrass] update available ${running} → ${latest}`);
}

const PENDING_CAPTURE_KEY = "tallgrassScrollPending";

/* Upload scroll-capture posts that were saved in extension storage.
 *
 * The content script owns the queue while its tab is open and writes it
 * through on a short delay. This runs when that tab is gone: on startup,
 * once a minute, and when the page says it is leaving. A batch the server
 * has already stored is an update, not a second row. A hard refusal is
 * dropped so a full account does not retry the same posts forever.
 */
async function flushPendingCaptures(force) {
  let stored;
  try {
    stored = await chrome.storage.local.get([PENDING_CAPTURE_KEY]);
  } catch (error) {
    return { ok: false };
  }
  const snap = stored && stored[PENDING_CAPTURE_KEY];
  if (!snap || !Array.isArray(snap.posts) || !snap.posts.length) return { ok: true, empty: true };
  if (!force && Date.now() - (snap.savedAt || 0) < 4000) return { ok: true, deferred: true };

  const first = snap.posts[0];
  const source = (first && first.source) || snap.source;
  if (!source || !source.fb_id) return { ok: false };
  const batchItems = [];
  for (const item of snap.posts) {
    const itemSource = (item && item.source) || snap.source;
    const same = itemSource && itemSource.fb_id === source.fb_id;
    if (same && batchItems.length < 25) batchItems.push(item);
  }
  const posts = batchItems.map((item) => item.post || item).filter((post) => post && post.fb_post_id);
  if (!posts.length) return { ok: false };
  const result = await handleCapture({ source: source, posts: posts });
  const sent = new Set(posts.map((post) => post.fb_post_id));
  let current;
  try {
    current = await chrome.storage.local.get([PENDING_CAPTURE_KEY]);
  } catch (error) {
    return result;
  }
  const fresh = current && current[PENDING_CAPTURE_KEY];
  if (!fresh || !Array.isArray(fresh.posts)) return result || { ok: false };
  // A hard no stays a no. Drop the refused posts instead of sending them
  // again on the next alarm. Anything saved while this request was in
  // flight stays in the queue.
  const drop = result && result.ok || (result && result.retryable === false);
  if (!drop) return result || { ok: false };
  fresh.posts = fresh.posts.filter((item) => {
    const post = item.post || item;
    return !(post && sent.has(post.fb_post_id));
  });
  fresh.savedAt = Date.now();
  if (fresh.posts.length) await chrome.storage.local.set({ [PENDING_CAPTURE_KEY]: fresh });
  else await chrome.storage.local.remove(PENDING_CAPTURE_KEY);
  if (result && result.ok && fresh.posts.length) return flushPendingCaptures(!!force);
  return result || { ok: true };
}

chrome.alarms.create(UPDATE_ALARM, { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === UPDATE_ALARM) {
    checkForUpdate();
    flushPendingCaptures(false);
  }
});

// Also check on startup, so a reload adopts changes immediately rather than
// waiting out the alarm period. The pending flush covers a tab that closed
// before its last batch landed.
checkForUpdate();
flushPendingCaptures(false);
