#!/usr/bin/env python3
"""FLEET-REPORT v1 reader: clamping, staleness, newest-wins across hosts, bad files. Run: python3 tests/test_fleetreports.py"""
from _page import page_source
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:70} -> {got!r}" + ("" if ok else f"   expected {want!r}"))
now = 1_792_000_000
iso = lambda t: __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime(t))
d = tempfile.mkdtemp(); app.REPORT_DIR = d
def w(n, o): open(os.path.join(d, n + ".json"), "w").write(o if isinstance(o, str) else json.dumps(o))
w("a", {"v": 1, "manager": "a-manager", "ts": iso(now - 60), "cooking": "x" * 500, "extra": {"k": 1},
        "roadmap": [{"item": "t%d" % i, "state": "weird"} for i in range(40)] + [{"state": "active"}, "junk"],
        "lanes": [{"lane": "l", "agents": ["a"] * 30 + [5, None], "doing": "d"}] * 20, "needs_human": [{"item": "ask", "why": "w", "recommendation": "r" * 300, "since": iso(now - 7200)}, {"nope": 1}]})
w("old", {"v": 1, "ts": iso(now - 46 * 60), "cooking": "c"}); w("edge", {"v": 1, "ts": iso(now - 44 * 60), "cooking": "c"}); w("nots", {"v": 1, "cooking": "c"})
w("v2", {"v": 2, "cooking": "c"}); w("notjson", "{{{"); w("list", []); w("bad name", {"v": 1}); w("boolv", {"v": True})
R = app.fleet_reports(now, {})
check("only valid v1 files with a sane name load", sorted(R), ["a", "edge", "nots", "old"])
a = R["a"]
check("cooking clamped to 160", len(a["cooking"]), 160)
check("roadmap capped at 20, unknown state -> queued, nameless dropped", (len(a["roadmap"]), a["roadmap"][0]["state"]), (20, "queued"))
check("lanes capped at 12, agents capped at 12 and typed", (len(a["lanes"]), len(a["lanes"][0]["agents"])), (12, 12))
check("needs_human keeps only items, since parsed", [(n["item"], n["since"]) for n in a["needs_human"]], [("ask", now - 7200)])
check("recommendation is read and clamped", len(a["needs_human"][0]["recommendation"]), 200)
check("unknown fields are dropped", "extra" in a, False)
check("fresh report is not stale", (a["age_s"], a["stale"]), (60, False))
check("44 min fresh, 46 min stale", (R["edge"]["stale"], R["old"]["stale"]), (False, True))
check("no timestamp = stale, age unknown", (R["nots"]["age_s"], R["nots"]["stale"]), (None, True))
rem = {"hostx": {"a": {"v": 1, "ts": iso(now - 10), "cooking": "newer"}, "b": {"v": 1, "ts": iso(now - 10), "cooking": "remote only"}, "bad name": {"v": 1}}}
R = app.fleet_reports(now, rem)
check("newest ts wins per fleet, remote-only fleet appears", (R["a"]["cooking"], R["a"]["host"], R["b"]["host"], "bad name" in R), ("newer", "hostx", "hostx", False))
check("nudge text asks for the report refresh, keeps the cct agent-status ask", all(x in app.NUDGE_TEXT for x in ("cct fleet-report set", "cct agent-status", ">2 h")) and len(app.NUDGE_TEXT) < 100 and "atomically" not in app.NUDGE_TEXT and "FLEET-REPORT-SPEC" not in app.NUDGE_TEXT, True)
o = os.path.join(d, "orgs.json"); app.ORGS_FILE = o
check("missing orgs.json -> no orgs, no error", app.load_orgs(), [])
open(o, "w").write("{{{"); check("unreadable orgs.json -> no orgs", app.load_orgs(), [])
open(o, "w").write(json.dumps({"v": 1, "_what": "x", "orgs": [{"org": "A", "mission": "m", "fleets": ["f1", "f2", "bad name", 5, "f1"], "extra": 1}, {"org": "B", "fleets": ["f2", "f3"]}, {"nope": 1}, "junk", {"org": "C", "fleets": "notalist"}]}))
check("orgs: first org wins a fleet, junk skipped, unknown fields ignored", [(x["org"], x["fleets"]) for x in app.load_orgs()], [("A", ["f1", "f2"]), ("B", ["f3"]), ("C", [])])
open(o, "w").write(json.dumps({"v": 2, "orgs": [{"org": "A", "fleets": []}]})); check("orgs: other schema version ignored", app.load_orgs(), [])
html=page_source()
check("linkify runs on the escaped text, http(s) only, noopener", ("esc(x).replace(/https?:" in html, 'rel="noopener noreferrer"' in html.split("const lk=")[1][:400]), (True, True))
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
