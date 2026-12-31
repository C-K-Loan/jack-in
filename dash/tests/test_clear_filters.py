#!/usr/bin/env python3
"""Header 'clear filters' button: hidden with no filter, shows the NUMBER of active filters, one click resets search/org/engine/state/flagged/age/pinned/needs/active/tree,
Esc in the search box clears just the search."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
from _phone import to_dashboard
import os, subprocess, sys, time, urllib.request
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("oe")
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); errs = []
        for w, tag in ((1300, "desktop"), (390, "phone")):
            pg = b.new_page(viewport={"width": w, "height": 900}); pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof clearFilters==='function'&&document.querySelectorAll('#tb tr').length>0", timeout=20000); to_dashboard(pg)
            vis = lambda: pg.evaluate("!document.getElementById('clrf').hidden&&document.getElementById('clrf').offsetParent!==null")
            check(f"{tag}: no filter -> button hidden", not vis())
            pg.fill("#q", "zzz-no-such-agent")
            check(f"{tag}: search -> button visible, count 1", vis() and pg.inner_text("#clrn") == "1", pg.inner_text("#clrn"))
            pg.evaluate("()=>{const e=document.getElementById('st');e.value='working';e.dispatchEvent(new Event('input'));const f=document.getElementById('fl');f.checked=true;f.dispatchEvent(new Event('input'));favsOnly=true;needsOnly=true;render()}")
            check(f"{tag}: five filters -> count 5", pg.inner_text("#clrn") == "5", pg.inner_text("#clrn"))
            pg.screenshot(path=f"/tmp/clrf-{tag}.png")
            pg.click("#clrf")
            st = pg.evaluate("()=>[document.getElementById('q').value,document.getElementById('st').value,document.getElementById('fl').checked,favsOnly,needsOnly,activeFilters().length]")
            check(f"{tag}: one click resets everything", st == ["", "", False, False, False, 0], st)
            check(f"{tag}: button hides again", not vis())
            pg.fill("#q", "abc"); pg.evaluate("()=>{const e=document.getElementById('org');e.insertAdjacentHTML('beforeend','<option>zz</option>');e.value='zz';render()}")
            pg.focus("#q"); pg.keyboard.press("Escape")
            check(f"{tag}: Esc in search clears only the search", pg.input_value("#q") == "" and pg.inner_text("#clrn") == "1", pg.inner_text("#clrn"))
            pg.close()
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
check.finish()