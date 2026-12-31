#!/usr/bin/env python3
"""WO-2 step 2 (Fable ultra): the fleet_reports section of /api/state is memoised on what it reads (report store/dirs, journal, actions file, kicks, poll), with a time ceiling as the safety net.
A write to its store changes that section; the OTHER sections of the payload stay identical; with no write the section is the very same object (a warm build is cheap)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile, time
TMP = tempfile.mkdtemp()
os.environ["CCT_DASH_REPORTS"] = os.path.join(TMP, "rep"); os.makedirs(os.environ["CCT_DASH_REPORTS"])
os.environ["CCT_DASH_JOURNAL"] = os.path.join(TMP, "jr"); os.makedirs(os.environ["CCT_DASH_JOURNAL"])
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
def put(fleet, goal):
    p = os.path.join(app.REPORT_DIR, fleet + ".json"); tmp = p + ".tmp"
    with open(tmp, "w") as fh: json.dump({"v": 1, "fleet": fleet, "manager": fleet + "-mgr", "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "roadmap": [{"item": goal, "state": "active"}], "lanes": [], "needs_human": []}, fh)
    os.replace(tmp, p)
put("zz", "goal-ONE")
time.sleep(0.05)
app._state_payload(); time.sleep(0.05); app._state_payload()   # the first builds journal the new report (a write of their own)
time.sleep(0.05); a = app._state_payload(); b = app._state_payload()
check("no write: the fleet_reports section is the same object", a["fleet_reports"] is b["fleet_reports"])
check("... and the section is in the payload", "zz" in a["fleet_reports"])
put("zz", "goal-TWO")
c = app._state_payload()
check("a report write changes the section at once", json.dumps(c["fleet_reports"]).count("goal-TWO") > 0 and "goal-ONE" not in json.dumps(c["fleet_reports"]))
same = [k for k in a if k not in ("fleet_reports", "generated") and json.dumps(a[k], sort_keys=True, default=str) == json.dumps(c[k], sort_keys=True, default=str)]
check("the other sections are identical (declared/inbox/summaries/states/orgs)", {"declared", "inbox", "summaries", "states", "orgs", "hidden"} <= set(same))
time.sleep(0.05); d = app._state_payload()["fleet_reports"]; e = app._state_payload()["fleet_reports"]
check("quiet again: same object", d is e)
app._FRM["t"] -= app.FR_MEMO_S + 1
check("the time ceiling rebuilds it with no write at all", app._state_payload()["fleet_reports"] is not e)
# the archive overlay is read by the section but is not in its key: set_needs_archive expires the memo itself
os.environ["CCT_DASH_NEEDS_ARCHIVE"] = app.NEEDS_ARCHIVE_FILE = os.path.join(TMP, "arch.json")
p = os.path.join(app.REPORT_DIR, "zz.json")
r = json.load(open(p)); r["needs_human"] = [{"item": "sign it", "ts": r["ts"]}]; json.dump(r, open(p + ".tmp", "w")); os.replace(p + ".tmp", p)
before = app._state_payload()["fleet_reports"]["zz"]
check("a NEEDS row is listed before the archive", [x["item"] for x in before["needs_human"]], ["sign it"])
app.set_needs_archive("archive", [{"fleet": "zz", "item": "sign it"}])
after = app._state_payload()["fleet_reports"]["zz"]
check("an archive write shows in the section at once (no 3 s wait)", ([x["item"] for x in after["needs_human"]], len(after["needs_archived"])), ([], 1))
sys.exit(1 if bad else 0)
