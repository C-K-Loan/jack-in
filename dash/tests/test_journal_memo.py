#!/usr/bin/env python3
"""DB mode: every state recompute re-parsed every stored version of every fleet's report twice (~5000 clean_report calls, 1-2 s on user). journal_update now derives a fleet's
journal once per history state (length + last seq) and reuses it; a new stored version re-derives it, with the same result as before."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, reportdb
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:200] + ("" if ok else f"   expected {want!r}"))
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
def rep(t, rows): return json.dumps({"v": 1, "fleet": "f", "manager": "f-m", "host": "h", "ts": iso(t), "cooking": "c", "roadmap": rows, "lanes": [], "needs_human": []})
T = 1_800_000_000
hist = [(rep(T, [{"item": "a", "state": "queued"}]), 1), (rep(T + 60, [{"item": "a", "state": "active"}]), 2)]
reportdb.config = lambda store="fleet_reports": ("x", True)
reportdb.rows = lambda fleet=None: list(hist)
calls = [0]; real = app.clean_report
def counted(*a, **k):
    calls[0] += 1; return real(*a, **k)
app.clean_report = counted
app._JD.clear(); app._JDKEY.clear()
reps = {"f": {"ts": T + 60}}
app.journal_update(reps); n1 = calls[0]; first = json.dumps(app._JD["f"], sort_keys=True, default=str)
check("first derivation parses the history", n1 > 0, True)
app.journal_update(reps); app.journal_update(reps)
check("the same history again: NO re-parse (twice more)", calls[0], n1)
check("...and the derived journal is unchanged", json.dumps(app._JD["f"], sort_keys=True, default=str), first)
hist.append((rep(T + 120, [{"item": "a", "state": "done"}]), 3))
app.journal_update({"f": {"ts": T + 120}})
check("a new stored version re-derives (parses again)", calls[0] > n1, True)
check("...and the item's state change is in the journal (a -> done)", app._JD["f"]["items"].get("a") == app.clean_report(json.loads(hist[-1][0]), "f", "h")["ts"], True)
app.clean_report = real
sys.exit(1 if bad else 0)
