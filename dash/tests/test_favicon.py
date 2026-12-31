#!/usr/bin/env python3
"""The dashboard icon: an inline neon-green terminal-prompt SVG (no external file, no font) + a 180 px PNG apple-touch-icon in the <head> of EVERY page the dashboard serves (the app and the raw fleet report page);
the tab icon gets a red dot while something needs you. Server part first (no browser), then the browser part."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import os, re, struct, sys, urllib.parse
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
H = app.HTML
check("the placeholders are all filled in the served page", [p for p in ("<!--ICONS-->", "__FAV__", "__FAV_DOT__") if p in H.replace('"__FAV_DOT__"', "").replace('!=="__FAV_DOT__"', "")], [])
m = re.search(r'<link id="fav" rel="icon" type="image/svg\+xml" href="(data:image/svg\+xml,[^"]+)"', H)
svg = urllib.parse.unquote(m.group(1).split(",", 1)[1]) if m else ""
check("a rel=icon inline SVG data: URL (no external file)", bool(m) and svg.startswith("<svg") and "http" not in svg.replace("http://www.w3.org/2000/svg", ""), True)
check("it is neon green on the dashboard's dark background", ("#00ff41" in svg, "#0a0e0b" in svg), (True, True))
m2 = re.search(r'<link rel="apple-touch-icon" sizes="180x180" href="(/pwa/apple-touch-icon\.png)"', H)
png = open(os.path.join(app.PWA_DIR, "apple-touch-icon.png"), "rb").read() if m2 else b""
check("an apple-touch-icon: a 180 x 180 PNG", (png[:8] == b"\x89PNG\r\n\x1a\n", struct.unpack(">II", png[16:24]) if len(png) > 24 else None), (True, (180, 180)))
check("a theme-color for the phone browser chrome", '<meta name="theme-color" content="#0a0e0b">' in H, True)
check("the unread variant of the icon (red dot) ships in the page too", ("#ff3b3b" in urllib.parse.unquote(app.ICON_DOT_URL), "#ff3b3b" in svg), (True, False))
page = app.raw_report_page("alpha", {"a": 1}, "")
check("the raw fleet report page carries the same icon links", app.ICON_LINKS in page, True)
check("no external file or font is referenced by the icon links", not re.search(r'(href|src)="https?:', app.ICON_LINKS), True)
if os.environ.get("DASH_NO_BROWSER") == "1":
    sys.exit(1 if bad else 0)
import http.server, threading, time
from _pageerr import page_errors
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
now = int(time.time())
row = {"name": "benchbot", "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10,
       "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [row]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"benchbot": 1}; app._capture = lambda n: "screen"; app.live_tail = lambda n, e: None
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
errs = []
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1400, "height": 900}); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    href = lambda: pg.evaluate("document.getElementById('fav').getAttribute('href')")
    check("the page's tab icon is the plain prompt (nothing needs you)", "ff3b3b" not in urllib.parse.unquote(href()).lower(), True)
    check("the icon actually decodes in the browser (a real, non-empty image)", pg.evaluate("""()=>new Promise(r=>{const i=new Image();i.onload=()=>r([i.naturalWidth>0,i.naturalHeight>0]);i.onerror=()=>r(false);i.src=document.getElementById('fav').href})"""), [True, True])
    pg.evaluate("()=>{DK.recent=[{name:'qbot',unread:2,ts:Date.now()/1000}];dkRender()}")
    check("something needs you: the tab icon gets the red dot", "ff3b3b" in urllib.parse.unquote(href()).lower(), True)
    pg.evaluate("()=>{DK.recent=[];dkRender()}")
    check("... and loses it again when nothing does", "ff3b3b" not in urllib.parse.unquote(href()).lower(), True)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
