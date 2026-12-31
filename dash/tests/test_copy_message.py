#!/usr/bin/env python3
"""Copy a whole message as its RAW markdown: a ⧉ in the bubble's corner (shown on hover on a desktop, dimly always on a touch screen); the clipboard gets the transcript text (backticks, **, lists intact), not the
rendered HTML; the click does not also expand the message / copy a code block; no button on tool or note rows. Chromium desktop (real clipboard) + WebKit iPhone (copyText captured). /api/chat mocked."""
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
RAW = "## Plan\n\nuse `cct send` and **bold** text:\n\n- one\n- two\n\n```\nx = 1\n```"
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    items = [{"id": "m1", "role": "user", "text": "plain *user* text", "ts": 1796660000}, {"id": "m2", "role": "assistant", "text": RAW, "ts": 1796660060},
             {"id": "m3", "role": "tool", "text": "⚙ Bash  ls", "ts": 1796660120}, {"id": "m4", "role": "note", "text": "conversation compacted", "ts": 1796660180}]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": items, "more": False, "capped": False, "limit": 150, "live_now": None}))
def up(pg): pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=60000)
def run(pg, label, desktop):
    pg.goto(f"http://127.0.0.1:{PORT}/"); up(pg)
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlog .m.assistant", timeout=30000); pg.wait_for_timeout(500)
    vis = lambda sel: pg.evaluate("(s=>{const e=document.querySelector(s);return !!e&&getComputedStyle(e).display!=='none'})", sel)
    check(f"{label}: no copy button on tool or note rows", pg.locator(".cw.full .cwlog .m.tool .mcpy, .cw.full .cwlog .m.note .mcpy").count() == 0)
    if desktop:
        check(f"{label}: hidden until the message is hovered", not vis(".cw.full .cwlog .m.assistant .mcpy"))
        pg.hover(".cw.full .cwlog .m.assistant"); pg.wait_for_timeout(150)
        check(f"{label}: shown on hover", vis(".cw.full .cwlog .m.assistant .mcpy"))
        pg.click(".cw.full .cwlog .m.assistant .mcpy"); pg.wait_for_timeout(300)
        got = pg.evaluate("navigator.clipboard.readText()")
        check(f"{label}: the clipboard holds the raw markdown of the whole message", got == RAW, got)
        pg.hover(".cw.full .cwlog .m.user"); pg.click(".cw.full .cwlog .m.user .mcpy"); pg.wait_for_timeout(300)
        check(f"{label}: a user message copies its own raw text (asterisks kept)", pg.evaluate("navigator.clipboard.readText()") == "plain *user* text")
    else:
        pg.evaluate("window.__copied=null;window.copyText=async t=>{window.__copied=t;return true}")
        check(f"{label}: on a touch screen the button is always there", vis(".cw.full .cwlog .m.assistant .mcpy"))
        pg.tap(".cw.full .cwlog .m.assistant .mcpy"); pg.wait_for_timeout(300)
        check(f"{label}: a tap copies the raw markdown", pg.evaluate("window.__copied") == RAW, pg.evaluate("window.__copied"))
    check(f"{label}: the confirmation shows (✓ + toast)", "copied" in pg.inner_text("#toasts"))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1400, "height": 900}, permissions=["clipboard-read", "clipboard-write"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "chromium desktop", True); ctx.close(); b.close()
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "iPhone WebKit", False); ctx.close(); b.close()
    check("no page errors", not page_errors(errs), page_errors(errs)[:3])
finally:
    srv.terminate()
check.finish()