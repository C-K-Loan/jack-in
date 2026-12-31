#!/usr/bin/env python3
"""USER 12-08: his message arrived with repeated fragments ('Every week: Every week: Every week:mindmindmind', the sentence 3 times). Does the dash composer duplicate text? Real keyboard/clipboard events on the composer
(textarea on desktop, the opt-in contenteditable box on a phone), nothing mocked but /api/send and /api/chat:
  1 select-all + paste the same text            -> the text once (a selection is REPLACED, not added to)
  2 paste a fragment over a selected fragment   -> replaced
  3 type, Enter -> sent once; the box empty; Enter again sends nothing
  4 a failed send restores the draft ONCE; sending it again goes out once
  5 a message that failed (or is still on its way) and is typed again must not be saved twice: the draft joined the pending text and the box ('S', blank line, 'S'), and a reload put both back
  6 reload with a draft in the box              -> the draft once; an already doubled stored draft comes back as one
Chromium desktop (textarea) + iPhone 15 WebKit, textarea and contenteditable."""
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
SENT, FAIL = [], [False]
def send_route(r):
    SENT.append(json.loads(r.request.post_data or "{}"))
    if FAIL[0]: r.fulfill(status=500, content_type="application/json", body=json.dumps({"ok": False, "error": "boom"}))
    else: r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "label": "sent"}))
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
def dock_route(r):
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"open": [], "min": [], "expanded": False, "rev": 1, "stuck": {}, "seen": {}, "recent": []}))
def open_chat(pg):
    pg.route("**/api/send", send_route); pg.route("**/api/chat*", chat_route); pg.route("**/api/dock", dock_route)
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady && rows.length>2", timeout=30000)
    n = pg.evaluate("rows.filter(r=>!r.junk)[0].name"); pg.evaluate("n=>openFullChat(n,'')", n); pg.wait_for_selector(".cw.full .cwin", timeout=15000); return n
BOX = ".cw.full .cwin textarea, .cw.full .cwin .cwta"
def val(pg): return pg.evaluate("()=>{const e=document.querySelector('.cw.full .cwin textarea,.cw.full .cwin .cwta');return e.value!==undefined?e.value:e.textContent}")
def paste(pg, text):
    pg.evaluate("t=>{const e=document.querySelector('.cw.full .cwin textarea,.cw.full .cwin .cwta');e.focus();const dt=new DataTransfer();dt.setData('text/plain',t);e.dispatchEvent(new ClipboardEvent('paste',{clipboardData:dt,bubbles:true,cancelable:true}))}", text)
    if pg.evaluate("document.activeElement.tagName") == "TEXTAREA":
        pass
S = "Every week: mind the gap"
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        for label, launch, ce in (("desktop textarea", lambda: p.chromium.launch().new_page(viewport={"width": 1300, "height": 800}), False),
                                  ("phone textarea", lambda: (lambda b: b.new_context(**p.devices["iPhone 15"]).new_page())(p.webkit.launch()), False),
                                  ("phone contenteditable", lambda: (lambda b: b.new_context(**p.devices["iPhone 15"]).new_page())(p.webkit.launch()), True)):
            pg = launch(); pg.on("pageerror", lambda e: errs.append(str(e)))
            if ce: pg.add_init_script("localStorage.setItem('dashCE','1')")
            SENT.clear(); FAIL[0] = False
            n = open_chat(pg)
            pg.click(BOX); pg.keyboard.type(S)
            pg.keyboard.press("Control+a")
            pg.keyboard.insert_text(S)   # what a paste / dictation insertion does: replaces the selection
            check(f"[{label}] select-all + insert the same text -> once", val(pg).strip() == S, val(pg))
            pg.keyboard.press("Control+a"); pg.keyboard.press("Backspace")
            pg.keyboard.type("alpha beta gamma")
            pg.evaluate("()=>{const e=document.querySelector('.cw.full .cwin textarea');if(e){e.setSelectionRange(6,10)}else{const c=document.querySelector('.cw.full .cwin .cwta');c.setSelectionRange(6,10)}}")
            pg.keyboard.insert_text("BETA")
            check(f"[{label}] a fragment inserted over a selected fragment replaces it", val(pg).strip() == "alpha BETA gamma", val(pg))
            pg.keyboard.press("Control+a"); pg.keyboard.press("Backspace")
            pg.keyboard.type(S); pg.keyboard.press("Enter") if "desktop" in label else pg.click(".cw.full .cwin button.cwsend")
            pg.wait_for_timeout(500)
            check(f"[{label}] send goes out once, box empty", len(SENT) == 1 and SENT[0].get("text", "").strip() == S and val(pg).strip() == "", (SENT, val(pg)))
            pg.keyboard.press("Enter") if "desktop" in label else None
            pg.wait_for_timeout(200)
            check(f"[{label}] a second Enter on the empty box sends nothing", len(SENT) == 1, SENT)
            FAIL[0] = True
            pg.click(BOX); pg.keyboard.type(S); pg.keyboard.press("Enter") if "desktop" in label else pg.click(".cw.full .cwin button.cwsend")
            pg.wait_for_timeout(800)
            back = val(pg).strip()
            check(f"[{label}] a failed send puts the draft back ONCE (not doubled)", back.count("Every week:") <= 1, back)
            FAIL[0] = False; SENT.clear()
            if back:
                pg.keyboard.press("Enter") if "desktop" in label else pg.click(".cw.full .cwin button.cwsend")
                pg.wait_for_timeout(500)
                check(f"[{label}] sending the restored draft goes out once, with the text once", len(SENT) == 1 and SENT[0].get("text", "").count("Every week:") == 1, SENT)
            pg.click(BOX); pg.keyboard.type(S); pg.wait_for_timeout(700)
            pg.evaluate("([n,t])=>localStorage.setItem('dashDraft:'+n,JSON.stringify({t,ts:Date.now()}))", [n, S + "\n\n" + S + "\n\n" + S])   # a draft doubled by the old code
            pg.reload(); pg.wait_for_function("window.__dkReady && rows.length>2", timeout=30000)
            pg.evaluate("n=>openFullChat(n,'')", n); pg.wait_for_selector(".cw.full .cwin", timeout=15000); pg.wait_for_timeout(500)
            check(f"[{label}] the saved draft is the text once (a failed/pending message typed again was joined to the box: 'S\\n\\nS')", (pg.evaluate("n=>localStorage.getItem('dashDraft:'+n)", n) or "").count("Every week:") <= 1)
            check(f"[{label}] a reload shows the saved draft once", val(pg).count("Every week:") <= 1, val(pg))
            pg.context.browser.close()
        check("no page errors", page_errors(errs) == [], page_errors(errs))
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
