#!/usr/bin/env python3
"""Live dictation with ONE speech API (USER 11-22: live text on iPad / phone; USER 12-05: one API for everyone). While you talk the page shows a live PREVIEW of what it hears, piece by piece; the preview
is display only. The text that is sent (or put in the box under 'review before send') always comes from the WHOLE recording, through one job on the dashboard (tests/test_voice_keep.py has the failures).
 1  the keyboard-dictation tip on touch tablets
 2  live text shows WHILE recording, in the message box, marked as live; it cannot be edited or sent; a box changed by something else meanwhile is left alone and its text goes out in front of the spoken text
 3  the speech service is busy with real work: preview pieces are skipped (shown as …), each asked once and never again; the recording and the final text are untouched
 4  a slow preview never holds anything up: later pieces wait their turn (only the newest is asked), stop hands the job over at once, a late preview answer changes nothing
 5  the length cap (15 min, here 2 s) stops the recording by itself and still hands it over
 6  'review before send': the same job as a review, the text lands in the box behind what was typed, nothing is sent
 7  an audio FILE (the phone's own recorder) goes up whole, as it is, as one job: no decoding or cutting in the browser
A stand-in recorder and dashboard: tests/_voicepage.py. Chromium desktop + WebKit iPhone 15 + iPad Pro 11."""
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
DS = Dash()
def fresh(pg, review=False): _fresh(pg, PORT, review)
def text(pg): return pg.inner_text(res)
def wait_text(pg, *words): pg.wait_for_function("ws=>ws.every(w=>document.querySelector('.cw.full .cwres').textContent.includes(w))", arg=list(words), timeout=60000)
def live_box(pg): return pg.evaluate("document.querySelector('.cw.full .cwin textarea').classList.contains('cwlive')")
def preview(pg): return pg.inner_text(".cw.full .cwres .cwprev") if pg.locator(".cw.full .cwres .cwprev").count() else ""
def recording(pg): return pg.evaluate("document.querySelector('.cw.full .cwmic').classList.contains('rec')")

def run(pg, label, touch):
    fresh(pg); wide = pg.evaluate("innerWidth") > 760
    tip = pg.locator(".cw.full .cwtip"); touch = touch and wide   # on a phone the tip line is gone (the composer is one compact row); an iPad keeps it
    check(f"{label}: 1 the keyboard-dictation tip is {'shown' if touch else 'not shown'} under the box", tip.is_visible() == touch and (not touch or "keyboard's 🎙 for instant dictation, then tap send" in tip.inner_text()), tip.inner_text() if touch else "")
    # 2 the preview
    DS.reset(); rec(pg, 2); pg.wait_for_function("document.querySelector('.cw.full .cwin textarea').value.includes('pv1')", timeout=60000)
    check(f"{label}: 2 live text shows WHILE still recording, in order, IN THE MESSAGE BOX (USER 12-06), marked as live (dimmed, italic)", recording(pg) and pg.input_value(ta).startswith("pv0 pv1") and live_box(pg)
          and pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwin textarea')).fontStyle") == "italic" and "recording" in text(pg) and "tap ■ to stop" in text(pg) and "live text, not final yet" in text(pg), (pg.input_value(ta), text(pg)))
    v0 = pg.input_value(ta); pg.focus(ta); pg.keyboard.type("x"); pg.evaluate("document.activeElement&&document.activeElement.blur()")
    check(f"{label}: 2 ... live text cannot be typed into (it is about to be replaced) and cannot be sent", "x" not in pg.input_value(ta) and pg.input_value(ta).startswith(v0) and (pg.evaluate("sendChat('alpha-dev-1')") or True) and not DS.SENT and live_box(pg), (v0, pg.input_value(ta), DS.SENT))
    pg.evaluate("(()=>{const t=document.querySelector('.cw.full .cwin textarea');t.value='EDIT';t.dispatchEvent(new Event('input',{bubbles:true}))})()")   # typing while it records
    pg.wait_for_function("MIC.live&&MIC.live.parts.length>=8", timeout=60000)
    check(f"{label}: 2 a box that was changed by something else meanwhile is left alone from then on (the live text goes back to the status line) and the stop button stays", pg.input_value(ta) == "EDIT" and not live_box(pg) and "pv" in preview(pg) and recording(pg) and pg.is_visible(".cw.full .cwmic"), pg.input_value(ta))
    pvlen = len(preview(pg)); stop(pg); wait_text(pg, "voice sent to"); job = DS.VS[0]
    check(f"{label}: 2 stop -> ONE job: every file in order, the typed text in front, and the status shows the real text", len(DS.VS) == 1 and whole(job) and len(job["parts"]) >= 8 and job["text"] == "EDIT" and ("EDIT " + DS.said(job))[:40] in text(pg) and not DS.SENT and not DS.FINAL and pg.input_value(ta) == "", (nums(job), job["text"], text(pg)))
    check(f"{label}: 2 the preview line is capped (the tail of what was heard, {pvlen} chars) and every file is small", pvlen <= 240 and max(len(p["data"]) for p in job["parts"]) < 20000, pvlen)
    ov = pg.evaluate("document.documentElement.scrollWidth-document.documentElement.clientWidth")
    check(f"{label}: 2 no horizontal page scroll", ov <= 0, ov)
    # 3 skipped previews
    fresh(pg); DS.reset(pv_skip={1, 2, 3}); rec(pg, 6); pg.wait_for_function("document.querySelector('.cw.full .cwin textarea').value.includes('pv4')", timeout=60000); pv = pg.input_value(ta); stop(pg); wait_text(pg, "voice sent to")
    check(f"{label}: 3 skipped preview pieces show as one … between the heard ones, and are asked once, never again", "pv0 … pv4" in pv and all(DS.PV.count(n) == 1 for n in (1, 2, 3)), (pv, DS.PV))
    heard = [p.get("text") for p in DS.VS[0]["parts"]]
    check(f"{label}: 3 the job has every file; the heard ones carry their live text, the skipped ones none (only those are transcribed after stop)", whole(DS.VS[0]) and heard[:5] == ["pv0", None, None, None, "pv4"] and "pv0 w1 w2 w3 pv4" in text(pg), (heard, text(pg)))
    # 4 a slow preview
    fresh(pg); DS.reset(pv_hold=True); rec(pg, 6); held = len(DS.HELD); asked = list(DS.PV)
    check(f"{label}: 4 one preview request is stuck: no second one is started behind it (one at a time)", held == 1 and asked == [0] and pg.evaluate("window.__TRMAX") == 1, (held, asked))
    t0 = time.time(); mic(pg); DS.wait(pg, lambda: len(DS.VS) >= 1, 20); took = time.time() - t0
    check(f"{label}: 4 stop -> the job is handed over at once although a preview is still stuck ({took:.1f} s)", len(DS.VS) == 1 and took < 3 and whole(DS.VS[0]) and len(DS.VS[0]["parts"]) >= 6, (len(DS.VS), took))
    wait_text(pg, "voice sent to"); before = text(pg); DS.pv_hold = False; DS.release()
    pg.evaluate("fetch('/api/sessions').then(r=>r.text()).then(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))))")   # the released answer is already in the page; a round trip + two frames lets whatever it would do happen before we assert it did nothing
    check(f"{label}: 4 the late preview answer changes nothing (not the status, not the box) and no further preview is asked after stop", text(pg) == before and "late" not in text(pg) and pg.input_value(ta) == "" and DS.PV == [0], (text(pg), DS.PV))
    # 5 the cap
    fresh(pg); DS.reset(); pg.evaluate("window.__MAXS=2"); b0 = done(pg); mic(pg); settle(pg, b0)
    check(f"{label}: 5 the length cap stops it by itself and still hands the whole recording over", not recording(pg) and len(DS.VS) == 1 and whole(DS.VS[0]) and len(DS.VS[0]["parts"]) >= 4 and "voice sent to" in text(pg), (len(DS.VS), text(pg)))
    check(f"{label}: 5 the real cap is under the speech service's 15 minutes", pg.evaluate("delete window.__MAXS,MAX_REC_S()") <= 890)
    # 6 review before send
    fresh(pg, review=True); DS.reset()
    if wide: pg.fill(ta, "typed before")
    rec(pg, 4); stop(pg); job = DS.VS[0]; v = pg.input_value(ta)
    check(f"{label}: 6 review before send: the same job as a review (no text handed over), nothing sent", len(DS.VS) == 1 and job["review"] is True and job["text"] == "" and whole(job) and not DS.SENT, (job.get("review"), job.get("text")))
    check(f"{label}: 6 ... the text of the whole recording lands in the box behind what was typed; 'press send'; the audio is dropped", v == ("typed before " if wide else "") + DS.said(job) and v.count("pv0") == 1 and "press send" in text(pg) and idb_empty(pg), (v, text(pg)))
    # 8 transcribed once (USER 12-24): live text present -> it is what gets sent, the chat never says "transcribing"; no live text -> one upload, transcribed once by the server
    for live in (True, False):
        fresh(pg); DS.reset(pv_skip=set() if live else set(range(500)), mode="transcribing"); rec(pg, 3)
        if live: pg.wait_for_function("document.querySelector('.cw.full .cwin textarea').value.includes('pv1')", timeout=60000)
        pg.evaluate("window.__seen='';new MutationObserver(()=>{const c=CH.get('alpha-dev-1');for(const p of c.pend||[])if(p.vclip)window.__seen+='|'+p.disp+' '+p.vstate}).observe(document.body,{childList:true,subtree:true})")
        mic(pg); DS.wait(pg, lambda: len(DS.VS) >= 1, 20); wait_text(pg, "voice queued"); seen = pg.evaluate("window.__seen"); job = DS.VS[0]; heard = [p.get("text") for p in job["parts"]]
        if live:
            check(f"{label}: 8 live text -> the job carries it (only the unheard tail has none), the bubble shows it at once, nothing says 'transcribing'", heard[:2] == ["pv0", "pv1"] and heard[-1] is None and "pv0 pv1" in seen and "transcribing" not in seen + text(pg) and len(DS.VS) == 1 and not DS.FINAL, (heard, seen, text(pg)))
        else:
            check(f"{label}: 8 no live text -> one upload of the whole recording with no text, transcribed after stop", not any(heard) and whole(job) and "transcribing" in seen and len(DS.VS) == 1 and not DS.FINAL, (heard, seen))
        DS.mode = "ok"; wait_text(pg, "voice sent to")
        check(f"{label}: 8 ... one text goes out ({'live' if live else 'server'})", len(DS.VS) == 1 and not DS.SENT and ("pv0 pv1" if live else "w0 w1") in text(pg), (len(DS.VS), text(pg)))
    # 7 an audio file
    fresh(pg); DS.reset(); b0 = done(pg)
    size = pg.evaluate("""(()=>{const sr=16000,n=sr*12,a=new Float32Array(n);for(let i=0;i<n;i++)a[i]=Math.sin(i/20)*.3;const f=new File([wavOf(a,sr)],'memo.wav',{type:'audio/wav'});liveFromFile('alpha-dev-1',f);return f.size})()""")
    settle(pg, b0); job = DS.VS[0]
    check(f"{label}: 7 a 12 s audio file goes up WHOLE as one job with one file, exactly as it is (no cutting in the browser), and is sent", len(DS.VS) == 1 and len(job["parts"]) == 1 and job["parts"][0]["mime"] == "audio/wav" and len(base64.b64decode(job["parts"][0]["data"])) == size and job["review"] is False and not DS.FINAL and not DS.PV and "voice sent to" in text(pg) and idb_empty(pg), (len(DS.VS), [len(p["data"]) for p in job["parts"]], size, text(pg)))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        def page(ctx): return DS.page(ctx, errs)
        b = p.chromium.launch(); run(page(b.new_context(viewport={"width": 1300, "height": 900})), "desktop", False); b.close()
        b = p.webkit.launch()
        for label, dev in (("iPhone 15 (WebKit)", "iPhone 15"), ("iPad Pro 11 (WebKit)", "iPad Pro 11")): run(page(b.new_context(**p.devices[dev])), label, True)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
