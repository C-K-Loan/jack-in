#!/usr/bin/env python3
"""Composer in the hacker theme (USER 12-08, with #943): the message box and its buttons are flat terminal controls (radius <= 4 px, 1 px border), not a pill (19 px / 18 px) with round (50%) buttons. Phone (iPhone 15
WebKit) and the desktop full-screen chat (Chromium, body.wa). The focus ring stays (accent border). SHOT_DIR=<dir> writes <label>-composer.png."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, re, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
def chat_route(r):
    its = [{"id": f"id{i}", "ts": "2026-10-05T01:00:00Z", "role": "assistant" if i % 2 else "user", "text": f"message {i}"} for i in range(10)]
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": "alpha-dev-1", "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f",
              "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": its, "more": False, "capped": False, "limit": 150, "live_now": None}))
JS = """()=>{const q=s=>document.querySelector('.cw.full '+s),r=e=>e?parseFloat(getComputedStyle(e).borderTopLeftRadius):null,out={};
  const ta=q('.cwin textarea')||q('.cwin .cwta');out.box=r(ta);out.boxBorder=parseFloat(getComputedStyle(ta).borderTopWidth);
  for(const k of ['cwatt','cwmic','cwsend','cwcall','cwcfg']){const b=q('.cwin button.'+k);out[k]=b&&b.offsetParent?r(b):null}
  ta.focus();const f=getComputedStyle(ta);const h=q('.cwhint');out.hint=h?parseFloat(getComputedStyle(h).borderTopLeftRadius):null;out.focus=f.borderTopColor+'|'+f.boxShadow;return out}"""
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
            pg.evaluate("dockOpen('alpha-dev-1')"); pg.wait_for_selector(".cw.full .cwlog .m.assistant", timeout=15000); pg.wait_for_timeout(400)
            r = pg.evaluate(JS)
            if os.environ.get("SHOT_DIR"): pg.screenshot(path=os.path.join(os.environ["SHOT_DIR"], f"{label}-composer.png"))
            check(f"[{label}] the message box is flat: radius <= 4 px, 1 px border", r["box"] <= 4 and r["boxBorder"] >= 1, r)
            btn = {k: v for k, v in r.items() if k in ("cwatt", "cwmic", "cwsend", "cwcall", "cwcfg") and v is not None}
            check(f"[{label}] the visible buttons are flat too (no 50% circles): {sorted(btn)}", bool(btn) and all(v <= 4 for v in btn.values()), btn)
            check(f"[{label}] the hint chip above the box is flat too", r["hint"] is None or r["hint"] <= 4, r["hint"])
            check(f"[{label}] the focus ring stays (accent border + ring)", "0px 0px 0px 1px" in r["focus"] or "0 0 0 1px" in r["focus"], r["focus"])
            check(f"[{label}] no page errors", page_errors(errs) == [], page_errors(errs))
            pg.context.browser.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
