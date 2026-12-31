#!/usr/bin/env python3
"""The x on a Chats-list row removes that agent from the recent list (stored on the server with a time, so every device agrees); it comes back by itself when USER sends it a message, opens its chat, or the
agent writes a NEW message after the hide; nothing else is touched (open boxes, unread, seen, history). A small undo toast follows the x. Desktop: the x shows on hover; phone: always visible, small, next to the
name (away from the screen edge). `cct send` is a fake. Skips the browser part without playwright."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
from _phone import seed_dock
import http.server, json, os, subprocess, sys, tempfile, threading, time, types
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
def mkrow(n, st="live"):
    return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "t", "state": st, "flags": [], "loc": "linux/user", "ram_mb": 10,
            "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown", "tags": ["role-dev"]}
NAMES = ["qbot", "rbot", "sbot", "tbot"]
rows = [mkrow(n) for n in NAMES]
d = tempfile.mkdtemp(); app.SENDLOG = os.path.join(d, "sends.jsonl"); app.DOCK_FILE = os.path.join(d, "dock.json")
with open(app.SENDLOG, "w") as fh:
    for k, n in enumerate(NAMES):
        fh.write(json.dumps({"ts": now - 1000 + k, "name": n, "sender": "user", "rc": 0}) + "\n")
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {n: 1 for n in NAMES}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {r["name"]: {**r, "mapping_uuid": "u-" + r["name"]} for r in rows}
app.agent_queued = lambda n: 0; app.SENDQ_ON = False
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
THEIRS = {}   # name -> ts of the agent's newest message
def payload(name, *a, **k):
    items = [{"id": "1", "role": "user", "text": "my question", "ts": iso(now - 900)}]
    if name in THEIRS: items.append({"id": "2", "role": "assistant", "text": "reply from " + name, "ts": iso(THEIRS[name])})
    return 200, {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "token": "t", "rev": "r", "items": items,
                 "more": False, "live_now": None, "sendq": 0, "queued": 0}
app.chat_payload = payload
app.subprocess = types.SimpleNamespace(run=lambda cmd, **k: types.SimpleNamespace(returncode=0, stdout="", stderr=""), TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
names = lambda: [x["name"] for x in app.dock_payload()["recent"]]
check("all four chats are in the recent list to start with", sorted(names()), sorted(NAMES))
code, r = app.dock_set({"hide": "rbot"})
check("hide: 200, off the recent list at once", (code, "rbot" in names()), (200, False))
doc = json.load(open(app.DOCK_FILE))
check("stored on the server with a timestamp (0600 file, one map)", (isinstance(doc["hidden"]["rbot"], int), oct(os.stat(app.DOCK_FILE).st_mode & 0o777)), (True, "0o600"))
check("it stays off while nothing newer happens", (time.sleep(0.1), "rbot" in names())[1], False)
check("the other chats are untouched", sorted(names()), ["qbot", "sbot", "tbot"])
# comes back
with open(app.SENDLOG, "a") as fh: fh.write(json.dumps({"ts": int(time.time()) + 2, "name": "rbot", "sender": "user", "rc": 0}) + "\n")
app._RECENT_C[1] = None
check("USER sends it a message: it is back", "rbot" in names(), True)
app.dock_set({"hide": "sbot"}); check("(hide sbot)", "sbot" in names(), False)
time.sleep(1.1)   # times are whole seconds: a touch has to be a later second than the hide
app.dock_set({"touch": "sbot"}); app._RECENT_C[1] = None
check("opening its chat (search / table / list): it is back", "sbot" in names(), True)
app.dock_set({"hide": "tbot"}); THEIRS["tbot"] = int(time.time()) + 5; app._RECENT_C[1] = None; app._LASTC.clear()
check("the agent writes a NEW message after the hide: it is back (choice: a reply is what USER wants to see)", "tbot" in names(), True)
app.dock_set({"hide": "qbot"}); THEIRS["qbot"] = now - 500; app._RECENT_C[1] = None
check("an OLD message of the agent (before the hide) does not bring it back", "qbot" in names(), False)
code, r = app.dock_set({"unhide": "qbot"}); app._RECENT_C[1] = None
check("unhide (the undo): back at once", (code, "qbot" in names()), (200, True))
# nothing else touched
app.dock_set({"seen": {"qbot": now}}); before = app.dock_payload()
app.dock_set({"hide": "qbot"}); after = app.dock_payload()
check("hiding does not touch seen", after["seen"], before["seen"])
check("rejects junk (not a name, wrong type, nothing at all)", [app.dock_set(x)[0] for x in ({"hide": "a b"}, {"hide": 5}, {"unhide": ["x"]}, {"touch": "a/b"}, {})], [400] * 5)
check("the hidden map is bounded to the newest 200", len(json.load(open(app.DOCK_FILE))["hidden"]) <= 200, True)
app.dock_set({"unhide": "qbot"}); app._RECENT_C[1] = None
if os.environ.get("DASH_NO_BROWSER"): sys.exit(1 if bad else 0)   # (the browser part runs on host-b only)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: playwright not installed"); sys.exit(1 if bad else 0)
row = lambda n: f'#dock .dkrow[data-dk="{n}"]'
errs = []
with sync_playwright() as p:
    br = p.chromium.launch()
    pg = br.new_page(viewport={"width": 1440, "height": 900}); pg.on("pageerror", lambda e: errs.append(str(e)))
    # the undo toast lives 6 s; this test goes on to open a second browser page (up to 35 s under load) BEFORE it taps undo: that race flaked (TimeoutError after every check had printed ok). The toast lifetime is not
    # under test, the tap is: stretch every 6000 ms timer of THIS page so the toast is still there.
    pg.add_init_script("(()=>{const st=window.setTimeout;window.setTimeout=(f,ms,...a)=>st(f,ms===6000?600000:ms,...a)})()")
    seed_dock(pg, [], [], True); pg.goto(B + "/"); pg.wait_for_selector(row("rbot"), timeout=30000)
    op = lambda sel: pg.evaluate("s=>parseFloat(getComputedStyle(document.querySelector(s)).opacity)", sel)
    check("desktop: the x is hidden until the row is hovered", op(row("rbot") + " .dkxr"), 0)
    pg.hover(row("rbot")); pg.wait_for_timeout(150)
    check("... and shows on hover", op(row("rbot") + " .dkxr"), 1)
    pg.click(row("rbot") + " .dkxr"); pg.wait_for_function("!document.querySelector('#dock .dkrow[data-dk=rbot]')", timeout=10000)
    check("click on the x: the row goes, the chat is NOT opened", (pg.query_selector(row("rbot")) is None, pg.evaluate("document.querySelectorAll('.cw.full').length")), (True, 0))
    check("an undo toast shows", pg.inner_text("#toasts .undo").startswith("removed rbot from recent chats"), True)
    check("the server stored it", "rbot" in json.load(open(app.DOCK_FILE))["hidden"], True)
    pg2 = br.new_page(viewport={"width": 390, "height": 800}); pg2.on("pageerror", lambda e: errs.append(str(e)))
    pg2.goto(B + "/"); pg2.wait_for_selector("#dock .dkpill, #dock .dkpanel", timeout=30000)
    if pg2.query_selector("#dock .dkpill"): pg2.click("#dock .dkpill")
    pg2.wait_for_selector("#dock .dkrow", timeout=15000)
    try: pg2.wait_for_function("s=>!document.querySelector(s)", row("rbot"), timeout=20000)  # the phone's list refreshes on its own clock: poll, never one read (flaked under load)
    except Exception: pass
    check("a second device (the phone) agrees: rbot is not in its list", pg2.query_selector(row("rbot")) is None, True)
    # the undo toast lives 6 s and the phone check above can take longer than that under load (the real race behind this test's red runs on a busy host): hide again so the toast is fresh, then click it at once
    if not pg.query_selector("#toasts .undo button"): pg.evaluate("dkHide('rbot')"); pg.wait_for_selector("#toasts .undo button", timeout=10000)
    pg.click("#toasts .undo button"); pg.wait_for_selector(row("rbot"), timeout=10000)
    check("undo: the row is back, and the toast is gone", (pg.query_selector(row("rbot")) is not None, pg.query_selector("#toasts .undo") is None), (True, True))
    check("... and the server forgot the hide", "rbot" not in json.load(open(app.DOCK_FILE))["hidden"], True)
    # an agent whose chat is already open: hide it from the list, then open it again (search / table): it is back
    pg.evaluate("dkOpen('qbot')"); pg.wait_for_selector(".cw.full", timeout=10000); pg.wait_for_timeout(1200)
    pg.hover(row("qbot")); pg.click(row("qbot") + " .dkxr"); pg.wait_for_function("!document.querySelector('#dock .dkrow[data-dk=qbot]')", timeout=10000); pg.wait_for_timeout(1200)
    check("hidden while its chat is open: the chat stays open", pg.evaluate("!!document.querySelector('.cw.full')"), True)
    pg.evaluate("dkOpen('qbot')")
    try: pg.wait_for_selector(row("qbot"), timeout=10000)
    except Exception: pass
    check("opening it again from search / the table brings the row back (even though the chat was already open)", pg.query_selector(row("qbot")) is not None, True)
    pg.keyboard.press("Escape"); pg.wait_for_function("!document.querySelector('.cw.full')", timeout=10000)   # (an open chat would take over the phone's screen)
    # the full-screen list with a filter chip on (Devs): the x ARCHIVES there too (it used to do nothing: the filter list ignored the archive)
    pg.evaluate("dkOpen('qbot')"); pg.wait_for_selector(".cw.full", timeout=10000); pg.wait_for_timeout(800)
    pg.evaluate("DKF.role='devs';DK.lhtml=null;DK.chtml=null;dkRender()"); pg.wait_for_selector(row("sbot"), timeout=10000)
    pg.hover(row("sbot")); pg.click(row("sbot") + " .dkxr")
    try: pg.wait_for_function("!document.querySelector('#dock .dkrow[data-dk=sbot]')", timeout=6000)
    except Exception: pass
    check("full-screen list, chip filter on: the x removes the row (and does not open it)", pg.query_selector(row("sbot")) is None, True)
    check("... an Archived row appears with the count, and the server stored the hide", ((pg.inner_text("#dock .dkarch u") if pg.query_selector("#dock .dkarch u") else None), "sbot" in json.load(open(app.DOCK_FILE))["hidden"]), ("1", True))
    if pg.query_selector("#dock .dkarch"):
        pg.click("#dock .dkarch")
        try: pg.wait_for_selector(row("sbot"), timeout=6000)
        except Exception: pass
    check("... the Archived list holds it, openable", pg.query_selector(row("sbot")) is not None, True)
    pg.evaluate("DKF.arch=false;DKF.role='';DK.lhtml=null;DK.chtml=null;dkRender()"); pg.keyboard.press("Escape"); pg.wait_for_function("!document.querySelector('.cw.full')", timeout=10000)
    app.dock_set({"unhide": "sbot"})
    # phone: no visible x at all; a swipe-left on the row reveals a Hide action (like a mail app)
    pg2.wait_for_selector(row("rbot"), timeout=15000)
    check("phone: no visible x on the row (swipe instead)", pg2.locator(row("rbot") + " .dkxr").count() == 0)
    SW = """async([sel,dx,dy,steps])=>{const el=document.querySelector(sel);const r=el.getBoundingClientRect();const x0=r.x+r.width*0.8,y0=r.y+r.height/2;
      const mk=(t,x,y)=>{const tc=new Touch({identifier:1,target:el,clientX:x,clientY:y});return new TouchEvent(t,{touches:t==='touchend'?[]:[tc],changedTouches:[tc],bubbles:true,cancelable:true})};
      el.dispatchEvent(mk('touchstart',x0,y0));for(let i=1;i<=steps;i++){el.dispatchEvent(mk('touchmove',x0+dx*i/steps,y0+dy*i/steps));await new Promise(r=>setTimeout(r,16))}
      el.dispatchEvent(mk('touchend',x0+dx,y0+dy));await new Promise(r=>setTimeout(r,350));return true}"""
    pg2.evaluate(SW, [row("rbot"), -60, 2, 6])
    check("phone: a short swipe (< 40% of the row) snaps back, nothing revealed", not pg2.evaluate("!!document.querySelector('#dock .dkrw.open')"))
    pg2.evaluate(SW, [row("rbot"), -220, 2, 8])
    check("phone: a long swipe locks the row open and shows the Hide action", pg2.evaluate("!!document.querySelector('#dock .dkrw.open .dkab')"))
    pg2.click("#dock .dkrw.open .dkab"); pg2.wait_for_function("!document.querySelector('#dock .dkrow[data-dk=rbot]')", timeout=10000)
    check("phone: tapping Hide removes the row without opening the chat", pg2.evaluate("document.querySelectorAll('.cw.full').length"), 0)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
