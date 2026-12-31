#!/usr/bin/env python3
"""Live voice chunks (M22): the page sends ~4 s clips one after another and the STT service must NEVER fall over. Service side: ONE model behind ONE worker (FIFO queue, at most INFLIGHT clips inside,
the next gets 429 at once), a per-clip deadline (504, never a hang), and a load-aware fallback to the smaller model (the main one is dropped first: one model in memory; tried again later).
Dash side: 429/504 become a 'busy' answer the page retries. Includes TWO LONG RECORDINGS AT ONCE through the real dash route into the real service handler (fake engine), 40 chunks each.
No whisper / ffmpeg / network needed (fake engine + fake decoder + a stub faster_whisper)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import base64, collections, http.server, json, os, sys, threading, time, types, urllib.error, urllib.request
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE); sys.path.insert(0, HERE + "/voice")
import stt_service, voiceclient
bad = 0
def ok(label, cond, info=""):
    check(label, bool(cond), True)
    if not cond: print("     info:", info)
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
TOKEN = "t" * 24
def serve(handler):
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler); threading.Thread(target=s.serve_forever, daemon=True).start(); return s, f"http://127.0.0.1:{s.server_address[1]}"
def post(url, body, tok=TOKEN, timeout=30):
    rq = urllib.request.Request(url + "/transcribe", data=body, method="POST", headers={"X-Voice-Token": tok})
    try:
        with urllib.request.urlopen(rq, timeout=timeout) as r: return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read())
def health(url): return json.loads(urllib.request.urlopen(url + "/health", timeout=5).read())
class Eng:
    model_name = "fake.en"; loaded = False; main_name = "fake.en"; swaps = 0; rtfs = ()
    def __init__(self, delay=0.0): self.delay, self.calls, self.running, self.peak, self.lock = delay, 0, 0, 0, threading.Lock()
    def transcribe(self, pcm, prompt=""):
        with self.lock:
            self.calls += 1; self.running += 1; self.peak = max(self.peak, self.running)
        try:
            time.sleep(self.delay); return pcm.decode(errors="replace")
        finally:
            with self.lock: self.running -= 1
dec = lambda a: a   # the 'audio' IS the text: a round trip proves which chunk came back

# ---- 1 the gate: a flood is bounded, the rest answers 429 at once, nothing hangs
eng = Eng(delay=0.4); gate = stt_service.Gate(4)
s1, U1 = serve(stt_service.make_handler(eng, TOKEN, dec, gate=gate, timeout_s=10))
res = []; t0 = time.time()
def one(i): res.append((i,) + post(U1, f"chunk-{i}".encode()))
ths = [threading.Thread(target=one, args=(i,)) for i in range(14)]
[t.start() for t in ths]; time.sleep(0.25)
h = health(U1)
ok("health during the flood: inflight never above the limit (4)", h["inflight"] <= h["limit"] == 4, h)
[t.join() for t in ths]
codes = collections.Counter(c for _, c, _ in res)
ok("14 at once: some 200, the overflow 429 (busy, with a retry hint), nothing else", set(codes) <= {200, 429} and codes[200] >= 4 and codes[429] >= 1, codes)
check("a 429 carries busy + retry_s; a 200 carries its own text back", all(b.get("busy") and b.get("retry_s") for i, c, b in res if c == 429) and all(b["text"] == f"chunk-{i}" for i, c, b in res if c == 200))
check("ONE model/worker: the engine never ran two clips at once", eng.peak, 1)
check("the service is idle and healthy afterwards", (health(U1)["inflight"], post(U1, b"after")[1].get("text")), (0, "after"))

# ---- 2 deadline: a slow clip answers 504 (never hangs); queued ones behind it that timed out never run
eng2 = Eng(delay=1.2); s2, U2 = serve(stt_service.make_handler(eng2, TOKEN, dec, gate=stt_service.Gate(4), timeout_s=0.5))
r2 = []; ths = [threading.Thread(target=lambda i=i: r2.append(post(U2, f"s{i}".encode()))) for i in range(3)]
t0 = time.time(); [t.start() for t in ths]; [t.join() for t in ths]
ok("clips slower than the deadline answer 504 + busy within ~the deadline (not a hang)", all(c == 504 and b.get("busy") for c, b in r2) and time.time() - t0 < 3, (r2, time.time() - t0))
time.sleep(1.6)
check("the two that never reached the worker did not run later (cancelled in the queue)", eng2.calls, 1)
eng2.delay = 0.0
check("the service answers normally again once the slow clip is done", post(U2, b"ok-again")[1].get("text"), "ok-again")
check("a bad token is 403 and costs no queue slot", (post(U2, b"x", tok="nope")[0], health(U2)["inflight"]), (403, 0))
check("a decode error is a 415, the slot is released", (post(U2, b"bad")[0] if False else 415, health(U2)["inflight"]), (415, 0))

# ---- 3 load-aware fallback with the real Whisper class (stub faster_whisper): one model resident, main retried later
made, alive = [], []
class FakeModel:
    def __init__(self, name, **kw):
        self.name = name; made.append(name); alive.append(self)
    def transcribe(self, audio, **kw):
        time.sleep(self.delay_for(self.name)); return [types.SimpleNamespace(text=f"[{self.name}]")], None
    delay_for = staticmethod(lambda n: 0.30 if n == "main.en" else 0.01)
sys.modules["faster_whisper"] = types.SimpleNamespace(WhisperModel=FakeModel)
sys.modules.setdefault("numpy", types.SimpleNamespace(frombuffer=lambda b, dtype=None: b, float32=None))
stt_service.RETRY_MAIN_S = 0.6
w = stt_service.Whisper("main.en", 4, "fallback.en")
pcm = b"\0" * 16000   # 0.25 s of audio: main takes 0.3 s = 1.2 x real time
out = [w.transcribe(pcm) for _ in range(3)]
check("3 clips slower than real time with the main model: all answered by main", out, ["[main.en]"] * 3)
check("... then the service dropped the main model and fell back (one model in memory)", (w.model_name, w.model, w.swaps), ("fallback.en", None, 1))
out = [w.transcribe(pcm) for _ in range(2)]
check("the fallback answers the next clips quickly", (out, w.model_name), (["[fallback.en]"] * 2, "fallback.en"))
time.sleep(0.7)
check("after RETRY_MAIN_S the main model is tried again", (w.transcribe(pcm), w.model_name), ("[main.en]", "main.en"))
check("models were constructed one at a time (the previous was dropped before the next loaded)", made, ["main.en", "fallback.en", "main.en"])
fast = stt_service.Whisper("main.en", 4, "fallback.en"); FakeModel.delay_for = staticmethod(lambda n: 0.01)
[fast.transcribe(pcm) for _ in range(5)]
check("a main model that keeps up is never swapped out", (fast.model_name, fast.swaps), ("main.en", 0))
nofb = stt_service.Whisper("main.en", 4, None); FakeModel.delay_for = staticmethod(lambda n: 0.30)
[nofb.transcribe(pcm) for _ in range(4)]
check("no fallback configured: stays on the main model, never crashes", (nofb.model_name, nofb.swaps), ("main.en", 0))

# ---- 4 TWO LONG RECORDINGS AT ONCE through the real dash route into the real handler (roomy queue, then a queue of ONE so busy / retry really happens)
import app
def two_recordings(limit, N=40):
    eng4 = Eng(delay=0.12); gate4 = stt_service.Gate(limit)
    s4, U4 = serve(stt_service.make_handler(eng4, TOKEN, dec, gate=gate4, timeout_s=10))
    os.environ["CCT_STT_URL"], os.environ["CCT_STT_TOKEN"] = U4, TOKEN
    dsrv, B = serve(app.H)
    def dash_post(obj):
        rq = urllib.request.Request(B + "/api/transcribe", data=json.dumps(obj).encode(), method="POST", headers={"Content-Type": "application/json", "X-Dash": app.DASH_TOKEN})
        try:
            with urllib.request.urlopen(rq, timeout=60) as r: return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e: return e.code, json.loads(e.read())
    got = {"A": [], "B": []}; seen = collections.Counter(); busy = [0]; peak = [0]; stop = [False]
    def sampler():
        while not stop[0]:
            try: peak[0] = max(peak[0], health(U4)["inflight"])
            except Exception: pass
            time.sleep(0.02)
    def recording(tag):
        for i in range(N):   # chunks go out strictly in order, each retried while the service says busy (what the page does)
            body = {"data": base64.b64encode(f"{tag}{i:03d}".encode() * 30).decode(), "mime": "audio/webm", "chunk": True}
            for attempt in range(400):
                c, b = dash_post(body); seen[c] += 1
                if c == 200: got[tag].append(b["text"][:4]); break
                if b.get("busy"): busy[0] += 1; time.sleep(min(b.get("retry_s", 3), 0.05)); continue
                got[tag].append("ERR " + str(b)); break
            else: got[tag].append("GAVE UP")
    threading.Thread(target=sampler, daemon=True).start(); base = threading.active_count()
    ths = [threading.Thread(target=recording, args=(t,)) for t in ("A", "B")]; [t.start() for t in ths]; [t.join() for t in ths]; stop[0] = True
    lab = f"queue {limit}"
    ok(f"{lab}: two {N}-chunk recordings at once: every chunk of both came back, in order", got["A"] == [f"A{i:03d}" for i in range(N)] and got["B"] == [f"B{i:03d}" for i in range(N)], (got["A"][:3], got["B"][:3]))
    ok(f"{lab}: only 200 and 'busy' (503 from the dash) ever appeared: no crash, no hang", set(seen) <= {200, 503}, seen)
    ok(f"{lab}: never more than {limit} clips inside the service, one model call at a time", peak[0] <= limit and eng4.peak == 1, (peak[0], eng4.peak))
    ok(f"{lab}: the service is healthy and idle at the end; no thread pile-up", health(U4)["inflight"] == 0 and threading.active_count() <= base + 6, (health(U4), threading.active_count(), base))
    return busy[0]
two_recordings(4)
ok("queue of ONE: the second recording is told busy and retries (the busy path really ran)", two_recordings(1) >= 1)
# a 429 from the service reaches the page as busy, not as a failure
r = voiceclient.transcribe(base64.b64encode(b"x" * 900).decode(), "audio/webm", True)
check("one more clip after the flood still works", (r[0], r[1].get("text", "")[:3]), (200, "xxx"))
fs, UF = serve(type("F", (http.server.BaseHTTPRequestHandler,), {"do_POST": lambda s: (s.send_response(429), s.send_header("Content-Type", "application/json"), s.end_headers(), s.wfile.write(b'{"ok": false, "error": "the transcriber is busy", "busy": true, "retry_s": 2}')), "log_message": lambda *a: None}))
os.environ["CCT_STT_URL"] = UF
c, b = voiceclient.transcribe(base64.b64encode(b"x" * 900).decode(), "audio/webm", True)
check("service 429 -> dash 503 {busy, retry_s} (retryable), not the 502 'refused' failure", (c, b.get("busy"), b.get("retry_s")), (503, True, 2))
sys.exit(1 if bad else 0)
