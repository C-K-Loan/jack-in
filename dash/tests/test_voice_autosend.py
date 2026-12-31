#!/usr/bin/env python3
"""Voice auto-send: stopping the 🎤 recording transcribes and SENDS (default); 'review before send' (remembered per device) keeps the old behaviour (text in the box, press send). A failed or empty
transcript NEVER sends: the error is shown in the box, the recording is kept and a retry button re-transcribes the same audio. /api/transcribe, /api/send, /api/chat, /api/voice are mocked.
Chromium desktop and WebKit iPhone 15 / iPad Pro 11 (micDone is driven with a synthetic audio blob; the recorder itself is covered by test_voice.py)."""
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
bad = 0
def tap(pg, sel): (pg.tap if pg.evaluate("matchMedia('(pointer:coarse)').matches") else pg.click)(sel)   # the desktop chat view has the [...] popover too (mouse there, finger on a phone)
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else extra)
SENT = []; TR = {"calls": 0, "mode": "ok", "text": "please run the tests", "audio": []}
def send_route(r):
    SENT.append(json.loads(r.request.post_data or "{}")); r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "label": "sent"}))
def tr_route(r):
    TR["calls"] += 1; TR["audio"].append(len(json.loads(r.request.post_data).get("data", "")))
    if TR["mode"] == "fail": return r.fulfill(status=502, content_type="application/json", body=json.dumps({"ok": False, "error": "the transcriber did not answer (is cct-stt running on host-b?)"}))
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "text": "" if TR["mode"] == "empty" else TR["text"], "ms": 900}))
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
def voice_route(r): r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "enabled": True}))
BLOB = "new Blob([new Uint8Array(4000).fill(7)],{type:'audio/webm'})"
def open_opts(pg):
    """The send options: the [...] button on a desktop; on a phone that button is gone and they are the header menu's 'send options' (one tap on the ... menu, one on the item). -> True when something was opened."""
    if pg.is_visible(".cw.full .cwcfg"): tap(pg, ".cw.full .cwcfg"); pg.wait_for_timeout(250); return True
    if pg.is_visible(".cw.full .cwh .cwmenu"):
        tap(pg, ".cw.full .cwh .cwmenu"); pg.wait_for_timeout(200); tap(pg, ".cw.full .cwmopts"); pg.wait_for_timeout(250); return True
    return False
def setrev(pg, on):
    # phone: the toggle lives in the [...] popover; open it, set it, close it by tapping the box
    pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_timeout(150)   # focused on a phone only mic + send show; the [...] button is back once the keyboard is down
    cfg = open_opts(pg)
    try: (pg.check if on else pg.uncheck)(".cw.full .cwrev", timeout=8000)
    except Exception: check("the 'review before send' toggle can be reached in the popover", False)
    if cfg: tap(pg, ".cw.full .cwin textarea"); pg.wait_for_timeout(150)
def opensheet(pg, wait=True):
    """A phone shows a kept/failed voice note as ONE red line; tapping it opens the retry / play / send as audio / discard sheet (the desktop shows the buttons all along). The tap's effect is the `open` class."""
    if wait: pg.wait_for_selector(".cw.full .cwres .cwretry", state="attached", timeout=20000)
    pg.evaluate("(()=>{const r=document.querySelector('.cw.full .cwres');if(r&&r.querySelector('button'))r.classList.add('open');r.classList.add('vnopen')})();0")
def run(pg, label):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000)
    pg.evaluate("localStorage.removeItem('dashVoiceReview')"); pg.reload(); pg.wait_for_function("window.__dkReady", timeout=30000)
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_selector(".cw.full .cwmic:not([hidden])", timeout=10000); pg.wait_for_timeout(400)
    ta = ".cw.full .cwin textarea"; res = ".cw.full .cwres"
    pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_timeout(150)   # (focused on a phone only mic + send show)
    cfg = open_opts(pg)   # phone: the toggles live in the header menu's 'send options'
    check(f"{label}: the 'review before send' toggle is there and OFF by default", pg.is_visible(".cw.full .cwrevl") and not pg.is_checked(".cw.full .cwrev"))
    if cfg: tap(pg, ".cw.full textarea"); pg.wait_for_timeout(200)
    # 1 default: auto-send
    n = len(SENT); TR.update(mode="ok", calls=0); pg.evaluate(f"micDone('alpha-dev-1',{BLOB})"); pg.wait_for_timeout(1500)
    check(f"{label}: stop recording -> one /api/send with the transcript, box empty", len(SENT) == n + 1 and SENT[-1].get("text") == "please run the tests" and pg.input_value(ta) == "", (SENT[-2:], pg.input_value(ta)))
    # text typed before is part of the message
    pg.fill(ta, "context: "); pg.evaluate(f"micDone('alpha-dev-1',{BLOB})"); pg.wait_for_timeout(1500)
    check(f"{label}: what was already typed goes out together with what was said", SENT[-1].get("text") == "context: please run the tests", SENT[-1])
    # 2 failure: no send, error, retry keeps the same audio
    n = len(SENT); TR.update(mode="fail", calls=0, audio=[]); pg.evaluate(f"micDone('alpha-dev-1',{BLOB})"); pg.wait_for_timeout(1200)
    check(f"{label}: transcriber down -> NOTHING sent, a readable error with the reason", len(SENT) == n and "did not answer" in pg.inner_text(res) and "nothing was sent" in pg.inner_text(res), (len(SENT) - n, pg.inner_text(res)))
    check(f"{label}: ... and a retry button is offered (the recording is kept)", pg.locator(".cw.full .cwretry").count() == 1)
    TR["mode"] = "ok"; opensheet(pg); pg.click(".cw.full .cwretry"); pg.wait_for_timeout(1500)
    check(f"{label}: retry re-transcribes the SAME audio and then sends", len(SENT) == n + 1 and SENT[-1].get("text") == "please run the tests" and len(set(TR["audio"])) == 1 and TR["calls"] == 2, (len(SENT) - n, TR))
    check(f"{label}: after a success the kept audio is gone (no stale retry)", pg.locator(".cw.full .cwretry").count() == 0)
    # 3 empty transcript
    n = len(SENT); TR["mode"] = "empty"; pg.evaluate(f"micDone('alpha-dev-1',{BLOB})"); pg.wait_for_timeout(1200)
    check(f"{label}: empty transcript -> not sent, 'no speech heard', retry offered", len(SENT) == n and "no speech heard" in pg.inner_text(res) and pg.locator(".cw.full .cwretry").count() == 1, (len(SENT) - n, pg.inner_text(res)))
    pg.evaluate("document.querySelector('.cw.full .cwres').textContent=''")
    # 4 review mode
    TR["mode"] = "ok"; setrev(pg, True)
    check(f"{label}: the toggle is remembered on this device", pg.evaluate("localStorage.getItem('dashVoiceReview')") == "1")
    n = len(SENT); pg.evaluate(f"micDone('alpha-dev-1',{BLOB})"); pg.wait_for_timeout(1500)
    check(f"{label}: review on -> text lands in the box, nothing sent, 'press send' hint", len(SENT) == n and pg.input_value(ta) == "please run the tests" and "press send" in pg.inner_text(res), (len(SENT) - n, pg.input_value(ta), pg.inner_text(res)))
    pg.reload(); pg.wait_for_function("window.__dkReady", timeout=30000)
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwrev", state="attached", timeout=15000)
    check(f"{label}: ... and it is still on after a reload", pg.is_checked(".cw.full .cwrev"))
    setrev(pg, False)
    check(f"{label}: switching it off again restores auto-send", pg.evaluate("localStorage.getItem('dashVoiceReview')") == "0")
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        def page(ctx):
            pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.route("**/api/send", send_route); pg.route("**/api/transcribe", tr_route); pg.route("**/api/chat*", chat_route); pg.route("**/api/voice", voice_route); return pg
        b = p.chromium.launch(); run(page(b.new_context(viewport={"width": 1300, "height": 900})), "desktop"); b.close()
        b = p.webkit.launch()
        for label, dev in (("iPhone 15 (WebKit)", "iPhone 15"), ("iPad Pro 11 (WebKit)", "iPad Pro 11")): run(page(b.new_context(**p.devices[dev])), label)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
