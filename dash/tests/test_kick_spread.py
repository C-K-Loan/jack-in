#!/usr/bin/env python3
"""Stale-report kicks, spread and de-nagged (USER 12-06: ONE pass kicked 12 managers at once, one of them got its kick + 3 'still valid?' asks in one second, daily):
 (1) a manager whose report only WAITS ON USER (needs_human / blocked rows, no lane or roadmap row moving) is kicked after 72 h, not 25 h;
 (2) at most KICK_PER_PASS (3) managers get the stale kick in one pass, the most overdue first, the rest on the next passes;
 (3) ONE message per manager per pass: a manager that got the kick this pass is asked nothing until the next pass.
Fake clock, local and remote (host:name) managers; /api/send is a fake."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile
t = tempfile.mkdtemp()
os.environ["CCT_DASH_REPORTS"] = t + "/r"; os.environ["CCT_DASH_JOURNAL"] = t + "/j"; os.environ["CCT_DASH_NUDGE_LOG"] = t + "/nudges.jsonl"; os.makedirs(t + "/r")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
NOW = 1_800_000_000.0
sent = []
def send(name, text, *a):
    sent.append((name, text)); return 200, {"ok": True, "rc": 0}
app.verify_attempt = lambda att, now, t_next=None: {"v": "unverifiable"}
H = 3600
def reset():
    for d in (app._SLAST, app._NLAST, app._ILAST, app._NSAMP, app._KICKED, app._KICKS, app._FLIVE): d.clear()
    sent.clear()
    app._remote_stale_kicks.__defaults__  # (touch: the function exists)
def mgr(fleet, host="host-b"):
    return {"name": f"{host}:{fleet}-manager", "fleet": fleet, "state": "live", "remote": True, "engine": "claude", "kind": "live"}
def rep(fleet, age_h, **kw):
    return {"ts": NOW - age_h * H, "cooking": "x", "manager": f"{fleet}-manager", **kw}
# ---- (1) only waiting on USER: 72 h
waiting = rep("w", 30, needs_human=[{"item": "sign key", "checked": NOW - 1 * H}], roadmap=[{"item": "r1", "state": "blocked", "checked": NOW - H}], lanes=[])
check("only_waits_on_human: needs_human + blocked row, no lane moving", app.only_waits_on_human(waiting), True)
check("... not when a lane is doing something", app.only_waits_on_human({**waiting, "lanes": [{"lane": "a", "doing": "building"}]}), False)
check("... not when a roadmap row is active", app.only_waits_on_human({**waiting, "roadmap": [{"item": "r2", "state": "active"}]}), False)
check("... not with nothing for the human to answer", app.only_waits_on_human(rep("x", 30)), False)
reset()
check("a 30 h report that only waits on USER: NOT kicked (72 h)", (app.nudge_step([mgr("w")], [], set(), NOW, send, {"w": waiting}), len(sent)), ([], 0))
reset()
w80 = {**waiting, "ts": NOW - 80 * H}
r = app.nudge_step([mgr("w")], [], set(), NOW, send, {"w": w80})
check("... kicked at 80 h, and the text says 72h", (r, "stale after 72h" in sent[0][1]), (["host-b:w-manager"], True))
reset()
check("a normal 26 h report IS kicked (25 h)", (app.nudge_step([mgr("n")], [], set(), NOW, send, {"n": rep("n", 26)}), "stale after 25h" in sent[-1][1]), (["host-b:n-manager"], True))
# ---- (2) at most 3 kicks per pass, most overdue first
reset()
fleets = [f"f{i}" for i in range(12)]
rows = [mgr(f) for f in fleets]; reps = {f: rep(f, 26 + i) for i, f in enumerate(fleets)}   # f11 is the most overdue (37 h)
p1 = app.nudge_step(rows, [], set(), NOW, send, reps)
check("12 stale managers: ONE pass kicks only 3", len(p1), 3)
check("... the most overdue first (f11, f10, f9)", p1, ["host-b:f11-manager", "host-b:f10-manager", "host-b:f9-manager"])
p2 = app.nudge_step(rows, [], set(), NOW + 240, send, reps)
check("the next pass kicks the next 3 (none twice)", (len(p2), set(p1) & set(p2)), (3, set()))
for k in range(2, 6): app.nudge_step(rows, [], set(), NOW + 240 * k, send, reps)
check("after 6 passes everyone was kicked exactly once", sorted(n for n, _ in sent), sorted(f"host-b:{f}-manager" for f in fleets))
# the same cap for LOCAL managers (the other loop)
reset()
lrows = [{"name": f"{f}-manager", "fleet": f, "state": "live", "engine": "claude", "kind": "live", "mapping_uuid": "u-" + f} for f in fleets]
lp1 = app.nudge_step(lrows, [], set(), NOW, send, reps)
check("12 stale LOCAL managers: one pass kicks only 3 (the activity nudges are not kicks)", len([n for n in lp1]), 3)
# ---- (3) one message per manager per pass: kick OR asks
reset()
asks = {"needs_human": [{"item": f"old{i}", "checked": NOW - 5 * 86400, "agent": "e-manager"} for i in range(3)], "roadmap": [{"item": "building", "state": "active", "checked": NOW - H}]}   # something is moving: not "only waiting on USER"
rows = [mgr("e")]; reps = {"e": rep("e", 30, **asks)}
p = app.nudge_step(rows, [], set(), NOW, send, reps)
check("a stale-report manager with 3 stale asks gets ONE message in the pass (the kick), not 4", (len(p), len(sent), "stale after" in sent[0][1]), (1, 1, True))
app.nudge_step(rows, [], set(), NOW + 240, send, reps)
app.nudge_step(rows, [], set(), NOW + 480, send, reps)
app.nudge_step(rows, [], set(), NOW + 720, send, reps)
check("... the asks follow one per pass on the next passes (kick + 3 asks over 4 passes)", (len(sent), [("still valid" in x) for _, x in sent]), (4, [False, True, True, True]))
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
