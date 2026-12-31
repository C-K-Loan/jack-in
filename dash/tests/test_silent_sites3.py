#!/usr/bin/env python3
"""Error hunt group 9, dash/app.py batch 3: the persisted send queue and the send log used to `except: pass`. A failed write is now a row
in <CCT_DIR>/errors.jsonl (component dash), and a send is still never failed by it."""
import _bootstrap
import json, os, sys
os.environ["CCT_DASH_FAILED_SENDS"] = str(_bootstrap.ROOT / "failed-sends.jsonl")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])
LOG = os.path.join(os.environ["CCT_DIR"], "errors.jsonl")
def where(w):
    try:
        return [x for x in map(json.loads, open(LOG, encoding="utf-8")) if x.get("where") == w]
    except OSError:
        return []
check("the log lives in the test sandbox", LOG.startswith(str(_bootstrap.ROOT)), LOG)
blocker = str(_bootstrap.ROOT / "a-file-not-a-dir"); open(blocker, "w").close()
app.SENDLOG = blocker + "/sends.jsonl"
app._sendlog({"to": "x", "ok": True})
check("a send-log write that fails is on record, the send is not failed", len(where("send log write failed")) == 1, where("send log write failed"))
app.SENDQ_ON = True
app.SENDQ_FILE = blocker + "/sendq.json"
app._SENDJOBS.clear()
app._SENDJOBS["j1"] = {"state": "queued", "name": "x"}
app._sendq_save()
check("a send-queue write that fails is on record", len(where("send queue write failed")) == 1, where("send queue write failed"))
app._SENDJOBS.clear()
print("ALL GREEN" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
