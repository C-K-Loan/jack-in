#!/usr/bin/env python3
"""The stale mark on a declared state (display only). Run: python3 tests/test_stale_status.py"""
import _bootstrap  # noqa: F401 -- isolate the host profile/DB before importing the app
import _t
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app

NOW = 1_800_000_000.0
check = _t.checker("gw", width=78, want_default=False)


def mark(row, state="blocked", at="2027-01-15T07:00:00Z"):
    dv = {"src": "status-file", "state": state, "updated_at": at}
    app._mark_stale(dv, row, NOW)
    return dv.get("status_stale_by")


live = {"name": "a", "state": "live", "msg_ts": NOW - 60}
app.STATE.clear()
check("blocked, then active long after -> by activity", mark(live), "activity")
check("its pane reads working -> by the pane", (app.STATE.__setitem__("a", {"state": "working"}), mark(live))[1], "pane")
check("its pane reads blocked too -> the word stands", (app.STATE.__setitem__("a", {"state": "blocked"}), mark(live))[1], None)
app.STATE.clear()
check("a dormant row carries no mark", mark({**live, "state": "dormant"}), None)
check("another computer's row carries no mark", mark({**live, "remote": True, "status_stale": True, "status_stale_by": "activity"}), None)
app.dashprivate.fleets = lambda: {"hush"}
private = {**live, "fleet": "hush"}
check("a private row carries no mark, stale or not", (mark(private), app.dashprivate.is_private_row(private)), (None, True))

# in the page: needs-you wins over the mark
import subprocess, time, urllib.request
from _port import free_port
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None
if sync_playwright:
    PORT = free_port()
    D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    B = f"http://127.0.0.1:{PORT}"
    CELL = "needs=>{const r=rows[0];DECL[r.name]={src:'status-file',badge:'blocked',needs_human:needs,status_stale:true,status_stale_by:'activity',age_s:14400};return agentCell(r)}"
    try:
        for _ in range(60):
            try: urllib.request.urlopen(B + "/api/sessions", timeout=1); break
            except Exception: time.sleep(0.2)
        with sync_playwright() as p:
            br = p.chromium.launch(); pg = br.new_page(); pg.goto(B + "/"); pg.wait_for_function("window.__dkReady && rows.length>=1", timeout=30000)
            red, dim = pg.evaluate(CELL, True), pg.evaluate(CELL, False)
            br.close()
        check("a stale row that needs the human keeps the red badge", ('class="ds needs"' in red, "selfstale" in red, "active since" in red), (True, False, True))
        check("one that does not is dimmed and says so", ("selfstale" in dim, 'class="ds needs"' in dim), (True, False))
    finally:
        srv.terminate(); srv.wait()

print("\nFAILED:", check.bad) if check.bad else print("\nall passed")
check.finish()
