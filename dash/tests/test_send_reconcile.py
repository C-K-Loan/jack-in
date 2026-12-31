"""rc5 reconcile: after an unconfirmed send the dash keeps looking in the LOCAL target's transcript (verify_attempt: the same read rc0 verification uses)
and upgrades the result in place; the outcome is appended to the send audit log. Remote rows and parked sends are not reconciled."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, tempfile, time, types
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

fails = 0
def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {got!r} expected {want!r}")

app.SENDLOG = os.path.join(tempfile.mkdtemp(), "sends.jsonl")
app.RECONCILE_POLL_S, app.RECONCILE_S = 0.05, 0.6
app.DUP_WINDOW_S = 0
app.subprocess = types.SimpleNamespace(run=lambda cmd, **kw: types.SimpleNamespace(returncode=5, stdout="", stderr="") if "send" in cmd[:4] else types.SimpleNamespace(returncode=0, stdout="cct draft: 'a' input line is empty\n", stderr=""), TimeoutExpired=subprocess.TimeoutExpired)
app.known_rows = lambda: {"a": {"mapping_uuid": "u-1"}, "gpu-host:m": {"remote": True, "state": "live"}}
app.tmux_sessions = lambda: {"a": 1}
app._REMOTE["t"] = time.time()
seq = {"n": 0, "v": "delivered", "seen": None}   # delivered from the 3rd look on
def fake_verify(att, now, t_next=None):
    seq["seen"] = att
    seq["n"] += 1
    if seq["v"] == "delivered" and seq["n"] >= 3:
        return {"v": "delivered", "note": "found", "at": 1234567.0}
    return {"v": "pending" if seq["v"] == "delivered" else seq["v"], "note": "x", "at": None}
app.verify_attempt = fake_verify
def wait(res, states, t=3):
    end = time.time() + t
    while time.time() < end and res["reconcile"]["state"] not in states:
        time.sleep(0.05)
    return res["reconcile"]["state"]
def logs():
    try: return [json.loads(l) for l in open(app.SENDLOG)]
    except OSError: return []

code, res = app.send_message("a", "hello proof", human=True)
check("rc5 send starts out reconcile=pending", (res["rc"], res["reconcile"]["state"]), (5, "pending"))
check("payload found later -> confirmed with its transcript time", (wait(res, ("confirmed",)), res["reconcile"].get("at")), ("confirmed", 1234567.0))
check("verify was asked with the sender label, uuid key, rc 5", (seq["seen"]["key"], seq["seen"]["senders"][0], seq["seen"]["rc"]), ("u-1", app.browser_device({}, {})["sender"], 5))
time.sleep(0.2)
check("outcome appended to the audit log", [(l["name"], l["reconcile"], l["chars"], "head" in l) for l in logs() if "reconcile" in l], [("a", "confirmed", 11, False)])

seq.update(n=0, v="pending")
code, res = app.send_message("a", "never shows up")
check("no proof inside the window -> stays unconfirmed", wait(res, ("unconfirmed",)), "unconfirmed")
seq.update(n=0, v="unverifiable")
code, res = app.send_message("a", "codex target")
check("untraceable transcript -> unverifiable, not an error", wait(res, ("unverifiable",)), "unverifiable")
code, res = app.send_message("gpu-host:m", "remote one")
check("remote rows are not reconciled", "reconcile" in res, False)
code, res = app.send_message("a", "parked", park=True)
check("parked sends are not reconciled", "reconcile" in res, False)
time.sleep(0.2)
check("one log line per reconciled send (3)", sum("reconcile" in l for l in logs()), 3)
sys.exit(1 if fails else 0)
