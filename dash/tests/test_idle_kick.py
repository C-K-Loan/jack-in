#!/usr/bin/env python3
"""USER 2026-12-09: a long-lived manager of an IDLE fleet was woken every ~25 h ("your fleet report is 25h old"), refreshed the report, and was kicked again: a daily token-burning loop. A report is stale
only when REAL activity happened after its ts: a message to a manager, a member's turn. Not: our own harness nudges (kick / ask / reply / activity) and the reply to them, nor the manager's own turn around
writing the report. Checked the same way: the 'is this ask still valid' nudge. Fake clock, fake send."""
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
NOW = 1_800_000_000.0; H = 3600; D = 86400
sent = []
def send(name, text, *a):
    sent.append((name, text)); return 200, {"ok": True, "rc": 0}
app.verify_attempt = lambda att, now, t_next=None: {"v": "unverifiable"}
def reset():
    for d in (app._NLAST, app._SLAST, app._KICKED, app._KICKS, app._FLIVE, app._WOKE, app._WSEEN, app._HARN, app._ILAST, app._NSAMP): d.clear()
    sent.clear(); open(app.NUDGE_LOG, "w").close()
row = lambda name, msg_ts, fleet="pf": {"name": name, "fleet": fleet, "state": "live", "engine": "claude", "kind": "live", "msg_ts": msg_ts}
rep = lambda ts, **k: {"ts": ts, "cooking": "x", "manager": "pf-manager", **k}
step = lambda dt, rows, reps: app.nudge_step(rows, [], set(), NOW + dt, send, reps)
# 1. idle fleet, 3 days: no kick, however old
reset(); R = rep(NOW)
rows = [row("pf-manager", NOW + 100), row("pf-w1", NOW - 5 * H)]
out = [step(d * H, rows, {"pf": R}) for d in (24, 26, 30, 48, 60, 72)]
check("idle fleet (manager's last turn is the report write itself): 3 days, 0 kicks", (out, len(sent)), ([[]] * 6, 0))
# 2. a kick that WAS earned -> report refresh -> still 0
reset(); rows = [row("pf-manager", NOW + 100), row("pf-w1", NOW + 2 * H)]   # a worker's turn after the report
r1 = step(26 * H, rows, {"pf": R})
check("a member's turn after the report + 26 h: ONE kick", (r1, len(sent)), (["pf-manager"], 1))
kt = NOW + 26 * H
rows = [row("pf-manager", kt + 300), row("pf-w1", NOW + 2 * H)]   # the manager answers the nudge (its reply moves its msg_ts), then files a fresh report
R2 = rep(kt + 280)
out = [step(26 * H + d * H, rows, {"pf": R2}) for d in (1, 24, 27, 30, 50, 80)]
check("nudge -> the manager's reply + report refresh: nothing since is activity -> 0 more kicks over 3+ days", (out, len(sent)), ([[]] * 6, 1))
# 3. the nudge reply without writing a report (reply only): the reply itself is not activity either
reset(); rows = [row("pf-manager", NOW + 3 * H), row("pf-w1", NOW + 2 * H)]
step(26 * H, rows, {"pf": R}); n1 = len(sent)
rows = [row("pf-manager", NOW + 26 * H + 600), row("pf-w1", NOW + 2 * H)]
out = [step(26 * H + d * H, rows, {"pf": R}) for d in (25, 49, 73)]
check("a nudge answered WITHOUT a report: its reply (within an hour of the nudge) is no activity, so the age alone does not re-kick", (n1, out, len(sent)), (1, [[], [], []], 1))
# 4. one real message after the refreshed report + 25 h -> one kick
reset(); R3 = rep(NOW); rows = [row("pf-manager", NOW + 100), row("pf-w1", NOW - H)]
step(10 * H, rows, {"pf": R3})
rows = [row("pf-manager", NOW + 11 * H), row("pf-w1", NOW - H)]   # USER (or an agent) writes to the manager an hour... 11 h after the report
check("one real message to the manager after the report, then 26 h: ONE kick", (step(26 * H, rows, {"pf": R3}), len(sent)), (["pf-manager"], 1))
# 5. sub-fleet member's turn counts for the parent fleet; a stranger fleet's does not
reset(); orgs = app.load_orgs; app.require_fleet_on = lambda: True; app.load_orgs = lambda: [{"fleet_parents": {"pf-sub": "pf"}}]
rows = [row("pf-manager", NOW + 100), row("s1", NOW + 2 * H, "pf-sub"), row("x1", NOW + 2 * H, "other")]
check("a sub-fleet member's turn is activity of the parent fleet", app.fleet_active_since("pf", NOW, rows), True)
rows = [row("pf-manager", NOW + 100), row("x1", NOW + 2 * H, "other")]
check("another fleet's turn is not", app.fleet_active_since("pf", NOW, rows), False)
app.load_orgs = orgs
# 5b. a worker that was sent an ask/kick nudge: the nudge and its reply are not activity; a later turn is
reset(); app._HARN["pf-w1"] = NOW + 5 * H
check("a worker's turn within an hour of our nudge to it is not activity", app.fleet_active_since("pf", NOW, [row("pf-w1", NOW + 5 * H + 600)]), False)
check("...its next real turn after that window is", app.fleet_active_since("pf", NOW, [row("pf-w1", NOW + 5 * H + 2 * H)]), True)
reset()
# 6. unknown (rows without msg_ts at all) keeps the old rule
check("rows without a msg_ts key: unknown, not idle (the old age rule)", app.fleet_active_since("pf", NOW, [{"name": "pf-manager", "fleet": "pf", "state": "live"}]), True)
# 7. the ask nudge: 'is it still valid?'
reset(); it = {"item": "need a decision", "since": NOW - 5 * D, "checked": NOW - 4 * D}
repA = rep(NOW - D, needs_human=[it], manager="pf-manager")
rows = [row("pf-manager", NOW - 5 * D)]
check("stale ask, fleet idle since it was confirmed: NO nudge", (step(0, rows, {"pf": repA}), [s for s in sent if "still valid" in s[1]]), ([], []))
rows = [row("pf-manager", NOW - 5 * D), row("pf-w1", NOW - H)]
step(0, rows, {"pf": repA})
check("stale ask + a member's turn since it was confirmed: ONE nudge", len([s for s in sent if "still valid" in s[1]]), 1)
# re-confirmed -> checked = now: not stale for 3 days, and no activity: nothing 4 days later either
reset(); it2 = {"item": "need a decision", "since": NOW - 9 * D, "checked": NOW}
repB = rep(NOW, needs_human=[it2]); rows = [row("pf-manager", NOW + 60)]
check("ask re-confirmed (checked now), idle fleet, 4 days later: 0 nudges", (step(4 * D, rows, {"pf": repB}), len(sent)), ([], 0))
sys.exit(1 if bad else 0)
