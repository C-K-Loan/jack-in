#!/usr/bin/env python3
"""The "by state" toggle (parity gap 4) on the deterministic fixture: off by default (agents table shown), on = the four groups replace the agents table, the choice survives
a reload (localStorage dashGroups), off again restores the table, the fleets view is untouched, and a row opens its chat. Zero console errors. Skipped without playwright."""
from _port import free_port
import _bootstrap  # noqa: F401  (isolate the host profile/DB before importing the app)
import _t
import os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("oe", extra='arrow')
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1400, "height": 900})
        errs = []; pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_selector("#atab tr.row", timeout=15000)
        ev = pg.evaluate
        check("off by default: the agents table is shown, the groups panel is hidden", ev("!document.getElementById('atab').hidden&&getComputedStyle(document.getElementById('atab')).display!=='none'&&document.getElementById('grpv').hidden"))
        check("off by default: the script is not even loaded", ev("typeof window.__grpSync")  == "undefined")
        pg.check("#vgrp"); pg.wait_for_selector("#grpv h3", timeout=10000)
        check("on: four group headings in order", ev("[...document.querySelectorAll('#grpv h3')].map(h=>h.dataset.g)") == ["needs-input", "ready-for-review", "working", "idle"])
        check("on: the table is hidden and the panel shown", ev("getComputedStyle(document.getElementById('atab')).display==='none'&&!document.getElementById('grpv').hidden"))
        names = ev("[...document.querySelectorAll('#grpv .gr')].map(r=>r.dataset.n)")
        check("every live agent is in exactly one group", len(names) == len(set(names)) and {"alpha-manager", "beta-manager", "review-agent"} <= set(names), names)
        check("the choice is stored", ev("localStorage.getItem('dashGroups')") == "1")
        pg.reload(); pg.wait_for_selector("#grpv h3", timeout=10000)
        check("after a reload it is still on", ev("document.getElementById('vgrp').checked&&!document.getElementById('grpv').hidden&&getComputedStyle(document.getElementById('atab')).display==='none'"))
        pg.click("#vmode button[data-v=fleets]"); time.sleep(1.3)
        check("the fleets view is not replaced", ev("document.getElementById('grpv').hidden&&!document.getElementById('ftab').hidden"))
        pg.click("#vmode button[data-v=agents]"); time.sleep(1.3)
        check("back on agents the groups return", ev("!document.getElementById('grpv').hidden"))
        pg.uncheck("#vgrp"); time.sleep(0.3)
        check("off again: the table is back and the choice stored as off", ev("getComputedStyle(document.getElementById('atab')).display!=='none'&&document.getElementById('grpv').hidden&&localStorage.getItem('dashGroups')==='0'"))
        pg.reload(); pg.wait_for_selector("#atab tr.row", timeout=15000)
        check("off survives a reload", ev("!document.getElementById('vgrp').checked&&typeof window.__grpSync==='undefined'"))
        pg.check("#vgrp"); pg.wait_for_selector("#grpv .gr", timeout=10000)
        pg.click("#grpv .gr"); pg.wait_for_selector(".cw.full", state="attached", timeout=10000)
        check("a row opens its chat", ev("!!document.querySelector('.cw.full')"))
        check("no console errors", not errs, errs)
        b.close()
finally:
    srv.terminate()
check.finish()
