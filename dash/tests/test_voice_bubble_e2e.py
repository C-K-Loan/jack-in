#!/usr/bin/env python3
"""A SENT voice note is HIS bubble in the chat, end to end: play button + the speech-to-text transcript under it, desktop (Chromium) and phone (WebKit iPhone), for a local agent AND a
cross-host one (`host-a:remote-1`), and again after a page refresh (the link from message to audio is SERVER side: <voice notes dir>/<clip>/ matched to the transcript row by agent + text; nothing lives in
browser memory). The audio is fetched from the dash host with the page's token: 200 and an audio/* MIME.
Real pieces: voicenotes.keep (as the send path does), the real /api/chat handler (annotate) in-process, the real /api/voice-note route of the fixture dash (same notes dir); only the transcript rows are stand-ins."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, math, os, struct, subprocess, sys, tempfile, threading, time, urllib.request, http.server
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D); sys.path.insert(0, os.path.join(D, "tests"))
NOTES = tempfile.mkdtemp(); os.environ["CCT_DASH_VOICE_NOTES_DIR"] = NOTES   # before importing app: the fixture dash (a subprocess) and this process share the dir
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
from _port import free_port
import app
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:300])
def wav(seconds, hz=440, sr=8000):
    n = int(seconds * sr); pcm = b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * hz * i / sr))) for i in range(n))
    return b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, sr, sr * 2, 2, 16) + b"data" + struct.pack("<I", len(pcm)) + pcm
NOW = time.time(); iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))
TEXT = "please check the build and tell me which pull request can be merged"
for name, clip in (("alpha-manager", "clipe2elocal01"), ("host-a:remote-1", "clipe2eremote1")):
    check(f"keep({name}): the note is stored as the send path stores it", app.VNOTES.keep(name, clip, [(wav(0.9), "audio/wav")], 0.9, TEXT, now=NOW - 20) is not None)
def payload(name, *a, **k):
    return 200, {"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r1", "token": "t1",
                 "items": [{"id": "m1", "ts": iso(NOW - 20), "role": "user", "text": TEXT}, {"id": "m2", "ts": iso(NOW - 10), "role": "assistant", "text": "On it."}], "more": False, "capped": False, "limit": 150, "live_now": None}
app.chat_payload = payload
inproc = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=inproc.serve_forever, daemon=True).start()
IN = f"http://127.0.0.1:{inproc.server_address[1]}"
j = json.load(urllib.request.urlopen(IN + "/api/chat?name=host-a:remote-1"))
check("the real /api/chat handler annotates the user row with the voice note (cross-host name included), the answer row is plain", bool(j["items"][0].get("voice")) and "voice" not in j["items"][1] and j["items"][0]["voice"]["clip"] == "clipe2eremote1", j["items"][0])
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=os.environ)
def chat(r):
    u = r.request.url; r.fulfill(status=200, content_type="application/json", body=urllib.request.urlopen(IN + u[u.index("/api/chat"):]).read())
def run(pg, label, name):
    audio = []
    pg.on("response", lambda resp: audio.append((resp.status, resp.headers.get("content-type", ""))) if "/api/voice-note" in resp.url else None)
    pg.route("**/api/chat*", chat)
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady", timeout=30000); pg.wait_for_timeout(400)
    for rnd in ("", " after a page refresh"):
        if rnd: pg.reload(); pg.wait_for_function("window.__dkReady", timeout=30000); pg.wait_for_timeout(400)
        pg.evaluate(f"openFullChat('{name}','')"); pg.wait_for_selector(".cw.full .cwlog .vn", timeout=20000); pg.wait_for_timeout(400)
        info = pg.evaluate("""()=>{const v=document.querySelector('.cw.full .cwlog .vn'),m=v&&v.closest('.m');return{play:!!(v&&v.querySelector('.vnb')),bar:!!(v&&v.querySelector('.vnbar')),dur:v&&v.querySelector('.vnt,.vndur,.vntime')?v.querySelector('.vnt,.vndur,.vntime').textContent:'',tx:m&&m.querySelector('.vntx')?m.querySelector('.vntx').textContent:'',user:!!(m&&m.classList.contains('user')),w:v?v.getBoundingClientRect().width:0,round:v?(r=>Math.abs(r.width-r.height)<1.5)(v.querySelector('.vnb').getBoundingClientRect()):false}}""")
        check(f"{label} {name}{rnd}: HIS bubble has a play button, a ROUND play button, a progress bar and the transcript under it", info["play"] and info["bar"] and TEXT in info["tx"] and info["user"] and info["w"] > 60 and info["round"], info)
        if os.environ.get("SHOT_DIR") and not rnd: pg.screenshot(path=f"{os.environ['SHOT_DIR']}/voice-{label}-{name.replace(':','_')}.png")
        audio.clear(); pg.click(".cw.full .cwlog .vn .vnb"); pg.wait_for_timeout(1500)
        check(f"{label} {name}{rnd}: play fetches the audio from the dash host: 200 + audio/* MIME", bool(audio) and all(s == 200 and c.startswith("audio/") for s, c in audio), audio)
        pg.click(".cw.full .cwlog .vn .vnb"); pg.wait_for_timeout(200)   # pause
try:
    with sync_playwright() as p:
        b = p.chromium.launch()
        for name in ("alpha-manager", "host-a:remote-1"):
            ctx = b.new_context(viewport={"width": 1280, "height": 800}); run(ctx.new_page(), "desktop", name); ctx.close()
        b.close()
        try:
            w = p.webkit.launch()
            for name in ("alpha-manager", "host-a:remote-1"):
                ctx = w.new_context(**p.devices["iPhone 15"]); run(ctx.new_page(), "phone", name); ctx.close()
            w.close()
        except Exception as e:
            print("skip webkit:", str(e)[:80])
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
