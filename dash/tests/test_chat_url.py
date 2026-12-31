#!/usr/bin/env python3
"""The open full-screen chat lives in the URL (#chat=<name>): a refresh reopens it (desktop + phone), scrolled to the bottom; back closes it; closing clears the hash; a pasted link opens it; an unknown name falls back to the
landing page with a note. Chromium + WebKit iPhone. /api/chat mocked."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
from _port import free_port
from _pageerr import page_errors
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("oe", extra='repr')
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    items = [{"id": f"i{i}", "role": "assistant" if i % 2 else "user", "text": f"message {i} " + "words " * 20, "ts": 1796660000 + i * 60} for i in range(80)]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": items, "more": False, "capped": False, "limit": 150, "live_now": None}))
def up(pg):
    pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=60000)
def opened(pg, name):
    pg.wait_for_selector(".cw.full .cwlog .m", timeout=30000); pg.wait_for_timeout(700)
    return pg.evaluate("(n=>{const c=document.querySelector('.cw.full');return c&&c.querySelector('.cwav')&&c.querySelector('.cwav').dataset.n===n})", name)
def run(pg, label):
    pg.goto(f"http://127.0.0.1:{PORT}/"); up(pg)
    pg.evaluate("openFullChat('alpha-dev-1')")
    check(f"{label}: opening a chat puts it in the URL", opened(pg, "alpha-dev-1") and pg.evaluate("location.hash") == "#chat=alpha-dev-1", pg.evaluate("location.href"))
    pg.reload(); up(pg)
    check(f"{label}: a refresh reopens the same chat (not the landing page)", opened(pg, "alpha-dev-1"))
    gap = pg.evaluate("(()=>{const l=document.querySelector('.cw.full .cwlog');return l.scrollHeight-l.scrollTop-l.clientHeight})()")
    check(f"{label}: ... scrolled to the bottom ({gap:.0f} px above it)", gap <= 4, gap)
    pg.reload(); up(pg); opened(pg, "alpha-dev-1")
    n = pg.evaluate("history.length"); pg.evaluate("openFullChat && 0")
    pg.go_back(); pg.wait_for_timeout(900)
    check(f"{label}: back closes the chat and the hash is gone", pg.locator(".cw.full").count() == 0 and "#chat=" not in pg.evaluate("location.href"), pg.evaluate("location.href"))
    pg.go_forward(); pg.wait_for_timeout(1200)
    check(f"{label}: forward reopens it", opened(pg, "alpha-dev-1") and pg.evaluate("location.hash") == "#chat=alpha-dev-1")
    pg.evaluate("leaveFull()"); pg.wait_for_timeout(900)
    check(f"{label}: closing clears it from the URL", pg.locator(".cw.full").count() == 0 and "#chat=" not in pg.evaluate("location.href"), pg.evaluate("location.href"))
    pg.reload(); up(pg); pg.wait_for_timeout(800)
    check(f"{label}: a refresh after closing stays on the landing page", pg.locator(".cw.full").count() == 0)
    pg.goto("about:blank"); pg.goto(f"http://127.0.0.1:{PORT}/#chat=alpha-dev-1"); up(pg)
    check(f"{label}: a pasted link opens the chat", opened(pg, "alpha-dev-1"))
    pg.goto("about:blank"); pg.goto(f"http://127.0.0.1:{PORT}/#chat=no-such-agent"); up(pg); pg.wait_for_timeout(800)
    check(f"{label}: an unknown name falls back to the landing page with a note", pg.locator(".cw.full").count() == 0 and "no-such-agent" in pg.inner_text("#toasts") and "#chat=" not in pg.evaluate("location.href"), (pg.inner_text("#toasts"), pg.evaluate("location.href")))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1400, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "chromium desktop"); ctx.close(); b.close()
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "iPhone WebKit"); ctx.close(); b.close()
    check("no page errors", not page_errors(errs), page_errors(errs)[:3])
finally:
    srv.terminate()
check.finish()