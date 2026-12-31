#!/usr/bin/env python3
"""The SMALL Recent chats widget on the desktop dash (no chat open) has no filter chips row (it was cut off and half covered there) and no hover tooltips on its header (USER 12-06); the chips stay
in the full WhatsApp view (a chat open) and on the phone. Chromium desktop + WebKit iPhone 15."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import os, subprocess, sys
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
def vis(pg, sel):
    return pg.evaluate(f"(()=>{{const e=document.querySelector({sel!r});return !!e&&getComputedStyle(e).display!=='none'&&!e.hidden&&e.getClientRects().length>0}})()")
def load(pg):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(1200)
try:
    with sync_playwright() as p:
        br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1300, "height": 900}); load(pg)
        pg.evaluate("DK.expanded=true;dkRender()"); pg.wait_for_timeout(400)
        check("small widget on the desktop dash: the panel is there, no chat open", vis(pg, "#dock .dkpanel") and not pg.evaluate("document.body.classList.contains('wa')"))
        check("... and its filter chips row is NOT shown", not vis(pg, "#dock .dkchips"))
        tt = pg.evaluate("[...document.querySelectorAll('#dock .dkph, #dock .dkph *')].filter(e=>e.title).map(e=>e.title)")
        check("... and its header has no 'minimize' tooltip (the search button keeps its key hint: test_hotkeys_mac reads it)", [x for x in tt if not x.startswith("find any agent")] == [], tt)
        pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(500)
        check("full WhatsApp view (a chat open): the chips are back", vis(pg, "#dock .dkchips"))
        br.close()
        br = p.webkit.launch(); ctx = br.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); load(pg)
        pg.evaluate("DK.expanded=true;dkRender()"); pg.wait_for_timeout(500)
        check("phone: the Recent chats page keeps its filter chips", vis(pg, "#dock .dkchips"))
        br.close()
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
