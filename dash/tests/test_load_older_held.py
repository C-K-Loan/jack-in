#!/usr/bin/env python3
"""'Load older' while the chat's long-poll is HELD (iPhone 15, WebKit). An idle chat keeps one /api/chat?since=..&wait=25 request open almost all the time; loadOlder() used to return
whenever a request was in flight, so scrolling to the top (and the 'load older messages' button) did nothing on an idle chat. A held poll is not a load: it is cut short and the older
page is fetched. The message being read stays where it is. /api/chat is mocked, the held request is never answered (as the server does for 25 s)."""
from _fakechat import FakeChat
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
ALL = [{"id": f"id{i}", "ts": "2026-10-05T01:00:00Z", "role": "assistant" if i % 2 else "user", "text": f"message {i} " + "with enough words to wrap on a phone screen " * 2} for i in range(500)]
FC = FakeChat(ALL)   # the shared fake: holds an idle chat's long-poll like the real server (tests/_fakechat.py)
SEEN, HELD, STASH = FC.seen, FC.held, FC.stash
FC.hold_limit(550)   # the SECOND older page is slow: answered later by the test, while the reader scrolls on
body = FC.body
chat_route = FC.route
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/chat?*", chat_route)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof openChat==='function'&&window.__dkReady&&rows.length>0", timeout=20000)
        pg.evaluate("dockOpen('alpha-dev-1')")
        pg.wait_for_function("CH.get('alpha-dev-1')&&CH.get('alpha-dev-1').items.length===150", timeout=15000)
        pg.wait_for_function("CH.get('alpha-dev-1').holding===true", timeout=15000)
        check("the idle chat holds a long-poll (wait=)", len(HELD) >= 1, SEEN[-3:])
        # the reader scrolls up to the top of what is loaded
        pg.wait_for_timeout(400)   # (past the 150 ms in which the chat's own scroll-to-bottom is not read as the reader scrolling)
        y0 = pg.evaluate("""()=>{const c=CH.get('alpha-dev-1'),L=c.log;L.scrollTop=60;const top=L.getBoundingClientRect().top;
            const el=[...L.querySelectorAll('.m[data-i^=id]')].find(e=>e.getBoundingClientRect().top>=top);window.__probe=el;return el.getBoundingClientRect().top}""")
        try:
            pg.wait_for_function("CH.get('alpha-dev-1').items.length===350&&!CH.get('alpha-dev-1').loadingOlder", timeout=6000); got = True
        except Exception:
            got = False
        check("scrolling to the top loads 200 older while the poll is held (limit=350 asked)", got and any("limit=350" in u for u in SEEN), [u.split("?")[1] for u in SEEN[-4:]])
        pg.wait_for_timeout(200)
        y1 = pg.evaluate("window.__probe.isConnected?window.__probe.getBoundingClientRect().top:-9999")
        check("the message being read did not move", abs(y1 - y0) <= 2, f"{y0} -> {y1}")
        # the next page is slow, and the reader keeps scrolling (a flick) while it is fetched: the view must stay where the reader IS, not jump back to where the load began
        pg.evaluate("CH.get('alpha-dev-1').log.scrollTop=40")
        for _ in range(100):
            if STASH: break
            pg.wait_for_timeout(50)
        check("the second older page was asked (limit=550)", bool(STASH), [u.split("?")[1] for u in SEEN[-4:]])
        if STASH:
            y2 = pg.evaluate("""()=>{const c=CH.get('alpha-dev-1'),L=c.log;L.scrollTop=700;const top=L.getBoundingClientRect().top;
                const el=[...L.querySelectorAll('.m[data-i^=id]')].find(e=>e.getBoundingClientRect().top>=top);window.__probe2=el;return el.getBoundingClientRect().top}""")
            pg.wait_for_timeout(100); FC.answer_stash()
            pg.wait_for_function("CH.get('alpha-dev-1').items.length===500&&!CH.get('alpha-dev-1').loadingOlder", timeout=6000); pg.wait_for_timeout(200)
            y3 = pg.evaluate("window.__probe2.isConnected?window.__probe2.getBoundingClientRect().top:-9999")
            check("scrolling on during the fetch: the view stays where the reader is", abs(y3 - y2) <= 2, f"{y2} -> {y3}")
        check("the held request was given up, not doubled", pg.evaluate("CH.get('alpha-dev-1').loading===false||CH.get('alpha-dev-1').holding===true"))
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        FC.release()
        pg.unroute_all(behavior="ignoreErrors"); b.close()
finally:
    srv.terminate()
print("ALL OK" if not _check.bad else f"{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
