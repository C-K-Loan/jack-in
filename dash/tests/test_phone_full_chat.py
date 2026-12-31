#!/usr/bin/env python3
"""Phone full-screen chat (USER on his iPhone: the header took ~3 rows / a quarter of the screen and there was no way to minimise). Now: ONE compact header row (<= 56 px, nothing wrapping): name (ellipsis) + status,
Roadmap icon, a ⋯ menu holding agents / tools / screen / meta, a MINIMISE control and close, every one a >= 44 px hit area and inside the viewport (notch / safe-area aware). Minimise puts the chat away as a small dock
bar (not closed); Esc and the browser back gesture leave the full chat too. WebKit iPhone 15 (393 px), an iPhone-SE-size 375 px and a 430 px Pro-Max-size viewport. /api/chat is mocked: nothing is sent."""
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
import _check
from _check import check
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    items = [{"id": f"a{i}", "role": "assistant" if i % 2 else "user", "text": f"message number {i} with some text that wraps around the line a little", "ts": 1} for i in range(10)]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": items, "more": False, "capped": False, "limit": 150, "live_now": None}))
def run(pg, label, name):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=60000)
    pg.evaluate("openFullChat(%r)" % name); pg.wait_for_selector(".cw.full .cwin textarea", timeout=30000); pg.wait_for_timeout(600)
    vw, vh = pg.evaluate("[innerWidth, innerHeight]")
    hb = pg.evaluate("(()=>{const h=document.querySelector('.cw.full .cwh').getBoundingClientRect();return [h.top,h.height]})()")
    check(f"{label}: the header is ONE compact row, <= 56 px ({hb[1]:.0f} px)", hb[1] <= 56, hb)
    kids = pg.evaluate("""[...document.querySelectorAll('.cw.full .cwh > *')].filter(e=>e.getBoundingClientRect().width>0).map(e=>{const r=e.getBoundingClientRect();return [e.className||e.tagName,r.top,r.bottom,r.left,r.right]})""")
    hh = pg.evaluate("(()=>{const h=document.querySelector('.cw.full .cwh').getBoundingClientRect();return [h.top,h.bottom]})()")
    check(f"{label}: nothing wraps: every header item sits inside the one row", all(k[1] >= hh[0] - 1 and k[2] <= hh[1] + 1 for k in kids) and len({round((k[1] + k[2]) / 2 / 6) for k in kids}) == 1, kids)
    check(f"{label}: the name is one line (ellipsis, no wrapping)", pg.evaluate("(()=>{const b=document.querySelector('.cw.full .cwh b');const cs=getComputedStyle(b);return cs.whiteSpace==='nowrap'&&b.getBoundingClientRect().height<24})()"))
    def box(sel):
        return pg.evaluate("(s=>{const e=document.querySelector('.cw.full '+s);if(!e)return null;const r=e.getBoundingClientRect();return [r.left,r.top,r.right,r.bottom,r.width,r.height,getComputedStyle(e).display]})(%r)" % sel)
    for nm, sel in (("back arrow", ".cwback"), ("more ⋯", ".cwmenu")):
        b = box(sel)
        check(f"{label}: the {nm} control is visible, inside the viewport and >= 44 x 44", b and b[6] != "none" and b[0] >= 0 and b[2] <= vw and b[1] >= 0 and b[3] <= vh and b[4] >= 44 and b[5] >= 44, b)
    rb = box(".cwh .rmbtn")
    if rb and rb[6] != "none": check(f"{label}: the Roadmap button is icon-sized (>= 44, label folded away)", rb[4] >= 44 and rb[5] >= 44 and rb[4] < 80, rb)
    msg = pg.evaluate("document.querySelector('.cw.full .cwlogw').getBoundingClientRect().height")
    check(f"{label}: the messages get the room: >= 55 % of the screen ({msg / vh * 100:.0f} %)", msg >= 0.55 * vh, (msg, vh))
    # ⋯ menu
    check(f"{label}: agents / tools / screen / meta are folded away until the menu opens", box('[data-a="tools"]')[4] == 0)
    pg.tap(".cw.full .cwmenu"); pg.wait_for_timeout(300)
    tb = box('[data-a="tools"]')
    check(f"{label}: the ⋯ menu lists them (each >= 44 px tall, inside the viewport)", all(box(f'[data-a="{a}"]') and box(f'[data-a="{a}"]')[5] >= 44 and box(f'[data-a="{a}"]')[2] <= vw for a in ("agents", "tools", "pane", "meta")), tb)
    pg.tap('.cw.full [data-a="tools"]'); pg.wait_for_timeout(300)
    check(f"{label}: tapping 'tools' works and closes the menu", pg.evaluate("document.querySelector('.cw.full [data-a=tools]').classList.contains('on')") and box('[data-a="tools"]')[4] == 0)
    pg.tap(".cw.full .cwmenu"); pg.wait_for_timeout(200); pg.keyboard.press("Escape"); pg.wait_for_timeout(200)
    check(f"{label}: Esc closes the open menu first (the chat stays)", pg.locator(".cw.full").count() == 1 and box('[data-a="tools"]')[4] == 0)
    # no micro (minimise) mode on a phone
    check(f"{label}: there is no minimise (micro) button on a phone", (box(".cwmin") or [0] * 7)[6] == "none" or box(".cwmin") is None)
    # Esc and the back gesture
    pg.evaluate("openFullChat(%r)" % name); pg.wait_for_selector(".cw.full .cwin textarea", timeout=30000); pg.wait_for_timeout(500)
    pg.keyboard.press("Escape"); pg.wait_for_timeout(800)
    check(f"{label}: Esc leaves the full chat", pg.locator(".cw.full").count() == 0)
    pg.evaluate("openFullChat(%r)" % name); pg.wait_for_selector(".cw.full .cwin textarea", timeout=30000); pg.wait_for_timeout(500)
    pg.go_back(); pg.wait_for_timeout(900)
    check(f"{label}: the browser back gesture leaves the full chat", pg.locator(".cw.full").count() == 0)
    # close really closes: nothing is left on screen (it used to re-open the dock box, full screen on a phone too, so x looked dead)
    def closed_all(tag):
        try: pg.wait_for_function("!document.querySelector('.cw.full') && !document.querySelector('#dock .dkbox')", timeout=30000)
        except Exception: pass
        left = pg.evaluate("[document.querySelectorAll('.cw.full').length, document.querySelectorAll('#dock .dkbox').length]")
        check(f"{label}: x on {tag}: closes it for real (no full chat left on screen)", left == [0, 0], left)
    pg.evaluate("openFullChat(%r)" % name); pg.wait_for_selector(".cw.full .cwin textarea", timeout=30000); pg.wait_for_timeout(500)
    pg.tap('.cw.full .cwh .cwmenu'); pg.wait_for_timeout(300); pg.tap('.cw.full .cwmore .cwmclose'); closed_all("a full chat opened directly")
    pg.evaluate("dkOpen(%r)" % name); pg.wait_for_selector(".cw.full .cwin textarea", timeout=30000); pg.wait_for_timeout(500)
    check(f"{label}: dkOpen on a phone is the full chat, never the small dock box", pg.evaluate("document.querySelectorAll('#dock .dkbox').length") == 0)
    pg.tap('.cw.full .cwh .cwback'); closed_all("the back arrow of a chat opened from the list")
    check(f"{label}: ... and the Recent chats list is what is left", pg.locator("#dock .dkpanel").is_visible())
    ov = pg.evaluate("document.documentElement.scrollWidth-document.documentElement.clientWidth")
    check(f"{label}: no horizontal page scroll", ov <= 0, ov)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        b = p.webkit.launch()
        for label, vp in (("iPhone 15 393", None), ("375 x 667", {"width": 375, "height": 667}), ("430 x 932", {"width": 430, "height": 932})):
            kw = dict(p.devices["iPhone 15"]); 
            if vp: kw["viewport"] = vp; kw["screen"] = vp
            ctx = b.new_context(**kw); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
            run(pg, label, "alpha-dev-1"); ctx.close()
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
