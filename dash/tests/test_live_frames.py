#!/usr/bin/env python3
"""Live-reply frames (WO follow-up to the streaming A/B): N 'live' frames cause ZERO chat fetches and the turn end ('idle') causes exactly ONE; the page rebuilds the reply from the first frame + the appended
suffixes (frames after the first carry only what was appended), and a frame that does not fit (a lost one) closes the stream and re-syncs with one fetch. Chromium, /api/chat mocked, no real stream needed:
the page's own frame handlers (lrPaint / lrClose) are driven directly."""
from _port import free_port, wait_listening
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
FETCH = []
def chat_route(r):
    FETCH.append(r.request.url)
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None, "live_reply": False}))
try:
    wait_listening(PORT, srv)   # fixture.py needs seconds to listen on a loaded box: page.goto before that was the net::ERR_CONNECTION_REFUSED flake
    with sync_playwright() as p:
        br = p.chromium.launch(); ctx = br.new_context(viewport={"width": 1280, "height": 800}); ctx.route("**/api/chat?*", chat_route); pg = ctx.new_page()
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(500)
        name = pg.evaluate("[...document.querySelectorAll('#tb tr.row')].map(r=>r.dataset.name||'')[0]") or "alpha-manager"
        pg.evaluate(f"dkOpen({name!r})"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(1500)
        pg.evaluate("window.__n=0;const f=window.fetch;window.fetch=(u,o)=>{if(String(u).includes('/api/chat?')&&!String(u).includes('since='))window.__n++;return f(u,o)}   // fresh full loads only: the 1 s tick's unchanged 'since' polls are not the re-fetch under test")
        paint = lambda d: pg.evaluate(f"(()=>{{const c=CH.get({name!r});return lrPaint(c,{json.dumps(d)})}})()")
        txt = lambda: pg.evaluate(f"(()=>{{const c=CH.get({name!r});const e=c.liveEl.querySelector('.lr');return e?e.textContent:null}})()")
        n0 = pg.evaluate("window.__n")
        frames = [{"spinner": "✻ Working… (1s)", "working": True, "reply": "● line 1"}, {"spinner": "✻ Working… (2s)", "working": True, "a": "\n  line 2", "n": 17}, {"spinner": "✻ Working… (3s)", "working": True, "a": "", "n": 17}, {"spinner": "✻ Working… (4s)", "working": True, "a": "\n  line 3", "n": 26}]
        ok = [paint(f) for f in frames]
        check("every frame fits and is painted from the frame itself", ok == [True] * 4, ok)
        check("the page rebuilt the whole reply from the first frame + the appended suffixes", txt() == "● line 1\n  line 2\n  line 3", txt())
        pg.wait_for_timeout(600)
        check("N live frames caused ZERO chat re-fetches (full loads)", pg.evaluate("window.__n") - n0 == 0, pg.evaluate("window.__n") - n0)
        # the turn ends: idle -> lrClose(refresh) -> exactly one fetch
        pg.evaluate(f"(()=>{{const c=CH.get({name!r});lrClose(c,{name!r},true)}})()"); pg.wait_for_timeout(1500)
        check("the turn end caused exactly ONE chat re-fetch (full load)", pg.evaluate("window.__n") - n0 == 1, pg.evaluate("window.__n") - n0)
        # a frame that does not fit (a lost frame): refuses, so the caller closes the stream and re-syncs
        paint({"spinner": "s", "working": True, "reply": "abc"})
        check("a delta frame whose length does not fit is refused (False): the stream is closed and re-synced", paint({"spinner": "s", "working": True, "a": "zz", "n": 99}) is False)
        br.close()
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
