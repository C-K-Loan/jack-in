#!/usr/bin/env python3
"""URGENT (USER 12-08): 'mic button gone again on mobile'. Cause: ~/.cct/voice.json missing on the dash host -> /api/voice {enabled:false} -> the page HID the mic. A mic that silently vanishes reads as a bug,
so now it is ALWAYS in the composer: voice on = normal; voice off = dimmed, with a tooltip, and a tap says why (toast) instead of doing nothing. Phone (WebKit iPhone 15) and desktop (Chromium),
/api/voice and /api/chat mocked, VOICE never forced from the test."""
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
def vis(pg, sel):
    return pg.evaluate(f"(()=>{{const e=document.querySelector({sel!r});if(!e)return false;const b=e.getBoundingClientRect();return getComputedStyle(e).display!=='none'&&e.offsetParent!==null&&b.width>=30&&b.height>=30}})()")
def run(p, label, voice, phone):
    br = (p.webkit if phone else p.chromium).launch()
    ctx = br.new_context(**p.devices["iPhone 15"]) if phone else br.new_context(viewport={"width": 1280, "height": 800})
    ctx.route("**/api/chat?*", chat_route)
    ctx.route("**/api/voice", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "enabled": voice})))
    pg = ctx.new_page()
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(600)
    name = pg.evaluate("[...document.querySelectorAll('#tb tr.row')].map(r=>r.dataset.name||'')[0]") or "alpha-manager"
    pg.evaluate(f"dkOpen({name!r})"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(1000)
    check(f"{label}: the mic is visible in the composer", vis(pg, ".cw.full .cwmic"))
    off = pg.evaluate("document.querySelector('.cw.full .cwmic').classList.contains('off')")
    check(f"{label}: dimmed ('off') exactly when voice is off", off == (not voice), off)
    if not voice:
        check(f"{label}: tooltip says why", "voice.json" in (pg.evaluate("document.querySelector('.cw.full .cwmic').title") or ""))
        pg.evaluate("document.querySelector('.cw.full .cwmic').dispatchEvent(new PointerEvent('pointerdown',{bubbles:true}))"); pg.wait_for_timeout(300)
        check(f"{label}: a tap says why in a toast", "voice is off" in (pg.evaluate("document.getElementById('toasts').textContent") or ""))
    br.close()
try:
    with sync_playwright() as p:
        for voice in (True, False):
            run(p, f"phone voice={'on' if voice else 'off'}", voice, True)
            run(p, f"desktop voice={'on' if voice else 'off'}", voice, False)
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
