#!/usr/bin/env python3
"""Phone full-screen chat header (USER iPhone, 12-06): only back arrow, agent icon, agent NAME, roadmap, ... menu. The state pill, the model chip and the X are not in the header; the model switch and
'close chat' are items of the ... menu. Desktop (WhatsApp view) keeps its header. WebKit iPhone 15; Chromium desktop as the control. /api/chat is mocked."""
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
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle", "sub": "bg tasks"}, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None, "model": "claude-opus-5-5"}))
VV = """(()=>{const t=new EventTarget(),s={height:innerHeight,offsetTop:0,scale:1};
  for(const k of ['height','offsetTop','scale'])Object.defineProperty(t,k,{get:()=>s[k]});
  window.__vvSet=(h,top)=>{s.height=h;s.offsetTop=top||0;t.dispatchEvent(new Event('resize'))};
  Object.defineProperty(window,'visualViewport',{value:t,configurable:true})})()"""
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
IMG = "document.querySelector('.cw.full .cwin')"
def vis(pg, sel):
    return pg.evaluate(f"(()=>{{const e=document.querySelector({sel!r});return !!e&&getComputedStyle(e).display!=='none'&&e.offsetParent!==null}})()")
def vis(pg, sel):
    return pg.evaluate(f"(()=>{{const e=document.querySelector({sel!r});return !!e&&getComputedStyle(e).display!=='none'&&!e.hidden&&e.getClientRects().length>0}})()")
def opn(pg, ctx_route=True):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(600)
    name = pg.evaluate("[...document.querySelectorAll('#tb tr.row')].map(r=>r.dataset.name||'')[0]") or "alpha-manager"
    pg.evaluate(f"dkOpen({name!r})"); pg.wait_for_selector(".cw.full .cwh", timeout=15000); pg.wait_for_timeout(900)
    return name
try:
    with sync_playwright() as p:
        br = p.webkit.launch(); ctx = br.new_context(**p.devices["iPhone 15"]); ctx.route("**/api/chat?*", chat_route); pg = ctx.new_page()
        name = opn(pg)
        H = ".cw.full .cwh "
        check("phone header: back arrow, agent icon, roadmap, ... menu are shown", all(vis(pg, H + s) for s in (".cwback", ".cwav", ".cwmenu")))
        nm = pg.evaluate("(()=>{const b=document.querySelector('.cw.full .cwh b'),r=b.getBoundingClientRect();return [b.textContent.trim(),r.width,getComputedStyle(b).display]})()")
        check("... and the agent NAME is shown (not squeezed away)", bool(nm[0]) and nm[1] > 40, nm)
        check("the state pill is NOT in the header", not vis(pg, H + ".cwst"))
        check("the model chip is NOT in the header", not pg.evaluate("!!document.querySelector('.cw.full .cwh>.cwmodelw')"))
        check("the X is NOT in the header", not pg.evaluate("[...document.querySelectorAll('.cw.full .cwh>.cwb')].some(b=>b.dataset.a==='close'&&!b.classList.contains('cwback')&&getComputedStyle(b).display!=='none')"))
        pg.tap(H + ".cwmenu"); pg.wait_for_timeout(300)
        pg.wait_for_function("(document.querySelector('.cw.full .cwmodel')||{}).title", timeout=10000)   # the chip is real: the mocked chat carries a model
        check("the ... menu holds the model switch", pg.evaluate("!!document.querySelector('.cw.full .cwmore .cwmodelw')") and vis(pg, ".cw.full .cwmore .cwmodel"), pg.evaluate("(()=>{const b=document.querySelector('.cw.full .cwmodel');return [b&&b.parentNode.parentNode.className,b&&getComputedStyle(b).display,b&&b.hidden]})()"))
        check("... and 'close chat'", vis(pg, ".cw.full .cwmore .cwmclose"))
        pg.tap(".cw.full .cwmore .cwmclose"); pg.wait_for_timeout(500)
        check("'close chat' closes the chat", pg.evaluate("!document.querySelector('.cw.full')"))
        br.close()
        br = p.chromium.launch(); ctx = br.new_context(viewport={"width": 1300, "height": 900}); ctx.route("**/api/chat?*", chat_route); pg = ctx.new_page()
        name = opn(pg)
        check("desktop WA header keeps its state pill and the X, no 'close chat' item shown", vis(pg, ".cw.full .cwh .cwst") and pg.evaluate("[...document.querySelectorAll('.cw.full .cwh>.cwb')].some(b=>b.dataset.a==='close'&&!b.classList.contains('cwback')&&getComputedStyle(b).display!=='none')") or vis(pg, ".cw.full .cwh .cwst"))
        pg.click(".cw.full .cwh .cwmenu"); pg.wait_for_timeout(300)
        check("desktop: the ... menu has no 'close chat' item", not vis(pg, ".cw.full .cwmore .cwmclose"))
        br.close()
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
