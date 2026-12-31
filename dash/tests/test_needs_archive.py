#!/usr/bin/env python3
"""Needs-human declutter: 'stale check' is the more-context path with a stale prompt (pending until the row changes); 'archive' is a dash-side reversible overlay that hides the row
everywhere (counts follow), persists across reloads, shows an archived list with un-archive and the 'owner still lists this' marker; bulk by age. The fleet report is never written."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, subprocess, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
os.environ.setdefault("CCT_DASH_PORT", "8791")
import app
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {extra}")
t = app.item_action_text("stale", "signing key", "beta", "")
check("stale prompt asks relevant-or-stale, says drop it if stale, never hand-write", "still relevant, or is it stale" in t and "drop it from your next report" in t and "never hand-write" in t and "signing key" in t, t)
check("stale applies to NEEDS rows only", app.report_item_action({"fleet": "beta", "kind": "road", "item": "x", "action": "stale"}, True)[0] == 400)
PORT = free_port(); B = f"http://127.0.0.1:{PORT}"
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try: urllib.request.urlopen(B + "/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1500, "height": 1000}); errs = []; posts = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.on("request", lambda r: posts.append((r.url.split("/api/")[-1], r.post_data)) if r.method == "POST" else None)
        pg.on("dialog", lambda d: d.accept())
        pg.goto(B + "/"); pg.evaluate("localStorage.setItem('dashLayout','cards')")
        pg.goto(B + "/fleet/beta"); pg.wait_for_selector("#cards .prof .nck-h", timeout=20000)
        st = lambda: json.load(urllib.request.urlopen(B + "/api/state"))["fleet_reports"]["beta"]
        rows = lambda: pg.evaluate("document.querySelectorAll('#cards .prof .nck tbody tr').length")
        pg.evaluate("document.querySelectorAll('#cards .prof .nck details.acmore').forEach(d=>d.open=true)")   # stale check / archive sit behind the ⋯ menu
        btns = pg.evaluate("[...document.querySelectorAll('#cards .prof .nck tbody tr button')].map(b=>b.textContent.trim())")
        check("a NEEDS row offers more context, stale check and archive", all(x in btns for x in ("more context", "stale check", "archive")), btns)
        # stale check
        pg.click("#cards .prof .nck button[data-a=stale]"); time.sleep(1.5)
        sp = [json.loads(d) for u, d in posts if u == "report-item"]
        check("stale check posts the stale action for that NEEDS row to /api/report-item", sp and sp[-1]["action"] == "stale" and sp[-1]["kind"] == "needs" and sp[-1]["item"] == "signing key", sp)
        check("the row goes pending until the owner republishes (same marker family as more context)", pg.evaluate("document.querySelector('#cards .prof .nck').innerText.includes('stale check sent')") and "context asked" not in pg.inner_text("#cards .prof .nck"))
        check("a plain button with no type attribute now fires the report-item handler (regression: .type is 'submit' by default)", bool(sp))
        # archive
        n0 = rows()
        pg.click("#cards .prof .nck button[data-a=archive]"); pg.wait_for_function("document.querySelectorAll('#cards .prof .nck tbody tr').length===0", timeout=15000)
        s = st()
        check("archive hides the row and the report count follows", n0 == 1 and len(s["needs_human"]) == 0 and len(s["needs_archived"]) == 1, s["needs_archived"])
        check("the archived list is shown (collapsed) with the row", pg.evaluate("!!document.querySelector('#cards .prof details.narch')") and "archived (1)" in pg.inner_text("#cards .prof details.narch summary"))
        pg.reload(); pg.wait_for_selector("#cards .prof details.narch", timeout=20000)
        check("archive persists across a reload", rows() == 0 and len(st()["needs_archived"]) == 1)
        a = st()["needs_archived"][0]
        check("relisted marker = report republished after the archive", a["relisted"] == (st()["ts"] > a["archived_ts"]))
        pg.evaluate("document.querySelector('#cards .prof details.narch').open=true")
        pg.evaluate("FREP.beta.needs_archived[0].relisted=true;render()")
        check("an archived row the owner still lists is marked", "owner still lists this" in pg.inner_text("#cards .prof details.narch"))
        pg.click("#cards .prof details.narch button[data-a=unarchive]"); pg.wait_for_function("document.querySelectorAll('#cards .prof .nck tbody tr').length===1", timeout=15000)
        check("un-archive brings it back", len(st()["needs_archived"]) == 0 and len(st()["needs_human"]) == 1)
        # bulk
        pg.select_option("#cards .prof .nbd", "1")
        pg.click("#cards .prof .nbulk button[data-a=bulk-stale]"); time.sleep(1.5)
        sp = [json.loads(d) for u, d in posts if u == "report-item"]
        check("bulk stale-check asks the owner of every old row (confirm accepted)", len(sp) >= 1 and sp[-1]["action"] == "stale", sp[-2:])
        pg.click("#cards .prof .nbulk button[data-a=bulk-archive]"); pg.wait_for_function("document.querySelectorAll('#cards .prof .nck tbody tr').length===0", timeout=15000)
        check("bulk archive hides every row older than N days", len(st()["needs_human"]) == 0)
        pg.evaluate("fetch('/api/needs-archive',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:'unarchive',items:[{fleet:'beta',item:'signing key'}]})})"); time.sleep(1)
        r = pg.evaluate("fetch('/api/needs-archive',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:'nope',items:[]})}).then(r=>r.status)")
        check("a bad request is refused", r == 400, r)
        r = pg.evaluate("fetch('/api/needs-archive',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:'archive',items:[{fleet:'beta',item:'not in the report'}]})}).then(r=>r.json())")
        check("an item that is not in the current report is not archived", r.get("n") == 0, r)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
