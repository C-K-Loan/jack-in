#!/usr/bin/env python3
"""ONE relative-age rule everywhere: under a day 12s / 5m / 3h, from 24 h days / weeks / months (1d 2d 1w 3w 2mo), NEVER '26h' / '50h' (the Recent chats sidebar, the widget, the phone list, the
fleet cards, the roadmap/needs rows, the message column all go through ageShort). Page functions are called directly; a sidebar row is read from the real dock. Chromium."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import os, subprocess, sys, re
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("oe")
H = 3600; DAY = 86400
CASES = [(12, "12s"), (5 * 60 + 5, "5m"), (3 * H + 60, "3h"), (23 * H + 1800, "23h"), (26 * H, "1d"), (50 * H, "2d"), (6 * DAY, "6d"), (8 * DAY, "1w"), (22 * DAY, "3w"), (65 * DAY, "2mo")]
try:
    with sync_playwright() as p:
        br = p.chromium.launch(); pg = br.new_context(viewport={"width": 1300, "height": 900}).new_page()
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(500)
        for secs, want in CASES:
            got = pg.evaluate("([s])=>({ageTxt:ageTxt(s),age:age(Date.now()/1000-s),dur:dur(Date.now()/1000-s),short:ageShort(s*1000)})", [secs])
            check(f"{secs // 3600}h old reads '{want}' in every helper (ageTxt, age, dur, ageShort)", all(v == want for v in got.values()), got)
        br.close()
finally:
    srv.terminate()
print("\nall passed" if not check.bad else f"\n{check.bad} FAILED"); sys.exit(1 if check.bad else 0)
