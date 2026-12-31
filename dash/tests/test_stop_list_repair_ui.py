#!/usr/bin/env python3
"""A damaged stop list holds every dashboard send: the page shows a banner, and its Repair button (after a confirm) keeps the damaged file aside and starts an empty list.
Real server and /api/stop-list-repair; only /api/state is mocked in the browser. Skips without playwright."""
from _pageerr import page_errors
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import http.server, json, os, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": []}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {}
with open(app.NOREVIVE_FILE, "w") as fh:
    fh.write("torn")
def state(route):
    why = app._norevive_load()[1]
    route.fulfill(status=200, content_type="application/json", body=json.dumps({"generated": now, "states": {}, "counts": {}, "unclassified": [], **({"stop_list": why} if why else {})}))
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1300, "height": 900}); errs = []; asked = []; answer = ["dismiss", "accept"]
    pg.on("pageerror", lambda e: errs.append(str(e)))
    def dialog(d):
        asked.append(d.message); getattr(d, answer.pop(0))()
    pg.on("dialog", dialog)
    pg.route("**/api/state*", state)
    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/"); pg.wait_for_selector("#stoplistbar button", timeout=30000)
    check("the banner says what is wrong", pg.inner_text("#stoplistbar"), "stop list damaged: sends held Repair")
    pg.click("#stoplistbar button")
    check("it asks first, and No changes nothing", (len(asked), "empty stop list" in asked[0], app._norevive_load()), (1, True, (None, "damaged")))
    pg.click("#stoplistbar button"); pg.wait_for_selector("#stoplistbar", state="detached", timeout=10000)
    check("Yes: an empty list, and the banner goes", app._norevive_load(), (set(), ""))
    with open(app.NOREVIVE_FILE + ".unreadable.1") as fh:
        check("the damaged file is kept", fh.read(), "torn")
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
