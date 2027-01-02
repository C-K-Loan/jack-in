#!/usr/bin/env python3
"""Chat drafts survive: what is typed in the chat input is kept per agent in this browser as you type and restored after a reload / a closed chat; ONE draft per agent; cleared only when the SERVER accepted the send (a failed send keeps the text); a browser that refuses storage degrades quietly. `cct send` is a fake (ok / fail switch)."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import http.server, json, os, subprocess, sys, threading, time, types
os.environ["CCT_DASH_FS_RETRY_DELAYS"] = "0.3,0.3"; os.environ["CCT_DASH_FAILED_SENDS"] = os.path.join(_bootstrap.ROOT, "failed-sends.jsonl")   # a refused send (rc 3) is retried by the dashboard; short delays so the test sees the end of it
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
check = _t.checker("gw", width=100, cut=230)
MODE = {"fail": False, "slow": 0}
def run(cmd, **kw):
    if cmd[:2] == ["cct", "draft"]:
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    if "send" in cmd[:4]:
        time.sleep(MODE["slow"])
        return types.SimpleNamespace(returncode=3 if MODE["fail"] else 0, stdout="", stderr="boom" if MODE["fail"] else "")
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
now = int(time.time())
row = {"name": "benchbot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-c", "ram_mb": 10,
       "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"benchbot": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.DUP_WINDOW_S = 0; app.RECONCILE_POLL_S = 0.5
app.known_rows = lambda: {"benchbot": {"name": "benchbot", "engine": "claude", "mapping_uuid": "u-b"}}
app.verify_attempt = lambda att, now, t_next=None: {"v": "pending", "note": "", "at": None}
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
KEY = "dashDraft:benchbot"
F = ".cw.full .cwin textarea"
errs = []
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1400, "height": 900}); pg.on("pageerror", lambda e: errs.append(str(e)))
    stored = lambda: pg.evaluate("k=>{const j=JSON.parse(localStorage.getItem(k)||'null');return j?j.t:null}", KEY)
    def load():
        pg.goto(B + "/"); pg.wait_for_selector("tr.row[data-n=benchbot]", timeout=30000)
    def openc():   # the chat of benchbot, as the full chat view
        pg.evaluate("dockOpen('benchbot')"); pg.wait_for_selector(F, timeout=15000); pg.wait_for_timeout(300)
    def leave():
        pg.evaluate("leaveFull()"); pg.wait_for_function("!document.querySelector('.cw.full')", timeout=10000)
    load(); openc()
    pg.fill(F, "my unsent thought"); pg.wait_for_timeout(600)
    check("typing in the chat saves the draft (debounced), per agent", stored(), "my unsent thought")
    pg.reload(); pg.wait_for_selector("tr.row[data-n=benchbot]", timeout=30000); openc()
    check("after a reload (a deploy restart) the text is back in the box", pg.input_value(F), "my unsent thought")
    leave()
    check("leaving the chat keeps the draft", stored(), "my unsent thought")
    openc()
    check("... and opening the chat again restores it", pg.input_value(F), "my unsent thought")
    # send OK clears (only after the server accepted it)
    MODE["slow"] = 2.0
    pg.fill(F, "send this one"); pg.wait_for_timeout(500); pg.press(F, "Enter"); pg.wait_for_timeout(700)
    check("while the send is still in flight the text is still in the draft (not accepted yet)", (stored(), pg.input_value(F)), ("send this one", ""))
    pg.wait_for_function("k=>!localStorage.getItem(k)", arg=KEY, timeout=15000)
    MODE["slow"] = 0
    check("a send the server accepted clears the draft", (stored(), pg.input_value(F)), (None, ""))
    pg.reload(); pg.wait_for_selector("tr.row[data-n=benchbot]", timeout=30000); openc()
    check("... and a reload shows an empty box", pg.input_value(F), "")
    # send FAIL keeps it
    MODE["fail"] = True
    pg.fill(F, "do not lose me"); pg.press(F, "Enter")
    pg.wait_for_function("(document.querySelector('.cw.full .cwlog')||{textContent:''}).textContent.includes('retries it')", timeout=20000)
    kept = lambda: pg.evaluate("JSON.parse(localStorage.getItem('dashRetry:benchbot')||'[]').map(x=>x.t)")
    check("a refused send (rc 3, nothing typed) is QUEUED for retry by the dashboard: kept apart from the draft, so a reload cannot offer it as unsent", (kept(), stored()), (["do not lose me"], None))
    pg.wait_for_function("document.querySelector('.cw.full .cwres.bad')", timeout=30000)   # the retries are used up: now it is a refusal
    check("a send that failed is still kept (the box itself was emptied by the send)", (kept(), stored(), pg.input_value(F)), (["do not lose me"], None, ""))
    pg.reload(); pg.wait_for_selector("tr.row[data-n=benchbot]", timeout=30000); openc()
    pg.wait_for_function("document.querySelector('.cw.full .cwin textarea').value!==''", timeout=10000)
    check("... and a reload gives it back in the box, marked not sent", (pg.input_value(F), kept(), "not sent" in pg.inner_text(".cw.full .cwlog")), ("do not lose me", [], True))
    MODE["fail"] = False
    pg.fill(F, ""); pg.wait_for_timeout(600)
    check("emptying the box removes the draft", stored(), None)
    # a flush on pagehide (closing the tab inside the 300 ms debounce), and text set by code (voice transcript) with no input event
    pg.fill(F, "typed just before closing"); pg.evaluate("()=>dispatchEvent(new Event('pagehide'))")
    check("pagehide saves at once (no waiting for the debounce)", stored(), "typed just before closing")
    pg.wait_for_timeout(600); pg.evaluate("()=>{document.querySelector('.cw.full .cwin textarea').value='from the voice transcript'}"); pg.wait_for_timeout(1500)
    check("text set by code (no input event) is noticed within a second", stored(), "from the voice transcript")
    pg.fill(F, ""); pg.wait_for_timeout(500)
    pg.fill(F, "typed, then closed within the debounce"); leave()
    check("leaving the chat straight after typing keeps the text", stored(), "typed, then closed within the debounce")
    openc(); pg.fill(F, ""); pg.wait_for_timeout(500)
    # a failed send keeps the draft too
    MODE["fail"] = True
    pg.fill(F, "full chat, will fail"); pg.press(F, "Enter")
    pg.wait_for_function("document.querySelector('.cw.full .cwres.bad')", timeout=30000)   # (queued for retry first, then the refusal)
    check("a failed send stays kept", pg.evaluate("JSON.parse(localStorage.getItem('dashRetry:benchbot')||'[]').map(x=>x.t)"), ["full chat, will fail"])
    MODE["fail"] = False
    pg.evaluate("localStorage.removeItem('dashRetry:benchbot')"); leave(); openc(); pg.fill(F, ""); pg.wait_for_timeout(500)
    MODE["slow"] = 2.0
    pg.fill(F, "full chat, will go through"); pg.wait_for_timeout(500); pg.press(F, "Enter"); pg.wait_for_timeout(700)
    check("still in the draft while the send is in flight", stored(), "full chat, will go through")
    pg.wait_for_function("k=>!localStorage.getItem(k)", arg=KEY, timeout=20000); MODE["slow"] = 0
    check("an accepted send clears it", stored(), None)
    # a browser that refuses storage: no errors, the box still works
    pg.evaluate("()=>{Storage.prototype.setItem=function(){throw new DOMException('quota','QuotaExceededError')}}")
    pg.fill(F, "x" * 3000); pg.wait_for_timeout(700)
    check("storage refusing writes (quota / private mode): the text stays in the box, no page errors", (len(pg.input_value(F)), page_errors(errs)), (3000, []))
    br.close()
check.finish()