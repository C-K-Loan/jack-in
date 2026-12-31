#!/usr/bin/env python3
"""Pre-wake on typing (revive bench M34: ~2 s of a revive overlap USER's typing): the page asks /api/prewake on the FIRST keystroke in the composer of a dormant agent that a send would wake; never on open or focus
(opening is read-only), never for an agent USER stopped (parked), once per chat view. Server: resumes it detached with NO message, skips running / stopped / unknown agents, a cooldown, bad names, scripts.
Server half: prewake() with a fake `cct`. Browser half: Chromium desktop, /api/chat and /api/prewake mocked (nothing is resumed)."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, threading, time, types
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
CALLS = []
done = threading.Event()
def fake_cct(args, timeout):
    CALLS.append(list(args)); done.set(); return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app._cct = fake_cct
rows = {"dormant-a": {"name": "dormant-a", "state": "dormant"}, "live-b": {"name": "live-b", "state": "live"}, "stopped-c": {"name": "stopped-c", "state": "dormant"},
        "host-c:far": {"name": "host-c:far", "remote": True, "state": "dormant"}}
app.known_rows = lambda: rows
app.tmux_sessions = lambda: {"live-b": 1}
app._norevive_names = lambda: {"stopped-c"}
app.host_down = lambda n: None
c, r = app.prewake("dormant-a")
check("a dormant agent: 202, started", (c, r["started"]), (202, True))
done.wait(3); check("... it ran `cct dormant-a --detach` and nothing else (no message)", CALLS, [["dormant-a", "--detach"]])
c, r = app.prewake("dormant-a")
check("a second keystroke burst inside the cooldown does not start another", (c, r["started"], len(CALLS)), (200, False, 1))
check("a running agent is left alone", app.prewake("live-b")[1]["started"], False)
check("an agent USER stopped here is not revived (its message would be parked)", app.prewake("stopped-c")[1]["started"], False)
app._norevive_names = lambda: None
check("an unreadable stop list: nobody local is revived, and no error", ["stopped" in app.prewake(n)[1]["why"] for n in ("dormant-a", "stopped-c")], [True, True])
app._norevive_names = lambda: set()
app._cct_human_stopped = lambda name, rows=None: name == "stopped-c"
check("an agent stopped in a terminal (cct's own mark) is not revived", (app.prewake("stopped-c")[1]["started"], "stopped" in app.prewake("stopped-c")[1]["why"], len(CALLS)), (False, True, 1))
check("an unknown name is a 404, a bad one a 400", (app.prewake("nope")[0], app.prewake("a b/c")[0], app.prewake(None)[0]), (404, 400, 400))
app.host_down = lambda n: "host did not answer"
check("a remote agent whose host is down is not tried", app.prewake("host-c:far")[1]["started"], False)
app.host_down = lambda n: None
c, r = app.prewake("host-c:far"); time.sleep(0.2)
check("a dormant remote host:name is pre-woken too", (c, r["started"], CALLS[-1]), (202, True, ["host-c:far", "--detach"]))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser: no playwright"); sys.exit(1 if bad else 0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
POSTS = []
MODE = {"asleep": True, "park": False}
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    body = {"name": name, "engine": "claude", "live": False, "can_send": False, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t",
            "items": [], "more": False, "capped": False, "limit": 150, "live_now": None, "wakes_on_send": MODE["asleep"]}
    r.fulfill(status=200, content_type="application/json", body=json.dumps(body))
def prewake_route(r):
    POSTS.append(json.loads(r.request.post_data or "{}")); r.fulfill(status=202, content_type="application/json", body='{"ok":true,"started":true}')
def open_chat(pg):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(800)
    pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(1500)
try:
    with sync_playwright() as p:
        br = p.chromium.launch(); ctx = br.new_context(viewport={"width": 1300, "height": 900}); ctx.route("**/api/chat?*", chat_route); ctx.route("**/api/prewake", prewake_route); pg = ctx.new_page()
        open_chat(pg)
        pg.click(".cw.full .cwin textarea"); pg.wait_for_timeout(500)
        check("opening a dormant chat and focusing the box pre-wakes NOTHING", POSTS, [])
        pg.keyboard.type("h"); pg.wait_for_timeout(500)
        check("the first keystroke asks for a pre-wake of THAT agent", POSTS, [{"name": "alpha-manager"}])
        pg.keyboard.type("ello there"); pg.wait_for_timeout(500)
        check("more typing asks no more (once per chat view)", len(POSTS), 1)
        MODE["asleep"] = False; POSTS.clear(); open_chat(pg)
        pg.click(".cw.full .cwin textarea"); pg.keyboard.type("hi"); pg.wait_for_timeout(500)
        check("an agent a send would NOT wake (stopped / parked): typing asks nothing", POSTS, [])
        br.close()
finally:
    srv.terminate()
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
