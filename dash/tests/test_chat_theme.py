#!/usr/bin/env python3
"""Chat view in the hacker theme (USER 12-08): flat terminal boxes instead of big rounded grey slabs, a quiet distinct colour for human / agent / agent-relay rows, a theme-green text SELECTION colour, AA contrast.
Desktop (Chromium) and phone (iPhone 15 WebKit). SHOT_DIR=<dir> also writes <label>-chat.png screenshots."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
T = "2026-10-05T01:00:00Z"
ITEMS = [{"id": "u1", "ts": T, "role": "user", "text": "Every week: what should the deep speed suite cover? Keep it short."},
         {"id": "a1", "ts": T, "role": "assistant", "text": "**Every 4 hours:**\n\n1. **Quota:** I check usage.\n2. **Deploy:** then run the metrics guard.\n\n```python\ndef handler(req):\n    return {'ok': True}\n```\n\nSee `dash/app.py` for the rest of the details and a long enough line to wrap around on a phone screen."},
         {"id": "p1", "ts": T, "role": "peer", "who": "cct-dash-cl@host-b", "text": "Tiling 1/4 (tabs + layout tree model) is up as a PR"},
         {"id": "h1", "ts": T, "role": "peer", "who": "user", "human_cli": True, "human_sure": True, "text": "ok, go on"},
         {"id": "a2", "ts": T, "role": "assistant", "text": "Next up are splits and keyboard shortcuts."}]
def chat_route(r):
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": "alpha-dev-1", "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": ITEMS, "more": False, "capped": False, "limit": 150, "live_now": None}))
JS = """()=>{
  const lum=c=>{const [r,g,b]=c.match(/[\\d.]+/g).slice(0,3).map(Number).map(v=>{v/=255;return v<=.03928?v/12.92:Math.pow((v+.055)/1.055,2.4)});return .2126*r+.7152*g+.0722*b};
  const ratio=(a,b)=>{const x=lum(a),y=lum(b);return (Math.max(x,y)+.05)/(Math.min(x,y)+.05)};
  const out={};
  for(const [k,sel] of [["human",".m.user"],["agent",".m.assistant"],["relay",".m.peer:not(.hum)"]]){
    const m=document.querySelector('.cw.full .cwlog '+sel);if(!m){out[k]=null;continue}
    const cs=getComputedStyle(m),x=getComputedStyle(m.querySelector('.x'));
    out[k]={bg:cs.backgroundColor,color:x.color,radius:parseFloat(cs.borderTopLeftRadius),bw:parseFloat(cs.borderTopWidth),pad:parseFloat(cs.paddingTop),shadow:cs.boxShadow,ratio:Math.round(ratio(x.color,cs.backgroundColor)*10)/10}}
  const sel=getComputedStyle(document.querySelector('.cw.full .cwlog .m.assistant .x'),'::selection');
  out.sel={bg:sel.backgroundColor,color:sel.color,ratio:Math.round(ratio(sel.color,sel.backgroundColor)*10)/10};
  const code=document.querySelector('.cw.full .cwlog .m.assistant pre');
  if(code){const s=getComputedStyle(code,'::selection');out.codesel={bg:s.backgroundColor,color:s.color}}
  return out}"""
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        for label, mk in (("desktop", lambda: p.chromium.launch().new_page(viewport={"width": 1300, "height": 800})),
                          ("phone", lambda: (lambda b: b.new_context(**p.devices["iPhone 15"]).new_page())(p.webkit.launch()))):
            pg = mk(); errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.route("**/api/chat?*", chat_route)
            pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof openChat==='function'&&window.__dkReady&&rows.length>0", timeout=20000)
            pg.evaluate("dockOpen('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlog .m.assistant", timeout=15000); pg.wait_for_timeout(500)
            r = pg.evaluate(JS)
            if os.environ.get("SHOT_DIR"):
                pg.screenshot(path=os.path.join(os.environ["SHOT_DIR"], f"{label}-chat.png"))
            for k in ("human", "agent", "relay"):
                v = r.get(k)
                check(f"[{label}] {k}: flat terminal box (radius <= 4 px, 1 px border)", bool(v) and v["radius"] <= 4 and v["bw"] >= 1, v)
                check(f"[{label}] {k}: tight padding (<= 5 px) and text contrast >= 4.5 (AA)", bool(v) and v["pad"] <= 5 and v["ratio"] >= 4.5, v)
                check(f"[{label}] {k}: has an accent bar (inset shadow)", bool(v) and v["shadow"] not in ("none", ""), v)
            bgs = {r[k]["bg"] for k in ("human", "agent", "relay") if r.get(k)}
            check(f"[{label}] human, agent and relay rows are three distinct colours", len(bgs) == 3, bgs)
            check(f"[{label}] no grey slab: the agent box is not the old #232a2c", r["agent"]["bg"] != "rgb(35, 42, 44)", r["agent"])
            s = r["sel"]
            check(f"[{label}] text selection is theme green (not the browser/teal default) with contrast >= 4.5", s["bg"] not in ("rgba(0, 0, 0, 0)", "rgb(21, 80, 101)") and s["ratio"] >= 4.5 and (lambda c: c[1] > c[0] and c[1] >= c[2])(list(map(float, s["bg"].replace("rgba(", "").replace("rgb(", "").rstrip(")").split(",")[:3]))), s)
            if r.get("codesel"):
                check(f"[{label}] ... the same inside a code block", r["codesel"] == {"bg": s["bg"], "color": s["color"]}, (r["codesel"], s))
            check(f"[{label}] no page errors", page_errors(errs) == [], page_errors(errs))
            pg.context.browser.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
