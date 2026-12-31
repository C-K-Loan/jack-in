#!/usr/bin/env python3
"""Error hunt group 9, dash/app.py batch 1: best-effort steps that used to `except: pass` now leave a row in
<CCT_DIR>/errors.jsonl (component dash) when they hide a FAILED WRITE or a failed remote call, and never fail the caller."""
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
def rows():
    try:
        return [json.loads(l) for l in open(LOG, encoding="utf-8")]
    except OSError:
        return []
check("the log lives in the test sandbox", LOG.startswith(str(_bootstrap.ROOT)), LOG)
# 1. a remote host whose call raises is left out of the answer (as before) AND is on record, one row per host per hour
def fn(h):
    if h == "bad":
        raise RuntimeError("ssh exploded")
    return h.upper()
for hosts in (["good", "bad"], ["bad"]):   # the threaded path and the single-host path
    out = app._fan_out(hosts, fn)
    check(f"{hosts}: the failing host is left out, the caller is not failed", out == ({"good": "GOOD"} if len(hosts) == 2 else {}), out)
r = [x for x in rows() if x["component"] == "dash" and "remote host call failed" in x.get("where", "")]
check("one throttled row names the failure", len(r) == 1 and "ssh exploded" in r[0]["detail"], r)
# 2. the on-disk host cache cannot be written: on record, not raised
os.makedirs(app.DISK_FILE + ".tmp%d" % os.getpid(), exist_ok=True)   # a directory where the temp file goes: open() fails
app.disk_save()
r = [x for x in rows() if x.get("where") == "disk cache write failed"]
check("a failed disk-cache write is on record", len(r) == 1, r)
print("ALL GREEN" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
