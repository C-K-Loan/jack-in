#!/usr/bin/env python3
"""The user's own bubble the moment a voice recording STOPS, and a poll that is fast right after the user's own send (USER 12-16).
 A  stop -> at once a 'voice note: transcribing…' bubble (before the dashboard has answered anything), then it shows the transcribed text, then queued/sending, then delivered; when the transcript row
    lands the bubble is gone and the message shows exactly ONCE (no duplicate)
 B  the transcription fails -> the bubble is dropped and the existing red error + kept-recording buttons are there; nothing is left pending
 C  the chat poll had backed off to 8 s: stopping a recording (voice) brings a poll within ~1.5 s, and a typed send resets the backoff at once (bo=0, due now)
Stand-in recorder and dashboard: tests/_voicepage.py. Chromium desktop + WebKit iPhone 15."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # noqa: F401  (isolates the host profile/DB before the app is imported)
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
from _voicepage import Dash, TA as ta, mic, fresh as _fresh, done, settle, rec, btns, J
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
DS = Dash(segms=100)
PEND = ".cw.full .cwlog .m.pend"
def pends(pg): return pg.evaluate(f"[...document.querySelectorAll({PEND!r})].map(e=>e.textContent)")
def user_rows(pg, w): return pg.evaluate("w=>[...document.querySelectorAll('.cw.full .cwlog .m.user')].filter(e=>e.textContent.includes(w)).length", w)
def wait_pend(pg, *words, t=20000): pg.wait_for_function(f"ws=>[...document.querySelectorAll({PEND!r})].some(e=>ws.every(w=>e.textContent.includes(w)))", arg=list(words), timeout=t)
def run(pg, label, chat_calls):
    _fresh(pg, PORT)
    # A
    DS.reset(mode="transcribing", pv_skip=set(range(500))); rec(pg, 2); t0 = time.time(); mic(pg); wait_pend(pg, "voice note", "transcribing", t=3000)
    check(f"{label}: A stop -> the 'voice note: transcribing…' bubble is there at once ({time.time() - t0:.1f} s), before any answer", len(pends(pg)) == 1, pends(pg))
    DS.wait(pg, lambda: len(DS.VS) >= 1, 20); wait_pend(pg, "transcribing", t=3000)
    DS.mode = "ok"; wait_pend(pg, "w0", "delivered")
    check(f"{label}: A it became the transcribed text and then delivered (same bubble, one of them)", len(pends(pg)) == 1 and "voice note" not in pends(pg)[0], pends(pg))
    word = "w0"; said = pg.evaluate("CH.get('alpha-dev-1').pend[0].text")
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1))
    items = [{"id": "u1", "ts": ts, "role": "user", "text": said}]
    pg.route("**/api/chat*", lambda r: r.fulfill(status=200, content_type=J, body=json.dumps({"name": "alpha-dev-1", "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
             "rolled": False, "mtime": 2, "rev": "r2", "token": "t2", "items": items, "more": False, "capped": False, "limit": 150, "live_now": None})))
    pg.evaluate("CH.get('alpha-dev-1').token='';loadChat('alpha-dev-1')"); pg.wait_for_function(f"document.querySelectorAll({PEND!r}).length===0", timeout=10000)
    check(f"{label}: A the transcript row landed -> the bubble is gone and the message shows ONCE", user_rows(pg, word) == 1, user_rows(pg, word))
    pg.unroute("**/api/chat*")
    # B
    _fresh(pg, PORT); DS.reset(mode="failed", error="the transcriber did not answer"); rec(pg, 2); b0 = done(pg); mic(pg); settle(pg, b0)
    check(f"{label}: B a failed transcription: no bubble left, the red error and the kept-recording buttons are there", pends(pg) == [] and "NOT sent" in pg.inner_text(".cw.full .cwres") and btns(pg) == [1, 1, 1, 1], (pends(pg), btns(pg)))
    # C
    _fresh(pg, PORT); DS.reset(mode="transcribing"); rec(pg, 2)
    pg.evaluate("(()=>{const c=CH.get('alpha-dev-1');c.bo=8000;c.nextAt=Date.now()+8000})()"); n0 = chat_calls[0]; mic(pg)
    pg.wait_for_timeout(1800)
    check(f"{label}: C stopping a voice recording brings a chat poll within 1.8 s although the backoff was at 8 s", chat_calls[0] > n0, (n0, chat_calls[0]))
    DS.mode = "ok"; DS.wait(pg, lambda: True, 1)
    _fresh(pg, PORT); DS.reset()
    pg.fill(ta, "hello there"); pg.click(".cw.full .cwsend", trial=True)   # trial: the click checks only
    # the send and the read in ONE page task: the 1 s poll timer could run between a click and a separate read, and its "unchanged" answer is a new 1 s step
    st = pg.evaluate("(()=>{const c=CH.get('alpha-dev-1');c.bo=8000;c.nextAt=Date.now()+8000;document.querySelector('.cw.full .cwsend').click();return [c.bo,c.nextAt>Date.now()]})()")
    check(f"{label}: C a typed send resets the backoff at once (bo 0, due now)", st == [0, False], st)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []; calls = [0]
        for phone in (False, True):
            b = (p.webkit if phone else p.chromium).launch(); ctx = b.new_context(**p.devices["iPhone 15"]) if phone else b.new_context(viewport={"width": 1300, "height": 900})
            pg = DS.page(ctx, errs); pg.on("request", lambda r: calls.__setitem__(0, calls[0] + ("/api/chat" in r.url)))
            run(pg, "iPhone 15 (WebKit)" if phone else "desktop", calls); b.close()
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
