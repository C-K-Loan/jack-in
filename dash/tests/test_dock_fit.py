#!/usr/bin/env python3
"""Server side of the Chats list: it holds up to 50 agents (the whole send log, not a 2000-line window) and a remote agent shows its last message (read in the background), not "no messages yet".
(The browser half of this file, the desktop micro boxes fitting the window, was deleted with the micro boxes.) `cct send` is a fake."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import json, os, subprocess, sys, tempfile, time, types
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
check = _t.checker("gw", width=96, cut=230)
now = int(time.time())
def mkrow(n, st="live", **kw):
    return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "t", "state": st, "flags": [], "loc": "linux/host-c", "ram_mb": 10,
            "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown", **kw}
NAMES = [f"agent{i}" for i in range(60)]
rows = [mkrow(n) for n in NAMES] + [mkrow("host-b2:rinfra", "dormant", remote=True)]
d = tempfile.mkdtemp(); app.SENDLOG = os.path.join(d, "sends.jsonl"); app.DOCK_FILE = os.path.join(d, "dock.json")
with open(app.SENDLOG + ".1", "w") as fh:   # an old generation: 3000 sends of one agent, then one send to every other agent long ago
    for i in range(3000):
        fh.write(json.dumps({"ts": now - 90000 + i, "name": "agent0", "sender": "user", "rc": 0}) + "\n")
with open(app.SENDLOG, "w") as fh:
    for k, n in enumerate(NAMES[1:] + ["host-b2:rinfra"]):
        fh.write(json.dumps({"ts": now - 80000 + k, "name": n, "sender": "user", "rc": 0}) + "\n")
    for i in range(2500):
        fh.write(json.dumps({"ts": now - 70000 + i, "name": "agent1", "sender": "user", "rc": 0}) + "\n")
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {n: 1 for n in NAMES}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {r["name"]: {**r, "mapping_uuid": "u-" + r["name"]} for r in rows}
app.agent_queued = lambda n: 0
app._remote_hosts = lambda: ["host-b2"]
app.SENDQ_ON = False
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
def payload(name, *a, **k):
    return 200, {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "token": "t", "rev": "r",
                 "items": [{"id": "1", "role": "assistant", "text": f"hello from {name}", "ts": iso(now - 60)}], "more": False, "live_now": None, "sendq": 0, "queued": 0}
app.chat_payload = payload
app.subprocess = types.SimpleNamespace(run=lambda cmd, **k: types.SimpleNamespace(returncode=0, stdout="", stderr=""), TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)

# ---- server side: the list ----
app._RECENT_C[1] = None
rec = app.recent_chats()["recent"]
names = [x["name"] for x in rec]
check("the Chats list holds far more than 8 agents (up to 50)", (len(rec) > 40, len(rec) <= 50), (True, True))
check("an agent the human talked to long ago still shows, even behind 5500 newer log lines of others", ("agent59" in names, "agent12" in names), (True, True))
end = time.time() + 10
while time.time() < end and "host-b2:rinfra" not in app._RLAST: time.sleep(0.05)
app._RECENT_C[1] = None
got = {x["name"]: x for x in app.recent_chats()["recent"]}
check("a remote agent shows its last message (read in the background), not 'no messages yet'", (got["host-b2:rinfra"]["last"] or {}).get("text"), "hello from host-b2:rinfra")
check("the newest chats carry their last message at once", (got["agent1"]["last"] or {}).get("text"), "hello from agent1")
app._RECENT_C[1] = None; app._LASTC.clear()
app.recent_chats()
check("older chats are filled in a few per rebuild (the list stays cheap), not all at once", len(app._LASTC) <= app.RECENT_HOT + app.RECENT_COLD_PER_BUILD, True)
app._RECENT_C[1] = None
for _ in range(8): app._RECENT_C[1] = None; app.recent_chats()
check("... and the rest follow on the next rebuilds", sum(1 for x in app.recent_chats()["recent"] if x["last"]) >= 45, True)
check.finish()