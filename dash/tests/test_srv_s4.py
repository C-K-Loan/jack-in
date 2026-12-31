#!/usr/bin/env python3
"""srv.reports / srv.journal / srv.repos (refactor slice S4): the moved code is reached through app's re-exports, and the
branches no other dash test reaches are closed here (`make dash-cov` needs 100% line+branch for these modules)."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want
    bad += not ok
    print(("ok  " if ok else "FAIL"), label, "" if ok else f"-> {got!r}  expected {want!r}")

import app
import reportdb
from srv import journal as J, reports as R, repos as P

tmp = tempfile.mkdtemp()
for mod, names in ((R, ["fleet_reports", "clean_report", "STATE_PAGE", "_OPS", "REPORT_DIR"]),
                   (J, ["journal_update", "history_view", "_JD", "JOURNAL_DIR", "JOURNAL_MAX_LINES"]),
                   (P, ["load_fleet_repos", "tasks_view", "GH_TTL_S", "REPO_RE"])):
    check(f"app re-exports {mod.__name__}", all(getattr(app, n) is getattr(mod, n) for n in names))
check("bind() hands app's names to srv.reports", all((R.CACHE is app.CACHE, R._RSTAT is app._RSTAT, R.ICON_LINKS is app.ICON_LINKS, R.kick_view is app.kick_view)))

# --- reports
check("_iso: a date-only stamp is midnight UTC", R._iso("2026-01-02"), 1767312000)
check("_iso: junk is None", R._iso("2026-13-45T99:99:99"), None)
check("_iso: non-string is None", R._iso(5), None)
good = {"v": 1, "ts": "2026-01-02T03:04:05Z", "cooking": "c", "roadmap": [{"item": "A", "state": "active"}]}
orig_rows, orig_cfg = reportdb.rows, reportdb.config
reportdb.rows = lambda fleet=None: [(json.dumps({**good, "fleet": "f1", "host": "h"}), 1), (json.dumps({**good, "fleet": "f2"}), 2)]
check("raw_report from the database picks the fleet's row", (R.raw_report("f1") or [{}])[1], "h")
check("raw_report from the database: unknown fleet is None", R.raw_report("zz"), None)
reportdb.rows = lambda fleet=None: [(json.dumps({**good, "fleet": "f1"}), 1), (json.dumps({"v": 2, "fleet": "f3"}), 2)]
fr = R.fleet_reports(1, {})
check("fleet_reports from the database: a body that is no report is skipped", {k: v.get("db_seq") for k, v in fr.items()}, {"f1": 1})
reportdb.rows = lambda fleet=None: None
R.REPORT_DIR = os.path.join(tmp, "rep"); os.makedirs(R.REPORT_DIR)
open(os.path.join(R.REPORT_DIR, "f1.json"), "w").write(json.dumps(good))
check("raw_report from the file", (R.raw_report("f1") or [{}])[1], "")
real_size = os.path.getsize
def boom(p):
    raise OSError("gone")
os.path.getsize = boom
check("raw_report: an unreadable file is skipped", R.raw_report("f1", remote={}), None)
check("fleet_reports: an unreadable file is skipped", R.fleet_reports(1, {}), {})
os.path.getsize = real_size
open(os.path.join(R.REPORT_DIR, "big.json"), "w").write(json.dumps({**good, "pad": "x" * 70000}))
check("raw_report: an oversized file is skipped", R.raw_report("big", remote={}), None)
check("raw_report: a remote host's report", (R.raw_report("g", remote={"hx": {"g": good}}) or [{}])[1], "hx")
check("raw_report: a remote host without the fleet", R.raw_report("g", remote={"hx": {"o": good}}), None)
check("raw_report: a nameless doc is not a report", R.raw_report("f1", remote={"hx": {"f1": "junk"}}) is not None)
check("raw_report_page renders", "f1" in R.raw_report_page("f1", good, ""))
check("raw_report_page renders a remote host", "hx" in R.raw_report_page("f1", good, "hx"))

# _profile_value
prof = os.path.join(tmp, "profile"); open(prof, "w").write("export CCT_S4_KEY='v1'\nCCT_S4_KEY=v2\nother=1\n")
os.environ["CCT_PROFILE"] = prof
os.environ.pop("CCT_S4_KEY", None)
check("_profile_value: last KEY=VALUE line of the profile", R._profile_value("CCT_S4_KEY"), "v2")
os.environ["CCT_S4_KEY"] = "env"
check("_profile_value: the environment wins", R._profile_value("CCT_S4_KEY"), "env")
os.environ.pop("CCT_S4_KEY"); os.environ["CCT_PROFILE"] = os.path.join(tmp, "nope")
check("_profile_value: no profile is empty", R._profile_value("CCT_S4_KEY"), "")
os.environ.pop("CCT_PROFILE")

# _ops_*
class Res:
    def __init__(self, rc, out=""): self.returncode, self.stdout = rc, out
real_run = R.subprocess.run
R.subprocess.run = lambda *a, **k: Res(1)
try:
    R._ops_live(); check("_ops_live: git failure raises", False)
except OSError:
    check("_ops_live: git failure raises", True)
R.STATE_REPO = "o/r"
try:
    R._ops_prs(); check("_ops_prs: gh failure raises", False)
except OSError:
    check("_ops_prs: gh failure raises", True)
R.subprocess.run = lambda *a, **k: Res(0, "abc\x1f2026-01-01T00:00:00+00:00\x1ftitle (#7)\nbad line\nd\x1fe\x1fplain\n")
lv = R._ops_live()
check("_ops_live: parses PR tails, skips malformed lines", ([(r["sha"], r["pr"]) for r in lv[0]], len(lv[1])), ([("abc", 7), ("d", None)], len(lv[1])))
R.subprocess.run = lambda *a, **k: Res(0, '[5, {"number": 1, "title": "t"}, {"number": "x"}]')
check("_ops_prs: non-PR entries are skipped", [x["n"] for x in R._ops_prs()], [1])
R.subprocess.run = real_run
R.STATE_REPO = ""
check("_ops_prs: no repo is empty", R._ops_prs(), [])
check("_ci_of: junk entries skipped, none", R._ci_of([5, None]), "none")
check("_ci_of: fail / pass / pending", (R._ci_of([{"conclusion": "FAILURE"}]), R._ci_of([{"state": "success"}]), R._ci_of([{"status": "in_progress"}])), ("fail", "pass", "pending"))
def refresh(live_exc, prs_exc):
    saved = (R._ops_live, R._ops_prs, dict(R._OPS))
    def lv():
        if live_exc: raise OSError("x")
        return [{"sha": "a"}], "abc"
    def pr():
        if prs_exc: raise ValueError("y")
        return [{"n": 1}]
    R._ops_live, R._ops_prs = lv, pr
    try:
        R._ops_refresh(); return dict(R._OPS)
    finally:
        R._ops_live, R._ops_prs = saved[0], saved[1]
ok = refresh(False, False); check("_ops_refresh: both parts land", (ok["prod"], ok["prs"], ok["warn"]), ("abc", [{"n": 1}], []))
bd = refresh(True, True); check("_ops_refresh: failed parts keep the last value and warn", (bd["prod"], bd["prs"], len(bd["warn"])), ("abc", [{"n": 1}], 2))

# --- journal
J.JOURNAL_DIR = os.path.join(tmp, "j"); os.makedirs(J.JOURNAL_DIR)
J.SNAP_DIR = os.path.join(tmp, "s"); os.makedirs(J.SNAP_DIR)
def put(name, text): open(os.path.join(J.JOURNAL_DIR, name), "w").write(text)
put("f1.jsonl", 'junk\n[1]\n{"k":"nope"}\n{"k":"appeared","item":"A","ts":1}\n')
check("journal_load: junk and unknown kinds are skipped", [e["k"] for e in J.journal_load("f1", None)] if reportdb.rows("f1") is None else None, ["appeared"])
reportdb.rows = lambda fleet=None: [(json.dumps({"v": 1, "ts": "2026-01-02T03:04:05Z", "roadmap": [{"item": "A", "state": "active"}]}), 3), ("{}", 4)]
orig_clean = J.clean_report
J.clean_report = lambda doc, f, h: None if not doc.get("ts") else orig_clean(doc, f, h)
check("journal_load from the database skips a body that is no report", [e["seq"] for e in J.journal_load("f1")], [3])
J.clean_report = orig_clean
# journal_update from the database
reportdb.config = lambda store="fleet_reports": {"x": 1}
J._JD.clear(); J._JDKEY.clear()
reps = {"f1": {"ts": 1}}
reportdb.rows = lambda fleet=None: [(json.dumps({"v": 1, "ts": "2026-01-02T03:04:05Z", "lanes": [{"lane": "L", "doing": "d"}]}), 1), (json.dumps({"v": 1, "ts": "2026-01-02T04:04:05Z", "lanes": [{"lane": "L", "doing": "d"}, {"lane": "M", "doing": "e"}]}), 2)]
J.journal_update(reps)
check("journal_update (database): lanes keep their first-sight clock", sorted(J._JD["f1"]["lanes"]), ["L", "M"])
J.journal_update(reps)
check("journal_update (database): same history is not re-derived", J._JDKEY["f1"], (2, 2))
reportdb.rows = lambda fleet=None: []
J._JD.clear(); J._JDKEY.clear()
J.journal_update({"f9": {"ts": 1}})
check("journal_update (database): an empty history", J._JDKEY["f9"], (0, None))
reportdb.config, reportdb.rows = orig_cfg, orig_rows
# journal_update from files: a failure is swallowed
J.journal_update({"f1": {"ts": 5, "lanes": 5}})
check("journal_update: a bad report never raises", True)
# snapshots
J.SNAP_ON = True
open(os.path.join(J.SNAP_DIR, "f1.jsonl"), "w").write('junk\n[1]\n{"report":{"roadmap":[{"item":"A","state":"queued"}],"needs_human":[{"item":"n"}],"cooking":"a"}}\n{"report":{"roadmap":[{"item":"A","state":"done"},{"item":"B","state":"queued"}],"needs_human":[],"cooking":"b"}}\n{"report":{"roadmap":[{"item":"B","state":"queued"}],"needs_human":[{"item":"n2"}]}}\n')
check("snapshot_load: junk lines skipped", len(J.snapshot_load("f1")), 3)
check("snapshot_load: limit", len(J.snapshot_load("f1", 1)), 1)
check("snapshot_load: missing file is empty", J.snapshot_load("nofile"), [])
ch = J.snapshot_changes("f1")
check("snapshot_changes: two diffs, newest first", len(ch), 2)
open(os.path.join(J.SNAP_DIR, "same.jsonl"), "w").write('{"report":{"roadmap":[]}}\n{"report":{"roadmap":[]}}\n')
check("snapshot_changes: identical snapshots are no change", J.snapshot_changes("same"), [])
J._SNAPH.clear()
J.SNAP_DIR = os.path.join(tmp, "s-file"); open(J.SNAP_DIR, "w").write("x")  # a file where the dir should be: the write fails
J.snapshot_update("f7", {"ts": 1, "roadmap": []})
check("snapshot_update: a failing write is recorded, never raised", J._SNAPH.get("f7") is None)
J.SNAP_ON = False
# rotation failure
J.JOURNAL_DIR = os.path.join(tmp, "j2"); os.makedirs(J.JOURNAL_DIR); os.makedirs(os.path.join(J.JOURNAL_DIR, "z.jsonl"))
J._jrotate(os.path.join(J.JOURNAL_DIR, "z.jsonl"))
check("_jrotate: an unreadable journal is recorded, never raised", True)
# _item_since / _journal_state / history_view
check("_item_since: appeared, state, pruned", J._item_since([{"k": "appeared", "item": "A", "ts": 1}, {"k": "state", "item": "A", "ts": 2}, {"k": "pruned", "item": "A"}, {"k": "cooking"}]), {})
check("_journal_state: every kind", J._journal_state([{"k": "appeared", "item": "A"}, {"k": "state", "item": "A", "to": "done"}, {"k": "appeared", "item": "B"}, {"k": "dropped", "item": "B"}, {"k": "cooking", "to": "c"}, {"k": "cooking", "to": ""}, {"k": "other"}]), {"cooking": "c", "items": {"A": "done"}})
put("h.jsonl", "".join(json.dumps(e) + "\n" for e in [
    {"k": "cooking", "ts": 1, "to": "c"},
    {"k": "appeared", "item": "A", "ts": 2, "state": "queued"},
    {"k": "appeared", "item": "A", "ts": 3},          # an item that comes back while still open
    {"k": "state", "item": "A", "to": "done", "ts": 4},
    {"k": "state", "item": "Z", "to": "done", "ts": 4},  # never appeared: ignored
    {"k": "pruned", "item": "A", "ts": 5},
    {"k": "pruned", "item": "Z", "ts": 5},
]))
hv = J.history_view("h")
check("history_view: reopened item, pruned = done, stray events ignored", (hv["n"], sorted(x["end"] for x in hv["entries"] if x["kind"] == "item")), (2, ["done", "queued"]))
check("history_view: cooking entry", [x["text"] for x in hv["entries"] if x["kind"] == "cooking"], ["c"])

reportdb.rows = lambda fleet=None: None
check("journal_load: a fleet whose journal file cannot be opened yields no events", J.journal_load("no-such-fleet-journal"), [])
# --- repos
check("tasks_view reachable", isinstance(app.tasks_view(), dict))
print("FAILED" if bad else "ALL OK")
sys.exit(1 if bad else 0)
