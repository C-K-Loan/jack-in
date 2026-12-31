#!/usr/bin/env python3
"""Phone full-screen chat (USER 12-05, iPhone): (1) the Roadmap button in the top bar did NOTHING you could see: it navigated to /fleet/<f> but the phone's Recent chats list (full screen) stayed on top of the page. Now the
roadmap page is VISIBLE (the list is put away) and back returns to the chat; every other top-bar button (back, home, fleet chip, roadmap, menu, close) does something. (2) Markdown tables in chat bubbles: a number or a
unit never breaks mid-value ("3,743" / "45.6 GB" stay on one line), the table scrolls sideways INSIDE the bubble (never the page), long text cells may still wrap at spaces; desktop too.
Chromium with the iPhone 15 profile (touch, 390 px) + Chromium desktop. /api/chat is mocked."""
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
TBL = ("Disk status:\n\n| disk | files | size | note |\n|---|---|---|---|\n| bulk (host-b) | 3,743 | 45.6 GB | 52% full |\n| MEDIA (dump) | 320 | 9.2 GB | still 90% full, the rest is videos and large downloads |\n"
       "| BACKUPS (toshiba) | 1,703 | 5.5 GB | 78% full |\n\nafter the table")
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [{"id": "1", "role": "assistant", "text": TBL, "ts": "2026-12-05T10:00:00Z"}], "more": False, "capped": False, "limit": 150, "live_now": None}))
def home(pg):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(600)
def open_chat(pg, n="alpha-dev-1"):
    pg.evaluate(f"openFullChat('{n}')"); pg.wait_for_selector(".cw.full .cwh", timeout=15000); pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_timeout(500)
def topmost(pg, sel):   # is the element really what the finger hits at its centre (not covered)?
    return pg.evaluate("s=>{const e=document.querySelector(s);if(!e)return false;const r=e.getBoundingClientRect(),t=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);return !!t&&(e.contains(t)||t.contains(e))}", sel)
def run(pg, label, phone):
    home(pg)
    if phone:
        # the phone's home IS the Recent chats list: open a chat from it, like USER did
        pg.evaluate("DK.pdash=false;dkRender()"); open_chat(pg)
        pg.tap(".cw.full .cwh .rmbtn"); pg.wait_for_timeout(1200)
        check(f"{label}: tap Roadmap -> /fleet/alpha", pg.evaluate("location.pathname") == "/fleet/alpha", pg.evaluate("location.pathname"))
        check(f"{label}: ... and the roadmap page is VISIBLE (not hidden under the Recent chats list)", pg.is_visible("#cards .prof") and topmost(pg, "#cards .prof h2"), (pg.is_visible("#cards .prof"), pg.evaluate("document.elementFromPoint(200,300)&&document.elementFromPoint(200,300).className")))
        pg.evaluate("history.back()"); pg.wait_for_timeout(1200)
        check(f"{label}: back returns to the chat", pg.evaluate("!!document.querySelector('.cw.full')") and "alpha-dev-1" in pg.inner_text(".cw.full .cwh"), pg.evaluate("location.pathname"))
        check(f"{label}: after coming back the Roadmap button is there again (shown, tappable)", pg.is_visible(".cw.full .cwh .rmbtn"))
        # the page's own back button too
        if pg.is_visible(".cw.full .cwh .rmbtn"): pg.tap(".cw.full .cwh .rmbtn"); pg.wait_for_timeout(1000)
        if pg.is_visible(".prof .pback"): pg.tap(".prof .pback"); pg.wait_for_timeout(1000)
        check(f"{label}: the roadmap page's own back button returns to the chat as well", pg.evaluate("!!document.querySelector('.cw.full')"), pg.evaluate("location.pathname"))
    else:
        open_chat(pg)
    # tables
    pg.evaluate("document.querySelector('.cw.full')||openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full table", timeout=15000)
    cells = pg.evaluate("""[...document.querySelectorAll('.cw.full table td')].map(td=>{const r=document.createRange();r.selectNodeContents(td);const rs=[...r.getClientRects()];return {t:td.textContent,lines:new Set(rs.map(x=>Math.round(x.top))).size}})""")
    short = [c for c in cells if c["t"] in ("3,743", "45.6 GB", "9.2 GB", "1,703", "5.5 GB", "320", "52% full", "78% full")]
    check(f"{label}: numbers and units stay on ONE line ('3,743', '45.6 GB' ...)", len(short) == 8 and all(c["lines"] == 1 for c in short), [c for c in short if c["lines"] != 1][:4] or len(short))
    long_ = [c for c in cells if c["t"].startswith("still 90%")]
    check(f"{label}: a long text cell may still wrap at spaces", len(long_) == 1 and long_[0]["lines"] >= 1)
    ov = pg.evaluate("document.documentElement.scrollWidth-document.documentElement.clientWidth")
    check(f"{label}: no page-level horizontal scroll", ov <= 0, ov)
    wrap = pg.evaluate("(()=>{const t=document.querySelector('.cw.full table'),w=t.parentElement,b=t.closest('.cwm,.msg,.bub,.cwb')||w;const cs=getComputedStyle(w);return {ox:cs.overflowX,wr:w.getBoundingClientRect().right,br:document.querySelector('.cw.full').getBoundingClientRect().right,tag:w.className}})()")
    check(f"{label}: the table sits in its own horizontally scrollable wrapper, inside the chat", wrap["ox"] in ("auto", "scroll") and wrap["wr"] <= wrap["br"] + 1, wrap)
    if phone:
        # the other top-bar buttons are not dead: the menu opens its list, close leaves the chat (back / roadmap were tapped above; the avatar is decorative, the diamond is the model chip: test_model_chip)
        pg.tap(".cw.full .cwh .cwmenu"); pg.wait_for_timeout(500)
        check(f"{label}: the top-bar menu (...) opens its list", pg.evaluate("(()=>{const m=document.querySelector('.cw.full .cwmore');return !!m&&getComputedStyle(m).display!=='none'&&m.getBoundingClientRect().height>0})()"))
        pg.tap(".cw.full .cwmore .cwmclose"); pg.wait_for_timeout(800)   # the X is not in the phone header any more: 'close chat' is an item of the ... menu
        check(f"{label}: the ... menu's 'close chat' leaves the chat", not pg.evaluate("!!document.querySelector('.cw.full')"))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        def page(ctx):
            pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
            pg.route("**/api/voice", lambda r: r.fulfill(status=200, content_type="application/json", body='{"ok":true,"enabled":true}')); return pg
        b = p.chromium.launch(); run(page(b.new_context(viewport={"width": 1300, "height": 900})), "desktop", False)
        run(page(b.new_context(**p.devices["iPhone 15"])), "iPhone 15", True)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
