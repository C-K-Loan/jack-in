#!/usr/bin/env python3
"""M18 in a real browser: ten messages typed into the send box are all accepted at once (202, chips say "queued: N ahead"), the page never waits for one
delivery before posting the next, and they are delivered in order. `cct send` is a fake that takes 0.4 s each. Skips without playwright (host-c has it in ~/.venvs/aw-viewer)."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, os, subprocess, sys, threading, time, types
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
row = {"name": "qbot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10,
       "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"qbot": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {"qbot": {"name": "qbot", "engine": "claude", "mapping_uuid": "u-q"}}
app.SENDQ_ON = False
order = []
hold = threading.Event()   # delivery waits on this until the page checks are done: a loaded box can no longer let the queue drain before we look
def run(cmd, **k):
    if cmd[:2] == ["cct", "send"] or cmd[:3] == ["cct", "send", "--fast"]:
        hold.wait(60); time.sleep(0.05); order.append(cmd[-1])
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
app.chat_payload = lambda *a, **k: (200, {"name": "qbot", "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "token": "t", "rev": "r", "items": [], "more": False, "live_now": None, "sendq": app.send_queue_depth("qbot"), "queued": 2})
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1300, "height": 900}); errs = []; posts = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.on("response", lambda r: posts.append((time.time(), r.status)) if r.url.endswith("/api/send") else None)
    pg.goto(B + "/agent/qbot?full=1"); pg.wait_for_selector(".cwin textarea", timeout=30000)
    t0 = time.time()
    for i in range(10):
        pg.fill(".cwin textarea", f"m{i}"); pg.press(".cwin textarea", "Enter")
    pg.wait_for_function("document.querySelectorAll('.m.pend').length>=10", timeout=10000)
    end = time.time() + 60   # every POST must have been answered: the sends are posted one after another, so a slow box just takes longer
    while time.time() < end and not (len(posts) >= 10 and len(app._SENDJOBS) >= 10):
        pg.wait_for_timeout(50)   # NOT time.sleep: sync playwright only delivers the page's events (our response listener) while it is driven
    check("ten sends are all accepted (202), none refused", (len(posts), {s for _, s in posts}, len(app._SENDJOBS)), (10, {202}, 10))
    check("nothing has been delivered yet (delivery is held), so the queue is really what the page shows", order, [])
    pg.wait_for_function("document.querySelectorAll('.m.pend .chip').length>=10&&[...document.querySelectorAll('.m.pend .chip')].every(c=>/^(queued|sending)/.test(c.textContent))", timeout=30000)
    txt = [c.inner_text() for c in pg.query_selector_all(".m.pend .chip")]
    check("every message is queued or sending, with its place while it waits", (all(t.startswith(("queued", "sending")) for t in txt), sum("ahead" in t for t in txt) >= 8), (True, True))
    pg.wait_for_function("document.querySelector('.cwq')&&!document.querySelector('.cwq').hidden", timeout=10000)
    check("the queue depth badge shows what is sending and what the agent holds", "queued in the agent" in pg.inner_text(".cwq"), True)
    hold.set()
    pg.wait_for_function("document.querySelectorAll('.m.pend .chip[data-st=ok]').length>=10", timeout=30000)
    check("all ten end as delivered, once each, in the order typed", order, [f"m{i}" for i in range(10)])
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
