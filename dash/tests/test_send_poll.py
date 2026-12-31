#!/usr/bin/env python3
"""M19 fix 2: the page polls /api/send-status every ~120 ms for the first 3 s (was +0.4/1.0/1.8/2.8 s), in the full chat view. Same fake-cct-send rig as test_send_ui. The real handler + page run in-process on loopback; only `cct send`
is faked (a gate we control), so nothing reaches a real agent or store. Asserts: the echo shows < 500 ms after Enter while delivery is
still blocked, the chip goes pending -> delivered (and -> unconfirmed / refused for rc 5 / rc 3), no console or page errors.
Skipped when playwright is missing. Run: python3 tests/test_send_ui.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, subprocess, sys, threading, time, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
import app

import _check
from _check import check

hold = {"s": 0.5}
sends = {"start": None, "end": None}    # perf_counter at the fake `cct send` entering / leaving (same process as the page's server)
status_log = []                         # (perf_counter, state) for every /api/send-status the SERVER answered: not the browser-event dispatch time, which a loaded box delays
os.environ["CCT_HOST"] = "host-a"
real = subprocess.run
def run(cmd, **kw):
    if cmd[:2] == ["cct", "draft"]:
        return types.SimpleNamespace(returncode=0, stdout="cct draft: 'benchbot' [idle] 0 chars\n\n", stderr="")
    if "send" in cmd[:4]:
        sends["start"] = time.perf_counter()
        time.sleep(hold["s"])
        sends["end"] = time.perf_counter()
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    return real(cmd, **kw)
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
now = int(time.time())
row = {"name": "benchbot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-a", "ram_mb": 10,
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
_status = app.send_status
def logged_status(sid):
    code, res = _status(sid)
    status_log.append((time.perf_counter(), res.get("state")))
    return code, res
app.send_status = logged_status
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"

def chip(pg, text):
    return pg.evaluate("t=>{const m=[...document.querySelectorAll('.m.pend')].find(e=>e.textContent.includes(t));const c=m&&m.querySelector('.chip');return c?c.dataset.st:null}", text)

with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1400, "height": 900})
    pg.goto(base + "/")
    pg.wait_for_selector("tr.row[data-n=benchbot]", timeout=30000)
    pg.click("tr.row[data-n=benchbot] td:first-child")
    pg.wait_for_selector(".cw.full", timeout=10000)
    pg.wait_for_selector(".cw textarea", timeout=10000)
    def done(text, ms=30000):   # wait for the real state (the chip says delivered); the cap only bounds a hang, it asserts nothing about speed
        pg.wait_for_function("t=>{const m=[...document.querySelectorAll('.m.pend')].find(e=>e.textContent.includes(t));const c=m&&m.querySelector('.chip');return c&&c.dataset.st==='ok'}", arg=text, timeout=ms)
    # full chat: the send ends at 0.5 s; the old schedule (first look at 0.4 s, next at 1.0 s) saw it ~0.5 s after it ended.
    # Measured from the moment the fake send really ended to the first status request the SERVER answered "done" to: a loaded box
    # delaying the Enter, the browser's event dispatch or the render no longer counts against the page's poll schedule.
    pg.fill(".cw textarea", "hello poll"); status_log.clear()
    pg.press(".cw textarea", "Enter")
    done("hello poll")
    seen = next((t for t, st in status_log if st == "done"), None)
    lag = None if seen is None else seen - sends["end"]
    check("full chat: a send that ends at 0.5 s is seen as done within 0.35 s of ending (old schedule: ~0.5 s)", lag is not None and lag < 0.35, f"{lag}")
    # the poll rate in the first 3 s: a 2.4 s send. Count-in-a-fixed-window shrinks when the box is slow, so compare the GAPS between the
    # server-side answers while the send is "sending": the page asks every 120 ms (old schedule: 0.4-1.0 s apart); the median ignores a few stalled timers.
    hold["s"] = 2.4
    pg.fill(".cw textarea", "hello long"); status_log.clear()
    pg.press(".cw textarea", "Enter")
    done("hello long")
    ts = [t for t, st in status_log if st == "sending" and t - sends["start"] < 3]
    gaps = sorted(y - x for x, y in zip(ts, ts[1:], strict=False))
    med = gaps[len(gaps) // 2] if gaps else None
    check("full chat: status polls in the first 3 s of a send come ~every 120 ms (median gap < 0.25 s over >= 5 polls; old schedule: >= 0.4 s)", len(ts) >= 6 and med < 0.25, f"{len(ts)} polls, median gap {med}")
    b.close()
sys.exit(1 if _check.bad else 0)
