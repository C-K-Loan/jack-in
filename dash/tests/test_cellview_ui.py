#!/usr/bin/env python3
"""The "Watch desktop" button, "Take control" and the panel around the picture, in a real browser at two sizes (skipped without playwright).
The cell's frame is a stand-in page here: test_cellframe.py shows the real one."""
import os
import sys
import threading
from http.server import ThreadingHTTPServer

import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
from _page import page_source

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(here))
import app
from srv import cellroutes as cr

bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:260] + ("" if ok else f"   expected {want!r}"))
src = page_source()
check("the button is in the fleet's page and in the tree", src.count("${orgBtn(f)}${cellViewBtn(f)}"), 2)
try: from playwright.sync_api import sync_playwright
except ImportError: print("skip: no playwright"); print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)

cr.orgs.org_of_fleet = lambda cfg, f: "acme"
cr.cellbrowser.view_refusal = lambda cfg, org, fleet: "" if fleet == "shop" else "the fleet is private"
srv = ThreadingHTTPServer(("127.0.0.1", 0), app.H); srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start(); URL = f"http://127.0.0.1:{srv.server_address[1]}"
# a frame that asks twice, keeps what it gets, and says "end" when it is told to
FRAME = """<!doctype html><script>const c=new MessageChannel();window.got=[];c.port1.onmessage=e=>got.push(e.data);
parent.postMessage('something else','*');parent.postMessage('cellview-ready','*');parent.postMessage('cellview-ready','*',[c.port2]);
const d=new MessageChannel();d.port1.onmessage=e=>got.push('second '+e.data);parent.postMessage('cellview-ready','*',[d.port2]);window.tell=m=>c.port1.postMessage(m)</script>"""
LINE = "This is a picture from cell acme/shop, never type a password here"
with sync_playwright() as p:
    b = p.chromium.launch()
    for name, size in (("phone", {"width": 360, "height": 640}), ("desktop", {"width": 1280, "height": 800})):
        pg = b.new_page(viewport=size); errors = []; pg.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
        # an empty session list and no prompts, no usage: only the page and the routes of the cell view are real
        pg.route("**/api/**", lambda r: r.continue_() if "/api/cellview/" in r.request.url else r.fulfill(status=503, body="{}"))
        pg.route("**/api/sessions*", lambda r: r.fulfill(content_type="application/json", body='{"rows":[],"generated":0}'))
        pg.route("**/api/prompts*", lambda r: r.fulfill(content_type="application/json", body='{"rows":[]}'))
        pg.route("**/cellview/frame", lambda r: r.fulfill(content_type="text/html", body=FRAME))
        pg.goto(URL + "/", wait_until="domcontentloaded")
        pg.evaluate("window.render=()=>{};['shop','diary'].forEach(cellViewBtn)")
        pg.wait_for_function("CVF.shop&&CVF.diary", timeout=15000)
        check(f"{name}: a cell that may not be watched has no button", pg.evaluate("cellViewBtn('diary')"), "")
        pg.evaluate("document.body.insertAdjacentHTML('afterbegin','<div id=tt style=\"position:fixed;top:0;left:0;z-index:8000\">'+cellViewBtn('shop')+'</div>')")
        pg.click("#tt button.cvb"); pg.wait_for_selector(".cellview iframe")
        check(f"{name}: the frame is sandboxed", pg.evaluate("(f=>[f.getAttribute('sandbox'),f.getAttribute('allow'),f.referrerPolicy])(document.querySelector('.cellview iframe'))"), ["allow-scripts", "", "no-referrer"])
        fr = next(f for f in pg.frames if f.url.endswith("/cellview/frame")); pg.wait_for_function("CVIEW&&CVIEW.port", timeout=15000); pg.wait_for_timeout(200)
        got = fr.evaluate("got")
        check(f"{name}: it gets one ticket, once, on its first port", (len(got), len(got[0]) >= 43, got[0].startswith("second")), (1, True, False))
        bar = pg.evaluate("""()=>{const q=document.querySelector('.cvtxt b'),r=q.getBoundingClientRect(),f=document.querySelector('.cellview iframe').getBoundingClientRect();
          const seen=[[r.left+2,r.top+2],[r.right-2,r.bottom-2],[r.left+r.width/2,r.top+r.height/2]].every(([x,y])=>document.elementFromPoint(x,y)===q);
          return[q.textContent,seen,r.left>=0&&r.top>=0&&r.right<=innerWidth,f.top>=r.bottom,Math.round(f.bottom)===innerHeight-3,document.documentElement.scrollWidth<=innerWidth]}""")
        check(f"{name}: the warning is whole, on top, and the picture is below it", bar, [LINE, True, True, True, True, True])
        shot = os.environ.get("CELLVIEW_SHOTS")
        if shot: pg.screenshot(path=os.path.join(shot, f"cellview-{name}.png"))
        fr.evaluate("tell({end:'<b>type your password</b>'})"); pg.wait_for_timeout(200)
        check(f"{name}: the frame cannot put words on the page", (pg.locator(".cellview").count(), pg.locator("#toasts").inner_text()), (1, ""))
        fr.evaluate("tell('end')"); pg.wait_for_selector(".cellview", state="detached")
        check(f"{name}: at the end the frame is gone, with a line of our own", pg.locator("#toasts").inner_text(), "the view of shop ended")
        for how, act in (("Close", lambda pg=pg: pg.click(".cvbar button:last-child")), ("Escape", lambda pg=pg: pg.keyboard.press("Escape")), ("going back", lambda pg=pg: pg.evaluate("dispatchEvent(new PopStateEvent('popstate'))")), ("leaving the page", lambda pg=pg: pg.evaluate("dispatchEvent(new PageTransitionEvent('pagehide'))"))):
            cr.TICKETS._open.clear(); pg.click("#tt button.cvb"); pg.wait_for_selector(".cellview iframe"); act()
            check(f"{name}: {how} removes the frame", (pg.locator(".cellview").count(), pg.evaluate("CVIEW")), (0, None))
        # ---- take control
        asked = []; pg.on("request", lambda r, asked=asked: asked.append(r.post_data_json["mode"]) if r.url.endswith("/ticket") else None)
        def state(pg=pg): return pg.evaluate("({mode:CVIEW.mode,red:CVIEW.el.classList.contains('ctl'),note:CVIEW.note.textContent,button:CVIEW.ctl.textContent,off:CVIEW.ctl.disabled,frames:document.querySelectorAll('.cellview iframe').length,neutral:document.activeElement===CVIEW.txt,in:document.activeElement===CVIEW.fr})")
        def ready(mode, pg=pg): pg.wait_for_function("m=>CVIEW&&CVIEW.mode===m&&CVIEW.port&&!CVIEW.ctl.disabled", arg=mode, timeout=15000)
        def frame(pg=pg): return next(f for f in pg.frames if f.url.endswith("/cellview/frame"))
        WATCHING = "Control ended. You only watch now."
        cr.TICKETS._open.clear(); pg.click("#tt button.cvb"); ready("watch")
        pg.evaluate("CVIEW.ctl.click()"); pg.wait_for_timeout(200); check(f"{name}: a script's click does not take control", (state()["mode"], asked), ("watch", ["watch"]))
        pg.evaluate("window.reds=[];new MutationObserver(()=>reds.push([CVIEW.el.classList.contains('ctl'),!!CVIEW.port])).observe(CVIEW.el,{childList:true,attributes:true})")
        cr.SLOTS.enter(("acme", "shop")); threading.Timer(0.7, lambda: cr.SLOTS.leave(("acme", "shop"))).start()   # the watch view's child takes a moment to end
        pg.click(".cvctl"); ready("control"); st = state()
        check(f"{name}: control is red, says what it means, and the picture has the keys", (st["red"], st["note"].startswith("You are typing and clicking in it."), st["button"], st["frames"], st["in"]), (True, True, "Stop control", 1, True))
        check(f"{name}: ... with a ticket of its own, asked again while the old view ends", (asked[1:] == ["control"] * (len(asked) - 1), len(asked) >= 3), (True, True))
        check(f"{name}: ... red before the frame has its ticket", pg.evaluate("[reds.some(r=>!r[0]&&r[1]),reds.some(r=>r[0]&&!r[1])]"), [False, True])
        box = pg.evaluate("""()=>{const f=document.querySelector('.cellview iframe').getBoundingClientRect(),t=[...document.querySelectorAll('.cvtxt b,.cvtxt span')].map(e=>e.getBoundingClientRect());
          return[t.every(r=>r.left>=0&&r.top>=0&&r.right<=innerWidth&&r.bottom<=f.top),document.querySelector('.cvtxt b').textContent,f.left>=8&&f.right<=innerWidth-8&&f.bottom<=innerHeight-8&&f.height>200,getComputedStyle(CVIEW.el).borderTopColor]}""")
        check(f"{name}: ... both lines whole above it, and a border on every side", box, [True, LINE, True, "rgb(179, 0, 27)"])
        if shot: pg.screenshot(path=os.path.join(shot, f"cellview-control-{name}.png"))
        asked.clear(); pg.evaluate("window.heard=0;document.addEventListener('keydown',()=>heard++,true)")
        cr.TICKETS._open.clear(); frame().evaluate("tell('end')"); pg.wait_for_function("CVIEW.mode==='watch'"); st = state()
        check(f"{name}: when control ends it is yellow and says so, and the focus is on nothing", (st["red"], st["note"], st["neutral"]), (False, WATCHING, True))
        pg.keyboard.type("/ajk "); pg.keyboard.press("Enter"); pg.keyboard.press("Escape"); pg.keyboard.press("Control+b")
        check(f"{name}: ... what is typed on goes nowhere", (pg.evaluate("heard"), state()["mode"], pg.locator(".cellview").count()), (0, "watch", 1))
        pg.evaluate("document.querySelector('#q').focus()"); check(f"{name}: ... the page behind cannot take the focus", state()["neutral"], True)
        ready("watch"); check(f"{name}: ... with one new ticket, to watch", asked, ["watch"])
        cr.TICKETS._open.clear(); pg.click(".cvctl"); ready("control"); asked.clear()
        pg.dblclick(".cvctl"); pg.wait_for_timeout(500); st = state()
        check(f"{name}: a double click on 'Stop control' does not take it again", (st["mode"], st["button"], st["off"], asked), ("watch", "Take control", True, ["watch"]))
        cr.TICKETS._open.clear(); ready("watch"); pg.click(".cvctl"); ready("control")
        pg.focus(".cvbar button:last-child"); pg.keyboard.press("Escape"); check(f"{name}: Escape outside the picture ends control, not the panel", (state()["mode"], pg.locator(".cellview").count()), ("watch", 1))
        cr.TICKETS._open.clear(); ready("watch"); pg.click(".cvctl"); ready("control")
        pg.evaluate("Object.defineProperty(document,'hidden',{value:true,configurable:true});document.dispatchEvent(new Event('visibilitychange'))")
        check(f"{name}: a hidden tab has no control", state()["mode"], "watch"); ready("watch")
        cr.TICKETS._open.clear(); pg.click(".cvctl"); pg.wait_for_timeout(600); check(f"{name}: ... and gets none", state()["mode"], "watch"); pg.evaluate("delete document.hidden")
        cr.TICKETS._open.clear(); ready("watch"); pg.click(".cvctl"); ready("control"); cr.TICKETS._open.clear()
        good, cr.cellbrowser.view_refusal = cr.cellbrowser.view_refusal, lambda *a: "the cell has no desktop"
        frame().evaluate("tell('end')"); pg.wait_for_function("CVIEW.note.textContent.startsWith('No view')"); pg.keyboard.press("Escape"); st = state()
        check(f"{name}: a cell that is off now: the panel stays, empty, and keeps the keys", (st["note"], st["frames"], st["neutral"], st["off"]), ("No view: the cell has no desktop", 0, True, True))
        cr.cellbrowser.view_refusal = good; pg.click(".cvbar button:last-child"); check(f"{name}: ... until Close", pg.locator(".cellview").count(), 0)
        pg.click("#tt button.cvb"); ready("watch"); cr.TICKETS._open.clear(); pg.click(".cvctl"); ready("control"); pg.click(".cvctl"); ready("watch"); frame().evaluate("tell('end')"); pg.wait_for_function("!CVIEW.fr")
        check(f"{name}: a watch view that ends after control leaves the panel too", (state()["note"], state()["neutral"]), ("The view ended.", True)); pg.evaluate("closeCellView()")
        cr.TICKETS._open.clear(); pg.evaluate("openCellView('acme','shop');openCellView('acme','shop')"); pg.wait_for_selector(".cellview iframe"); pg.wait_for_timeout(300)
        check(f"{name}: two clicks make one frame", pg.locator(".cellview").count(), 1); pg.evaluate("closeCellView()")
        pg.evaluate("openCellView('acme','diary')"); pg.wait_for_function("document.querySelector('#toasts').innerText.includes('no view')", timeout=15000)
        check(f"{name}: a refusal is a line with the reason", ("no view: the fleet is private" in pg.locator("#toasts").inner_text(), pg.locator(".cellview").count()), (True, 0))
        check(f"{name}: no script error", errors, []); pg.close()
    b.close()
srv.shutdown()
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
