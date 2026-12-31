#!/usr/bin/env python3
"""Phone chat composer, WhatsApp-tight (from an iPhone screenshot): ONE slim row; while the REAL keyboard is open the mic stays while the box is empty (send once there is text) and the other actions are hidden, the input gets the full width, keyboard closed: mic
and actions are back; an attachment is a small thumbnail chip INSIDE the bar (x removes it), its path is never in the text (it rides in the payload) and the status line is at most a 2 s toast; no padding under the bar with the
keyboard open; the log stays at its end when the keyboard shrinks the visible area; every OTHER form field on the page is inert while the composer is focused (the iOS up/down/check accessory bar needs other fields). Real iOS
behaviour (the accessory bar really gone) needs the owner's iPhone: emulation proves the attribute side only. WebKit iPhone 15; Chromium desktop as the control. /api/send, /api/upload, /api/chat are mocked. SHOTS=<dir> saves screenshots."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("oe")
SHOTS = os.environ.get("SHOTS", "")
def shot(pg, name):
    if SHOTS: os.makedirs(SHOTS, exist_ok=True); pg.screenshot(path=os.path.join(SHOTS, name + ".png"))
SENT = []
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da63f8cfc0f01f0005000201a5f645400000000049454e44ae426082")
LOG = [{"id": str(i), "ts": "2026-12-05T04:%02d:00Z" % (i % 60), "role": "assistant" if i % 2 else "user", "text": f"line {i} " + "words " * 12} for i in range(40)]
def send_route(r):
    SENT.append(json.loads(r.request.post_data or "{}")); r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "label": "sent"}))
def up_route(r):
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "path": "/home/x/.cct/dash-uploads/shot1.png", "bytes": 681 * 1024}))
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": LOG, "more": False, "capped": False, "limit": 150, "live_now": None}))
def dock_route(r):
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"open": [], "min": [], "expanded": False, "rev": 1, "stuck": {}, "seen": {}, "recent": [], "archived": []}))
VV = """(()=>{const t=new EventTarget(),s={height:innerHeight,offsetTop:0,scale:1};
  for(const k of ['height','offsetTop','scale'])Object.defineProperty(t,k,{get:()=>s[k]});
  window.__vvSet=(h,top)=>{s.height=h;s.offsetTop=top||0;t.dispatchEvent(new Event('resize'))};
  Object.defineProperty(window,'visualViewport',{value:t,configurable:true})})()"""
def vis(pg, sel):
    return pg.evaluate("s=>{const e=document.querySelector(s);if(!e)return false;const r=e.getBoundingClientRect(),c=getComputedStyle(e);return r.width>0&&r.height>0&&c.visibility!=='hidden'&&c.display!=='none'}", sel)
def prep(pg):
    pg.route("**/api/voice", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"enabled": True}))); pg.route("**/api/send", send_route); pg.route("**/api/upload", up_route); pg.route("**/api/chat*", chat_route); pg.route("**/api/dock", dock_route)
def open_chat(pg):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady && rows.length>2", timeout=30000)
    n = pg.evaluate("rows.filter(r=>!r.junk)[0].name"); pg.evaluate("n=>openFullChat(n,'')", n); pg.wait_for_selector(".cw.full .cwin", timeout=15000); pg.wait_for_timeout(600); return n
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); prep(pg); pg.add_init_script(VV)
        n = open_chat(pg); pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_timeout(1000)
        h0 = pg.evaluate("document.querySelector('.cw.full .cwin').getBoundingClientRect().height")
        check("keyboard closed: ONE slim row (<= 60 px) with mic (empty) and the other actions visible", h0 <= 60 and vis(pg, ".cw.full .cwmic") and vis(pg, ".cw.full .cwatt"), h0)
        check("the empty input is one line (<= 46 px)", pg.evaluate("document.querySelector('.cw.full .cwin textarea').getBoundingClientRect().height") <= 46)
        # keyboard open: only send
        pg.tap(".cw.full .cwin textarea"); pg.evaluate("__vvSet(Math.round(innerHeight*0.55),0)"); pg.wait_for_timeout(500)
        check("keyboard open (the real keyboard): the mic stays while the box is empty, the other actions (attach, call, options) are hidden", vis(pg, ".cw.full .cwmic") and not vis(pg, ".cw.full .cwsend") and not vis(pg, ".cw.full .cwatt") and not vis(pg, ".cw.full .cwcall") and not vis(pg, ".cw.full .cwcfg"))
        iw, bw = pg.evaluate("[document.querySelector('.cw.full .cwin textarea').getBoundingClientRect().width, document.querySelector('.cw.full .cwin').getBoundingClientRect().width]")
        check("... and the input takes the full width (>= 78% of the bar)", iw >= bw * 0.78, (iw, bw))
        pb = pg.evaluate("parseFloat(getComputedStyle(document.querySelector('.cw.full .cwin')).paddingBottom)")
        check("no padding under the bar with the keyboard open (<= 4 px)", pb <= 4, pb)
        check("the log stays scrolled to its end when the keyboard shrinks the area", pg.evaluate("(()=>{const l=document.querySelector('.cw.full .cwlog');return l.scrollHeight-l.scrollTop-l.clientHeight<30})()"))
        lh = pg.evaluate("document.querySelector('.cw.full .cwlog').getBoundingClientRect().height")
        check("the transcript is the biggest thing above the keyboard (>= 55% of the visible height)", lh >= pg.evaluate("visualViewport.height") * 0.55, lh)
        # every other field inert
        pg.evaluate("(()=>{const i=document.createElement('input');i.id='zz1';document.body.appendChild(i);const t=document.createElement('textarea');t.id='zz2';document.body.appendChild(t)})()")
        pg.tap(".cw.full .cwin textarea", force=True); pg.wait_for_timeout(300)
        # (the helper runs on focusin: refocus to cover the late-added fields)
        pg.evaluate("document.activeElement.blur()"); pg.wait_for_timeout(300); pg.tap(".cw.full .cwin textarea"); pg.wait_for_timeout(300)
        check("composer focused: every OTHER input / textarea on the page is inert, the composer is not", pg.evaluate("document.getElementById('zz1').inert&&document.getElementById('zz2').inert&&!document.querySelector('.cw.full .cwin textarea').inert"))
        pg.evaluate("document.activeElement.blur()"); pg.wait_for_timeout(500)
        check("blur: they are restored", pg.evaluate("!document.getElementById('zz1').inert&&!document.getElementById('zz2').inert"))
        pg.evaluate("__vvSet(innerHeight,0)"); pg.wait_for_timeout(300)
        check("keyboard closed again: mic and the other actions are back", vis(pg, ".cw.full .cwmic") and vis(pg, ".cw.full .cwatt") and not vis(pg, ".cw.full .cwsend"))
        shot(pg, "composer-closed")
        # attachment
        pg.set_input_files(".cw.full .cwfile", files=[{"name": "s.png", "mimeType": "image/png", "buffer": PNG}])
        try: pg.wait_for_selector(".cw.full .cwchip", timeout=6000)
        except Exception: check("an attachment becomes a chip in the bar (and the path is not in the text)", False, pg.evaluate("document.querySelector('.cw.full .cwin textarea').value")); sys.exit(1)
        check("an attachment is a thumbnail chip INSIDE the bar, the text box stays empty (no path)", pg.evaluate("document.querySelector('.cw.full .cwin .cwchip img')!==null&&document.querySelector('.cw.full .cwin textarea').value===''"))
        check("... the thumbnails are their own row ABOVE the slim input row (bar <= 60 + 56 px), send is there and so is the mic (an image alone can be sent)", pg.evaluate("document.querySelector('.cw.full .cwin').getBoundingClientRect().height")<=116 and vis(pg, ".cw.full .cwsend") and vis(pg, ".cw.full .cwmic"))
        check("no separate thumbnail row and no 'screenshot attached ... press send' line", not vis(pg, ".cw.full .cwthumbs") and "press send" not in pg.inner_text(".cw.full .cwres"))
        pg.wait_for_timeout(2600)
        check("the status is a toast: gone after ~2 s, no line left under the bar", pg.inner_text(".cw.full .cwres").strip() == "" and not vis(pg, ".cw.full .cwres"))
        shot(pg, "composer-attached")
        pg.tap(".cw.full .cwchip button"); pg.wait_for_timeout(200)
        check("the x on the chip removes the attachment", pg.locator(".cw.full .cwchip").count() == 0)
        pg.set_input_files(".cw.full .cwfile", files=[{"name": "s.png", "mimeType": "image/png", "buffer": PNG}]); pg.wait_for_selector(".cw.full .cwchip", timeout=10000)
        pg.tap(".cw.full .cwin textarea"); pg.keyboard.type("look at this")
        pg.tap(".cw.full .cwsend"); pg.wait_for_timeout(900)
        check("send: the payload carries the text AND the hidden path", len(SENT) == 1 and SENT[0]["text"] == "look at this [screenshot: /home/x/.cct/dash-uploads/shot1.png]", SENT)
        check("... the log shows the text with a clip count, never the path; the chip is gone", "dash-uploads" not in pg.inner_text(".cw.full .cwlog") and "look at this" in pg.inner_text(".cw.full .cwlog") and pg.locator(".cw.full .cwchip").count() == 0)
        # an attachment alone can be sent
        pg.evaluate("document.activeElement.blur()"); pg.set_input_files(".cw.full .cwfile", files=[{"name": "s.png", "mimeType": "image/png", "buffer": PNG}]); pg.wait_for_selector(".cw.full .cwchip", timeout=10000)
        pg.tap(".cw.full .cwsend"); pg.wait_for_timeout(900)
        check("an attachment alone is sendable", len(SENT) == 2 and SENT[1]["text"] == "[screenshot: /home/x/.cct/dash-uploads/shot1.png]", SENT[-1:])
        # growth
        pg.tap(".cw.full .cwin textarea")
        for i in range(8): pg.keyboard.type(f"l{i}"); pg.keyboard.press("Enter")
        gh = pg.evaluate("document.querySelector('.cw.full .cwin textarea').getBoundingClientRect().height")
        check("the input grows with the text but stops at ~5 lines (<= 140 px)", 60 < gh <= 140, gh)
        shot(pg, "composer-typing")
        check("checkboxes / buttons are not made inert (only text fields): 'don't wake it' stays tappable", pg.evaluate("!document.querySelector('.cw.full .cwparkc').inert"))
        pg.evaluate("leaveFull()"); pg.wait_for_timeout(500)
        check("the composer vanishing while focused (chat left) does not leave the other fields dead", pg.evaluate("!document.getElementById('zz1').inert&&!document.getElementById('zz2').inert"))
        ctx.close(); b.close()
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1300, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); prep(pg)
        n = open_chat(pg); pg.tap(".cw.full .cwin textarea") if False else pg.click(".cw.full .cwin textarea")
        check("desktop: focusing the composer hides nothing and makes nothing inert", vis(pg, ".cw.full .cwatt") and pg.evaluate("![...document.querySelectorAll('input,textarea,select')].some(e=>e.inert)"))
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
check.finish()