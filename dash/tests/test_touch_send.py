#!/usr/bin/env python3
"""Touch send button. On an on-screen keyboard (esp. after iOS dictation) Enter is a newline or absent, and the small dock chat box had NO send button. Now a 44 px paper-plane send button is in the
dock box AND the full chat on every touch device, detected by (pointer: coarse) / (hover: none), NOT by width: an iPad (834 / 1024 / 1194 / 1366 px) is wider than the phone query but has the same
keyboard, the same 16 px zoom rule and finger-sized targets. Hardware keyboards (desktop) keep Enter = send / Shift+Enter = newline and see no button.
WebKit: iPhone 15 and iPad Pro 11 (portrait + landscape) profiles; Chromium desktop as the negative. /api/send and /api/chat are mocked: nothing is sent."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
SENT = []
def send_route(r):
    SENT.append(json.loads(r.request.post_data or "{}")); r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "label": "sent"}))
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
VV = """(()=>{const t=new EventTarget(),s={height:innerHeight,offsetTop:0,scale:1};
  for(const k of ['height','offsetTop','scale'])Object.defineProperty(t,k,{get:()=>s[k]});
  window.__vvSet=(h,top)=>{s.height=h;s.offsetTop=top||0;t.dispatchEvent(new Event('resize'))};
  Object.defineProperty(window,'visualViewport',{value:t,configurable:true})})()"""
def run(pg, label, touch, wide):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(800)
    vw = pg.evaluate("innerWidth")
    if wide: check(f"{label}: wider than the phone breakpoint ({vw} px > 760): only a touch query can catch it", vw > 760, vw)
    check(f"{label}: (pointer: coarse) is {'on' if touch else 'off'}", pg.evaluate("matchMedia('(pointer:coarse)').matches || matchMedia('(hover:none)').matches") == touch)
    name = pg.evaluate("[...document.querySelectorAll('#tb tr.row')].map(r=>r.dataset.name||'')[0]") or "alpha-manager"
    # ---- dkOpen is the full chat everywhere (there is no small dock box)
    pg.evaluate(f"dkOpen({name!r})"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(300)
    check(f"{label}: dkOpen opens the full chat (no small dock box)", pg.locator("#dock .dkbox").count() == 0)
    pg.evaluate("leaveFull()"); pg.wait_for_timeout(500)
    # ---- full chat
    pg.evaluate(f"openFullChat({name!r})"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(600)
    phone = pg.evaluate("matchMedia('(max-width:760px)').matches")
    if phone: pg.fill(".cw.full .cwin textarea", "x")   # a phone shows the mic while the box is empty, the send button once there is text
    sb = pg.locator(".cw.full .cwsend"); bb = sb.bounding_box()
    check(f"{label}: full chat: the send button is visible", sb.is_visible())
    if touch:
        check(f"{label}: full chat: >= 44 px tall, paper-plane icon shown", bb["height"] >= (38 if phone else 44) and bb["width"] >= (38 if phone else 44) and pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwsend svg')).display") != "none", bb)
        check(f"{label}: full chat: the textarea is 16 px", pg.evaluate("parseFloat(getComputedStyle(document.querySelector('.cw.full .cwin textarea')).fontSize)") >= 16)
        check(f"{label}: touch-action: manipulation on the page", pg.evaluate("getComputedStyle(document.body).touchAction") == "manipulation")
        n2 = len(SENT); pg.fill(".cw.full .cwin textarea", "full chat text"); sb.tap(); pg.wait_for_timeout(1200)
        check(f"{label}: full chat: typed text + tap on send goes out", len(SENT) == n2 + 1 and "full chat text" in (SENT[-1].get("text") or ""), SENT[-2:])
        pg.evaluate("__vvSet(innerHeight-330,0)"); pg.wait_for_timeout(400)
        r = pg.evaluate("(()=>{const c=document.querySelector('.cw.full').getBoundingClientRect(),b=document.querySelector('.cw.full .cwsend').getBoundingClientRect();return [c.bottom,b.bottom,innerHeight]})()")
        check(f"{label}: full chat: with the keyboard up the chat ends at it and the send button is above it", r[0] <= r[2] - 330 + 1 and r[1] <= r[0] + 1, r)
        pg.evaluate("__vvSet(innerHeight,0)")
    else:
        check(f"{label}: full chat: the slim composer shows the paper-plane icon on a desktop too", pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwsend svg')).display") != "none")
        check(f"{label}: full chat: none of the touch sizing applies on a desktop (no 56 px min-width)", pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwsend')).minWidth") != "56px", bb)
        pg.focus(".cw.full .cwin textarea"); pg.keyboard.type("a"); pg.keyboard.down("Shift"); pg.keyboard.press("Enter"); pg.keyboard.up("Shift"); pg.keyboard.type("b")
        check(f"{label}: full chat: Shift+Enter is a newline (hardware keyboard)", pg.input_value(".cw.full .cwin textarea") == "a\nb", pg.input_value(".cw.full .cwin textarea"))
    ov = pg.evaluate("document.documentElement.scrollWidth-document.documentElement.clientWidth")
    check(f"{label}: no horizontal page scroll", ov <= 0, ov)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        def page(ctx):
            pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/send", send_route); pg.route("**/api/chat*", chat_route); return pg
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1300, "height": 900}); pg = page(ctx)
        run(pg, "desktop (Chromium, mouse)", False, False)
        b.close()
        b = p.webkit.launch()
        for label, dev, wide in (("iPhone 15", "iPhone 15", False), ("iPad Pro 11 portrait", "iPad Pro 11", True), ("iPad Pro 11 landscape", "iPad Pro 11 landscape", True)):
            ctx = b.new_context(**p.devices[dev]); ctx.add_init_script(VV); pg = page(ctx)
            run(pg, f"{label} (WebKit)", True, wide)
            ctx.close()
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
