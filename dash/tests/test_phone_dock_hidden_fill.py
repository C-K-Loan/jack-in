#!/usr/bin/env python3
"""The Recent chats list fills its height in pages of 30 (dkFill). On a phone a chat open FULL SCREEN hides the list, and a hidden list
measures 0 x 0: that read as "not scrollable yet", so one chat open built the list 41 times, up to ~1260 rows each (79 % of the page's script
time on a phone, 2026-12-28). A hidden list must not fill; it fills when it shows again (back from the chat), and every row still gets there
as the list scrolls. iPhone 15 emulation + one very tall phone (30 rows do not fill it), Chromium; /api/dock and /api/chat are mocked."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # noqa: F401  (isolates the host profile/DB before the app is imported)
import json, os, subprocess, sys
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT), "--rows", "150"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
LOG = [{"id": str(i), "ts": "2026-12-05T04:%02d:00Z" % i, "role": "assistant" if i % 2 else "user", "text": f"line {i}"} for i in range(6)]
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": LOG, "more": False, "capped": False, "limit": 150, "live_now": None}))
NAMES = []
def dock_route(r):
    body = {"stuck": {}, "seen": {}, "archived": [], "recent": [{"name": n, "ts": 1780000000 - i, "last": {"role": "assistant", "text": "hello", "ts": 1780000000 - i}, "unread": 0, "sendq": 0, "queued": 0} for i, n in enumerate(NAMES[:3])],
            "more": [{"name": n, "ts": 1770000000 - i} for i, n in enumerate(NAMES[3:])], "human": {n: 1780000000 - i for i, n in enumerate(NAMES)}}
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, **body} if r.request.method == "POST" else body))
LIST = "(()=>{const l=document.querySelector('#dock .dklist');return {lim:DKF.lim,rows:l?l.querySelectorAll('.dkrow').length:0,h:l?l.clientHeight:0,sh:l?l.scrollHeight:0,more:!!DK.fmore}})()"
def run(pg, label, tall):
    base = f"http://127.0.0.1:{PORT}/"
    if not NAMES:
        pg.goto(base); pg.wait_for_function("window.__dkReady && rows.length>100", timeout=30000)
        NAMES.extend(pg.evaluate("rows.filter(r=>!r.junk&&!r.remote).map(r=>r.name)"))
    pg.goto("about:blank"); pg.goto(f"{base}#chat={NAMES[1]}")
    pg.wait_for_selector(".cw.full .cwlog .m[data-i]", timeout=30000)
    pg.wait_for_function("rows.length>100&&(DK.more||[]).length>30&&DK.lhtml&&DK.lhtml.split('dkrow').length>20", timeout=20000); pg.wait_for_timeout(1500)   # the rows and the dock answer are in and the list was built from them; 41 fills took one frame each: long over by now
    st = pg.evaluate(LIST)
    check(f"{label}: the list is hidden behind the full-screen chat", st["h"] == 0, st)
    check(f"{label}: a hidden list is not filled (it stays at its first page of 30)", st["lim"] == 30 and st["rows"] <= 31 and st["more"], st)
    pg.evaluate("fullReturn()"); pg.wait_for_function("(()=>{const l=document.querySelector('#dock .dklist');return !!l&&l.clientHeight>0})()", timeout=10000); pg.wait_for_timeout(800)
    st = pg.evaluate(LIST)
    check(f"{label}: back on the list, it fills what the screen shows", st["h"] > 0 and (st["sh"] > st["h"] + 240 or not st["more"]), st)
    if tall:
        check(f"{label}: a screen taller than 30 rows got more pages", st["lim"] > 30 and st["rows"] > 31, st)
    before = st["rows"]
    pg.evaluate("document.querySelector('#dock .dklist').scrollTop=1e9"); pg.wait_for_function(f"document.querySelectorAll('#dock .dklist .dkrow').length>{before}", timeout=10000)
    check(f"{label}: scrolling to the end still loads the next page", pg.evaluate(LIST)["rows"] > before)
try:
    with sync_playwright() as p:
        errs = []
        b = p.chromium.launch()
        kw = {k: v for k, v in p.devices["iPhone 15"].items() if k != "default_browser_type"}
        for label, over, tall in (("iPhone 15", {}, False), ("tall phone", {"viewport": {"width": 390, "height": 3600}}, True)):
            ctx = b.new_context(**{**kw, **over}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.route("**/api/chat*", chat_route); pg.route("**/api/dock", dock_route)
            run(pg, label, tall)
            ctx.close()
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
