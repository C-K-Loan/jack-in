#!/usr/bin/env python3
"""Phone Recent chats header (USER 12-05): ONE compact row: a search ICON, the unread badge, a short 'dashboard >' link; no 'Recent chats' title text on screen. Tapping the icon turns the row into the search field
(autofocused, a back arrow at its left); the back arrow collapses it, a field left EMPTY collapses on blur, a field with text stays; an opened-but-empty search still shows the Recent list. Desktop keeps its header
(title + search button + bar on demand). WebKit iPhone 15; Chromium desktop as the control. /api/dock and /api/chat are mocked."""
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
names = []
def dock_route(r):
    rec = [{"name": n, "ts": 1780000000 - i, "last": {"role": "assistant", "text": "hello " + n, "ts": 1780000000 - i}, "unread": 0, "sendq": 0, "queued": 0} for i, n in enumerate(names)]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"open": [], "min": [], "expanded": False, "rev": 1, "stuck": {}, "seen": {}, "recent": rec, "ok": True}))
def vis(pg, sel):
    return pg.evaluate("s=>{const e=document.querySelector(s);if(!e)return false;const r=e.getBoundingClientRect(),c=getComputedStyle(e);return r.width>0&&r.height>0&&c.visibility!=='hidden'&&c.display!=='none'}", sel)
def run(pg, label, phone):
    pg.route("**/api/dock", dock_route)
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady && rows.length>2", timeout=30000)
    if not names:
        names.extend(pg.evaluate("rows.filter(r=>!r.junk).slice(0,3).map(r=>r.name)")); pg.reload(); pg.wait_for_function("window.__dkReady && rows.length>2", timeout=30000)
    if phone:
        pg.evaluate("DK.pdash=false;dkRender()"); pg.wait_for_selector("#dock .dkpanel .dkrow", timeout=10000)
        hb = pg.evaluate("(()=>{const h=document.querySelector('#dock .dkph').getBoundingClientRect(),b=document.querySelector('#dock .dkph b').getBoundingClientRect();return [h.height,b.width,b.height]})()")
        check("phone: the header is ONE compact row (<= 56 px) and the 'Recent chats' title takes no room on screen", hb[0] <= 56 and hb[1] <= 2 and hb[2] <= 2, hb)
        check("phone: the search icon and the 'dashboard' link are in that row; the icon is finger-sized", vis(pg, "#dock .dkph .dksb") and "dashboard" in pg.inner_text("#dock .dkph") and pg.evaluate("document.querySelector('#dock .dkph .dksb').getBoundingClientRect().width")>=44)
        check("phone: no search field until the icon is tapped", not vis(pg, "#dock .dksi"))
        pg.tap("#dock .dkph .dksb"); pg.wait_for_selector("#dock .dksi", state="visible", timeout=5000)
        check("phone: the icon expands the row into the search field, focused, with a back arrow", pg.evaluate("document.activeElement&&document.activeElement.classList.contains('dksi')") and vis(pg, "#dock .dksx") and not vis(pg, "#dock .dkph"))
        check("phone: an opened but empty search still lists the Recent chats", pg.locator("#dock .dkrow").count() >= 2 and not pg.locator("#dock .dkrow.cs").count())
        pg.fill("#dock .dksi", "manager"); pg.wait_for_timeout(300); pg.evaluate("document.activeElement.blur()"); pg.wait_for_timeout(500)
        check("phone: a field WITH text stays open on blur", vis(pg, "#dock .dksi") and pg.evaluate("DK.sopen"))
        pg.tap("#dock .dksx"); pg.wait_for_timeout(300)
        check("phone: the back arrow collapses it (text cleared, header row back)", not vis(pg, "#dock .dksi") and vis(pg, "#dock .dkph") and pg.evaluate("DK.sq")=="" and not pg.evaluate("DK.sopen"))
        pg.tap("#dock .dkph .dksb"); pg.wait_for_selector("#dock .dksi", state="visible", timeout=5000); pg.evaluate("document.activeElement.blur()"); pg.wait_for_timeout(600)
        check("phone: an EMPTY field collapses on blur", not vis(pg, "#dock .dksi") and vis(pg, "#dock .dkph"))
        pg.tap("#dock .dkph .dksb"); pg.wait_for_selector("#dock .dksi", state="visible", timeout=5000); pg.fill("#dock .dksi", "manager"); pg.wait_for_timeout(300)
        pg.tap("#dock .dkrow >> nth=0"); pg.wait_for_selector(".cw.full", timeout=10000)
        check("phone: a result tap still opens the full-screen chat", pg.locator(".cw.full").count() == 1)
    else:
        pg.wait_for_selector("#dock .dkpill"); pg.click("#dock .dkpill"); pg.wait_for_selector("#dock .dkpanel", timeout=10000)
        check("desktop: the panel keeps its title 'Chats', the search button and no always-on field", "Chats" in pg.inner_text("#dock .dkph b") and vis(pg, "#dock .dkph .dksb") and not vis(pg, "#dock .dksi") and not vis(pg, "#dock .dksx"))
        pg.click("#dock .dkph .dksb"); pg.wait_for_selector("#dock .dksi", state="visible", timeout=5000)
        check("desktop: the search opens as before (field focused, header still there, no back arrow)", pg.evaluate("document.activeElement.classList.contains('dksi')") and vis(pg, "#dock .dkph") and not vis(pg, "#dock .dksx"))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/chat*", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": "x", "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None})))
        run(pg, "iPhone", True); b.close()
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1300, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        run(pg, "desktop", False)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
