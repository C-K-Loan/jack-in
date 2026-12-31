#!/usr/bin/env python3
"""Agents table (USER 12-02): the Fleet label and the Org label look the same: same weight, size and font (the Fleet cell was bold plain text, the Org cell a lighter pill). Chromium desktop, fixture server."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1500, "height": 900}); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0", timeout=30000); pg.wait_for_timeout(600)
        st = pg.evaluate("""(()=>{const th=[...document.querySelectorAll('#atab thead th')].map(t=>t.textContent.trim().toLowerCase());const fi=th.indexOf('fleet'),oi=th.indexOf('org');
          for(const tr of document.querySelectorAll('#tb tr.row')){const td=tr.children;const f=td[fi]&&td[fi].querySelector('.b'),o=td[oi]&&td[oi].querySelector('.b');
            if(f&&o){const g=e=>{const c=getComputedStyle(e);return [c.fontWeight,c.fontSize,c.fontFamily,c.color]};return {fi,oi,f:g(f),o:g(o),ft:f.textContent,ot:o.textContent}}}return {fi,oi}})()""")
        check("found a row with both a fleet and an org label", "f" in st, st)
        if "f" in st:
            check(f"Fleet ('{st['ft']}') and Org ('{st['ot']}') labels share weight, size, font and colour", st["f"] == st["o"], (st["f"], st["o"]))
        check("no page errors", not errs, errs[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
