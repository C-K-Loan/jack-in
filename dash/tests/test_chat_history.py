#!/usr/bin/env python3
"""Chat viewer history: /api/chat?limit=N returns the newest N messages plus `more`; the viewer shows a "load older" button, loads by itself at the top of the
log, keeps the reader's place, and the left-hand timestamps say "N sec/min/hour/day(s) ago" on hover. Browser arm skipped without playwright."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import json, os, sys, subprocess, tempfile, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
tmp = tempfile.mkdtemp(); REAL_HOME = os.environ.get("HOME", ""); os.environ["HOME"] = tmp
os.environ.setdefault("CCT_DASH_PORT", "8791")
import app
os.environ["HOME"] = REAL_HOME
check = _t.checker("oe", extra='arrow')
U = "11111111-2222-3333-4444-555555555555"
path = os.path.join(tmp, U + ".jsonl")
with open(path, "w") as fh:
    for i in range(400):
        fh.write(json.dumps({"type": "user" if i % 2 == 0 else "assistant", "uuid": f"id{i}", "timestamp": f"2026-11-01T10:{i // 60:02d}:{i % 60:02d}Z",
                             "message": {"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}" if i % 2 == 0 else [{"type": "text", "text": f"msg {i}"}]}}) + "\n")
app.known_rows = lambda: {"s": {"mapping_uuid": U, "live_uuid": None, "engine": "claude"}}
app.tmux_sessions = lambda: {}
app.transcript_index_cached = lambda: {U: [path]}
def P(limit=None):
    return app.chat_payload("s", "", "", None, *( [limit] if limit is not None else []))[1]
j = P()
check("default: newest 150, more=True", len(j["items"]) == 150 and j["more"] and j["items"][-1]["text"] == "msg 399", (len(j["items"]), j.get("more")))
j2 = P(350)
check("limit 350: 350 items, still more", len(j2["items"]) == 350 and j2["more"] and j2["items"][0]["text"] == "msg 50", (len(j2["items"]), j2["items"][0]["text"]))
check("token differs per limit (a limit change always refetches)", j["token"] != j2["token"])
j3 = P(1000)
check("limit above the file: everything, more=False", len(j3["items"]) == 400 and not j3["more"], (len(j3["items"]), j3["more"]))
check("limit is capped", len(P(10**9)["items"]) == 400 and app.chat_payload("s", "", "", None, -5)[1]["limit"] == 150)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser arm: playwright not installed"); sys.exit(1 if check.bad else 0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    def body(n, more):   # the newest n of 400 messages, ts = 3 days ago + i seconds
        base = time.time() - 3 * 86400
        its = [{"id": f"id{i}", "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base + i)), "role": "user" if i % 2 == 0 else "assistant", "text": f"msg {i}"} for i in range(400 - n, 400)]
        return {"name": "x", "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "abc…", "rolled": False, "mtime": 1,
                "rev": f"{n}:id399:7", "token": f"t:{n}", "items": its, "more": more, "limit": n, "live_now": None}
    seen = []
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1300, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        def route(r):
            u = r.request.url; seen.append(u)
            n = int(u.split("limit=")[1].split("&")[0]) if "limit=" in u else 150
            n = min(n, 400)
            r.fulfill(status=200, content_type="application/json", body=json.dumps(body(n, n < 400)))
        pg.route("**/api/chat*", route)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof openChat==='function'&&typeof agoLong==='function'")
        check("agoLong wording", pg.evaluate("[agoLong(1000),agoLong(1000*60*5),agoLong(3600e3),agoLong(3*3600e3),agoLong(86400e3),agoLong(5*86400e3)]") ==
              ["1 sec ago", "5 min ago", "1 hour ago", "3 hours ago", "1 day ago", "5 days ago"])
        pg.evaluate("""()=>{const t=document.createElement('table');t.id='tt';document.body.prepend(t);t.appendChild(openChat('x'))}""")
        pg.wait_for_selector("#tt .cwlog .m .x", timeout=30000)
        pg.evaluate("loadChat('x')"); pg.wait_for_selector("#tt .cwlog .m.more button", timeout=30000)
        AT_BOTTOM = "(()=>{const l=document.querySelector('#tt .cwlog');return l.scrollTop+l.clientHeight>=l.scrollHeight-80})()"
        def settle(js, label):   # layout/scroll land a frame after the DOM; poll, never read once
            try: pg.wait_for_function(js, timeout=30000); return True
            except Exception: return False
        check("150 shown + a load-older button; the reader starts at the bottom", pg.locator("#tt .cwlog .m:not(.more)").count() == 150 and settle(AT_BOTTOM, "bottom"))
        pg.locator("#tt .cwlog .m:not(.more) .t").last.hover()
        el = pg.locator("#tt .cwlog .m:not(.more) .t").last
        for _ in range(100):   # the tooltip layer moves title into data-tip a tick after hover
            tip = el.get_attribute("title") or el.get_attribute("data-tip") or ""
            if "days ago" in tip: break
            time.sleep(0.1)   # the dash's tooltip layer moves title into data-tip
        check("hovering a timestamp says how long ago (days) plus the exact time", "days ago" in tip and "·" in tip, tip)
        # under load a re-render's "pin" window (150-300 ms) can still be open when the scroll lands: the page then keeps following the bottom and the restore is overridden. A reader scrolls
        # once the page has settled, so wait for the pin to lapse and for the follow flag to drop, nudging the scroll again until it does.
        pg.wait_for_function("(()=>{const c=CH.get('x');return !c||performance.now()>=c.pinUntil})()", timeout=30000)
        for _ in range(60):
            pg.evaluate("document.querySelector('#tt .cwlog').scrollTop=0"); pg.wait_for_timeout(100)
            if pg.evaluate("(()=>{const c=CH.get('x');return !c||c.follow===false||c.loadingOlder||document.querySelectorAll('#tt .cwlog .m:not(.more)').length>=350})()"): break
        pg.wait_for_function("document.querySelectorAll('#tt .cwlog .m:not(.more)').length>=350", timeout=30000)
        check("scrolling to the top loaded 200 older by itself (limit=350 asked)", any("limit=350" in u for u in seen), seen[-3:])
        ok_place = settle("(()=>{const l=document.querySelector('#tt .cwlog');return l.scrollTop>200&&l.scrollTop+l.clientHeight<l.scrollHeight-80})()", "place")
        # the state is part of the verdict: this check failed in 4 gates under load and never alone, so the next failure must say WHERE the reader ended up
        check("reader kept their place (not thrown to the top or bottom)", ok_place, pg.evaluate("(()=>{const l=document.querySelector('#tt .cwlog'),c=CH.get('x');return {top:l.scrollTop,h:l.scrollHeight,ch:l.clientHeight,n:l.querySelectorAll('.m:not(.more)').length,follow:c&&c.follow,loadingOlder:c&&c.loadingOlder,restore:c&&!!c.restore}})()"))
        # a click that lands while an auto-load is in flight is (by design) ignored, and a loaded
        # host makes that overlap likely: click again until the rest arrives
        for _ in range(8):
            pg.evaluate("(()=>{const b=document.querySelector('#tt .cwlog .m.more button');if(b)b.click()})()")
            try: pg.wait_for_function("document.querySelectorAll('#tt .cwlog .m:not(.more)').length>=400", timeout=5000); break
            except Exception: pass
        pg.wait_for_function("document.querySelectorAll('#tt .cwlog .m:not(.more)').length>=400", timeout=30000)
        pg.wait_for_function("!document.querySelector('#tt .cwlog .m.more')", timeout=30000)
        check("the button click loads the rest and the button goes away when nothing older exists", True)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
check.finish()