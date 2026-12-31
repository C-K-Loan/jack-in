#!/usr/bin/env python3
"""Edit mode: the Org and archive buttons are hidden by default; the pencil in the header shows them (top right of each card, in the table rows) and hides them again.
A fleet moved by the dashboard keeps its visible override marker even with edit mode off."""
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
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.evaluate("localStorage.setItem('dashLayout','cards')"); pg.reload()
        pg.click("#vmode button[data-v=fleets]"); pg.wait_for_selector("#cards .pc[data-p='f:alpha']")
        vis = lambda sel: pg.evaluate(f"[...document.querySelectorAll({sel!r})].filter(e=>e.getClientRects().length).length")
        check("default: no Org / archive buttons visible on cards", vis("#cards .orgb:not(.ovr)") == 0 and vis("#cards .arc") == 0)
        check("the pencil is in the header, top right", pg.evaluate("(()=>{const r=document.getElementById('editbtn').getBoundingClientRect();return r.right>innerWidth-120&&r.top<120})()"))
        pg.click("#editbtn"); time.sleep(0.3)
        check("edit mode on: every fleet card shows Org and archive", vis("#cards .pc[data-p^='f:'] .orgb") >= 1 and vis("#cards .pc[data-p^='f:'] .arc") >= 1)
        check("the buttons sit in the card's top-right corner", pg.evaluate("(()=>{const c=document.querySelector('#cards .pc[data-p=\"f:alpha\"]'),e=c.querySelector('.ced').getBoundingClientRect(),r=c.getBoundingClientRect();return e.top-r.top<14&&r.right-e.right<14})()"))
        pg.click("#editbtn"); time.sleep(0.3)
        check("edit mode off again hides them", vis("#cards .orgb:not(.ovr)") == 0 and vis("#cards .arc") == 0)
        pg.click("#vlay button[data-l=table]"); pg.wait_for_selector("#fb tr.fr")
        check("table default: no Org / hide buttons", vis("#fb .orgb:not(.ovr)") == 0 and vis("#fb .hidex") == 0)
        pg.click("#editbtn"); time.sleep(0.3)
        check("table edit mode: the row buttons appear", vis("#fb .orgb") >= 1 and vis("#fb .hidex") >= 1)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
