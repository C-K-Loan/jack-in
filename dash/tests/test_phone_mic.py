#!/usr/bin/env python3
"""Phone composer (USER, iPhone, 12-06): (1) opening a chat must not hide the mic: 'keyboard open' mode needs the REAL keyboard (visualViewport shrank), not just focus, and a phone does not autofocus the box
on open; WhatsApp rule: mic while the box is empty, send once there is text, never neither. (2) attached images are a row ABOVE the composer: the box keeps its full width, mic still there.
WebKit iPhone 15. /api/chat is mocked."""
from _port import free_port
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
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
VV = """(()=>{const t=new EventTarget(),s={height:innerHeight,offsetTop:0,scale:1};
  for(const k of ['height','offsetTop','scale'])Object.defineProperty(t,k,{get:()=>s[k]});
  window.__vvSet=(h,top)=>{s.height=h;s.offsetTop=top||0;t.dispatchEvent(new Event('resize'))};
  Object.defineProperty(window,'visualViewport',{value:t,configurable:true})})()"""
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
IMG = "document.querySelector('.cw.full .cwin')"
def vis(pg, sel):
    return pg.evaluate(f"(()=>{{const e=document.querySelector({sel!r});return !!e&&getComputedStyle(e).display!=='none'&&e.offsetParent!==null}})()")
try:
    with sync_playwright() as p:
        br = p.webkit.launch(); ctx = br.new_context(**p.devices["iPhone 15"]); ctx.route("**/api/chat?*", chat_route); ctx.add_init_script(VV); pg = ctx.new_page()
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(600)
        name = pg.evaluate("[...document.querySelectorAll('#tb tr.row')].map(r=>r.dataset.name||'')[0]") or "alpha-manager"
        pg.evaluate("VOICE=true;document.querySelectorAll('.cwmic').forEach(b=>b.hidden=false)")
        pg.evaluate(f"dkOpen({name!r})"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(800)
        pg.evaluate("VOICE=true;document.querySelectorAll('.cwmic').forEach(b=>b.hidden=false)")
        check("opening a chat on the phone does not focus the box (no keyboard)", pg.evaluate("document.activeElement.tagName") != "TEXTAREA")
        check("a fresh chat, box empty: the mic is there", vis(pg, ".cw.full .cwmic"))
        check("... the send button is not (mic when empty)", not vis(pg, ".cw.full .cwsend"))
        pg.evaluate("document.querySelector('.cw.full .cwin textarea').focus()"); pg.wait_for_timeout(300)
        check("focus WITHOUT a real keyboard (viewport unchanged): still the mic, not keyboard mode", vis(pg, ".cw.full .cwmic") and not pg.evaluate(f"{IMG}.classList.contains('kbf')"))
        pg.evaluate("window.__vvSet(innerHeight-300, 0)"); pg.wait_for_timeout(300)
        check("the keyboard really up and the box empty: the mic stays (WhatsApp), the extras go", vis(pg, ".cw.full .cwmic") and not vis(pg, ".cw.full .cwatt"))
        pg.fill(".cw.full .cwin textarea", "hello"); pg.wait_for_timeout(200)
        check("text in the box: send, no mic", vis(pg, ".cw.full .cwsend") and not vis(pg, ".cw.full .cwmic"))
        pg.fill(".cw.full .cwin textarea", ""); pg.wait_for_timeout(200)
        check("box emptied again: the mic is back, send gone", vis(pg, ".cw.full .cwmic") and not vis(pg, ".cw.full .cwsend"))
        pg.evaluate("window.__vvSet(innerHeight+300, 0)"); pg.evaluate("document.activeElement.blur()"); pg.wait_for_timeout(300)
        w0 = pg.evaluate("document.querySelector('.cw.full .cwin textarea').getBoundingClientRect().width")
        pg.evaluate(f"(()=>{{const c=CH.get({name!r});const u='data:image/png;base64,{PNG}';c.atts=[{{url:u,name:'a.png'}},{{url:u,name:'b.png'}}];chipsRender(c)}})()"); pg.wait_for_timeout(300)
        r = pg.evaluate("(()=>{const q=s=>document.querySelector('.cw.full '+s).getBoundingClientRect();return {chips:q('.cwchips'),ta:q('.cwin textarea')}})()")
        check("2 attachments: the thumbnails are a row ABOVE the box", r["chips"]["bottom"] <= r["ta"]["top"] + 1, r)
        check("... and the box keeps its width (was squeezed to ~1/3; it only gives up the send button's 44 px + gap)", r["ta"]["width"] >= w0 - 52 and r["ta"]["width"] > 150, (r["ta"]["width"], w0))
        check("... the mic is still there, and so is send (an image alone can be sent)", vis(pg, ".cw.full .cwmic") and vis(pg, ".cw.full .cwsend"))
        br.close()
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
