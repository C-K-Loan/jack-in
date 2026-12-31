#!/usr/bin/env python3
"""Tree view (layout 'tree'): org > fleet > agent file tree + info pane. Persistence, keyboard, filter, panes, remote agents, phone width."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
from _phone import to_dashboard
import os, sys, subprocess, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1400, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        U = f"http://127.0.0.1:{PORT}/"
        pg.goto(U); pg.evaluate("localStorage.clear()"); pg.reload(); pg.wait_for_selector("#vlay button[data-l=tree]", timeout=15000)
        check("tree is hidden until chosen", pg.evaluate("document.getElementById('tree').hidden"))
        pg.click("#vlay button[data-l=tree]"); pg.wait_for_selector("#trl .tn", timeout=15000)
        check("view choice is remembered per viewer", pg.evaluate("localStorage.getItem('dashLayout')") == "tree")
        check("table, cards and the view-mode buttons are hidden in tree mode", pg.evaluate("['atab','ftab','cards','vmode'].every(i=>document.getElementById(i).hidden)"))
        keys = lambda: pg.evaluate("[...document.querySelectorAll('#trl .tn')].map(x=>x.dataset.k)")
        sel = lambda: pg.evaluate("document.querySelector('#trl .sel')?.dataset.k")
        check("orgs open by default, fleets closed, Orgless is a node", keys()[:2] == ["o:Alpha Co", "f:beta"] and "o:Orgless" in keys() and "a:beta-dev" not in keys(), keys())
        check("first org preselected; org pane shows mission + cooking + needs rollup", sel() == "o:Alpha Co" and "ship alpha and beta" in pg.inner_text("#trp") and "Cooking" in pg.inner_text("#trp") and "NEEDS YOU" in pg.inner_text("#trp"))
        check("org needs count + agent count on the line", pg.evaluate("!!document.querySelector('#trl .tn.l1 .tneed')"))
        pg.reload(); pg.wait_for_selector("#trl .tn"); check("reload keeps the tree layout", not pg.evaluate("document.getElementById('tree').hidden"))
        pg.focus("#trl")
        for k in ["ArrowDown", "ArrowRight", "ArrowDown"]: pg.keyboard.press(k)
        check("arrows: down, right expands, down enters the fleet", sel() == "a:beta-manager" and "a:beta-dev" in keys(), (sel(), keys()))
        pg.keyboard.press("ArrowLeft"); check("left on an agent goes to its fleet", sel() == "f:beta")
        pg.keyboard.press("ArrowLeft"); check("left on an open fleet collapses it", "a:beta-dev" not in keys())
        pg.keyboard.press("ArrowRight"); pg.keyboard.press("ArrowDown"); pg.keyboard.press("ArrowDown")
        check("agent pane: status, host, model, chat, peek", all(x in pg.inner_text("#trp") for x in ["beta-dev", "host-a", "sonnet-5-5", "Chat with beta-dev", "peek"]))
        pg.click("#trp button.tpeek"); pg.wait_for_selector("#trp .tpk", timeout=10000)
        check("peek shows a screen block", pg.evaluate("!!document.querySelector('#trp .tpk')"))
        pg.click("#trl .tn[data-k='f:beta']"); pg.wait_for_timeout(100)
        check("a fleet pane reuses the fleet report: needs rows with YES/NO/reply", pg.evaluate("!!document.querySelector('#trp .nck')") and pg.evaluate("document.querySelectorAll('#trp button.ractb').length") > 0)
        check("fleet pane has the manager chat link", pg.evaluate("!!document.querySelector('#trp .ptop .pchat')"))
        pg.focus("#trl"); pg.keyboard.press("/"); pg.keyboard.type("gam"); pg.wait_for_timeout(150)
        check("/ focuses the filter; the filter keeps ancestors and auto-opens", keys()[:2] == ["o:Gamma Labs", "f:gamma"] and "a:gamma-manager" in keys() and "o:Alpha Co" not in keys(), keys())
        check("remote agents are in the tree with their host tag", any(k.startswith("a:host-a:") for k in keys()) and "host-a" in pg.inner_text("#trl"))
        pg.keyboard.press("Escape"); pg.wait_for_timeout(100)
        check("Escape clears the filter", "o:Alpha Co" in keys() and pg.input_value("#trf") == "")
        pg.click("#trl .tn[data-k='o:Orgless']"); pg.wait_for_timeout(100)
        before = sel(); pg.evaluate("loadState()"); pg.wait_for_timeout(500)
        check("selection kept after a state refresh", before == "o:Orgless" and sel() == before, (before, sel()))
        k = [x for x in keys() if x.startswith("a:")]
        if k:
            pg.click(f"#trl .tn[data-k='{k[0]}']"); pg.click("#trp .pchat"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000)
            check("Chat opens the full chat view", pg.evaluate("!!document.querySelector('.cw.full')"))
            pg.keyboard.press("Escape"); pg.wait_for_timeout(300)
            check("... and Esc leaves the tree as it was (preference kept)", (not pg.evaluate("document.getElementById('tree').hidden")) and pg.evaluate("localStorage.getItem('dashLayout')") == "tree")
        check("no page errors on desktop", not page_errors(errs), page_errors(errs))
        pg2 = br.new_page(viewport={"width": 390, "height": 844}); pg2.on("pageerror", lambda e: errs.append(str(e)))
        pg2.goto(U); pg2.evaluate("localStorage.setItem('dashLayout','tree')"); pg2.reload(); pg2.wait_for_selector("#trl .tn", timeout=15000); to_dashboard(pg2)
        check("phone width: no horizontal scroll, pane stacks under the tree", pg2.evaluate("document.documentElement.scrollWidth<=innerWidth") and pg2.evaluate("document.getElementById('trp').getBoundingClientRect().top>document.getElementById('trl').getBoundingClientRect().top"), pg2.evaluate("[document.documentElement.scrollWidth,innerWidth]"))
        pg2.click("#trl .tn[data-k='f:beta']"); pg2.wait_for_timeout(200)
        check("phone: fleet pane has no horizontal scroll", pg2.evaluate("document.documentElement.scrollWidth<=innerWidth"), pg2.evaluate("document.documentElement.scrollWidth"))
        check("no page errors on phone", not page_errors(errs), page_errors(errs))
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
