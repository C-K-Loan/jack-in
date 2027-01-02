#!/usr/bin/env python3
"""Hyperspace grid in a browser: arrows and a fake gamepad move between workspaces and slides, open a screen and go back,
leave the demo for the empty grid and come back, and type an answer that sends nothing."""
from _port import free_port
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import os, sys, subprocess, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
PORT = free_port()
BASE = "http:" + f"//localhost:{PORT}"
PAD = "window.pad={buttons:Array.from({length:16},()=>({pressed:false})),axes:[0,0]};navigator.getGamepads=()=>[window.pad]"
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = []


def check(name, got, want):
    print(("ok   " if got == want else "FAIL ") + name, "" if got == want else f"got {got!r}, want {want!r}")
    if got != want:
        bad.append(name)


def drive(b, w, h):
    pg = b.new_page(viewport={"width": w, "height": h})
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.add_init_script(PAD)
    pg.goto(f"{BASE}/screens/hyperspace/index.html")
    pg.wait_for_selector(".card.on iframe")
    where = lambda: pg.inner_text("#where")
    full = lambda: pg.evaluate("document.body.classList.contains('full')")

    def pad(button=None, axes=(0, 0)):
        pg.evaluate("([n,a])=>{window.pad.axes=a;if(n!==null)window.pad.buttons[n].pressed=true}", [button, list(axes)])
        pg.wait_for_timeout(120)
        pg.evaluate("window.pad.axes=[0,0];window.pad.buttons.forEach(x=>x.pressed=false)")
        pg.wait_for_timeout(120)

    check("start", where(), "1.1")
    for key, want in (("ArrowRight", "1.2"), ("ArrowDown", "2.1"), ("ArrowRight", "2.2"), ("ArrowRight", "2.2"), ("ArrowUp", "1.2"), ("ArrowLeft", "1.1")):
        pg.keyboard.press(key)
        check(key, where(), want)
    pad(button=15); check("pad right", where(), "1.2")
    pad(axes=(0, 0.9)); check("stick down", where(), "2.2")
    pad(axes=(-0.9, 0.1)); check("stick left", where(), "2.1")
    pad(button=0); check("pad A opens", full(), True)
    box = pg.evaluate("(()=>{const r=document.querySelector('.card.on').getBoundingClientRect();return [r.width,r.height]})()")
    check("open card fills the window", box, [w, h])
    path = pg.frame_locator(".card.on iframe").locator("#path")
    path.filter(has_text="1 of").wait_for()
    pad(button=13); check("pad down reaches the open screen", "(2 of" in path.inner_text(), True)
    pad(button=1); check("pad B goes back", (full(), where()), (False, "2.1"))
    pg.keyboard.press("Enter"); check("Enter opens", full(), True)
    pg.frame_locator(".card.on iframe").locator("#code").click()
    pg.keyboard.press("Escape"); check("Esc after a click inside goes back", full(), False)
    pg.keyboard.press("ArrowDown"); check("keys return to the grid", where(), "3.1")
    # leave the demo: button, Esc, Alt+Esc, Menu; the choice survives a reload
    badge = lambda: pg.is_visible("#badge")
    mode = lambda: pg.inner_text("#mode")
    check("demo badge", (badge(), pg.inner_text("#badge"), mode()), (True, "Demo", "Leave demo"))
    pg.keyboard.press("Escape"); check("Esc leaves the demo", (badge(), mode(), where()), (False, "Back to demo", "1.1"))
    check("own grid frames nothing", pg.locator("iframe").count(), 0)
    check("attention stack is first", "Nothing needs you right now" in pg.inner_text(".card.on"), True)
    check("three first steps", pg.locator(".card.on li").count(), 3)
    pg.reload(); pg.wait_for_selector(".card.on .own")
    check("choice remembered", mode(), "Back to demo")
    pg.keyboard.press("Escape"); check("Esc does not re-enter", mode(), "Back to demo")
    pg.keyboard.press("ArrowRight"); check("empty card", pg.inner_text(".card.on .own"), "Empty card")
    pg.click("#mode"); check("button goes back to demo", (badge(), where()), (True, "1.1"))
    pad(button=9); check("pad Menu leaves", mode(), "Back to demo")
    pg.keyboard.press("Alt+Escape"); check("Alt+Esc returns", mode(), "Leave demo")
    pg.wait_for_selector(".card.on iframe")
    pad(button=1); check("pad B on the grid keeps the demo", mode(), "Leave demo")
    # the text box: no request leaves the page
    asked = []
    pg.wait_for_load_state("networkidle")
    pg.on("request", lambda r: asked.append(r.url))
    modal = lambda: pg.is_visible("#modal")
    pg.keyboard.press("t"); check("T opens the box, empty", (modal(), pg.input_value("#answer")), (True, ""))
    pg.keyboard.type("hello"); check("typing stays in the box", (pg.input_value("#answer"), where()), ("hello", "1.1"))
    pg.keyboard.press("Escape"); check("Esc cancels only", (modal(), mode(), pg.inner_text("#toast")), (False, "Leave demo", ""))
    pad(button=2); check("pad X opens", modal(), True)
    pad(button=0); check("pad A sends", (modal(), pg.inner_text("#toast")), (False, "Not sent: this box is not connected yet"))
    pg.click("#type"); pg.click("#cancel"); check("Cancel button", modal(), False)
    pg.click("#type"); pg.click("#send"); check("Send button", modal(), False)
    check("the demo box starts empty", (pg.click("#type"), pg.input_value("#answer"))[1], "")
    pg.click("#cancel")
    pg.click("#mode")
    pg.keyboard.press("t"); pg.keyboard.type("my answer"); pg.click("#send")
    check("own grid says not sent", pg.inner_text("#toast"), "Not sent: this box is not connected yet")
    pg.keyboard.press("t"); check("own grid keeps the text", pg.input_value("#answer"), "my answer")
    pg.click("#cancel")
    check("nothing requested", asked, [])
    check("no page errors", errors, [])
    if os.environ.get("HYPERSPACE_SHOTS"):
        pg.keyboard.press("ArrowUp"); pg.keyboard.press("ArrowUp"); pg.wait_for_timeout(800)
        pg.screenshot(path=f"{os.environ['HYPERSPACE_SHOTS']}/grid-{w}.png")
        pg.keyboard.press("Enter"); pg.wait_for_timeout(500)
        pg.screenshot(path=f"{os.environ['HYPERSPACE_SHOTS']}/full-{w}.png")
    pg.close()


def centred(b, w, h):
    """Every card of the demo, selected after its screens have loaded, is wholly on screen."""
    pg = b.new_page(viewport={"width": w, "height": h})
    pg.goto(f"{BASE}/screens/hyperspace/index.html")
    pg.wait_for_selector(".card.on iframe")

    def outside():
        pg.wait_for_load_state("networkidle")
        pg.wait_for_timeout(500)
        return pg.evaluate("(()=>{const e=document.querySelector('.card.on'),r=e.getBoundingClientRect();"
                           "return r.left>=0&&r.top>=0&&r.right<=innerWidth&&r.bottom<=innerHeight&&!e.scrollLeft&&!e.scrollTop?null:[e.dataset.at,Math.round(r.left),Math.round(r.top)]})()")

    wrong = []
    for row, slides in enumerate((4, 2, 2, 3)):
        if row:
            pg.keyboard.press("ArrowDown")
        for _ in range(slides - 1):
            wrong.append(outside())
            pg.keyboard.press("ArrowRight")
        wrong.append(outside())
        for _ in range(slides - 1):
            pg.keyboard.press("ArrowLeft")
    pg.set_viewport_size({"width": h, "height": w})
    wrong.append(outside())
    check(f"selected card on screen {w}x{h}", [x for x in wrong if x], [])
    pg.close()


try:
    for _ in range(60):
        try: urllib.request.urlopen(f"{BASE}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch()
        for w, h in ((1920, 1080), (1080, 1920)):
            drive(b, w, h)
        for w, h in ((1280, 720), (1920, 1080), (1080, 1920)):
            centred(b, w, h)
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
