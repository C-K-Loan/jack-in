#!/usr/bin/env python3
"""Desktop, WhatsApp Web layout: no hover tooltip on a Recent chats row; no micro chat windows / minimized pills; a click on a row opens the FULL chat view with the Recent chats list (chips, Archived row, hover x)
as its left column and the chat on the right at full height: slim header (avatar, name, state, roadmap, menu), slim composer (attach, text, mic, send). Esc with an empty/unfocused composer (and browser back) returns to the root
dash; Esc with text in the composer keeps the chat. The phone is unchanged (control). /api/dock and /api/chat are mocked. Chromium desktop 1440x900 + Chromium iPhone 15 profile."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("oe")
SHOTS = os.environ.get("SHOTS", "")
def shot(pg, name):
    if SHOTS: os.makedirs(SHOTS, exist_ok=True); pg.screenshot(path=os.path.join(SHOTS, name + ".png"))
POSTS, REC, ARCH = [], [], []
def dock_route(r):
    if r.request.method == "POST":
        q = json.loads(r.request.post_data or "{}"); POSTS.append(q)
        if q.get("hide") in REC: REC.remove(q["hide"]); ARCH.insert(0, q["hide"])   # the mock server keeps the state like the real one
        if q.get("unhide") in ARCH: ARCH.remove(q["unhide"]); REC.insert(0, q["unhide"])
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"open": [], "min": [], "expanded": False, "rev": 1, "stuck": {}, "seen": {}, "ok": True,
              "recent": [{"name": n, "ts": 1780000000 - i, "last": {"role": "assistant", "who": "them", "text": "hello " + n, "ts": 1780000000 - i}, "unread": 0, "sendq": 0, "queued": 0} for i, n in enumerate(REC)],
              "archived": [{"name": n, "ts": 1770000000 - i, "last": {"who": "them", "text": "old " + n, "ts": 1770000000 - i}} for i, n in enumerate(ARCH)]}))
def chat_route(r):
    nm = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": nm, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))

def listnames(pg):
    return pg.evaluate("[...document.querySelectorAll('#dock .dklist .dkrow')].map(e=>e.dataset.dk)")
def box(pg, sel):
    return pg.evaluate("s=>{const e=document.querySelector(s);if(!e)return null;const r=e.getBoundingClientRect(),c=getComputedStyle(e);return {x:r.x,y:r.y,w:r.width,h:r.height,vis:r.width>0&&r.height>0&&c.display!=='none'&&c.visibility!=='hidden'}}", sel)
def setup(pg):
    pg.route("**/api/dock", dock_route); pg.route("**/api/chat*", chat_route); pg.route("**/api/voice", lambda r: r.fulfill(status=200, content_type="application/json", body='{"ok":true,"enabled":true}'))
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady && rows.length>6", timeout=30000)
    if not REC:
        nm = pg.evaluate("rows.filter(r=>!r.junk).map(r=>r.name)")
        REC.extend(nm[:4]); ARCH.extend(nm[4:6])
        pg.reload(); pg.wait_for_function("window.__dkReady && rows.length>6", timeout=30000)
    pg.evaluate("DK.expanded=true;DK.pdash=false;DK.lhtml=null;dkRender()"); pg.wait_for_selector("#dock .dklist .dkrow", timeout=10000)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_context(viewport={"width": 1440, "height": 900}).new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        setup(pg)
        check("root dash: the Recent chats widget lists the chats; no chat box, no minimized pill", len(listnames(pg)) >= 3 and pg.evaluate("document.querySelectorAll('#dock .dkbox').length") == 0, listnames(pg))
        check("no hover tooltip on a chat row (no title attribute on the row)", pg.evaluate("[...document.querySelectorAll('#dock .dkrow')].every(e=>!e.hasAttribute('title'))"))
        check("filter chips and the Archived row are in the desktop list too", pg.locator("#dock .dkchips .dkchip").count() >= 4 and pg.is_visible("#dock .dkarch"))
        n0 = listnames(pg)[0]
        pg.click(f'#dock .dkrow[data-dk="{n0}"]'); pg.wait_for_selector(".cw.full .cwh", timeout=15000); pg.wait_for_timeout(700)
        d, c = box(pg, "#dock"), box(pg, ".cw.full")
        check("click opens the FULL chat view (no micro box), the list stays as the LEFT column", pg.evaluate("document.body.classList.contains('wa')") and pg.evaluate("document.querySelectorAll('#dock .dkbox').length") == 0 and d["x"] == 0 and 300 <= d["w"] <= 420 and d["h"] >= 880, (d, c))
        check("the chat fills the rest (right of the list, to the window edges; the 34 px tab bar is above it)", abs(c["x"] - d["w"]) <= 2 and abs(c["x"] + c["w"] - 1440) <= 2 and abs(c["y"] + c["h"] - 900) <= 2 and c["h"] >= 900 - 34 - 2, c)   # to the bottom edge; the 34 px tab bar (window tiling) sits above it
        check("the list in the column: rows, chips and Archived row still there", len(listnames(pg)) >= 3 and pg.locator("#dock .dkchips .dkchip").count() >= 4 and pg.is_visible("#dock .dkarch"), listnames(pg))
        hdr = pg.evaluate("[...document.querySelectorAll('.cw.full .cwh > *')].filter(e=>e.getBoundingClientRect().width>0&&getComputedStyle(e).display!=='none').map(e=>e.className.split(' ').slice(0,2).join('.'))")
        check("slim header: avatar, name, roadmap and the menu; no minimize / fullscreen / host / source clutter", all(k in " ".join(hdr) for k in ("cwav", "rmbtn", "cwmenu")) and not any(k in " ".join(hdr) for k in ("cwmin", "cwhost", "cwsrc")), hdr)
        pg.click(".cw.full .cwh .cwmenu"); pg.wait_for_timeout(300)
        check("the ... menu opens the agents / tools / screen / meta list", pg.evaluate("(()=>{const m=document.querySelector('.cw.full .cwmore');return !!m&&getComputedStyle(m).display!=='none'&&m.getBoundingClientRect().height>40})()"))
        pg.keyboard.press("Escape"); pg.wait_for_timeout(200)
        check("Esc closes the open menu first (the chat stays)", pg.evaluate("!!document.querySelector('.cw.full')") and not pg.evaluate("document.querySelector('.cw.full').classList.contains('menu')"))
        comp = pg.evaluate("[...document.querySelectorAll('.cw.full .cwin > *')].filter(e=>e.getBoundingClientRect().width>0&&getComputedStyle(e).display!=='none').map(e=>e.tagName.toLowerCase()+'.'+(e.className||'').split(' ')[0])")
        check("slim composer: attach, text box, mic, send", all(k in " ".join(comp) for k in ("cwatt", "textarea", "cwmic", "cwsend")), comp)
        ch = box(pg, ".cw.full .cwin")
        check("the composer is one slim row", ch["h"] <= 70, ch)
        shot(pg, "desktop-wa")
        # Esc: empty composer -> root dash; text in the composer keeps the chat
        pg.click(".cw.full .cwin textarea"); pg.keyboard.type("draft text"); pg.keyboard.press("Escape"); pg.wait_for_timeout(300)
        check("Esc with text in the composer keeps the chat (and the draft)", pg.evaluate("!!document.querySelector('.cw.full')") and "draft text" in pg.input_value(".cw.full .cwin textarea"))
        pg.fill(".cw.full .cwin textarea", ""); pg.keyboard.press("Escape"); pg.wait_for_timeout(500)
        check("Esc with an empty composer goes back to the root dash (no chat, no box, list widget in its corner)", not pg.evaluate("!!document.querySelector('.cw.full')") and not pg.evaluate("document.body.classList.contains('wa')") and pg.evaluate("document.querySelectorAll('#dock .dkbox').length") == 0 and pg.evaluate("location.pathname") in ("/", ""), (pg.evaluate("location.pathname"), pg.evaluate("document.body.className")))
        # browser back does the same
        pg.click(f'#dock .dkrow[data-dk="{n0}"]'); pg.wait_for_selector(".cw.full .cwh", timeout=15000); pg.wait_for_timeout(400)
        pg.go_back(); pg.wait_for_timeout(700)
        check("browser back closes the chat the same way (and stays in the app)", pg.evaluate("typeof dkSearchOpen") == "function" and not pg.evaluate("!!document.querySelector('.cw.full')") and pg.evaluate("document.querySelectorAll('#dock .dkbox').length") == 0)
        if pg.evaluate("typeof dkSearchOpen") != "function": setup(pg)   # (back left the app: the check above says it; carry on)
        # keyboard flow: the search (hotkey) opens the chat in this view
        pg.evaluate("dkSearchOpen(true)"); pg.wait_for_selector("#dock .dksi", timeout=5000); pg.fill("#dock .dksi", n0[:4]); pg.wait_for_timeout(500)
        check("search results rows carry no hover tooltip either", pg.evaluate("(()=>{const r=[...document.querySelectorAll('#dock .dkrow')];return r.length>0&&r.every(e=>!e.hasAttribute('title'))})()"))
        pg.keyboard.press("Enter"); pg.wait_for_timeout(900)
        check("keyboard search -> Enter opens the chat in the full view", pg.evaluate("!!document.querySelector('.cw.full')") and pg.evaluate("document.querySelectorAll('#dock .dkbox').length") == 0, pg.evaluate("document.body.className"))
        # a click on another row of the left column switches the chat on the right
        n1 = next(x for x in listnames(pg) if x != pg.evaluate("document.querySelector('.cw.full .cwh b').title"))
        pg.click(f'#dock .dkrow[data-dk="{n1}"]'); pg.wait_for_timeout(1200)
        check("clicking another row switches the open chat (one full chat, the other agent, list still on the left)", pg.evaluate("document.querySelectorAll('.cw.full').length") == 1 and pg.evaluate("document.querySelector('.cw.full .cwh b').title") == n1 and pg.evaluate("document.body.classList.contains('wa')") and len(listnames(pg)) >= 3, (n1, pg.evaluate("[...document.querySelectorAll('.cw.full .cwh b')].map(e=>e.title)")))
        pg.keyboard.press("Escape"); pg.wait_for_timeout(300)
        # an agent card on the dashboard opens the same view
        pg.evaluate("dockOpen(rows.filter(r=>!r.junk)[0].name)"); pg.wait_for_timeout(800)
        check("dockOpen (agent card / deep link) opens the full view too, never a box", pg.evaluate("!!document.querySelector('.cw.full')") and pg.evaluate("document.querySelectorAll('#dock .dkbox').length") == 0)
        pg.keyboard.press("Escape"); pg.wait_for_timeout(300)
        # hover x still hides on desktop
        pg.evaluate("DK.expanded=true;dkRender()"); pg.hover(f'#dock .dkrow[data-dk="{REC[0]}"]'); pg.wait_for_timeout(200)
        check("hover x on a row stays on desktop", pg.evaluate("(()=>{const e=document.querySelector('#dock .dkrow .dkxr');return !!e})()"))
        check("no page errors (desktop)", not errs, errs[:3])
        ctx = b.new_context(**p.devices["iPhone 15"]); ph = ctx.new_page(); ph.on("pageerror", lambda e: errs.append(str(e))); setup(ph)
        ph.evaluate("DK.pdash=false;dkRender()"); ph.tap('#dock .dkrow'); ph.wait_for_selector(".cw.full .cwh", timeout=15000); ph.wait_for_timeout(500)
        check("PHONE unchanged: a row opens the full chat, no wa class, no box, no left column", not ph.evaluate("document.body.classList.contains('wa')") and ph.evaluate("document.querySelectorAll('#dock .dkbox').length") == 0 and ph.evaluate("!!document.querySelector('.cw.full')") and ph.evaluate("getComputedStyle(document.querySelector('.cw.full')).left") == "0px")
        check("no page errors (phone)", not errs, errs[:3]); b.close()
finally:
    srv.terminate()
check.finish()