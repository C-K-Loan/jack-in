#!/usr/bin/env python3
"""WO-A3: an open chat that has produced nothing new polls 1 s -> 2 -> 4 -> 8 s (max), and is back to 1 s at once on new output, on a send (forced refresh) and while the agent is WORKING (a reply is due).
Browser (Chromium), /api/chat mocked and every request time-stamped. NOT a loop: one run."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
ST = {"tok": "t1", "working": False, "times": []}
def chat_route(r):
    url = r.request.url; name = url.split("name=")[-1].split("&")[0]; ST["times"].append(time.time())
    base = {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "working" if ST["working"] else "idle"}, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "token": ST["tok"], "live_now": None}
    if f"since={ST['tok']}" in url: body = {**base, "unchanged": True}
    else: body = {**base, "rev": ST["tok"], "items": [], "more": False, "capped": False, "limit": 150}; ST["full"] = time.time()
    r.fulfill(status=200, content_type="application/json", body=json.dumps(body))
def gaps(): t = ST["times"]; return [round(b - a, 1) for a, b in zip(t, t[1:])]
try:
    with sync_playwright() as p:
        br = p.chromium.launch(); ctx = br.new_context(viewport={"width": 1280, "height": 800}); ctx.route("**/api/chat?*", chat_route); pg = ctx.new_page()
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(500)
        name = pg.evaluate("[...document.querySelectorAll('#tb tr.row')].map(r=>r.dataset.name||'')[0]") or "alpha-manager"
        pg.evaluate(f"dkOpen({name!r})"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000)
        pg.wait_for_timeout(1500); ST["times"].clear(); pg.wait_for_timeout(16000)   # idle chat, nothing new
        g = gaps(); check(f"idle chat: the gaps grow (>=2 s, then >=4 s) and stay under ~9 s (got {g})", len(g) >= 2 and g[0] >= 1.8 and g[1] >= 3.6 and all(x <= 9.5 for x in g), g)
        n_idle = len(ST["times"]); check(f"... about {n_idle} requests in 16 s instead of ~16", n_idle <= 7, n_idle)
        # new output: the next answer is a full one -> 1 s again
        ST["tok"] = "t2"; ST["full"] = 0; pg.wait_for_function("1", timeout=1000)
        t0 = time.time()
        while not ST["full"] and time.time() - t0 < 12: pg.wait_for_timeout(100)
        ST["times"].clear(); ST["times"].append(ST["full"]); pg.wait_for_timeout(2600)
        g = gaps(); check(f"new output: the very next poll is 1 s later (got {g})", len(g) >= 1 and g[0] <= 1.3, g)
        # let it back off again, then a send (forced refresh)
        pg.wait_for_timeout(9000); ST["times"].clear()
        pg.evaluate(f"(()=>{{const c=CH.get({name!r});c.token='';loadChat({name!r})}})()"); pg.wait_for_timeout(2600)
        g = gaps(); check(f"a forced refresh (send): polls again at once and 1 s later (got {g})", len(g) >= 1 and g[0] <= 1.3, g)
        # working agent: a reply is due, never back off
        ST["working"] = True; pg.wait_for_timeout(3000); ST["times"].clear(); pg.wait_for_timeout(6500)
        g = gaps(); check(f"agent working: no back-off, ~1 s cadence (got {g})", len(g) >= 5 and max(g) <= 1.4, g)
        # working agent whose live stream is open (a chat that is not the long-poll holder): a reply is due but the strip is pushed -> a poll every ~3-4 s, not every 1 s
        pg.evaluate(f"CH.get({name!r}).es={{readyState:1,close(){{}}}}"); pg.wait_for_timeout(6000); ST["times"].clear(); pg.wait_for_timeout(13000)
        g = gaps(); check(f"agent working + live stream open: polls back off to ~3 s, not 1 s (got {g})", len(g) >= 2 and min(g) >= 2.8 and max(g) <= 4.6, g)
        br.close()
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
