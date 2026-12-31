#!/usr/bin/env python3
"""The voice choices in the dash: POST /api/voice-prefs and GET /api/voice on the real handler, then the page (the "voice…" dialog, the preview and the read-aloud speed).
The speech service is a stand-in: nothing is spoken and nothing is sent. Run: python3 tests/_bootstrap.py tests/test_voice_prefs.py"""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # noqa: F401  (isolate the host profile/DB before importing the app)
import http.client, http.server, json, os, subprocess, sys, tempfile, threading
TMP = tempfile.mkdtemp()
os.environ["CCT_DASH_VOICE"] = os.path.join(TMP, "none.json")
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
import app
import _check
from _check import check
app.own_addrs(); app.ts_self()
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
HOST = f"127.0.0.1:{srv.server_address[1]}"


def call(method, path, body=None, token=True):
    c = http.client.HTTPConnection(*srv.server_address, timeout=20)
    c.request(method, path, body=None if body is None else json.dumps(body), headers={"Host": HOST, "Content-Type": "application/json", **({"X-Dash": app.DASH_TOKEN} if token else {})})
    r = c.getresponse(); b = r.read(); c.close()
    try: return r.status, json.loads(b)
    except ValueError: return r.status, None


check("the defaults come with the voice status", call("GET", "/api/voice") == (200, {"ok": True, "enabled": False, "speed": "1", "style": "usual"}))
check("no page token -> 403, nothing saved", call("POST", "/api/voice-prefs", {"speed": "1.5"}, token=False)[0] == 403 and call("GET", "/api/voice")[1]["speed"] == "1")
check("a listed value is saved", call("POST", "/api/voice-prefs", {"speed": "1.5"}) == (200, {"ok": True, "speed": "1.5", "style": "usual"}))
check("and is what the next device reads", call("GET", "/api/voice")[1]["speed"] == "1.5")
check("an unknown value -> 400", call("POST", "/api/voice-prefs", {"style": "loud"})[0] == 400)
srv.shutdown()

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(1 if _check.bad else 0)
from _voicepage import Dash, fresh, J
PORT = free_port()
fix = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
SAID, SAVED, PREF = [], [], {"speed": "1.3", "style": "usual"}
WAV = "UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQAAAAA="


def voice(r): r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, "enabled": True, **PREF}))


def prefs(r):
    req = json.loads(r.request.post_data); SAVED.append(req)
    if req.get("speed") == "0.8": return r.fulfill(status=500, content_type=J, body=json.dumps({"ok": False, "error": "disk full"}))
    PREF.update(req); r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, **PREF}))


def speak(r):
    SAID.append(json.loads(r.request.post_data)["text"]); r.fulfill(status=200, content_type=J, body=json.dumps({"ok": True, "data": WAV, "mime": "audio/wav"}))


try:
    with sync_playwright() as p:
        b = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        for label, opts in (("desktop", {"viewport": {"width": 1300, "height": 900}}), ("phone", p.devices["iPhone 14"])):
            PREF.update(speed="1.3", style="usual"); SAID.clear(); SAVED.clear(); errs = []
            DS = Dash(); ctx = b.new_context(**opts); pg = DS.page(ctx, errs)
            pg.route("**/api/voice", voice); pg.route("**/api/voice-prefs", prefs); pg.route("**/api/speak", speak)
            pg.add_init_script("window.__rates=[];HTMLMediaElement.prototype.play=function(){window.__rates.push([this.playbackRate,this.defaultPlaybackRate]);return Promise.resolve()}")
            fresh(pg, PORT)
            pg.click(".cw.full .cwmenu")
            pg.click(".cw.full .cwvpref")
            check(f"{label}: the dialog shows the saved speed", pg.input_value("#vpref .vpspeed") == "1.3")
            check(f"{label}: no call plugin, no call style picker", pg.is_hidden("#vpref .vpcall") and pg.is_visible("#vpref .vpread"))
            pg.click("#vpref .vpplay"); pg.wait_for_function("window.__rates.length>0")
            check(f"{label}: the preview is spoken at that speed", SAID == ["The build passed. Two agents are waiting for you."] and pg.evaluate("window.__rates[0]") == [1.3, 1.3])
            pg.select_option("#vpref .vpspeed", "1.5"); pg.wait_for_function("document.querySelector('#vpref .vpnote').textContent==='saved'")
            check(f"{label}: a change is saved, that key only", SAVED == [{"speed": "1.5"}])
            pg.select_option("#vpref .vpspeed", "0.8"); pg.wait_for_function("document.querySelector('#vpref .vpnote').textContent.startsWith('not saved')")
            check(f"{label}: a failed save is said and the picker goes back", pg.input_value("#vpref .vpspeed") == "1.5" and "disk full" in pg.inner_text("#vpref .vpnote"))
            pg.evaluate("window.__rates=[];CALL.on=true;CALL.name='alpha-dev-1';callSpeak('alpha-dev-1','hi')"); pg.wait_for_function("window.__rates.length>0")
            check(f"{label}: a reply is read aloud at the chosen speed", pg.evaluate("window.__rates[0]") == [1.5, 1.5])
            pg.evaluate("CALL.on=false;DASH_ROUTES.push('/api/calls/state');vpFill(document.getElementById('vpref'))")
            pg.select_option("#vpref .vpstyle", "brief"); pg.wait_for_function("document.querySelector('#vpref .vpnote').textContent.includes('next call')")
            check(f"{label}: the style is saved and its sample shown", SAVED[-1] == {"style": "brief"} and "Two wait" in pg.inner_text("#vpref .vpsample"))
            pg.click("#vpref form button")
            check(f"{label}: close closes", pg.is_hidden("#vpref"))
            check(f"{label}: no page errors", not page_errors(errs), page_errors(errs)[:3]); ctx.close()
        b.close()
finally:
    fix.terminate()
sys.exit(1 if _check.bad else 0)
