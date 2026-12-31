#!/usr/bin/env python3
"""Window tiling, step 2: SPLITS + keyboard in the full chat view (desktop). Option+\\ splits right, Option+- splits down (the next chat picked in the list opens in the new tile), Option+arrows move the focus, Option+W closes the
focused tile, Option+Z zooms it, Option+]/[ switch tabs. Tiles are real rectangles of the work area with draggable dividers; typing goes to the FOCUSED tile only (marked); the layout persists per device; at most 6 tiles.
Pure geometry (wsRects / wsNeighbour) is checked in the page; the rest drives the real keys and the mouse."""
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
now = int(time.time()); NAMES = ["abot", "bbot", "cbot", "dbot"]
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
    # ---- pure geometry
    g = pg.evaluate("""(()=>{const t=wsSplit(wsLeaf('a'),wsSplit(wsLeaf('b'),wsLeaf('c'),'v',.5),'h',.5),out={},divs=[];wsRects(t,{x:100,y:0,w:1000,h:800},out,divs,'',6);
      return {out,nd:divs.length,left:wsNeighbour(out,'b','left'),right:wsNeighbour(out,'a','right'),down:wsNeighbour(out,'b','down'),up:wsNeighbour(out,'c','up'),none:wsNeighbour(out,'a','left')}})()""")
    check("geometry: a | (b over c): a takes the left half minus half the gutter, b/c stack on the right, two dividers", (g["out"]["a"], g["out"]["b"]["x"], g["out"]["c"]["y"] > g["out"]["b"]["y"], g["nd"]), ({"x": 100, "y": 0, "w": 497, "h": 800}, 603, True, 2))
    check("geometry: neighbours by rectangles (left of b = a, right of a = the nearest on the right, down from b = c, up from c = b, nothing left of a)", (g["left"], g["right"] in ("b", "c"), g["down"], g["up"], g["none"]), ("a", True, "c", "b", None))
    # ---- real use
    pg.evaluate("openFullChat('abot')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=20000)
    for n in ("bbot", "cbot", "dbot"): pg.evaluate("n=>dkPush({touch:n})", n)
    pg.wait_for_selector('#dock .dkrow[data-dk="dbot"]', timeout=20000)
    pg.keyboard.press("Alt+Backslash"); pg.wait_for_function("document.querySelector('#toasts')&&document.querySelector('#toasts').textContent.includes('on the right')", timeout=5000)
    pg.click('#dock .dkrow[data-dk="bbot"]'); pg.wait_for_function("document.querySelectorAll('.cw.full.tile').length===2", timeout=20000)
    pg.wait_for_timeout(400)
    rect = lambda n: pg.evaluate("n=>{const c=CH.get(n),e=c&&c.tr&&c.tr.querySelector('.cw');if(!e)return null;const r=e.getBoundingClientRect();return [Math.round(r.left),Math.round(r.top),Math.round(r.width),Math.round(r.height)]}", n)
    ra, rb = rect("abot"), rect("bbot")
    check("Option+\\ then a list pick: two tiles side by side, same top and height, below the 34 px bar, right of the list", (ra[1] == rb[1] == 34, ra[3] == rb[3] == 900 - 34, ra[0] == 360, ra[0] + ra[2] < rb[0], rb[0] + rb[2] == 1440), (True, True, True, True, True))
    check("the new tile is focused (marked), the other is not", pg.evaluate("[...document.querySelectorAll('.cw.tile')].map(e=>[e.closest('tr').previousElementSibling.dataset.n,e.classList.contains('tfocus')])"), [["abot", False], ["bbot", True]])
    pg.fill('.cw.tile.tfocus textarea', "to b only")
    check("typing goes to the focused tile only", pg.evaluate("[...document.querySelectorAll('.cw.tile textarea')].map(t=>t.value)"), ["", "to b only"])
    pg.keyboard.press("Alt+ArrowLeft"); pg.wait_for_timeout(200)
    check("Option+Left moves the focus to the left tile (and the cursor to its composer)", (pg.evaluate("document.querySelector('.cw.tile.tfocus').closest('tr').previousElementSibling.dataset.n"), pg.evaluate("document.activeElement&&document.activeElement.closest('.cw.tile')===document.querySelector('.cw.tile.tfocus')")), ("abot", True))
    pg.keyboard.press("Alt+ArrowRight"); pg.wait_for_timeout(200)
    pg.keyboard.press("Alt+Minus"); pg.wait_for_function("document.querySelector('#toasts').textContent.includes('below')", timeout=5000)
    pg.click('#dock .dkrow[data-dk="cbot"]'); pg.wait_for_function("document.querySelectorAll('.cw.full.tile').length===3", timeout=20000); pg.wait_for_timeout(400)
    rb, rc = rect("bbot"), rect("cbot")
    check("Option+- then a pick: the new tile sits BELOW the focused one (same left and width, lower top)", (rb[0] == rc[0], rb[2] == rc[2], rc[1] > rb[1] + rb[3] - 1), (True, True, True))
    # divider drag
    dv = pg.evaluate("[...document.querySelectorAll('#wsdivs .wsd.h')].map(d=>{const r=d.getBoundingClientRect();return [r.left+r.width/2,r.top+r.height/2]})")
    pg.mouse.move(dv[0][0], dv[0][1]); pg.mouse.down(); pg.mouse.move(dv[0][0] - 300, dv[0][1], steps=6); pg.mouse.up(); pg.wait_for_timeout(300)
    ra2 = rect("abot")
    check("dragging the vertical divider left makes the left tile narrower; the ratio is saved", (ra2[2] < ra[2] - 200, 0.15 <= json.loads(pg.evaluate("localStorage.getItem('cctws')"))["tabs"][0]["tree"]["ratio"] < 0.45), (True, True))
    pg.keyboard.press("Alt+KeyZ"); pg.wait_for_timeout(300)
    vis = pg.evaluate("[...document.querySelectorAll('.cw.full.tile')].filter(e=>getComputedStyle(e).display!=='none').length")
    check("Option+Z zooms the focused tile to the whole work area (others hidden, no dividers)", (vis, pg.evaluate("document.querySelectorAll('#wsdivs .wsd').length")), (1, 0))
    pg.keyboard.press("Alt+KeyZ"); pg.wait_for_timeout(300)
    check("Option+Z again restores the layout", pg.evaluate("[...document.querySelectorAll('.cw.full.tile')].filter(e=>getComputedStyle(e).display!=='none').length"), 3)
    pg.keyboard.press("Alt+KeyW"); pg.wait_for_function("document.querySelectorAll('.cw.full.tile').length===2", timeout=10000)
    check("Option+W closes the focused tile; the neighbour takes its room (two tiles left)", sorted(pg.evaluate("[...document.querySelectorAll('.cw.tile')].map(e=>e.closest('tr').previousElementSibling.dataset.n)")), ["abot", "bbot"])
    # reload restores
    pg.reload(); pg.wait_for_function("window.__dkReady", timeout=30000)
    pg.evaluate("openFullChat('abot')"); pg.wait_for_function("document.querySelectorAll('.cw.full.tile').length===2", timeout=20000)
    check("after a reload, opening a chat of the saved tab brings its tiles back", len(pg.query_selector_all(".cw.full.tile")), 2)
    # a click in the list with tiles replaces the FOCUSED tile
    pg.wait_for_timeout(600); f0 = pg.evaluate("WS.tabs[0].focus")   # which tile has focus after the reload is whichever the page settled on (saved focus vs the chat just opened): the check is that THAT one is replaced
    pg.click('#dock .dkrow[data-dk="dbot"]'); pg.wait_for_function("[...document.querySelectorAll('.cw.tile')].some(e=>e.closest('tr').previousElementSibling.dataset.n==='dbot')", timeout=20000)
    check("a plain list click puts the chat into the FOCUSED tile (the layout stays, two tiles)", (len(pg.query_selector_all(".cw.full.tile")), sorted(pg.evaluate("[...document.querySelectorAll('.cw.tile')].map(e=>e.closest('tr').previousElementSibling.dataset.n)"))), (2, sorted(({"abot", "bbot"} - {f0}) | {"dbot"})))
    # cap
    r6 = pg.evaluate("(()=>{const t=wsActive();t.tree=['q1','q2','q3','q4','q5','q6'].map(wsLeaf).reduce((a,b)=>wsSplit(a,b,'h',.5));t.focus='q1';return wsSplitOpen('zzz','h')})()")
    check("at most 6 tiles per tab: the 7th split is refused", r6, False)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
