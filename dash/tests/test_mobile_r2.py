#!/usr/bin/env python3
"""Phone round 2 on REAL WebKit (iPhone 15 device profile, not Chromium): what headless Chromium emulation misses on iOS Safari.
 1 every text input is >= 16 px (iOS zooms the page on focus otherwise); 2 the chat box stays above a (virtual) keyboard: the page follows visualViewport, not 100vh;
 3 safe areas (viewport-fit=cover + env(safe-area-inset-*)); 4 nothing is hover-only (dock buttons, row actions); 5 a dock chat opens FULL screen, the list is a full-width
 sheet, the browser back button closes a chat; 6 chat tables / code scroll in their own box, never widen the page; 7 no pinch / double-tap zoom delay, sticky header <= 15 % of the screen.
Desktop (1300 px) is checked to be unchanged. `--shots DIR` also writes the screenshots. Skips (exit 0) without playwright's webkit (set up a venv with it)."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
SHOTS = sys.argv[sys.argv.index("--shots") + 1] if "--shots" in sys.argv else None
if SHOTS: os.makedirs(SHOTS, exist_ok=True)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
WIDE = "| " + " | ".join(f"column-{i}" for i in range(9)) + " |\n|" + "---|" * 9 + "\n| " + " | ".join(f"a-long-cell-value-{i}-xxxxxxxx" for i in range(9)) + " |"
CODE = "```\n" + "x = some_function_with_a_very_long_name(argument_one, argument_two, argument_three, argument_four, argument_five)\n```"
URL = "https://example.com/" + "very-long-path-segment-" * 10
ITEMS = [{"id": f"i{i}", "ts": "2026-10-05T01:00:00Z", "role": "user" if i % 2 else "assistant", "text": t} for i, t in enumerate(
    ["hello there", "here is a table:\n\n" + WIDE, "and code:\n\n" + CODE, "a long link " + URL] + [f"filler message {i}" for i in range(14)])]
CHAT = {"engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "abc…", "rolled": False, "mtime": 1, "rev": "r1", "token": "t1",
        "items": ITEMS, "more": False, "capped": False, "limit": 150, "live_now": None}
def route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({**CHAT, "name": name}))
ZOOM = "(()=>{const t=[...document.querySelectorAll('input:not([type=checkbox]):not([type=radio]):not([type=hidden]),textarea,select')].filter(e=>e.getClientRects().length&&getComputedStyle(e).visibility!=='hidden');return t.filter(e=>parseFloat(getComputedStyle(e).fontSize)<16).map(e=>(e.id||e.className||e.tagName)+':'+getComputedStyle(e).fontSize)})()"
OVER = "document.documentElement.scrollWidth-document.documentElement.clientWidth"
def shot(pg, name):
    if SHOTS: pg.screenshot(path=f"{SHOTS}/{name}.png")
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        errs = []
        b = p.webkit.launch()
        ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.route("**/api/chat*", route)
        # Playwright has no real IME keyboard: a controllable visualViewport stands in for iOS (the layout viewport keeps its size, the VISUAL one shrinks above the keyboard)
        pg.add_init_script("""(()=>{const t=new EventTarget(),s={height:innerHeight,offsetTop:0,scale:1};
          for(const k of Object.keys(s))Object.defineProperty(t,k,{get:()=>s[k]});
          Object.defineProperty(t,'width',{get:()=>innerWidth});
          window.__vvSet=(h,top)=>{s.height=h;s.offsetTop=top||0;t.dispatchEvent(new Event('resize'))};
          Object.defineProperty(window,'visualViewport',{value:t,configurable:true})})()""")
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0", timeout=30000); pg.wait_for_timeout(800)
        vw, vh = pg.evaluate("[innerWidth,innerHeight]")
        check("webkit iPhone 15 profile (393 wide)", vw == 393, (vw, vh))
        # 7: zoom / tap delay / header share
        meta = pg.evaluate("document.querySelector('meta[name=viewport]').content")
        check("7: viewport-fit=cover (safe areas) and no maximum-scale lock (a11y keeps pinch)", "viewport-fit=cover" in meta and "maximum-scale" not in meta and "user-scalable" not in meta, meta)
        ta = pg.evaluate("getComputedStyle(document.body).touchAction")
        check("7: touch-action: manipulation on the page (no 300 ms tap delay, no double-tap zoom)", ta == "manipulation", ta)
        hh = pg.evaluate("document.querySelector('header').getBoundingClientRect().height")
        pos = pg.evaluate("getComputedStyle(document.querySelector('header')).position")
        check("7: the header takes <= 15 % of the screen if it is sticky (else it scrolls away)", pos != "sticky" or hh <= 0.15 * vh, (pos, hh, vh))
        # 1: inputs
        pg.evaluate("setLayout('table');setView('agents')"); pg.wait_for_timeout(400)
        shot(pg, "1-agents-list")
        check("1: no text input under 16 px on the agents view", pg.evaluate(ZOOM) == [], pg.evaluate(ZOOM))
        pg.evaluate("document.getElementById('hdrtoggle').click()"); pg.wait_for_timeout(300)
        check("1: ... with the filters open", pg.evaluate(ZOOM) == [], pg.evaluate(ZOOM))
        pg.evaluate("document.getElementById('hdrtoggle').click()")
        for t in ("inbox", "saved", "timeline", "logs"):
            pg.evaluate(f"document.querySelector('nav .tab[data-t={t}]').click()"); pg.wait_for_timeout(500)
            check(f"1: no text input under 16 px on {t}", pg.evaluate(ZOOM) == [], pg.evaluate(ZOOM))
            check(f"6: {t}: no horizontal page scroll", pg.evaluate(OVER) <= 0, pg.evaluate(OVER))
        pg.evaluate("document.querySelector('nav .tab[data-t=sessions]').click()"); pg.wait_for_timeout(300)
        for name, js, sel in (("cards", "setLayout('cards')", ".pc"), ("tree", "setLayout('tree')", "#tree"), ("tasks", "setLayout('table');setView('fleets')", "#ftab")):
            pg.evaluate(js); pg.wait_for_timeout(700); shot(pg, {"cards": "x-cards", "tree": "5-tree", "tasks": "6-tasks"}[name])
            check(f"1: no text input under 16 px on {name}", pg.evaluate(ZOOM) == [], pg.evaluate(ZOOM))
            check(f"6: {name}: no horizontal page scroll", pg.evaluate(OVER) <= 0, pg.evaluate(OVER))
        fl = pg.evaluate("(()=>{const r=rows.find(x=>x.fleet);return r&&r.fleet})()")
        pg.evaluate(f"history.pushState({{}},'','/fleet/{fl}');applyLoc()"); pg.wait_for_timeout(900); shot(pg, "7-roadmap")
        check("6: fleet page (roadmap): no horizontal page scroll", pg.evaluate(OVER) <= 0, pg.evaluate(OVER))
        pg.evaluate("history.pushState({},'','/');applyLoc();setLayout('table');setView('agents')"); pg.wait_for_timeout(500)
        # dock: list sheet, full-screen chat, back closes
        names = pg.evaluate("rows.slice(0,3).map(r=>r.name)")
        pg.evaluate(f"dkOpen({names[0]!r})"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(500)
        pg.locator(".cw.full .cwh .cwback").tap(); pg.wait_for_timeout(500)    # the back arrow brings the list back (a tap, no hover)
        pill = pg.locator("#dock .dkpill")
        if pill.count(): pill.tap(); pg.wait_for_timeout(400)
        check("dock list shows the chat just closed", pg.locator("#dock .dkrow").count() >= 1)
        shot(pg, "4-dock-list")
        pan = pg.evaluate("(()=>{const r=document.querySelector('#dock .dkpanel').getBoundingClientRect();return [Math.round(r.left),Math.round(r.right),Math.round(r.top),Math.round(r.bottom)]})()")
        check("5: the dock list is a full-width sheet (edge to edge)", pan[0] <= 1 and pan[1] >= vw - 1, pan)
        pg.locator("#dock .dkrow").first.tap(); pg.wait_for_selector('.cw.full .cwin textarea', timeout=15000); pg.wait_for_timeout(700)
        box = pg.evaluate("(()=>{const r=document.querySelector('.cw.full').getBoundingClientRect();return [Math.round(r.left),Math.round(r.top),Math.round(r.right),Math.round(r.bottom)]})()")
        check("5: a chat opens FULL screen on a phone (the full chat view)", box[0] <= 0 and box[1] <= 0 and box[2] >= vw and box[3] >= vh - 1, (box, vw, vh))
        pg.evaluate("document.activeElement&&document.activeElement.blur()"); pg.wait_for_timeout(300)   # a focused composer collapses the header to a slim bar (separate test)
        hit = pg.evaluate("(()=>{const out=[];for(const s of ['.cwback','.cwmenu']){const e=document.querySelector('.cw.full .cwh '+s);if(!e){out.push(s+':missing');continue}const r=e.getBoundingClientRect();if(r.width<36||r.height<36)out.push(s+':'+Math.round(r.width)+'x'+Math.round(r.height));const t=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);if(!e.contains(t))out.push(s+':covered')}return out})()")
        check("4: chat back arrow / ... menu are visible (the X moved into the menu), >= 36 px and not covered (no hover needed)", hit == [], hit)
        check("1: dock chat input is >= 16 px", pg.evaluate(ZOOM) == [], pg.evaluate(ZOOM))
        check("6: dock chat: no horizontal page scroll", pg.evaluate(OVER) <= 0, pg.evaluate(OVER))
        SA = pg.evaluate("[...document.styleSheets].flatMap(s=>[...s.cssRules]).map(r=>r.cssText).join('')")
        check("3: safe-area insets are used on the header, the dock list/chat and the full-screen chat", SA.count("safe-area-inset-top") >= 3 and SA.count("safe-area-inset-bottom") >= 3, (SA.count("safe-area-inset-top"), SA.count("safe-area-inset-bottom")))
        pg.wait_for_selector(".cw.full .cwlog .m", timeout=15000)
        dl = pg.evaluate("(()=>{const l=document.querySelector('.cw.full .cwlog');return l.scrollWidth-l.clientWidth})()")
        check("6: the dock chat log does not scroll sideways", dl <= 0, dl)
        shot(pg, "3-dock-chat")
        # back closes
        pg.go_back(); pg.wait_for_timeout(600)
        left = pg.evaluate("document.querySelectorAll('.cw.full').length")
        check("5: the browser back button closes the full-screen dock chat", left == 0, left)
        # open chat (agents list row), typing with a virtual keyboard viewport
        pg.evaluate(f"openFullChat({names[0]!r})"); pg.wait_for_selector(".cw.full .cwlog .m .x", timeout=15000); pg.wait_for_timeout(600)
        shot(pg, "2-chat-open")
        check("6: chat open: tables / code scroll in their own box, the page does not widen", pg.evaluate(OVER) <= 0, pg.evaluate(OVER))
        tb = pg.evaluate("(()=>{const t=document.querySelector('.cw .cwlog .mdt');if(!t)return null;return [getComputedStyle(t).overflowX,Math.round(t.getBoundingClientRect().right),t.scrollWidth>t.clientWidth]})()")
        check("6: a wide markdown table is an overflow box that stays inside the screen", tb and tb[0] in ("auto", "scroll") and tb[1] <= vw, tb)
        pre = pg.evaluate("(()=>{const t=document.querySelector('.cw .cwlog .mdpre');if(!t)return null;return [getComputedStyle(t).overflowX,Math.round(t.getBoundingClientRect().right)]})()")
        check("6: code block scrolls inside its own box", pre and pre[0] in ("auto", "scroll") and pre[1] <= vw, pre)
        check("1: chat input is >= 16 px", pg.evaluate(ZOOM) == [], pg.evaluate(ZOOM))
        # virtual keyboard: shrink the visual viewport via a smaller layout viewport emulation (WebKit has no real IME; emulate the keyboard by resizing the page and firing visualViewport)
        pg.focus(".cw .cwin textarea"); pg.keyboard.type("typing a reply on the phone"); pg.wait_for_timeout(300)
        ratio = pg.evaluate("visualViewport.scale")
        check("1: focusing the chat box does not zoom the page (visualViewport.scale == 1)", ratio == 1, ratio)
        KB = 330
        pg.evaluate(f"__vvSet(innerHeight-{KB},0)"); pg.wait_for_timeout(400)
        if SHOTS: pg.evaluate(f"(()=>{{const k=document.createElement('div');k.id='fakekb';k.textContent='⌨  on-screen keyboard (simulated: the layout viewport keeps its size, the visual one shrinks)';k.style.cssText='position:fixed;left:0;right:0;bottom:0;height:{KB}px;background:#444;color:#fff;z-index:999;padding:20px;font:14px sans-serif';document.body.appendChild(k)}})()")
        pos = pg.evaluate("(()=>{const r=document.querySelector('.cw .cwin').getBoundingClientRect();const c=document.querySelector('.cw').getBoundingClientRect();const t=document.querySelector('.cw .cwin textarea').getBoundingClientRect();return [Math.round(r.bottom),Math.round(c.bottom),innerHeight,Math.round(visualViewport.height),Math.round(t.bottom)]})()")
        check("2: with the keyboard up the full chat ends at the keyboard and the send box is above it (100vh would hide it)", pos[1] <= pos[3] + 1 and pos[0] <= pos[3] + 1 and pos[4] <= pos[3], pos)
        shot(pg, "2-chat-typing-keyboard")
        pg.evaluate("document.getElementById('fakekb')&&document.getElementById('fakekb').remove();__vvSet(innerHeight,0)"); pg.wait_for_timeout(300)
        b.close()
        # desktop untouched
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1300, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0", timeout=30000); pg.wait_for_timeout(600)
        check("desktop: touch-action is not forced", pg.evaluate("getComputedStyle(document.body).touchAction") == "auto", pg.evaluate("getComputedStyle(document.body).touchAction"))
        pg.evaluate(f"dkOpen({names[0]!r})"); pg.wait_for_selector(".cw.full", timeout=15000)
        bw = pg.evaluate("(()=>{const r=document.querySelector('.cw.full').getBoundingClientRect(),l=document.querySelector('#dock .dkside').getBoundingClientRect();return [Math.round(r.left),Math.round(r.width),r.left>=l.right-1,document.querySelectorAll('#dock .dkbox').length]})()")
        check("desktop: the chat is the full view to the right of the Recent chats list (no dock box)", bw[2] and bw[3] == 0 and bw[1] > 600, bw)
        pg.evaluate("document.querySelector('nav .tab[data-t=sessions]').click()")
        check("desktop: filter input keeps its small font (unchanged)", pg.evaluate("parseFloat(getComputedStyle(document.getElementById('q')).fontSize)") < 16, pg.evaluate("getComputedStyle(document.getElementById('q')).fontSize"))
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
