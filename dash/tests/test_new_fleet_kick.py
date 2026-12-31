#!/usr/bin/env python3
"""A NEW fleet (live members, no fleet report): its live manager is kicked ONCE, but only NEWFLEET_GRACE_S (15 min) after the first live member appeared. A kick that comes back rc5 (queued behind a
human draft / unconfirmed) is NOT counted as sent: it is 'pending', re-checked (a report filed since = answered; unproven after KICK_RECHECK_S = 'undelivered', shown on the card). A refused send
retries. Fake clock; local and remote (host:name) managers."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, json, time
t = tempfile.mkdtemp()
os.environ["CCT_DASH_REPORTS"] = t + "/r"; os.environ["CCT_DASH_JOURNAL"] = t + "/j"; os.environ["CCT_DASH_NUDGE_LOG"] = t + "/nudges.jsonl"; os.makedirs(t + "/r")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
NOW = 1_800_000_000.0
sent = []; R = {"v": {"ok": True, "rc": 0}}
def send(name, text, *a):
    sent.append((name, text)); return 200, dict(R["v"])
app.verify_attempt = lambda att, now, t_next=None: {"v": "unverifiable"}
mg = lambda state="live", name="nf-master", fleet="nf": {"name": name, "fleet": fleet, "state": state, "remote": ":" in name, "engine": "claude", "kind": "live"}
step = lambda dt, rows, reps: app.nudge_step(rows, [], set(), NOW + dt, send, reps)
# 1. grace
rows = [mg()]
check("first pass: the fleet's first live member just appeared -> no kick", (step(0, rows, {}), len(sent)), ([], 0))
check("14 min later: still inside the grace", (step(14 * 60, rows, {}), len(sent)), ([], 0))
check("15 min: ONE kick to the manager, text names the missing report", (step(15 * 60 + 5, rows, {}), len(sent), "NO fleet report" in sent[-1][1]), (["nf-master"], 1, True))
check("kick state sent, counted for the card", (app._KICKS["nf"]["state"], "nf" in app._KICKED), ("sent", True))
check("no second kick the same day", (step(3600, rows, {}), len(sent)), ([], 1))
# 2. the grace clock restarts when the fleet empties; a dormant manager is never kicked
for d in (app._NLAST, app._SLAST, app._KICKED, app._KICKS, app._FLIVE, app._WOKE, app._WSEEN): d.clear()
sent.clear()
sent.clear()
check("a dormant manager is never kicked (and starts no clock)", (step(0, [mg("dormant")], {}), step(2000, [mg("dormant")], {}), len(sent)), ([], [], 0))
app._WOKE.clear(); app._WSEEN.clear()   # the next section is about report age, not about a wake (the dormant->live pass above would count as one)
# 3. a fleet that HAS a (stale) report is kicked as before, no grace
rep = {"ts": NOW - 3 * 86400, "cooking": "x", "manager": "nf-master"}
check("a stale report is kicked at once (grace is for NEW fleets only)", (step(0, [mg()], {"nf": rep}), len(sent)), (["nf-master"], 1))
# 4. rc5 queued: not counted as sent; pending; answered when the report appears
for d in (app._NLAST, app._SLAST, app._KICKED, app._KICKS, app._FLIVE, app._WOKE, app._WSEEN): d.clear()
sent.clear()
sent.clear(); R["v"] = {"ok": True, "rc": 5, "out": "cct send: 'nf-master' has a human draft ... QUEUED (outbox)"}
step(0, rows, {}); step(1000, rows, {})
check("rc5 queued: state pending, queued flag, NOT counted as sent", (app._KICKS["nf"]["state"], app._KICKS["nf"]["queued"], "nf" in app._KICKED), ("pending", True, False))
check("the card view carries it (state, no volatile age)", {k: v for k, v in app.kick_view()["nf"].items() if k != "t"}, {"name": "nf-master", "state": "pending", "queued": True})
step(1000 + 600, rows, {})
check("10 min on, still pending (the recheck window is 15 min)", app._KICKS["nf"]["state"], "pending")
check("no duplicate kick while it is pending (a re-send would duplicate the queued one)", len(sent), 1)
step(1000 + 16 * 60, rows, {})
check("15 min on and unproven (remote/unverifiable): 'undelivered', still not counted as sent", (app._KICKS["nf"]["state"], "nf" in app._KICKED), ("undelivered", False))
# answered path
for d in (app._NLAST, app._SLAST, app._KICKED, app._KICKS, app._FLIVE, app._WOKE, app._WSEEN): d.clear()
sent.clear()
sent.clear(); step(0, rows, {}); step(1000, rows, {})
filed = {"nf": {"ts": NOW + 1100, "cooking": "x", "manager": "nf-master"}}
step(1200, rows, filed)
check("a report filed after the kick: answered, counted", (app._KICKS["nf"]["state"], "nf" in app._KICKED), ("answered", True))
# local transcript proof
for d in (app._NLAST, app._SLAST, app._KICKED, app._KICKS, app._FLIVE, app._WOKE, app._WSEEN): d.clear()
sent.clear()
sent.clear(); step(0, rows, {}); step(1000, rows, {})
app.verify_attempt = lambda att, now, t_next=None: {"v": "delivered"}
step(1100, rows, {})
check("the local transcript shows the kick: sent, counted", (app._KICKS["nf"]["state"], "nf" in app._KICKED), ("sent", True))
for d in (app._NLAST, app._SLAST, app._KICKED, app._KICKS, app._FLIVE, app._WOKE, app._WSEEN): d.clear()
sent.clear()
sent.clear(); app.verify_attempt = lambda att, now, t_next=None: {"v": "not-delivered"}
step(0, rows, {}); step(1000, rows, {}); step(1100, rows, {})
check("the transcript proves it is absent: undelivered at once", app._KICKS["nf"]["state"], "undelivered")
# 5. refused send retries after NUDGE_RETRY_S, once it works
for d in (app._NLAST, app._SLAST, app._KICKED, app._KICKS, app._FLIVE, app._WOKE, app._WSEEN): d.clear()
sent.clear()
sent.clear(); R["v"] = {"ok": False, "rc": 3, "label": "refused"}
step(0, rows, {}); step(1000, rows, {})
check("refused: state failed, not counted", (app._KICKS["nf"]["state"], "nf" in app._KICKED, len(sent)), ("failed", False, 1))
R["v"] = {"ok": True, "rc": 0}
step(1000 + 60, rows, {}); check("not retried inside the retry window", len(sent), 1)
step(1000 + app.NUDGE_WIN_S + 5, rows, {}); check("retried after it, and sent", (len(sent), app._KICKS["nf"]["state"]), (2, "sent"))
# 6. remote manager gets the same grace
for d in (app._NLAST, app._SLAST, app._KICKED, app._KICKS, app._FLIVE, app._WOKE, app._WSEEN): d.clear()
sent.clear()
sent.clear(); rr = [mg(name="host-b:nf-master")]
check("remote manager: no kick inside the grace", (step(0, rr, {}), step(600, rr, {}), len(sent)), ([], [], 0))
check("remote manager: ONE kick after it", (step(15 * 60 + 5, rr, {}), [s[0] for s in sent]), (["host-b:nf-master"], ["host-b:nf-master"]))
# 7. restart: a pending/failed kick never reads back as 'kicked'
open(app.NUDGE_LOG, "w").write(json.dumps({"kind": "stale", "key": "q", "fleet": "qf", "epoch": 5, "rc": 5, "ok": True}) + "\n")
app._KICKED.clear(); app.nudge_load_last()
check("restart: an rc5 kick in the log is not counted as 'kicked'", "qf" not in app._KICKED)
sys.exit(1 if bad else 0)
