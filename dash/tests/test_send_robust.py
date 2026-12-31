"""read_draft parsing, parked sends (--on-wake) for sleeping agents, and the draft detail attached to a refused send."""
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

calls, out = [], {"draft": "cct draft: 'a' input line is empty\n", "rc": 0}
def run(cmd, **kw):
    calls.append(cmd)
    if cmd[:2] == ["cct", "draft"]:
        return types.SimpleNamespace(returncode=0, stdout=out["draft"], stderr="")
    return types.SimpleNamespace(returncode=out["rc"], stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
app.known_rows = lambda: {"a": {}, "asleep": {}}
app.tmux_sessions = lambda: {"a": 1}   # "asleep" is not running

check("an empty input line reads as no draft", app.read_draft("a"), None)
out["draft"] = "cct draft: 'a' [undecidable] 25 chars\nyeah it wa gj stale paste\n"
check("a draft reads as state + text", app.read_draft("a"), {"state": "undecidable", "text": "yeah it wa gj stale paste"})
check("a bad name is not even looked up", app.read_draft("../x"), None)
n = len(calls)
out["rc"] = 3
code, res = app.send_message("a", "hello")
check("a refused send (rc 3) carries the draft that is in the way", (code, res["ok"], res["rc"], (res.get("draft") or {}).get("text")), (200, False, 3, "yeah it wa gj stale paste"))
out["rc"] = 0
code, res = app.send_message("a", "hello again")
check("a delivered send carries no draft lookup", ("draft" in res, res["ok"]), (False, True))
calls.clear()
code, res = app.send_message("asleep", "wake me with this", park=True)
norm = lambda c: c[:2] + c[4:] if c[2:4] == ["--from", "cct-harness-system"] else c   # the service names its own sends
check("a sleeping agent: parked with cct send --on-wake", (code, res["ok"], res["parked"], norm(calls[0])), (200, True, True, ["cct", "send", "--on-wake", "--", "asleep", "wake me with this"]))
code, res = app.send_message("asleep", "no park flag")
check("a sleeping agent WITHOUT park is still refused (would revive its context)", code, 409)
calls.clear()
code, res = app.send_message("a", "park while running", now=True, park=True)
check("park ignores 'now' (never types into the terminal)", norm(calls[0])[:3], ["cct", "send", "--on-wake"])
calls.clear()
app.send_message("a", "plain one"); app.send_message("a", "now one", now=True)
check("a non-browser send is named --from cct-harness-system", calls[0][2:4], ["--from", "cct-harness-system"])
check("default send is a plain cct send", norm(calls[0]), ["cct", "send", "--", "a", "plain one"])
check("'send now' is --fast", norm(calls[1]), ["cct", "send", "--fast", "--", "a", "now one"])
check("--high is never used from the dashboard", any("--high" in c for c in calls), False)
calls.clear()
# A FLAG-SHAPED BODY IS TYPED, NEVER PARSED: the `--` terminator sits before name and body, so a
# message that begins like an option ("--file /etc/passwd", "--high") reaches cct as text.
app.send_message("a", "--file /etc/passwd")
check("a flag-shaped body rides after the terminator as a positional", norm(calls[0]), ["cct", "send", "--", "a", "--file /etc/passwd"])
check("every send command carries the terminator before the target", all(c[c.index("--") + 1] == "a" for c in calls), True)
print("all passed" if not fails else f"FAILED: {fails}")
sys.exit(1 if fails else 0)
