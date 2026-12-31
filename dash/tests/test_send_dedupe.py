"""send_message refuses an identical message to the same session inside DUP_WINDOW_S, but never blocks a retry of a failed send."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, subprocess, sys, types
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

fails = 0
def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {got!r} expected {want!r}")

calls, rc = [], [0]
app.known_rows = lambda: {"a": {}, "b": {}}
app.tmux_sessions = lambda: {"a": 1, "b": 1}
app.subprocess = types.SimpleNamespace(run=lambda cmd, **kw: (calls.append(cmd), types.SimpleNamespace(returncode=rc[0], stdout="", stderr=""))[1],
                                       TimeoutExpired=subprocess.TimeoutExpired)
clock = [1000.0]
app.time = types.SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0], sleep=lambda s: None)
send = lambda n, t: app.send_message(n, t)

check("first send is delivered", send("a", "hello")[0], 200)
code, res = send("a", "hello")
check("the identical message 0 s later is refused as a duplicate", (code, res.get("dup")), (409, True))
check("  ... and cct was called exactly once", len(calls), 1)
check("a different text goes through", send("a", "hello!")[0], 200)
check("the same text to ANOTHER session goes through", send("b", "hello!")[0], 200)
clock[0] += 16
check("after the window the same text is allowed again", send("a", "hello!")[0], 200)
rc[0] = 3   # cct: nothing delivered
check("a failed send (rc 3) reports its own result", send("a", "retry me")[1].get("rc"), 3)
rc[0] = 0
check("... and an immediate retry of it is NOT a duplicate", (lambda r: (r[0], r[1].get("dup")))(send("a", "retry me")), (200, None))
rc[0] = 5   # delivered-unconfirmed counts as sent
send("b", "maybe")
check("an unconfirmed (rc 5) send blocks an immediate repeat", send("b", "maybe")[1].get("dup"), True)
print("all passed" if not fails else f"FAILED: {fails}")
sys.exit(1 if fails else 0)
