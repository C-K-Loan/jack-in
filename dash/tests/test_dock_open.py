#!/usr/bin/env python3
"""Opening a chat opens the FULL chat view (the Recent chats list as its left column on a desktop; there are no small chat boxes any more), from every entry point (agent row, Enter on a row, a [data-go] chip, a deep link); Alt+F / Esc put it away; ?full=1 deep links work. Screenshots paste/drop into the full chat (the tag lands in the message, through /api/upload), for a local and a remote agent. A markdown table with >200-char cells renders whole, wrapped. `cct send` is a fake."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import http.server, json, os, re, subprocess, sys, tempfile, threading, time, types
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
check = _t.checker("gw", width=84, cut=210)
now = int(time.time())
def mkrow(n, st="live"):
    return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "t", "state": st, "flags": [], "loc": "linux/host-c", "ram_mb": 10,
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
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
vis = lambda pg, sel: pg.evaluate("s=>{const e=document.querySelector(s);if(!e)return false;const r=e.getBoundingClientRect();return r.width>0&&r.height>0}", sel)
nbox = lambda pg: pg.evaluate("document.querySelectorAll('#dock .dkbox').length")
nfull = lambda pg: pg.evaluate("document.querySelectorAll('.cw.full').length")
fullname = lambda pg: pg.evaluate("(()=>{const b=document.querySelector('.cw.full .cwh b');return b?b.title:''})()")
def focused(pg, sel):   # focus lands a tick after the DOM change: give it a moment, then report
    try:
        pg.wait_for_function("s=>document.activeElement===document.querySelector(s)", arg=sel, timeout=3000)
    except Exception:
        pass
    return pg.evaluate("s=>document.activeElement===document.querySelector(s)", sel)
paste = """([sel,b64])=>{const bin=atob(b64),u=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)u[i]=bin.charCodeAt(i);
  const dt=new DataTransfer();dt.items.add(new File([u],"shot.png",{type:"image/png"}));const el=document.querySelector(sel);el.focus();
  el.dispatchEvent(new ClipboardEvent("paste",{clipboardData:dt,bubbles:true,cancelable:true}))}"""
drop = """([sel,b64])=>{const bin=atob(b64),u=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)u[i]=bin.charCodeAt(i);
  const dt=new DataTransfer();dt.items.add(new File([u],"drop.png",{type:"image/png"}));const el=document.querySelector(sel);
  const ev=new DragEvent("dragover",{dataTransfer:dt,bubbles:true,cancelable:true});el.dispatchEvent(ev);window.__dragOk=ev.defaultPrevented;
  el.dispatchEvent(new DragEvent("drop",{dataTransfer:dt,bubbles:true,cancelable:true}))}"""
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_context(viewport={"width": 1300, "height": 900}).new_page(); errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/"); pg.wait_for_selector("tr.row[data-n=qbot]", timeout=30000)
    gone = lambda: pg.wait_for_function("!document.querySelector('.cw.full')", timeout=10000)
    sel = ".cw.full .cwin textarea"
    # ---- 1. every entry point opens the FULL chat view (there are no small boxes)
    pg.click("tr.row[data-n=qbot] td:first-child"); pg.wait_for_selector(".cw.full", timeout=10000)
    check("entry 1, an agent row: opens the full chat view (no box, no in-row chat)", (fullname(pg), nbox(pg), pg.evaluate("document.querySelectorAll('.cw:not(.full)').length")), ("qbot", 0, 0))
    pg.keyboard.press("Escape"); gone()
    pg.evaluate("selRow('t-manager')"); pg.focus("body"); pg.keyboard.press("Enter"); pg.wait_for_selector(".cw.full", timeout=10000)
    check("entry 2, Enter on the selected agent row: the full chat view", (fullname(pg), nbox(pg)), ("t-manager", 0))
    pg.keyboard.press("Escape"); gone()
    # the [data-go] chip handler every other view uses (timeline, inbox, saved, tree, tasks all delegate to gotoAgent): a real click on such a chip
    pg.evaluate("document.querySelector('#tlbody').insertAdjacentHTML('beforeend','<span class=\"chip\" id=\"dbgchip\" data-go=\"rbot\">rbot</span>')"); pg.evaluate("document.querySelector('#dbgchip').click()")
    pg.wait_for_selector(".cw.full", timeout=10000)
    check("entry 3, a [data-go] chip (timeline/inbox/saved/tree/tasks handlers): the full chat view", (fullname(pg), nbox(pg)), ("rbot", 0))
    pg.keyboard.press("Escape"); gone()
    pg.goto(B + "/agent/rbot"); pg.wait_for_selector(sel, timeout=30000)
    check("entry 4, the deep link /agent/<name>: the full chat view, input visible and focused", (fullname(pg), nbox(pg), vis(pg, sel), focused(pg, sel)), ("rbot", 0, True, True))
    # ---- 2. Alt+F / Esc put the chat away
    pg.fill(sel, "half a thought"); pg.keyboard.press("Alt+f"); gone()
    check("Alt+F in the full chat leaves it: the root dashboard, no box", (nfull(pg), nbox(pg)), (0, 0))
    # leaving keeps the draft (it must survive the late 300 ms debounce); drop it here, else the next ?full=1 restores it and Esc (which keeps a chat with text) cannot leave
    check("...and the half-typed text is kept as the draft", pg.evaluate("(JSON.parse(localStorage.getItem('dashDraft:rbot')||'{}')).t"), "half a thought")
    pg.evaluate("localStorage.removeItem('dashDraft:rbot')")
    pg.evaluate("document.activeElement.blur()"); pg.dispatch_event("body", "pointerdown"); pg.keyboard.press("Alt+f"); pg.wait_for_timeout(300)
    check("Alt+F with no chat open does nothing (the browser's own menu key is left alone)", nfull(pg), 0)
    pg.goto(B + "/agent/rbot?full=1"); pg.wait_for_selector(sel, timeout=30000)
    check("?full=1 deep link: opens the full chat with the input focused", (vis(pg, sel), focused(pg, sel)), (True, True))
    pg.keyboard.press("Escape"); gone()
    check("...and Esc from it lands on the root dashboard (no box)", (nfull(pg), nbox(pg)), (0, 0))
    # ---- 3. screenshots into the full chat: the tag lands in the message, reaches the agent
    pg.goto(B + "/agent/rbot"); pg.wait_for_selector(sel, timeout=30000)
    # wait for THIS paste's upload (the status line says "attached"), not just for a screenshot tag in the box
    waitshot = "document.querySelector('.cw.full .cwres').textContent.includes('attached') && /screenshot: /.test(document.querySelector('.cw.full .cwin textarea').value)"
    pg.evaluate(paste, [sel, PNG]); pg.wait_for_function(waitshot, timeout=10000)
    check("paste: the screenshot tag is in the message box and the status says attached", pg.evaluate("/\\[screenshot: \\S+\\]/.test(document.querySelector('.cw.full .cwin textarea').value)"), True)
    pg.focus(sel); pg.keyboard.press("Control+End"); pg.keyboard.type(" look at this"); pg.press(sel, "Enter")
    end = time.time() + 15
    while time.time() < end and not sent:
        pg.wait_for_timeout(100)
    m = re.search(r"\[screenshot: (\S+)\]", sent[0][1]) if sent else None
    check("Enter sends the text with the screenshot's path to the agent", (bool(m), bool(sent) and "look at this" in sent[0][1]), (True, True))
    check("the stored file is the PNG", bool(m) and open(m.group(1), "rb").read()[:4] == b"\x89PNG", True)
    sent.clear(); pg.evaluate(drop, [sel, PNG]); pg.wait_for_function(waitshot.replace("includes('attached')", "includes('attached')"), timeout=10000)
    check("drag-drop works the same (dragover is accepted, the tag is in the message box)", (pg.evaluate("window.__dragOk"), pg.evaluate("/screenshot: /.test(document.querySelector('.cw.full .cwin textarea').value)")), (True, True))
    pg.press(sel, "Enter")
    end = time.time() + 15
    while time.time() < end and not sent:
        pg.wait_for_timeout(100)
    check("an image-only message goes out as just the screenshot tag", bool(sent) and sent[0][1].startswith("[screenshot: "), True)
    # ---- remote agent: the file is copied to its host and the message names the REMOTE path
    pg.keyboard.press("Escape"); gone()
    sent.clear(); pg.evaluate("dockOpen('host-a:xbot')"); pg.wait_for_selector(sel, timeout=10000); pg.evaluate(paste, [sel, PNG])
    pg.wait_for_function("document.querySelector('.cw.full .cwin textarea').value.includes('dash-uploads')", timeout=10000)
    pg.press(sel, "Enter")
    end = time.time() + 15
    while time.time() < end and not sent:
        pg.wait_for_timeout(100)
    check("remote agent: uploaded through the same path (copied to its host) and its path is in the message", (len(pushed) == 1 and pushed[0][0] == "host-a", bool(sent) and "/home/x/.cct/dash-uploads/" in sent[0][1]), (True, True))
    # ---- the table: cells >200 chars render whole and wrap, in the full-screen chat
    pg.keyboard.press("Escape"); gone(); pg.evaluate("dockOpen('rbot')"); pg.wait_for_selector(".cw.full .cwlog table.mdt td", timeout=15000)
    tc = pg.evaluate("[...document.querySelectorAll('.cw.full .cwlog table.mdt tbody tr')].map(r=>r.cells[1].textContent)")
    check("full chat: every cell of the table is shown in full (>200 chars, none cut with an ellipsis)", (len(tc), all(len(t) > 200 and "…" not in t and t.endswith(f"END{i}") for i, t in enumerate(tc))), (3, True))
    cs = pg.evaluate("(()=>{const td=document.querySelector('.cw.full .cwlog table.mdt tbody td:nth-child(2)'),s=getComputedStyle(td);return [s.whiteSpace,s.textOverflow,td.scrollWidth<=td.clientWidth+1,td.getBoundingClientRect().height>30]})()")
    check("...wrapped (normal white-space, no ellipsis, taller than one line, nothing overflowing)", cs, ["normal", "clip", True, True])
    pg.keyboard.press("Escape")
    check("no page errors", page_errors(errs), [])
    br.close()
check.finish()