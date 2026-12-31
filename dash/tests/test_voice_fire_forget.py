#!/usr/bin/env python3
"""Fire-and-forget voice send, page side (USER: 'when I stop recording it should just send; I do not want to wait for the chunking'). On stop the page hands the WHOLE recording to the dashboard in one
POST (/api/voice-send) and is done: the dashboard transcribes it through the shared speech service and sends it, even if the phone locks or the tab closes.
 A  stop -> the hand-over POST is out within 3 s; it carries a clip id, the agent, what was typed and every file of the recording; nothing goes through the plain send; the box is empty; the page says
    'voice queued', then the text that was really sent
 B  stop, then the page is closed: the hand-over had already happened, exactly one POST
 C  a network failure retries with the SAME clip id (a phone retry can never send twice)
 D  the dashboard could not transcribe: a readable error, the audio is kept, retry = the same clip id with retry:true
 E  the dashboard cannot be reached at all: what was typed is back in the box, 'NOT sent', retry offered
 F  a typed message sent right after stop is requested AFTER the voice hand-over
 G  a second recording right after the first: two jobs, two clip ids, each with only its own files
A stand-in recorder and dashboard: tests/_voicepage.py. Chromium desktop + WebKit iPhone 15."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import base64, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
from _voicepage import Dash, TA as ta, RES as res, mic, fresh as _fresh, idb, idb_empty, done, settle, rec, stop, btns, nums, whole, part_no
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
DS = Dash(segms=100)   # a new recorder file every 0.1 s (not 0.3 s): this test is about the hand-over, it only needs N files to exist, so the waits are 3x shorter
def fresh(pg, review=False): _fresh(pg, PORT, review)
def text(pg): return pg.inner_text(res)
def wait_text(pg, *words): pg.wait_for_function("ws=>ws.every(w=>document.querySelector('.cw.full .cwres').textContent.includes(w))", arg=list(words), timeout=60000)
def preview(pg): return pg.inner_text(".cw.full .cwres .cwprev") if pg.locator(".cw.full .cwres .cwprev").count() else ""
def recording(pg): return pg.evaluate("document.querySelector('.cw.full .cwmic').classList.contains('rec')")

def opensheet(pg):
    """A phone shows a kept/failed voice note as ONE red line (tap = the retry / play / send as audio / discard sheet); the desktop shows the buttons all along."""
    pg.wait_for_selector(".cw.full .cwres .cwretry", state="attached", timeout=20000)
    pg.evaluate("(()=>{const r=document.querySelector('.cw.full .cwres');if(r&&r.querySelector('button')){r.classList.add('open');r.classList.add('vnopen')}})();0")
def run(pg, label):
    fresh(pg); wide = pg.evaluate("innerWidth") > 760
    def typed(t):
        if wide: pg.fill(ta, t)
        return t if wide else ""
    # A
    DS.reset(mode="transcribing"); T = typed("box text"); rec(pg, 4)
    t0 = time.time(); mic(pg); DS.wait(pg, lambda: len(DS.VS) >= 1, 20); took = time.time() - t0; b = DS.VS[0] if DS.VS else {"parts": []}
    check(f"{label}: A stop -> the hand-over POST is out within 3 s ({took:.1f} s)", len(DS.VS) == 1 and took < 3, (len(DS.VS), took))
    check(f"{label}: A it carries a clip id, the agent, what was typed and EVERY file of the recording in order (the live text only where there is some, each small)", len(b.get("clip", "")) >= 8 and b.get("name") == "alpha-dev-1" and b["text"] == T and whole(b) and len(b["parts"]) >= 4 and all("data" in p and len(p["data"]) < 20000 for p in b["parts"]) and all(p.get("text", "pv").startswith("pv") for p in b["parts"]), b.get("text"))
    wait_text(pg, "voice queued", "alpha-dev-1")
    check(f"{label}: A nothing went through the plain send, the box is empty, the page says 'voice queued' (not waiting on anything)", not DS.SENT and pg.input_value(ta) == "" and "finishing" not in text(pg) and not pg.evaluate("MIC.busy"), (DS.SENT, pg.input_value(ta), text(pg)))
    DS.mode = "ok"; wait_text(pg, "voice sent to alpha-dev-1")
    check(f"{label}: A later the text that was really sent shows; still one POST, nothing in the box, nothing kept", (T + " " + DS.said(b)).strip()[:40] in text(pg) and len(DS.VS) == 1 and pg.input_value(ta) == "" and not DS.SENT and idb_empty(pg), (text(pg), len(DS.VS)))
    # C
    fresh(pg); DS.reset(vs_drop=2); rec(pg, 2); mic(pg); wait_text(pg, "voice sent to")
    check(f"{label}: C 2 dropped POSTs then success: 3 POSTs, ALL with the same clip id and the same files", len(DS.VS) == 3 and len({v["clip"] for v in DS.VS}) == 1 and len({tuple(nums(v)) for v in DS.VS}) == 1, [v["clip"] for v in DS.VS])
    # D
    fresh(pg); DS.reset(mode="failed", error="the transcriber did not answer (is cct-stt running on host-c?)"); rec(pg, 2); stop(pg); txt = text(pg)
    check(f"{label}: D the dashboard could not transcribe -> a readable error, 'NOT sent', the audio is kept, a retry button and the other choices", "NOT sent" in txt and "did not answer" in txt and "kept" in txt and not DS.SENT and btns(pg) == [1, 1, 1, 1], txt)
    clip = DS.VS[0]["clip"]; DS.mode = "ok"; opensheet(pg); pg.click(".cw.full .cwres .cwretry"); wait_text(pg, "voice sent to")
    check(f"{label}: D retry = the same clip id with retry:true, and then it is sent", len(DS.VS) == 2 and DS.VS[1]["clip"] == clip and DS.VS[1].get("retry") is True and idb_empty(pg), [(v["clip"], v.get("retry")) for v in DS.VS])
    # E
    fresh(pg); DS.reset(vs_drop=99); T = typed("do not lose me"); rec(pg, 2); stop(pg)
    check(f"{label}: E dash unreachable -> what was typed is back in the box, 'NOT sent', retry offered, the recording kept", "NOT sent" in text(pg) and pg.input_value(ta) == T and btns(pg) == [1, 1, 1, 1] and idb(pg)["clips"] == 1, (text(pg), pg.input_value(ta)))
    # F
    fresh(pg); DS.reset(mode="transcribing"); rec(pg, 2); mic(pg); DS.wait(pg, lambda: len(DS.VS) >= 1, 20)
    pg.fill(ta, "typed right after"); pg.evaluate("sendChat('alpha-dev-1')"); DS.wait(pg, lambda: len(DS.SENT) >= 1, 20)
    check(f"{label}: F a typed message sent right after stop is requested AFTER the voice hand-over", DS.EV[:2] == ["voice-send", "send"] and DS.SENT and DS.SENT[0]["text"] == "typed right after", (DS.EV, DS.SENT))
    # G
    fresh(pg); DS.reset(); rec(pg, 2); stop(pg); rec(pg, 2); stop(pg); wait_text(pg, "voice sent to"); a, b = DS.VS[0], DS.VS[1]
    check(f"{label}: G two recordings in a row = two jobs with their own clip ids and only their own files", len(DS.VS) == 2 and a["clip"] != b["clip"] and whole(a) and whole(b) and max(nums(a)) < min(nums(b)) and idb_empty(pg), (nums(a), nums(b)))
def run_close(pg, label):
    fresh(pg); DS.reset(mode="transcribing"); rec(pg, 3); mic(pg); DS.wait(pg, lambda: len(DS.VS) >= 1, 20); n = len(DS.VS); pg.close(); time.sleep(1.0)
    check(f"{label}: B stop, then the page is closed -> the hand-over had already happened, exactly one POST (the server finishes and sends)", n == 1 and len(DS.VS) == 1 and whole(DS.VS[0]) and not DS.SENT, (n, len(DS.VS)))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        def page(ctx): return DS.page(ctx, errs)
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1300, "height": 900}); run(page(ctx), "desktop"); run_close(page(ctx), "desktop"); b.close()
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); run(page(ctx), "iPhone 15 (WebKit)"); run_close(page(ctx), "iPhone 15 (WebKit)")
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
