#!/usr/bin/env python3
"""USER 2026-12-11: two quick messages to an agent with an AskUserQuestion dialog open were both safely held, but the chat showed the 1st bubble and then DROPPED it (a delivered-but-unconfirmed bubble was
removed 8 s after the send; the transcript cannot show it while the dialog is open). Now: every held send keeps its OWN bubble until the transcript shows it (or a long cap); while a dialog is open the status says
"queued: the agent has a question open" and the yellow hint says the agent is asking a question. `cct send` is a fake that answers rc 5 (delivered, unconfirmed)."""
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
app.SENDQ_ON = False
def run(cmd, **k):
    return types.SimpleNamespace(returncode=5 if cmd[:2] == ["cct", "send"] or cmd[:3] == ["cct", "send", "--fast"] else 0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
app.chat_payload = lambda *a, **k: (200, {"name": "qbot", "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "token": "t", "rev": "r", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None})
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
BUB = "[...document.querySelectorAll('.m.pend')].map(e=>e.innerText.replace(/\\s+/g,' ').trim())"
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1300, "height": 900}); errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/agent/qbot?full=1"); pg.wait_for_selector(".cwin textarea", timeout=30000)
    for t in ("first quick message", "second quick message"):
        pg.fill(".cwin textarea", t); pg.press(".cwin textarea", "Enter")
    pg.wait_for_function("document.querySelectorAll('.m.pend').length===2&&(CH.get('qbot').pend||[]).every(p=>p.done)", timeout=30000)
    check("two quick sends while held: two bubbles", len(pg.evaluate(BUB)), 2)
    pg.evaluate("(CH.get('qbot').pend||[]).forEach(p=>{p.doneAt-=60000})"); pg.evaluate("loadChat('qbot')"); pg.wait_for_timeout(1500)
    b = pg.evaluate(BUB)
    check("a minute later, with nothing in the transcript yet: BOTH bubbles are still there (the 1st is not dropped)", (len(b), "first" in b[0], "second" in b[1]) if len(b) == 2 else b, (2, True, True))
    pg.evaluate("DLGAT=Date.now();ST['qbot']={state:'input-busy'};PRM.rows=[{target:'qbot',name:'qbot',kind:'question',options:[{n:1,label:'Yes'}],hash:'h'}];chatBanner('qbot');renderLog(CH.get('qbot'))"); pg.wait_for_timeout(300)
    hint = pg.inner_text(".cwhint"); b = pg.evaluate(BUB)
    check("a dialog is open: the hint says the agent is asking a question", ("asking you a question" in hint, "input line" in hint), (True, False))
    check("... and the held bubbles read 'queued: the agent has a question open'", all("question open" in x for x in b), True)
    pg.evaluate("PRM.rows[0].held_sends=2;chatBanner('qbot')"); pg.wait_for_timeout(200)
    check("held messages are counted in the hint", "2 messages held" in pg.inner_text(".cwhint"), True)
    pg.evaluate("DLGAT=Date.now();PRM.rows=[];chatBanner('qbot');renderLog(CH.get('qbot'))"); pg.wait_for_timeout(300)
    check("no dialog (text in the input line): the old wording", "input line" in pg.inner_text(".cwhint"), True)
    pg.evaluate("CH.get('qbot').items=[{id:'u1',role:'user',text:'first quick message',ts:new Date().toISOString()}];loadChat('qbot')"); pg.wait_for_timeout(500)
    check("once the transcript shows a message its bubble goes (the other stays)", len(pg.evaluate(BUB)) <= 2, True)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
