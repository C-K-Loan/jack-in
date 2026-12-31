#!/usr/bin/env python3
"""Inbox default grouping = ORG, then FLEET (no per-agent level; the agent's name stays on each item row). Each org / fleet header carries the item count, the kinds and the oldest age. The older fleet/agent folding is
still there as a 'Fleet / agent' option (remembered in localStorage). Orgs are open by default, fleets collapsed. Optional SHOT_DIR=<dir> writes a screenshot."""
import _bootstrap  # isolate the host profile/DB before importing the app
from _pageerr import page_errors
import http.server, os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_H = tempfile.mkdtemp()
for k, v in (("ANSWERS", "ans.json"), ("INBOX_ITEMS", "items"), ("NUDGE_LOG", "nudges.jsonl"), ("INBOX", "inbox.json")): os.environ["CCT_DASH_" + k] = os.path.join(_H, v)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
NOW = time.time()
def it(i, kind, ago, name, fleet, host=""):
    return {"id": i, "name": name, "host": host, "fleet": fleet, "uuid": "u-" + name, "task": "", "state": "", "on": "", "continuing": "", "age_s": ago, "cwd": "", "kind": kind, "text": "text " + i,
            "files": [], "status": "open", "first_seen": NOW - ago, "activity": NOW - ago, "answered_at": None, "present": True, "hist": []}
ITEMS = [it("a1", "q", 100, "alpha-dev-1", "alpha-fleet"), it("a2", "hard", 7300, "alpha-dev-2", "alpha-fleet"), it("a3", "review", 500, "alpha-mgr", "alpha-ops"),
         it("b1", "q", 200, "beta-dev", "beta-fleet"), it("x1", "fyi", 300, "stray-agent", "")]
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
errs = []
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1400, "height": 1000}); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    pg.evaluate("()=>{const f=efetch;efetch=(u,...a)=>String(u).startsWith('/api/state')?new Promise(()=>{}):f(u,...a)}"); pg.wait_for_timeout(2500)
    pg.evaluate("localStorage.removeItem('dashInbGroup');localStorage.removeItem('dashInboxOpen');localStorage.removeItem('dashInboxOrgClosed')")
    def show():
        pg.evaluate("""(items)=>{ORGS=[{org:"Alpha",prefixes:[],fleets:["alpha-fleet","alpha-ops"],mission:""},{org:"Beta",prefixes:[],fleets:["beta-fleet"],mission:""}];INB={items,open:items.length,parked:0,snoozed:0,hard_open:1,saved_ids:[]};$("inbox").hidden=false;renderInbox(true)}""", ITEMS)
    show()
    tree = lambda: pg.evaluate("""[...document.querySelectorAll('#inbl > details.igo')].map(o=>({org:o.querySelector(':scope>summary b').textContent,open:o.open,sum:o.querySelector(':scope>summary .sub').textContent,
        fleets:[...o.querySelectorAll(':scope>details.igf')].map(f=>({f:f.querySelector(':scope>summary b').textContent,sum:f.querySelector(':scope>summary .sub').textContent,items:[...f.querySelectorAll('.qc')].map(c=>c.dataset.id)}))}))""")
    t = tree()
    check("default: orgs, each with fleets: Alpha (2 fleets), Beta, then the no-org strays", [(o["org"], [f["f"] for f in o["fleets"]]) for o in t], [("Alpha", ["alpha-fleet", "alpha-ops"]), ("Beta", ["beta-fleet"]), ("(no org)", ["(no fleet)"])])
    check("no per-agent level: every item sits directly under its fleet", [i for o in t for f in o["fleets"] for i in f["items"]].__len__(), 5)
    check("the agent name stays on each item row", pg.evaluate("[...document.querySelectorAll('#inbl .qc .who')].map(e=>e.textContent).sort()"), sorted(["alpha-dev-1", "alpha-dev-2", "alpha-mgr", "beta-dev", "stray-agent"]))
    a = next(o for o in t if o["org"] == "Alpha")
    check("the org header counts items, kinds and the OLDEST age (7300 s = 2 h)", "3 items" in a["sum"] and "HARD" in a["sum"] and "oldest" in a["sum"] and "2h" in a["sum"].replace(" ", ""))
    check("a fleet header counts its own items and oldest age", "2 items" in a["fleets"][0]["sum"] and "oldest" in a["fleets"][0]["sum"])
    check("orgs are open by default, fleets collapsed", ([o["open"] for o in t], pg.evaluate("[...document.querySelectorAll('#inbl details.igf')].map(d=>d.open)")), ([True, True, True], [False] * 4))
    pg.click("#inbl details.igo > summary"); pg.wait_for_timeout(200)
    check("closing an org is remembered (localStorage)", "org|Alpha" in pg.evaluate("localStorage.getItem('dashInboxOrgClosed')"))
    if os.environ.get("SHOT_DIR"):
        pg.click("#inbl details.igo > summary"); pg.wait_for_timeout(200); pg.evaluate("document.querySelectorAll('#inbl details.igf')[0].open=true"); pg.wait_for_timeout(200); pg.screenshot(path=os.environ["SHOT_DIR"] + "/inbox-org-fleet.png")
    pg.click("#inbgrp button[data-s=agent]"); pg.wait_for_timeout(200)
    check("'Fleet / agent' keeps the older folding as an option (no org level)", (pg.locator("#inbl details.igo").count(), pg.locator("#inbl details.ig").count() >= 2), (0, True))
    pg.reload(); pg.wait_for_function("window.__dkReady", timeout=30000); pg.evaluate("()=>{const f=efetch;efetch=(u,...a)=>String(u).startsWith('/api/state')?new Promise(()=>{}):f(u,...a)}"); pg.wait_for_timeout(2500); show()
    check("... and the choice survives a reload", pg.evaluate("document.querySelector('#inbgrp button.on').dataset.s"), "agent")
    pg.click("#inbgrp button[data-s=org]"); pg.wait_for_timeout(200)
    check("back to Org ▸ Fleet", pg.locator("#inbl details.igo").count(), 3)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
