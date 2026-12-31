#!/usr/bin/env python3
"""The Chats list's filter chip row (All / Masters / Devs / Research, one chip per org) with more chips than fit: it scrolls sideways (mouse wheel, shift+wheel, sideways wheel, touch swipe) with no scroll bar
and no page scroll, fades only at an edge that hides chips, and brings the chosen chip into view, also when the view opens again. Desktop full chat view (Chromium) and phone (iPhone 15 profile, Chromium:
real touch gestures go through CDP). The data is made up."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # noqa: F401  (isolate the host profile/DB before importing the app)
import os, subprocess, sys
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
ROW = "#dock .dkchips"
ORGS_JS = """n=>{ORGS.splice(0,ORGS.length,...Array.from({length:n},(_,i)=>({org:'Org-'+String(i).padStart(2,'0'),folder:'cct',fleets:['f'+i],prefixes:[]})));DK.chtml=null;dkRender()}"""
# one row's state: does it overflow, which edges fade, which chips are wholly inside it
STATE = """()=>{const c=document.querySelector('#dock .dkchips'),r=c.getBoundingClientRect(),all=[...c.querySelectorAll('.dkchip')];
  const inside=e=>{const q=e.getBoundingClientRect();return q.left>=r.left-1&&q.right<=r.right+1};
  return{over:c.scrollWidth>c.clientWidth+1,x:c.scrollLeft,ml:c.classList.contains('ml'),mr:c.classList.contains('mr'),mask:getComputedStyle(c).maskImage!=='none',bar:c.offsetHeight-c.clientHeight>1,
    seen:all.filter(inside).map(e=>e.dataset.fc),all:all.map(e=>e.dataset.fc),on:all.filter(e=>e.classList.contains('on')).map(e=>e.dataset.fc),page:[scrollX,scrollY]}}"""
def state(pg):
    pg.wait_for_timeout(250); return pg.evaluate(STATE)
def freeze(pg):
    """Every poll replaces ORGS with the server's list: stop the polls, so the made-up orgs stay."""
    pg.route("**/api/sessions*", lambda r: r.abort()); pg.route("**/api/state*", lambda r: r.abort()); pg.wait_for_timeout(1000)
def load(pg):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("window.__dkReady && rows.length>6 && ORGS.length", timeout=30000)
def point(pg):
    r = pg.locator(ROW).bounding_box(); return r["x"] + r["width"] / 2, r["y"] + r["height"] / 2
def reach_end(pg, label, scroll):
    first = state(pg); last = first["all"][-1]
    check(f"{label}: more chips than fit, only the right edge fades, no scroll bar", first["over"] and first["mr"] and first["mask"] and not first["ml"] and not first["bar"] and last not in first["seen"], first)
    seen = set(first["seen"]); s = first
    for _ in range(40):
        scroll(); s = state(pg); seen.update(s["seen"])
        if not s["mr"]: break
    check(f"{label}: every chip of the row can be reached, the last one too", seen == set(s["all"]) and last in s["seen"], (sorted(set(s["all"]) - seen), s))
    check(f"{label}: at the end only the left edge fades and the page did not move", s["ml"] and not s["mr"] and s["page"] == first["page"], s)
def swipe(pg, cdp, dx, dy):
    """A real finger on the row (CDP raw touches: the browser itself scrolls)."""
    x, y = point(pg); x -= dx / 2
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
    for i in range(1, 11):
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x + dx * i / 10, "y": y + dy * i / 10}]}); pg.wait_for_timeout(16)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []}); pg.wait_for_timeout(250)
def chosen(pg, label, fc):
    s = state(pg)
    check(f"{label}: the chosen chip {fc} is on and wholly in view", fc in s["on"] and fc in s["seen"], s)
try:
    with sync_playwright() as p:
        errs = []
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1300, "height": 800}); pg.on("pageerror", lambda e: errs.append(str(e))); load(pg); freeze(pg)
        pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000)
        pg.evaluate(ORGS_JS, 12); pg.wait_for_selector(ROW + " .dkchip[data-fc='o:Org-11']", state="attached")
        pg.mouse.move(*point(pg))
        reach_end(pg, "desktop wheel", lambda: pg.mouse.wheel(0, 150))
        for _ in range(20): pg.mouse.wheel(-150, 0)
        check("desktop: a sideways wheel goes back to the start", state(pg)["x"] == 0)
        pg.keyboard.down("Shift"); pg.mouse.wheel(0, 150); pg.keyboard.up("Shift")
        check("desktop: shift+wheel scrolls the row", state(pg)["x"] > 0)
        x = state(pg)["x"]
        pg.evaluate("document.querySelector('#dock .dkchips').dispatchEvent(new WheelEvent('wheel',{deltaY:3,deltaMode:1,cancelable:true}))")
        check("desktop: a wheel that counts lines moves by lines", state(pg)["x"] > x + 20)
        kept = pg.evaluate("[{deltaY:50,ctrlKey:true}].map(o=>document.querySelector('#dock .dkchips').dispatchEvent(new WheelEvent('wheel',{...o,cancelable:true})))")
        check("desktop: ctrl+wheel (zoom) is left to the browser", kept == [True])
        pg.locator(ROW + " .dkchip[data-fc='o:Org-11']").click(); chosen(pg, "desktop", "o:Org-11")
        pg.locator(ROW + " .dkchip[data-fc='r:devs']").click(); chosen(pg, "desktop", "r:devs")
        pg.locator(ROW + " .dkchip[data-fc='all']").click(); chosen(pg, "desktop", "all")
        pg.unroute("**/api/sessions*"); pg.unroute("**/api/state*")
        pg.evaluate("""localStorage.setItem('cctdockf',JSON.stringify({org:'Org-11',role:''}))""")
        load(pg); freeze(pg)
        pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000)
        pg.evaluate(ORGS_JS, 12); chosen(pg, "desktop, view opened before its org was listed", "o:Org-11")
        pg.evaluate("DKF.org='';DKF.role=''"); pg.evaluate(ORGS_JS, 0)
        s = state(pg); check("desktop: chips that fit have no fade", not s["over"] and not s["ml"] and not s["mr"] and not s["mask"], s)
        pg.mouse.move(*point(pg)); pg.mouse.wheel(0, 150)
        check("desktop: ... and the wheel moves nothing", state(pg)["x"] == 0)

        ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); load(pg); freeze(pg)
        pg.evaluate("DK.pdash=false;dkRender()"); pg.evaluate(ORGS_JS, 12); pg.wait_for_selector(ROW + " .dkchip[data-fc='o:Org-11']", state="attached")
        cdp = ctx.new_cdp_session(pg)
        swipe(pg, cdp, 0, -200); check("phone: a vertical swipe on the row does not move it", state(pg)["x"] == 0)
        reach_end(pg, "phone swipe", lambda: swipe(pg, cdp, -200, 0))
        pg.locator(ROW + " .dkchip[data-fc='o:Org-11']").tap(); chosen(pg, "phone", "o:Org-11")
        pg.evaluate("document.querySelector('#dock .dkchips').scrollLeft=0")
        check("phone: scrolled away, the chosen chip is out of view", "o:Org-11" not in state(pg)["seen"])
        pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000); pg.wait_for_timeout(300)
        pg.evaluate("leaveFull();DK.pdash=false;dkRender()"); chosen(pg, "phone, back on the list", "o:Org-11")
        check("no page errors", not page_errors(errs), errs)
        b.close()
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
