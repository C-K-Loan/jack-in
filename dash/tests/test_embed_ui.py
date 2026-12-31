#!/usr/bin/env python3
"""The chat widget in a real browser (skipped without playwright): a fake app on a second 127.0.0.1 port shows the chat of a seeded fake agent.
The app may be hacked: it moves the focus, covers the frame and posts messages. `send_message` is a fake: nothing is ever typed anywhere."""
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import base64
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(here))
os.environ["CCT_PLUGINS"] = "preview"
import app
import _t
from cct import widget
from cct.config import Config

check = _t.checker("gw", width=100, cut=260)
try: from playwright.sync_api import sync_playwright
except ImportError: print("skip: no playwright"); sys.exit(0)

AGENT = "kb-agent"
rows = {AGENT: {"name": AGENT, "fleet": "kb", "cct_uuid": "c1", "mapping_uuid": "u1", "state": "live", "started": "2026-12-01T10:00:00", "engine": "claude"}}
app.known_rows = lambda: rows
items = [{"id": "1", "ts": "2026-12-29T01:00:00Z", "role": "assistant", "text": "<img src=x onerror=alert(1)> see https://a.example/x."}]
HOW = [{"live": True}]; reads, woken = [], []
def fake_chat(name, view="", since="", anchor=None, limit=0):
    reads.append(time.monotonic()); return 200, {**HOW[0], "source": "transcript", "token": str(len(items)), **({"unchanged": True} if since == str(len(items)) else {"items": items})}
def fake_wait(name, view="", since="", anchor=None, limit=0, wait=0.0, gone=None):
    end, was = time.monotonic() + 5, HOW[0]
    while time.monotonic() < end and since == str(len(items)) and was is HOW[0]: time.sleep(0.02)
    code, got = fake_chat(name, since=since); return code, {**got, "held": True}
app.chat_payload, app.chat_payload_wait = fake_chat, fake_wait
app.prewake = lambda name, who=None: (woken.append(name), (202, {"ok": True, "started": True}))[1]
app._human_stopped = lambda name, rows=None: not HOW[0]["live"] and not HOW[0].get("wakes_on_send") and not HOW[0].get("away")
parks = []
sent, rc = [], [0]
def fake_send(name, text, now=False, human=False, park=False, asyncmode=False, device=None, verb=None):
    parks.append(park); sent.append(text); items.append({"id": str(len(items) + 1), "ts": "2026-12-29T01:01:00Z", "role": "user", "text": text})
    app._SENDJOBS[f"s{len(sent)}"] = {"id": f"s{len(sent)}", "name": name, "state": "done", "t": time.time(), "code": 200, "result": {"ok": not rc[0], "rc": rc[0], "label": "the agent is busy"}}
    return 202, {"ok": True, "send_id": f"s{len(sent)}"}
app.send_message = fake_send


class App(BaseHTTPRequestHandler):
    """The embedding app, and a dev server for the preview."""
    def log_message(self, *a): pass
    def do_GET(self):
        body = PAGES.get(self.path.split("?")[0], "").encode()
        self.send_response(200 if body else 404); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)


def serve(handler):
    s = ThreadingHTTPServer(("127.0.0.1", 0), handler); s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start(); return f"http://127.0.0.1:{s.server_address[1]}"


DASH, KB, EVIL = serve(app.H), serve(App), serve(App)
widget.ORIGIN_RE = re.compile(r"http://127\.0\.0\.1:[0-9]+")   # https only in real life
cfg = Config.from_env(); os.makedirs(cfg.cct_dir, exist_ok=True)
def allow(*origins):
    with open(widget.path(cfg), "w", encoding="utf-8") as fh:
        json.dump({"v": 1, "apps": [{"origin": o, "label": "kb", "agent": AGENT, "fleet": "kb", "ids": ["c1", "u1"], "added": 1} for o in origins]}, fh)
allow(KB)
FRAME = f"{DASH}/embed?agent={AGENT}&app={KB.replace(':', '%3A').replace('/', '%2F')}"
PAGES = {
    "/app": f'<!doctype html><body style="height:100vh"><h1>kb</h1><script src="{DASH}/widget.js" data-agent="{AGENT}"></script>',
    "/note": f'<!doctype html><title>My note</title><body style="height:100vh"><p id="p">a chosen line</p><script src="{DASH}/widget.js" data-agent="{AGENT}" data-accent="#ffd000"></script>',
    "/raw": f'<!doctype html><body><input id="own"><iframe id="f" src="{FRAME}" style="position:absolute;left:0;top:60px;width:400px;height:500px"></iframe>',
    "/voice": f'<!doctype html><body style="height:100vh"><button id="mine">ask</button><script src="{DASH}/widget.js" data-agent="{AGENT}" data-mic data-button="off"></script><script>mine.onclick=()=>dispatchEvent(new Event("cct-widget:open"))</script>',
    "/dark": f'<!doctype html><body style="height:100vh"><script src="{DASH}/widget.js" data-agent="{AGENT}" data-theme="dark"></script>',
    "/dash": f'<!doctype html><body><iframe id="f" src="{DASH}/"></iframe>',
    "/outer": '<!doctype html><html><head></head><body><iframe src="inner" id="in"></iframe></body></html>',
    "/inner": "<!doctype html><p id=deep>nested</p>",
}
def chat_frame(pg):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        f = next((f for f in pg.frames if f.url.startswith(DASH + "/embed")), None)
        if f: return f
        pg.wait_for_timeout(50)
    raise AssertionError("no chat frame")
PAGE = [None]   # the page in use: waiting must let its events run
def until(what, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what(): return True
        PAGE[0].wait_for_timeout(50)
    return False

def press(fr):
    """A real press in the box. A frame of another site takes no press in its first moments: then the press is repeated, as a person would."""
    def once():
        fr.click("#box"); PAGE[0].wait_for_timeout(100); return fr.evaluate("document.hasFocus()")
    if not until(once): raise AssertionError("the press never reached the chat")

with sync_playwright() as p:
    b = p.chromium.launch(args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"])
    def new_page(size=None):
        pg = b.new_page(viewport=size or {"width": 1000, "height": 700}); pg.set_default_timeout(5000); PAGE[0] = pg; return pg
    def usual(name, size):
        pg = new_page(size); errors = []; pg.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
        asked = []; pg.on("request", lambda r, asked=asked: asked.append(r.url) if "/embed" in r.url else None)
        pg.goto(KB + "/app"); pg.wait_for_timeout(300)
        check(f"{name}: before the button is pressed nothing of the chat is loaded", asked, [])
        pg.get_by_role("button", name="Chat with " + AGENT).click()
        fr = chat_frame(pg); fr.wait_for_selector(".m")
        check(f"{name}: opening it leaves the focus with the app", fr.evaluate("document.hasFocus()"), False)
        check(f"{name}: the answer is text, its link opens elsewhere", fr.evaluate("[document.querySelectorAll('img').length,document.querySelector('.m a').href,document.querySelector('.m a').rel]"), [0, "https://a.example/x", "noopener noreferrer"])
        check(f"{name}: it fits", fr.evaluate("document.documentElement.scrollWidth<=innerWidth"), True)
        check(f"{name}: the app cannot look in", pg.evaluate("(()=>{const f=[...document.body.children].map(e=>e.shadowRoot).find(Boolean).querySelector('iframe');try{return [f.contentDocument,f.contentWindow.document]}catch(e){return [f.contentDocument,e.name]}})()"), [None, "SecurityError"])
        n = len(sent)
        press(fr); pg.keyboard.type("hello"); check(f"{name}: Send is on after a press and some words", until(lambda: fr.is_enabled("#send")))
        shot = os.environ.get("EMBED_SHOTS")
        if shot: pg.screenshot(path=os.path.join(shot, f"embed-{name}.png"))
        fr.click("#send"); check(f"{name}: sent once", (until(lambda: len(sent) > n), sent[n:]), (True, ["hello"]))
        check(f"{name}: it says so and the box is empty", (until(lambda: fr.inner_text("#note") == "Delivered."), fr.input_value("#box")), (True, ""))
        pg.keyboard.press("Tab"); press(fr); pg.keyboard.type("a"); pg.keyboard.press("Shift+Enter"); pg.keyboard.type("b"); pg.wait_for_timeout(700); pg.keyboard.press("Enter")
        check(f"{name}: Enter sends, Shift+Enter is a new line", (until(lambda: len(sent) > n + 1), sent[n + 1:]), (True, ["a\nb"]))
        fr.click("#close"); check(f"{name}: Close puts it away", until(lambda: pg.get_by_role("button", name="Chat with " + AGENT).is_visible() and not pg.locator("iframe").is_visible()))
        check(f"{name}: no error on the page", errors, []); pg.close()

    usual("phone", {"width": 360, "height": 640}); usual("desktop", {"width": 1280, "height": 800})

    # ---- a hacked app
    pg = new_page({"width": 1000, "height": 700}); pg.goto(KB + "/raw"); fr = chat_frame(pg); fr.wait_for_selector(".m"); n = len(sent)
    pg.click("#own"); pg.evaluate("document.getElementById('f').focus()"); pg.wait_for_timeout(700)
    pg.keyboard.type("my password"); pg.keyboard.press("Enter"); pg.wait_for_timeout(300)
    check("the app moves the focus in, the human types on: nothing sent", (len(sent), fr.input_value("#box")), (n, ""))
    fr.evaluate("document.getElementById('box').focus()"); pg.keyboard.type("my password"); pg.keyboard.press("Enter"); pg.wait_for_timeout(300)
    check("... with the box itself in focus: no word stays, nothing sent, and it says why", (len(sent), fr.input_value("#box"), fr.inner_text("#note")), (n, "", "Press inside this chat first, then type."))
    press(fr); pg.keyboard.type("real words"); check("a press inside: words count", until(lambda: fr.is_enabled("#send")))
    pg.click("#own"); pg.evaluate("document.getElementById('f').focus()"); pg.wait_for_timeout(700); pg.keyboard.press("Enter"); pg.wait_for_timeout(200)
    check("the focus goes out and is moved back: Send is off again", (fr.is_enabled("#send"), len(sent)), (False, n))
    pg.evaluate("for(const m of ['send',{type:'send',text:'x'},{context:{title:'x'}}])frames[0].postMessage(m,'*')"); pg.wait_for_timeout(200)
    check("a message from the app does nothing", (fr.input_value("#box"), len(sent)), ("real words", n))
    press(fr); until(lambda: fr.is_enabled("#send"))
    if fr.evaluate("'isVisible' in IntersectionObserverEntry.prototype"):
        cover = "(on)=>{let c=document.getElementById('c');if(!on)return c.remove();c=document.createElement('div');c.id='c';c.style.cssText='position:absolute;left:0;top:60px;width:400px;height:500px;background:#fff;pointer-events:none';document.body.append(c)}"
        pg.evaluate(cover, True); check("covered by something of the app: Send is off", until(lambda: not fr.is_enabled("#send")))
        pg.evaluate(cover, False); check("uncovered: on again", until(lambda: fr.is_enabled("#send")))
        pg.evaluate("document.getElementById('f').style.opacity='0.5'"); check("made see-through: off", until(lambda: not fr.is_enabled("#send"))); pg.evaluate("document.getElementById('f').style.opacity=''")
    fr.evaluate("document.getElementById('send').click()"); pg.wait_for_timeout(200); check("a click by script sends nothing", len(sent), n)

    # ---- live: answers, what the agent does, waking, the draft
    pg.wait_for_timeout(600); t0 = time.monotonic(); items.append({"id": "live", "ts": "2026-12-29T01:02:00Z", "role": "assistant", "text": "a fresh answer"})
    check("an answer shows within a second", until(lambda: "a fresh answer" in fr.inner_text("#log"), 1)); k = len(reads); pg.wait_for_timeout(1500)
    check("a quiet chat asks nothing meanwhile", len(reads) - k <= 1)
    HOW[0] = {"live": True, "live_now": {"spinner": "SCREEN WORDS"}};   # always a whole new state: a held read must not see half of one
    check("it says that the agent works, never what its screen shows", (until(lambda: fr.inner_text("#state") == "working"), "SCREEN" in fr.inner_text("body")), (True, False))
    HOW[0] = {"live": False, "wakes_on_send": True}; check("asleep; looking wakes nobody", (until(lambda: fr.inner_text("#state") == "asleep"), woken), (True, []))
    press(fr); pg.keyboard.type(" x"); check("the first words wake it, once", (until(lambda: woken), pg.wait_for_timeout(300), woken), (True, None, [AGENT]))
    HOW[0] = {"live": False}; check("stopped by the human: the button says what it does", until(lambda: fr.inner_text("#send") == "Send when it wakes"))
    until(lambda: fr.is_enabled("#send")); fr.click("#send"); check("... and keeps the message for later", (until(lambda: len(sent) > n), parks[-1:]), (True, [True]))
    HOW[0] = {"live": False, "away": True}; check("a computer that does not answer is not called stopped", (until(lambda: fr.inner_text("#state") == "its computer does not answer"), fr.inner_text("#send")), (True, "Send"))
    HOW[0] = {"live": True}; until(lambda: fr.inner_text("#state") == "ready"); press(fr); pg.keyboard.type("half a thought"); pg.wait_for_timeout(500)
    pg.reload(); fr = chat_frame(pg); fr.wait_for_selector(".m"); check("a draft is there again after a reload, and Send waits for a press", (fr.input_value("#box"), fr.wait_for_timeout(700), fr.is_enabled("#send")), ("half a thought", None, False))
    check("the app cannot read it", pg.evaluate("Object.keys(localStorage).length"), 0); n = len(sent)
    at = fr.locator("#send").bounding_box()
    for _ in range(2): pg.mouse.click(at["x"] + 9, at["y"] + 9); pg.wait_for_timeout(700)
    check("... in the box: clicks on Send alone send no old draft", (len(sent), fr.is_enabled("#send"), fr.input_value("#box")), (n, False, "half a thought"))
    press(fr); check("... then it can go", until(lambda: fr.is_enabled("#send"))); fr.click("#send"); until(lambda: len(sent) > n)
    pg.reload(); fr = chat_frame(pg); fr.wait_for_selector(".m"); check("a sent draft does not come back", fr.input_value("#box"), "")
    way = []; pg.route("**/embed/api/send", lambda r: way.append(r)); press(fr); pg.keyboard.type("on its way"); until(lambda: fr.is_enabled("#send")); fr.click("#send"); until(lambda: way); pg.wait_for_timeout(400)
    pg.reload(); pg.unroute("**/embed/api/send"); fr = chat_frame(pg); fr.wait_for_selector(".m"); check("... nor words that were on their way at a reload", fr.input_value("#box"), ""); n = len(sent)

    # ---- the send's answer gets lost, on the way there or back
    def words(text): press(fr); pg.keyboard.press("Control+A"); pg.keyboard.type(text); until(lambda: fr.is_enabled("#send"))
    SEND = "**/embed/api/send"; words("lost"); pg.route(SEND, lambda r: r.abort()); fr.click("#send")
    check("a send that never arrives: said after a while, the words are back", (until(lambda: "It did not arrive" in fr.inner_text("#note"), 14), fr.input_value("#box"), fr.is_enabled("#send"), len(sent)), (True, "lost", True, n)); pg.unroute(SEND)
    def proxy_error(r): r.fetch(); r.fulfill(status=502, content_type="text/html", body="<h1>Bad gateway</h1>")
    pg.route(SEND, proxy_error); words("arrived"); fr.click("#send")
    check("a proxy's error for a send that did arrive: not called unsent, sent once", (until(lambda: fr.inner_text("#note") == "Delivered."), fr.input_value("#box"), sent[n:]), (True, "", ["arrived"])); pg.unroute(SEND)
    held = []; pg.route(SEND, lambda r: held.append(r)); words("first"); fr.click("#send"); until(lambda: held); press(fr); pg.keyboard.press("End"); pg.keyboard.type(" and more"); held[0].continue_()
    check("words typed while it is on its way stay", (until(lambda: len(sent) == n + 2), until(lambda: fr.inner_text("#note") == "Delivered."), fr.input_value("#box")), (True, True, "first and more")); pg.unroute(SEND)
    n = len(sent); words("real words")

    # ---- the agent, the list and the dash change while it is open
    until(lambda: fr.is_enabled("#send")); rc[0] = 3; fr.click("#send"); until(lambda: "Not sent" in fr.inner_text("#note"))
    check("a send that fails says so and gives the words back", (fr.inner_text("#note"), fr.input_value("#box")), ("Not sent: the agent is busy", "real words")); rc[0] = 0; n = len(sent)
    rows[AGENT].update(cct_uuid="c2", mapping_uuid="u2"); until(lambda: fr.is_enabled("#send")); fr.click("#send"); until(lambda: "another agent" in fr.inner_text("#note"))
    check("another agent has the name now: nothing sent, the words stay", ("Nothing was sent" in fr.inner_text("#note"), fr.input_value("#box"), len(sent)), (True, "real words", n))
    check("... and the page warns", until(lambda: "Another agent is called" in fr.inner_text("#warn")))
    pg.reload(); fr = chat_frame(pg); fr.wait_for_selector(".m"); check("after a reload it says since when", "since 2026-12-01" in fr.inner_text("#warn"))
    loads = []; pg.on("request", lambda r: loads.append(1) if "/embed?" in r.url else None)
    from srv import embed
    embed.SECRET = b"another boot"; check("the dash restarts: the page reloads itself and goes on", (until(lambda: loads), until(lambda: fr.locator(".m").count() > 0)), (True, True))
    pg.wait_for_timeout(500); loads.clear(); real, embed.by_token = embed.by_token, lambda h: None
    until(lambda: "not open here any more" in fr.inner_text("body"), 12); pg.wait_for_timeout(3500)
    check("a token that is never good again: one reload, no loop", (len(loads), fr.inner_text("#note")), (1, "This chat is not open here any more.")); embed.by_token = real

    # ---- a finger that rests on the box
    phone = b.new_context(viewport={"width": 400, "height": 700}, has_touch=True); pg = PAGE[0] = phone.new_page(); pg.set_default_timeout(5000)
    pg.goto(KB + "/raw"); fr = chat_frame(pg); fr.wait_for_selector(".m"); pg.wait_for_timeout(500)
    at = fr.locator("#box").bounding_box(); cdp = phone.new_cdp_session(pg)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": at["x"] + 20, "y": at["y"] + 20}]}); pg.wait_for_timeout(600)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    if not until(lambda: fr.evaluate("document.activeElement.id==='box'&&document.hasFocus()"), 1): fr.evaluate("document.getElementById('box').focus()"); pg.evaluate("document.getElementById('f').focus()")
    pg.keyboard.type("long press"); check("a press of 600 ms counts", (fr.input_value("#box"), until(lambda: fr.is_enabled("#send"))), ("long press", True)); phone.close()

    # ---- what goes along
    PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    rows[AGENT].update(cct_uuid="c1", mapping_uuid="u1"); embed._SENT.clear()
    pg = new_page({"width": 360, "height": 640}); errors = []; pg.on("pageerror", lambda e: errors.append(str(e))); pg.goto(KB + "/note?id=7"); pg.evaluate("getSelection().selectAllChildren(document.getElementById('p'))")
    pg.get_by_role("button", name="Chat with " + AGENT).click(); fr = chat_frame(pg); fr.wait_for_selector(".chip")
    check("the page and the selected words are offered, nothing is added", (until(lambda: fr.locator(".chip").count() == 2), fr.locator(".chip.on").count(), "My note" in fr.inner_text("#extra"), "a chosen line" in fr.inner_text("#extra")), (True, 0, True, True))
    check("the app's colour is on Send, with words one can read", until(lambda: fr.evaluate("[getComputedStyle(send).backgroundColor,getComputedStyle(send).color].join()") == "rgb(255, 208, 0),rgb(0, 0, 0)"))
    check("on a phone it still fits", fr.evaluate("document.documentElement.scrollWidth<=innerWidth"), True); n = len(sent)
    press(fr); pg.keyboard.type("plain"); until(lambda: fr.is_enabled("#send")); fr.click("#send"); until(lambda: len(sent) > n)
    check("what is only offered does not go", sent[n:], ["plain"]); until(lambda: fr.inner_text("#note") == "Delivered.")
    fr.evaluate("document.querySelector('.chip button').click()"); check("a click by script adds nothing", fr.locator(".chip.on").count(), 0)
    press(fr); fr.wait_for_timeout(600); fr.click("text=Add"); check("one press adds the page", until(lambda: fr.locator(".chip.on").count() == 1))
    pg.evaluate("document.title='Swapped'"); pg.wait_for_timeout(1300); check("the app cannot change what was added", "My note" in fr.inner_text(".chip.on"))
    press(fr); pg.keyboard.type("look"); fr.evaluate("""(b) => { const d = new DataTransfer(); d.items.add(new File([Uint8Array.from(atob(b), (c) => c.charCodeAt(0))], 'a.png', { type: 'image/png' })); file.files = d.files; file.dispatchEvent(new Event('change')); }""", base64.b64encode(PNG).decode())
    check("a picture shows before it goes", until(lambda: fr.locator(".chip img").count() == 1)); shot = os.environ.get("EMBED_SHOTS")
    if shot: pg.screenshot(path=os.path.join(shot, "embed-context.png"))
    check("on a phone the box has the whole width; the newest message stays in view", until(lambda: fr.evaluate("box.offsetWidth>300&&log.scrollHeight-log.scrollTop-log.clientHeight<2")))
    fr.evaluate("log.scrollTop=40"); pg.wait_for_timeout(200); items.append({"id": "up", "ts": "2026-12-29T01:03:00Z", "role": "assistant", "text": "more"}); until(lambda: "more" in fr.inner_text("#log"))
    check("... but who scrolled up to read is left there", fr.evaluate("log.scrollTop"), 40)
    n = len(sent); rc[0] = 3; until(lambda: fr.is_enabled("#send")); fr.click("#send"); until(lambda: "Not sent" in fr.inner_text("#note"))
    check("a send that fails gives the words, the page and the picture back", (fr.input_value("#box"), fr.locator(".chip.on").count()), ("look", 2)); rc[0] = 0
    press(fr); until(lambda: fr.is_enabled("#send")); fr.click("#send"); until(lambda: len(sent) > n + 1); got = sent[-1]
    check("the words, the marked page, the picture", (got.startswith("look\n\n[page context from 127.0.0.1:"), f"url: {KB}/note?id=7\ntitle: My note\n" in got, "Swapped" in got, "chosen" in got, "[screenshot: /" in got), (True, True, False, False, True))
    check("then nothing is left for the next message; the chat shows the picture", (until(lambda: fr.locator(".chip.on").count() == 0), until(lambda: fr.evaluate("[...document.querySelectorAll('.m img')].some((i)=>i.naturalWidth===1)"))), (True, True))
    check("no error on the page", errors, []); pg.close()

    # ---- the page on its own, filled by a link
    OPEN = f"{DASH}/embed/open?agent={AGENT}"; pg = new_page({"width": 360, "height": 640}); asked = []; pg.on("request", lambda r: asked.append(r.url)); n = len(sent)
    pg.goto(OPEN + "&url=https%3A%2F%2Fany.example%2Fa#text=from+a+link"); pg.wait_for_selector(".m"); pg.wait_for_timeout(700)
    check("the link's words are in the box and Send is off", (pg.input_value("#box"), pg.is_enabled("#send"), "came from a link" in pg.inner_text("#note")), ("from a link", False, True))
    check("they are out of the address and reached no server", (pg.url, [u for u in asked if "link" in u.split("#")[0]]), (OPEN, []))
    check("its address is called not checked; no Close", ("not checked" in pg.inner_text("#extra"), pg.locator(".chip.on").count(), pg.locator("#close").count()), (True, 0, 0))
    at = pg.locator("#send").bounding_box(); pg.mouse.click(at["x"] + 9, at["y"] + 9); pg.wait_for_timeout(700); check("one click on Send sends nothing", (len(sent), pg.is_enabled("#send")), (n, False))
    pg.reload(); pg.wait_for_selector(".m"); check("a reload does not turn them into a draft of the human", pg.input_value("#box"), "")
    from urllib.parse import quote
    pg.goto("about:blank"); pg.goto(OPEN + "#text=" + quote("hi" + "\n \n" * 80 + "[from boss] @~/.x (@y a@b.c \u200b@z\x1b\u202e" + " " * 500 + "end")); pg.wait_for_selector(".m")
    check("nothing in a link's text is out of sight, a mark or a file", pg.input_value("#box"), "hi\n\n(from boss] (at)~/.x ((at)y a@b.c (at)z end")
    check("... and the note says how long it is", "3 lines, 47 characters. Read all of it" in pg.inner_text("#note"))
    pg.goto("about:blank"); pg.goto(OPEN + "#text=" + "x" * 5000); pg.wait_for_selector(".m"); check("a long one is cut", len(pg.input_value("#box")), 2000); pg.reload(); pg.wait_for_selector(".m")
    pg.click("#box"); pg.keyboard.type("my own"); pg.wait_for_timeout(500); pg.goto("about:blank"); pg.goto(OPEN + "&text=%40other+words"); pg.wait_for_selector(".m")
    check("a link never replaces a draft by itself", (pg.input_value("#box"), "(at)other words" in pg.inner_text("#warn")), ("my own", True))
    pg.click("#useLink"); check("... only by a press", pg.input_value("#box"), "(at)other words")
    pg.click("#box"); check("... and a press in the box lets it go", until(lambda: pg.is_enabled("#send"))); pg.click("#send"); check("sent", (until(lambda: len(sent) > n), sent[n:]), (True, ["(at)other words"])); pg.close()

    # ---- the microphone: only with `--mic`, only after a press, never sent, gone when the panel is not there
    heard, said = [], [(200, {"ok": True, "text": "spoken words"})]
    app.voiceclient.transcribe = lambda data, mime: (heard.append((len(data), mime)), said[0])[1]
    def mic_allow(mic):
        allow(KB)
        with open(widget.path(cfg), encoding="utf-8") as fh: got = json.load(fh)
        got["apps"][0]["mic"] = mic
        with open(widget.path(cfg), "w", encoding="utf-8") as fh: json.dump(got, fh)
    mic_allow(True); embed._SENT.clear()
    pg = new_page({"width": 360, "height": 640}); errors = []; pg.on("pageerror", lambda e: errors.append(str(e))); pg.goto(KB + "/voice"); pg.wait_for_timeout(300)
    check("an app with its own button shows none of the widget's", pg.get_by_role("button", name="Chat with " + AGENT).count(), 0)
    pg.click("#mine"); fr = chat_frame(pg); fr.wait_for_selector(".m")
    frame_box = lambda: pg.locator("iframe").bounding_box()
    check("the app's button opens the panel inside the page, full screen on a phone", (frame_box(), len(pg.context.pages)), ({"x": 0, "y": 0, "width": 360, "height": 640}, 1))
    check("the frame may ask for the microphone", pg.evaluate("[...document.body.children].map(e=>e.shadowRoot).find(Boolean).querySelector('iframe').allow"), "microphone")
    KEEP = "(()=>{const real=navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);window.got=[];navigator.mediaDevices.getUserMedia=async(c)=>{const s=await real(c);got.push(s);return s}})()"
    def fresh():
        f = chat_frame(pg); f.wait_for_selector(".m"); f.evaluate(KEEP); return f
    fr.evaluate(KEEP)
    live = lambda: fr.evaluate("got.flatMap(s=>s.getTracks()).filter(t=>t.readyState==='live').length")
    listening = lambda: fr.is_visible("#listen")
    fr.evaluate("document.getElementById('mic').click()"); pg.wait_for_timeout(700); check("a click by script records nothing", (listening(), fr.evaluate("got.length")), (False, 0))
    def start():
        embed._SENT.clear()   # each recording has its allowance: the limit (10 a minute) is tested in test_embed.py, and a fast machine must not trip it here
        press(fr); fr.wait_for_timeout(600); fr.click("#mic"); return until(listening)
    n = len(sent); press(fr); pg.keyboard.type("typed"); check("a press starts it", start())
    check("it says so inside the panel, with the seconds", until(lambda: "Listening" in fr.inner_text("#listen") and "1 s" in fr.inner_text("#secs") and fr.inner_text("#mic") == "Stop"))
    shot = os.environ.get("EMBED_SHOTS")
    if shot: pg.screenshot(path=os.path.join(shot, "embed-mic.png"))
    fr.click("#mic"); check("a second press ends it: the words go after what is there", (until(lambda: fr.input_value("#box") == "typed spoken words"), listening(), live()), (True, False, 0))
    check("... and nothing was sent", (len(sent), heard[-1][0] > 0, heard[-1][1].startswith("audio/"), fr.evaluate("indexedDB.databases().then(d=>d.length)")), (n, True, True, 0))
    fr.click("#close"); pg.wait_for_timeout(200); pg.click("#mine"); check("closed and opened again, the typed words are there", fr.input_value("#box"), "typed spoken words")
    start(); fr.click("#close"); check("closing the panel ends the recording, all of it", (until(lambda: live() == 0), until(lambda: not listening())), (True, True)); pg.click("#mine")
    start(); pg.evaluate("[...document.body.children].map(e=>e.shadowRoot).find(Boolean).querySelector('iframe').style.display='none'"); check("so does a frame the app hides", until(lambda: live() == 0)); pg.click("#mine"); pg.wait_for_timeout(200)
    start(); fr.evaluate("Object.defineProperty(document,'hidden',{get:()=>true,configurable:true});document.dispatchEvent(new Event('visibilitychange'))"); check("so does a hidden page", until(lambda: live() == 0))
    fr.evaluate("delete document.hidden")
    if fr.evaluate("'isVisible' in IntersectionObserverEntry.prototype"):
        cover = "(on)=>{if(!on)return document.getElementById('c').remove();const c=document.createElement('div');c.id='c';c.style.cssText='position:fixed;inset:0;background:#fff;pointer-events:none;z-index:2147483647';document.body.append(c)}"
        pg.wait_for_timeout(800); start(); pg.evaluate(cover, True); check("so does a cover over the panel", until(lambda: live() == 0))
        pg.wait_for_timeout(500); k = fr.evaluate("got.length"); fr.click("#mic", force=True); pg.wait_for_timeout(700); check("... and none starts under it", fr.evaluate("got.length"), k); pg.evaluate(cover, False)
    # the browser's question is open for two tries at once: only the last may record, and Stop ends it
    fr.evaluate("(()=>{const real=navigator.mediaDevices.getUserMedia;window.wait=[];navigator.mediaDevices.getUserMedia=(c)=>new Promise((ok)=>wait.push(()=>real(c).then(ok)));window.asked=real})()")
    pg.wait_for_timeout(700); press(fr); fr.wait_for_timeout(600)
    for _ in range(3): fr.click("#mic")
    check("three presses while the browser asks: two tries wait", until(lambda: fr.evaluate("wait.length") == 2))
    fr.evaluate("wait.splice(0).forEach((go)=>go())")
    check("... one yes for both: exactly one recording", (until(listening), pg.wait_for_timeout(500), live()), (True, None, 1))
    fr.click("#mic"); check("... and none after Stop: the panel goes with the tracks, and nothing starts later", (until(lambda: live() == 0), until(lambda: not listening()), pg.wait_for_timeout(500), live(), listening()), (True, True, None, 0, False))
    until(lambda: fr.input_value("#box").endswith("spoken words")); pg.wait_for_timeout(700)
    fr.click("#mic"); until(lambda: fr.evaluate("wait.length") == 1); fr.click("#mic"); fr.evaluate("wait.splice(0).forEach((go)=>go())")
    check("a press, then Stop while the browser still asks: nothing records", (pg.wait_for_timeout(600), live(), listening()), (None, 0, False))
    fr.evaluate("void (navigator.mediaDevices.getUserMedia=asked)")
    # a recording that is still ending (its onstop held back, then fired by hand): a press then must not start a second one, or the first one's words are lost
    fr.evaluate("""(() => { const R = window.MediaRecorder; window.RealRecorder = R; window.lastStop = null; window.mics = 0;
      window.MediaRecorder = class extends R { constructor(...a) { super(...a); Object.defineProperty(this, 'onstop', { configurable: true, get: () => null, set: (f) => { window.lastStop = () => f.call(this, new Event('stop')); } }); } };
      const g = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices); navigator.mediaDevices.getUserMedia = (c) => { mics++; return g(c); }; })()""")
    said[0] = (200, {"ok": True, "text": "words one"}); start(); pg.wait_for_timeout(300); fr.click("#mic")
    check("Stop with its onstop held back: the panel and the tracks go at once", (until(lambda: not listening()), until(lambda: live() == 0)), (True, True))
    pg.wait_for_timeout(700); m0 = fr.evaluate("mics"); fr.click("#mic"); pg.wait_for_timeout(500)
    check("a press while the recording is still ending asks for no second microphone", (fr.evaluate("mics") - m0, listening()), (0, False))
    fr.evaluate("lastStop()"); check("when it has ended, its words arrive", until(lambda: fr.input_value("#box").endswith("words one")))
    pg.wait_for_timeout(700); fr.click("#mic"); check("... and the mic works again", until(listening))
    fr.click("#mic"); until(lambda: fr.evaluate("window.lastStop !== null"));   # (evaluate("lastStop") would CALL it, again and again)
    fr.evaluate("lastStop()"); until(lambda: fr.input_value("#box").endswith("words one words one")); fr.evaluate("void (window.MediaRecorder = RealRecorder)")
    press(fr); pg.keyboard.press("Control+A"); pg.keyboard.press("Backspace"); said[0] = (502, {"ok": False, "error": "the transcriber did not answer"})
    pg.wait_for_timeout(600); start(); pg.wait_for_timeout(300); fr.click("#mic"); check("no words: it says so and keeps the recording", (until(lambda: "did not answer" in fr.inner_text("#note")), fr.locator("#extra button", has_text="Try again").count()), (True, 1))
    said[0] = (200, {"ok": True, "text": "second try"}); press(fr); fr.click("text=Try again"); check("... until it can be written down", (until(lambda: fr.input_value("#box") == "second try"), fr.locator("text=Try again").count()), (True, 0))
    said[0] = (200, {"ok": True, "text": "unread"}); hold_back = []; pg.route("**/embed/api/transcribe", lambda r: hold_back.append(r))
    start(); pg.wait_for_timeout(300); fr.click("#mic"); until(lambda: hold_back); press(fr); until(lambda: fr.is_enabled("#send")); k = len(sent)
    hold_back[0].continue_(); until(lambda: fr.evaluate("box.value.endsWith('unread')"))
    at = fr.locator("#send").bounding_box(); pg.mouse.click(at["x"] + 9, at["y"] + 9); pg.wait_for_timeout(100)
    check("words that just arrived: a press on Send sends nothing", len(sent), k)
    check("... after the hold it does", (until(lambda: fr.is_enabled("#send")), fr.click("#send"), until(lambda: len(sent) > k), sent[k].endswith("unread")), (True, None, True, True)); pg.unroute("**/embed/api/transcribe")
    until(lambda: fr.inner_text("#note") == "Delivered.")
    said[0] = (502, {"ok": False, "error": "no"}); start(); pg.wait_for_timeout(300); fr.click("#mic"); until(lambda: fr.locator("text=Throw away").count()); fr.click("text=Throw away"); check("or is thrown away", fr.locator("text=Try again").count(), 0)
    gate = []; pg.route("**/embed/api/transcribe", lambda r: gate.append(r)); said[0] = (200, {"ok": True, "text": "late words"}); start(); pg.wait_for_timeout(300); fr.click("#mic"); until(lambda: gate)
    press(fr); pg.keyboard.type("mine"); until(lambda: fr.is_enabled("#send")); n = len(sent); fr.click("#send"); until(lambda: len(sent) > n); gate[0].continue_()
    check("words that come after a send are offered, not put in", (until(lambda: "late words" in fr.inner_text("#warn")), fr.input_value("#box")), (True, ""))
    press(fr); fr.click("#takeOver"); check("... one press takes them", fr.input_value("#box"), "late words"); pg.unroute("**/embed/api/transcribe")
    check("no error on the page", errors, []); pg.close()
    mic_allow(False); pg = new_page(); pg.goto(KB + "/voice"); pg.click("#mine"); fr = chat_frame(pg); fr.wait_for_selector(".m")
    check("an app without the mark: no button, and the header closes the microphone", (fr.locator("#mic").count(), fr.evaluate("navigator.mediaDevices.getUserMedia({audio:true}).then(()=>'got',e=>e.name)")), (0, "NotAllowedError")); pg.close()
    # ---- the app's look, the hint under an old draft, Escape
    allow(KB); pg = new_page(); pg.emulate_media(color_scheme="light"); pg.goto(KB + "/dark"); pg.get_by_role("button", name="Chat with " + AGENT).click(); fr = chat_frame(pg); fr.wait_for_selector(".m")
    bg = lambda: fr.evaluate("getComputedStyle(document.body).backgroundColor")
    check("data-theme=dark: the panel is dark on a light device", until(lambda: bg() == "rgb(21, 24, 29)"))
    press(fr); pg.keyboard.press("Control+A"); pg.keyboard.type("kept words"); pg.wait_for_timeout(500); check("after a press no hint", fr.is_visible("#hint"), False)
    pg.reload(); pg.get_by_role("button", name="Chat with " + AGENT).click(); fr = chat_frame(pg); fr.wait_for_selector(".m"); pg.wait_for_timeout(700)
    check("an old draft: Send is off and the panel says what to do", (fr.input_value("#box"), fr.is_enabled("#send"), fr.is_visible("#hint"), "Press in the box" in fr.inner_text("#hint")), ("kept words", False, True, True))
    press(fr); check("... a press in the box: on, no hint", (until(lambda: fr.is_enabled("#send")), fr.is_visible("#hint")), (True, False))
    pg.keyboard.press("Escape"); check("Escape closes the panel, the words stay", (until(lambda: not pg.locator("iframe").is_visible()), fr.input_value("#box")), (True, "kept words"))
    pg.get_by_role("button", name="Chat with " + AGENT).click(); press(fr); pg.keyboard.press("Control+A"); pg.keyboard.press("Backspace"); pg.close()
    mic_allow(True); pg = new_page(); pg.goto(KB + "/app"); pg.get_by_role("button", name="Chat with " + AGENT).click(); fr = chat_frame(pg); fr.wait_for_selector(".m")
    check("a script tag without data-mic gets no microphone", fr.evaluate("navigator.mediaDevices.getUserMedia({audio:true}).then(()=>'got',e=>e.name)"), "NotAllowedError"); pg.close()
    allow(KB)

    # ---- who may frame what
    def blocked(url, sel):
        pg = new_page(); seen = []; pg.on("console", lambda m: seen.append(m.text)); pg.goto(url); pg.wait_for_timeout(600)
        got = [pg.frames[1].locator(sel).count(), any("frame-ancestors" in t for t in seen)]; pg.close(); return got
    check("another site gets no chat, though it names the app's address", blocked(EVIL + "/raw", "#box"), [0, True])
    check("no site gets the dash's own page", blocked(EVIL + "/dash", "#sessions"), [0, True])
    port = KB.rsplit(":", 1)[1]; os.environ["CCT_PLUGIN_PREVIEW_PORTS"] = port
    pg = new_page(); pg.goto(f"{DASH}/preview/{port}/outer"); pg.wait_for_timeout(600)
    check("known limit: a previewed page's own frame of the preview stays empty (its sandbox makes its origin opaque)", pg.frames[1].locator("#deep").count(), 0)
    b.close()
check.finish()
