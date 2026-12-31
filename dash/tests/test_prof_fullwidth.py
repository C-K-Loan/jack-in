#!/usr/bin/env python3
"""Fleet/org profiles use the full page width (no 1240px centred column) at wide viewports."""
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
        for w, hs in ((1900, "f:alpha"), (2500, "f:alpha"), (1900, "o:Orgless")):
            pg = b.new_page(viewport={"width": w, "height": 900}); pg.goto(f"http://127.0.0.1:{PORT}/"); pg.evaluate("localStorage.setItem('dashLayout','cards')")
            pg.goto(f"http://127.0.0.1:{PORT}/#p={hs}"); pg.reload(); pg.wait_for_selector("#cards .prof", timeout=15000)
            r = pg.evaluate("(()=>{const q=document.querySelector('#cards .prof').getBoundingClientRect(),m=document.querySelector('#sessions').getBoundingClientRect();return [q.width,m.width,q.left-m.left,m.right-q.right,document.documentElement.scrollWidth>innerWidth]})()")
            ok = r[0] >= r[1] - 40 and r[2] < 30 and not r[4]
            print(("ok   " if ok else "FAIL ") + f"{w}px {hs}: profile {r[0]:.0f}px of {r[1]:.0f}px, no page scroll", "" if ok else r); bad += not ok
            pg.close()
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
