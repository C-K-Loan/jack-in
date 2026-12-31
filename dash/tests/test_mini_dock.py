#!/usr/bin/env python3
"""Mini chat dock v2 (bottom right): pill -> compact list with the last message per recent agent -> the full chat (list as its left column). The recent order, expanded/collapsed
and the last-read marks live on the SERVER, so a second browser (another device) shows the same and follows changes within a few seconds. Sends go through the ordered
queue. `cct send` is a fake. Skips the browser part without playwright (host-c: ~/.venvs/aw-viewer)."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, subprocess, sys, tempfile, threading, time, types, urllib.request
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
rows = [mkrow("qbot"), mkrow("rbot"), mkrow("sbot", "dormant"), mkrow("tbot")]
d = tempfile.mkdtemp(); app.SENDLOG = os.path.join(d, "sends.jsonl"); app.DOCK_FILE = os.path.join(d, "dock.json")
with open(app.SENDLOG, "w") as fh:
    for rec in ({"ts": now - 900, "name": "sbot", "sender": "user", "rc": 0}, {"ts": now - 800, "name": "ghost", "sender": "user", "rc": 0},
                {"ts": now - 700, "name": "rbot", "sender": "user", "rc": 0}, {"ts": now - 600, "name": "qbot", "sender": "user", "rc": 0},
                {"ts": now - 10, "name": "sbot", "sender": "cct-harness-system", "rc": 0},     # the service's own nudge is not a chat of USER's
                {"ts": now - 5, "name": "rbot", "rc": None, "reason": "restart-in-flight"}):
        fh.write(json.dumps(rec) + "\n")
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"qbot": 1, "rbot": 1, "tbot": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
app.known_rows = lambda: {r["name"]: {**r, "mapping_uuid": "u-" + r["name"]} for r in rows}
app.agent_queued = lambda n: 2 if n == "qbot" else 0
app.STATE.update({"qbot": {"state": "working"}, "rbot": {"state": "input-busy"}})
app.SENDQ_ON = False
order, hold = [], threading.Event()
def run(cmd, **k):
    if cmd[:2] == ["cct", "send"] or cmd[:3] == ["cct", "send", "--fast"]:
        hold.wait(60); order.append(cmd[-1])
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL)
T_THEM = now - 120
ITEMS = {"qbot": [{"id": "1", "role": "user", "text": "first question", "ts": iso(now - 300)}, {"id": "2", "role": "tool", "text": "⚙ Bash ls", "ts": iso(now - 250)},
                  {"id": "3:relay1", "role": "peer", "who": "some-agent", "text": "agent chatter", "ts": iso(now - 200)}, {"id": "4", "role": "assistant", "text": "the answer is 42", "ts": iso(T_THEM)}],
         "rbot": [{"id": "1", "role": "assistant", "text": "old reply", "ts": iso(now - 900)}, {"id": "2", "role": "user", "text": "my last note", "ts": iso(now - 60)}]}
app.chat_payload = lambda name, *a, **k: (200, {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f",
                                                "token": "t", "rev": "r", "items": ITEMS.get(name, []), "more": False, "live_now": None, "sendq": app.send_queue_depth(name), "queued": 0})
rc = app.recent_chats()["recent"]
check("recent = people's sends, newest ACTIVITY first; nudges, restarts and unknown names dropped", [x["name"] for x in rc], ["rbot", "qbot", "sbot"])
check("each carries its last message (theirs or ours), truncated text", [(x["last"] or {}).get("who") for x in rc], ["me", "them", None])
check("unread counts their messages newer than the last-read mark", [x["unread"] for x in rc], [0, 1, 0])
code, r1 = app.dock_set({"seen": {"qbot": T_THEM}})
check("a last-read mark clears the unread count", (code, [x["unread"] for x in r1["recent"]]), (200, [0, 0, 0]))
app.dock_set({"seen": {"qbot": 5}}); check("a last-read mark only moves forward", app.dock_payload()["seen"]["qbot"], T_THEM)
code, r2 = app.dock_set({"touch": "tbot"})
check("opening a chat (touch) joins the recent list", (code, "tbot" in [x["name"] for x in r2["recent"]]), (200, True))
# D6: the box state of the old desktop dock (open / min / expanded / rev) is gone from the server: nothing on the page read it back
check("the old box fields are not in the answer any more", sorted(set(r2) & {"open", "min", "expanded", "rev"}), [])
check("a tab from before still sending them: alone it is a clean 400, next to a real field they are ignored", (app.dock_set({"open": ["qbot"], "min": [], "expanded": True})[0], app.dock_set({"open": ["qbot"], "expanded": True, "seen": {"qbot": 1}})[0]), (400, 200))
check("rejects junk (bad names, wrong types, nothing)", [app.dock_set(x)[0] for x in ({"touch": "a b"}, {"hide": 3}, {"seen": {"x": "y"}}, {"seen": []}, {})], [400] * 5)
check("state persists on disk (0600), without the old box fields", (sorted(json.load(open(app.DOCK_FILE))), oct(os.stat(app.DOCK_FILE).st_mode & 0o777)), (["hidden", "seen", "touched", "updated"], "0o600"))
json.dump({"open": ["qbot"], "min": ["qbot"], "expanded": True, "rev": 7, "seen": {"qbot": 3}, "touched": {}, "hidden": {}}, open(app.DOCK_FILE, "w"))
check("a dock file written before D6 still loads (its seen marks are kept, the box fields dropped)", app._dock_doc(), {"seen": {"qbot": 3}, "touched": {}, "hidden": {}})
app.dock_set({"seen": {"qbot": 0}}); app._RECENT_C[1] = None
os.unlink(app.DOCK_FILE)   # the browser part starts from nothing but the unread qbot message
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
check("served at GET /api/dock", sorted(json.load(urllib.request.urlopen(B + "/api/dock"))), ["archived", "human", "more", "recent", "seen", "stuck"])
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: playwright not installed"); sys.exit(1 if bad else 0)
vis = lambda pg, sel: pg.evaluate("s=>{const e=document.querySelector(s);if(!e)return false;const r=e.getBoundingClientRect();return r.width>0&&r.height>0}", sel)
with sync_playwright() as p:
    br = p.chromium.launch(); A = br.new_context(viewport={"width": 1300, "height": 900}).new_page(); errs = []
    A.on("pageerror", lambda e: errs.append(str(e)))
    A.goto(B + "/"); A.wait_for_selector("#dock .dkpill", timeout=30000)
    A.wait_for_function("/Chats/.test(document.querySelector('#dock .dkpill').textContent)&&document.querySelector('#dock .dkpill u')", timeout=15000)
    pw = A.eval_on_selector("#dock .dkpill", "e=>Math.round(e.getBoundingClientRect().width)")
    check("level 1: a small pill with the unread count, nothing else on screen", (pw < 140, A.inner_text("#dock .dkpill u"), vis(A, "#dock .dkpanel"), A.evaluate("document.querySelectorAll('#dock .dkbox').length")), (True, "1", False, 0))
    A.click("#dock .dkpill"); A.wait_for_selector("#dock .dkpanel .dkrow", timeout=10000)
    A.wait_for_function("document.querySelectorAll('#dock .dkrow').length>=3", timeout=15000)
    pw = A.eval_on_selector("#dock .dkpanel", "e=>Math.round(e.getBoundingClientRect().width)")
    check("level 2: a ~300px list, one row per recent agent, the human's last message first", (pw, A.eval_on_selector_all("#dock .dkrow", "e=>e.map(x=>x.dataset.dk)")), (300, ["qbot", "rbot", "sbot"]))
    check("rows: one-line preview of the last message (ours says 'You:'), relative time", A.eval_on_selector_all("#dock .dkrow", "e=>e.map(x=>[x.querySelector('.dkpv').textContent,/^\\d+[smhd]$/.test(x.querySelector('.dkrt span').textContent)])"), [["the answer is 42", True], ["You: my last note", True], ["no messages yet", True]])
    check("rows: state dots", A.eval_on_selector_all("#dock .dkrow .dkav i", "e=>e.map(x=>x.className)"), ["working", "input-busy", "dormant"])
    check("rows: queued badge (agent holds 2) wins over unread on qbot, none elsewhere", A.eval_on_selector_all("#dock .dkrow", "e=>e.map(x=>(x.querySelector('.dkrt u')||{}).textContent||'')"), ["2", "", ""])
    A.click("#dock .dkrow[data-dk=qbot]"); A.wait_for_selector(".cw.full", timeout=10000)
    A.wait_for_function("document.querySelector('.cw.full .cwlog').textContent.includes('the answer is 42')", timeout=10000)
    check("level 3: a click on a row opens the FULL chat (no box); the list stays as its left column", (A.evaluate("document.querySelectorAll('#dock .dkbox').length"), vis(A, "#dock .dkpanel"), A.evaluate("document.body.classList.contains('wa')")), (0, True, True))
    lg = A.inner_text(".cw.full .cwlog")
    check("the chat shows your messages and the agent's", ("first question" in lg, "answer is 42" in lg), (True, True))
    A.click("#dock .dkrow[data-dk=rbot]")
    try: A.wait_for_function("document.querySelector('.cw.full .cwh b')&&document.querySelector('.cw.full .cwh b').title==='rbot'", timeout=10000)
    except Exception: pass
    check("a click on another row switches the chat on the right (one chat, the list unchanged)", (A.evaluate("document.querySelectorAll('.cw.full').length"), A.evaluate("(document.querySelector('.cw.full .cwh b')||{}).title"), A.eval_on_selector_all("#dock .dkrow", "e=>e.length>=3")), (1, "rbot", True))
    A.click("#dock .dkrow[data-dk=qbot]"); A.wait_for_function("document.querySelector('.cw.full .cwh b').title==='qbot'", timeout=10000)
    # ---- the second device: a brand-new browser context (own localStorage) sees the same list and the same read marks
    Bc = br.new_context(viewport={"width": 1300, "height": 900}).new_page(); Bc.on("pageerror", lambda e: errs.append(str(e)))
    Bc.goto(B + "/"); Bc.wait_for_selector("#dock .dkpill", timeout=30000); Bc.click("#dock .dkpill"); Bc.wait_for_function("document.querySelectorAll('#dock .dkrow').length>=3", timeout=30000)
    rowsA = A.eval_on_selector_all("#dock .dkrow", "e=>e.map(x=>x.dataset.dk)")
    check("device B (own window): no chat open there (window state is per device), but the Recent chats list and its order are the shared ones", (Bc.evaluate("document.querySelectorAll('.cw.full').length"), Bc.eval_on_selector_all("#dock .dkrow", "e=>e.map(x=>x.dataset.dk)")), (0, rowsA))
    check("...and that order is the server's `human` times (opening a chat writes nothing to it)", (rowsA, rowsA == sorted(rowsA, key=lambda n: -json.load(urllib.request.urlopen(B + "/api/dock"))["human"][n])), (["qbot", "rbot", "sbot"], True))
    sv = json.load(urllib.request.urlopen(B + "/api/dock"))
    check("opening qbot's chat marked it read on the server (unread 0, seen mark stored)", ([x["unread"] for x in sv["recent"] if x["name"] == "qbot"], sv["seen"].get("qbot", 0) >= T_THEM), ([0], True))
    sel = ".cw.full .cwin textarea"
    A.fill(sel, "hello from the dock"); A.press(sel, "Enter")
    A.wait_for_function("/queued|sending/.test(document.querySelector('.cw.full .cwlog').textContent)", timeout=10000)
    check("a send shows queued/sending while delivery is held, nothing delivered yet", order, [])
    hold.set()
    A.wait_for_function("/delivered/.test(document.querySelector('.cw.full .cwlog').textContent)", timeout=15000)
    check("...and delivered once it leaves, through the same send path", order, ["hello from the dock"])
    A.keyboard.press("Escape"); A.wait_for_function("!document.querySelector('.cw.full')")
    A.wait_for_timeout(3500)   # a few polls of device B
    check("leaving a chat on A does nothing on B (per-device windows)", Bc.evaluate("document.querySelectorAll('.cw.full').length"), 0)
    Bc.click("#dock .dkpanel .dkph"); Bc.wait_for_selector("#dock .dkpill", timeout=15000); A.wait_for_timeout(3500)
    check("collapsing the list on B leaves A's list open (expanded is per device too)", (vis(A, "#dock .dkpanel"), vis(A, "#dock .dkpill")), (True, False))
    A.reload(); A.wait_for_selector("#dock .dkpanel", timeout=30000)
    A.wait_for_function("document.querySelectorAll('#dock .dkrow').length>=3", timeout=30000)   # the list is filled by the first /api/dock poll after the shell: do not count rows before it
    check("after a reload the root dashboard is back (a chat is never reopened by itself), the list unchanged", (A.evaluate("document.querySelectorAll('.cw.full').length"), A.eval_on_selector_all("#dock .dkrow", "e=>e.length>=3")), (0, True))
    A.evaluate("localStorage.clear()")
    # ---- a phone: pill -> list -> one full-width box; nothing wide covering the page
    ph = br.new_context(viewport={"width": 390, "height": 800}).new_page(); ph.on("pageerror", lambda e: errs.append(str(e)))
    ph.goto(B + "/"); ph.wait_for_selector("#dock .dkpanel .dkrow", timeout=30000); ph.wait_for_timeout(500)
    check("phone: the home screen is the Recent chats list: full screen, no collapsed pill", (ph.eval_on_selector("#dock .dkpanel", "e=>Math.round(e.getBoundingClientRect().width)"), ph.locator("#dock .dkpill").count()), (390, 0))
    pw = ph.eval_on_selector("#dock .dkpanel", "e=>Math.round(e.getBoundingClientRect().width)")
    check("phone: the list fits the screen (full screen)", pw <= 390, True)
    ph.click("#dock .dkrow[data-dk=qbot]"); ph.wait_for_selector(".cw.full .cwin textarea", timeout=15000)
    check("phone: a chat opens as the full-screen chat view (not a dock box) and the list steps aside", (ph.locator("#dock .dkbox").count(), vis(ph, ".cw.full"), vis(ph, "#dock .dkpanel")), (0, True, False))
    check("no horizontal page scroll on the phone", ph.evaluate("document.documentElement.scrollWidth<=innerWidth"), True)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
