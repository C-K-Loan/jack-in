#!/usr/bin/env python3
"""Fleet profile: Chat-with-manager button, raw-report link + /fleet/<name>/raw(.json) route, lanes table, roadmap shows no done items, phone stacking."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, subprocess, time, urllib.request, urllib.error, json
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
def get(path):
    try:
        r = urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=5); return r.status, r.headers.get("Content-Type", ""), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, "", ""
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    c, t, b = get("/fleet/alpha/raw")
    check("/fleet/alpha/raw is a readable HTML page with the report JSON", c == 200 and "text/html" in t and "alpha-manager" in b and "&quot;" in b and "<pre>" in b, (c, t))
    c, t, b = get("/fleet/alpha/raw.json")
    check("/fleet/alpha/raw.json is the bare JSON", c == 200 and "json" in t and json.loads(b).get("manager") == "alpha-manager", (c, t))
    check("unknown fleet -> 404", get("/fleet/nope-nothing/raw")[0] == 404)
    check("bad fleet name -> 404", get("/fleet/bad%20name/raw")[0] == 404)
    with sync_playwright() as p:
        br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1400, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.evaluate("localStorage.setItem('dashLayout','cards')")
        pg.goto(f"http://127.0.0.1:{PORT}/#p=f:alpha"); pg.reload(); pg.wait_for_selector("#cards .ptop .pchat", timeout=15000)
        check("chat button is the first thing on the page and names the manager", pg.inner_text("#cards .ptop .pchat").strip().endswith("Chat with alpha-manager") and pg.evaluate("document.querySelector('#cards .prof').firstElementChild.classList.contains('ptop')"))
        check("raw report is a COLLAPSED block at the very bottom (not a top button)", pg.evaluate("(()=>{const d=document.querySelector('#cards .prof details.praw2');return !!d&&!d.open&&!document.querySelector('#cards .ptop .praw')&&d.parentElement.lastElementChild===d})()"))
        pg.click("#cards .prof details.praw2 > summary"); pg.wait_for_selector("#cards .praw2 .rawpre", timeout=10000); pg.wait_for_function("document.querySelector('#cards .rawpre').textContent.includes('alpha')", timeout=10000)
        check("opening it shows the raw report JSON and the open-in-tab link", pg.evaluate("document.querySelector('#cards .praw2 a').getAttribute('href')") == "/fleet/alpha/raw")
        pg.click("#cards .ptop .pchat"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000)
        check("clicking it opens the manager's full chat view (the default everywhere) and stays on the profile", pg.evaluate("document.querySelector('.cw.full .cwh b').title") == "alpha-manager" and pg.evaluate("!!document.querySelector('#cards .prof')"))
        pg.keyboard.press("Escape"); pg.wait_for_timeout(300)
        pg.goto(f"http://127.0.0.1:{PORT}/#p=f:alpha"); pg.reload(); pg.wait_for_selector("#cards .rtbl.pln", timeout=15000)
        check("lanes table has lane/agents/doing/since/state columns", pg.evaluate("[...document.querySelectorAll('#cards .rtbl.pln th')].map(t=>t.textContent)") == ["lane", "agents", "doing", "since", "state"])
        check("a lane row shows a state tag", pg.evaluate("!!document.querySelector('#cards .rtbl.pln td.pl-st .ds')"))
        txt = pg.inner_text("#cards .prof")
        check("roadmap shows no done items, only a done count", "bench" not in txt and pg.evaluate("/Roadmap \\(\\d+ open/.test(document.querySelector('#cards .prof').textContent)"))
        check("agents/history clutter is collapsed", pg.evaluate("!document.querySelector('#cards details.pmore').open") and "Done today" not in txt)
        pg.evaluate("document.querySelector('#cards details.pmore').open=true"); pg.wait_for_timeout(300)
        check("opening the details shows the agents table and survives a re-render", pg.evaluate("(()=>{render();const d=document.querySelector('#cards details.pmore');return d.open&&/Agents \\(/.test(d.textContent)})()"))
        pg.goto(f"http://127.0.0.1:{PORT}/#p=f:solo-nothing"); pg.reload(); pg.wait_for_timeout(500)
        pg.set_viewport_size({"width": 390, "height": 844}); pg.goto(f"http://127.0.0.1:{PORT}/#p=f:alpha"); pg.reload(); pg.wait_for_selector("#cards .rtbl.pln", timeout=15000)
        check("phone: lanes stack as rows (no header row) and nothing scrolls sideways", pg.evaluate("getComputedStyle(document.querySelector('#cards .rtbl.pln thead')).display==='none'&&document.documentElement.scrollWidth<=innerWidth"))
        pg.goto(f"http://127.0.0.1:{PORT}/#p=f:gamma"); pg.reload(); pg.wait_for_selector("#cards .prof .phd", timeout=15000)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        br.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
