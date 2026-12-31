#!/usr/bin/env python3
"""The SPA top nav has a 'State' link to /state (the master page), on desktop and at phone width; it is a plain link (not a tab: clicking does not switch panels, the tab handlers skip it)."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
from _phone import to_dashboard
import http.server, os, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": []}; app.CACHE["t"] = time.time() + 10**9
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
errs = []
with sync_playwright() as p:
    br = p.chromium.launch()
    for label, vp in (("desktop", {"width": 1300, "height": 900}), ("phone", {"width": 390, "height": 800})):
        pg = br.new_page(viewport=vp); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(B + "/"); pg.wait_for_selector("#statelink", timeout=30000); to_dashboard(pg)
        check(f"{label}: the nav has a State link to /state", (pg.inner_text("#statelink"), pg.get_attribute("#statelink", "href")), ("State", "/state"))
        pg.evaluate("document.getElementById('statelink').scrollIntoView()")
        check(f"{label}: it is on screen after scrolling the nav, (a phone tap target is 36 px+)", pg.evaluate("(()=>{const r=document.getElementById('statelink').getBoundingClientRect();return [r.width>0,r.height>=(innerWidth<700?36:20),r.right<=innerWidth+1,r.left>=0]})()"), [True, True, True, True])
        check(f"{label}: the Sessions tab stays selected (the link is not a tab)", pg.evaluate("[...document.querySelectorAll('nav .tab.on')].map(t=>t.dataset.t||t.id)"), ["sessions"])
        pg.evaluate("document.addEventListener('click',e=>{if(e.target.id==='statelink')e.preventDefault()},{capture:true,once:true});document.getElementById('statelink').click()")   # a click that does not navigate (as ctrl/middle-click in another tab): the page must stay as it was
        check(f"{label}: a click on the link leaves this page's panels alone", pg.evaluate("[!document.getElementById('sessions').hidden,[...document.querySelectorAll('nav .tab.on')].map(t=>t.dataset.t)]"), [True, ["sessions"]])
        pg.click("#statelink"); pg.wait_for_url("**/state", timeout=15000); pg.wait_for_selector("#fleets", timeout=15000)
        check(f"{label}: clicking it opens the /state page", pg.url.endswith("/state"), True)
        pg.close()
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
