#!/usr/bin/env python3
"""Phone chat, FINDINGS-chat C + E (iPhone 15, WebKit):
C. the hint under the composer ('The agent is working: a plain send is delivered when ...') is READABLE on a phone: it stays a one-line chip, a TAP opens it to its full text (it was only a hover tooltip, which a
   phone has not got), a second tap closes it, and an opened one does not fade away;
E. the bottom safe area is applied ONCE in the full-screen chat (on .cw), not again on the composer bar (.cwin): that was a double strip under the composer on a phone with a home indicator. The emulated inset is 0, so
   this reads the phone stylesheet itself."""
from _page import page_source
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, re, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
LONG = "The agent is working: a plain send is delivered when its current turn ends, so it will not interrupt what it is doing right now. Use 'send now' to cut in."
def chat_route(r):
    its = [{"id": f"id{i}", "ts": "2026-10-05T01:00:00Z", "role": "assistant" if i % 2 else "user", "text": f"message {i}"} for i in range(10)]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": "alpha-dev-1", "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": its, "more": False, "capped": False, "limit": 150, "live_now": None}))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/chat?*", chat_route)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof openChat==='function'&&window.__dkReady&&rows.length>0", timeout=20000)
        pg.evaluate("dockOpen('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlog .m.assistant", timeout=15000)
        # the notice goes through the page's own hintSet (so its 6 s fade timer runs), then hintSet is muted: the composer refresh would otherwise repaint the real notice over the test's text, and THAT one fades (a race)
        pg.evaluate("t=>{hintSet(CH.get('alpha-dev-1'),t);window.hintSet=()=>{}}", LONG)
        r = pg.evaluate("""()=>{const h=document.querySelector('.cw.full .cwhint'),cs=getComputedStyle(h),b=h.getBoundingClientRect(),lh=parseFloat(cs.lineHeight)||16;
            return {w:Math.round(b.width),h:Math.round(b.height),lh,clipX:h.scrollWidth>h.clientWidth+1,clipY:h.scrollHeight>h.clientHeight+1,ws:cs.whiteSpace,to:cs.textOverflow}}""")
        check("closed, the hint stays the one-line chip (test_chat_compact's rule)", r["h"] < 2 * r["lh"] - 2 and r["ws"] == "nowrap", r)
        pg.tap(".cw.full .cwhint")
        r = pg.evaluate("""()=>{const h=document.querySelector('.cw.full .cwhint'),cs=getComputedStyle(h),b=h.getBoundingClientRect(),lh=parseFloat(cs.lineHeight)||16;
            return {w:Math.round(b.width),h:Math.round(b.height),lh,clipX:h.scrollWidth>h.clientWidth+1,clipY:h.scrollHeight>h.clientHeight+1,ws:cs.whiteSpace,to:cs.textOverflow}}""")
        check("a tap opens it to its full text: wraps, more than one line, nothing cut off", r["h"] >= 2 * r["lh"] - 2 and not r["clipX"] and not r["clipY"] and r["ws"] != "nowrap", r)
        pg.wait_for_timeout(6500)
        check("an opened hint does not fade away while it is being read", pg.evaluate("!document.querySelector('.cw.full .cwhint').classList.contains('fade')"))
        pg.tap(".cw.full .cwhint")
        check("a second tap closes it again", pg.evaluate("getComputedStyle(document.querySelector('.cw.full .cwhint')).whiteSpace") == "nowrap")
        html = page_source()
        ph = html[html.index("@media (max-width:760px)"):]
        cw = re.search(r"\n\s*\.cw\{[^}]*\}", ph).group(0)
        cwin = re.search(r"\n\s*\.cw \.cwin\{[^}]*\}", ph).group(0)
        check("the full-screen chat (.cw) carries the bottom safe area", "padding-bottom:env(safe-area-inset-bottom)" in cw, cw[:160])
        check("the composer bar (.cwin) does NOT add it again", "safe-area-inset-bottom" not in cwin, cwin[:200])
        check("no page errors", page_errors(errs) == [], page_errors(errs))
        b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
