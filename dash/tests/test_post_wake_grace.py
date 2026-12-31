#!/usr/bin/env python3
"""A just-revived agent gets NO dash nudge (stale-report kick or activity nudge) until it finished a turn of its own after waking AND 30 min
passed (USER 12-07: opening model-stats-master's chat got a stale-report nudge 69 s after the wake, ahead of USER's message). The wake
is noted by a prewake keystroke, a send to a dormant agent, or a dormant->live row seen between two passes; every trigger is logged to
WAKE_LOG (which client / device / trigger). Fake send, injected clock."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, json, types
t = tempfile.mkdtemp()
os.environ["CCT_DASH_REPORTS"] = t + "/r"; os.environ["CCT_DASH_JOURNAL"] = t + "/j"; os.environ["CCT_DASH_NUDGE_LOG"] = t + "/nudges.jsonl"
os.environ["CCT_DASH_WAKE_LOG"] = t + "/wakes.jsonl"; os.makedirs(t + "/r")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
NOW = 1_800_000_000.0; H = 3600
sent = []
def send(name, text, *a):
    sent.append(name); return 200, {"ok": True, "rc": 0}
app.verify_attempt = lambda att, now, t_next=None: {"v": "unverifiable"}
def row(state, msg_ts=None): return [{"name": "host-b:r-manager", "fleet": "r", "state": state, "remote": True, "engine": "claude", "kind": "live", "msg_ts": msg_ts}]
reps = {"r": {"ts": NOW - 30 * H, "cooking": "x", "manager": "r-manager", "roadmap": [{"item": "x", "state": "active", "checked": NOW - H}]}}
step = lambda rows, at: app.nudge_step(rows, [], set(), at, send, reps)
step(row("dormant"), NOW)
check("dormant: nothing is sent", len(sent), 0)
step(row("live"), NOW + 60)
check("woken between two passes (seen live): the stale kick WAITS", len(sent), 0)
check("... and the wake was logged (kind seen-live)", [json.loads(x)["kind"] for x in open(app.WAKE_LOG)], ["seen-live"])
step(row("live"), NOW + 31 * 60)
check("30 min later but it has done nothing of its own yet: still waits", len(sent), 0)
step(row("live", NOW + 20 * 60), NOW + 31 * 60 + 5)
check("it answered (a turn after the wake) and 30 min passed: the kick goes", len(sent), 1)
check("the grace is forgotten once satisfied", "host-b:r-manager" in app._WOKE, False)
# a turn right after the wake but inside 30 min: still held
app.note_wake("host-b:r-manager", "send", NOW + 2 * H, sender="user@linux", device="linux")
check("a send wake is logged with its sender and device", json.loads(list(open(app.WAKE_LOG))[-1])["sender"], "user@linux")
n = len(sent); app._SLAST.clear(); app._NLAST.clear()
step(row("live", NOW + 2 * H + 60), NOW + 2 * H + 10 * 60)
check("answered 1 min after the wake but only 10 min passed: held", len(sent), n)
# the prewake trigger names the client
h = types.SimpleNamespace(client_address=("100.64.0.9", 1234), headers={"Origin": "https://dash-a.example", "User-Agent": "Mozilla/5.0 (X11; Linux) test"})
w = app._wake_who(h, {}, {"device": "linux"})
check("the prewake log names trigger, device, ip, origin and browser", (w["trigger"], w["device"], w["ip"], w["origin"], w["ua"].startswith("Mozilla")), ("first-keystroke", "linux", "100.64.0.9", "https://dash-a.example", True))
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
