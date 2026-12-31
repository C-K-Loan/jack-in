#!/usr/bin/env python3
"""srv.declared (dash refactor S6a): the branches the older declared/summary tests never reach. Run: python3 tests/test_srv_declared.py"""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
tmp = tempfile.mkdtemp()
os.environ["CCT_DASH_STATUS_DIR"] = os.path.join(tmp, "status")
os.environ["CCT_DASH_SUMMARIES_DIR"] = os.path.join(tmp, "sums")
import app  # noqa: F401  (loads the facade the srv module imports through)
from srv import declared

bad = 0
def check(label, ok):
    global bad
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label}")

# status_stamp: a marker_dir() that raises is read as "no marker dir"
real_md = declared.statusdb.marker_dir
def boom():
    raise RuntimeError("no marker dir")
declared.statusdb.marker_dir = boom
try:
    os.makedirs(declared.STATUS_DIR, exist_ok=True)
    st = declared.status_stamp()
    check("status_stamp survives marker_dir() raising", st is None or (isinstance(st, tuple) and st[0] == 0))
finally:
    declared.statusdb.marker_dir = real_md

# load_status_files, legacy json path: a dict file is kept, a non-dict file is skipped
real_rows = declared.statusdb.rows
declared.statusdb.rows = lambda: None
try:
    with open(os.path.join(declared.STATUS_DIR, "a.json"), "w") as fh:
        json.dump({"session_name": "a", "state": "working"}, fh)
    with open(os.path.join(declared.STATUS_DIR, "b.json"), "w") as fh:
        json.dump([1, 2], fh)
    declared._DC["st"] = (0.0, [])
    declared._DC["st_stamp"] = "stale"
    got = declared.load_status_files()
    check("legacy status files: the dict is kept, the list skipped", got == [{"session_name": "a", "state": "working"}])
finally:
    declared.statusdb.rows = real_rows

# summarizer_state: a vanished file is skipped, an older file does not replace a newer newest
os.makedirs(declared.SUMM_DIR, exist_ok=True)
os.symlink(os.path.join(tmp, "nowhere"), os.path.join(declared.SUMM_DIR, "dangling.json"))
for name, mt in (("new.json", 2000000000), ("old.json", 1000000000)):
    p = os.path.join(declared.SUMM_DIR, name)
    open(p, "w").close()
    os.utime(p, (mt, mt))
s = declared.summarizer_state(2000000100)
check("summarizer_state: newest summary age from the newest file", s["newest_summary_age_s"] == 100)

# parse_reason: the same REVIEW twice is kept once
r = declared.parse_reason("REVIEW: look file:/a.md | REVIEW: look file:/a.md")
check("a duplicate REVIEW segment is kept once", r["reviews"] == [{"text": "look", "files": ["/a.md"]}])

# readers take the new names too: the roster file and the questions in a report
from srv import reports
sandbox = str(_bootstrap.ROOT / "rosters")
check("no dash test, nor a dash it starts, reads this machine's rosters",
      (declared.REG_GLOB.startswith(sandbox + "/"), declared.REG_GLOB_NEW.startswith(sandbox + "/"), os.environ["CCT_DASH_ROSTERS_DIR"], os.path.exists(sandbox)) == (True, True, sandbox, False))
declared.REG_GLOB, declared.REG_GLOB_NEW = os.path.join(tmp, "*", "old.json"), os.path.join(tmp, "*", "new.json")
for d, f, n in (("p1", "old.json", "ann"), ("p2", "new.json", "bob")):
    os.makedirs(os.path.join(tmp, d), exist_ok=True)
    json.dump({"agents": {n: {"name": n, "working_on": "w-" + n, "updated_at": "1"}}}, open(os.path.join(tmp, d, f), "w"))
declared._DC["reg"] = (0, None)
names = declared.load_registry()["name"]
check("load_registry reads the roster under both file names", (names["ann"][0], names["bob"][0]) == ("w-ann", "w-bob"))
card = lambda **k: [x["item"] for x in reports.clean_report({"v": 1, **k}, "f", "h")["needs_human"]]
check("clean_report reads the questions under both names, the new one first",
      (card(needs_human=[{"item": "a"}]), card(needs_human=[{"item": "b"}]), card(**dict([("needs_human", [{"item": "a"}]), ("needs_human", [{"item": "b"}])]))) == (["a"], ["b"], ["b"]))

print("FAILED" if bad else "ALL GREEN")
sys.exit(1 if bad else 0)
