"""Hotkeys on a Mac and elsewhere. A Mac types "ƒ" for Option+F, so the dash matches on e.code (KeyF), not e.key. Option+F (key "ƒ", code KeyF, altKey) puts the full chat away (Ctrl+F / Ctrl+D too, only inside a chat);
Option+K (key "˚") and Cmd+K (Mac only) open the agent search; Cmd+F / Ctrl+Cmd+F / Cmd+Option+F are NOT taken (browser/macOS own them); nothing fires from the wrong
modifier set; the tooltips say ⌥/⌘ on a Mac and Alt elsewhere. Chromium and WebKit, a Mac-like and a Linux-like context. `cct send` is a fake."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, subprocess, sys, tempfile, threading, time, types
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
def mkrow(n, st="live"):
    return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "t", "state": st, "flags": [], "loc": "linux/user", "ram_mb": 10,
            "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
rows = [mkrow("qbot"), mkrow("rbot"), mkrow("t-manager"), {**mkrow("host-a:xbot"), "remote": True, "loc": "linux/host-a"}]
d = tempfile.mkdtemp(); app.SENDLOG = os.path.join(d, "sends.jsonl"); app.DOCK_FILE = os.path.join(d, "dock.json"); app.UPLOAD_DIR = os.path.join(d, "up")
app.REPORT_DIR = os.path.join(d, "reports"); os.makedirs(app.REPORT_DIR)
json.dump({"v": 1, "fleet": "t", "manager": "t-manager", "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "cooking": "testing", "roadmap": [],
           "lanes": [{"lane": "core", "agents": ["t-manager"], "doing": "keeping the lights on"}], "needs_human": []}, open(os.path.join(app.REPORT_DIR, "t.json"), "w"))
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"qbot": 1, "rbot": 1, "t-manager": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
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
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
MAC = "Object.defineProperty(navigator,'platform',{get:()=>'MacIntel'});Object.defineProperty(navigator,'userAgentData',{get:()=>({platform:'macOS'})});"
LIN = "Object.defineProperty(navigator,'platform',{get:()=>'Linux x86_64'});Object.defineProperty(navigator,'userAgentData',{get:()=>({platform:'Linux'})});"
def ev(pg, key, code, **m):   # a keydown exactly as a browser would deliver it (on the focused element, bubbling)
    return pg.evaluate("([k,c,m])=>{const e=new KeyboardEvent('keydown',{key:k,code:c,bubbles:true,cancelable:true,...m});(document.activeElement||document.body).dispatchEvent(e);return e.defaultPrevented}", [key, code, m])
nfull = lambda pg: pg.evaluate("document.querySelectorAll('.cw.full').length")
def run_one(p, kind, mac):
    label = f"{kind} {'mac' if mac else 'linux'}"
    br = getattr(p, kind).launch(); ctx = br.new_context(viewport={"width": 1300, "height": 900}); ctx.add_init_script(MAC if mac else LIN)
    pg = ctx.new_page(); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/agent/rbot"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=30000)
    sel = ".cw.full .cwin textarea"
    def reopen():
        pg.evaluate("dockOpen('rbot')"); pg.wait_for_selector(sel, timeout=15000); pg.focus(sel)
    pg.fill(sel, "half a thought"); pg.focus(sel)
    check(f"{label}: platform detected", pg.evaluate("IS_MAC"), mac)
    # Option+F as a Mac delivers it: in the full chat it puts the chat away
    d = ev(pg, "ƒ", "KeyF", altKey=True); pg.wait_for_function("!document.querySelector('.cw.full')", timeout=10000)
    check(f"{label}: Option+F (key 'ƒ', code KeyF) leaves the full chat, default prevented", (d, nfull(pg)), (True, 0))
    pg.wait_for_timeout(450)   # the 300 ms draft debounce fires now, with the chat already gone: it must not wipe the saved draft
    reopen()
    check(f"{label}: ... and the draft is still there when the chat is opened again", pg.input_value(sel), "half a thought")
    # the plain Alt+F event (key 'f') does the same
    ev(pg, "f", "KeyF", altKey=True); pg.wait_for_function("!document.querySelector('.cw.full')", timeout=10000)
    check(f"{label}: plain Alt+F (key 'f') leaves it too", nfull(pg), 0)
    # with no chat open there is nothing to put away
    d = ev(pg, "ƒ", "KeyF", altKey=True); pg.wait_for_timeout(200)
    check(f"{label}: Option+F with no chat open does nothing", (nfull(pg), d), (0, False))
    reopen()
    # combos that must NOT put it away: browser/macOS own them
    for nm, kw in (("Cmd+F", dict(metaKey=True)), ("Ctrl+Cmd+F", dict(metaKey=True, ctrlKey=True)), ("Cmd+Option+F", dict(metaKey=True, altKey=True)), ("Ctrl+Alt+F", dict(ctrlKey=True, altKey=True)), ("Shift+Alt+F", dict(shiftKey=True, altKey=True)), ("bare F", {})):
        d = ev(pg, "f", "KeyF", **kw); pg.wait_for_timeout(120)
        check(f"{label}: {nm} is left alone (chat stays, not prevented)", (nfull(pg), d), (1, False))
    # typing 'f' / 'k' in the chat is typing
    pg.fill(sel, ""); pg.keyboard.type("fk"); check(f"{label}: typing f and k in the chat types", pg.input_value(sel), "fk")
    # tooltips name the keys for this platform (the chat header + the dock)
    hints = pg.evaluate("[...document.querySelectorAll('.cw [title], #dock [title]')].map(e=>e.title).join('|')")
    want_f, want_d, want_k = ("⌃F", "⌃D", "⌥K / ⌘K") if mac else ("Ctrl+F", "Ctrl+D", "Alt+K")
    check(f"{label}: the tooltips name the keys for this platform ({want_f}, {want_d}, {want_k})", want_f in hints and want_d in hints and want_k in hints and (mac or "⌥" not in hints))
    # Ctrl+F / Ctrl+D (the CONTROL key, on a Mac too): taken only inside the full chat
    ev(pg, "f", "KeyF", ctrlKey=True); pg.wait_for_function("!document.querySelector('.cw.full')", timeout=10000)
    out = [ev(pg, "f", "KeyF", ctrlKey=True), ev(pg, "d", "KeyD", ctrlKey=True)]; pg.wait_for_timeout(150)
    check(f"{label}: Ctrl+F / Ctrl+D with no chat open are the browser's (not prevented, nothing opens)", (out, nfull(pg)), ([False, False], 0))
    # search: Option+K, Cmd+K (Mac only)
    pg.evaluate("DK.expanded=true;dkRender()"); pg.evaluate("document.activeElement&&document.activeElement.blur()")
    open_ = lambda: pg.evaluate("DK.sopen")
    def close(): pg.evaluate("dkSearchOpen(false)"); pg.wait_for_timeout(100)
    d = ev(pg, "˚", "KeyK", altKey=True); pg.wait_for_timeout(200)
    check(f"{label}: Option+K (key '˚') opens the agent search", (open_(), d), (True, True)); close(); pg.evaluate("document.activeElement.blur()")
    d = ev(pg, "k", "KeyK", metaKey=True); pg.wait_for_timeout(200)
    check(f"{label}: Cmd+K {'opens' if mac else 'does nothing'} the search", open_(), mac); close(); pg.evaluate("document.activeElement.blur()")
    d = ev(pg, "k", "KeyK", ctrlKey=True); pg.wait_for_timeout(150); check(f"{label}: Ctrl+K does nothing", open_(), False)
    reopen()
    d = ev(pg, "f", "KeyF", ctrlKey=True); pg.wait_for_function("!document.querySelector('.cw.full')", timeout=10000)
    check(f"{label}: Ctrl+F in the full chat puts it away, prevented", (d, nfull(pg)), (True, 0))
    reopen()
    d = ev(pg, "d", "KeyD", ctrlKey=True); pg.wait_for_function("!document.querySelector('.cw.full')", timeout=10000)
    pg.wait_for_timeout(400)
    check(f"{label}: Ctrl+D in the full chat puts it away (and it stays away), prevented", (d, nfull(pg)), (True, 0))
    reopen()
    for nm, kw in (("Cmd+D", dict(metaKey=True)), ("Ctrl+Shift+D", dict(ctrlKey=True, shiftKey=True)), ("Ctrl+Alt+D", dict(ctrlKey=True, altKey=True))):
        d = ev(pg, "d", "KeyD", **kw); pg.wait_for_timeout(120)
        check(f"{label}: {nm} is left alone", (d, nfull(pg)), (False, 1))
    check(f"{label}: no page errors", not page_errors(errs))
    br.close()
with sync_playwright() as p:
    for kind in ("chromium", "webkit"):
        for mac in (True, False): run_one(p, kind, mac)
sys.exit(1 if bad else 0)
