#!/usr/bin/env python3
"""Profile stat tiles: all tiles of the header row get a real width (none squeezed to a sliver or clipped) at wide, normal and narrow desktop widths."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, subprocess, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch()
        for w in (1100, 1500, 1700, 2000):
            pg = b.new_page(viewport={"width": w, "height": 900}); pg.goto(f"http://127.0.0.1:{PORT}/"); pg.evaluate("localStorage.setItem('dashLayout','cards')")
            pg.goto(f"http://127.0.0.1:{PORT}/#p=f:alpha"); pg.reload(); pg.wait_for_selector("#cards .pstats .pst", timeout=15000)
            r = pg.evaluate("(()=>{const g=document.querySelector('#cards .pstats'),t=[...g.children];return {n:t.length,min:Math.min(...t.map(x=>x.getBoundingClientRect().width)),clip:t.some(x=>x.scrollWidth>x.clientWidth),right:Math.max(...t.map(x=>x.getBoundingClientRect().right))<=g.getBoundingClientRect().right+1}})()")
            ok = r["n"] >= 6 and r["min"] >= 80 and not r["clip"] and r["right"]
            print(("ok   " if ok else "FAIL ") + f"{w}px: {r['n']} tiles, narrowest {r['min']:.0f}px, no clipping", "" if ok else r); bad += not ok
            pg.close()
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
