#!/usr/bin/env python3
"""Voice (#66): the local STT service (voice/stt_service.py) and the dashboard side (voiceclient.py + /api/transcribe + the mic button).
The service runs here with a FAKE engine/decoder (no whisper, no ffmpeg needed); the browser leg uses chromium's fake microphone and skips without playwright.
Nothing is sent to an agent: the transcript only lands in the message box."""
from _pageerr import page_errors
from _tap import tap
import _bootstrap  # isolate the host profile/DB before importing the app
import base64, http.server, json, os, sys, threading, time, urllib.request
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE); sys.path.insert(0, HERE + "/voice")
import stt_service, voiceclient
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:80} -> {got!r}"[:200] + ("" if ok else f"   expected {want!r}"))

TOKEN = "t" * 24
class Fake:
    model_name, loaded = "fake.en", False
    def transcribe(self, pcm, prompt=""):
        if pcm == b"boom": raise RuntimeError("x")
        return "hello from the fake whisper"
def fake_decode(audio):
    if audio == b"notaudio": raise ValueError("could not decode the audio (not a recording ffmpeg understands)")
    return b"\0" * 64000 if audio != b"boom" else b"boom"
import io, wave
_b = io.BytesIO(); _w = wave.open(_b, "wb"); _w.setnchannels(1); _w.setsampwidth(2); _w.setframerate(16000); _w.writeframes(b"\0\0" * 8000); _w.close()
WAV = _b.getvalue(); spoken = []
def fake_synth(text):
    spoken.append(text)
    if text == "boom": raise ValueError("could not speak the text (piper failed)")
    return WAV
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), stt_service.make_handler(Fake(), TOKEN, fake_decode, fake_synth))
threading.Thread(target=srv.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{srv.server_address[1]}"
def post(path, body, tok=TOKEN):
    rq = urllib.request.Request(URL + path, data=body, method="POST", headers={"X-Voice-Token": tok})
    try:
        with urllib.request.urlopen(rq, timeout=10) as r: return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read())

# ---- the service
_h = json.loads(urllib.request.urlopen(URL + "/health").read())
check("health needs no token and names the model", {k: _h.get(k) for k in ("ok", "model", "loaded")}, {"ok": True, "model": "fake.en", "loaded": False})
check("health also shows the queue (inflight / limit) and the recent speed", (_h.get("inflight"), _h.get("limit"), _h.get("rtf")), (0, 4, []))
c, r = post("/transcribe", b"RIFFxxxx")
check("a clip is transcribed (decoded -> engine)", (c, r["ok"], r["text"], r["audio_s"]), (200, True, "hello from the fake whisper", 1.0))
check("a wrong token is 403 and nothing runs", post("/transcribe", b"x", tok="nope")[0], 403)
check("an empty body is 400", post("/transcribe", b"")[0], 400)
stt_service.MAX_BYTES = 10
check("an over-long clip is 413", post("/transcribe", b"x" * 11)[0], 413)
stt_service.MAX_BYTES = 8 << 20
check("audio ffmpeg cannot read is 415 with a reason", (lambda cr: (cr[0], "could not decode" in cr[1]["error"]))(post("/transcribe", b"notaudio")), (415, True))
check("a model failure answers 500, it does not hang", post("/transcribe", b"boom")[0], 500)
check("unknown paths are 404", (post("/x", b"x")[0], urllib.request.urlopen(URL + "/health").status), (404, 200))
try: urllib.request.urlopen(URL + "/nope")
except urllib.error.HTTPError as e: check("GET unknown is 404", e.code, 404)
def speak_post(body, tok=TOKEN):
    rq = urllib.request.Request(URL + "/speak", data=body, method="POST", headers={"X-Voice-Token": tok})
    try:
        with urllib.request.urlopen(rq, timeout=10) as r: return r.status, r.headers.get("Content-Type"), r.read()
    except urllib.error.HTTPError as e: return e.code, e.headers.get("Content-Type"), json.loads(e.read())
c, ct, body = speak_post(json.dumps({"text": "Hello there."}).encode())
check("/speak returns the spoken text as a WAV", (c, ct, body[:4], spoken[-1]), (200, "audio/wav", b"RIFF", "Hello there."))
check("/speak with a wrong token is 403 and nothing is synthesised", (speak_post(b'{"text":"x"}', tok="nope")[0], len(spoken)), (403, 1))
check("/speak with no text, empty body, or not JSON is 400", (speak_post(b'{"text":"  "}')[0], speak_post(b"")[0], speak_post(b"nope")[0], speak_post(b"[1]")[0]), (400, 400, 400, 400))
check("/speak over 64 KB is 413", speak_post(b"x" * 70000)[0], 413)
check("a synthesis failure answers 500 with the reason", (lambda r: (r[0], "piper failed" in r[2]["error"]))(speak_post(b'{"text":"boom"}')), (500, True))
stt_service.TTS_MAX_CHARS = 5; speak_post(b'{"text":"abcdefghij"}'); stt_service.TTS_MAX_CHARS = 1500
check("text is clipped to the service limit", spoken[-1], "abcde")
# the real piper wrapper: missing piper / voice is a ValueError (never a crash), a spawn failure too
try: stt_service.piper_wav("hi", voice="/nonexistent.onnx", timeout=20); check("piper_wav with a missing voice is refused", False)
except ValueError: check("piper_wav with a missing voice is refused", True)
import subprocess as _sp
_real = stt_service.subprocess.run
stt_service.subprocess.run = lambda *a, **k: (_ for _ in ()).throw(OSError("no python"))
try: stt_service.piper_wav("hi"); check("piper_wav when it cannot spawn is a ValueError", False)
except ValueError: check("piper_wav when it cannot spawn is a ValueError", True)
class _R: returncode = 0; stdout = b"not a wav"
stt_service.subprocess.run = lambda *a, **k: _R()
try: stt_service.piper_wav("hi"); check("piper_wav output that is not a WAV is refused", False)
except ValueError: check("piper_wav output that is not a WAV is refused", True)
_R.stdout = b"RIFFxxxx"; stt_service.subprocess.run = lambda *a, **k: _R()
check("piper_wav passes a WAV through", stt_service.piper_wav("hi"), b"RIFFxxxx")
stt_service.subprocess.run = _real
tf = os.path.join(os.path.dirname(HERE), "tmp-voice-token"); open(tf, "w").write("short\n")
try: stt_service.read_token(tf); check("a short token file is refused", False)
except SystemExit: check("a short token file is refused", True)
open(tf, "w").write("x" * 20 + "\n"); check("a good token file is read", stt_service.read_token(tf), "x" * 20); os.unlink(tf)
# idle unload
w = stt_service.Whisper("m"); w.model = object(); w.last = time.time()
check("a model used just now stays loaded", w.maybe_unload(), False)
check("an idle model is unloaded", (w.maybe_unload(now=time.time() + stt_service.IDLE_S + 5), w.loaded), (True, False))
# the real decoder: bad bytes (or no ffmpeg) is a ValueError, never a crash
try: stt_service.decode_pcm(b"definitely not audio"); check("decode_pcm rejects garbage", False)
except ValueError: check("decode_pcm rejects garbage", True)
import subprocess
real_run = subprocess.run
def nope(*a, **k): raise OSError("no ffmpeg")
stt_service.subprocess.run = nope
try: stt_service.decode_pcm(b"x"); check("decode_pcm without ffmpeg is a ValueError", False)
except ValueError: check("decode_pcm without ffmpeg is a ValueError", True)
stt_service.subprocess.run = real_run

# ---- the dash client
b64 = lambda b: base64.b64encode(b).decode()
os.environ.pop("CCT_STT_URL", None); os.environ.pop("CCT_STT_TOKEN", None)
voiceclient.VOICE_FILE = "/nonexistent/voice.json"
check("no config: voice is off and the API says so (503)", (voiceclient.status(), voiceclient.transcribe(b64(b"x" * 900), "audio/webm")[0]), ({"ok": True, "enabled": False}, 503))
vf = os.path.join(os.path.dirname(HERE), "tmp-voice.json"); voiceclient.VOICE_FILE = vf
for bad_cfg in ('{"url":"https://x","token":"t"}', '{"url":"http://x"}', "not json", "[]"):
    open(vf, "w").write(bad_cfg); check(f"config {bad_cfg[:20]!r} is not usable", voiceclient.config(), None)
open(vf, "w").write(json.dumps({"url": URL + "/", "token": TOKEN}))
check("a good config enables voice", voiceclient.status(), {"ok": True, "enabled": True})
c, r = voiceclient.transcribe(b64(b"RIFF" + b"x" * 900), "audio/webm;codecs=opus")
check("transcribe forwards the clip and returns the text", (c, r["ok"], r["text"]), (200, True, "hello from the fake whisper"))
c, r = voiceclient.speak("  Hello there.  ")
check("speak returns the WAV as base64", (c, r["ok"], r["mime"], base64.b64decode(r["data"])[:4], spoken[-1]), (200, True, "audio/wav", b"RIFF", "Hello there."))
check("speak with no text is refused before any network", (voiceclient.speak("")[0], voiceclient.speak(None)[0], voiceclient.speak(5)[0]), (400, 400, 400))
voiceclient.SPEAK_MAX = 4; voiceclient.speak("abcdefgh"); voiceclient.SPEAK_MAX = 1500
check("speak clips long text", spoken[-1], "abcd")
check("a synthesis failure is a 502 that carries the status", voiceclient.speak("boom")[:1] + ("HTTP 500" in voiceclient.speak("boom")[1]["error"],), (502, True))
check("env config beats the file", (os.environ.update(CCT_STT_URL=URL, CCT_STT_TOKEN=TOKEN), voiceclient.config())[1], (URL, TOKEN)); os.environ.pop("CCT_STT_URL"); os.environ.pop("CCT_STT_TOKEN")
check("empty / non-audio / bad base64 are refused before any network", (voiceclient.transcribe("", "audio/webm")[0], voiceclient.transcribe(b64(b"x"), "image/png")[0], voiceclient.transcribe("!!", "audio/webm")[0], voiceclient.transcribe(None, None)[0]), (400, 415, 400, 400))
voiceclient.VOICE_MAX = 100
check("an over-long recording is 413", voiceclient.transcribe(b64(b"x" * 500), "audio/webm")[0], 413)
voiceclient.VOICE_MAX = 6 << 20
check("the service refusing it (415) is a 502 that carries the reason", (lambda cr: (cr[0], "could not decode" in cr[1]["error"]))(voiceclient.transcribe(b64(b"notaudio"), "audio/webm")), (502, True))
open(vf, "w").write(json.dumps({"url": URL, "token": "wrong-wrong-wrong-wrong"}))
check("a wrong token is a 502 with the refusal", (lambda cr: (cr[0], "bad token" in cr[1]["error"]))(voiceclient.transcribe(b64(b"x" * 900), "audio/webm")), (502, True))
open(vf, "w").write(json.dumps({"url": "http://127.0.0.1:1", "token": TOKEN}))
check("the service down is a 502 that names cct-stt", (lambda cr: (cr[0], "cct-stt" in cr[1]["error"]))(voiceclient.transcribe(b64(b"x" * 900), "audio/webm")), (502, True))
bsrv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), type("B", (http.server.BaseHTTPRequestHandler,), {"do_POST": lambda s: (s.send_response(200), s.end_headers(), s.wfile.write(b"<html>")), "log_message": lambda *a: None}))
threading.Thread(target=bsrv.serve_forever, daemon=True).start()
open(vf, "w").write(json.dumps({"url": f"http://127.0.0.1:{bsrv.server_address[1]}", "token": TOKEN}))
check("a non-JSON reply is a 502, not a crash", voiceclient.transcribe(b64(b"x" * 900), "audio/webm")[0], 502)
nsrv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), type("N", (http.server.BaseHTTPRequestHandler,), {"do_POST": lambda s: (s.send_response(500), s.end_headers(), s.wfile.write(b"x")), "log_message": lambda *a: None}))
threading.Thread(target=nsrv.serve_forever, daemon=True).start()
open(vf, "w").write(json.dumps({"url": f"http://127.0.0.1:{nsrv.server_address[1]}", "token": TOKEN}))
check("an HTTP error without a JSON body is a 502 with the status", (lambda cr: (cr[0], "HTTP 500" in cr[1]["error"]))(voiceclient.transcribe(b64(b"x" * 900), "audio/webm")), (502, True))
fsrv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), type("F", (http.server.BaseHTTPRequestHandler,), {"do_POST": lambda s: (s.send_response(200), s.end_headers(), s.wfile.write(b'{"ok": false}')), "log_message": lambda *a: None}))
threading.Thread(target=fsrv.serve_forever, daemon=True).start()
open(vf, "w").write(json.dumps({"url": f"http://127.0.0.1:{fsrv.server_address[1]}", "token": TOKEN}))
check("speak against a non-WAV reply is a 502", voiceclient.speak("hi")[0], 502)
check("speak with the service down is a 502 naming cct-stt", (lambda cr: (cr[0], "cct-stt" in cr[1]["error"]))((open(vf, "w").write(json.dumps({"url": "http://127.0.0.1:1", "token": TOKEN})), voiceclient.speak("hi"))[1]), (502, True))
open(vf, "w").write(json.dumps({"url": f"http://127.0.0.1:{fsrv.server_address[1]}", "token": TOKEN}))
os.environ.pop("CCT_STT_URL", None); voiceclient.VOICE_FILE = "/nonexistent/voice.json"
check("speak with voice off is 503", voiceclient.speak("hi")[0], 503); voiceclient.VOICE_FILE = vf
check("ok:false from the service is a 502", voiceclient.transcribe(b64(b"x" * 900), "audio/webm")[0], 502)

# ---- the dash route + the mic button in a real browser (fake microphone)
open(vf, "w").write(json.dumps({"url": URL, "token": TOKEN}))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); os.unlink(vf); sys.exit(1 if bad else 0)
import app
now = int(time.time())
row = {"name": "benchbot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10,
       "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"benchbot": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {"benchbot": {"name": "benchbot", "engine": "claude", "mapping_uuid": "u-b"}}
sends = []; app.send_message = lambda *a, **k: (sends.append(a), (200, {"ok": True}))[1]
dsrv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=dsrv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{dsrv.server_address[1]}"
check("GET /api/voice says enabled", json.loads(urllib.request.urlopen(B + "/api/voice").read()), {"ok": True, "enabled": True, "speed": "1", "style": "usual"})
def raw_post(path, obj, hdr=None):
    rq = urllib.request.Request(B + path, data=json.dumps(obj).encode(), method="POST", headers={"Content-Type": "application/json", **(hdr or {})})
    try:
        with urllib.request.urlopen(rq, timeout=20) as r: return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e: return e.code, e.read()
check("a POST /api/transcribe without the per-boot dash token is refused", raw_post("/api/transcribe", {"data": b64(b"x" * 900), "mime": "audio/webm"})[0], 403)
c, r = raw_post("/api/transcribe", {"data": b64(b"x" * 900), "mime": "audio/webm"}, {"X-Dash": app.DASH_TOKEN})
check("with the token it is transcribed through the route", (c, r.get("text")), (200, "hello from the fake whisper"))
check("a POST /api/speak without the dash token is refused", raw_post("/api/speak", {"text": "hi"})[0], 403)
c, r = raw_post("/api/speak", {"text": "Route works."}, {"X-Dash": app.DASH_TOKEN})
check("with the token /api/speak returns playable audio through the route", (c, r.get("mime"), base64.b64decode(r.get("data", ""))[:4]), (200, "audio/wav", b"RIFF"))
try: big = raw_post("/api/transcribe", {"data": "A" * (voiceclient.VOICE_MAX * 2)}, {"X-Dash": app.DASH_TOKEN})[0]
except OSError: big = 413   # the server answers 413 and closes before the body is read: the client may see the reset instead
check("an oversized body is refused (413) before it is read", big, 413)
with sync_playwright() as p:
    br = p.chromium.launch(args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"])
    ctx = br.new_context(viewport={"width": 1300, "height": 900}, permissions=["microphone"]); pg = ctx.new_page(); errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.add_init_script("localStorage.setItem('dashVoiceReview','1')")   # the old behaviour (text in the box, nothing sent) is the 'review before send' mode; auto-send is test_voice_autosend.py
    pg.goto(B + "/agent/benchbot?full=1"); pg.wait_for_selector(".cwin .cwmic:not([hidden])", timeout=30000)
    check("the mic button shows when voice is configured", pg.is_visible(".cwmic"))
    tap(pg, ".cwmic"); pg.wait_for_selector(".cwmic.rec", timeout=5000); time.sleep(1.2)
    check("tap starts recording (button turns red, timer shows)", "recording" in pg.inner_text(".cwres"))
    tap(pg, ".cwmic"); pg.wait_for_function("document.querySelector('.cwin textarea').value.includes('hello from the fake whisper')", timeout=20000)
    check("second tap stops it; the transcript lands in the message box", pg.input_value(".cwin textarea"), "hello from the fake whisper")
    check("it says to check it and press send, and NOTHING was sent", ("check it" in pg.inner_text(".cwres"), sends), (True, []))
    pg.fill(".cwin textarea", "before "); pg.focus(".cwin textarea")
    pg.dispatch_event(".cwmic", "pointerdown"); pg.wait_for_selector(".cwmic.rec", timeout=5000); time.sleep(1.0)
    pg.evaluate("MIC.down=Date.now()-100"); pg.dispatch_event(".cwmic", "pointerup")   # a short press keeps recording (tap mode)
    check("a short press keeps recording", pg.evaluate("document.querySelector('.cwmic').classList.contains('rec')"))
    tap(pg, ".cwmic"); pg.wait_for_function("document.querySelector('.cwin textarea').value.includes('fake whisper')", timeout=20000)
    check("the text is appended at the cursor after existing text", pg.input_value(".cwin textarea"), "before hello from the fake whisper")
    pg.dispatch_event(".cwmic", "pointerdown"); pg.wait_for_selector(".cwmic.rec", timeout=5000); time.sleep(1.0)
    pg.evaluate("MIC.down=Date.now()-1500"); pg.dispatch_event(".cwmic", "pointerup")
    pg.wait_for_function("!document.querySelector('.cwmic').classList.contains('rec')", timeout=10000)
    check("hold-to-talk: a long press stops on release", True)
    open(vf, "w").write(json.dumps({"url": "http://127.0.0.1:1", "token": TOKEN}))
    tap(pg, ".cwmic"); pg.wait_for_selector(".cwmic.rec", timeout=5000); time.sleep(1.0); tap(pg, ".cwmic")
    pg.wait_for_function("document.querySelector('.cwres').classList.contains('bad')", timeout=20000)
    check("a down transcriber shows a clear error and leaves the box alone", ("cct-stt" in pg.inner_text(".cwres"), "before" in pg.input_value(".cwin textarea")), (True, True))
    pg.evaluate("window.isSecureContext" and "Object.defineProperty(window,'isSecureContext',{value:false,configurable:true})")
    pg.evaluate("document.querySelector('.cwaud').click=()=>{window.__aud=1}")
    tap(pg, ".cwmic")
    check("without a secure context (plain-http tailnet page) the button opens the phone's own recorder", pg.evaluate("window.__aud") == 1)
    pg.set_input_files(".cwaud", files=[{"name": "r.m4a", "mimeType": "audio/mp4", "buffer": b"x" * 2000}])
    pg.wait_for_function("document.querySelector('.cwres').textContent.includes('cct-stt')||document.querySelector('.cwres').textContent.includes('transcribed')", timeout=20000)
    check("a recorded file from the phone recorder goes through the same path", "cct-stt" in pg.inner_text(".cwres") or "transcribed" in pg.inner_text(".cwres"))
    # ---- phase 2: call a session
    open(vf, "w").write(json.dumps({"url": URL, "token": TOKEN}))
    pg.evaluate("Object.defineProperty(window,'isSecureContext',{value:true,configurable:true})")
    chat = {"items": [{"id": "a0", "role": "assistant", "text": "earlier reply", "ts": now}], "state": "idle"}
    app.chat_payload = lambda *a, **k: (200, {"name": "benchbot", "engine": "claude", "live": True, "can_send": True, "state": {"state": chat["state"]}, "source": "transcript", "file": "f", "token": str(len(chat["items"])), "rev": str(len(chat["items"])), "items": chat["items"], "more": False, "live_now": None})
    sends.clear(); spoken.clear(); pg.evaluate("document.querySelector('.cwin textarea').value=''")
    check("the call button shows when voice is configured", pg.is_visible(".cwcall"))
    pg.click(".cwcall"); check("tapping it opens the call bar in 'your turn' state", (pg.is_visible(".cwcallbar"), pg.is_enabled(".cwtalk")), (True, True))
    tap(pg, ".cwtalk"); pg.wait_for_selector(".cwtalk.rec", timeout=5000); time.sleep(1.2); tap(pg, ".cwtalk")
    pg.wait_for_function("document.querySelector('.cwcst').textContent.includes('you said')", timeout=20000)
    check("what you said is shown with a cancel window, and nothing is sent yet", (pg.is_visible(".cwcx"), sends), (True, []))
    pg.click(".cwcx")
    check("cancel puts the text in the box and sends nothing", (pg.input_value(".cwin textarea"), sends, pg.is_enabled(".cwtalk")), ("hello from the fake whisper", [], True))
    pg.evaluate("document.querySelector('.cwin textarea').value=''")
    tap(pg, ".cwtalk"); pg.wait_for_selector(".cwtalk.rec", timeout=5000); time.sleep(1.2)
    # the race that flaked under load, made certain: the page has NOT loaded the chat (c.items empty) when the message goes out, so its own baseline lacks the agent's EARLIER reply; the baseline must come
    # from the server as the transcript is before the send
    pg.evaluate("(()=>{const c=CH.get('benchbot');Object.defineProperty(c,'items',{get(){return []},set(v){},configurable:true})})()")
    tap(pg, ".cwtalk")
    pg.wait_for_function("document.querySelector('.cwcst').textContent.includes('Waiting for')", timeout=30000)
    for _ in range(300):   # the 'Waiting for' status shows when the page ACTS; the send request reaches the fake server a moment later (flaked under load): wait for the request itself
        if sends: break
        time.sleep(0.1)
    check("after the cancel window it is sent as a normal message", [x[1] for x in sends], ["hello from the fake whisper"])
    pg.evaluate("delete CH.get('benchbot').items")
    check("while waiting you cannot talk over the agent, and skip is offered", (pg.is_enabled(".cwtalk"), pg.is_visible(".cwshh")), (False, True))
    chat["state"] = "working"; chat["items"] = chat["items"] + [{"id": "a1", "role": "assistant", "text": "Done. See `app.py` and https://example.com/x for details.\n```\nrm -rf /\n```\n- **fixed** the bug", "ts": now}]
    time.sleep(3); check("a reply that is still being typed is not read yet", spoken, [])
    chat["state"] = "idle"
    pg.wait_for_function("document.querySelector('.cwcst').textContent.includes('your turn')||document.querySelector('.cwcst').textContent.includes('could not play')||document.querySelector('.cwcst').textContent.includes('blocked')", timeout=40000)
    check("once the agent is quiet its reply is read aloud, prose only", spoken, ["Done. See app.py and a link for details. (a code block is in the chat) fixed the bug"])
    check("and the call goes back to your turn", (pg.is_enabled(".cwtalk"), "earlier reply" in "".join(spoken)), (True, False))
    check("spokenText summarises code and caps long replies", pg.evaluate("[spokenText('a '.repeat(900)).endsWith('The rest is in the chat.'), spokenText('```x```')]"), [True, "(a code block is in the chat)"])
    if os.environ.get("VOICE_SHOT"): pg.screenshot(path=os.environ["VOICE_SHOT"])
    pg.click(".cwend"); check("end call closes the bar", (pg.is_hidden(".cwcallbar"), pg.evaluate("CALL.on")), (True, False))
    check("no page errors", page_errors(errs), [])
    br.close()
os.unlink(vf)
sys.exit(1 if bad else 0)
