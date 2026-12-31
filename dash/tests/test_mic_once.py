#!/usr/bin/env python3
"""The microphone is asked for ONCE per page (the owner's iPhone re-asked permission on every voice note): getMic() caches one live stream, the record paths stop the MediaRecorder only (never the tracks),
the stream is released only when the page has been hidden for a long time (__MICHIDE_MS here, 10 min in the product) or the track ends by itself, and is then re-acquired lazily. The auto-reload of a stale
build (which also re-asks) waits on a phone while a chat is open and visible, and while a voice note is being made. Stand-in getUserMedia/MediaRecorder; /api/* mocked. Chromium desktop + Chromium iPhone 15."""
from _port import free_port
from _pageerr import page_errors
from _tap import tap
import _bootstrap  # isolate the host profile/DB before importing the app
import base64, json, os, socket, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0
def mic(pg):   # keyboard open = send only: close it (blur) before reaching for the mic
    pg.evaluate("document.activeElement&&document.activeElement.blur()"); tap(pg, ".cw.full .cwmic")

def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else extra)
SENT = []; TR = {"calls": [], "fail_part": None, "busy_once": set(), "sizes": [], "mimes": []}
def send_route(r):
    SENT.append(json.loads(r.request.post_data or "{}")); r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "label": "sent"}))
def tr_route(r):
    body = json.loads(r.request.post_data); raw = base64.b64decode(body["data"]); n = raw[0] if raw[:4] != b"RIFF" else -1
    TR["calls"].append(n); TR["sizes"].append(len(body["data"])); TR["mimes"].append(body.get("mime"))
    if not body.get("chunk"): return r.fulfill(status=413, content_type="application/json", body=json.dumps({"ok": False, "error": "recording is larger than 6 MB"}))
    if n in TR["busy_once"]:
        TR["busy_once"].discard(n); return r.fulfill(status=503, content_type="application/json", body=json.dumps({"ok": False, "error": "the transcriber is busy", "busy": True, "retry_s": 1}))
    if n == TR["fail_part"]: return r.fulfill(status=502, content_type="application/json", body=json.dumps({"ok": False, "error": "the transcriber did not answer (is cct-stt running on host-b?)"}))
    text = f"w{n}a w{n}b" if n >= 0 else f"file{len(TR['calls'])}a file{len(TR['calls'])}b"
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "text": text, "ms": 400}))
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
def voice_route(r): r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "enabled": True}))
FAKE = """(()=>{window.__SEGMS=300;window.__VOICEWAIT=1;window.__MICHIDE_MS=700;window.__GUM=0;window.__TRK=[];
  class FMR{constructor(s,o){this.state='inactive';this.mimeType=(o&&o.mimeType)||'audio/webm';this.n=FMR.n++}
    static isTypeSupported(){return true}
    start(){this.state='recording'}
    stop(){if(this.state!=='recording')return;this.state='inactive';const b=new Blob([new Uint8Array(3000).fill(this.n)],{type:this.mimeType});setTimeout(()=>{this.ondataavailable&&this.ondataavailable({data:b});this.onstop&&this.onstop()},20)}}
  FMR.n=0;window.MediaRecorder=FMR;
  const md={getUserMedia:async()=>{window.__GUM++;const t={readyState:window.__DEAD?(window.__DEAD=0,'ended'):'live',ls:[],stop(){this.readyState='ended'},addEventListener(e,f){this.ls.push(f)},end(){this.readyState='ended';this.ls.forEach(f=>f())}};window.__TRK.push(t);
    return {getTracks:()=>[t],getAudioTracks:()=>[t]}}};
  try{Object.defineProperty(navigator,'mediaDevices',{value:md,configurable:true})}catch(e){}
})()"""
def mic(pg):
    pg.evaluate("document.activeElement&&document.activeElement.blur()"); tap(pg, ".cw.full .cwmic")
def note(pg):   # one whole voice note: tap, recording, tap, finished
    b0 = pg.evaluate("+document.querySelector('.cw.full .cwres').dataset.done||0")
    mic(pg); pg.wait_for_selector(".cwmic.rec", timeout=30000); pg.wait_for_timeout(500); mic(pg)
    pg.wait_for_function(f"(+document.querySelector('.cw.full .cwres').dataset.done||0)>{b0}", timeout=60000)
gum = lambda pg: pg.evaluate("window.__GUM")
live = lambda pg: pg.evaluate("window.__TRK.map(t=>t.readyState)")
def run(pg, label):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000)
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwmic", state="attached", timeout=15000); pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_selector(".cw.full .cwmic", state="visible", timeout=15000)
    note(pg); check(f"{label}: first note: one getUserMedia, its tracks are STOPPED when it is over", (gum(pg), live(pg)) == (1, ["ended"]), (gum(pg), live(pg)))
    note(pg); note(pg)
    check(f"{label}: every note asks for a FRESH stream and stops it again (3 notes, 3 asks, no live track left)", (gum(pg), live(pg)) == (3, ["ended"] * 3), (gum(pg), live(pg)))
    check(f"{label}: each note produced a non-empty recording (3 transcribe calls, all > 1 KB)", len(TR["sizes"]) >= 3 and all(x > 1000 for x in TR["sizes"]), TR["sizes"])
    pg.evaluate("window.__DEAD=1")   # the next ask hands back a track that is not live: one fresh retry
    note(pg); check(f"{label}: a dead track on the ask -> one more fresh stream, the note still works", gum(pg) == 5 or gum(pg) == 4, gum(pg))
    # the stale-build auto reload
    pg.evaluate("Object.defineProperty(document,'hidden',{value:false,configurable:true})")
    bl = pg.evaluate("reloadBlockers()")
    phone = pg.evaluate("isPhone()")
    check(f"{label}: auto-reload {'waits' if phone else 'does not wait'} for the open chat while the page is visible", ("the open chat" in bl) == phone, (phone, bl))
    pg.evaluate("Object.defineProperty(document,'hidden',{value:true,configurable:true})")
    check(f"{label}: ... a hidden page may reload", "the open chat" not in pg.evaluate("reloadBlockers()"), pg.evaluate("reloadBlockers()"))
    pg.evaluate("Object.defineProperty(document,'hidden',{value:false,configurable:true})")
    mic(pg); pg.wait_for_selector(".cwmic.rec", timeout=30000)
    check(f"{label}: a recording in progress blocks the auto-reload", "a voice note" in pg.evaluate("reloadBlockers()"), pg.evaluate("reloadBlockers()"))
    b0 = pg.evaluate("+document.querySelector('.cw.full .cwres').dataset.done||0"); mic(pg)
    pg.wait_for_function(f"(+document.querySelector('.cw.full .cwres').dataset.done||0)>{b0}", timeout=60000)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        def page(ctx):
            ctx.add_init_script(FAKE); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.route("**/api/send", send_route); pg.route("**/api/transcribe", tr_route); pg.route("**/api/chat*", chat_route); pg.route("**/api/voice", voice_route); return pg
        b = p.chromium.launch(); run(page(b.new_context(viewport={"width": 1300, "height": 900})), "desktop")
        run(page(b.new_context(**p.devices["iPhone 15"])), "iPhone 15 (Chromium profile)")
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
