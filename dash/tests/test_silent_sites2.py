#!/usr/bin/env python3
"""Error hunt group 9, dash/app.py batch 2: the wake log, the pre-wake spawn, the pin-list backup and the no-revive list used to
`except: pass`. Each failure now leaves a row in <CCT_DIR>/errors.jsonl (component dash) and still never fails the caller."""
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
# 1. the wake log cannot be written
app.WAKE_LOG = blocker + "/wake.jsonl"
app.wake_log({"who": "test"})
check("a wake-log write that fails is on record, the caller is not failed", len(where("wake log write failed")) == 1, where("wake log write failed"))
# 2. the pre-wake spawn fails
def boom(*a, **k):
    raise OSError("cct not found")
app._cct = boom
app._prewake_run("x")
r = where("prewake spawn failed")
check("a failed pre-wake spawn is on record", len(r) == 1 and "cct not found" in r[0]["detail"], r)
# 3. the no-revive list cannot be written
app.NOREVIVE_FILE = str(_bootstrap.ROOT / "norevive.json")   # reads as no list yet
os.mkdir(app.NOREVIVE_FILE + ".tmp")   # so only the write fails
try:
    app.norevive("agent-a", True)
    raised = False
except Exception:
    raised = True
check("a no-revive write that fails is on record, the caller is not failed", not raised and len(where("no-revive list write failed")) == 1, (raised, where("no-revive list write failed")))
print("ALL GREEN" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
