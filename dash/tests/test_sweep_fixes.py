#!/usr/bin/env python3
"""Fixes from the 2026-12-24 dash sweep: a refused stale kick retries after NUDGE_RETRY_S, one bad DB report row / failed-sends line / favs file / task entry
no longer takes a payload or a store down, and the state payload counts the report rows it skipped."""
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, reportdb
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:200] + ("" if ok else f"   expected {want!r}"))
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
T = 1_800_000_000
good = json.dumps({"v": 1, "fleet": "f", "manager": "f-m", "host": "h", "ts": iso(T), "cooking": "c", "roadmap": [], "lanes": [{"lane": "l", "doing": "x"}], "needs_human": []})
# B1: a refused kick is retried after NUDGE_RETRY_S, local and remote path
sends = []
def send(name, text, *a, **k):
    sends.append(name); return 200, {"ok": False, "rc": 3, "label": "NOT delivered: busy"}
rows = [{"name": "f-manager", "fleet": "f", "state": "live", "mapping_uuid": "u1", "msg_ts": T - 10}]
app._FLIVE["f"] = T - 2000
app.nudge_step(rows, [], set(), T, send=send, reports={})
n0 = len(sends)
check("the first kick was attempted", n0 >= 1)
app.nudge_step(rows, [], set(), T + 100, send=send, reports={})
check("100 s later: still held", len(sends), n0)
app.nudge_step(rows, [], set(), T + app.NUDGE_RETRY_S + 5, send=send, reports={})
check("after NUDGE_RETRY_S the kick is retried (not after 2 h)", len(sends) > n0)
app.note_kick("g", "gk", "g-m", "t", {"ok": True, "rc": 0}, T)
check("a sent kick leaves _NLAST alone", "gk" not in app._NLAST)
# restart reload of a failed stale kick keeps the short retry for the nudge gate too
import tempfile
nl = os.path.join(tempfile.mkdtemp(), "n.jsonl")
app.NUDGE_LOG = nl
open(nl, "w").write(json.dumps({"kind": "stale", "key": "rk", "epoch": T, "ok": False, "rc": 3, "fleet": "f"}) + "\n")
app._NLAST.clear(); app._SLAST.clear()
app.nudge_load_last(T + 10)
check("restart: failed stale kick -> _NLAST short retry", app._NLAST["rk"], T - app.NUDGE_REPEAT_S + app.NUDGE_RETRY_S)
# B2/B3: bad DB rows are skipped and counted
reportdb.config = lambda store="fleet_reports": ("x", True)
v2 = json.dumps({"v": 2, "fleet": "f", "ts": iso(T + 60)})
for label, body in (("v2 body", v2), ("no fleet", json.dumps({"v": 1, "ts": iso(T)})), ("list body", "[1]"), ("fleet is a list", json.dumps({"v": 1, "fleet": ["x"]})), ("not json", "{oops"), ("host is a list", json.dumps({"v": 1, "fleet": "f", "host": ["h"], "ts": iso(T)})), ("host is a dict", json.dumps({"v": 1, "fleet": "f", "host": {"a": 1}, "ts": iso(T)}))):
    reportdb.rows = lambda fleet=None, b=body: [(good, 1), (b, 2)]
    app._JD.clear(); app._JDKEY.clear(); app._FRM.update(key=None, v=None)
    try:
        r = app._reports_with_hist_build(T + 100)
        raw = app.raw_report("f", T + 100)
        got = (sorted(r), app.DB_SKIPPED["n"] if label != "v2 body" or True else 0, raw is not None)
    except Exception as e:
        got = repr(e)
    check(f"bad DB row ({label}): payload builds, the good fleet stays, 1 skipped", got, (["f"], 1, True))
reportdb.rows = lambda fleet=None: [(good, 1)]
app.fleet_reports(T + 100)
check("all rows good: skipped count back to 0", app.DB_SKIPPED["n"], 0)
reportdb.config = lambda store="fleet_reports": None
# B5: one garbage line does not drop the other failed sends
app.FAILED_SENDS = os.path.join(tempfile.mkdtemp(), "fs.jsonl")
now = time.time()
open(app.FAILED_SENDS, "wb").write(json.dumps({"id": "a", "ts": now}).encode() + b"\n\x00\x00garbage\n" + b"\xff\xfe\n" + json.dumps({"id": "b", "ts": now}).encode() + b"\n")
check("failed sends: both whole rows survive a garbage line", [r["id"] for r in app._fs_read()], ["a", "b"])
app.fs_update(add={"id": "c", "ts": now}, now=now)
check("...and fs_update keeps them when it rewrites", [r["id"] for r in app._fs_read()], ["a", "b", "c"])
check("failed sends: a missing file is empty", (setattr(app, "FAILED_SENDS", app.FAILED_SENDS + ".none"), app._fs_read())[1], [])
# B4: corrupt / non-dict favourites file
for txt in ("[]", "{broken", '{"favs": 3}', '{"favs": ["x"]}'):
    open(app.FAVS_FILE, "w").write(txt)
    check(f"favs file {txt!r}: afk preview answers", app.afk_api({"mode": "preview"}, True)[0], 200)
    check(f"favs file {txt!r}: _favs_list is a list", isinstance(app._favs_list(), list))
os.unlink(app.FAVS_FILE)
check("favs file missing: empty", app._favs_list(), [])
# B6: a non-dict task entry does not blank the timeline
app.load_status_files = lambda: [{"identifier": "u", "session_name": "a", "tasks": ["oops", {"task": "t", "started_at": iso(T)}]}]
app.CACHE["data"] = {"rows": []}
check("timeline: non-dict task skipped, the good one kept", len(app.timeline_payload(T)["agents"]), 1)
sys.exit(1 if bad else 0)
