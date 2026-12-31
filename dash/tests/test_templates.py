#!/usr/bin/env python3
"""REPORT TEMPLATES tab: /api/templates is built from the LIVE nudge/kick constants and the item-action wording (so it cannot drift from what is really sent),
the click handler sends exactly that wording, and the tab renders in the browser. Browser arm skipped without playwright."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, subprocess, time, urllib.request, json
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["PATH"] = os.path.join(os.path.dirname(D), "bin") + os.pathsep + os.environ["PATH"]  # this tree's cct writes the "cli" text
sys.path.insert(0, D)
os.environ.setdefault("CCT_DASH_PORT", "8791")
import app
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {extra}")
v = app.templates_view(1_800_000_000)
K = {k["id"]: k["text"] for k in v["kicks"]}
check("activity nudge text is the live NUDGE_TEXT", K["activity"] == app.NUDGE_TEXT)
check("every stale-kick variant equals stale_kick_text for its case", K["stale-none"] == app.stale_kick_text(None, 1_800_000_000) and "NO fleet report" in K["stale-none"]
      and "h old" in K["stale-old"] and "`cooking`" in K["stale-cooking"] and "readable ts" in K["stale-ts"])
check("every stale-kick variant tells the manager to re-verify each NEEDS HUMAN row (#117)", all("re-verify EVERY NEEDS HUMAN row" in K[k] and "resolved outside the dash" in K[k] for k in ("stale-none", "stale-old", "stale-cooking", "stale-ts")))
check("row-action texts come from item_action_text", K["yn"] == app.item_action_text("yn", "<item text>", "<fleet>", "yes") and "MORE CONTEXT" in K["context"] and "<your reply>" in K["reply"])
check("AFK text is the live AFK_TEXT", K["afk"] == app.AFK_TEXT)
M = {m["id"]: m for m in v["managers"]}
PROMPTED = os.path.exists(os.path.join(D, "CCT-AGENT-PROMPT.md"))  # not in every tree
check("manager side: schema + writer verb + prompt rules present", set(M) == {"schema", "cli", "rules"} and M["schema"]["text"].strip() and "fleet-report" in M["cli"]["text"] and (not PROMPTED or "REPORTS rule" in M["rules"]["text"]), list(M))
check("click handler uses the shared wording (no inline copy left)", "text = item_action_text(action, quoted, fleet, answer)" in open(os.path.join(D, "app.py")).read())
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser arm: playwright not installed"); sys.exit(1 if bad else 0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1300, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e))); pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_selector("nav .tab[data-t=templates]")
        pg.click("nav .tab[data-t=templates]"); pg.wait_for_selector("#tpl details.tplc")
        n = pg.evaluate("document.querySelectorAll('#tpl details.tplc').length")
        txt = pg.inner_text("#tpl")
        check("tab renders every template card", n == len(v["managers"]) + len(v["kicks"]), n)
        check("shows the kick prompts and the manager-side schema", "Status is stale (>2 h)" in txt and "MORE CONTEXT" in txt and "cct fleet-report" in txt)
        check("no console errors", not errs, str(errs[:3]))
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
