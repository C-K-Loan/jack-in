"""Async send: send_message(asyncmode=True) returns 202 + send_id at once while a worker runs the exact cct send; send_status reports pending -> done."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, subprocess, sys, threading, time, types
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

fails = 0
def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {got!r} expected {want!r}")

gate, calls = threading.Event(), []
def run(cmd, **kw):
    calls.append(cmd)
    if cmd[:2] == ["cct", "draft"]:
        return types.SimpleNamespace(returncode=0, stdout="cct draft: 'a' input line is empty\n", stderr="")
    gate.wait(10)
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
app.known_rows = lambda: {"a": {}}
app.tmux_sessions = lambda: {"a": 1}

t = time.time()
code, res = app.send_message("a", "hi there", human=True, asyncmode=True)
check("returns 202 pending at once while cct send is still blocked", (code, res["pending"], time.time() - t < 0.5), (202, True, True))
sid = res["send_id"]
for _ in range(100):   # the drain worker picks it up
    if app.send_status(sid)[1]["state"] == "sending": break
    time.sleep(0.05)
check("status is sending while delivery runs", app.send_status(sid)[1]["state"], "sending")
c3, r3 = app.send_message("a", "other", asyncmode=True)
check("a second send to the same session is QUEUED behind it (M18), not refused", (c3, r3["queued"], r3["ahead"]), (202, True, 1))
check("a synchronous caller is refused while the queue is busy", app.send_message("a", "sync-now")[0], 429)
gate.set()
for _ in range(100):
    st = app.send_status(sid)[1]
    if st["state"] == "done":
        break
    time.sleep(0.05)
check("done with the real result mapping", (st["state"], st["code"], st["result"]["ok"], st["result"]["rc"]), ("done", 200, True, 0))
check("sent_as names the actual sender", st["result"]["sent_as"], app.browser_device({}, {})["sender"])
check("the exact plain send command ran", [c for c in calls if c[1] == "send"][0], ["cct", "send", "--", "a", "hi there"])
for _ in range(100):
    if app.send_status(r3["send_id"])[1]["state"] == "done": break
    time.sleep(0.05)
gate.clear()
c2, r2 = app.send_message("a", "svc", asyncmode=True); gate.set()
for _ in range(100):
    s2 = app.send_status(r2["send_id"])[1]
    if s2["state"] == "done": break
    time.sleep(0.05)
check("service sender is labelled, not unknown-agent", s2["result"]["sent_as"], "cct-harness-system")
check("unknown id is a 404", app.send_status("nope")[0], 404)
check("sync callers keep the old contract", app.send_message("a", "sync one")[1]["rc"], 0)
sys.exit(1 if fails else 0)
