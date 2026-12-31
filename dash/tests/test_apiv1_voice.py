#!/usr/bin/env python3
"""/api/v1/voice (A7): m4a and ogg/opus upload, transcript stubbed, the clip kept and served by the media route, size cap, 401, 415, bad chat.
Fixtures are made with ffmpeg in the test (the case is skipped with a message when ffmpeg or the encoder is missing). Run: python3 tests/_bootstrap.py tests/test_apiv1_voice.py"""
import _bootstrap  # noqa: F401
import http.client, http.server, json, os, shutil, subprocess, sys, tempfile, threading
TMP = tempfile.mkdtemp()  # every store path is set BEFORE the dash is imported
os.environ.update(CCT_DASH_DEVICES=os.path.join(TMP, "dev.json"), CCT_DASH_CHAT_PREFS=os.path.join(TMP, "prefs.json"), CCT_DASH_UPLOADS=os.path.join(TMP, "up"),
                  CCT_DASH_FAVS=os.path.join(TMP, "favs.json"), CCT_DASH_DOCK=os.path.join(TMP, "dock.json"), CCT_DASH_VOICE=os.path.join(TMP, "none.json"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, apiv1, voiceclient, voicenotes

app.VNOTES = voicenotes.VoiceNotes(os.path.join(TMP, "vn"))
app.known_rows = lambda: {"c": {"name": "c"}}
app._remote_hosts = lambda: ["host-a-os"]
app.own_addrs(); app.ts_self()
SEEN = []
RES = [200, {"ok": True, "text": "hello from the phone", "audio_s": 1.04, "ms": 100, "pieces": 1}]
def transcribe(data, mime, chunk=False, preview=False):
    SEEN.append((base64_len(data), mime)); return RES[0], RES[1]
def base64_len(d): import base64; return len(base64.b64decode(d))
voiceclient.transcribe = transcribe
def make(ext, codec):
    if not shutil.which("ffmpeg"): print(f"SKIP {ext}: ffmpeg not installed"); return None
    p = os.path.join(TMP, "tone." + ext)
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", codec, p], capture_output=True)
    if r.returncode or not os.path.getsize(p): print(f"SKIP {ext}: ffmpeg cannot encode {codec} here"); return None
    return open(p, "rb").read()

FIX = {ext: make(ext, codec) for ext, codec in (("m4a", "aac"), ("ogg", "libopus"), ("webm", "libopus"))}  # made BEFORE the subprocess guard below
def boom(*a, **k): raise AssertionError("subprocess in the voice path: %r" % (a[:1],))
app.subprocess.run = boom; app.subprocess.Popen = boom

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]; HOST = f"127.0.0.1:{PORT}"
B = "----cctboundary7"
def multipart(parts):
    out = b""
    for name, data, ctype, fname in parts:
        out += f"--{B}\r\nContent-Disposition: form-data; name=\"{name}\"" .encode() + (f"; filename=\"{fname}\"".encode() if fname else b"") + b"\r\n"
        out += (f"Content-Type: {ctype}\r\n".encode() if ctype else b"") + b"\r\n" + data + b"\r\n"
    return out + f"--{B}--\r\n".encode()
def post(body, headers=None, ctype=f"multipart/form-data; boundary={B}"):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=20)
    c.request("POST", "/api/v1/voice", body=body, headers={"Host": HOST, "Content-Type": ctype, **(headers or {})})
    r = c.getresponse(); b = r.read(); c.close()
    try: return r.status, json.loads(b)
    except ValueError: return r.status, None
def get(path, headers):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10); c.request("GET", path, headers={"Host": HOST, **headers}); r = c.getresponse(); b = r.read(); c.close(); return r.status, b, r.getheader("Content-Type")
code = apiv1.new_code()["code"]
c = http.client.HTTPConnection("127.0.0.1", PORT); c.request("POST", "/api/v1/pair", body=json.dumps({"code": code, "platform": "ios", "device_name": "t"}), headers={"Host": HOST, "Content-Type": "application/json"})
AUTH = {"Authorization": "Bearer " + json.loads(c.getresponse().read())["token"]}
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:72} -> {got!r}" + ("" if ok else f" expected {want!r}"))

check("no bearer -> 401", post(multipart([("file", b"x", "audio/mp4", "a.m4a")]))[0], 401)
for ext, codec, mime in (("m4a", "aac", "audio/mp4"), ("ogg", "libopus", "audio/ogg"), ("webm", "libopus", "audio/webm")):
    data = FIX[ext]
    if data is None: continue
    SEEN.clear()
    st, j = post(multipart([("file", data, mime, "rec." + ext), ("chat", b"c", None, None)]), AUTH)
    check(f"{mime}: 200 with clip, transcript, duration_s", (st, sorted(j), j["transcript"], j["duration_s"]), (200, ["clip", "duration_s", "transcript"], "hello from the phone", 1.0))
    check(f"{mime}: the recording's own bytes and type went to the transcriber (no conversion)", SEEN, [(len(data), mime)])
    st, body, ct = get(f"/api/v1/media/vn-{j['clip']}-0", AUTH)
    check(f"{mime}: the kept clip is served by GET media (same bytes, same type)", (st, body == data, ct), (200, True, mime))
    check(f"{mime}: kept as a note for the chat, no text yet (review before send)", (app.VNOTES.notes[j["clip"]]["name"], app.VNOTES.notes[j["clip"]]["text"]), ("c", None))
    check(f"{mime}: a later send links it (VNOTES.sent)", app.VNOTES.sent("c", [j["clip"]], "hello from the phone"), True)
# without ffmpeg fixtures the plumbing is still covered with plain bytes
SEEN.clear(); st, j = post(multipart([("file", b"\x00fakeaudio" * 50, "audio/mp4", "a.m4a")]), AUTH)
check("plain bytes labelled audio/mp4 -> 200 (the service judges the audio)", (st, bool(j and j.get("clip"))), (200, True))
check("no chat field -> 200, kept under an empty chat name", app.VNOTES.notes[j["clip"]]["name"], "")
check("unknown chat -> 404, nothing kept", (post(multipart([("file", b"abc", "audio/mp4", "a.m4a"), ("chat", b"nope", None, None)]), AUTH)[0], len(app.VNOTES.notes)), (404, len(app.VNOTES.notes)))
st, j = post(multipart([("file", b"abc" * 20, "audio/mp4", "a.m4a"), ("chat", b"host-a-os:far", None, None)]), AUTH)
check("a remote chat (host:name, host known) -> 200", st, 200)
check("a remote chat: VNOTES.sent links the note kept under its name", (app.VNOTES.notes[j["clip"]]["name"], app.VNOTES.sent("host-a-os:far", [j["clip"]], "said far away")), ("host-a-os:far", True))
check("a remote chat on an unknown host -> 404", post(multipart([("file", b"abc", "audio/mp4", "a.m4a"), ("chat", b"nohost:far", None, None)]), AUTH)[0], 404)
check("a bad chat name -> 404", post(multipart([("file", b"abc", "audio/mp4", "a.m4a"), ("chat", b"../x", None, None)]), AUTH)[0], 404)
check("image/png -> 415", post(multipart([("file", b"\x89PNG", "image/png", "a.png")]), AUTH)[0], 415)
check("application/octet-stream -> 415", post(multipart([("file", b"abc", "application/octet-stream", "a.bin")]), AUTH)[0], 415)
check("missing file field -> 400", post(multipart([("chat", b"c", None, None)]), AUTH)[0], 400)
check("empty file -> 400", post(multipart([("file", b"", "audio/mp4", "a.m4a")]), AUTH)[0], 400)
check("not multipart -> 400", post(b"{}", AUTH, ctype="application/json")[0], 400)
# size cap from Content-Length, before the body is read
old = voiceclient.VOICE_MAX; voiceclient.VOICE_MAX = 1000
import socket
s = socket.create_connection(("127.0.0.1", PORT)); s.settimeout(10)
s.sendall(f"POST /api/v1/voice HTTP/1.1\r\nHost: {HOST}\r\nAuthorization: {AUTH['Authorization']}\r\nContent-Type: multipart/form-data; boundary={B}\r\nContent-Length: {1000 + 70000}\r\n\r\n".encode())
resp = s.recv(4096).decode(); s.close()
check("over the cap by Content-Length -> 413 without sending the body", resp.split(" ", 2)[1], "413")
check("a body over the cap -> 413", post(multipart([("file", b"x" * 1200, "audio/mp4", "a.m4a")]), AUTH)[0], 413)
voiceclient.VOICE_MAX = old
# transcriber errors
RES[:] = [503, {"ok": False, "error": "voice is not set up on this dashboard"}]; n = len(app.VNOTES.notes)
check("voice not set up -> 503, nothing kept", (post(multipart([("file", b"abc", "audio/mp4", "a.m4a")]), AUTH)[0], len(app.VNOTES.notes) == n), (503, True))
RES[:] = [502, {"ok": False, "error": "the transcriber did not answer"}]
check("transcriber down -> 502", post(multipart([("file", b"abc", "audio/mp4", "a.m4a")]), AUTH)[0], 502)
RES[:] = [413, {"ok": False, "error": "too long", "too_long": True}]
check("recording too long for the service -> 413", post(multipart([("file", b"abc", "audio/mp4", "a.m4a")]), AUTH)[0], 413)
check("GET -> 405", (lambda c: (c.request("GET", "/api/v1/voice", headers={"Host": HOST, **AUTH}), c.getresponse().status)[1])(http.client.HTTPConnection("127.0.0.1", PORT)), 405)
print("\nFAILED" if bad else "\nall ok", bad)
sys.exit(1 if bad else 0)
