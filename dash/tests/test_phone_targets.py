#!/usr/bin/env python3
"""Phone chat, FINDINGS-chat D + G (iPhone 15, WebKit):
D. every tap target of the composer (attach, ..., mic, send) and the Recent chats filter chips is at least 44 px (Apple's minimum; they were 38 and 36);
G (checked, not changed): with text in the box the call and ... buttons are already out of the bar; attach stays on purpose (type a caption, then attach a photo, like WhatsApp) and so does send."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, re, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
def chat_route(r):
    its = [{"id": f"id{i}", "ts": "2026-10-05T01:00:00Z", "role": "assistant" if i % 2 else "user", "text": f"message {i}"} for i in range(10)]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": "alpha-dev-1", "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": its, "more": False, "capped": False, "limit": 150, "live_now": None}))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/chat?*", chat_route)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof openChat==='function'&&window.__dkReady&&rows.length>0", timeout=20000)
        chips = pg.evaluate("[...document.querySelectorAll('#dock .dkchip')].filter(e=>e.offsetParent).map(e=>Math.round(e.getBoundingClientRect().height))")
        check("the filter chips are >= 44 px high", chips and min(chips) >= 44, chips)
        pg.evaluate("dockOpen('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlog .m.assistant", timeout=15000)
        SZ = """()=>[...document.querySelectorAll('.cw.full .cwin button')].filter(e=>e.offsetParent).map(e=>[e.className.split(' ').find(c=>/^cw(att|mic|call|cfg|send)$/.test(c))||e.className,Math.round(e.getBoundingClientRect().width),Math.round(e.getBoundingClientRect().height)])"""
        sz = pg.evaluate(SZ)
        check("empty box: every visible composer button is >= 44 x 44", sz and all(w >= 44 and h >= 44 for _, w, h in sz), sz)
        W = "()=>Math.round(document.querySelector('.cw.full .cwin textarea').getBoundingClientRect().width)"
        w0 = pg.evaluate(W)
        pg.evaluate("()=>{const t=document.querySelector('.cw.full .cwin textarea');t.value='a caption';t.dispatchEvent(new Event('input',{bubbles:true}))}")
        pg.wait_for_timeout(300)
        sz = pg.evaluate(SZ); names = [n for n, _, _ in sz]
        check("with text: send and attach stay, the call and ... buttons step aside", "cwsend" in names and "cwatt" in names and "cwcall" not in names and "cwcfg" not in names, sz)
        check("with text: every visible button is still >= 44 x 44", all(w >= 44 and h >= 44 for _, w, h in sz), sz)
        check("no page errors", page_errors(errs) == [], page_errors(errs))
        b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
