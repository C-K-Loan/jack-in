#!/usr/bin/env python3
"""Phone chat polish (iPhone 15, WebKit):
1. the scrolling boxes of the chat (the log, the live strip, the Recent chats list) keep an over-scroll to themselves (overscroll-behavior: contain): pulling past the first or last message
   must not drag the page behind the full-screen chat;
2. every item of the ... menu starts at the same left edge ('editable box' was centred while the others were left-aligned);
3. a markdown table in a message keeps its header row (the phone rule that turns the agents table into cards hid it), and the paragraph after a table / code block is not pushed down by an empty line;
4. the message time sits in the last line of the text (bottom-right of the bubble), not on a line of its own."""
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
def chat_route(r):
    its = [{"id": f"id{i}", "ts": "2026-10-05T01:00:00Z", "role": "assistant" if i % 2 else "user", "text": f"message {i}"} for i in range(60)]
    its.append({"id": "tbl", "ts": "2026-10-05T01:00:00Z", "role": "assistant", "text": "Sizes:\n\n| file | lines |\n|---|---:|\n| app.py | 10559 |\n| chat.py | 450 |\n\nThat is all of them, and this closing sentence is long enough to wrap onto a second line on a phone."})
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": "alpha-dev-1", "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": its, "more": False, "capped": False, "limit": 150, "live_now": None}))
TBL = """()=>{const m=document.querySelector('.cw.full .cwlog .m[data-i=tbl]'),h=m.querySelector('.mdt thead'),r=h.getBoundingClientRect(),t=m.querySelector('.mdw').getBoundingClientRect();
    const x=m.querySelector('.x'),tx=[...x.childNodes].filter(n=>n.nodeType===3&&n.data.trim()).pop(),rg=document.createRange();rg.setStart(tx,0);rg.setEnd(tx,4);const p=rg.getBoundingClientRect();
    const tm=m.querySelector('.t').getBoundingClientRect(),b=m.getBoundingClientRect(),re=document.createRange();re.selectNodeContents(tx);const rs=[...re.getClientRects()],last=rs[rs.length-1];
    return {cols:[...h.querySelectorAll('th')].map(e=>Math.round(e.getBoundingClientRect().left)),cols2:[...m.querySelectorAll('.mdt tbody tr:first-child td')].map(e=>Math.round(e.getBoundingClientRect().left)),h:r.height,txt:h.textContent,gap:Math.round(p.top-t.bottom),lh:parseFloat(getComputedStyle(x).lineHeight),tIn:tm.right<=b.right&&tm.bottom<=b.bottom,sameLine:tm.top<last.bottom&&tm.bottom>last.top,clear:tm.left>=last.right}}"""
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/chat?*", chat_route)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof openChat==='function'&&window.__dkReady&&rows.length>0", timeout=20000)
        ob = lambda sel: pg.evaluate("s=>{const e=document.querySelector(s);return e?getComputedStyle(e).overscrollBehaviorY:'missing'}", sel)
        check("Recent chats list keeps its over-scroll", ob("#dock .dklist") == "contain", ob("#dock .dklist"))
        pg.evaluate("dockOpen('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlog .m.assistant", timeout=15000)
        check("chat log keeps its over-scroll", ob(".cw.full .cwlog") == "contain", ob(".cw.full .cwlog"))
        check("live strip keeps its over-scroll", ob(".cw.full .cwlive") == "contain", ob(".cw.full .cwlive"))
        th = pg.evaluate(TBL)
        check("a markdown table keeps its header row on a phone", th["h"] > 10 and "file" in th["txt"] and "lines" in th["txt"], th)
        check("the header cells line up with the columns", th["cols"] == th["cols2"] and len(th["cols"]) == 2, th)
        check("the text after a table follows after a small gap, not a whole empty line", 0 <= th["gap"] < th["lh"], th)
        check("the time sits in the last text line of the bubble, clear of the words", th["tIn"] and th["sameLine"] and th["clear"], th)
        pg.locator(".cw.full .cwmenu").click(); pg.wait_for_selector(".cw.full.menu .cwmore .cwb[data-a=tools]", state="visible")
        xs = pg.evaluate("""()=>[...document.querySelectorAll('.cw.full .cwmore .cwb')].filter(e=>e.getBoundingClientRect().height>0).map(e=>{const r=document.createRange();r.selectNodeContents(e);
            return [e.dataset.a,Math.round(r.getBoundingClientRect().left)]})""")
        check("the menu shows 'editable box' on a phone", any(a == "ce" for a, _ in xs), xs)
        check("every menu item starts at the same left edge", len({x for _, x in xs}) == 1 and len(xs) >= 5, xs)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
print("ALL OK" if not _check.bad else f"{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
