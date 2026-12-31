#!/usr/bin/env python3
"""Images in chat: "[screenshot: <path>]" / "[image: ...]" in a message renders as a small thumbnail (lazy, <= 240 px tall desktop, <= 160 phone), the path text stays hidden but copyable, click/tap opens a
lightbox (Esc, click outside, swipe down closes). /api/img serves only plain image names directly inside the uploads dir (realpath checked, magic bytes, no SVG, no listing) and wants the page token.
Chromium desktop + WebKit iPhone. /api/chat is mocked."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
from _port import free_port
import json, os, struct, subprocess, sys, tempfile, time, urllib.error, urllib.request, zlib
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
UP = tempfile.mkdtemp(); os.environ["CCT_DASH_UPLOADS"] = UP
import app
check = _t.checker("oe", extra='repr')
def png(w, h):
    raw = b"".join(b"\x00" + b"\x30\x80\xc0" * w for _ in range(h))
    ch = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b"")
open(f"{UP}/shot-1.png", "wb").write(png(600, 900))
open(f"{UP}/evil.png", "wb").write(b"<svg onload=alert(1)>")        # not an image by its bytes
open(f"{UP}/x.svg", "wb").write(b"<svg/>")
os.makedirs(UP + "/sub"); open(f"{UP}/sub/in.png", "wb").write(png(4, 4))
open(os.path.dirname(UP) + "/outside.png", "wb").write(png(4, 4))
# server side: refusals
ok = app.chat_image("shot-1.png")
check("a stored upload is served with its image MIME", ok and ok[1] == "image/png", ok and ok[1])
for bad_name in ("../outside.png", "/etc/passwd", "sub/in.png", "evil.png", "x.svg", "missing.png", "", "shot-1.png/", "..%2Foutside.png", "shot-1.png\x00.png"):
    check(f"refused: {bad_name!r}", app.chat_image(bad_name) is None)
os.symlink(os.path.dirname(UP) + "/outside.png", f"{UP}/link.png")
check("refused: a symlink pointing out of the uploads dir", app.chat_image("link.png") is None)
check("refused: an unknown host is never ssh'ed", app.chat_image("nofile.png", "evil-host") is None)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright (server checks only)"); sys.exit(1 if check.bad else 0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={**os.environ, "CCT_DASH_UPLOADS": UP})
def chat_route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    items = [{"id": "a1", "role": "user", "text": f"look at this [screenshot: {UP}/shot-1.png] please", "ts": 1},
             {"id": "a2", "role": "assistant", "text": "seen. also [image: /home/x/.cct/dash-uploads/gone-9.png] is missing", "ts": 2}]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": items, "more": False, "capped": False, "limit": 150, "live_now": None}))
def run(pg, label, phone):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=60000)
    html = pg.content(); tok = html.split('const DASH_TOKEN="')[1].split('"')[0]
    def get(path, token=True):
        rq = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", headers={"X-Dash": tok} if token else {})
        try: return urllib.request.urlopen(rq, timeout=10).status
        except urllib.error.HTTPError as e: return e.code
    check(f"{label}: /api/img serves the upload with the token", get("/api/img?f=shot-1.png") == 200)
    check(f"{label}: ... refuses without the token", get("/api/img?f=shot-1.png", False) == 403)
    check(f"{label}: ... refuses a path escape and a listing", (get("/api/img?f=..%2Foutside.png"), get("/api/img?f="), get("/api/img")) == (404, 404, 404))
    pg.evaluate("openFullChat('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlog .m", timeout=30000)
    pg.wait_for_selector(".cw.full .mimg.ok .mimgi", timeout=20000)
    h = pg.evaluate("document.querySelector('.mimgi').getBoundingClientRect().height")
    check(f"{label}: the thumbnail renders, <= {160 if phone else 240} px tall ({h:.0f})", 20 < h <= (160 if phone else 240) + 1, h)
    check(f"{label}: the path text is hidden but still in the DOM (copyable)", pg.evaluate("(()=>{const p=document.querySelector('.mimg.ok .mimgp');const r=p.getBoundingClientRect();return r.width<=1&&p.textContent.includes('[screenshot: ')&&p.textContent.includes('shot-1.png')})()"))
    check(f"{label}: a missing image keeps its plain path text visible", pg.evaluate("(()=>{const e=document.querySelector('.mimg.bad .mimgp');return !!e&&e.getBoundingClientRect().width>10})()"))
    pg.click(".cw.full .mimgi") if not phone else pg.tap(".cw.full .mimgi"); pg.wait_for_selector("#mimgbox img", timeout=5000)
    r = pg.evaluate("(()=>{const r=document.querySelector('#mimgbox img').getBoundingClientRect();return [r.width,r.height,innerWidth,innerHeight]})()")
    check(f"{label}: the lightbox opens, bigger than the thumbnail and inside the screen", r[1] > h + 20 and r[0] <= r[2] and r[1] <= r[3], r)
    pg.keyboard.press("Escape"); pg.wait_for_timeout(200)
    check(f"{label}: Esc closes the lightbox (the chat stays)", pg.locator("#mimgbox").count() == 0 and pg.locator(".cw.full").count() == 1)
    pg.click(".cw.full .mimgi") if not phone else pg.tap(".cw.full .mimgi"); pg.wait_for_selector("#mimgbox", timeout=5000)
    pg.mouse.click(4, 4) if not phone else pg.touchscreen.tap(4, 4); pg.wait_for_timeout(250)
    check(f"{label}: a click outside the image closes it", pg.locator("#mimgbox").count() == 0)
    if phone:
        pg.tap(".cw.full .mimgi"); pg.wait_for_selector("#mimgbox", timeout=5000)
        pg.evaluate("""(()=>{const o=document.getElementById('mimgbox');const mk=(t,y,end)=>{const e=new Event(t,{bubbles:true});e.touches=end?[]:[{clientY:y}];e.changedTouches=[{clientY:y}];return e};o.dispatchEvent(mk('touchstart',200));o.dispatchEvent(mk('touchend',420,true))})()""")
        pg.wait_for_timeout(250)
        check(f"{label}: a swipe down closes it", pg.locator("#mimgbox").count() == 0)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs = []
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1280, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "chromium", False); ctx.close(); b.close()
        b = p.webkit.launch(); ctx = b.new_context(**p.devices["iPhone 15"]); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e))); pg.route("**/api/chat*", chat_route)
        run(pg, "iPhone WebKit", True); ctx.close(); b.close()
    check("no page errors", not errs, errs[:3])
finally:
    srv.terminate()
check.finish()