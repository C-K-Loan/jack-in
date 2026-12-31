#!/usr/bin/env python3
"""Dock state isolation + dead agents: (1) a test dash keeps its dock/favourites files in the test sandbox (never the live server's); (2) the dock payload drops local agents that no longer exist."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import http.server, os, subprocess, sys, threading, time, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app

check = _t.checker("oe")

hold = {"s": 0.5}
os.environ["CCT_HOST"] = "host-a-os"
real = subprocess.run
def run(cmd, **kw):
    if cmd[:2] == ["cct", "draft"]:
        return types.SimpleNamespace(returncode=0, stdout="cct draft: 'benchbot' [idle] 0 chars\n\n", stderr="")
    if "send" in cmd[:4]:
        time.sleep(hold["s"])
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    return real(cmd, **kw)
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
now = int(time.time())
row = {"name": "benchbot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-c", "ram_mb": 10,
       "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row]}
app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"benchbot": 1}
app._capture = lambda n: "screen"
app.live_tail = lambda n, e: None
app.DUP_WINDOW_S = 0
app.RECONCILE_POLL_S = 0.5
app.known_rows = lambda: {"benchbot": {"name": "benchbot", "engine": "claude", "mapping_uuid": "u-b"}}
app.verify_attempt = lambda att, now, t_next=None: {"v": "pending", "note": "", "at": None}
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"

check("test sandbox: the dock file is NOT the live ~/.cct one", (app.DOCK_FILE.startswith(os.environ["CCT_DASH_DOCK"]), os.path.expanduser("~/.cct") not in app.DOCK_FILE), (True, True))
check("test sandbox: the favourites file is not the live one either", os.path.expanduser("~/.cct/dash-favs.json") != app.FAVS_FILE, True)
check("test sandbox: the wake log and the report journal are in the sandbox too (tests WRITE both)", [p.startswith(str(_bootstrap.ROOT)) for p in (app.WAKE_LOG, app.JOURNAL_DIR)], [True, True])
check("test sandbox: the failed-send log is in the sandbox, never the live ~/.cct one (tests WRITE it)", (app.FAILED_SENDS.startswith(str(_bootstrap.ROOT)), os.path.expanduser("~/.cct") in app.FAILED_SENDS), (True, False))
for n in ("benchbot", "ghost-gone", "otherhost:far"): app.dock_set({"touch": n})
pl = app.dock_payload()
check("the recent list never shows a LOCAL agent that no longer exists", "ghost-gone" not in [x["name"] for x in pl["recent"]], pl["recent"])
check("...and the stored marks are untouched (a scan that has not landed yet loses nothing)", sorted(app._dock_doc()["touched"]) == ["benchbot", "ghost-gone", "otherhost:far"], app._dock_doc())
check.finish()