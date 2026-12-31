#!/usr/bin/env python3
"""The PROSE BUBBLE of the phone chat (claude, codex): while a turn runs, the answer is written into the log as a provisional bubble fed by the /api/chat/live frames; the strip stays one line. It is plain text with
nothing to tap, counts an emoji the way the server does, goes away with the stream and once the transcript has the text. WebKit iPhone 15; /api/chat is mocked and frames are handed to the page: no pane, no engine."""
import _bootstrap  # noqa: F401  (isolates the host profile/DB before anything imports the app)
from _pageerr import page_errors
from _port import free_port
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
ITEMS = [{"id": "u0", "role": "user", "text": "do the thing", "ts": 1}, {"id": "a0", "role": "assistant", "text": "Looking.", "ts": 1}]
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": ITEMS, "more": False, "capped": False, "limit": 150, "live_now": None, "live_reply": False}))
PAINT = "([n,d])=>{const c=CH.get(n);return lrPaint(c,d)}"
def bubble(pg):
    return pg.evaluate("(()=>{const e=document.querySelector('.cw.full .cwlog .m.lrb');if(!e)return null;return {text:e.querySelector('.lrt').textContent,label:e.querySelector('.lrh').textContent,"
                       "html:e.querySelectorAll('.lrt *, a, button, img').length,last:!e.nextElementSibling,w:e.getBoundingClientRect().right<=innerWidth+1}})()")
u16 = lambda s: len(s.encode("utf-16-le")) // 2
try:
    for _ in range(300):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=1); break
        except Exception: time.sleep(0.1)
    with sync_playwright() as p:
        b = p.webkit.launch()
        ctx = b.new_context(**p.devices["iPhone 15"])
        pg = ctx.new_page(); errs = []; pg.on("pageerror", lambda e: errs.append(e))
        pg.route("**/api/chat?*", chat_route)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=60000)
        name = pg.evaluate("rows.find(r=>r.state==='live'&&!r.remote).name")
        pg.evaluate("openFullChat(%r)" % name); pg.wait_for_selector(".cw.full .cwlog .m.assistant", timeout=30000)
        check("no bubble before a frame", bubble(pg) is None)
        first = "Checking \U0001F600 the <img src=x> [link](http://example.invalid)"
        ms = pg.evaluate("([n,d])=>{const t=performance.now(),c=CH.get(n);lrPaint(c,d);document.querySelector('.cw.full .m.lrb').getBoundingClientRect();return performance.now()-t}",
                         [name, {"reply": first, "prose": True, "spinner": "\u273b Unraveling\u2026 (3s)", "working": True}])
        print(f"frame -> bubble laid out: {ms:.1f} ms")
        x = bubble(pg)
        check("the answer is in the log, last, labelled, as plain text with nothing to tap", x and x["text"] == first and "still writing" in x["label"] and x["html"] == 0 and x["last"] and x["w"], x)
        check("the strip stays one line: no copy of the text in it", pg.evaluate("!document.querySelector('.cw.full .cwlive .lr') && !document.querySelector('.cw.full .cwlive').classList.contains('lrx')"))
        more = first + " and more"
        ok = pg.evaluate(PAINT, [name, {"a": " and more", "n": u16(more), "prose": True, "spinner": "\u273b Unraveling\u2026 (4s)", "working": True}])
        check("an appended frame after an emoji fits (UTF-16 count) and grows the bubble", ok is True and bubble(pg)["text"] == more, (ok, bubble(pg)))
        pg.evaluate("n=>lrClose(CH.get(n),n,false)", name)
        check("the stream ends: the bubble is gone at once", bubble(pg) is None)
        pg.evaluate(PAINT, [name, {"reply": "**Looking**.", "prose": True, "spinner": "", "working": True}])
        check("text the transcript already has (markdown aside) is not shown twice", bubble(pg) is None, bubble(pg))
        pg.evaluate(PAINT, [name, {"reply": "raw block", "prose": False, "spinner": "\u273b x\u2026", "working": True}])
        check("another engine (no prose rules): no bubble, the block stays in the strip as before", bubble(pg) is None and pg.evaluate("document.querySelector('.cw.full .cwlive .lr').textContent") == "raw block")
        # a long chat (2000 rows): growing the bubble must not rebuild the log
        pg.evaluate("n=>{const c=CH.get(n);c.items=Array.from({length:2000},(_,i)=>({id:'x'+i,role:i%2?'assistant':'user',text:'row '+i+' of a long made-up chat',ts:1}));renderLog(c)}", name)
        grow = []
        pg.evaluate(PAINT, [name, {"reply": "Growing", "prose": True, "spinner": "", "working": True}])
        pg.evaluate("n=>{window.__row=CH.get(n).log.children[1000]}", name)
        text = "Growing"
        for i in range(20):
            text += f" word{i}"
            grow.append(pg.evaluate("([n,d])=>{const t=performance.now();lrPaint(CH.get(n),d);document.querySelector('.cw.full .m.lrb').getBoundingClientRect();return performance.now()-t}",
                                    [name, {"reply": text, "prose": True, "spinner": "", "working": True}]))
        print(f"2000-row chat, frame -> bubble laid out: median {sorted(grow)[10]:.1f} ms, max {max(grow):.1f} ms")
        check("a frame grows the bubble in place in a long chat (the other rows are the same nodes)", bubble(pg)["text"] == text and pg.evaluate("n=>window.__row===CH.get(n).log.children[1000]", name))
        check("no page errors", not page_errors(errs), errs)
        b.close()
finally:
    srv.terminate()
print("all passed" if not _check.bad else f"{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
