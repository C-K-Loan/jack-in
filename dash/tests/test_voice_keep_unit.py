#!/usr/bin/env python3
"""Voice notes must never be lost (USER 12-05), the parts without a browser:
 * LONG CLIP: the service deadline grows with the clip (max(30 s, 1.5 x the audio)): a 95 s clip that needs longer than the flat deadline is answered, a short clip that slow still gets 504
   (short live pieces and tv.user's 7-14 s pieces keep exactly the old deadline).
 * FORCED 504: the dash turns the service's 504 into 'busy' (retry the same audio), never into a lost clip.
 * MP4 WITH THE INDEX AT THE END (non-faststart: a phone's own recorder): decoded from memory (memfd, nothing on disk); the old pipe input could not read it. Real ffmpeg (skipped where there is none).
 * the cutting, the loop guard and the limits of the service itself are in test_stt_long.py.
 * SEND AS AUDIO: /api/voice-audio stores the WAV slices as one file under dash-uploads, once (a repeated slice is not appended twice), and refuses anything else.
No whisper / network needed (fake engine; ffmpeg only for the container cases)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import base64, glob, http.server, json, os, shutil, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE); sys.path.insert(0, HERE + "/voice")
TMP = tempfile.mkdtemp(prefix="vk-")
os.environ["CCT_DASH_UPLOADS"] = os.path.join(TMP, "uploads")
import stt_service, voiceclient
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])
TOKEN = "t" * 24
def serve(handler):
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler); threading.Thread(target=s.serve_forever, daemon=True).start(); return s, f"http://127.0.0.1:{s.server_address[1]}"
def post(url, body, timeout=30):
    rq = urllib.request.Request(url + "/transcribe", data=body, method="POST", headers={"X-Voice-Token": TOKEN})
    try:
        with urllib.request.urlopen(rq, timeout=timeout) as r: return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read())
class Eng:
    model_name = "fake.en"; loaded = False; main_name = "fake.en"; swaps = 0; rtfs = ()
    def __init__(self, delay): self.delay, self.calls = delay, 0
    def transcribe(self, pcm, prompt=""):
        self.calls += 1; time.sleep(self.delay); return f"{len(pcm) // 64000} seconds of plain speech were heard in this piece of the recording"
def pcm_of(body): return bytes(int(body.decode()) * 16000 * 4)   # the 'clip' is its length in seconds: the fake decoder returns that much silence

# ---- 1 the deadline rule: a short clip keeps the flat 30 s; a long recording gets a budget in proportion to its length (each piece inside it has the flat 30 s)
check("deadline: a 4 s live piece and a 14 s tv.user piece keep the flat 30 s", (stt_service.clip_deadline(4, 30, 1.5), stt_service.clip_deadline(14, 30, 1.5), stt_service.clip_deadline(20, 30, 1.5)) == (30, 30, 30))
check("deadline: 65 s -> 97.5 s, 95 s -> 142.5 s, 15 min -> 22.5 min (the dash gives up after 10 min; plain speech takes ~0.1 x)", (stt_service.clip_deadline(65, 30, 1.5), stt_service.clip_deadline(95, 30, 1.5), stt_service.clip_deadline(900, 30, 1.5)) == (97.5, 142.5, 1350.0)
      and voiceclient.VOICE_TIMEOUT_S >= 600 and voiceclient.VOICE_PREVIEW_TIMEOUT_S > 30)

# ---- 2 a 95 s recording whose transcription takes longer than the flat deadline is ANSWERED whole (scaled-down clock: flat 0.4 s per piece, 0.02 s per second of audio = 1.9 s for 95 s; every piece takes 0.15 s);
#        a short clip that slow is a 504
eng = Eng(0.15); s1, U1 = serve(stt_service.make_handler(eng, TOKEN, pcm_of, gate=stt_service.Gate(4), timeout_s=0.4, per_audio_s=0.02))
t0 = time.time(); c, b = post(U1, b"95"); dt = time.time() - t0
check("LONG CLIP (95 s of audio, slower in total than the flat deadline): 200 with its whole text, not 504", c == 200 and b.get("pieces", 0) >= 6 and len(b.get("text", "").split("heard")) - 1 == b.get("pieces") and b.get("audio_s") == 95.0 and not b.get("partial") and dt > 0.4, (c, b, dt))
eng.delay = 1.0
t0 = time.time(); c, b = post(U1, b"5"); dt = time.time() - t0
check("FORCED 504: a 5 s clip that slow answers 504 + busy + retry_s at the flat deadline (no hang)", c == 504 and b.get("busy") and b.get("retry_s") and dt < 0.95, (c, b, dt))
time.sleep(1.1)   # the timed-out clip finishes in the background

# ---- 3 through the dash: 504 -> 'busy' (the voice job asks again with the SAME audio); the long clip comes back whole
os.environ["CCT_STT_URL"], os.environ["CCT_STT_TOKEN"] = U1, TOKEN
b64 = lambda x: base64.b64encode(x).decode()
c, b = voiceclient.transcribe(b64(b"5"), "audio/webm")
check("dash: the service's 504 becomes 503 busy with a retry hint (kept and retried, not failed)", c == 503 and b.get("busy") and 1 <= b.get("retry_s", 0) <= 30, (c, b))
time.sleep(1.1); eng.delay = 0.15
c, b = voiceclient.transcribe(b64(b"95"), "audio/mp4")
check("dash: the 95 s clip comes back whole", c == 200 and b.get("ok") and b.get("audio_s") == 95.0 and b.get("pieces", 0) >= 6, (c, b))
s1.shutdown()

# ---- 4 containers, real ffmpeg: non-faststart mp4 (index at the end) is decoded; fragmented / faststart / webm / wav still are; garbage is refused; no temp file is left
if not shutil.which("ffmpeg"):
    print("skip: no ffmpeg (the container cases)")
else:
    D = os.path.join(TMP, "a"); os.makedirs(D)
    def ff(*a):
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=12", *a], capture_output=True)
        return r.returncode == 0
    made = {"non-faststart mp4 (aac, moov at the end)": ff("-c:a", "aac", f"{D}/plain.mp4"),
            "faststart mp4": ff("-c:a", "aac", "-movflags", "+faststart", f"{D}/fast.mp4"),
            "fragmented mp4 (what a browser MediaRecorder writes)": ff("-c:a", "aac", "-movflags", "frag_keyframe+empty_moov+default_base_moof", f"{D}/frag.mp4"),
            "m4a (a phone's voice memo)": ff("-c:a", "aac", "-f", "ipod", f"{D}/memo.m4a"),
            "webm/opus": ff("-c:a", "libopus", f"{D}/a.webm"), "wav": ff(f"{D}/a.wav")}
    files = {"non-faststart mp4 (aac, moov at the end)": "plain.mp4", "faststart mp4": "fast.mp4", "fragmented mp4 (what a browser MediaRecorder writes)": "frag.mp4", "m4a (a phone's voice memo)": "memo.m4a", "webm/opus": "a.webm", "wav": "a.wav"}
    raw = open(f"{D}/plain.mp4", "rb").read() if made["non-faststart mp4 (aac, moov at the end)"] else b""
    check("the test file really has its index (moov) AFTER the audio (mdat)", raw and 0 < raw.find(b"mdat") < raw.find(b"moov"), (raw.find(b"mdat"), raw.find(b"moov")))
    old = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "f32le", "-ac", "1", "-ar", "16000", "pipe:1"], input=raw, capture_output=True)
    check("... and the OLD way (ffmpeg reading a pipe) cannot decode it: the bug this fixes (12 s on purpose: a 3 s file fits in ffmpeg's buffer and hides it)", old.returncode != 0 or len(old.stdout) < 16000 * 4, (old.returncode, len(old.stdout)))
    tmpdir = tempfile.gettempdir(); before = set(glob.glob(os.path.join(tmpdir, "cct-stt-*")))
    for label, fn in files.items():
        if not made[label]:
            print(f"skip: this ffmpeg cannot write {label}"); continue
        try:
            pcm = stt_service.decode_pcm(open(f"{D}/{fn}", "rb").read()); secs = len(pcm) / 4 / 16000; err = ""
        except ValueError as e:
            secs, err = 0, str(e)
        check(f"decode {label}: 12 s of audio out ({secs:.2f} s)", 11.8 <= secs <= 12.3, (secs, err))
    try:
        stt_service.decode_pcm(b"this is not audio at all" * 50); refused = False
    except ValueError:
        refused = True
    check("garbage is refused with a ValueError (the service answers 415)", refused)
    long_pcm = stt_service.decode_pcm(open(f"{D}/a.wav", "rb").read(), max_seconds=1)
    check("the max_seconds cap still cuts the decode", 0.9 <= len(long_pcm) / 4 / 16000 <= 1.1, len(long_pcm) / 4 / 16000)
    seen = []; real_run, real_mk, real_mkd = stt_service.subprocess.run, stt_service.tempfile.mkstemp, stt_service.tempfile.mkdtemp
    stt_service.subprocess.run = lambda cmd, **k: (seen.append((cmd[cmd.index("-i") + 1], k.get("pass_fds"))), real_run(cmd, **k))[1]
    stt_service.tempfile.mkstemp = stt_service.tempfile.mkdtemp = lambda *a, **k: (_ for _ in ()).throw(AssertionError("the clip must not be written to disk"))
    try: ok_mem = len(stt_service.decode_pcm(open(f"{D}/plain.mp4", "rb").read())) > 0
    except Exception as e: ok_mem = repr(e)
    stt_service.subprocess.run, stt_service.tempfile.mkstemp, stt_service.tempfile.mkdtemp = real_run, real_mk, real_mkd
    fdp = seen[0][0] if seen else ""
    check("the clip stays in MEMORY for the decode (a memfd handed to ffmpeg; no file is created anywhere), and the fd is closed afterwards", ok_mem is True and fdp.startswith("/proc/self/fd/") and seen[0][1] == (int(fdp.rsplit("/", 1)[1]),) and not os.path.exists(fdp), (ok_mem, seen))
    check("no temp file is left behind (success and failure)", set(glob.glob(os.path.join(tmpdir, "cct-stt-*"))) == before, set(glob.glob(os.path.join(tmpdir, "cct-stt-*"))) - before)

# ---- 5 send as audio: the dash stores the WAV slices as ONE file
import app
app.known_rows = lambda: {"a": {}}
UP = os.environ["CCT_DASH_UPLOADS"]
check("the upload folder is the test's own", app.UPLOAD_DIR == UP, app.UPLOAD_DIR)
wav = b"RIFF" + (36 + 5000).to_bytes(4, "little") + b"WAVEfmt " + bytes(24) + b"data" + (5000).to_bytes(4, "little") + bytes(range(256)) * 20
sl = [wav[i:i + 2000] for i in range(0, len(wav), 2000)]; clip = "c" * 24
sva = lambda name, clip, seq, last, data: app.save_voice_audio(name, clip, seq, last, data)
check("an unknown session is refused before anything is stored", sva("nope", clip, 0, False, b64(sl[0]))[0] == 404 and not os.path.isdir(UP))
check("a bad clip id / a bad slice / bad base64 are refused", [sva("a", "x", 0, False, b64(sl[0]))[0], sva("a", clip, -1, False, b64(sl[0]))[0], sva("a", clip, 0, False, "%%%")[0], sva("a", clip, True, False, b64(sl[0]))[0]] == [400, 400, 400, 400])
check("the first slice must be a WAV (nothing else can be planted in dash-uploads)", sva("a", clip, 0, False, b64(b"#!/bin/sh\nrm -rf /" + bytes(64)))[0] == 415 and not glob.glob(UP + "/*"))
check("a later slice without a first one is refused", sva("a", clip, 1, False, b64(sl[1]))[0] == 409)
c0, r0 = sva("a", clip, 0, False, b64(sl[0])); c0b, r0b = sva("a", clip, 0, False, b64(sl[0]))
check("slice 0 stored; the SAME slice again (a phone retry) is acknowledged and not appended twice", (c0, r0.get("next"), c0b, r0b.get("next")) == (200, 1, 200, 1), (c0, r0, c0b, r0b))
check("a slice out of order is refused and says which one is expected", (lambda c, r: c == 409 and r.get("next") == 1)(*sva("a", clip, 2, False, b64(sl[2]))))
res = None
for i in range(1, len(sl)): code, res = sva("a", clip, i, i == len(sl) - 1, b64(sl[i]))
path = (res or {}).get("path", "")
check("the last slice answers with the stored file's path, under dash-uploads, named voice-<stamp>-<clip>.wav", code == 200 and res.get("ok") and os.path.dirname(path) == UP and os.path.basename(path).startswith("voice-") and path.endswith(f"-{clip}.wav"), res)
check("the file is the whole WAV, byte for byte, private (0600)", os.path.isfile(path) and open(path, "rb").read() == wav and (os.stat(path).st_mode & 0o777) == 0o600)
check("the final slice sent again gives the same answer (no second file, nothing appended)", sva("a", clip, len(sl) - 1, True, b64(sl[-1])) == (200, res) and len(glob.glob(UP + "/voice-*")) == 1 and os.path.getsize(path) == len(wav))
old_max = app.VOICE_AUDIO_MAX; app.VOICE_AUDIO_MAX = 3000
c1 = sva("a", "d" * 24, 0, False, b64(sl[0]))[0]; c2 = sva("a", "d" * 24, 1, False, b64(sl[1]))[0]; app.VOICE_AUDIO_MAX = old_max
check("a voice note over the size cap is refused (413)", (c1, c2) == (200, 413), (c1, c2))
old = os.path.join(UP, "voice-20200101-000000-" + "e" * 24 + ".wav"); open(old, "wb").write(b"x"); os.utime(old, (1, 1))
keep = os.path.join(UP, "someone-elses-file.wav"); open(keep, "wb").write(b"x"); os.utime(keep, (1, 1))
sva("a", "f" * 24, 0, False, b64(sl[0]))
check("old voice files are never deleted", os.path.exists(old) and os.path.exists(keep))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if bad else 0)
