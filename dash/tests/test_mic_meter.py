#!/usr/bin/env python3
"""LIVE MIC METER while voice-recording (USER 12-16, iPhone): bars that follow the REAL input (an AnalyserNode on the SAME stream the recorder uses: exactly one getUserMedia per recording), the input device's
name (never blank: 'Microphone' when the browser gives nothing), and a 'no signal' line (text + colour, a polite live region) when the level stays flat for 2 s, clearing as soon as sound returns. The AudioContext is
closed when the recording stops. prefers-reduced-motion: one level bar instead of the moving bars.
 A. Chromium with its REAL fake microphone (--use-fake-device-for-media-stream): the bars move, the device name shows, one getUserMedia, every AudioContext closed after stop.
 B. A stand-in stream whose level the test controls (an oscillator behind a gain): silent -> 'no signal' after ~2 s (not before), sound -> it clears; the name falls back to 'Microphone' / to enumerateDevices.
 C. prefers-reduced-motion: the level bar moves, the bars are hidden.   D. The same on WebKit (iPhone 15 profile) when this Playwright install has it (webkitAudioContext path).
 MIC_SHOT_DIR=<dir> also writes screenshots. /api/* mocked like test_mic_once."""
from _port import free_port
from _pageerr import page_errors
from _tap import tap as tap_btn
import _bootstrap  # noqa: F401  (isolates the host profile/DB before the app is imported)
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0
SHOTS = os.environ.get("MIC_SHOT_DIR")
J = "application/json"
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else extra)
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type=J, body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))
def tr_route(r): r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, "text": "hello", "ms": 100}))
def ok_route(r): r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, "enabled": True, "label": "sent"}))
# every AudioContext the page makes is recorded (the test's own stand-in source excluded) so 'closed when recording stops' is checked on the real objects
TRACK = """(()=>{window.__ACS=[];window.__GUM=0;const AC0=window.AudioContext||window.webkitAudioContext;
  if(AC0){class AC extends AC0{constructor(...a){super(...a);if(!window.__MAKING)window.__ACS.push(this)}}window.AudioContext=AC;window.webkitAudioContext=AC}
  const md=navigator.mediaDevices;if(md&&md.getUserMedia){const g0=md.getUserMedia.bind(md);md.getUserMedia=(...a)=>{window.__GUM++;return g0(...a)}}})()"""
# a microphone whose loudness the test sets (window.__G.gain.value): a real MediaStream from an oscillator, so the page's AnalyserNode really measures it
STUB = """(()=>{window.__GAIN=0;window.__LABEL='';window.__DEVS=[];
  class FMR{constructor(s,o){this.state='inactive';this.mimeType='audio/webm'}static isTypeSupported(){return true}start(){this.state='recording'}
    stop(){if(this.state!=='recording')return;this.state='inactive';const b=new Blob([new Uint8Array(3000).fill(1)],{type:this.mimeType});setTimeout(()=>{this.ondataavailable&&this.ondataavailable({data:b});this.onstop&&this.onstop()},20)}}
  window.MediaRecorder=FMR;
  const md={enumerateDevices:async()=>window.__DEVS,getUserMedia:async()=>{window.__GUM++;window.__MAKING=1;const AC=window.AudioContext||window.webkitAudioContext,ac=new AC();window.__MAKING=0;
    const o=ac.createOscillator(),g=ac.createGain(),d=ac.createMediaStreamDestination();g.gain.value=window.__GAIN;o.frequency.value=220;o.connect(g);g.connect(d);o.start();window.__G=g;try{await ac.resume()}catch(e){}
    const t=d.stream.getAudioTracks()[0];Object.defineProperty(t,'label',{value:window.__LABEL});t.getSettings=()=>({deviceId:'dev1'});return d.stream}};
  try{Object.defineProperty(navigator,'mediaDevices',{value:md,configurable:true})}catch(e){}})()"""
# the page's own clock for 'the meter appeared' and 'no signal appeared': the 2 s rule is checked there, not with a test-side sleep
TIMES = """(()=>{window.__T={};const f=()=>{const m=document.querySelector('.cw.full .cwmeter'),n=document.querySelector('.cw.full .cwmnone');
  if(m&&window.__T.meter===undefined)window.__T.meter=performance.now();if(n&&n.textContent&&window.__T.sig===undefined)window.__T.sig=performance.now()};
  new MutationObserver(f).observe(document,{subtree:true,childList:true,characterData:true,attributes:true});f()})()"""
tap = lambda pg: (pg.evaluate("document.activeElement&&document.activeElement.blur()"), tap_btn(pg, ".cw.full .cwmic"))
bars = lambda pg: pg.evaluate("[...document.querySelectorAll('.cw.full .cwmbars i')].map(i=>parseFloat(i.style.height)||0)")
lvl = lambda pg: pg.evaluate("parseFloat(document.querySelector('.cw.full .cwmlvl i').style.width)||0")
txt = lambda pg, sel: pg.evaluate(f"(document.querySelector('.cw.full {sel}')||{{}}).textContent||''")
nometer = lambda pg: pg.evaluate("!document.querySelector('.cw.full .cwmeter')")
def open_chat(pg):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000)
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwmic", state="attached", timeout=15000); pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_selector(".cw.full .cwmic", state="visible", timeout=15000)
def stop(pg):
    done = pg.evaluate("+document.querySelector('.cw.full .cwres').dataset.done||0"); tap(pg)
    pg.wait_for_function(f"(+document.querySelector('.cw.full .cwres').dataset.done||0)>{done}", timeout=60000)
def all_closed(pg):
    pg.wait_for_function("window.__ACS.length>0&&window.__ACS.every(a=>a.state==='closed')", timeout=10000)
    return pg.evaluate("window.__ACS.map(a=>a.state)")
def newpage(ctx, init, errs):
    for s in init: ctx.add_init_script(s)
    pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.route("**/api/send", ok_route); pg.route("**/api/transcribe", tr_route); pg.route("**/api/chat*", chat_route); pg.route("**/api/voice", ok_route); return pg
def shot(pg, name):
    if SHOTS: os.makedirs(SHOTS, exist_ok=True); pg.screenshot(path=f"{SHOTS}/{name}.png")

def part_a(p, errs):   # real fake microphone
    b = p.chromium.launch(args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream", "--autoplay-policy=no-user-gesture-required"])
    pg = newpage(b.new_context(viewport={"width": 1100, "height": 700}, permissions=["microphone"]), [TRACK], errs); open_chat(pg)
    check("A: no meter before recording", nometer(pg))
    tap(pg); pg.wait_for_selector(".cw.full .cwmeter", timeout=15000); seen = set(); t0 = time.time()
    while time.time() - t0 < 45:   # wait on the condition (a loaded box samples slower), not on a fixed 4 s window
        seen.add(tuple(bars(pg))); pg.wait_for_timeout(120)
        if len(seen) >= 8 and max(h for s in seen for h in s) >= 8: break
    heights = {h for s in seen for h in s}
    check("A: the bars move with the live input (many distinct heights while recording)", len(seen) >= 8 and max(heights) >= 8, (len(seen), sorted(heights)[-3:]))
    check("A: one getUserMedia for the whole recording (the meter reuses the recorder's stream)", pg.evaluate("window.__GUM") == 1, pg.evaluate("window.__GUM"))
    name = txt(pg, ".cwmdev"); check("A: the input device name is shown (the fake device's own label)", "fake" in name.lower(), name)
    shot(pg, "meter-recording-desktop"); stop(pg)
    check("A: the meter is gone after stop", nometer(pg))
    states = all_closed(pg); check("A: every AudioContext is closed after stop", all(s == "closed" for s in states) and states, states)
    b.close()

def part_b(p, errs):   # level the test controls
    b = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
    pg = newpage(b.new_context(viewport={"width": 1100, "height": 700}), [TRACK, STUB], errs); open_chat(pg)
    pg.evaluate(TIMES); tap(pg); pg.wait_for_selector(".cw.full .cwmeter", timeout=15000)
    check("B: no label from the browser -> the name falls back to 'Microphone'", txt(pg, ".cwmdev") == "Microphone", txt(pg, ".cwmdev"))
    pg.wait_for_function("document.querySelector('.cw.full .cwmnone').textContent!==''", timeout=30000)
    dt = pg.evaluate("window.__T.sig-window.__T.meter")   # the page's own clock: immune to how slowly the test process gets scheduled
    check("B: silent: 'no signal' appears only after ~2 s flat, never before", 1800 <= dt, dt)
    t = txt(pg, ".cwmnone"); check("B: flat for ~2 s: 'no signal' text appears, with a live region and the red class", "no signal" in t and pg.evaluate("(()=>{const e=document.querySelector('.cw.full .cwmnone');return e.getAttribute('role')==='status'&&e.getAttribute('aria-live')==='polite'&&document.querySelector('.cw.full .cwmeter').classList.contains('nosig')})()"), t)
    check("B: the silent bars stay flat", max(bars(pg)) <= 2, bars(pg))
    shot(pg, "meter-no-signal-desktop")
    pg.evaluate("window.__G.gain.value=0.6"); pg.wait_for_function("document.querySelector('.cw.full .cwmnone').textContent===''", timeout=30000)
    check("B: sound returns -> 'no signal' clears at once", not pg.evaluate("document.querySelector('.cw.full .cwmeter').classList.contains('nosig')"))
    try: pg.wait_for_function("[...document.querySelectorAll('.cw.full .cwmbars i')].some(i=>(parseFloat(i.style.height)||0)>=8)", timeout=30000)
    except Exception: pass
    check("B: the bars rise with the sound", max(bars(pg)) >= 8, bars(pg)); shot(pg, "meter-signal-desktop")
    pg.evaluate("window.__G.gain.value=0"); pg.wait_for_function("document.querySelector('.cw.full .cwmnone').textContent!==''", timeout=30000)
    check("B: silence again -> 'no signal' again", True)
    stop(pg); states = all_closed(pg); check("B: AudioContext closed after stop", all(s == "closed" for s in states), states)
    check("B: one getUserMedia", pg.evaluate("window.__GUM") == 1, pg.evaluate("window.__GUM"))
    # a browser label wins; with none, enumerateDevices fills it in
    pg.evaluate("window.__LABEL='USB Mic X';window.__GAIN=0.5"); tap(pg); pg.wait_for_selector(".cw.full .cwmeter", timeout=15000)
    check("B: the track label is shown", txt(pg, ".cwmdev") == "USB Mic X", txt(pg, ".cwmdev")); stop(pg)
    pg.evaluate("window.__LABEL='';window.__DEVS=[{kind:'audioinput',deviceId:'dev1',label:'Headset (enumerated)'}]"); tap(pg); pg.wait_for_selector(".cw.full .cwmeter", timeout=15000)
    pg.wait_for_function("document.querySelector('.cw.full .cwmdev').textContent!=='Microphone'", timeout=30000)
    check("B: no track label -> the name from enumerateDevices", txt(pg, ".cwmdev") == "Headset (enumerated)", txt(pg, ".cwmdev")); stop(pg)
    pg.evaluate("window.__DEVS=[{kind:'audioinput',deviceId:'other',label:'Not ours'}]"); tap(pg); pg.wait_for_selector(".cw.full .cwmeter", timeout=15000); pg.wait_for_timeout(400)
    check("B: a device that is not this track's is never shown", txt(pg, ".cwmdev") == "Microphone", txt(pg, ".cwmdev")); stop(pg)
    pg.evaluate("void(navigator.mediaDevices.getUserMedia=async function(){throw new DOMException('no','NotAllowedError')})"); tap(pg); pg.wait_for_selector(".cw.full .cwres.bad", timeout=10000)
    check("B: a refused microphone leaves no meter and no live AudioContext", nometer(pg) and pg.evaluate("window.__ACS.every(a=>a.state==='closed')"))
    b.close()

def part_c(p, errs):   # reduced motion
    b = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
    pg = newpage(b.new_context(viewport={"width": 1100, "height": 700}, reduced_motion="reduce"), [TRACK, STUB], errs); open_chat(pg)
    pg.evaluate("window.__GAIN=0.6"); tap(pg); pg.wait_for_selector(".cw.full .cwmeter.rm", timeout=15000)
    try: pg.wait_for_function("(parseFloat(document.querySelector('.cw.full .cwmlvl i').style.width)||0)>=20", timeout=30000)
    except Exception: pass
    check("C: reduced motion: the moving bars are hidden, the simple level bar shows", pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwmbars')).display")=="none" and pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwmlvl')).display")!="none")
    check("C: the level bar follows the sound", lvl(pg) >= 20, lvl(pg)); shot(pg, "meter-reduced-motion")
    pg.evaluate("window.__G.gain.value=0"); pg.wait_for_function("document.querySelector('.cw.full .cwmnone').textContent!==''", timeout=30000)
    check("C: no signal works the same", lvl(pg) <= 1, lvl(pg)); stop(pg); all_closed(pg); b.close()

def part_d(p, errs):   # WebKit (iPhone Safari engine)
    try: b = p.webkit.launch()
    except Exception as e: print("skip D: no WebKit in this Playwright install:", str(e)[:80]); return
    pg = newpage(b.new_context(**p.devices["iPhone 15"]), [TRACK, STUB], errs); open_chat(pg)
    pg.evaluate("window.__GAIN=0.6"); tap(pg); pg.wait_for_selector(".cw.full .cwmeter", timeout=15000)
    try: pg.wait_for_function("window.__ACS.length>0&&window.__ACS.some(a=>a.state==='running')", timeout=8000)
    except Exception: pass
    st = pg.evaluate("window.__ACS.map(a=>a.state)")
    check("D: WebKit: the meter is on screen with a device name", txt(pg, ".cwmdev") != "", txt(pg, ".cwmdev"))
    if "running" in st:
        try: pg.wait_for_function("[...document.querySelectorAll('.cw.full .cwmbars i')].some(i=>(parseFloat(i.style.height)||0)>=8)", timeout=30000)
        except Exception: pass
        check("D: WebKit: the bars move with the sound", max(bars(pg)) >= 8, bars(pg))
        pg.evaluate("window.__G.gain.value=0"); pg.wait_for_function("document.querySelector('.cw.full .cwmnone').textContent!==''", timeout=30000); check("D: WebKit: no signal after silence", True)
    else: print("skip D: the WebKit AudioContext stayed", st, "(no gesture-resume in this build): level checks skipped")
    shot(pg, "meter-webkit-iphone"); stop(pg); states = all_closed(pg); check("D: WebKit: AudioContext closed after stop", all(s == "closed" for s in states), states); b.close()
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        for part in (part_a, part_b, part_c, part_d): part(p, errs)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
