#!/usr/bin/env python3
"""Voice notes must never be lost (USER 12-05), in the page, with ONE speech API (the final text always comes from the WHOLE recording, the dashboard asks the shared speech service once).
Every file of a recording is written to IndexedDB the moment it exists and stays until its text has gone out; any failure shows the recording again with play / retry / send as audio / discard,
also after a reload or a closed tab.
 A  a LONG recording (30+ files): all of it is in IndexedDB while it is made; the live text shows in the message box one request at a time and is gone from it at stop; at stop ONE job carries every file once,
    in recorded order, plus what was typed; no final text is asked from the page; the kept audio is dropped once the dashboard reports the message delivered
 B  FORCED 504 (the speech service stays too slow: the dashboard's job fails): nothing is sent, what was typed is back in the box, the recording is kept with all four choices; the tab is RELOADED: the kept
    note is offered again; play works; retry transcribes the WHOLE recording again as a review job (a new job id, never an automatic send after a reload) and the text lands in the box; the audio is dropped
 B2 a PARTIAL transcript (only the first part could be done) is shown as a failure with the text so far, never sent, the recording kept
 C  send as audio: the kept files become ONE WAV, uploaded in slices to /api/voice-audio, and the agent gets a normal message with the file's path; an upload failure keeps the recording; discard asks twice
 D  the hand-over itself fails (the dash is unreachable): kept, same choices; after a reload it is offered with a warning (the dash no longer knows it); a job the dash is still working on is not offered;
    one the dash delivered is cleaned up silently, never offered again (no double send)
 E  two recorders that finish in the wrong order (a stop right after a cut) still give the files in the order they were recorded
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
from _voicepage import Dash, TA as ta, RES as res, mic, opened, fresh as _fresh, idb, idb_empty, done, settle, rec, stop, btns, nums, whole
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
DS = Dash()
def fresh(pg, review=False): _fresh(pg, PORT, review)
def reload(pg): DS.release(); pg.reload(); opened(pg)
def text(pg): return pg.inner_text(res)
def wait_text(pg, *words): pg.wait_for_function("ws=>ws.every(w=>document.querySelector('.cw.full .cwres').textContent.includes(w))", arg=list(words), timeout=60000)

def opensheet(pg, wait=True):
    """A phone shows a kept/failed voice note as ONE red line; tapping it opens the retry / play / send as audio / discard sheet (the desktop shows the buttons all along). The tap's effect is the `open` class."""
    if wait: pg.wait_for_selector(".cw.full .cwres .cwretry", state="attached", timeout=20000)
    pg.evaluate("(()=>{const r=document.querySelector('.cw.full .cwres');if(r&&r.querySelector('button'))r.classList.add('open');r.classList.add('vnopen')})();0")
def run(pg, label):
    # on a phone the mic gives way to send as soon as the box holds text, so there a recording starts from an empty box
    fresh(pg); wide = pg.evaluate("innerWidth") > 760
    def typed(t):
        if wide: pg.fill(ta, t)
        return t if wide else ""
    def join(*xs): return " ".join(x for x in xs if x)
    # ---- A: a long recording
    fresh(pg); DS.reset()
    T = typed("typed first"); rec(pg, 31)
    pg.wait_for_function("document.querySelector('.cw.full .cwin textarea').value.includes('pv')", timeout=60000)
    mid = idb(pg); box = pg.input_value(ta)
    check(f"{label}: A while recording every file is already in IndexedDB (one clip, {mid['parts']} files)", mid["clips"] == 1 and mid["parts"][0] >= 30 and mid["rows"] >= 31, mid)
    check(f"{label}: A live text shows in the message box while still recording, after what was typed, marked as live", box.startswith(join(T, "pv0")) and "live text" in text(pg) and "recording" in text(pg)
          and pg.evaluate("document.querySelector('.cw.full .cwin textarea').classList.contains('cwlive')"), (box, text(pg)))
    stop(pg); wait_text(pg, "voice sent to")
    job = DS.VS[0] if DS.VS else {"parts": []}
    check(f"{label}: A stop = ONE job with EVERY file of the recording once, in recorded order ({len(job['parts'])} files), plus what was typed; not a review", len(DS.VS) == 1 and whole(job) and nums(job)[0] == 0 and len(job["parts"]) >= 31 and job["text"] == T and job["review"] is False and job["name"] == "alpha-dev-1" and len(job["clip"]) >= 8, (len(DS.VS), nums(job), job.get("text")))
    check(f"{label}: A the page asks for NO final text itself and sends nothing itself (the dashboard does both); the box is empty", not DS.FINAL and not DS.SENT and pg.input_value(ta) == "", (len(DS.FINAL), DS.SENT, pg.input_value(ta)))
    check(f"{label}: A previews went one request at a time, each file at most once, in order", pg.evaluate("window.__TRMAX") == 1 and len(set(DS.PV)) == len(DS.PV) and DS.PV == sorted(DS.PV) and len(DS.PV) >= 5, (pg.evaluate("window.__TRMAX"), DS.PV))
    check(f"{label}: A the status line shows the text that really went out (the live text, the rest transcribed)", join(T, DS.said(job))[:40] in text(pg) and "pv0 pv1" in text(pg), text(pg))
    check(f"{label}: A once the dashboard reports it delivered the kept audio is dropped", idb_empty(pg), idb(pg))

    # ---- B: forced 504 (the job fails), then a reload
    fresh(pg); DS.reset(mode="failed", error="the transcriber is too slow right now (no answer in 30 s)")
    T = typed("my words"); rec(pg, 5); stop(pg)
    t = text(pg); k = idb(pg)
    check(f"{label}: B forced 504: NOTHING is sent, the error says why, what was typed is back in the box", not DS.SENT and "voice NOT sent" in t and "too slow" in t and "audio is kept" in t and pg.input_value(ta) == T, (t, pg.input_value(ta)))
    check(f"{label}: B the recording is shown with retry / play / send as audio / discard", btns(pg) == [1, 1, 1, 1], btns(pg))
    check(f"{label}: B the whole recording is still in IndexedDB", k["clips"] == 1 and k["rows"] == 1 + k["parts"][0] and k["parts"][0] >= 5, k)
    nparts = k["parts"][0]; clip0 = DS.VS[0]["clip"]
    reload(pg)   # the tab was closed / the phone reloaded the page
    opensheet(pg); pg.wait_for_selector(".cw.full .cwres .cwretry", timeout=20000); t = text(pg)
    check(f"{label}: B after a RELOAD the kept voice note is offered again, same four choices", "was not sent" in t and "recording is kept" in t and btns(pg) == [1, 1, 1, 1] and idb(pg)["clips"] == 1, (t, btns(pg)))
    ov = pg.evaluate("document.documentElement.scrollWidth-document.documentElement.clientWidth")
    check(f"{label}: B the kept row causes no horizontal page scroll", ov <= 0, ov)
    opensheet(pg, False); pg.click(".cw.full .cwvplay"); playing = pg.inner_text(".cw.full .cwvplay"); pg.wait_for_timeout(200); opensheet(pg, False); pg.click(".cw.full .cwvplay") if "stop" in pg.inner_text(".cw.full .cwvplay") else None
    check(f"{label}: B play starts the recording (and can be stopped)", "stop" in playing and "play" in pg.inner_text(".cw.full .cwvplay"), playing)
    DS.VS.clear(); DS.mode = "ok"; b0 = done(pg); opensheet(pg); pg.click(".cw.full .cwretry"); settle(pg, b0)
    v = pg.input_value(ta); t = text(pg); job = DS.VS[0] if DS.VS else {"parts": []}
    check(f"{label}: B retry = the WHOLE kept recording again as a review job under a new job id (the old one may still be a send on the dash)", len(DS.VS) == 1 and job.get("review") is True and len(job["parts"]) == nparts and whole(job) and job["clip"] != clip0 and job["text"] == "", (len(DS.VS), job.get("review"), nums(job)))
    check(f"{label}: B the whole text is in the box, in order, with what was typed before it, for a check (no automatic send after a reload)", v == join(T, " ".join(f"w{i}" for i in nums(job))) and "press send" in t and not DS.SENT, (v, t, len(DS.SENT)))
    check(f"{label}: B the kept audio is dropped now that the text exists", idb_empty(pg), idb(pg))

    # ---- B2: a partial transcript
    fresh(pg); DS.reset(mode="partial"); rec(pg, 3); stop(pg); t = text(pg)
    check(f"{label}: B2 a partial transcript is a failure: nothing sent, the text so far is shown, the recording is kept with all choices", not DS.SENT and "only the first 14 s" in t and "so far" in t and "w0 w1" in t and btns(pg) == [1, 1, 1, 1] and idb(pg)["clips"] == 1 and pg.input_value(ta) == "", (t, btns(pg)))
    DS.mode = "ok"; b0 = done(pg); opensheet(pg); pg.click(".cw.full .cwretry"); wait_text(pg, "voice sent to")
    check(f"{label}: B2 retry in the same page = the same job id with retry:true, and then it is delivered and dropped", len(DS.VS) == 2 and DS.VS[1]["clip"] == DS.VS[0]["clip"] and DS.VS[1].get("retry") is True and idb_empty(pg), [(v["clip"], v.get("retry")) for v in DS.VS])

    # ---- C: send as audio
    fresh(pg); DS.reset(mode="failed"); T = typed("see the audio"); rec(pg, 3); stop(pg)
    DS.aud = 500; opensheet(pg, False); pg.click(".cw.full .cwvaud"); wait_text(pg, "NOT sent as audio")
    check(f"{label}: C an upload failure keeps the recording and says so", "still kept" in text(pg) and "disk full" in text(pg) and idb(pg)["clips"] == 1 and not DS.SENT and btns(pg)[1:] == [1, 1, 1], (text(pg), btns(pg)))
    DS.aud = 200; DS.AUD.clear(); opensheet(pg, False); pg.click(".cw.full .cwvaud"); DS.wait(pg, lambda: len(DS.SENT) >= 1); pg.wait_for_function("(t=>t.includes('sent as an audio file')||t.includes('✓ sent'))(document.querySelector('.cw.full .cwres').textContent)", timeout=60000)   # the normal delivery status ('✓ sent') may already have replaced the line
    raw = b"".join(base64.b64decode(a["data"]) for a in DS.AUD); txt = DS.SENT[0].get("text", "") if DS.SENT else ""
    check(f"{label}: C the kept files went up as ONE WAV (16 kHz mono) in ordered slices, the last one marked", raw[:4] == b"RIFF" and raw[8:12] == b"WAVE" and int.from_bytes(raw[24:28], "little") == 16000 and len(raw) > 44 + 2 * 800 * 3
          and [a["seq"] for a in DS.AUD] == list(range(len(DS.AUD))) and DS.AUD[-1]["last"] and all(a["name"] == "alpha-dev-1" and a["clip"] == DS.AUD[0]["clip"] for a in DS.AUD), (len(raw), [(a["seq"], a.get("last")) for a in DS.AUD]))
    check(f"{label}: C the agent gets ONE message: what was typed plus the audio file's path", len(DS.SENT) == 1 and txt.startswith(T) and "[voice note, audio only (not transcribed): /home/x/.cct/dash-uploads/voice-test.wav]" in txt, txt)
    check(f"{label}: C afterwards nothing is kept and the choices are gone", idb_empty(pg) and btns(pg) == [0, 0, 0, 0], (idb(pg), btns(pg)))
    fresh(pg); DS.reset(mode="failed"); rec(pg, 2); stop(pg)
    opensheet(pg, False); pg.click(".cw.full .cwvdel"); first = (pg.inner_text(".cw.full .cwvdel"), idb(pg)["clips"]); opensheet(pg, False); pg.click(".cw.full .cwvdel"); pg.wait_for_timeout(200)
    check(f"{label}: C discard asks once more, then removes the recording for good", "really" in first[0] and first[1] == 1 and "discarded" in text(pg) and idb_empty(pg) and not DS.SENT, (first, text(pg)))

    # ---- D: the hand-over itself fails
    fresh(pg); DS.reset(vs=500)
    T = typed("typed too"); rec(pg, 3); stop(pg); k = idb(pg)
    check(f"{label}: D the dash refuses the hand-over (8 tries, one job id): not sent, what was typed is back in the box, the recording is kept with all four choices", len(DS.VS) == 8 and len({v["clip"] for v in DS.VS}) == 1 and "voice NOT sent" in text(pg) and "audio is kept" in text(pg) and pg.input_value(ta) == T and btns(pg) == [1, 1, 1, 1] and k["clips"] == 1 and k["handed"] == [True], (len(DS.VS), text(pg), btns(pg), k))
    nparts = k["parts"][0]
    DS.mode = "unknown"; DS.vs = 202; reload(pg); opensheet(pg); pg.wait_for_selector(".cw.full .cwres .cwretry", timeout=20000); t = text(pg)
    check(f"{label}: D after a reload it is offered again, with the warning that the dashboard no longer knows it", "was not sent" in t and "check the chat" in t and btns(pg) == [1, 1, 1, 1], t)
    DS.VS.clear(); DS.mode = "ok"; b0 = done(pg); opensheet(pg); pg.click(".cw.full .cwretry"); settle(pg, b0); v = pg.input_value(ta)
    check(f"{label}: D retry transcribes the whole note as a review job and leaves it in the box with what was typed, unsent", len(DS.VS) == 1 and DS.VS[0]["review"] is True and len(DS.VS[0]["parts"]) == nparts and v.startswith(join(T, DS.said(DS.VS[0])[:2])) and v.count("typed too") == (1 if wide else 0) and "press send" in text(pg) and not DS.SENT, (v, len(DS.VS)))
    check(f"{label}: D ... and the kept audio is dropped", idb_empty(pg), idb(pg))
    fresh(pg); DS.reset(mode="transcribing"); rec(pg, 3); mic(pg); wait_text(pg, "queued")
    check(f"{label}: D an accepted job is still kept here while the dashboard works on it", idb(pg)["clips"] == 1 and idb(pg)["handed"] == [True], idb(pg))
    reload(pg); pg.wait_for_timeout(1200)
    check(f"{label}: D reload while the dashboard is still transcribing: not offered (no second send), still kept", btns(pg) == [0, 0, 0, 0] and idb(pg)["clips"] == 1, (btns(pg), idb(pg)))
    DS.mode = "ok"; reload(pg)
    check(f"{label}: D once the dashboard reports it delivered, the kept copy is removed silently and never offered", idb_empty(pg) and btns(pg) == [0, 0, 0, 0] and not DS.SENT, (idb(pg), btns(pg)))
    fresh(pg); DS.reset(mode="undelivered"); rec(pg, 2); stop(pg)
    said = DS.said(DS.VS[0])
    check(f"{label}: D transcribed but the delivery failed: said so, the text is in the box (no retry next to it), nothing sent by the page", "NOT delivered" in text(pg) and "the agent is gone" in text(pg) and pg.input_value(ta) == said and btns(pg) == [0, 0, 0, 0] and idb_empty(pg) and not DS.SENT, (text(pg), pg.input_value(ta), said, btns(pg)))
    # the page said "failed" (the POST's answer never came back) but the dashboard took the job: a long one (the transcriber needs a while), then the text shows
    for review in (False, True):
        fresh(pg, review=review); DS.reset(vs_lost=True, mode="transcribing"); rec(pg, 2); b0 = done(pg); mic(pg); settle(pg, b0)
        check(f"{label}: D late success (review={review}): first 'NOT', with retry", "NOT" in text(pg) and btns(pg) == [1, 1, 1, 1], (text(pg), btns(pg)))
        pg.wait_for_timeout(600); DS.mode = "ok"; said = DS.said(DS.VS[0])
        if review:
            pg.wait_for_function("document.querySelector('.cw.full .cwres').textContent.includes('press send')", timeout=30000)
            check(f"{label}: D ... then the text lands in the box, once", pg.input_value(ta) == said and btns(pg) == [0, 0, 0, 0] and idb_empty(pg) and not DS.SENT, (pg.input_value(ta), said))
        else:
            wait_text(pg, "voice sent to")
            check(f"{label}: D ... then it shows as sent with the text; nothing to retry, nothing sent twice", said[:40] in text(pg) and pg.input_value(ta) == "" and btns(pg) == [0, 0, 0, 0] and idb_empty(pg) and not DS.SENT, (text(pg), pg.input_value(ta)))
    # ---- E: two recorders finish in the WRONG order (a stop right after a cut): the files are still queued in the order they were recorded
    r = pg.evaluate("""(async()=>{const c=CH.get('alpha-dev-1'),L=liveNew(c,'alpha-dev-1');L.fin=true;L.stream={getTracks:()=>[]};const a=liveSeg(L),b=liveSeg(L);
      b.stop();await sleep(60);const mid=L.parts.length;a.stop();await sleep(60);const sizes=L.parts.map(p=>p.blob.size);await vforget(L);return {mid,sizes}})()""")
    check(f"{label}: E the later recorder finishing first is held back until the earlier file is in: recorded order kept", r["mid"] == 0 and len(r["sizes"]) == 2 and r["sizes"][0] < r["sizes"][1], r)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        def page(ctx): return DS.page(ctx, errs)
        b = p.chromium.launch(); run(page(b.new_context(viewport={"width": 1300, "height": 900})), "desktop"); b.close()
        b = p.webkit.launch(); run(page(b.new_context(**p.devices["iPhone 15"])), "iPhone 15 (WebKit)")
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
