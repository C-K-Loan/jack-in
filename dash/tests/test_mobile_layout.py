#!/usr/bin/env python3
"""Phone layout (iPhone 15 = 393x852, also 375 and 430): no horizontal page scroll, a compact header, tap targets >= 40 px, the agent rows show only the useful fields;
and the DESKTOP (1300 px) keeps its full table and all-filters header untouched."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import os, subprocess, sys, time, urllib.request
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
H = lambda pg, sel: pg.evaluate(f"(()=>{{const e=document.querySelector({sel!r});if(!e)return -1;const r=e.getBoundingClientRect();return r.width&&r.height?Math.round(r.height):0}})()")
VIS = lambda pg, sel: pg.evaluate(f"(()=>{{const e=document.querySelector({sel!r});return !!e&&getComputedStyle(e).display!=='none'&&e.getBoundingClientRect().width>0}})()")
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); errs = []
        for w, h in ((393, 852), (375, 667), (430, 932)):
            ctx = b.new_context(viewport={"width": w, "height": h}, device_scale_factor=2, is_mobile=True, has_touch=True)
            pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0", timeout=30000); time.sleep(1)
            for name, js in (("table", "setLayout('table');setView('agents')"), ("cards", "setLayout('cards')"), ("tree", "setLayout('tree')"), ("fleets", "setLayout('table');setView('fleets')"), ("orgs", "setView('orgs')"), ("tasks", "setView('tasks')")):
                pg.evaluate(js); time.sleep(0.6)
                over = pg.evaluate("document.documentElement.scrollWidth-innerWidth")
                check(f"{w}: {name}: no horizontal page scroll", over <= 0, over)
            fl = pg.evaluate("(()=>{const r=rows.find(x=>x.fleet);return r&&r.fleet})()")
            pg.evaluate(f"history.pushState({{}},'','/fleet/{fl}');applyLoc()"); time.sleep(1)
            lg, hd = pg.evaluate("[Math.round(document.querySelector('.plogo').getBoundingClientRect().width),Math.round(document.querySelector('.phd').getBoundingClientRect().height)]")
            tiles = pg.evaluate("[...document.querySelectorAll('.phd .pst')].map(e=>Math.round(e.getBoundingClientRect().top))")
            check(f"{w}: fleet page logo <= 64 px, header block <= 290 px (was 96 px / ~420)", lg <= 64 and hd <= 290, (lg, hd))
            check(f"{w}: fleet page tiles sit 3 a row", len({t for t in tiles}) <= 3 and len(tiles) >= 3, tiles)
            check(f"{w}: fleet page has no horizontal scroll", pg.evaluate("document.documentElement.scrollWidth-innerWidth") <= 0)
            pg.evaluate("history.pushState({},'','/');applyLoc()"); time.sleep(0.5)
            pg.evaluate("setLayout('table');setView('agents')"); time.sleep(0.5)
            hh = H(pg, "header")
            check(f"{w}: header is compact (< 200 px; was 233-279)", 0 < hh < 200, hh)
            check(f"{w}: all/active/inactive sit behind the filters button", not VIS(pg, "#act"))
            for sel in ("#hdrtoggle", "#vmode button", "#vlay button", "header input#q", "#tb button.kill", "nav .tab", "#stchips .stat"):
                v = H(pg, sel); check(f"{w}: tap target {sel} >= 40 px", v >= 40, v)
            hid = pg.evaluate("(()=>{const tr=document.querySelector('#tb tr.row');return [7,9,10,11,12].map(i=>getComputedStyle(tr.children[i-1]).display)})()")
            check(f"{w}: model/org/RAM/age/tokens are not shown on a phone row", hid == ["none"] * 5, hid)
            rh = pg.evaluate("Math.round(document.querySelector('#tb tr.row').getBoundingClientRect().height)")
            check(f"{w}: an agent row is <= 130 px (was ~175)", 0 < rh <= 130, rh)
            pg.fill("#q", "zzz"); time.sleep(0.3)
            check(f"{w}: clear-filters pill stays and is >= 40 px", VIS(pg, "#clrf") and H(pg, "#clrf") >= 40, H(pg, "#clrf"))
            pg.evaluate("document.getElementById('q').value='';render()")
            ctx.close()
        ctx = b.new_context(viewport={"width": 1300, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0", timeout=30000); time.sleep(1)
        cols = pg.evaluate("(()=>{const tr=document.querySelector('#tb tr.row');return [7,9,10,11,12].map(i=>getComputedStyle(tr.children[i-1]).display)})()")
        check("desktop 1300: every column is still shown", "none" not in cols, cols)
        check("desktop 1300: the all/active/inactive control and the engine/state filters are in the header", VIS(pg, "#act") and VIS(pg, "#eng") and VIS(pg, "#st"))
        check("desktop 1300: header is one compact band (< 130 px)", 0 < H(pg, "header") < 130, H(pg, "header"))
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
