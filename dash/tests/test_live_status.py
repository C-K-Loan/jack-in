#!/usr/bin/env python3
"""The live status line in the full-screen chat while a turn runs: '✻ Beaming… 1m 14s · ↓ 1.1k tokens' from the pane's spinner row, the elapsed time ticking every second on the client, the ↓ pulsing while the token
count rises, dimmed + 'no tokens 30 s' when it stalls, amber 'no progress 90 s', red at 5 min; hidden when idle. Chromium desktop + WebKit iPhone. /api/chat mocked, Date.now driven by the test."""
import _bootstrap  # isolate the host profile/DB before importing the app
from _port import free_port
from _pageerr import page_errors
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
SHOT = os.environ.get("SHOT_DIR")
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:300])
WORKING = {"on": True}
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    items = [{"id": f"i{i}", "role": "assistant" if i % 2 else "user", "text": f"message {i}", "ts": 1796660000 + i * 60} for i in range(6)]
    live = {"spinner": "✻ Beaming… (1m 14s · ↓ 1.1k tokens)", "tail": ["some output"]} if WORKING["on"] else None
    st = {"state": "working", "sub": "", "detail": "", "text": ""} if WORKING["on"] else {"state": "idle", "sub": "", "detail": "", "text": ""}
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": st, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": items, "more": False, "capped": False, "limit": 150, "live_now": live}))
def up(pg): pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=60000)
def run(pg, label):
    WORKING["on"] = True
    pg.goto(f"http://127.0.0.1:{PORT}/"); up(pg)
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlive:not([hidden]) .lsl", timeout=30000)
    txt = lambda: pg.evaluate("document.querySelector('.cw.full .cwlive .lsl').textContent")
    cls = lambda: pg.evaluate("document.querySelector('.cw.full .cwlive .lsl').className")
    t = txt()
    check(f"{label}: the status line shows verb, elapsed time and tokens: {t!r}", "Beaming…" in t and "1m" in t and "1.1k tokens" in t and "↓" in t, t)
    # take over the clock and the polls
    pg.evaluate("window.__T=Date.now();Date.now=()=>window.__T;window.updateLive=function(){};window.__c=CH.get('alpha-dev-1')")
    step = lambda secs, spin, sig="x": pg.evaluate("([s,sp,sig])=>{window.__T+=s*1000;lsNote(window.__c,sp,sig);lsTick()}", [secs, spin, sig])
    tick = lambda secs: pg.evaluate("s=>{window.__T+=s*1000;lsTick()}", secs)
    step(0, "✻ Beaming… (1m 14s · ↓ 1.1k tokens)")
    tick(5)
    check(f"{label}: the elapsed time ticks on the client with no new data (1m 19s)", "1m 19s" in txt(), txt())
    step(0, "✻ Beaming… (1m 19s · ↓ 1.2k tokens)")
    check(f"{label}: the count rising pulses the ↓ ('up')", pg.evaluate("document.querySelector('.cw.full .cwlive .lsarr').classList.contains('up')"))
    tick(5)
    check(f"{label}: ... and the pulse stops a few seconds after it stops rising", not pg.evaluate("document.querySelector('.cw.full .cwlive .lsarr').classList.contains('up')"))
    tick(26)
    check(f"{label}: 31 s with no change: dimmed + 'no tokens 31 s'", "lsd" in cls() and "no tokens 31 s" in txt() and "lsa" not in cls(), (cls(), txt()))
    tick(60)
    check(f"{label}: 91 s: amber 'no progress'", "lsa" in cls() and "no progress" in txt(), (cls(), txt()))
    if SHOT: pg.screenshot(path=f"{SHOT}/live-status-amber-{label.split()[0]}.png")
    tick(215)
    check(f"{label}: 5+ min: red", "lsr" in cls() and "no progress" in txt(), (cls(), txt()))
    step(1, "✻ Beaming… (6m 22s · ↓ 1.9k tokens)")
    check(f"{label}: tokens arriving again clears the warning at once", "lsd" not in cls() and "lsa" not in cls() and "lsr" not in cls() and "no " not in txt().split("tokens")[-1], (cls(), txt()))
    # idle: hidden
    WORKING["on"] = False
    pg.evaluate("window.updateLive=undefined"); 
def idle(pg, label):
    WORKING["on"] = False
    pg.goto(f"http://127.0.0.1:{PORT}/"); up(pg)
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlog .m", timeout=30000); pg.wait_for_timeout(800)
    check(f"{label}: an idle agent shows no status line", pg.evaluate("(()=>{const e=document.querySelector('.cw.full .cwlive');return !e||e.hidden||!e.querySelector('.lsl')})()"))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1400, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "chromium desktop"); idle(pg, "chromium desktop"); ctx.close(); b.close()
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "iPhone WebKit"); idle(pg, "iPhone WebKit"); ctx.close(); b.close()
    check("no page errors", not page_errors(errs), page_errors(errs)[:3])
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
