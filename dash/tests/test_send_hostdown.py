"""Unreachable-host guard: a send to host:name fails fast (nothing typed, cct send never run) when the host's last poll failed or is stale;
rc5 attaches the input-line draft so the widget can tell 'typed but NOT submitted'."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, subprocess, sys, time, types
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

fails = 0
def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {got!r} expected {want!r}")

calls, draft = [], {"v": "cct draft: 'a' input line is empty\n", "rc": 0}
def run(cmd, **kw):
    calls.append(cmd)
    if cmd[:2] == ["cct", "draft"]:
        return types.SimpleNamespace(returncode=0, stdout=draft["v"], stderr="")
    return types.SimpleNamespace(returncode=draft["rc"], stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
app.DUP_WINDOW_S = 0
good = {"gpu-host:m": {"name": "gpu-host:m", "remote": True, "state": "live", "remote_state": "idle"}}
rows = dict(good)
app.known_rows = lambda: rows
app.tmux_sessions = lambda: {"a": 1}
app._REMOTE["t"] = time.time()

c, r = app.send_message("gpu-host:m", "hi")
check("healthy host: send goes through", (c, r["ok"]), (200, True))
rows.clear(); rows["gpu-host: (unreachable)"] = {"name": "gpu-host: (unreachable)", "remote": True}
n = len(calls)
c, r = app.send_message("gpu-host:m", "hi2")
check("unreachable host: 409 host unreachable, nothing run", (c, r.get("unreachable"), "host unreachable" in r["error"], len(calls) == n), (409, True, True, True))
n = len(calls)
c, r = app.send_message("gpu-host:m", "keep this text", human=True)
kept = [x for x in app.failed_sends_view("gpu-host:m") if x["text"] == "keep this text"]
check("FINDINGS-send H2: a HUMAN send refused because the host does not answer is KEPT (text survives a reload), not retried, nothing run", (c, len(kept), kept and kept[0]["state"], len(calls) == n), (409, 1, "failed", True))
c, r = app.send_message("gpu-host:m", "from a service")
check("... an automated sender's refusal keeps nothing", [x["text"] for x in app.failed_sends_view("gpu-host:m")], ["keep this text"])
# hermetic: the probe never reaches a real host (on a machine whose config lists "gpu-host" the real ssh probe ran here and failed)
probe = [True]
app._remote_hosts = lambda: ["gpu-host"]
app._remote_rows_once = lambda only=None: [{"name": "gpu-host:m", "remote": True, "state": "live"}] if probe[0] else [{"name": "gpu-host: (unreachable)", "remote": True}]
rows.clear(); rows.update(good); app._REMOTE["t"] = time.time() - 400; app.VIEW["t"] = time.time()   # the dashboard IS watched, so a poll this old is a hung poll (when nobody watches, the poll loop is paused and the host is asked instead: test_nudge_quiet)
c, r = app.send_message("gpu-host:m", "hi3")
check("stale poll, the host answers the probe: the send goes through (not refused on the poll's age)", c, 200)
rows.clear(); rows.update(good); app._REMOTE["t"] = time.time() - 400; app._REMOTE["host_t"] = {}; probe[0] = False
c, r = app.send_message("gpu-host:m", "hi3b")
check("stale poll, the host does NOT answer the probe: 409 host unreachable", (c, r.get("unreachable")), (409, True))
rows.clear(); rows.update(good); app._REMOTE["t"] = time.time() - 400; app._REMOTE["host_t"] = {}
c, r = app.send_message("gpu-host:m", "hi4", park=True)
check("stale poll + park with a known row is still allowed", c, 200)
app._REMOTE["t"] = time.time()
app.known_rows = lambda: {"a": {}}
draft["rc"] = 5; draft["v"] = "cct draft: 'a' [idle] 5 chars\nhello typed\n"
c, r = app.send_message("a", "hello typed")
check("rc5 carries the draft still in the input line", (r["rc"], (r.get("draft") or {}).get("text")), (5, "hello typed"))
sys.exit(1 if fails else 0)
