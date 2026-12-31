#!/usr/bin/env python3
"""Window tiling, step 4: drag a list row onto the chat area (desktop) and the phone strip. Dropping on the right/left/bottom/top quarter of a tile splits that tile there (new chat right / left / below / above),
the middle replaces the chat, the tab bar opens a new tab, a full tile set refuses a 7th. Phone: no splits; the chats opened are a swipeable strip of tabs above the full chat (shown from 2 chats on, one chat
visible, the full chat starts below it), a tap on a chip switches, the strip scrolls sideways when it is long."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, sys, threading, time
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
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
now = int(time.time()); NAMES = ["abot", "bbot", "cbot", "dbot"] + [f"x{i}bot" for i in range(6)]
def mk(n): return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-c", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [mk(n) for n in NAMES]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {n: 1 for n in NAMES}
app.known_rows = lambda: {n: {"name": n, "engine": "claude", "mapping_uuid": "u-" + n} for n in NAMES}
app.chat_payload = lambda name, *a, **k: (200, {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "token": "t", "rev": "r", "items": [], "more": False, "live_now": None})
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1440, "height": 900}); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    pg.evaluate("openFullChat('abot')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=20000)
    for n in NAMES[1:5]: pg.evaluate("n=>dkPush({touch:n})", n)
    pg.wait_for_selector('#dock .dkrow[data-dk="dbot"]', timeout=20000)
    # wait for the real condition, never a fixed sleep: every tile's DOM box equals the rect the layout model gave it (wsApply has run and the tiles are built), and no drag is still in flight
    SETTLED = "(()=>{if(WS_DRAG)return false;const t=wsActive(),ls=wsLeaves(t.tree);if(ls.length<2)return!!document.querySelector('.cw.full')&&!document.querySelector('.cw.tile');return ls.every(n=>{const r=WS_RECTS[n],c=CH.get(n),cw=c&&c.tr&&c.tr.querySelector('.cw');if(!r||!cw||!cw.classList.contains('tile'))return false;const b=cw.getBoundingClientRect();return Math.abs(b.left-r.x)<1.5&&Math.abs(b.top-r.y)<1.5&&Math.abs(b.width-r.w)<1.5&&Math.abs(b.height-r.h)<1.5})})()"
    settle = lambda: pg.wait_for_function(SETTLED, timeout=20000)
    order = lambda: pg.evaluate("(()=>{const t=wsActive();return wsLeaves(t.tree)})()")
    ROW = "n=>{const e=document.querySelector('#dock .dkrow[data-dk=\"'+n+'\"]');if(!e||!e.getClientRects().length)return null;const r=e.getBoundingClientRect();return[r.x+r.width/2,r.y+r.height/2]}"
    def drag(n, sel, x, y):
        # a real drag, step by step: the browser only starts a drag after the pointer moves off the row, and only drops where the LAST dragover was accepted. One big jump (drag_and_drop) can skip that under load, so move in steps and wait for the drop overlay (the app's own "dragover accepted" signal) before releasing.
        # The dock list re-renders as pushes land (under load that can be late) and a re-render under the pointer cancels the drag: so read the row's place fresh each try and, if the overlay never shows, release and grab again (the wait is for the overlay, not a sleep).
        settle(); tb = pg.locator(sel).first.bounding_box()
        for _attempt in range(4):
            pg.wait_for_function("(" + ROW + ")(" + json.dumps(n) + ")!==null", timeout=20000)
            sx, sy = pg.evaluate(ROW, n); tx, ty = tb["x"] + x, tb["y"] + y
            pg.mouse.move(sx, sy); pg.mouse.down(); pg.mouse.move(sx + 6, sy + 6, steps=4); pg.mouse.move(tx, ty, steps=12); pg.mouse.move(tx + 1, ty, steps=2)
            try: pg.wait_for_selector("#wsdrop.on", state="attached", timeout=5000); pg.mouse.up(); return
            except Exception:
                pg.mouse.up(); settle()
        raise AssertionError(f"drag of {n} never got its drop overlay")
    check("list rows are draggable on a desktop", pg.get_attribute('#dock .dkrow[data-dk="bbot"]', "draggable"), "true")
    settle()
    box = pg.evaluate("(()=>{const r=document.querySelector('.cw.full').getBoundingClientRect();return [r.width,r.height]})()")
    drag("bbot", ".cw.full", box[0] - 20, box[1] / 2); pg.wait_for_function("document.querySelectorAll('.cw.full.tile').length===2", timeout=20000)
    check("drop on the RIGHT edge of the only tile: split right, the new chat is on the right and focused", (order(), pg.evaluate("wsActive().focus")), (["abot", "bbot"], "bbot"))
    settle()
    r = pg.evaluate("n=>{const e=CH.get(n).tr.querySelector('.cw').getBoundingClientRect();return [e.left,e.top,e.width,e.height]}", "abot")
    pg.mouse.move(5, 5)
    # drop on the LEFT edge of abot's tile
    drag("cbot", "body", r[0] + 15, r[1] + r[3] / 2); pg.wait_for_function("document.querySelectorAll('.cw.full.tile').length===3", timeout=20000)
    check("drop on the LEFT edge of a tile: the new chat goes BEFORE it (left)", order(), ["cbot", "abot", "bbot"])
    settle()
    rb = pg.evaluate("n=>{const e=CH.get(n).tr.querySelector('.cw').getBoundingClientRect();return [e.left,e.top,e.width,e.height]}", "bbot")
    drag("dbot", "body", rb[0] + rb[2] / 2, rb[1] + rb[3] - 15); pg.wait_for_function("document.querySelectorAll('.cw.full.tile').length===4", timeout=20000)
    settle()
    ra, rd = pg.evaluate("n=>{const e=CH.get(n).tr.querySelector('.cw').getBoundingClientRect();return [e.left,e.top,e.width,e.height]}", "bbot"), pg.evaluate("n=>{const e=CH.get(n).tr.querySelector('.cw').getBoundingClientRect();return [e.left,e.top,e.width,e.height]}", "dbot")
    check("drop on the BOTTOM edge: the new chat sits below, same left and width", (order(), round(ra[0]) == round(rd[0]), round(ra[2]) == round(rd[2]), rd[1] > ra[1]), (["cbot", "abot", "bbot", "dbot"], True, True, True))
    pg.evaluate("dkPush({touch:'x1bot'})"); pg.wait_for_selector('#dock .dkrow[data-dk="x1bot"]', timeout=20000)
    # replace (middle)
    settle()
    rc = pg.evaluate("n=>{const e=CH.get(n).tr.querySelector('.cw').getBoundingClientRect();return [e.left,e.top,e.width,e.height]}", "cbot")
    drag("x1bot", "body", rc[0] + rc[2] / 2, rc[1] + rc[3] / 2); pg.wait_for_function("wsLeaves(wsActive().tree).includes('x1bot')", timeout=20000)
    check("drop in the MIDDLE of a tile replaces its chat (still four tiles)", (len(order()), "cbot" in order()), (4, False))
    for n in ("x2bot", "x3bot"):
        pg.evaluate("n=>dkPush({touch:n})", n)
    pg.evaluate("(()=>{const t=wsActive();t.tree=['q1','q2','q3','q4','q5','q6'].map(wsLeaf).reduce((a,b)=>wsSplit(a,b,'h',.5));t.focus='q1'})()")
    check("a full tile set (6) refuses another split", pg.evaluate("wsLeaves(wsActive().tree).length"), 6)
    pg.evaluate("(()=>{const t=wsActive();t.tree=wsLeaf('abot');t.focus='abot';wsSave();wsApply()})()"); settle()
    n0 = pg.evaluate("WS.tabs.length")
    drag("bbot", "#wstabs", 600, 12); pg.wait_for_function("n=>WS.tabs.length===n+1", arg=n0, timeout=20000)
    check("drop on the tab bar opens the chat in a NEW tab", (pg.evaluate("WS.tabs.length"), pg.evaluate("wsActive().tree.name")), (n0 + 1, "bbot"))
    pg.close()
    # ---- phone
    ph = br.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True); errs2 = []; ph.on("pageerror", lambda e: errs2.append(str(e)))
    ph.goto(B + "/"); ph.wait_for_function("window.__dkReady", timeout=30000)
    ph.evaluate("openFullChat('abot')"); ph.wait_for_selector(".cw.full .cwin textarea", timeout=20000)
    check("phone: ONE open chat shows no strip (as before)", (ph.evaluate("document.body.classList.contains('wsp')"), ph.is_visible("#wstabs")), (False, False))
    ph.evaluate("leaveFull();openFullChat('bbot')"); ph.wait_for_function("document.body.classList.contains('wsp')", timeout=20000); ph.wait_for_selector(".cw.full .cwin textarea", timeout=20000)
    chips = lambda: ph.evaluate("[...document.querySelectorAll('#wstabs .wst')].map(t=>[t.textContent.replace('×',''),t.classList.contains('on')])")
    check("phone: two chats opened = a strip of two chips, the current one marked", chips(), [["abot", False], ["bbot", True]])
    g = ph.evaluate("(()=>{const s=document.getElementById('wstabs').getBoundingClientRect(),c=document.querySelector('.cw.full').getBoundingClientRect();return [Math.round(s.top),Math.round(s.bottom),Math.round(c.top),Math.round(c.bottom),innerHeight,document.querySelectorAll('.cw.full').length]})()")
    check("phone: the strip is at the top, the full chat starts below it and reaches the bottom; one chat visible", (g[0], g[1] <= g[2], g[3] == g[4], g[5]), (0, True, True, 1))
    ph.tap("#wstabs .wst:first-child b"); ph.wait_for_function("document.querySelector('#wstabs .wst.on').textContent.includes('abot')&&document.querySelector('.cw.full')", timeout=20000)
    check("phone: a tap on a chip switches to that chat", chips(), [["abot", True], ["bbot", False]])
    for n in NAMES[2:]: ph.evaluate("n=>{leaveFull();openFullChat(n)}", n); ph.wait_for_function("n=>WS.tabs.some(t=>t.tree.name===n)", arg=n, timeout=20000)
    ph.wait_for_function("document.querySelectorAll('#wstabs .wst').length===WS.tabs.length", timeout=20000)   # the strip has one chip per open chat
    sw = ph.evaluate("(()=>{const s=document.getElementById('wstabs');return [s.scrollWidth>s.clientWidth,getComputedStyle(s).overflowX,WS.tabs.length]})()")
    check("phone: a long strip scrolls sideways (swipe) and keeps at most 8 chats", (sw[0], sw[1], sw[2] <= 8), (True, "auto", True))
    check("phone: still no splits (one full chat, no tiles)", ph.evaluate("document.querySelectorAll('.cw.tile').length"), 0)
    check("no page errors", (page_errors(errs), page_errors(errs2)), ([], []))
    br.close()
sys.exit(1 if bad else 0)
