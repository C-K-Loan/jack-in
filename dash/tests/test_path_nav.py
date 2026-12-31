#!/usr/bin/env python3
"""Path-based SPA navigation: /fleet/x /org/x /agent/x /<tab> load the app directly (server SPA fallback), card clicks and tabs pushState a real path, Back/Forward restore the
state without a reload, old #... bookmarks redirect to their path, and the /api, /fonts and unknown-path behaviour is unchanged."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, subprocess, time, urllib.request, urllib.error
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
PORT = free_port(); B = f"http://127.0.0.1:{PORT}"
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {extra}")
def code(path):
    try: return urllib.request.urlopen(B + path, timeout=5).status
    except urllib.error.HTTPError as e: return e.code
try:
    for _ in range(60):
        try: urllib.request.urlopen(B + "/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    check("server: /fleet/x, /org/x, /agent/x, tab paths and /view/... return the app", all(code(p) == 200 for p in ["/fleet/alpha", "/org/Org-A", "/agent/alpha-manager?full=1", "/inbox", "/timeline", "/templates", "/view/abc/0/", "/view/abc/0/docs%2Fa.md"]))
    check("server: unknown paths stay 404, /api and /fonts unchanged", code("/nope") == 404 and code("/fleet") == 404 and code("/api/sessions") == 200 and code("/fonts/none.woff2") == 404 and code("/api/nothing") == 404)
    body = urllib.request.urlopen(B + "/fleet/alpha").read().decode()
    check("the fallback is the real app page (token filled in)", "cct dash" in body and "__DASH_TOKEN__" not in body)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1400, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(B + "/"); pg.evaluate("localStorage.setItem('dashLayout','cards')"); pg.reload(); pg.wait_for_selector("#cards .pc")
        path = lambda: pg.evaluate("location.pathname + location.hash")
        # direct navigation
        pg.goto(B + "/fleet/alpha"); pg.wait_for_selector("#cards .prof h2", timeout=15000)
        check("direct visit of /fleet/alpha shows that fleet's profile", pg.inner_text("#cards .prof h2").strip() == "alpha", pg.inner_text("#cards .prof h2"))
        pg.reload(); pg.wait_for_selector("#cards .prof h2", timeout=15000)
        check("refresh on /fleet/alpha keeps it", path() == "/fleet/alpha" and pg.inner_text("#cards .prof h2").strip() == "alpha")
        # in-app navigation: no reload, real paths, Back/Forward
        pg.evaluate("window.__mark=1")
        pg.click("#cards .pback"); pg.wait_for_selector("#cards .pc")
        check("back button on a directly opened profile goes home (no history to pop)", path() == "/" and pg.evaluate("!document.querySelector('#cards .prof')"))
        pg.click("#vmode button[data-v=fleets]"); pg.wait_for_selector("#cards .pc[data-p='f:beta']")
        pg.click("#cards .pc[data-p='f:beta']"); pg.wait_for_selector("#cards .prof h2")
        check("clicking a fleet card pushes /fleet/beta without reloading the page", path() == "/fleet/beta" and pg.evaluate("window.__mark===1"), path())
        pg.click("nav .tab[data-t=timeline]"); pg.wait_for_selector("#timeline:not([hidden])")
        check("a tab pushes its path", path() == "/timeline")
        pg.go_back(); pg.wait_for_selector("#cards .prof h2")
        check("Back returns to the profile (state restored from the path)", path() == "/fleet/beta" and pg.inner_text("#cards .prof h2").strip() == "beta" and pg.evaluate("window.__mark===1"))
        pg.go_back(); pg.wait_for_selector("#cards .pc[data-p='f:beta']")
        check("Back again returns to the fleets grid", path() == "/" and pg.evaluate("!document.querySelector('#cards .prof')"))
        pg.go_forward(); pg.wait_for_selector("#cards .prof h2")
        check("Forward reopens the profile", path() == "/fleet/beta")
        pg.click("#cards .pback"); pg.wait_for_selector("#cards .pc[data-p='f:beta']")
        check("the in-profile back button pops history (path is / again)", path() == "/")
        # org
        pg.goto(B + "/org/Orgless"); pg.wait_for_selector("#cards .prof h2", timeout=15000)
        check("/org/Orgless opens the org profile", pg.inner_text("#cards .prof h2").strip() == "Orgless")
        # agent
        pg.goto(B + "/agent/alpha-manager?full=1"); pg.wait_for_selector("tr.detail.chat", state="attached", timeout=15000)
        check("/agent/<name> opens that agent's chat pane", pg.evaluate("document.querySelector('tr.detail.chat .cwh b').textContent") == "alpha-manager")
        # legacy
        for old, new in [("#p=f:alpha", "/fleet/alpha"), ("#p=o:ungrouped", "/org/ungrouped"), ("#inbox", "/inbox"), ("#sessions", "/")]:
            pg.goto(B + "/" + old); time.sleep(0.6)
            check(f"legacy {old} redirects to {new}", path() == new, path())
        pg.goto(B + "/#p=f:alpha"); pg.wait_for_selector("#cards .prof h2", timeout=15000)
        check("legacy #p=f:alpha also renders the profile", pg.inner_text("#cards .prof h2").strip() == "alpha")
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
