#!/usr/bin/env python3
"""A failed full-chat open must not lock the next one (Fable review D5): when the chat cannot be shown after 80 tries, openFullChat used to throw a ReferenceError (a leftover `b` from the box code) before
`FULLCTX=null`, so every later openFullChat returned at once, and the 'cannot show ... full screen' message never appeared. Chromium desktop; the open is made to fail by stubbing openAgentView."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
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
try:
    with sync_playwright() as p:
        br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1300, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && window.__dkReady", timeout=30000); pg.wait_for_timeout(1000)
        pg.evaluate("""(()=>{window.__oav=openAgentView;window.openAgentView=()=>{};const st=window.setTimeout;window.__st=st;window.setTimeout=(f,t,...a)=>st(f,t===150?0:t,...a)})()""")
        pg.evaluate("openFullChat('alpha-manager','')")
        try: pg.wait_for_function("FULLCTX===null", timeout=8000)
        except Exception: pass
        check("a chat that cannot be shown: the open gives up (FULLCTX cleared)", pg.evaluate("FULLCTX===null"))
        check("... and says so ('cannot show ... full screen')", "cannot show alpha-manager" in pg.evaluate("document.getElementById('kmsg').textContent"))
        check("... with no page error (the old code threw a ReferenceError for `b`)", not errs, errs[:2])
        pg.evaluate("window.openAgentView=window.__oav;window.setTimeout=window.__st")
        pg.evaluate("FULLCTX=FULLCTX")
        pg.evaluate("openFullChat('alpha-manager','')")
        try: pg.wait_for_selector(".cw.full .cwin textarea", timeout=8000)
        except Exception: pass
        check("the NEXT open works (it is not locked)", pg.evaluate("!!document.querySelector('.cw.full')"))
        br.close()
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
