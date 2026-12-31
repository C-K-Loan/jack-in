#!/usr/bin/env python3
"""A chat past the transcript read cap (16 MB) must NOT keep offering "load older" (a click returns the same rows): the viewer shows why instead."""
import _bootstrap  # noqa: F401  (sandbox paths and HOME)
from _port import free_port
from _pageerr import page_errors
import json, os, subprocess, sys, time, urllib.request
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f"   {extra}"))
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    def body(capped):
        its = [{"id": f"id{i}", "ts": "2026-10-05T01:00:00Z", "role": "user", "text": f"msg {i}"} for i in range(20)]
        return {"name": "x", "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "abc…", "rolled": False, "mtime": 1,
                "rev": f"r{capped}", "token": f"t{capped}", "items": its, "more": not capped, "capped": capped, "limit": 150, "live_now": None}
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1300, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        cur = {"capped": True}
        pg.route("**/api/chat*", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(body(cur["capped"]))))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof openChat==='function'")
        pg.evaluate("""()=>{const t=document.createElement('table');t.id='tt';document.body.prepend(t);t.appendChild(openChat('x'))}""")
        pg.wait_for_selector("#tt .cwlog .m .x", timeout=15000)
        pg.evaluate("loadChat('x')"); pg.wait_for_selector("#tt .cwlog .m.more", timeout=15000)
        txt = pg.inner_text("#tt .cwlog .m.more")
        check("capped: no load-older button", pg.locator("#tt .cwlog .m.more button").count() == 0)
        check("capped: says why (16 MB)", "16 MB" in txt and "not loaded" in txt, txt)
        cur["capped"] = False
        pg.evaluate("CH.get('x').token='';CH.get('x').rev='';loadChat('x')")
        pg.wait_for_selector("#tt .cwlog .m.more button", timeout=15000)
        check("not capped: the button is back", pg.locator("#tt .cwlog .m.more button").count() == 1)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
