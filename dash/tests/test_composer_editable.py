#!/usr/bin/env python3
"""Opt-in editable composer (item 5, the iOS AutoFill bar): on a PHONE a per-device switch (localStorage dashCE=1, the 'editable box' button in the chat's menu) swaps the chat's <textarea> for a contenteditable
box with the same API (value / placeholder / disabled / selectionStart / setSelectionRange), because Safari's AutoFill bar belongs to form fields. Default stays the textarea; desktop is never affected. What WebKit emulation
cannot show: whether the real iOS bar is gone. That needs the owner's iPhone. /api/send and /api/chat are mocked."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("oe")
SENT = []
def send_route(r):
    SENT.append(json.loads(r.request.post_data or "{}")); r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "label": "sent"}))
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
def dock_route(r):
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"open": [], "min": [], "expanded": False, "rev": 1, "stuck": {}, "seen": {}, "recent": []}))
def prep(pg):
    pg.route("**/api/send", send_route); pg.route("**/api/chat*", chat_route); pg.route("**/api/dock", dock_route)
def open_chat(pg):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady && rows.length>2", timeout=30000)
    n = pg.evaluate("rows.filter(r=>!r.junk)[0].name"); pg.evaluate("n=>openFullChat(n,'')", n); pg.wait_for_selector(".cw.full .cwin", timeout=15000); return n
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.webkit.launch()
        # default: the textarea
        ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); prep(pg)
        n = open_chat(pg)
        check("default: the composer is a textarea (the switch is off)", pg.locator(".cw.full .cwin textarea").count() == 1 and pg.locator(".cw.full .cwin .cwta").count() == 0)
        check("the chat menu has the 'editable box' switch", pg.locator('.cw.full [data-a=ce]').count() == 1)
        pg.evaluate("localStorage.setItem('dashCE','1')"); ctx.close()
        # opted in
        ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); prep(pg)
        pg.add_init_script("if(localStorage.getItem('dashCE')===null)localStorage.setItem('dashCE','1')")
        n = open_chat(pg)
        check("opted in: the composer is an editable box (role textbox), not a form field", pg.locator(".cw.full .cwin .cwta[contenteditable]").count() == 1 and pg.locator(".cw.full .cwin textarea, .cw.full .cwin input[type=text], .cw.full .cwin input:not([type])").count() == 0 and pg.get_attribute(".cw.full .cwin .cwta", "role") == "textbox", (pg.locator(".cw.full .cwin .cwta[contenteditable]").count(), pg.evaluate("document.querySelector('.cw.full .cwin').innerHTML.slice(0,400)")))
        check("... with the placeholder shown while empty and the mic (not send)", pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwta'),'::before').content").strip('"').lower().startswith("message") and pg.locator(".cw.full .cwin.empty").count() == 1, pg.evaluate("[getComputedStyle(document.querySelector('.cw.full .cwta'),'::before').content, document.querySelector('.cw.full .cwta').outerHTML.slice(0,200)]"))
        pg.tap(".cw.full .cwta"); pg.keyboard.type("hello editable")
        check("typing lands in .value, the composer leaves 'empty' (send replaces the mic)", pg.evaluate("document.querySelector('.cw.full .cwta').value") == "hello editable" and pg.locator(".cw.full .cwin.empty").count() == 0)
        pg.evaluate("window.__kbTest=true;kbSync()")   # (emulation has no real keyboard: say it is up)
        check("the focus hook still slims the row (kbf) once the keyboard is really up", pg.locator(".cw.full .cwin.kbf").count() == 1)
        pg.evaluate("window.__kbTest=null")
        pg.keyboard.press("Enter"); pg.keyboard.type("second line")
        check("Enter is a newline on a phone (no send), value keeps both lines", pg.evaluate("document.querySelector('.cw.full .cwta').value") == "hello editable\nsecond line" and not SENT, (SENT, pg.evaluate("document.querySelector('.cw.full .cwta').value")))
        check("selectionStart is the caret (end of the text)", pg.evaluate("document.querySelector('.cw.full .cwta').selectionStart") == len("hello editable\nsecond line"))
        pg.evaluate("document.querySelector('.cw.full .cwta').setSelectionRange(5,5)"); pg.keyboard.type("!")
        check("setSelectionRange moves the caret (insert after 'hello')", pg.evaluate("document.querySelector('.cw.full .cwta').value").startswith("hello! editable"))
        pg.locator(".cw.full .cwsend").click(); pg.wait_for_timeout(600)
        check("send posts the text as typed and clears the box (mic is back)", len(SENT) == 1 and SENT[0].get("text") == "hello! editable\nsecond line" and SENT[0].get("name") == n and pg.evaluate("document.querySelector('.cw.full .cwta').value") == "" and pg.locator(".cw.full .cwin.empty").count() == 1, SENT)
        pg.tap(".cw.full .cwta"); pg.keyboard.type("x"); pg.keyboard.press("Backspace")
        check("deleting everything brings the placeholder back (box really empty)", pg.evaluate("document.querySelector('.cw.full .cwta').innerHTML") == "")
        pg.evaluate("document.querySelector('.cw.full .cwta').value='draft text'")
        check("setting .value from code (draft restore / voice) works and updates the buttons", pg.locator(".cw.full .cwin.empty").count() == 0)
        pg.evaluate("document.querySelector('.cw.full .cwta').value=''")
        pg.tap(".cw.full .cwta"); pg.keyboard.type("@")
        pg.wait_for_timeout(400)
        check("the @ agent list opens from the editable box", pg.evaluate("(()=>{const p=document.getElementById('atpop');return !!p&&!p.hidden&&p.children.length>0})()"))
        pg.keyboard.press("Backspace")
        # set and read in ONE evaluate: the chat's own poll re-applies .disabled from the agent's state, and a poll landing between two round trips flipped it back (flaked ~1/12 under load)
        dis = pg.evaluate("(()=>{const t=document.querySelector('.cw.full .cwta');t.disabled=true;return [t.getAttribute('contenteditable'),t.getAttribute('aria-disabled')]})()")
        check("disabled -> not editable, aria-disabled", dis == ["false", "true"], dis)
        pg.evaluate("document.querySelector('.cw.full .cwta').disabled=false")
        # toggling off through the menu button
        pg.evaluate("document.querySelector('.cw.full').classList.add('menu')")
        with pg.expect_navigation():
            pg.locator('.cw.full [data-a=ce]').dispatch_event("click")
        check("the switch button flips the per-device setting (reloads)", pg.evaluate("localStorage.getItem('dashCE')") == "0")
        ctx.close()
        # desktop is never affected, even with the flag set
        b2 = p.chromium.launch(); ctx = b2.new_context(viewport={"width": 1300, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); prep(pg)
        pg.add_init_script("localStorage.setItem('dashCE','1')")
        n = open_chat(pg)
        check("desktop with the flag set: still a textarea", pg.locator(".cw.full .cwin textarea").count() == 1 and pg.locator(".cw .cwta").count() == 0)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b2.close(); b.close()
finally:
    srv.terminate()
check.finish()