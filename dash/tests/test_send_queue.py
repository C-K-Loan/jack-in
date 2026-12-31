#!/usr/bin/env python3
"""M18: the dash send queue. /api/send's path (send_message asyncmode=True) puts each message on an ordered per-target queue and returns at once; one worker
per target drains it through the same _deliver/`cct send`. Order kept, nothing dropped, nothing duplicated, a failure does not stop the rest, a restart keeps
what was waiting (and never replays what was mid-delivery). The cct call is a fake that records order and can be slowed or failed."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, threading, time, types
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
os.environ["CCT_DASH_SENDQ"] = os.path.join(str(_bootstrap.ROOT), "tmp-sendq.json")
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))

app.SENDQ_FILE = os.environ["CCT_DASH_SENDQ"]; app.SENDQ_ON = True
app.SENDLOG = os.path.join(os.path.dirname(HERE), "tmp-sendlog.jsonl")
app.known_rows = lambda: {"a": {}, "b": {}}
app.tmux_sessions = lambda: {"a": 1, "b": 1}
order, rcs, gate = [], {}, threading.Event()
gate.set()
def run(cmd, **k):
    if cmd[:2] == ["cct", "send"]:
        text = cmd[-1]; gate.wait(10)
        if text == "boom": raise subprocess.TimeoutExpired(cmd, 1)
        order.append((cmd[-2], text))
        return types.SimpleNamespace(returncode=rcs.get(text, 0), stdout="", stderr="")
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
def until(pred, t=15):
    """Wait for a STATE, never for a time: every fixed sleep this file had was a guess at how long a worker thread takes, and under load (the gate's train runs beside other work) the guess was short."""
    end = time.time() + t
    while time.time() < end:
        if pred(): return True
        time.sleep(0.01)
    return False
def wait_done(ids, t=15): return until(lambda: all(app.send_status(i)[1]["state"] == "done" for i in ids), t)
def sending(i): return app.send_status(i)[1]["state"] == "sending"
def idle(*names):
    """No drain worker is left and nothing waits for these targets."""
    with app._SEND_LOCK: return all(not app._SENDQ.get(n) and n not in app._SENDQ_ACTIVE and n not in app._SENDING for n in names)

# 1. ten messages: every POST returns at once (the delivery is blocked), they are delivered in order, each exactly once
gate.clear(); t0 = time.time(); ids = []
for i in range(10):
    c, r = app.send_message("a", f"m{i}", human=True, asyncmode=True); ids.append(r["send_id"])
    assert c == 202
check("10 sends return at once even though delivery is blocked", time.time() - t0 < 1.0)
check("the first one reached the (blocked) delivery", until(lambda: sending(ids[0])))
sts = [app.send_status(i)[1] for i in ids]
check("the first is sending, the others are queued with their place", ([s["state"] for s in sts][:3], [s.get("ahead") for s in sts][1:4]), (["sending", "queued", "queued"], [1, 2, 3]))
check("the queue depth the chat shows is 10", app.send_queue_depth("a"), 10)
gate.set()
check("all ten finish", wait_done(ids))
check("delivered in the order sent, once each", [t for n, t in order], [f"m{i}" for i in range(10)])
check("every result is the real send result", {app.send_status(i)[1]["result"]["rc"] for i in ids}, {0})
check("the queue is empty afterwards and the worker is gone", (app.send_queue_depth("a"), "a" in app._SENDQ_ACTIVE), (0, False))

# 2. two targets drain independently (a stuck one does not block the other)
order.clear(); gate.clear()
c, ra = app.send_message("a", "slow-a", asyncmode=True); until(lambda: sending(ra["send_id"]))
check("a is stuck sending", app.send_status(ra["send_id"])[1]["state"], "sending")
app.run_b = run
def run_b(cmd, **k):
    if cmd[:2] == ["cct", "send"] and cmd[-2] == "b": order.append(("b", cmd[-1])); return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    return run(cmd, **k)
app.subprocess.run = run_b
c, rb = app.send_message("b", "fast-b", asyncmode=True)
check("b is delivered while a is still stuck", wait_done([rb["send_id"]], 3) and order == [("b", "fast-b")])
app.subprocess.run = run; gate.set(); check("a finishes afterwards", wait_done([ra["send_id"]]))

# 3. a failure is reported on its own message and the rest still go, in order
order.clear(); rcs["f1"] = 3; ids = [app.send_message("a", t, asyncmode=True)[1]["send_id"] for t in ("ok1", "f1", "ok2")]
check("done", wait_done(ids))
check("the failed one says so, the others are delivered, none dropped", ([app.send_status(i)[1]["result"]["rc"] for i in ids], [t for n, t in order]), ([0, 3, 0], ["ok1", "f1", "ok2"]))
rcs.clear()
c, r = app.send_message("a", "f1", asyncmode=True)
check("a failed message can be sent again at once (it is not a duplicate)", c, 202); wait_done([r["send_id"]])
# a timeout (delivery unknown) is a result, not a hang
ids = [app.send_message("a", t, asyncmode=True)[1]["send_id"] for t in ("boom", "after-boom")]
check("a timed-out send is a warn result and the next one still goes", (wait_done(ids), app.send_status(ids[0])[1]["result"]["ok"], order[-1]), (True, False, ("a", "after-boom")))

# 4. an accidental double send is still refused, a different text is not
check("the earlier sends have all drained", until(lambda: idle("a", "b"))); order.clear(); gate.clear()
c1, _ = app.send_message("a", "same", asyncmode=True); c2, r2 = app.send_message("a", "same", asyncmode=True); c3, _ = app.send_message("a", "other", asyncmode=True)
check("an identical message inside the window is refused (409 dup), a different one is queued", (c1, c2, r2.get("dup"), c3), (202, 409, True, 202))
gate.set(); check("the double-send test sends have drained", until(lambda: idle("a")))

# 5. the cap
gate.clear(); app.SENDQ_MAX = 3
codes = [app.send_message("b", f"cap{i}", asyncmode=True)[0] for i in range(6)]
check("past SENDQ_MAX waiting, new sends are refused with a reason (429)", codes[-1], 429)
app.SENDQ_MAX = 50; gate.set(); check("the capped sends have drained (nothing of them is left to be persisted below)", until(lambda: idle("a", "b")))

# 6. the queue is persisted while messages wait, and resumed after a restart; the in-flight one is logged, never replayed
order.clear(); gate.clear()
c, rin = app.send_message("a", "inflight", human=True, asyncmode=True); until(lambda: sending(rin["send_id"]))
app.send_message("a", "waiting1", human=True, asyncmode=True); app.send_message("a", "waiting2", human=True, asyncmode=True)
saved = json.load(open(app.SENDQ_FILE))
check("the file holds the in-flight and the waiting messages", [(j["text"], j["state"]) for j in saved], [("inflight", "sending"), ("waiting1", "queued"), ("waiting2", "queued")])
check("and it is private (0600)", oct(os.stat(app.SENDQ_FILE).st_mode & 0o777), "0o600")
# simulate the restart: a NEW process state (empty queues) reading the file the old one left
copy = open(app.SENDQ_FILE).read()
gate.set(); until(lambda: idle("a") and not os.path.exists(app.SENDQ_FILE))   # the old workers finish what they hold (the test's stand-in for the old process dying is the file below)
check("with nothing waiting the file is removed", os.path.exists(app.SENDQ_FILE), False)
app._SENDJOBS.clear(); app._SENDQ.clear(); app._SENDING.clear(); order.clear()
open(app.SENDQ_FILE, "w").write(copy)
gate.clear()   # workers stay blocked: the window between "read the file" and "a worker next writes it" (a second restart in it must lose nothing)
check("resume re-queues the waiting messages only", app._sendq_resume(), 2)
check("the file survives the resume and holds exactly the waiting messages (no unlink-first window)",
      sorted(j["text"] for j in json.load(open(app.SENDQ_FILE))), ["waiting1", "waiting2"])
gate.set()
until(lambda: len(order) >= 2 and idle("a"))
check("they are delivered in order, the in-flight one is NOT sent again", [t for n, t in order], ["waiting1", "waiting2"])
check("the in-flight one is logged as restart-in-flight WITH the person's text", [x.get("text") for x in map(json.loads, open(app.SENDLOG)) if x.get("reason") == "restart-in-flight"], ["inflight"])
check("resume with no file / garbage is harmless", (app._sendq_resume(), open(app.SENDQ_FILE, "w").write("not json"), app._sendq_resume())[::2], (0, 0))
open(app.SENDQ_FILE, "w").write(json.dumps([1, {"name": 3}, {"name": "a", "text": "x", "state": "weird", "id": "z1"}])); order.clear()
check("resume skips malformed entries", (app._sendq_resume(), ), (1,)); until(lambda: idle("a"))
app.SENDQ_ON = False; check("test instances (not the real port) never persist or resume", (app._sendq_resume(),), (0,)); app.SENDQ_ON = True

# 7. unknown ids; a waiting job is not pruned; status of a finished job is pruned after 10 minutes
gate.clear(); c, r = app.send_message("a", "hold1", asyncmode=True); c, r2 = app.send_message("a", "hold2", asyncmode=True)
until(lambda: sending(r["send_id"])); app._SENDJOBS[r2["send_id"]]["t"] -= 5000
check("a waiting job older than 10 min is still known", app.send_status(r2["send_id"])[1]["state"], "queued")
gate.set(); wait_done([r["send_id"], r2["send_id"]])
check("sync callers keep their contract when idle", app.send_message("a", "sync-ok")[1]["rc"], 0)

# 8. the agent's own queue (cct ls --json `queued`, only where cct reports it) and the chat payload fields
app._LSQ.update(t=0.0, busy=False)
_seen = []
app.subprocess.run = lambda cmd, **k: (_seen.append(cmd), types.SimpleNamespace(returncode=0, stdout=json.dumps({"live": [{"name": "a", "queued": 2}, {"name": "b"}, {"name": "c", "queued": 0}]}), stderr=""))[1]
app.agent_queued("a"); until(lambda: app._LSQ["t"] > 0)
check("the poll asks for the LIVE rows only (--active: no dormant/adoptable scan)", _seen[0], ["cct", "ls", "--json", "--active"])
check("agent_queued reads `queued` from ls --json (only > 0)", (app.agent_queued("a"), app.agent_queued("b"), app.agent_queued("c")), (2, 0, 0))
app._LSQ.update(t=0.0, busy=False); app.subprocess.run = lambda cmd, **k: types.SimpleNamespace(returncode=1, stdout="", stderr="x")
app.agent_queued("a"); until(lambda: app._LSQ["t"] > 0)
check("a failing `cct ls` just means no depth", app.agent_queued("a"), 0)
app._LSQ.update(t=0.0, busy=False); app.subprocess.run = lambda cmd, **k: (_ for _ in ()).throw(OSError("no cct"))
app.agent_queued("a"); until(lambda: app._LSQ["t"] > 0)
check("no cct binary is no depth, not a crash", app.agent_queued("a"), 0)
for f in (app.SENDQ_FILE, app.SENDLOG):
    try: os.unlink(f)
    except OSError: pass
sys.exit(1 if bad else 0)
