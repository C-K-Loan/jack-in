#!/usr/bin/env python3
"""The dashboard writes its errors to the host's one structured log (<CCT_DIR>/errors.jsonl, read with `cct errors`). Error hunt 2026-12-08: in two
weeks the dash journal held its start line and nothing else, a failing background loop was one print, and a JS error lived in one browser's console.
Pinned here: POST /api/client-error stores a browser error (throttled, capped per minute, junk refused), an exception in a background loop and a
failed human send leave a row, and the page really installs the error + unhandledrejection hooks before any other script."""
from _page import page_source
import _bootstrap
import json, os, sys, time
os.environ["CCT_DASH_FAILED_SENDS"] = str(_bootstrap.ROOT / "failed-sends.jsonl")   # never the live file (the bootstrap default on main)
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app, errlog
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])
LOG = os.path.join(os.environ["CCT_DIR"], "errors.jsonl")
def rows():
    try:
        return [json.loads(l) for l in open(LOG, encoding="utf-8")]
    except OSError:
        return []
check("the log lives in the test sandbox, not the live ~/.cct", LOG.startswith(str(_bootstrap.ROOT)), LOG)
check("the recorder loaded from cct/errlog.py", errlog._mod is not None)
# 1. a browser error
code, res = errlog.client_error({"kind": "error", "message": "x is not defined", "source": "http://h:8775/index.html", "line": 12, "stack": "ReferenceError: x is not defined\n at f", "build": "abc"}, "iphone", now=1000.0)
r = rows()
check("a JS error is stored", code == 200 and res.get("recorded") and len(r) == 1, (code, res, r))
check("with component, signature, where and device", r and (r[0]["component"], r[0]["signature"], r[0].get("where"), r[0].get("device")) == ("dash-js", "error: x is not defined", "index.html:12", "iphone"), r)
errlog.client_error({"kind": "error", "message": "x is not defined", "source": "http://h:8775/index.html", "line": 12}, "iphone", now=1001.0)
check("the same error again inside 5 min is not stored twice", len(rows()) == 1, len(rows()))
code, res = errlog.client_error({"kind": "unhandledrejection", "message": "fetch failed"}, "", now=1002.0)
check("an unhandled rejection is its own signature", code == 200 and rows()[-1]["signature"] == "unhandledrejection: fetch failed", rows()[-1])
code, res = errlog.client_error({"message": ""}, "", now=1003.0)
check("a report without a message is refused", code == 400, (code, res))
codes = [errlog.client_error({"message": f"flood {i}"}, "", now=2000.0)[0] for i in range(errlog.CLIENT_MAX_PER_MIN + 5)]
check("a flood is capped per minute (429), then accepted again the next minute", codes.count(429) == 5 and errlog.client_error({"message": "after"}, "", now=2061.0)[0] == 200, codes[-6:])
# 2. server side
n = len(rows())
try:
    raise RuntimeError("poll broke")
except RuntimeError as e:
    errlog.record_exception("dash", e, where="state poll")
last = rows()[-1]
check("an exception in a background loop leaves a row", len(rows()) == n + 1 and last["component"] == "dash" and last["signature"].startswith("RuntimeError in ") and last.get("where") == "state poll", last)
res = {"rc": 1, "label": "cct send exited 1", "out": "cct send: 'gone' is not live", "sender": "user@test"}
app.known_rows = lambda: {}   # the record stores who had the name: never the host's real rows
app.fs_failed("gone", "SECRET TEXT", res, False, None, False, None, retry=False)
last = rows()[-1]
check("a failed human send leaves a row", last["component"] == "dash-send" and last["signature"] == "dashboard send not delivered (rc 1)" and "gone" in last["detail"], last)
check("and the message text is not copied into the error log", "SECRET TEXT" not in json.dumps(rows()))
# 3. the wiring in the source
src = open(os.path.join(HERE, "app.py"), encoding="utf-8").read()
for what in ("state poll", "roadmap series", "nudge log", "digest send", "nudger"):
    check(f"the '{what} error' print also records", f'dasherr.record_exception("dash", e, where="{what}"); print("{what} error:"' in src)
check("an exception escaping a request handler is recorded", 'dasherr.record_exception("dash", sys.exc_info()[1], where="request")' in src)
check("POST /api/client-error is routed", '"/api/client-error",' in src and 'elif self.path == "/api/client-error":' in src)
page = page_source()
first = page.index("<script>")
hook = page.find('window.addEventListener("error"'), page.find('window.addEventListener("unhandledrejection"')
check("the page installs both hooks", min(hook) > 0, hook)
check("in the first script block, before the page's own code can throw", first < min(hook) < page.index("// HOTKEYS."), (first, hook))
check("and posts them to /api/client-error", 'fetch("/api/client-error"' in page)
print("ALL GREEN" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
