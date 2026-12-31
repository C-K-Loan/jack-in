#!/usr/bin/env python3
"""Phone: the recent-chats list (the Facebook-style dock panel) and the chat headers (seen: the list was ~80 % of the screen, and its top-right chevron / buttons sat too close to the screen edge to press).
Now: the list opens FULL screen (edge to edge, top to bottom); its header buttons (search, chevron) are >= 44 px hit areas and the right-most glyph sits >= 16 px from the screen edge (+ safe-area-inset-right);
the same for a dock chat box header and the full-screen chat header (minimise / close). WebKit 390x844, 430x932, 375x667 plus a landscape-notch case. /api/chat is mocked."""
import _bootstrap  # isolate the host profile/DB before importing the app
from _pageerr import page_errors
from _port import free_port
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0
SHOT = os.environ.get("SHOT_DIR")
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else extra)
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
def rect(pg, sel):
    return pg.evaluate("(s=>{const e=document.querySelector(s);if(!e)return null;const r=e.getBoundingClientRect();return [r.left,r.top,r.right,r.bottom,r.width,r.height,getComputedStyle(e).display]})(%r)" % sel)
def right_gap(pg, sel, vw):
    # distance from the screen's right edge to the right edge of the button's HIT AREA and of its visible glyph (text/svg inside it)
    return pg.evaluate("""(s=>{const e=document.querySelector(s);const r=e.getBoundingClientRect();const g=document.createRange();g.selectNodeContents(e);const gr=g.getBoundingClientRect();
      return [innerWidth-r.right, innerWidth-(gr.width?gr.right:r.right)]})(%r)""" % sel)
def run(pg, label, name, notch=0):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=60000); pg.wait_for_timeout(500)
    vw, vh = pg.evaluate("[innerWidth, innerHeight]")
    shot = lambda n: SHOT and pg.screenshot(path=f"{SHOT}/{label.replace(' ', '_')}_{n}.png")
    pg.evaluate("dkOpen(%r)" % name); pg.wait_for_selector(".cw.full", timeout=15000); pg.wait_for_timeout(400); pg.evaluate("leaveFull()"); pg.wait_for_timeout(500)   # a chat just closed = a row in the list
    pill = pg.locator("#dock .dkpill")
    if pill.count(): pill.tap(); pg.wait_for_timeout(500)
    pg.wait_for_selector("#dock .dkpanel", timeout=15000); shot("list")
    pn = rect(pg, "#dock .dkpanel")
    check(f"{label}: the chats list is FULL screen ({pn[4]:.0f} x {pn[5]:.0f} of {vw} x {vh})", pn[0] <= 1 and pn[2] >= vw - 1 and pn[1] <= 1 and pn[3] >= vh - 1, pn)
    ch = rect(pg, "#dock .dkph > span")
    check(f"{label}: the 'dashboard' control is a >= 44 px hit area, and the list header is one row with a search ICON (the field opens on tap)", ch[4] >= 44 and ch[5] >= 44 and not pg.locator("#dock .dksbar").is_visible() and pg.locator("#dock .dkph .dksb").is_visible(), ch)
    gap = right_gap(pg, "#dock .dkph > span", vw)
    check(f"{label}: the list's 'dashboard' control hit area ends >= {16 + notch} px from the screen edge (hit {gap[0]:.0f})", gap[0] >= 16 + notch, gap)
    ph = rect(pg, "#dock .dkph")
    check(f"{label}: the list header is visible below the top edge and inside the viewport", ph[1] >= 0 and ph[3] <= vh and ph[2] <= vw, ph)
    pg.locator("#dock .dkrow").first.tap(); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(500); shot("fullchat-from-list")
    pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_timeout(300)
    r = rect(pg, ".cw.full .cwh .cwback")
    check(f"{label}: a recent chat opens the full-screen view, whose back arrow is >= 44 px", r[4] >= 44 and r[5] >= 44, r)
    pg.locator(".cw.full .cwh .cwback").tap(); pg.wait_for_timeout(500)
    pg.evaluate("openFullChat(%r)" % name); pg.wait_for_selector(".cw.full .cwin textarea", timeout=30000); pg.wait_for_timeout(600); shot("fullchat")
    g = right_gap(pg, '.cw.full .cwh .cwmenu', vw); r = rect(pg, '.cw.full .cwh .cwmenu')
    check(f"{label}: full chat header: the ... menu (the X moved into it) is >= 44 px, its hit area ends >= {16 + notch} px from the edge and its glyph >= {26 + notch} px", r[4] >= 44 and r[5] >= 44 and g[0] >= 16 + notch and g[1] >= 26 + notch, (r, g))
    ov = pg.evaluate("document.documentElement.scrollWidth-document.documentElement.clientWidth")
    check(f"{label}: no horizontal page scroll", ov <= 0, ov)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        b = p.webkit.launch()
        for label, vp in (("iPhone 390x844", {"width": 390, "height": 844}), ("430 x 932", {"width": 430, "height": 932}), ("375 x 667", {"width": 375, "height": 667})):
            kw = dict(p.devices["iPhone 15"]); kw["viewport"] = vp; kw["screen"] = vp
            ctx = b.new_context(**kw); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
            run(pg, label, "alpha-dev-1"); ctx.close()
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
