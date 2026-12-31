#!/usr/bin/env python3
"""Every section header of an expanded fleet/org view survives a legacy / sparse / malformed fleet report: never NaN, undefined or [object].
Runs the real page on the deterministic fixture (fixture.py: reports 'delta' = only cooking, 'eps' = sparse lanes/roadmap). Skipped without playwright."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import os, signal, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
try:
    for _ in range(100):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1500, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_selector("tr.row", timeout=30000); time.sleep(1)
        for v in ("fleets", "orgs"):
            pg.click(f"#vmode button[data-v={v}]"); time.sleep(0.5)
            for _ in range(12):   # a click re-renders the table, so expand one collapsed row at a time
                if not pg.evaluate("(()=>{const tr=[...document.querySelectorAll('#fb > tr.fr[data-k]')].find(t=>!(t.nextElementSibling&&t.nextElementSibling.classList.contains('rep')));if(tr)tr.click();return !!tr})()"): break
                time.sleep(0.2)
            if v == "orgs":   # per-fleet sections are collapsed <details>: open them all
                pg.evaluate("document.querySelectorAll('#fb details.ofd').forEach(d=>d.open=true)"); time.sleep(0.5)
            txt = pg.inner_text("#fb")
            check(f"[{v}] no NaN/undefined/[object] anywhere in the expanded view", not any(w in txt for w in ("NaN", "undefined", "[object")), [l for l in txt.splitlines() if "NaN" in l or "undefined" in l][:3])
            heads = pg.eval_on_selector_all("#fb h4", "e=>e.map(x=>x.textContent)")
            check(f"[{v}] section headers are well-formed (name + optional (n))", heads and all(__import__('re').fullmatch(r"[A-Za-z ]+( \(\d+\))?", h) for h in heads), heads[:40])
            if v == "fleets":
                check("[fleets] Active lanes header present with a count for each of the 4 fleets that have a report", sum(h.startswith("Active lanes (") for h in heads) == 4, heads)
        check("no console/page errors", not errs, errs)
        b.close()
finally:
    srv.send_signal(signal.SIGTERM); srv.wait(5)
sys.exit(1 if _check.bad else 0)
