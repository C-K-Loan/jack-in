#!/usr/bin/env python3
"""#25: the board at fleet scale, and it never silently blanks. data() refreshes once per TTL however many callers race; state_payload()
is memoised for every viewer in a 1.5 s window; pane captures are reused while the window is unchanged and run in parallel otherwise;
/api/answer returns 202 and a job; the handler has a socket timeout; a failed whois is cached briefly; the poller's health is exposed.
Run: python3 tests/test_perf.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, subprocess, sys, threading, time, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}" + ("" if ok else f"  expected {want!r}"))

# --- C3: no stampede on cache expiry
calls = []
def slow_collect():
    calls.append(1); time.sleep(0.3); return {"rows": []}
app.collect = slow_collect
app.CACHE["data"], app.CACHE["t"] = None, 0.0
th = [threading.Thread(target=app.data) for _ in range(8)]; [t.start() for t in th]; [t.join() for t in th]
check("8 concurrent data() calls after expiry run collect() ONCE", len(calls), 1)
app.CACHE["t"] = 0.0
app.data(); check("an expired cache is refreshed by the next caller", len(calls), 2)
check("a fresh cache is served with no collect", (app.data() is app.CACHE["data"], len(calls)), (True, 2))

# --- C4: state_payload memo
n = [0]
real_sp = app._state_payload
app._state_payload = lambda: (n.__setitem__(0, n[0] + 1), {"generated": n[0]})[1]
app._SP["v"], app._SP["t"] = None, 0.0
a = app.state_payload(); b = app.state_payload()
check("two state_payload() calls inside the memo window compute once and share the object", (n[0], a is b), (1, True))
app._SP["t"] -= 5
check("after the window it recomputes", (app.state_payload()["generated"], n[0]), (2, 2))
app._state_payload = real_sp; app._SP["v"], app._SP["t"] = None, 0.0

# --- C5: captures reused while the window is unchanged, parallel otherwise, failures as None
caps = []
app._capture = lambda name, ansi=False: (caps.append(name), "screen of " + name)[1]
app._CAP.clear()
live = {"a": {"dead": False, "wactivity": 100}, "b": {"dead": False, "wactivity": 200}}
check("the first pass captures every live pane", (app._captures(["a", "b"], live), sorted(caps)), ({"a": "screen of a", "b": "screen of b"}, ["a", "b"]))
caps.clear(); app._captures(["a", "b"], live)
check("unchanged window_activity reuses the text: no fork at all", caps, [])
live["a"]["wactivity"] = 101; app._captures(["a", "b"], live)
check("a changed window is re-captured, the unchanged one is not", caps, ["a"])
del live["b"]; app._captures(["a"], live)
check("a session that vanished leaves the cache", "b" in app._CAP, False)
def boom(name, ansi=False): raise OSError("tmux gone")
app._capture = boom; app._CAP.clear()
check("a failed capture is None (classified unknown), never raised", app._captures(["a"], live), {"a": None})
app._capture = lambda name, ansi=False: (time.sleep(0.2), "x")[1]
live = {f"p{i}": {"dead": False, "wactivity": i + 1} for i in range(8)}; app._CAP.clear()
t0 = time.time(); app._captures(list(live), live)
check("8 captures of 0.2 s run in parallel (well under 1.6 s serial)", time.time() - t0 < 1.0, True)

# --- C8: the poller's health is recorded, success and failure
app.POLL_HEALTH.update(t=0.0, errors=0, last_error="")
app.poll_states_once = lambda rows, prev: None
app.CACHE["data"], app.CACHE["t"] = {"rows": []}, time.time()
app._poll_once({}); check("a good pass stamps state_t", app.POLL_HEALTH["t"] > 0, True)
def bad_poll(rows, prev): raise RuntimeError("tmux exploded")
app.poll_states_once = bad_poll
t_good = app.POLL_HEALTH["t"]; app._poll_once({})
check("a failing pass is counted and named, and state_t stays at the last GOOD pass", (app.POLL_HEALTH["errors"], "tmux exploded" in app.POLL_HEALTH["last_error"], app.POLL_HEALTH["t"]), (1, True, t_good))
app.STATE.clear(); app.CACHE["data"] = {"rows": []}
p = app.state_payload()
check("/api/state carries state_t, poll_errors and poll_error for the page's stale badge", (p["state_t"], p["poll_errors"], "tmux exploded" in p["poll_error"]), (int(t_good), 1, True))

# --- C6: /api/answer is a job
gate = threading.Event(); sends = []
def fake_send(nm, text, now, human, park, **kw):
    sends.append(nm); gate.wait(10)
    return 200, {"ok": True, "label": "sent", "t0": time.time(), "rc": 0, "sent_as": "user"}
app.send_message = fake_send
store = {"q1": {"status": "open", "name": "agent-a", "text": "ship it?", "kind": "q"}}
app.load_inbox_store = lambda: store
app.inbox_view = lambda *a, **k: None
app.current_declared = lambda now: {}
app._inbox_store_update = lambda fn: fn(store)
app.tmux_sessions = lambda: {"agent-a": 1}
t = time.time()
code, res = app.answer_questions({"mode": "each", "items": [{"id": "q1", "answer": "yes"}]}, True, asyncmode=True)
check("a sending mode returns 202 pending at once while cct send is still blocked", (code, res["pending"], time.time() - t < 0.5), (202, True, True))
aid = res["answer_id"]
check("status is pending while the send runs", app.answer_status(aid)[1]["state"], "pending")
check("mark/snooze stay synchronous (nothing to wait for)", app.answer_questions({"mode": "snooze", "ids": ["q1"], "until": time.time() + 60}, True, asyncmode=True)[0], 200)
gate.set()
for _ in range(100):
    s = app.answer_status(aid)[1]
    if s["state"] == "done": break
    time.sleep(0.05)
check("done with the real result mapping", (s["state"], s["code"], s["result"]["results"]["agent-a"]["ok"], sends), ("done", 200, True, ["agent-a"]))
check("an unknown answer id is 404", app.answer_status("nope")[0], 404)
store["q2"] = {"status": "open", "name": "agent-b", "text": "and this?", "kind": "q"}
check("the synchronous path is unchanged when asyncmode is off", app.answer_questions({"mode": "mark", "ids": ["q2"]}, True)[0], 200)

# --- C7: socket timeout and daemon threads
check("the handler has a socket timeout (a peer that sends nothing cannot hold a thread forever)", app.H.timeout, 15)
check("server threads are daemons", app.QuietServer.daemon_threads, True)

# --- whois failure caching, send_status pruning
app._TS["who"].clear()
app.ts_self = lambda: {"uid": 1, "dns": "x", "host": "x", "ip4": "100.64.0.9"}
runs = []
def fail_run(cmd, **k): runs.append(cmd); raise FileNotFoundError("no tailscale")
real_subprocess = app.subprocess
app.subprocess = types.SimpleNamespace(run=fail_run, TimeoutExpired=subprocess.TimeoutExpired, SubprocessError=subprocess.SubprocessError)
check("a failed whois refuses", app.tailnet_owner_ok("100.64.0.5"), False)
check("... and is cached for the moment", (app.tailnet_owner_ok("100.64.0.5"), len(runs)), (False, 1))
app._TS["who"]["100.64.0.5"] = (time.time() - 6, False); app.tailnet_owner_ok("100.64.0.5")
check("a FAILURE older than 5 s is re-asked (a blip no longer locks the owner out for a minute)", len(runs), 2)
app._TS["who"]["100.64.0.5"] = (time.time() - 6, True); app.tailnet_owner_ok("100.64.0.5")
check("a SUCCESS older than 5 s but under 60 s is still trusted without a whois", len(runs), 2)
app.subprocess = real_subprocess
app._SENDJOBS["old"] = {"id": "old", "state": "done", "t": time.time() - 700, "code": 200, "result": {}}
check("a stale send job is pruned on READ, not only on the next send", app.send_status("old")[0], 404)
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
