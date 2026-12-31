#!/usr/bin/env python3
"""Active lanes: clicking a lane name opens that lane's agent in the standard chat pane (live transcript + send box); a lane whose agents are not sessions stays plain text."""
from _port import free_port
from _pageerr import page_errors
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
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {extra}")
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1400, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.evaluate("localStorage.setItem('dashLayout','cards')")
        pg.goto(f"http://127.0.0.1:{PORT}/#p=f:alpha"); pg.reload()
        pg.wait_for_selector("#cards .rtbl.pln .chip[data-go]", timeout=15000)
        check("a lane whose agents are sessions is a link", pg.evaluate("document.querySelector('#cards .rtbl.pln .chip[data-go]').dataset.go") == "alpha-dev-1")
        pg.click("#cards .rtbl.pln .chip[data-go]")
        pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000)
        check("the chat for that agent is open (transcript log + send box), as the full chat view", pg.evaluate("(()=>{const c=document.querySelector('.cw.full');return !!c&&c.querySelector('.cwh b').title==='alpha-dev-1'&&!!c.querySelector('.cwin textarea')})()"))
        pg.goto(f"http://127.0.0.1:{PORT}/#p=f:eps"); pg.reload(); pg.wait_for_selector("#cards .rtbl.pln b", timeout=15000)
        check("a lane with no matching session stays plain text", pg.evaluate("!document.querySelector('#cards .rtbl.pln .chip[data-go]')"))
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
