#!/usr/bin/env python3
"""Voice notes like WhatsApp (USER 12-06, iPhone): 'while speaking it can transcribe straight to the text box' and 'when I send a voice message I want it to show up in the chat history like
WhatsApp, with a little play button I can press to play the voice message, and below it the text transcription'. In real browsers (Chromium desktop, WebKit iPhone), fake microphone:
 1  review before send: the live text lands IN THE BOX while recording (after what was typed, marked as live); at stop it stays, still marked, until the FINAL text (whole recording) REPLACES it;
    the box is then normal, editable text; pressing send names the recording (voice: [clip]) so the chat can show it as a voice note
 2  ... a transcription that fails takes the live text out of the box again (it is never left there as if it were the message); what was typed stays
 3  stop = send (the default): the live text leaves the box at stop, the box is empty, the dashboard job carries what was typed
 4  the chat: a row with `voice` is a voice bubble (play button, duration, progress bar) with the transcript right below it; a row without audio renders as before
 5  play: the audio is fetched with the page's token, part after part, through one audio element whose duration is > 0; the button turns into pause, the bar moves, the time counts;
    pause and resume work; at the end the bubble is back at the start; a recording the dashboard no longer has says so in the bubble.
The dashboard is a stand-in (_voicepage.Dash) plus, here, a chat with a voice row and the /api/voice-note route."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, math, os, struct, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
from _voicepage import Dash, TA as ta, RES as res, fresh as _fresh, idb_empty, rec, stop, mic, done, settle
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
J = "application/json"
DS = Dash()
def fresh(pg, review=False): _fresh(pg, PORT, review)
def text(pg): return pg.inner_text(res)
def box(pg): return pg.input_value(ta)
def live_box(pg): return pg.evaluate("document.querySelector('.cw.full .cwin textarea').classList.contains('cwlive')")
def wav(seconds, hz=440, sr=8000):
    n = int(seconds * sr); pcm = b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * hz * i / sr))) for i in range(n))
    return b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, sr, sr * 2, 2, 16) + b"data" + struct.pack("<I", len(pcm)) + pcm
PARTS = [wav(0.9), wav(0.7, 660)]
VOICE = {"clip": "clipbubble0001", "dur": 1.6, "n": 2, "size": sum(map(len, PARTS)), "sizes": [len(x) for x in PARTS]}
ITEMS = [{"id": "m1", "ts": "2026-12-06T08:00:00.000Z", "role": "user", "text": "an old typed message without audio"},
         {"id": "m2", "ts": "2026-12-06T08:01:00.000Z", "role": "assistant", "text": "Understood."},
         {"id": "m3", "ts": "2026-12-06T08:02:00.000Z", "role": "peer", "who": "user", "human_cli": True, "human_sure": True, "text": "please check the build and tell me which pull request can be merged", "voice": VOICE},
         {"id": "m4", "ts": "2026-12-06T08:03:00.000Z", "role": "user", "text": "this recording is gone", "voice": {"clip": "clipgone000001", "dur": 3, "n": 1, "size": 2048, "sizes": [2048]}}]
NOTE = []
def chat(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type=J, body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1,
              "rev": "r1", "token": "t1", "items": ITEMS, "more": False, "capped": False, "limit": 150, "live_now": None}))
def note(r):
    q = dict(x.split("=") for x in r.request.url.split("?")[1].split("&")); NOTE.append((q["clip"], int(q["part"]), bool(r.request.headers.get("x-dash"))))
    if q["clip"] != VOICE["clip"] or int(q["part"]) >= len(PARTS):
        return r.fulfill(status=404, content_type=J, body=json.dumps({"ok": False, "error": "no such voice note"}))
    r.fulfill(status=200, content_type="audio/wav", body=PARTS[int(q["part"])])
VN = "(k=>window.__VN[k])"
def vn(pg, k): return pg.evaluate(VN, k)
B3, B4 = '.cw.full .cwlog .m[data-i="m3"]', '.cw.full .cwlog .m[data-i="m4"]'

# A wait that times out says which one it was and what the page held, as the LAST lines of the output: run_sharded.py keeps only the tail. Flags, counts and class names, never page text.
STUCK, CONSOLE = [], []
PAGE_STATE = """b3=>{const q=s=>document.querySelector(s),V=window.__VN||{},a=V.a,M=typeof MIC!=='undefined'?MIC:{},r=q('.cw.full .cwres');
  return {ready:!!window.__dkReady,rows:document.querySelectorAll('#tb tr.row').length,playing:V.playing,pos:V.pos,ended:V.ended,played:V.played,
    audio:a?{paused:a.paused,ready:a.readyState,net:a.networkState,t:a.currentTime,dur:a.duration,err:a.error&&a.error.code}:null,
    mic:{busy:!!M.busy,live:!!M.live,rec:!!M.rec,parts:M.live&&M.live.parts?M.live.parts.length:null},done:r&&r.dataset.done,
    box:q('.cw.full .cwin textarea')?.className,micbtn:q('.cw.full .cwmic')?.className,vn:q(b3+' .vn')?.className,visible:document.visibilityState}}"""
def labelled(pg):
    pg.on("console", lambda m: CONSOLE.append(m.text[:160]) if m.type == "error" else None)
    for kind in ("wait_for_function", "wait_for_selector"):
        setattr(pg, kind, named_wait(pg, kind, getattr(pg, kind)))
    return pg
def named_wait(pg, kind, real):
    def wait(what, *a, **k):
        at = sys._getframe(1); where = f"{os.path.basename(at.f_code.co_filename)}:{at.f_lineno}"
        try: return real(what, *a, **k)
        except Exception:
            try: state = json.dumps(pg.evaluate(PAGE_STATE, B3), separators=(",", ":"))
            except Exception as e: state = f"unreadable ({type(e).__name__})"   # a page that cannot answer is itself the finding
            STUCK[:] = [f"WAIT TIMED OUT: {where} {kind} {' '.join(str(what).split())[:160]}", f"PAGE STATE: {state} note_fetches={len(NOTE)} sent={len(DS.SENT)}"]
            raise
    return wait
def stuck_last(kind, value, tb):
    sys.__excepthook__(kind, value, tb)
    if STUCK: print(*STUCK, f"CONSOLE ERRORS: {CONSOLE[-3:]} PAGE ERRORS: {[e[:160] for e in errs[-3:]]}", sep="\n", file=sys.stderr, flush=True)
sys.excepthook = stuck_last
errs = []

def run(pg, label):
    pg.route("**/api/chat*", chat); pg.route("**/api/voice-note*", note)
    # ---- 1 review before send: live text in the box, the final text replaces it
    fresh(pg, review=True); wide = pg.evaluate("innerWidth") > 760; DS.reset()
    T = "typed first" if wide else ""
    if wide: pg.fill(ta, T)
    rec(pg, 3); pg.wait_for_function("document.querySelector('.cw.full .cwin textarea').value.includes('pv2')", timeout=60000)
    b = box(pg)
    check(f"{label}: 1 while recording the live text is IN THE BOX, after what was typed, marked as live (italic, dimmed)", b.startswith((T + " pv0 pv1 pv2").strip()) and live_box(pg) and "recording" in text(pg)
          and pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwin textarea')).fontStyle") == "italic", (b, text(pg)))
    DS.mode = "transcribing"; mic(pg); pg.wait_for_function("document.querySelector('.cw.full .cwres').textContent.includes('putting the live text in the box')", timeout=60000)
    check(f"{label}: 1 at stop the live text stays in the box, still marked, while the job runs; it cannot be sent", "pv0" in box(pg) and live_box(pg) and (pg.evaluate("sendChat('alpha-dev-1')") or True) and not DS.SENT, (box(pg), DS.SENT))
    b0 = done(pg); DS.mode = "ok"; settle(pg, b0); job = DS.VS[0]; final = DS.said(job)
    check(f"{label}: 1 the job's text (the live text + the rest) REPLACES the dimmed live text, once, what was typed is in front, the box is normal text again", box(pg) == (T + " " + final).strip() and box(pg).count("pv0") == 1
          and not live_box(pg) and pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwin textarea')).fontStyle") == "normal" and job["review"] is True and "check it, then press send" in text(pg), (box(pg), final, text(pg)))
    pg.focus(ta); pg.keyboard.press("End"); pg.keyboard.type(" EDITED"); pg.evaluate("document.activeElement&&document.activeElement.blur()")
    check(f"{label}: 1 the final text can be edited", box(pg).endswith(final + " EDITED"), box(pg))
    pg.evaluate("sendChat('alpha-dev-1')"); DS.wait(pg, lambda: DS.SENT)
    s = DS.SENT[0] if DS.SENT else {}
    check(f"{label}: 1 send: the message names its recording (voice: [clip]) so the chat shows it as a voice note; sent once, the kept audio is dropped", len(DS.SENT) == 1 and s.get("voice") == [job["clip"]] and s.get("text") == (T + " " + final).strip() + " EDITED" and idb_empty(pg), s)
    pg.fill(ta, "typed only"); pg.evaluate("sendChat('alpha-dev-1')"); DS.wait(pg, lambda: len(DS.SENT) == 2)
    check(f"{label}: 1 the next, typed message names no recording", len(DS.SENT) == 2 and "voice" not in DS.SENT[1], DS.SENT[1:])
    # ---- 2 a failed transcription: the live text leaves the box
    fresh(pg, review=True); DS.reset(mode="failed")
    if wide: pg.fill(ta, T)
    rec(pg, 2); pg.wait_for_function("document.querySelector('.cw.full .cwin textarea').value.includes('pv1')", timeout=60000); stop(pg)
    check(f"{label}: 2 the transcription failed: the live text is OUT of the box (never left as if it were the message), what was typed stays, the audio is kept with retry", box(pg) == T and not live_box(pg) and "NOT transcribed" in text(pg)
          and pg.locator(".cw.full .cwres .cwretry").count() == 1, (box(pg), text(pg)))
    # ---- 3 stop = send
    fresh(pg); DS.reset()
    if wide: pg.fill(ta, T)
    rec(pg, 2); pg.wait_for_function("document.querySelector('.cw.full .cwin textarea').value.includes('pv1')", timeout=60000)
    check(f"{label}: 3 stop = send: live text in the box while recording", box(pg).startswith((T + " pv0 pv1").strip()) and live_box(pg), box(pg))
    stop(pg); job = DS.VS[0]
    check(f"{label}: 3 ... at stop the box is empty and normal, the job carries what was typed and no live word, nothing is sent by the page", box(pg) == "" and not live_box(pg) and job["text"] == T and job["review"] is False and not DS.SENT and "voice sent to" in text(pg), (box(pg), job["text"], text(pg)))
    # ---- 4 the bubble
    pg.wait_for_selector(B3 + " .vn", timeout=30000)
    lay = pg.evaluate("""s=>{const m=document.querySelector(s),v=m.querySelector('.vn'),t=m.querySelector('.vntx'),b=v.querySelector('.vnb'),r=x=>x.getBoundingClientRect();
      return {btn:b.textContent,aria:b.getAttribute('aria-label'),bw:r(b).width,bh:r(b).height,bar:!!v.querySelector('.vnbar i'),time:v.querySelector('.vnt').textContent,tx:t.textContent,below:r(t).top>=r(v).bottom-1,
              inrow:r(v).left>=r(m).left&&r(v).right<=r(m).right+1&&r(t).right<=r(m).right+1,vw:r(v).width,title:v.title}}""", B3)
    check(f"{label}: 4 a voice row is a bubble: play button (a real tap target), progress bar, duration", lay["btn"] == "▶" and lay["aria"] == "play voice note" and lay["bw"] >= 30 and lay["bh"] >= 30 and lay["bar"] and lay["time"] == "0:02" and "KB" in lay["title"], lay)
    check(f"{label}: 4 the transcript is right below the player, in the same bubble, nothing sticks out", lay["tx"] == ITEMS[2]["text"] and lay["below"] and lay["inrow"] and lay["vw"] >= 150, lay)
    check(f"{label}: 4 a message without audio renders as before (no player), the agent's reply too", pg.locator('.cw.full .cwlog .m[data-i="m1"] .vn').count() == 0 and pg.locator('.cw.full .cwlog .m[data-i="m2"] .vn').count() == 0
          and "an old typed message without audio" in pg.inner_text('.cw.full .cwlog .m[data-i="m1"]'), "")
    # ---- 5 play
    NOTE.clear(); pg.click(B3 + " .vnb"); pg.wait_for_function("window.__VN.playing&&window.__VN.pos>0.15", timeout=30000)
    if os.environ.get("VB_SHOT"): pg.screenshot(path=os.path.join(os.environ["VB_SHOT"], label.split()[0] + ".png"))
    st = pg.evaluate("""s=>{const v=document.querySelector(s+' .vn'),a=window.__VN.a;return {btn:v.querySelector('.vnb').textContent,aria:v.querySelector('.vnb').getAttribute('aria-label'),w:parseFloat(v.querySelector('.vnbar i').style.width)||0,
      time:v.querySelector('.vnt').textContent,dur:a.duration,paused:a.paused,blob:a.src.startsWith('blob:')}}""", B3)
    check(f"{label}: 5 tap play: it PLAYS (audio element duration {st['dur']} > 0, not paused), the button is pause, the bar moves, the time counts", st["dur"] and st["dur"] > 0 and not st["paused"] and st["btn"] == "❚❚" and st["aria"] == "pause voice note"
          and 0 < st["w"] <= 100 and " / 0:02" in st["time"] and st["blob"], st)
    check(f"{label}: 5 the audio came through the dashboard with the page's token", NOTE and NOTE[0] == (VOICE["clip"], 0, True), NOTE)
    pg.click(B3 + " .vnb"); pg.wait_for_function("!window.__VN.playing", timeout=10000); p1 = vn(pg, "pos"); pg.wait_for_timeout(400)
    check(f"{label}: 5 tap again: paused where it was (the button is play again)", pg.evaluate("window.__VN.a.paused") and abs(vn(pg, "pos") - p1) < 0.05 and pg.inner_text(B3 + " .vnb") == "▶", (p1, vn(pg, "pos")))
    pg.click(B3 + " .vnb"); pg.wait_for_function("(window.__VN.ended||0)>=1", timeout=30000)
    end = pg.evaluate("s=>{const v=document.querySelector(s+' .vn');return {btn:v.querySelector('.vnb').textContent,w:parseFloat(v.querySelector('.vnbar i').style.width)||0,time:v.querySelector('.vnt').textContent}}", B3)
    check(f"{label}: 5 resume: it plays on to the end through BOTH files of the recording, in order, each fetched once", vn(pg, "played") == 2 and [x[:2] for x in NOTE] == [(VOICE["clip"], 0), (VOICE["clip"], 1)] and all(x[2] for x in NOTE), (vn(pg, "played"), NOTE))
    check(f"{label}: 5 at the end the bubble is back at the start (play button, empty bar, the duration)", end == {"btn": "▶", "w": 0, "time": "0:02"}, end)
    NOTE.clear(); pg.click(B3 + " .vnb"); pg.wait_for_function("(window.__VN.ended||0)>=2", timeout=30000)
    check(f"{label}: 5 play it again: no new download (the files are kept for this page)", NOTE == [] and vn(pg, "played") == 4, (NOTE, vn(pg, "played")))
    pg.click(B4 + " .vnb"); pg.wait_for_function("s=>document.querySelector(s+' .vn').classList.contains('err')", arg=B4, timeout=15000)
    check(f"{label}: 5 a recording the dashboard no longer has: the bubble says so, the transcript is still there", "no longer stored" in pg.inner_text(B4 + " .vnt") and "this recording is gone" in pg.inner_text(B4 + " .vntx") and pg.inner_text(B3 + " .vnt") == "0:02", pg.inner_text(B4))

try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        def page(ctx): return labelled(DS.page(ctx, errs))
        b = p.chromium.launch(); run(page(b.new_context(viewport={"width": 1300, "height": 900})), "desktop (Chromium)"); b.close()
        b = p.webkit.launch(); run(page(b.new_context(**p.devices["iPhone 15"])), "iPhone 15 (WebKit)")
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
print("FAILED" if _check.bad else "all ok"); sys.exit(1 if _check.bad else 0)
