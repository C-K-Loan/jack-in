#!/usr/bin/env python3
"""USER 12-10: on the phone, sent messages 'did not show' in infra-master's chat. One conversation had several transcript files (an old copy in the first account home, the live one in the second) and the chat read
whichever the directory scan listed first: the weeks-old copy. The newest file wins now. End to end on a phone viewport, live-reply stream on: send, the 'you' bubble shows at once and is STILL there after the
next polls and after a reload."""
import _bootstrap  # isolate the host profile/DB before importing the app
from _pageerr import page_errors
import http.server, json, os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CCT_DASH_LIVE_REPLY", "1")
import app
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
import _check
from _check import check
U, NAME = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "abot"
def row(text, ts):
    return json.dumps({"type": "user", "uuid": text, "timestamp": ts, "message": {"role": "user", "content": text}}) + "\n"
d = tempfile.mkdtemp(); homes = [os.path.join(d, "a"), os.path.join(d, "b")]
files = [os.path.join(h, "projects", "p", U + ".jsonl") for h in homes]
for f in files:
    os.makedirs(os.path.dirname(f))
stale, live = files   # the OLD copy sits in the home that is scanned first
open(stale, "w").write(row("old copy", "2026-11-14T00:00:00Z"))
os.utime(stale, (time.time() - 26 * 86400,) * 2)
open(live, "w").write(row("old copy", "2026-11-14T00:00:00Z") + row("newer history", "2026-12-10T10:00:00Z"))
app.HOMES = homes; app._IDX.update(v={}, t=0.0)
check("the newest copy comes first in the index", app.transcript_index()[U] == [live, stale], app.transcript_index().get(U))
now = int(time.time())
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [{"name": NAME, "engine": "claude", "cwd": "/tmp", "mapping_uuid": U, "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-a", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}]}
app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {NAME: 1}
app.known_rows = lambda: {NAME: {"name": NAME, "engine": "claude", "mapping_uuid": U}}
MSG = "did my message arrive"
def send(r):   # delivery itself is not under test: the agent receives it and writes it to the LIVE transcript
    open(live, "a").write(row(MSG, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "rc": 0}))
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.route("**/api/send", send)
    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    pg.evaluate("n=>openFullChat(n)", NAME); pg.wait_for_selector(".cw.full .cwin textarea", timeout=20000)
    mine = "n=>[...document.querySelectorAll('.cw.full .cwlog .m.user')].filter(e=>e.textContent.includes(n)).length"
    def shows(text, t=8000):
        try: pg.wait_for_function(f"n=>({mine})(n)>0", arg=text, timeout=t); return True
        except Exception: return False
    check("the chat shows the live transcript, not the old copy", shows("newer history"))
    pg.fill(".cw.full .cwin textarea", MSG); pg.tap(".cw.full .cwsend")
    check("the 'you' bubble shows at once", shows(MSG, 2000))
    pg.wait_for_timeout(4000)
    check("it is still there after the next polls, exactly once", pg.evaluate(mine, MSG) == 1, pg.evaluate(mine, MSG))
    pg.reload(); pg.wait_for_function("window.__dkReady", timeout=30000)
    pg.evaluate("n=>openFullChat(n)", NAME)
    check("and after a reload", shows(MSG))
    check("no page errors", page_errors(errs) == [], page_errors(errs))
    br.close()
srv.shutdown()
sys.exit(1 if _check.bad else 0)
