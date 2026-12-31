"""@ autocomplete of agent names in every chat input (the full chat): "@" opens a list (local + remote agents, fuzzy, most recently chatted first), arrows + Enter/Tab insert '@full-name ', Esc closes, a tap picks,
plain Enter still sends when no list is open, a mid-word @ (an e-mail) opens nothing. `cct send` is a fake."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import http.server, json, os, re, subprocess, sys, tempfile, threading, time, types, urllib.request
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
check = _t.checker("gw", width=84, cut=210)
now = int(time.time())
def mkrow(n, st="live"):
    return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "t", "state": st, "flags": [], "loc": "linux/host-c", "ram_mb": 10,
            "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
rows = [mkrow("qbot"), mkrow("rbot"), mkrow("t-manager"), mkrow("qwen-scout"), {**mkrow("host-a:xbot"), "remote": True, "loc": "linux/host-a"}]
d = tempfile.mkdtemp(); app.SENDLOG = os.path.join(d, "sends.jsonl"); app.DOCK_FILE = os.path.join(d, "dock.json"); app.UPLOAD_DIR = os.path.join(d, "up")
app.REPORT_DIR = os.path.join(d, "reports"); os.makedirs(app.REPORT_DIR)
json.dump({"v": 1, "fleet": "t", "manager": "t-manager", "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "cooking": "testing", "roadmap": [],
           "lanes": [{"lane": "core", "agents": ["t-manager"], "doing": "keeping the lights on"}], "needs_human": []}, open(os.path.join(app.REPORT_DIR, "t.json"), "w"))
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"qbot": 1, "rbot": 1, "t-manager": 1, "qwen-scout": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {r["name"]: {**r, "mapping_uuid": "u-" + r["name"]} for r in rows}
app.agent_queued = lambda n: 0
app.SENDQ_ON = False
app._remote_hosts = lambda: ["host-a"]
pushed = []
def fake_push(host, path):
    pushed.append((host, path)); return True, f"/home/x/.cct/dash-uploads/{os.path.basename(path)}"
app.push_upload = fake_push
sent = []
def run(cmd, **k):
    if cmd[:2] == ["cct", "send"] or cmd[:3] == ["cct", "send", "--fast"]:
        sent.append((cmd[-2] if len(cmd) > 2 else "", cmd[-1]))
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
CELL = "Fact-ready, table waiting for your decision on the bibliography " * 4
TABLE = "| id | status |\n|---|---|\n" + "\n".join(f"| R2.{k} | {CELL} END{k} |" for k in range(3))
app.chat_payload = lambda name, *a, **k: (200, {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f",
                                                "token": "t", "rev": "r", "items": [{"id": "1", "role": "assistant", "text": TABLE, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}],
                                                "more": False, "live_now": None, "sendq": 0, "queued": 0})
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
import re as _re
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
MAC = "Object.defineProperty(navigator,'platform',{get:()=>'MacIntel'});Object.defineProperty(navigator,'userAgentData',{get:()=>({platform:'macOS'})});"
LIN = "Object.defineProperty(navigator,'platform',{get:()=>'Linux x86_64'});Object.defineProperty(navigator,'userAgentData',{get:()=>({platform:'Linux'})});"

def names(pg): return pg.evaluate("[...document.querySelectorAll('#atpop .atr')].map(b=>b.dataset.at)")
def shown(pg): return pg.evaluate("!!document.getElementById('atpop')&&!document.getElementById('atpop').hidden")
def key(pg, k): pg.keyboard.press(k)
def run_one(p, kind, phone):
    label = f"{kind} {'phone' if phone else 'desktop'}"
    br = getattr(p, kind).launch(); ctx = br.new_context(viewport={"width": 390, "height": 800} if phone else {"width": 1300, "height": 900}, has_touch=phone); ctx.add_init_script(LIN)
    pg = ctx.new_page(); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/agent/rbot"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=30000)   # every chat is the full chat view
    pg.wait_for_function("window.__dkReady && rows && rows.length>=5", timeout=30000)
    pg.evaluate("DK.recent=[{name:'qwen-scout'},{name:'host-a:xbot'},{name:'qbot'}]")
    sel = ".cw.full .cwin textarea"
    pg.focus(sel); pg.keyboard.type("hello @")
    pg.wait_for_function("document.querySelectorAll('#atpop .atr').length>0", timeout=10000)
    check(f"{label}: '@' opens the list, local and remote agents, most recently chatted first", names(pg)[:3], ["qwen-scout", "host-a:xbot", "qbot"])
    pg.keyboard.type("qb"); pg.wait_for_function("document.querySelectorAll('#atpop .atr').length>0 && document.querySelector('#atpop .atr').dataset.at==='qbot'", timeout=10000)
    check(f"{label}: typing filters (fuzzy), qbot first", names(pg)[0], "qbot")
    key(pg, "Escape"); check(f"{label}: Esc closes the list and leaves the text", (shown(pg), pg.input_value(sel)), (False, "hello @qb"))
    pg.keyboard.press("Backspace"); pg.keyboard.press("Backspace"); pg.keyboard.type("x")
    pg.wait_for_function("document.querySelector('#atpop .atr')", timeout=10000)
    check(f"{label}: a remote agent is found by its name", "host-a:xbot" in names(pg), True)
    key(pg, "ArrowDown"); key(pg, "ArrowUp"); key(pg, "Enter")
    check(f"{label}: Enter inserts '@full-name ' (and does not send)", (pg.input_value(sel), shown(pg), [x for x in sent if x[1].startswith("hello")]), ("hello @host-a:xbot ", False, []))
    pg.fill(sel, "to @"); pg.wait_for_function("document.querySelector('#atpop .atr')", timeout=10000)
    key(pg, "ArrowDown"); sel2 = pg.evaluate("document.querySelector('#atpop .atr.sel').dataset.at"); key(pg, "Tab")
    check(f"{label}: ArrowDown moves the selection, Tab inserts that one", pg.input_value(sel), f"to @{sel2} ")
    pg.fill(sel, "mail me a@b"); pg.wait_for_timeout(200)
    check(f"{label}: an @ inside a word (an e-mail) opens nothing", shown(pg), False)
    if not phone:   # (on a phone Enter is a newline: the send button sends)
        pg.fill(sel, "plain"); key(pg, "Enter"); pg.wait_for_timeout(300)
        t0 = time.time()
        while time.time() - t0 < 10 and not [x for x in sent if x[1] == "plain"]: time.sleep(0.2)
        check(f"{label}: Enter with no list open still sends", len([x for x in sent if x[1] == "plain"]), 1)
    # tap picks
    pg.fill(sel, "hey @q"); pg.wait_for_function("document.querySelector('#atpop .atr')", timeout=10000)
    (pg.tap if phone else pg.click)("#atpop .atr[data-at='qbot']")
    pg.wait_for_function("!document.getElementById('atpop')||document.getElementById('atpop').hidden", timeout=10000)
    check(f"{label}: a tap/click on a row inserts it", pg.input_value(sel), "hey @qbot ")
    # full chat textarea
    pg.focus(sel)
    pg.evaluate("openFullChat('rbot','')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000)
    ta = ".cw.full .cwin textarea"; pg.wait_for_timeout(400); pg.click(ta); pg.fill(ta, ""); pg.keyboard.type("@t-m"); pg.wait_for_function("document.querySelector('#atpop .atr')", timeout=10000)
    check(f"{label}: the full-chat textarea gets the list too", names(pg)[0], "t-manager")
    key(pg, "Escape"); check(f"{label}: Esc closes the list WITHOUT leaving full screen", (shown(pg), pg.evaluate("!!document.querySelector('.cw.full')")), (False, True))
    pg.focus(ta); pg.keyboard.type("a"); pg.wait_for_function("document.querySelector('#atpop .atr')", timeout=10000); key(pg, "Enter")
    check(f"{label}: Enter inserts in the full chat and does not send", (pg.input_value(ta).startswith("@t-managera") or pg.input_value(ta).startswith("@") and pg.input_value(ta).endswith(" "), shown(pg)), (True, False))
    check(f"{label}: no page errors", not page_errors(errs))
    br.close()
with sync_playwright() as p:
    for kind in ("chromium", "webkit"):
        for phone in (False, True): run_one(p, kind, phone)
check.finish()