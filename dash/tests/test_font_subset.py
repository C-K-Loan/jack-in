#!/usr/bin/env python3
"""First-load weight: the page loaded BOTH full JetBrains Mono files (92 + 95 KB) at once. Now two Latin subsets (fonts/JetBrainsMono-{Regular,Bold}-latin.woff2, ~45 KB each) are declared after the full
files with a unicode-range, so: a fresh load downloads the subsets only; every character the dash itself draws (box drawing, arrows, the keyboard glyphs, check marks ...) is IN the subset (measured: it
renders at the monospace advance, i.e. NOT a fallback font); a character outside the range (Greek) still pulls the full file, so no glyph is ever lost. The font licence notice stays in fonts/."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, os, sys, threading, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
UI_GLYPHS = "·×ƒ—“”•…‹›←↑→↓↗∞≠⋯⌃⌄⌘⌥⌨─│┃┌┐└┘├┤╭╮╯╰■▴▶▸▾◆●⚠⚡✓✕✗✶❯⟨⟩"   # every non-ASCII character index.html / app.py draw that the font has
fd = os.path.join(HERE, "fonts")
sz = lambda n: os.path.getsize(os.path.join(fd, n))
check("the subsets exist and are much smaller than the full files (< 60 KB each)", (sz("JetBrainsMono-Regular-latin.woff2") < 60000, sz("JetBrainsMono-Bold-latin.woff2") < 60000, sz("JetBrainsMono-Regular.woff2") > 80000), (True, True, True))
check("the licence notice is still shipped with the fonts", os.path.isfile(os.path.join(fd, "OFL.txt")), True)
now = int(time.time())
def mk(n): return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/user", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [mk("abot")]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {"abot": 1}
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1440, "height": 900}); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    fonts = []; pg.on("response", lambda r: fonts.append((r.url.split("/fonts/")[-1], len(r.body()))) if "/fonts/" in r.url and r.url.endswith(".woff2") else None)
    pg.goto(B + "/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    pg.evaluate("document.body.insertAdjacentHTML('beforeend','<div id=fx style=\"font-family:\\'JetBrains Mono\\';position:fixed;left:0;top:0\"><b>Mb</b> <span>M</span></div>')")
    pg.evaluate("Promise.all([document.fonts.load(\"400 20px 'JetBrains Mono'\", 'M'), document.fonts.load(\"700 20px 'JetBrains Mono'\", 'M')])"); pg.wait_for_timeout(500)
    names = sorted({n for n, _ in fonts})
    check("a fresh load downloads the two LATIN subsets and no full font", names, ["JetBrainsMono-Bold-latin.woff2", "JetBrainsMono-Regular-latin.woff2"])
    check(f"font bytes on first load < 100 KB (was 187 KB): {sum(b for _, b in fonts)}", sum(b for _, b in fonts) < 100000, True)
    w = pg.evaluate("""g=>{const c=document.createElement('canvas').getContext('2d');c.font="20px 'JetBrains Mono'";const m=c.measureText('M').width;return [m,[...g].filter(ch=>Math.abs(c.measureText(ch).width-m)>0.01)]}""", UI_GLYPHS)
    check("every glyph the dash draws (box drawing, arrows, keyboard keys, check marks, quotes ...) is in the subset: monospace advance, none falls back", w[1], [])
    n0 = len(fonts)
    pg.evaluate("document.fonts.load(\"400 20px 'JetBrains Mono'\", 'Ω')"); pg.wait_for_timeout(1200)
    check("a character outside the subset (Greek) pulls the FULL regular font, so no glyph is lost", [n for n, _ in fonts[n0:]], ["JetBrainsMono-Regular.woff2"])
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
