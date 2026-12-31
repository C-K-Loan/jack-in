#!/usr/bin/env python3
"""The full-screen chat on a big desktop screen (a tall 4K: 2160x3840, and 3840x2160, devicePixelRatio 1 / 1.5 / 2): it reads like a long terminal. The log fills the whole height
(no fixed-height box, no empty band), the composer is pinned at the bottom, no page overflow, lines stop at a readable column (centred, never a 3400 px line), the font grows with the
screen (12 px at <=1800 CSS px, 15 px from 1800, 19 px from 2600), the Recent chats list uses the full height. SHOT_DIR=<dir> saves a screenshot per size. Skips without playwright."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, "tests"))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
from _port import free_port
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:300])
PORT = free_port()
srv = subprocess.Popen([sys.executable, os.path.join(HERE, "fixture.py"), "--port", str(PORT)], cwd=HERE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
now = time.time(); iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
LONG = "This is a long assistant answer that goes on and on to show how wide the lines get on a very large screen. " * 6
items = []
for i in range(60):
    items.append({"id": f"u{i}", "role": "user", "text": f"question {i}", "ts": iso(now - 3000 + i * 40)})
    items.append({"id": f"a{i}", "role": "assistant", "text": f"answer {i}. " + LONG, "ts": iso(now - 2990 + i * 40)})
def route(r):
    name = r.request.url.split("name=")[-1].split("&")[0]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": name, "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": items, "more": False, "capped": False, "limit": 150, "live_now": None, "model": "claude-opus-5-5"}))
JS = """()=>{const q=s=>document.querySelector(s),f=e=>{const b=e.getBoundingClientRect();return[b.x,b.y,b.width,b.height]};
 const x=q('.cw.full .cwlog .m .x');const rg=document.createRange();rg.selectNodeContents(x);
 return {vw:innerWidth,vh:innerHeight,sw:document.documentElement.scrollWidth,sh:document.documentElement.scrollHeight,log:f(q('.cw.full .cwlog')),comp:f(q('.cw.full .cwin')),dock:f(q('#dock .dklist')),
  ta:f(q('.cw.full .cwin textarea')),font:parseFloat(getComputedStyle(x).fontSize),xw:Math.max(...[...document.querySelectorAll('.cw.full .cwlog .m .x')].map(e=>e.getBoundingClientRect().width))}}"""
try:
    with sync_playwright() as p:
        br = p.chromium.launch()
        for nm, w, h in (("tall", 2160, 3840), ("wide", 3840, 2160)):
            for dpr in (1, 1.5, 2):
                cw, ch = int(w / dpr), int(h / dpr)
                ctx = br.new_context(viewport={"width": cw, "height": ch}, device_scale_factor=dpr)
                ctx.route("**/api/chat?*", route); pg = ctx.new_page()
                pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(500)
                pg.evaluate("openFullChat('alpha-manager','')"); pg.wait_for_selector(".cw.full .cwlog .m", timeout=15000); pg.wait_for_timeout(700)
                m = pg.evaluate(JS); tag = f"{nm} {w}x{h} @{dpr}"
                if os.environ.get("SHOT_DIR"): pg.screenshot(path=f"{os.environ['SHOT_DIR']}/{nm}-dpr{dpr}.png")
                check(f"{tag}: no page overflow", m["sw"] <= m["vw"] and m["sh"] <= m["vh"], (m["sw"], m["vw"], m["sh"], m["vh"]))
                check(f"{tag}: the log fills the height down to the composer (no band)", m["log"][1] < 80 + 34 and abs(m["log"][1] + m["log"][3] - m["comp"][1]) <= 2, (m["log"], m["comp"]))
                check(f"{tag}: composer pinned at the bottom", 0 <= m["vh"] - (m["comp"][1] + m["comp"][3]) <= 30, (m["comp"], m["vh"]))
                check(f"{tag}: Recent chats list uses the full height", m["dock"][3] >= m["vh"] - 120, m["dock"])
                if cw >= 1800:
                    check(f"{tag}: lines stop at a readable column (<= 1900 css px) and the log is centred", m["xw"] <= 1900 and m["ta"][2] <= 1900 and m["font"] >= 15, (m["xw"], m["ta"], m["font"]))
                if cw >= 2600:
                    check(f"{tag}: the font grew with the screen (19 px)", m["font"] == 19, m["font"])
                if cw < 1800:
                    check(f"{tag}: below 1800 css px nothing changed (12 px)", m["font"] == 12, m["font"])
                ctx.close()
        br.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
