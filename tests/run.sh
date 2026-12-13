#!/bin/sh
# Every test, one command. Run before pushing.
set -e
cd "$(dirname "$0")/.."

echo "--- syntax ---"
for f in extension/*.js static/js/*.js; do node --check "$f"; done
python -c "import ast,glob;[ast.parse(open(f,encoding='utf-8').read()) for f in glob.glob('*.py')];print('python ok')"
python -c "
import jinja2, pathlib
env = jinja2.Environment(loader=jinja2.FileSystemLoader('templates'))
for p in pathlib.Path('templates').glob('*.html'):
    env.parse(p.read_text(encoding='utf-8'), filename=p.name)
print('templates ok')"
python -c "
import json, io
# Bytes, not text: a UTF-8 BOM here once made json.load fail on every start,
# and it is invisible in an editor.
raw = io.open('extension/manifest.json','rb').read()
assert not raw.startswith(b'\xef\xbb\xbf'), 'manifest.json has a UTF-8 BOM'
m = json.loads(raw.decode('utf-8'))
# The Chrome Web Store's own limits, checked here rather than discovered at
# upload. It rejects the package outright and the only clue is a number.
assert len(m['description']) <= 132, 'manifest description is %d chars, max 132' % len(m['description'])
assert len(m['name']) <= 75, 'manifest name is %d chars, max 75' % len(m['name'])
print('manifest ok — v%s, description %d chars' % (m['version'], len(m['description'])))"

echo "--- no duplicate definitions ---"
# A duplicated block once meant edits landed in code the browser never ran.
node -e '
var src = require("fs").readFileSync("extension/content.js", "utf8").split("\n");
var seen = {}, dupes = [];
src.forEach(function (l, i) {
  var m = l.match(/^\s*(?:function (\w+)|var ([A-Z_]+) =)/);
  if (!m) return;
  var n = m[1] || m[2];
  if (seen[n]) dupes.push(n + " (lines " + seen[n] + ", " + (i + 1) + ")");
  else seen[n] = i + 1;
});
if (dupes.length) { console.error("DUPLICATE DEFINITIONS: " + dupes.join(", ")); process.exit(1); }
console.log("content.js clean");
'

echo "--- scan captures posts ---"
node tests/scan.test.js
echo "--- scroll to capture ---"
node tests/scroll.test.js
echo "--- fast scroll harness ---"
node tests/scroll_harness.js
echo "--- auto-scroll keeps going ---"
node tests/autoscroll.test.js
echo "--- extraction ---"
node tests/extract.test.js
echo "--- truncation keeps characters whole ---"
node tests/surrogate.test.js
echo "--- members and followers ---"
node tests/audience.test.js
echo "--- posts to scan, from the panel ---"
node tests/limits.test.js
echo "--- a scan keeps its pace ---"
node tests/speed.test.js
echo "--- a healthy scan keeps the panel still ---"
node tests/quiet_hud.test.js
echo "--- checking your recent posts ---"
echo "--- captions ---"
node tests/caption.test.js
echo "--- timestamps ---"
node tests/timestamp.test.js
echo "--- capture delivery ---"
node tests/delivery.test.js
echo "--- service worker ---"
node tests/worker.test.js
echo "--- self-update ---"
node tests/updater.test.js
echo "--- the extension reads posts, and nothing written to anybody ---"
node tests/extension_replies_gone.test.js
echo "--- only a real dashboard can connect the extension ---"
node tests/connect.test.js
echo "--- a no is taken as a no ---"
node tests/refusals.test.js
echo "--- the dragonfly that visits the meadow ---"
node tests/dragonfly.test.js
echo "--- Sage's answers, laid out ---"
node tests/sageformat.test.js
echo "--- asked for a graphic, gets a graphic ---"
python tests/sagepic.test.py
echo "--- judging a room ---"
python tests/rating.test.py
echo "--- a busy page is not a dead one ---"
python tests/pagerating.test.py
echo "--- what broke out since you were last here ---"
python tests/since.test.py
echo "--- the palette, measured ---"
python tests/contrast.test.py
echo "--- the season follows the date ---"
python tests/seasonal.test.py
echo "--- what the dragonfly is allowed to say ---"
python tests/tips.test.py
echo "--- frontend survives a bare page ---"
node tests/frontend.test.js
echo "--- answering people is gone, and must stay gone ---"
python tests/replies_gone.test.py
echo "--- what a new account sees ---"
python tests/onboarding.test.py
echo "--- onboarding email ---"
python tests/outreach.test.py
echo "--- weekly brief ---"
python tests/brief.test.py
echo "--- your own posts ---"
python tests/mine.test.py
echo "--- optimisations changed no numbers ---"
python tests/perf.test.py
echo "--- the walkthrough ---"
python tests/guide.test.py
echo "--- what works in a group ---"
python tests/patterns.test.py
echo "--- remix stays on the subject ---"
python tests/remix_mode.test.py
echo "--- what the AI costs ---"
python tests/aicost.test.py
echo "--- runaway guards on capture ---"
python tests/ingest_guard.test.py
echo "--- ageing out old posts ---"
python tests/retention.test.py
echo "--- the cap, and exports that stream ---"
python tests/limits_export.test.py
echo "--- real posts as sample data ---"
python tests/snapshot.test.py
echo "--- streamed json ---"
python tests/jsonstream.test.py
echo "--- hooks from real posts ---"
python tests/hooks.test.py
echo "--- ranking without the text ---"
python tests/paging.test.py
echo "--- pictures are kept ---"
python tests/images.test.py
echo "--- money and backups ---"
python tests/safety.test.py
echo "--- capture resilience ---"
python tests/capture.test.py
echo "--- scoring accuracy rules ---"
python tests/scoring.test.py
echo "--- accounts, keys and sessions ---"
python tests/auth.test.py
echo "--- password reset ---"
python tests/reset.test.py
echo "--- entitlement ---"
python tests/billing.test.py
echo "--- cross-user health ---"
python tests/users.test.py
echo "--- signup-to-paid funnel ---"
python tests/funnel.test.py
echo "--- saved comments ---"
python tests/comment_store.test.py
echo "--- messenger inbox ---"
python tests/messages_store.test.py
echo "--- capture health canary ---"
python tests/health.test.py
echo "--- app consistency ---"
python tests/consistency.test.py
