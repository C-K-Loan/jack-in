#!/usr/bin/env python3
"""'Roadmap' button in every chat header (the full chat view): icon, 44 px on touch, opens the roadmap (fleet profile) of the fleet the agent belongs to; hidden when the agent has no fleet.
Desktop Chromium, WebKit iPhone 15 and iPad Pro 11. /api/chat and /api/send are mocked."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, socket, subprocess, sys, time, urllib.request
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
def run(pg, label, touch, phone):
    box = ".cw.full"   # every chat is the full chat view (the desktop one is slim: an icon-only Roadmap button, like the phone)
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(800)
    # dock box of an agent that has a fleet
    pg.evaluate("dkOpen('alpha-dev-1')"); pg.wait_for_selector(box, timeout=15000); pg.wait_for_timeout(500)
    pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_timeout(300)   # the opened box has the composer focused = the slim bar (test_phone_composer); these checks are about the normal header
    b = pg.locator(box + " .cwh .rmbtn")
    check(f"{label}: chat: the Roadmap button is shown (icon)", b.is_visible() and pg.evaluate(f"!!document.querySelector('{box} .rmbtn svg')"))
    if touch:
        bb = b.bounding_box(); check(f"{label}: chat: >= 44 px tap target", bb["height"] >= 44 and bb["width"] >= 44, bb)
    inside = pg.evaluate(f"(()=>{{const r=document.querySelector('{box} .rmbtn').getBoundingClientRect(),w=document.querySelector('{box}').getBoundingClientRect();return r.left>=w.left-1&&r.right<=w.right+1}})()")
    check(f"{label}: chat: the button sits inside the box header", inside)
    b.click(); pg.wait_for_timeout(1200)
    check(f"{label}: chat: click opens the fleet's roadmap page /fleet/alpha", pg.evaluate("location.pathname") == "/fleet/alpha" and pg.evaluate("(document.querySelector('#cards .prof h2')||{}).textContent") == "alpha", (pg.evaluate("location.pathname"), pg.evaluate("(document.querySelector('#cards .prof h2')||{}).textContent")))
    check(f"{label}: the full chat is put away so the page is visible", not pg.is_visible(box))
    pg.evaluate("if(document.querySelector('.cw.full'))leaveFull()"); pg.wait_for_timeout(500)
    # an agent with no fleet: hidden
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000)
    pg.evaluate("dkOpen('solo-helper')"); pg.wait_for_selector(box, timeout=15000); pg.wait_for_timeout(500)
    pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_timeout(300)   # the opened box has the composer focused = the slim bar (test_phone_composer); these checks are about the normal header
    check(f"{label}: chat: no fleet -> no Roadmap button", not pg.locator(box + " .rmbtn").is_visible())
    pg.evaluate("if(document.querySelector('.cw.full'))leaveFull()"); pg.wait_for_timeout(500)
    # full chat
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwh .rmbtn", timeout=15000); pg.wait_for_timeout(500)
    fb = pg.locator(".cw.full .cwh .rmbtn")
    check(f"{label}: full chat: the Roadmap button is shown (on a phone icon-only: the label folds away, the name stays for screen readers)", fb.is_visible() and ("Roadmap" in fb.inner_text() or fb.get_attribute("aria-label") == "Roadmap"))
    if touch:
        bb = fb.bounding_box(); check(f"{label}: full chat: >= 44 px tap target", bb["height"] >= 44 and bb["width"] >= 44, bb)
    fb.click(); pg.wait_for_timeout(1500)
    check(f"{label}: full chat: click leaves the chat and opens /fleet/alpha", pg.evaluate("location.pathname") == "/fleet/alpha" and not pg.evaluate("!!document.querySelector('.cw.full')"), (pg.evaluate("location.pathname"), pg.evaluate("!!document.querySelector('.cw.full')")))
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000)
    pg.evaluate("openFullChat('solo-helper')"); pg.wait_for_selector(".cw.full .cwh", timeout=15000); pg.wait_for_timeout(500)
    check(f"{label}: full chat: no fleet -> no Roadmap button", not pg.locator(".cw.full .cwh .rmbtn").is_visible())
    ov = pg.evaluate("document.documentElement.scrollWidth-document.documentElement.clientWidth")
    check(f"{label}: no horizontal page scroll", ov <= 0, ov)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        def page(ctx):
            pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route); return pg
        b = p.chromium.launch(); pg = page(b.new_context(viewport={"width": 1300, "height": 900})); run(pg, "desktop", False, False); b.close()
        b = p.webkit.launch()
        for label, dev, phone in (("iPhone 15 (WebKit)", "iPhone 15", True), ("iPad Pro 11 (WebKit)", "iPad Pro 11", False)):
            pg = page(b.new_context(**p.devices[dev])); run(pg, label, True, phone)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
