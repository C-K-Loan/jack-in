#!/usr/bin/env python3
"""Window tiling, step 1: the full-screen chat view gets TABS across the top (desktop); a tab is a layout (a tree of tiles; this step shows one tile per tab). Part 1: the pure tree model (split / close / leaves).
Part 2 (Chromium, 1440 px): clicking a list row REPLACES the active tab's chat (as before tabs), a Cmd/Ctrl-click opens a NEW tab, a chat already in a tab activates that tab, the x / middle-click closes a tab and the
next one takes over, the bar and the chat do not overlap, the tabs persist per device across a reload. Phone: no tab bar."""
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
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
now = int(time.time()); NAMES = ["abot", "bbot", "cbot"]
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
    # ---- part 1: the tree model
    m = pg.evaluate("""(()=>{const L=wsLeaf, a=L('a'); const s1=wsSplitAt(a,'a','h','b'); const s2=wsSplitAt(s1,'b','v','c');
      return {leaves:wsLeaves(s2), dup:wsLeaves(wsSplitAt(s2,'a','h','c')), shape:[s2.k,s2.dir,s2.b.k,s2.b.dir], c1:wsLeaves(wsClose(s2,'b')), c2:wsClose(a,'a'), c3:wsLeaves(wsClose(s2,'a')), clamp:wsSplit(a,a,'h',5).ratio}})()""")
    check("model: split right then split the new tile down: three leaves in reading order", m["leaves"], ["a", "b", "c"])
    check("model: an agent already in the tree is not added twice; the tree is split h then v", (m["dup"], m["shape"]), (["a", "b", "c"], ["split", "h", "split", "v"]))
    check("model: closing a tile gives its room to the sibling; closing the last leaf gives null", (m["c1"], m["c2"], m["c3"]), (["a", "c"], None, ["b", "c"]))
    check("model: the split ratio is clamped (15..85 %)", m["clamp"], 0.85)
    # ---- part 2: tabs
    pg.evaluate("openFullChat('abot')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=20000)
    tabs = lambda: pg.evaluate("[...document.querySelectorAll('#wstabs .wst')].map(t=>[t.textContent.replace('×',''),t.classList.contains('on')])")
    check("opening a chat shows the tab bar with ONE tab, active", tabs(), [["abot", True]])
    pg.evaluate("dkOpen('bbot')"); pg.wait_for_function("document.querySelector('.cw.full b')&&document.querySelector('#wstabs .wst.on')&&document.querySelector('#wstabs .wst.on').textContent.includes('bbot')", timeout=20000)
    check("a plain click on another chat REPLACES the active tab's chat (still one tab)", tabs(), [["bbot", True]])
    pg.evaluate("dkPush({touch:'cbot'})"); pg.wait_for_selector('#dock .dkrow[data-dk="cbot"]', timeout=20000)
    pg.click('#dock .dkrow[data-dk="cbot"]', modifiers=["Control"]); pg.wait_for_function("document.querySelectorAll('#wstabs .wst').length===2", timeout=20000)
    check("a Cmd/Ctrl-click opens a NEW tab, which becomes active", tabs(), [["bbot", False], ["cbot", True]])
    pg.wait_for_selector(".cw.full .cwin textarea", timeout=20000)
    pg.click("#wstabs .wst:first-child b"); pg.wait_for_function("document.querySelector('#wstabs .wst.on').textContent.includes('bbot')&&document.querySelector('.cw.full')", timeout=20000)
    check("clicking a tab switches to its chat", tabs(), [["bbot", True], ["cbot", False]])
    pg.evaluate("dkOpen('cbot')"); pg.wait_for_function("document.querySelector('#wstabs .wst.on').textContent.includes('cbot')", timeout=20000)
    check("opening a chat that already has a tab activates that tab (no duplicate, no replace)", tabs(), [["bbot", False], ["cbot", True]])
    geo = pg.evaluate("(()=>{const t=document.getElementById('wstabs').getBoundingClientRect(),c=document.querySelector('.cw.full').getBoundingClientRect();return [Math.round(t.bottom),Math.round(c.top),Math.round(c.bottom),innerHeight,Math.round(t.left),Math.round(c.left)]})()")
    check("the bar sits above the chat (no overlap), the chat reaches the bottom, both start right of the list", (geo[0] <= geo[1], geo[2] == geo[3], geo[4] == geo[5]), (True, True, True))
    pg.reload(); pg.wait_for_function("window.__dkReady", timeout=30000)
    check("the tabs survive a reload (per device, localStorage)", json.loads(pg.evaluate("localStorage.getItem('cctws')"))["tabs"].__len__(), 2)
    pg.evaluate("openFullChat('cbot')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=20000)
    check("... and come back with the chat that is opened", tabs(), [["bbot", False], ["cbot", True]])
    pg.click("#wstabs .wst.on i"); pg.wait_for_function("!document.querySelector('.cw.full')||document.querySelector('#wstabs .wst.on').textContent.includes('bbot')", timeout=20000)
    pg.wait_for_selector(".cw.full .cwin textarea", timeout=20000)
    check("closing the active tab (x) moves to the neighbour tab", tabs(), [["bbot", True]])
    pg.click("#wstabs .wst.on i"); pg.wait_for_function("!document.querySelector('.cw.full')", timeout=20000)
    check("closing the last tab leaves the full chat; the bar is gone", (pg.evaluate("document.body.classList.contains('ws')"), pg.is_visible("#wstabs")), (False, False))
    pg.close()
    ph = br.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True); errs2 = []; ph.on("pageerror", lambda e: errs2.append(str(e)))
    ph.goto(B + "/"); ph.wait_for_function("window.__dkReady", timeout=30000)
    ph.evaluate("openFullChat('abot')"); ph.wait_for_selector(".cw.full .cwin textarea", timeout=20000)
    check("phone: no tab bar (splits and tabs are desktop; the phone has its own strip later)", (ph.evaluate("document.body.classList.contains('ws')"), ph.is_visible("#wstabs")), (False, False))
    check("no page errors", (page_errors(errs), page_errors(errs2)), ([], []))
    br.close()
sys.exit(1 if bad else 0)
