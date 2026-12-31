#!/usr/bin/env python3
"""#24 C1: every state-changing POST must carry the page's per-boot token (X-Dash). A local script that knows only the port is
refused; the page, which is served with the token and adds the header in its fetch wrapper, goes through. Unit checks on the
guard, then a throwaway server on port 8799 for the real HTTP shape. Run: python3 tests/test_token.py"""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import http.client, json, os, re, signal, socket, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
os.environ["CCT_DASH_LOCAL_CHECK"] = "off"  # the stub requests have no socket; the local-user check: test_local_user.py
# no real Tailscale, here or in the server below: a stand-in `tailscale` first on PATH that logs the call and fails
FAKE = tempfile.mkdtemp(); TS_LOG = os.path.join(FAKE, "calls")
with open(os.path.join(FAKE, "tailscale"), "w") as fh:
    fh.write(f'#!/bin/sh\necho "$*" >> {TS_LOG}\nexit 1\n')
os.chmod(os.path.join(FAKE, "tailscale"), 0o700)
os.environ["PATH"] = FAKE + os.pathsep + os.environ["PATH"]
import app
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}" + ("" if ok else f"  expected {want!r}"))

class Stub:
    def __init__(s, extra=None, ctype="application/json"):
        s.client_address = ("127.0.0.1", 5555)
        s._h = {"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765", "Content-Type": ctype, **(extra or {})}
        s.headers = s
    def get(s, k, d=""): return s._h.get(k, d)
G = lambda post, **kw: app.H._guard(Stub(**kw), post)
check("the token is 32 hex chars, minted per boot", bool(re.fullmatch(r"[0-9a-f]{32}", app.DASH_TOKEN)), True)
check("a POST with the page's token is allowed", G(True, extra={"X-Dash": app.DASH_TOKEN})[0], True)
check("a POST with NO token is refused", G(True)[0], False)
check("... and the refusal says what to do", "token" in G(True)[1] and "reload" in G(True)[1], True)
check("a POST with a wrong token is refused", G(True, extra={"X-Dash": "0" * 32})[0], False)
check("a POST with a prefix of the token is refused", G(True, extra={"X-Dash": app.DASH_TOKEN[:-1]})[0], False)
check("a GET needs no token (reads are guarded by origin/host only)", G(False)[0], True)
check("the served page carries the token exactly once", app.HTML.count(app.DASH_TOKEN), 1)
check("... and never the placeholder", "__DASH_TOKEN__" in app.HTML, False)
check("the raw page has the placeholder, not a baked token", "__DASH_TOKEN__" in app._HTML_RAW, True)
check("the page's fetch wrapper adds X-Dash to every POST", '"X-Dash":DASH_TOKEN' in app._HTML_RAW and "window.fetch=" in app._HTML_RAW, True)

# the real HTTP shape: a throwaway server, a script without the token, then the page's token
PORT = free_port()
tmp = tempfile.mkdtemp()
env = {**os.environ, "CCT_DASH_PORT": str(PORT), "CCT_DASH_BIND": "loopback", "CCT_DASH_FAVS": f"{tmp}/favs.json"}
proc = subprocess.Popen([sys.executable, os.path.join(HERE, "app.py")], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
def req(method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=60)
    h = {"Host": f"127.0.0.1:{PORT}", "Origin": f"http://127.0.0.1:{PORT}", "Content-Type": "application/json", **(headers or {})}
    h = {key: v for key, v in h.items() if v is not None}  # {"Origin": None} = send no Origin header
    c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
    r = c.getresponse(); data = r.read(); return r.status, data
try:
    for _ in range(60):
        try: socket.create_connection(("127.0.0.1", PORT), timeout=1).close(); break
        except OSError: time.sleep(0.5)
    st, page = req("GET", "/")
    check("GET / is served without a token", st, 200)
    m = re.search(rb'const DASH_TOKEN="([0-9a-f]{32})"', page)
    check("the page carries this boot's token", bool(m), True)
    tok = m.group(1).decode() if m else ""
    check("a scripted POST (same-origin headers, browser-free) without the token is 403", req("POST", "/api/favs", {"favs": []})[0], 403)
    check("the same POST with the page's token goes through", req("POST", "/api/favs", {"favs": []}, {"X-Dash": tok})[0], 200)
    check("a POST with a forged token is 403", req("POST", "/api/favs", {"favs": []}, {"X-Dash": "f" * 32})[0], 403)
    # B11: pinned both ways. No Origin + the page token is allowed (no browser omits Origin cross-origin; the token is the check); null is foreign.
    check("a POST with the page's token and NO Origin header goes through", req("POST", "/api/favs", {"favs": []}, {"X-Dash": tok, "Origin": None})[0], 200)
    check("a POST with no Origin and no token is 403", req("POST", "/api/favs", {"favs": []}, {"Origin": None})[0], 403)
    check("a POST with `Origin: null` is 403 even with the page's token", req("POST", "/api/favs", {"favs": []}, {"X-Dash": tok, "Origin": "null"})[0], 403)
    check("a device override cannot authorize a send", req("POST", "/api/send", {"name": "nobody", "text": "x", "device_override": "desk"})[0], 403)
    check("the device query form has no send route", req("POST", "/api/send?device=desk", {"name": "nobody", "text": "x"}, {"X-Dash": tok})[0], 404)
    st2, body2 = req("POST", "/api/kill", {"name": "nobody"})
    check("kill without the token is refused before anything runs", (st2, json.loads(body2)["ok"]), (403, False))
    st3, page3 = req("GET", "/")
    check("the token is stable for the server's lifetime (every tab shares it)", re.search(rb'const DASH_TOKEN="([0-9a-f]{32})"', page3).group(1).decode(), tok)
    check("the server's `tailscale` calls reached the stand-in, not the real one", os.path.exists(TS_LOG), True)
finally:
    proc.send_signal(signal.SIGTERM); proc.wait(timeout=10)
print("all passed" if not bad else f"FAILED: {bad}")
sys.exit(1 if bad else 0)
