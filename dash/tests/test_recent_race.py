#!/usr/bin/env python3
"""A hidden chat must never reappear on the Chats list, not even for the 3 s the list is cached: a list BUILT from the dock state before a hide must not be returned or cached after the hide
landed (generation counter). The race is forced deterministically: the hide (or unhide) fires from inside the build, right after the dock file was read."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, tempfile, time, types
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import threading
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
def mkrow(n):
    return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1, "junk": False,
            "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
NAMES = ["qbot", "rbot", "sbot"]
rows = {n: mkrow(n) for n in NAMES}
d = tempfile.mkdtemp(); app.SENDLOG = os.path.join(d, "sends.jsonl"); app.DOCK_FILE = os.path.join(d, "dock.json")
with open(app.SENDLOG, "w") as fh:
    for k, n in enumerate(NAMES):
        fh.write(json.dumps({"ts": now - 1000 + k, "name": n, "sender": "user", "rc": 0}) + "\n")
app.tmux_sessions = lambda: {n: 1 for n in NAMES}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
real_known = lambda: {n: dict(r) for n, r in rows.items()}
app.known_rows = real_known
app.agent_queued = lambda n: 0; app.SENDQ_ON = False
app._last_msgs = lambda n: (None, [])
app.subprocess = types.SimpleNamespace(run=lambda cmd, **k: types.SimpleNamespace(returncode=0, stdout="", stderr=""), TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
nm = lambda r: sorted(x["name"] for x in r["recent"])
def during_build(req):
    """known_rows() runs AFTER the build read the dock: fire one dock write there, once."""
    fired = []
    def kr():
        if not fired:
            fired.append(1); app.dock_set(req)
        return real_known()
    app.known_rows = kr
app._RECENT_C[1] = None
check("baseline: all three in the list", nm(app.recent_chats()), sorted(NAMES))
app._RECENT_C[1] = None
during_build({"hide": "rbot"})
r = app.recent_chats()
check("a hide that lands mid-build: the very list returned already leaves rbot out", nm(r), ["qbot", "sbot"])
app.known_rows = real_known
check("... and the cache does not hold a stale list either (next call, within the 3 s)", nm(app.recent_chats()), ["qbot", "sbot"])
app._RECENT_C[1] = None
during_build({"unhide": "rbot"})
check("an unhide mid-build brings it back at once, no stale list", nm(app.recent_chats()), sorted(NAMES))
app.known_rows = real_known
check("... and stays (cached list is the fresh one)", nm(app.recent_chats()), sorted(NAMES))
check("a quiet build is still cached (the 3 s cache works)", (app._RECENT_C[1] is not None, nm(app.recent_chats())), (True, sorted(NAMES)))
g = getattr(app, "_RECENT_GEN", [-1])[0]; app.dock_set({"hide": "sbot"})
check("every dock write bumps the generation", getattr(app, "_RECENT_GEN", [-1])[0] > g, True)
# F11: the send log is parsed once per change, and concurrent rebuilds are single-flight
import json as _j
real_loads = app.json.loads; n = [0]
def counting(x, *a, **k): n[0] += 1; return real_loads(x, *a, **k)
app.json.loads = counting
app._SLAST_C[0] = None; app._sendlog_last(); n1 = n[0]; app._sendlog_last(); app._sendlog_last()
check("F11 an unchanged send log is not parsed again", (n1 > 0, n[0] == n1), (True, True))
with open(app.SENDLOG, "a") as fh: fh.write(_j.dumps({"name": "newbot", "ts": time.time(), "sender": "user"}) + "\n")
check("F11 an appended line is seen", "newbot" in app._sendlog_last(), True)
app.json.loads = real_loads
builds = []; real_k = app.known_rows
def slow(): builds.append(1); time.sleep(0.3); return real_k()
app.known_rows = slow; app._RECENT_C[1] = None
ths = [threading.Thread(target=app.recent_chats) for _ in range(4)]
[t.start() for t in ths]; [t.join() for t in ths]
check("F11 four concurrent pollers cause one rebuild", len(builds), 1)
app.known_rows = real_k
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
