#!/usr/bin/env python3
"""Dock search: a search icon next to the Chats pill / in the list header (or '/' with the list open, Alt+K from anywhere) opens a box that fuzzy-filters ALL agents (name, fleet, host; not just the
recent list); recent and running agents rank first; arrows + Enter or a tap open that agent's chat. Desktop (Chromium) and phone (WebKit iPhone 15: full-height sheet above the keyboard,
16 px input). /api/chat is mocked."""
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
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
RES = "#dock .dkpanel .dklist .dkrow"
def names(pg): return pg.eval_on_selector_all(RES, "e=>e.map(x=>x.dataset.dk)")
def run(pg, label, phone):
    box = ".cw.full"; title = lambda: pg.get_attribute(".cw.full .cwh b", "title")   # every chat is the full chat view (the desktop one has the list on its left)
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(800)
    allr = pg.evaluate("rows.filter(r=>!r.junk).map(r=>r.name)")
    check(f"{label}: the fixture has several agents to search", len(allr) >= 8, allr)
    # make gamma-manager 'recent' (write to it, then open + close its chat), so the ranking has something to rank
    pg.evaluate("fetch('/api/send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:'gamma-manager',text:'hello from the test'})}).then(r=>r.json())"); pg.wait_for_timeout(1500)
    if phone:   # a phone: the Recent chats list is the screen with a search bar on top (no collapsed pill / icon); a chat is the full-screen view
        pg.evaluate("dkPush({touch:'gamma-manager'})"); pg.wait_for_timeout(1200); pg.evaluate("DK.pdash=false;dkRender()"); pg.wait_for_selector("#dock .dkpanel .dkph .dksb", timeout=10000)
        check(f"{label}: the list header is one compact row with a search ICON (the field is collapsed), no pill", pg.is_visible("#dock .dkph .dksb") and not pg.is_visible("#dock .dksi") and not pg.locator("#dock .dkpill").count())
        pg.evaluate("dkSearchOpen(true)"); pg.wait_for_selector("#dock .dksi", state="visible", timeout=5000)
    else:
        pg.evaluate("dkOpen('gamma-manager')"); pg.wait_for_selector(box, timeout=10000); pg.evaluate("leaveFull()"); pg.wait_for_timeout(600)
        pg.evaluate("DK.expanded=false;dkRender()"); pg.wait_for_timeout(200)
        check(f"{label}: a search icon sits next to the collapsed Chats pill", pg.is_visible("#dock .dkpw .dksb") and pg.is_visible("#dock .dkpill"))
        pg.click("#dock .dkpw .dksb"); pg.wait_for_selector("#dock .dksi", state="visible", timeout=5000)
        check(f"{label}: the icon opens the list with the search box focused", pg.evaluate("document.activeElement&&document.activeElement.classList.contains('dksi')"))
    got = names(pg)
    check(f"{label}: an opened but EMPTY search keeps the Recent list (names are searched as you type)", len(got) >= 1)
    check(f"{label}: ... the recent chat (gamma-manager) is first", got[:1] == ["gamma-manager"], got[:3])
    if phone:
        fs = pg.evaluate("parseFloat(getComputedStyle(document.querySelector('#dock .dksi')).fontSize)")
        check(f"{label}: the search input is 16 px (no iOS zoom)", fs >= 16, fs)
        bb = pg.locator("#dock .dkpanel").bounding_box(); vw, vh = pg.evaluate("[innerWidth,innerHeight]")
        check(f"{label}: the search sheet is full width", bb["x"] <= 1 and bb["width"] >= vw - 1, bb)
    pg.keyboard.type("manager"); pg.wait_for_timeout(300)
    got = names(pg)
    check(f"{label}: 'manager' keeps the managers only", got and all("manager" in n for n in got), got)
    check(f"{label}: ... recent first (gamma-manager before the rest)", got[0] == "gamma-manager", got[:3])
    pg.evaluate("dkRender()"); pg.wait_for_timeout(100)
    check(f"{label}: a re-render (the 3 s poll) keeps the focus and the text", pg.evaluate("document.activeElement.classList.contains('dksi')&&document.activeElement.value==='manager'"))
    pg.fill("#dock .dksi", "bm"); pg.wait_for_timeout(200)
    check(f"{label}: fuzzy: 'bm' finds beta-manager (letters in order)", "beta-manager" in names(pg), names(pg))
    pg.fill("#dock .dksi", "zzzzqq"); pg.wait_for_timeout(200)
    check(f"{label}: no match says so", pg.is_visible("#dock .dkempty") and names(pg) == [], names(pg))
    host = pg.evaluate("(rows.find(r=>r.loc)||{}).loc").split("/").pop()
    pg.fill("#dock .dksi", host); pg.wait_for_timeout(200)
    check(f"{label}: the host name filters too ({host})", len(names(pg)) >= 1, names(pg))
    pg.fill("#dock .dksi", "host-a"); pg.wait_for_timeout(200)
    check(f"{label}: an agent on the OTHER host (host-a:remote-1) is found too", "host-a:remote-1" in names(pg), names(pg))
    pg.fill("#dock .dksi", "beta"); pg.wait_for_timeout(200)
    got = names(pg)
    check(f"{label}: a fleet / name word narrows to beta", got and all("beta" in n for n in got) and "beta-manager" in got, got)
    # keyboard: arrows move, Enter opens
    pg.fill("#dock .dksi", "manager"); pg.wait_for_timeout(200)
    sel0 = pg.eval_on_selector(RES + ".sel", "e=>e.dataset.dk"); pg.keyboard.press("ArrowDown"); pg.wait_for_timeout(150)
    sel1 = pg.eval_on_selector(RES + ".sel", "e=>e.dataset.dk")
    check(f"{label}: ArrowDown moves the selection", sel0 != sel1, (sel0, sel1))
    pg.keyboard.press("ArrowUp"); pg.keyboard.press("ArrowUp"); pg.wait_for_timeout(150)
    sel2 = pg.eval_on_selector(RES + ".sel", "e=>e.dataset.dk")
    check(f"{label}: ArrowUp wraps to the last one", sel2 == names(pg)[-1], (sel2, names(pg)[-1]))
    pg.keyboard.press("ArrowDown"); pg.keyboard.press("ArrowDown"); pg.wait_for_timeout(150)
    want = pg.eval_on_selector(RES + ".sel", "e=>e.dataset.dk")
    if phone:
        pg.keyboard.press("Enter"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=10000); pg.wait_for_timeout(300)
        check(f"{label}: Enter opens the selected agent's full-screen chat", pg.get_attribute(".cw.full .cwh b", "title") == want, (pg.get_attribute(".cw.full .cwh b", "title"), want))
        check(f"{label}: ... and the search closes", not pg.evaluate("DK.sopen"))
        pg.evaluate("leaveFull()"); pg.wait_for_timeout(500)
    else:
        pg.keyboard.press("Enter"); pg.wait_for_selector(box, timeout=10000); pg.wait_for_timeout(300)
        check(f"{label}: Enter opens the selected agent's chat", title() == want, (title(), want))
        check(f"{label}: ... and the search closes", not pg.evaluate("DK.sopen"))
        pg.evaluate("leaveFull()"); pg.wait_for_timeout(500)
    # Escape closes the search
    pg.evaluate("DK.expanded=true;dkRender()"); pg.evaluate("document.activeElement&&document.activeElement.blur()")
    pg.keyboard.press("Alt+k"); pg.wait_for_timeout(300)
    check(f"{label}: Alt+K opens the search from anywhere", pg.evaluate("DK.sopen&&document.activeElement.classList.contains('dksi')"))
    pg.keyboard.press("Escape"); pg.wait_for_timeout(200)
    check(f"{label}: Escape closes it", not pg.evaluate("DK.sopen"))
    pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.keyboard.press("/"); pg.wait_for_timeout(300)
    check(f"{label}: '/' with the list open opens the search", pg.evaluate("DK.sopen&&document.activeElement.classList.contains('dksi')"))
    pg.keyboard.type("a/b"); pg.wait_for_timeout(150)
    check(f"{label}: a '/' typed inside the search box is just text", pg.evaluate("document.querySelector('#dock .dksi').value")=="a/b")
    pg.fill("#dock .dksi", "alpha-manager"); pg.wait_for_timeout(200)
    # tap / click a result
    if phone:
        pg.locator(RES).first.tap(); pg.wait_for_selector(".cw.full .cwin textarea", timeout=10000)
        check(f"{label}: a tap on a result opens its full-screen chat", pg.get_attribute(".cw.full .cwh b", "title") == "alpha-manager", pg.get_attribute(".cw.full .cwh b", "title"))
        pg.evaluate("leaveFull()"); pg.wait_for_timeout(400)
    else:
        pg.locator(RES).first.click(); pg.wait_for_selector(box, timeout=10000)
        check(f"{label}: a click on a result opens its chat", title() == "alpha-manager", title())
    if not phone: pg.evaluate("leaveFull()"); pg.wait_for_timeout(400)
    ov = pg.evaluate("document.documentElement.scrollWidth-document.documentElement.clientWidth")
    check(f"{label}: no horizontal page scroll", ov <= 0, ov)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        b = p.chromium.launch(); pg = b.new_context(viewport={"width": 1300, "height": 900}).new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "desktop", False); b.close()
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        pg.add_init_script("""(()=>{const t=new EventTarget(),s={height:innerHeight,offsetTop:0,scale:1};for(const k of Object.keys(s))Object.defineProperty(t,k,{get:()=>s[k]});
          window.__vvSet=(h,top)=>{s.height=h;s.offsetTop=top||0;t.dispatchEvent(new Event('resize'))};Object.defineProperty(window,'visualViewport',{value:t,configurable:true})})()""")
        run(pg, "phone (WebKit)", True)
        pg.evaluate("DK.expanded=true;dkSearchOpen(true)"); pg.wait_for_timeout(300); pg.evaluate("__vvSet(innerHeight-330,0)"); pg.wait_for_timeout(300)
        pb = pg.evaluate("(()=>{const r=document.querySelector('#dock .dkpanel').getBoundingClientRect();return [Math.round(r.top),Math.round(r.bottom),Math.round(visualViewport.height)]})()")
        check("phone (WebKit): with the keyboard up the search sheet ends at the keyboard", pb[1] <= pb[2] + 1, pb)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
check.finish()