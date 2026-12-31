#!/usr/bin/env python3
"""Opening a chat is READ-ONLY (USER 12-06: clicking a row in Recent chats moved that agent to the top with 'last msg 0s ago', as if he had sent it a message): the dock `touch` / `open` only make a chat
a candidate of the list (and bring a hidden one back); they never set the row's time or its place in the order, never send, never run a command. Sort = real message time only. `cct send` is a fake that
records any call."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, tempfile, time, types
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
def mkrow(n):
    return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10,
            "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
NAMES = ["newbot", "midbot", "oldbot"]
rows = [mkrow(n) for n in NAMES]
d = tempfile.mkdtemp(); app.SENDLOG = os.path.join(d, "sends.jsonl"); app.DOCK_FILE = os.path.join(d, "dock.json")
T = {"newbot": now - 100, "midbot": now - 5000, "oldbot": now - 90 * 86400}
with open(app.SENDLOG, "w") as fh:
    for n, t in T.items():
        fh.write(json.dumps({"ts": t, "name": n, "sender": "user", "rc": 0}) + "\n")
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {n: 1 for n in NAMES}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {r["name"]: {**r, "mapping_uuid": "u-" + r["name"]} for r in rows}
app.agent_queued = lambda n: 0; app.SENDQ_ON = False
CALLS = []
app.subprocess = types.SimpleNamespace(run=lambda cmd, **k: (CALLS.append(cmd), types.SimpleNamespace(returncode=0, stdout="", stderr=""))[1], TimeoutExpired=subprocess.TimeoutExpired,
                                       Popen=lambda cmd, **k: CALLS.append(cmd), DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE, STDOUT=subprocess.STDOUT)
def payload(name, *a, **k):
    return 200, {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "token": "t", "rev": "r", "items": [],
                 "more": False, "live_now": None, "sendq": 0, "queued": 0}
app.chat_payload = payload
def view():
    app._RECENT_C[1] = None
    return [(x["name"], x["ts"]) for x in app.dock_payload()["recent"]]
before = view()
check("to start: ordered by the real send time (new, mid, old)", [n for n, _ in before], ["newbot", "midbot", "oldbot"])
code, _ = app.dock_set({"touch": "oldbot"})
after = view()
check("OPEN the oldest chat (touch): 200, same order, same time on every row", (code, after), (200, before))
code, _ = app.dock_set({"open": ["oldbot"], "touch": "oldbot"})
check("... and with the old dock `open` field beside it (a tab from before D6; the field is ignored)", (code, view()), (200, before))
check("... nothing was run or sent (no subprocess call at all)", CALLS, [])
app.dock_set({"hide": "midbot"}); app.dock_set({"touch": "midbot"})
check("a hidden chat comes back when it is opened, at its real place and time", view(), before)
# a chat never messaged: opened -> it joins the list at the bottom with no time, not at the top as 'now'
app.dock_set({"touch": "ghostbot"})
rows.append(mkrow("ghostbot")); app.tmux_sessions = lambda: {n: 1 for n in NAMES + ["ghostbot"]}
v = dict(view())
check("an opened chat that was never messaged is listed with NO activity time (not 'now'), below the real ones", (v.get("ghostbot", None) is not None and v["ghostbot"] < now - 80 * 86400), True)
check("... still nothing run", CALLS, [])
# browser half: clicking a Recent-chats row on the desktop sends nothing to any agent (only GETs and the dock touch/seen/open bookkeeping)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser: no playwright"); sys.exit(1 if bad else 0)
from _port import free_port
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{HERE}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    with sync_playwright() as p:
        br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1300, "height": 900}); posts = []
        pg.on("request", lambda r: posts.append((r.method, r.url.split("/api/")[-1].split("?")[0])) if r.method != "GET" else None)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(1500)
        name = pg.evaluate("[...document.querySelectorAll('#tb tr.row')].map(r=>r.dataset.name||'')[0]") or "alpha-manager"; posts.clear()
        pg.evaluate(f"dkOpen({name!r})"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(1500)   # what a click on a Recent row / table row calls
        bad_posts = [x for x in posts if x[1] not in ("dock",)]
        check("opening a chat (the path of a click on a row) shows it", bool(name) and pg.evaluate("!!document.querySelector('.cw.full')"))
        check("... and sends NOTHING: the only non-GET request is the dock bookkeeping (no /api/send, voice-send, model, kill, ...)", bad_posts, [])
        br.close()
finally:
    srv.terminate()
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
