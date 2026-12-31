#!/usr/bin/env python3
"""A dash restart (crash, reboot, deploy) must not re-kick or re-ask anyone (USER 12-06): the 'last kick / ask per manager' memory is rebuilt from the nudge log by TIME (last 48 h), not from the
last 500 lines, and survives NUL bytes / torn lines in the log. Fake send; real clock for the epochs (the loader windows on now)."""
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
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
NOW = time.time(); H = 3600
sent = []
def send(name, text, *a):
    sent.append((name, text)); return 200, {"ok": True, "rc": 0}
app.verify_attempt = lambda att, now, t_next=None: {"v": "unverifiable"}
def mem_clear():
    for d in (app._SLAST, app._NLAST, app._ILAST, app._NSAMP, app._KICKED, app._KICKS, app._NFLAST): d.clear()
rows = [{"name": "host-b:r-manager", "fleet": "r", "state": "live", "remote": True, "engine": "claude", "kind": "live"}]
asks = {"needs_human": [{"item": "old ask", "checked": NOW - 5 * 86400, "agent": "r-manager"}], "roadmap": [{"item": "x", "state": "active", "checked": NOW - H}]}
reps = {"r": {"ts": NOW - 30 * H, "cooking": "x", "manager": "r-manager", **asks}}
p1 = app.nudge_step(rows, [], set(), NOW, send, reps)
check("pass 1: the stale report is kicked", (p1, len(sent)), (["host-b:r-manager"], 1))
app.nudge_step(rows, [], set(), NOW + 240, send, reps)
check("pass 2: the stale ask follows (one message per pass)", len(sent), 2)
# a burst of OTHER log lines, a NUL-torn line and a bad line after them: the old last-500-lines window forgot the kick
with open(app.NUDGE_LOG, "a") as fh:
    for i in range(700):
        fh.write(json.dumps({"kind": "activity", "key": f"u{i}", "name": f"m{i}", "epoch": NOW + 300, "ok": True}) + "\n")
    fh.write("\x00" * 40 + "\n{not json\n")
    fh.write("\x00" * 40 + json.dumps({"kind": "stale", "key": "kz", "name": "kz-manager", "epoch": NOW + 310, "ok": True, "rc": 0}) + "\n")   # a torn write: NULs glued to a good line
mem_clear(); app.nudge_load_last(NOW + 600)
check("restart: the kick and the ask are remembered (after 700 other lines + a NUL line)", (bool(app._SLAST), len(app._ILAST)), (True, 1))
n = len(sent)
app.nudge_step(rows, [], set(), NOW + 600, send, reps)
app.nudge_step(rows, [], set(), NOW + 840, send, reps)
check("... and the good line behind the NUL bytes was read too", "kz" in app._SLAST, True)
check("after the restart: nobody is kicked or asked again", len(sent), n)
# older than 48 h is not loaded; a day later it repeats as designed
mem_clear(); app.nudge_load_last(NOW + 3 * 86400)
check("entries older than 48 h are not loaded", (len(app._SLAST), len(app._ILAST)), (0, 0))
# F15: a FAILED stale kick (host down, rc 3) keeps its short retry across a restart; a delivered one keeps the full window
with open(app.NUDGE_LOG, "a") as fh:
    fh.write(json.dumps({"kind": "stale", "key": "kf", "name": "kf-manager", "epoch": NOW + 320, "ok": False, "rc": 3}) + "\n")
    fh.write(json.dumps({"kind": "stale", "key": "kd", "name": "kd-manager", "epoch": NOW + 320, "ok": True, "rc": 0}) + "\n")
mem_clear(); app.nudge_load_last(NOW + 600)
check("restart: a FAILED stale kick is retry-eligible after NUDGE_RETRY_S, not after the full window",
      (NOW + 320 + app.NUDGE_RETRY_S + 1 - app._SLAST["kf"] >= app.STALE_KICK_REPEAT_S, NOW + 320 + 60 - app._SLAST["kf"] >= app.STALE_KICK_REPEAT_S), (True, False))
check("restart: a DELIVERED stale kick still waits the full window", NOW + 320 + app.NUDGE_RETRY_S + 1 - app._SLAST["kd"] >= app.STALE_KICK_REPEAT_S, False)
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
