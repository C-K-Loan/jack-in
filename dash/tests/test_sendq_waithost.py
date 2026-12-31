#!/usr/bin/env python3
"""FINDINGS-send M12 (part) + a gap in the sleeping-host queue: (1) a message that WAITS for a sleeping host is persisted like any queued one and is still waiting after a dashboard restart (it was dropped from the
queue file: the 'survives a restart' of the waiting state was not true); (2) the drain never forks `tmux` while holding the send lock (every chat poll and send status takes it)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
d = tempfile.mkdtemp(); app.SENDQ_FILE = d + "/q.json"; app.SENDQ_ON = True; app.SENDLOG = d + "/sends.jsonl"; app.DUP_WINDOW_S = 0
app.host_down = lambda name: "user did not answer"
app._dup_check = lambda *a, **k: None
row = {"name": "user:bot", "remote": True, "state": "dormant", "asleep": True, "was_live": True}
app.known_rows = lambda: {"user:bot": row}
c, b = app.send_message("user:bot", "waits across a restart", human=True) if False else app._enqueue_send("user:bot", "waits across a restart", False, True, False, row, "user@x", None, waits=True)
time.sleep(0.3)
saved = json.load(open(app.SENDQ_FILE))
check("the waiting-for-host message is in the queue file, as waithost", [(j["text"], j["state"]) for j in saved], [("waits across a restart", "waithost")])
# a restart: forget the memory, resume from the file
with app._SEND_LOCK:
    app._SENDQ.clear(); app._SENDJOBS.clear()
n = app._sendq_resume()
with app._SEND_LOCK:
    states = [j["state"] for j in app._SENDQ.get("user:bot", [])]
check("after the restart it is back and STILL waiting (not typed into an unreachable host)", (n, states), (1, ["waithost"]))
# the fork stays outside the lock
LOCKED = []
def tm():
    LOCKED.append(app._SEND_LOCK.locked()); return {"a": {}}
app.tmux_sessions = tm
app.known_rows = lambda: {"a": {}}
app._deliver = lambda name, text, *a, **k: (app._SENDING.discard(name), (200, {"ok": True, "label": "delivered"}))[1]
app._enqueue_send("a", "local one", False, True, False, None, "user@x", None)
t0 = time.time()
while time.time() - t0 < 5 and len(LOCKED) < 1: time.sleep(0.05)
time.sleep(0.6)   # the job is popped and delivered (every tmux question of the drain is in LOCKED by now)
check("the drain asked tmux (a local target) and the send lock was NEVER held at those moments", (bool(LOCKED), any(LOCKED)), (True, False))
sys.exit(1 if bad else 0)
