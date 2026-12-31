"""The dash text "screen" view of a chat: a plain http/https URL in the pane text becomes a link (new tab, noopener noreferrer, the visible text and the title are the real URL); every other scheme
(javascript:, file:, data:) and any HTML in the text stays plain text. Fixtures only; `cct send` is a fake."""
from _pageerr import page_errors
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import _t
import http.server, os, sys, tempfile, threading, time, types, subprocess
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
check = _t.checker("pl", width=84, cut=210)
now = int(time.time())
row = {"name": "qbot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-qbot", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-c", "ram_mb": 10, "procs": 1, "junk": False,
       "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
d = tempfile.mkdtemp(); app.SENDLOG = os.path.join(d, "sends.jsonl"); app.DOCK_FILE = os.path.join(d, "dock.json"); app.UPLOAD_DIR = os.path.join(d, "up")
app.REPORT_DIR = os.path.join(d, "reports"); os.makedirs(app.REPORT_DIR)
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"qbot": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {"qbot": {**row}}
app.agent_queued = lambda n: 0
app.SENDQ_ON = False
app._remote_hosts = lambda: []
app.subprocess = types.SimpleNamespace(run=lambda cmd, **k: types.SimpleNamespace(returncode=0, stdout="", stderr=""), TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
TARGET = "https://example.com/docs/page?a=1&b=2"
TEXT = (f"see {TARGET}, then (http://example.org/x_(y)). Not links: javascript:alert(1) file:///etc/hosts data:text/html,hi\n"
        "[md](javascript:alert(2)) <img src=x onerror=alert(3)> ftp://example.net/f <b>bold</b>\n"
        f"next https://example.com/end.")
app.chat_payload = lambda name, *a, **k: (200, {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "pane", "text": TEXT, "token": "t", "rev": "r",
                                                "items": [], "more": False, "live_now": None, "sendq": 0, "queued": 0})
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)

def run_one(p, kind, phone):
    label = f"{kind} {'phone' if phone else 'desktop'}"
    br = getattr(p, kind).launch(); ctx = br.new_context(viewport={"width": 390, "height": 800} if phone else {"width": 1300, "height": 900}, has_touch=phone)
    # every opened page is answered by a fixture page: nothing leaves the machine
    ctx.route("**/*", lambda route: route.fulfill(body="<title>t</title>ok", content_type="text/html") if not route.request.url.startswith(B) else route.continue_())
    pg = ctx.new_page(); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/agent/qbot"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=30000)
    pg.evaluate("document.querySelector('.cw.full [data-a=pane]').click()")   # the button sits in a hidden menu; pg.wait_for_function("document.querySelector('.cwpane a')", timeout=15000)
    links = pg.evaluate("[...document.querySelectorAll('.cwpane a')].map(a=>({t:a.textContent,h:a.href,title:a.title,tg:a.target,rel:a.rel}))")
    check(f"{label}: only the three http(s) URLs became links, trailing punctuation left out", [x["t"] for x in links],
          [TARGET, "http://example.org/x_(y)", "https://example.com/end"])
    check(f"{label}: each link shows its real URL, opens a new tab with noopener noreferrer", all(x["title"] == x["h"] and x["tg"] == "_blank" and x["rel"] == "noopener noreferrer" for x in links), True)
    check(f"{label}: the text is unchanged (links are text, nothing is HTML)", pg.evaluate("document.querySelector('.cwpane').textContent"), TEXT)
    check(f"{label}: html and other schemes stay plain text", pg.evaluate("[document.querySelectorAll('.cwpane img,.cwpane b').length, document.querySelectorAll('.cwpane *').length]"), [0, 3])
    with ctx.expect_page() as np:
        (pg.tap if phone else pg.click)(".cwpane a")
    new = np.value; new.wait_for_load_state()
    check(f"{label}: a click opens a NEW tab with the right URL", new.url, TARGET)
    check(f"{label}: the new tab has no opener", new.evaluate("window.opener"), None)
    check(f"{label}: the dash page itself did not navigate", pg.url.startswith(B), True)
    check(f"{label}: no page errors", not page_errors(errs))
    br.close()
with sync_playwright() as p:
    for kind in ("chromium", "webkit"):
        for phone in (False, True): run_one(p, kind, phone)
check.finish()
