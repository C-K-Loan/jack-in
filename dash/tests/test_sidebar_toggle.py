#!/usr/bin/env python3
"""Desktop full-screen chat: the left Recent-chats sidebar hides/shows (the ⟨ button beside the search, the ⟩ tab at the left edge, Ctrl/Cmd+B); the chat takes the full width; remembered in localStorage across a
reload; the phone is unchanged (no button, no tab, the key does nothing). Chromium desktop + WebKit iPhone. /api/chat mocked."""
import _bootstrap  # isolate the host profile/DB before importing the app
from _port import free_port
from _pageerr import page_errors
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
SHOT = os.environ.get("SHOT_DIR")
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:300])
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    items = [{"id": f"i{i}", "role": "assistant" if i % 2 else "user", "text": f"message {i}", "ts": 1796660000 + i * 60} for i in range(12)]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": items, "more": False, "capped": False, "limit": 150, "live_now": None}))
def up(pg): pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=60000)
def opn(pg):
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlog .m", timeout=30000); pg.wait_for_timeout(600)
BOX = "(s=>{const e=document.querySelector(s);if(!e)return null;const r=e.getBoundingClientRect();return {l:r.left,w:r.width,vis:getComputedStyle(e).display!=='none'&&r.width>0}})"
def desktop(pg):
    pg.goto(f"http://127.0.0.1:{PORT}/"); up(pg); pg.evaluate("localStorage.removeItem('cctsb')"); pg.reload(); up(pg); opn(pg)
    dock, cw = pg.evaluate(BOX, "#dock"), pg.evaluate(BOX, ".cw.full")
    check("desktop: the sidebar is shown by default, the chat sits right of it", dock["vis"] and dock["w"] > 300 and cw["l"] >= dock["w"] - 2, (dock, cw))
    check("desktop: the ⟨ button is in the sidebar header next to the search", pg.evaluate(BOX, "#dock .dkph .dksbt")["vis"] and pg.evaluate(BOX, "#dock .dkph .dksb[data-sr]")["vis"])
    check("desktop: the ⟨ button has its tooltip in the full chat (and the widget header does not, see test_widget_chips)", "Ctrl/Cmd+B" in (pg.get_attribute("#dock .dkph .dksbt", "title") or ""))
    if SHOT: pg.screenshot(path=f"{SHOT}/sidebar-shown.png")
    pg.click("#dock .dkph .dksbt"); pg.wait_for_timeout(300)
    cw = pg.evaluate(BOX, ".cw.full")
    check("desktop: the button hides the sidebar and the chat takes the full width", not pg.evaluate(BOX, "#dock")["vis"] and cw["l"] <= 1 and cw["w"] >= pg.evaluate("innerWidth") - 2, cw)
    check("desktop: the ⟩ tab shows at the left edge", pg.evaluate(BOX, "#sbtab")["vis"] and pg.evaluate(BOX, "#sbtab")["l"] <= 1)
    if SHOT: pg.screenshot(path=f"{SHOT}/sidebar-hidden.png")
    pg.reload(); up(pg); pg.wait_for_selector(".cw.full .cwlog .m", timeout=30000); pg.wait_for_timeout(500)
    check("desktop: hidden state is remembered across a reload (and the chat reopens)", not pg.evaluate(BOX, "#dock")["vis"] and pg.evaluate(BOX, ".cw.full")["l"] <= 1)
    pg.click("#sbtab"); pg.wait_for_timeout(300)
    check("desktop: the tab brings the sidebar back", pg.evaluate(BOX, "#dock")["vis"] and pg.evaluate(BOX, ".cw.full")["l"] >= 300 and not pg.evaluate(BOX, "#sbtab")["vis"])
    pg.keyboard.press("Control+b"); pg.wait_for_timeout(250)
    check("desktop: Ctrl+B hides it", not pg.evaluate(BOX, "#dock")["vis"])
    pg.keyboard.press("Control+b"); pg.wait_for_timeout(250)
    check("desktop: Ctrl+B shows it again", pg.evaluate(BOX, "#dock")["vis"] and pg.evaluate("localStorage.getItem('cctsb')") == "0")
def phone(pg):
    pg.goto(f"http://127.0.0.1:{PORT}/"); up(pg); pg.evaluate("localStorage.setItem('cctsb','1')"); pg.reload(); up(pg); opn(pg)
    check("phone: no ⟩ tab and no ⟨ button, even with the desktop flag set", not pg.evaluate(BOX, "#sbtab")["vis"] and not (pg.evaluate(BOX, "#dock .dksbt") or {"vis": False})["vis"])
    pg.keyboard.press("Control+b"); pg.wait_for_timeout(200)
    check("phone: the full chat is unchanged (full width, Ctrl+B does nothing)", pg.evaluate(BOX, ".cw.full")["w"] >= pg.evaluate("innerWidth") - 2 and pg.locator(".cw.full").count() == 1)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1400, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        desktop(pg); ctx.close(); b.close()
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        phone(pg); ctx.close(); b.close()
    check("no page errors", not page_errors(errs), page_errors(errs)[:3])
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
