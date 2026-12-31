#!/usr/bin/env python3
"""Phone home screen (USER, 12-05): on a PHONE the Recent chats list is the home screen and fills the screen; there are no minimized boxes / chips / "more" tiles; every chat is the FULL-SCREEN chat view (with voice) with a clear
back arrow that returns to the list (one chat at a time); and the window state (which boxes are open, minimized, the list expanded) is PER DEVICE: it is never pushed to /api/dock and never adopted from it, so
the phone cannot move a desktop window or the other way round (only the Recent chats list, hide marks and read marks are shared). WebKit iPhone 15 + iPad Pro 11; Chromium desktop as the control. /api/dock, /api/chat mocked."""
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
SHOTS = os.environ.get("SHOTS", "")
def shot(pg, name):
    if SHOTS:
        os.makedirs(SHOTS, exist_ok=True); pg.screenshot(path=os.path.join(SHOTS, name + ".png"))
LOG = [{"id": str(i), "ts": "2026-12-05T04:%02d:00Z" % (i % 60), "role": "assistant" if i % 2 else "user", "text": f"line {i}"} for i in range(6)]
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": LOG, "more": False, "capped": False, "limit": 150, "live_now": None}))
VV = """(()=>{const t=new EventTarget(),s={height:innerHeight,offsetTop:0,scale:1};
  for(const k of ['height','offsetTop','scale'])Object.defineProperty(t,k,{get:()=>s[k]});
  window.__vvSet=(h,top)=>{s.height=h;s.offsetTop=top||0;t.dispatchEvent(new Event('resize'))};
  Object.defineProperty(window,'visualViewport',{value:t,configurable:true})})()"""
POSTS = []
SERVER = {"open": [], "min": [], "expanded": False, "rev": 1}   # what "another device" left on the server
def dock_route(names):
    def h(r):
        if r.request.method == "POST":
            POSTS.append(json.loads(r.request.post_data or "{}"))
            return r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, **payload(names)}))
        r.fulfill(status=200, content_type="application/json", body=json.dumps(payload(names)))
    return h
def payload(names):
    return {**SERVER, "stuck": {}, "seen": {}, "recent": [{"name": n, "ts": 1780000000 - i, "last": {"role": "assistant", "text": "hello " + n, "ts": 1780000000 - i}, "unread": 0, "sendq": 0, "queued": 0} for i, n in enumerate(names)]}
def run(pg, label, phone, names):
    if not names:
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady && rows.length>2", timeout=30000)
        names.extend(pg.evaluate("rows.filter(r=>!r.junk).slice(0,3).map(r=>r.name)"))
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(900)
    vw, vh = pg.evaluate("[innerWidth, innerHeight]")
    pan = pg.locator("#dock .dkpanel")
    if phone:
        if not pan.count():
            check(f"{label}: opening the page shows the Recent chats list, filling the screen", False, "no list on the phone home screen"); return
        bb = pan.bounding_box()
        check(f"{label}: opening the page shows the Recent chats list, filling the screen", pan.is_visible() and bb and bb["width"] >= vw - 1 and bb["height"] >= vh - 1, bb)
        check(f"{label}: the list has the recent chats and no collapsed pill / chip / more tile", pg.locator("#dock .dkrow").count() >= 2 and pg.locator("#dock .dkpill").count() == 0)
        check(f"{label}: a search icon is on top of the list (it opens the search field, which searches all agents)", pg.locator("#dock .dkph .dksb").is_visible() and not pg.locator("#dock .dksi").is_visible())
        shot(pg, "home")
    else:
        check(f"{label}: desktop keeps its collapsed pill (unchanged)", pg.locator("#dock .dkpill").count() == 1 and not pan.count())
        pg.locator("#dock .dkpill").click(); pg.wait_for_timeout(300)
    n0 = len(POSTS)
    pg.locator(f'#dock .dkrow[data-dk="{names[0]}"]').first.click(); pg.wait_for_timeout(600)
    if not phone: pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000)
    if phone:
        FULL = ".cw.full"
        try: pg.wait_for_selector(FULL + " .cwin textarea", timeout=15000)
        except Exception:
            check(f"{label}: tapping a recent chat opens the FULL-SCREEN chat view (not the small dock box)", False, ("no full chat; dock boxes:", pg.locator("#dock .dkbox").count())); return
        bx = pg.locator(FULL).bounding_box()
        check(f"{label}: tapping a recent chat opens the FULL-SCREEN chat view (not the small dock box)", bx["width"] >= vw - 1 and bx["height"] >= vh - 1 and pg.locator("#dock .dkbox").count() == 0, (bx, pg.locator("#dock .dkbox").count()))
        vis = lambda sel: pg.evaluate(f"(()=>{{const e=document.querySelector('{FULL} {sel}');return !!e&&!e.hidden&&getComputedStyle(e).display!=='none'&&e.getBoundingClientRect().width>0}})()")
        pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_timeout(250)   # (focus = keyboard open = send only; the mic is for the closed keyboard)
        check(f"{label}: the voice button (mic) is in the phone chat view", vis(".cwin .cwmic"))
        check(f"{label}: a back arrow is shown; the minimize (micro) button is gone", vis(".cwh .cwback") and not vis(".cwh .cwmin"))
        pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_timeout(250)
        bk = pg.locator(FULL + " .cwh .cwback").bounding_box()
        order = pg.evaluate("(()=>{const h=document.querySelector('.cw.full .cwh');const x=h.querySelector('.cwback').getBoundingClientRect(),a=h.querySelector('.cwav').getBoundingClientRect(),n=h.querySelector('b').getBoundingClientRect();return [x.left<a.left,a.left<n.left]})()")
        check(f"{label}: the header reads [back arrow] [avatar] [name] left to right", order == [True, True], order)
        check(f"{label}: the back arrow is a finger-sized target", bk["width"] >= 40 and bk["height"] >= 40, bk)
        rect = lambda sel: pg.locator(FULL + " " + sel).bounding_box()
        shot(pg, "chat-full")
        pg.focus(FULL + " .cwin textarea"); pg.evaluate("__vvSet(innerHeight-330,0)"); pg.wait_for_timeout(400)
        tb, mb = rect(".cwin textarea"), rect(".cwin .cwmic")
        check(f"{label}: keyboard open, nothing typed: the mic stays (WhatsApp: mic when empty, send when text), no send", vis(".cwin .cwmic") and not vis(".cwin .cwsend"))
        pg.evaluate("document.activeElement.blur()"); pg.wait_for_timeout(250)
        check(f"{label}: keyboard closed, nothing typed: the mic is the button next to the text box (no send button)", vis(".cwin .cwmic") and not vis(".cwin .cwsend"))
        pg.focus(FULL + " .cwin textarea"); pg.wait_for_timeout(250)
        pg.keyboard.type("hello")
        check(f"{label}: typing: the mic turns into the send button", vis(".cwin .cwsend") and not vis(".cwin .cwmic"))
        sb = rect(".cwin .cwsend"); row = pg.locator(FULL + " .cwin").bounding_box()
        check(f"{label}: typing: ONE slim row above the keyboard: [text box] [send] only (attach / call / ... step aside), buttons <= 44 px (the finger-size rule of #895 wins over the old 40 px: iOS minimum target; the row stays slim, <= 62 px)",
              row["height"] <= 62 and sb["height"] <= 44.5 and (mb is None or mb["height"] <= 44.5) and not any(vis(".cwin " + c) for c in (".cwatt", ".cwcall", ".cwcfg")), (row, sb, mb))
        check(f"{label}: the text box and the button sit on the same row", abs((tb["y"] + tb["height"]) - (sb["y"] + sb["height"])) < 6, (tb, sb))
        pg.keyboard.press("Control+A"); pg.keyboard.press("Backspace")
        shot(pg, "chat-full-typing")
        pg.evaluate("__vvSet(innerHeight,0)"); pg.evaluate("document.activeElement.blur()"); pg.wait_for_timeout(300)
        check(f"{label}: keyboard down: attach / mic / call / ... are all back in the same single row", all(vis(".cwin " + c) for c in (".cwatt", ".cwmic")) and pg.locator(FULL + " .cwin").bounding_box()["height"] <= 62)
        pg.locator(FULL + " .cwh .cwback").tap(); pg.wait_for_timeout(600)
        check(f"{label}: the back arrow returns to the Recent chats list", pg.locator(".cw.full").count() == 0 and pan.is_visible(), pg.locator(".cw.full").count())
        pg.locator(f'#dock .dkrow[data-dk="{names[0]}"]').first.tap(); pg.wait_for_selector(".cw.full .cwin textarea"); pg.wait_for_timeout(300)
        pg.evaluate("history.back()"); pg.wait_for_timeout(600)
        check(f"{label}: the phone back gesture also returns to the list", pg.locator(".cw.full").count() == 0 and pan.is_visible(), pg.locator(".cw.full").count())
        pg.locator("#dock .dkph").tap(); pg.wait_for_timeout(300)
        check(f"{label}: 'dashboard' leaves the list for the dashboard; the pill brings it back", not pg.locator("#dock .dkpanel").count() and pg.locator("#dock .dkpill").count() == 1)
        pg.locator("#dock .dkpill").tap(); pg.wait_for_timeout(300)
        check(f"{label}: ... the list is back", pan.is_visible())
    else:
        bb = pg.locator(".cw.full").bounding_box()
        check(f"{label}: desktop: the full chat sits to the right of the list (not over it), no dock box", bb["x"] >= 300 and bb["width"] < vw - 300 + 2 and pg.locator("#dock .dkbox").count() == 0, bb)
    pushed = [k for p in POSTS[n0:] for k in p]
    check(f"{label}: opening chats never sends open / min / expanded to the server (it only 'touches' the chat)", not {"open", "min", "expanded"} & set(pushed) and "touch" in pushed, pushed)
    # another device changes ITS windows: this one does not follow
    SERVER.update(open=[names[2]], min=[names[2]], expanded=True, rev=SERVER["rev"] + 1)
    before = pg.evaluate("JSON.stringify([DK.expanded])")
    pg.evaluate("dkPoll()"); pg.wait_for_timeout(700)
    after = pg.evaluate("JSON.stringify([DK.expanded])")
    check(f"{label}: a window state another device saved on the server is NOT adopted (expanded stays this device's own)", before == after, (before, after))
    SERVER.update(open=[], min=[], expanded=False)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    names = []   # filled from the page's own rows before the first real run (the dock mock reads this list)
    with sync_playwright() as p:
        errs = []
        def page(ctx):
            pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route); pg.route("**/api/dock", dock_route(names)); pg.route("**/api/voice", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"enabled": True}))); return pg
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1300, "height": 900}); pg = page(ctx)
        run(pg, "desktop (Chromium)", False, names)
        b.close()
        b = p.webkit.launch()
        for label, dev, phone in (("iPhone 15", "iPhone 15", True), ("iPad Pro 11 portrait", "iPad Pro 11", False)):
            ctx = b.new_context(**p.devices[dev]); ctx.add_init_script(VV); pg = page(ctx)
            run(pg, f"{label} (WebKit)", phone, names)
            ctx.close()
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
