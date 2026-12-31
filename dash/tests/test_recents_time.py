#!/usr/bin/env python3
"""USER 2026-12-10: after a deploy + dash restart the Chats sidebar showed a dozen quiet agents as "5-17 min ago" ("every master just got a message"), and some first read "10 min" then jumped far back.
Cause: a chat without a send-log entry took its time from the transcript FILE's mtime (claude rewrites footer rows on attach/resume/restart), and the page also mixed in tmux pane activity and, before
msg_ts was known, the file time. Now the time is the last real message (or USER's own send), nothing else, and the same on the first poll after a restart as on the next."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, os, sys, threading, time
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
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:300] + ("" if ok else f"   expected {want!r}"))
now = int(time.time()); H = 3600; JUST = now - 300   # "5 minutes ago": the restart touched every file and pane
def mk(n, msg_ago): return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "f", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1, "junk": False,
                            "msg_ts": now - msg_ago, "tx_bytes": 1, "tx_mtime": JUST, "activity": now - 5, "age_ts": now - msg_ago, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
# quiet-a / quiet-b: no send-log entry, only the transcript index knows them; sent-old: USER sent to it long ago (a recent-list entry); fresh: really wrote 2 min ago
ROWS = [mk("quiet-a", 5 * H), mk("quiet-b", 35 * H), mk("sent-old", 22 * H), mk("fresh", 120)]
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": ROWS}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {r["name"]: 1 for r in ROWS}
app.known_rows = lambda: {r["name"]: dict(r) for r in ROWS}
app._row_paths = lambda r: ["/t/" + r["name"]]
for r in ROWS:
    app.CONV_INDEX.d["/t/" + r["name"]] = {"size": 1, "mtime": JUST, "lh": r["msg_ts"] - 60}
app._sendlog_last = lambda: {"sent-old": now - 23 * H, "fresh": now - 200}
TEXT_READY = [False]   # right after a restart the last-message text of a chat is not read yet
app._last_msgs = lambda n: (({"ts": next(r["msg_ts"] for r in ROWS if r["name"] == n), "text": "x", "me": False}, []) if TEXT_READY[0] else (None, []))
def restart():
    app._LASTC.clear(); app._RECENT_C[0] = 0.0; app._RECENT_C[1] = None; TEXT_READY[0] = False
d = app.dock_payload()
more = {m["name"]: m["ts"] for m in d["more"]}
check("server: a chat known only from its transcript is dated by its last message, not the file's mtime", (more.get("quiet-a"), more.get("quiet-b")), (now - 5 * H, now - 35 * H))
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
LIST = "[...document.querySelectorAll('#dock .dkrow[data-dk]')].map(e=>e.dataset.dk)"
TIMES = "dkFilterList().map(f=>[f.r.name,f.ts])"
WANT = [["fresh", now - 120], ["quiet-a", now - 5 * H], ["sent-old", now - 22 * H], ["quiet-b", now - 35 * H]]
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1440, "height": 900}); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    def look():
        pg.evaluate("(async()=>{await load();await dkPoll();dkRender()})()"); pg.wait_for_timeout(300)
        return pg.evaluate(TIMES)
    restart(); pg.goto(B + "/"); pg.wait_for_function("window.__dkReady&&rows.length>=4", timeout=30000); pg.evaluate("openFullChat('fresh')"); pg.wait_for_function("dkFilterList().length>=4", timeout=20000)
    first = look()
    check("first poll after a restart: ordered and dated by the last real message", first, WANT)
    check("the rows on screen are in that order", pg.evaluate(LIST), [n for n, _ in WANT])
    TEXT_READY[0] = True; app._RECENT_C[0] = 0.0
    check("second poll (the message texts have been read now): same order, same times", look(), WANT)
    restart(); pg.reload(); pg.wait_for_function("window.__dkReady&&rows.length>=4", timeout=30000); pg.evaluate("openFullChat('fresh')"); pg.wait_for_function("dkFilterList().length>=4", timeout=20000)
    check("after another restart: the same again", look(), WANT)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
