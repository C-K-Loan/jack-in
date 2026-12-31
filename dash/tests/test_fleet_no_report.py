#!/usr/bin/env python3
"""A fleet with sessions but no fleet report yet is never an empty page: /api/master-state lists it as a `no_report` card (members, live/dormant, manager), /state draws it with a
'no report' pill and a 'no fleet report filed yet' line, and the fleet profile (/fleet/<name>) says 'no fleet report filed yet' and lists its agents inline. Hidden fleets stay out."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, subprocess, tempfile, time, urllib.request, json
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
import app
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
import _check
from _check import check
rows = [{"name": "host-b:acme-x-master", "fleet": "acme-x", "state": "live"}, {"name": "host-b:acme-x-trainer", "fleet": "acme-x", "state": "live"}, {"name": "host-b:acme-x-old", "fleet": "acme-x", "state": "dormant"},
        {"name": "a-dev", "fleet": "reported", "state": "live"}, {"name": "solo", "fleet": "", "state": "live"}, {"name": "h-dev", "fleet": "org-x-q", "state": "live"}]
app.REPORT_DIR = tempfile.mkdtemp()   # never the host's real reports
json.dump({"v": 1, "fleet": "reported", "manager": "a-manager", "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cooking": "x", "roadmap": [], "lanes": [], "needs_human": []}, open(os.path.join(app.REPORT_DIR, "reported.json"), "w"))
app.load_hidden_cfg = lambda: {"fleets": ["org-x-*"], "agent_prefixes": []}
cards = app.unreported_fleets(rows, app.fleet_reports(time.time()))
check("only the unreported, visible fleet gets a card (reported, fleet-less and hidden are out)", [c["fleet"] for c in cards] == ["acme-x"], cards)
c = cards[0]
check("card: no_report, 2 live + 1 dormant, manager named, live members first", (c["no_report"], c["live"], c["dormant"], c["manager"], [m["state"] for m in c["members"]]) == (True, 2, 1, "host-b:acme-x-master", ["live", "live", "dormant"]), c)
check("card has the keys the cards list sorts/reads (needs 0, stale False, ts None)", (c["needs"], c["stale"], c["ts"], c["lanes"]) == (0, False, None, 0))
ms = app.master_state(time.time(), rows)
check("master_state: the reported card first, then the no_report one", [(f["fleet"], bool(f.get("no_report"))) for f in ms["fleets"]] == [("reported", False), ("acme-x", True)], [f["fleet"] for f in ms["fleets"]])
check("the /state page draws 'no report' and 'no fleet report filed yet'", "no report</span>" in app.STATE_PAGE and "no fleet report filed yet" in app.STATE_PAGE)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    j = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/master-state", timeout=30).read())
    nr = {f["fleet"]: f for f in j["fleets"] if f.get("no_report")}
    check("fixture: gamma (agents, no report) is a no_report card; org-x-secret (hidden) is not", "gamma" in nr and "org-x-secret" not in nr and nr["gamma"]["live"] >= 1, sorted(nr))
    check("fixture: reported fleets are not marked no_report", all("no_report" not in f for f in j["fleets"] if f["fleet"] in ("alpha", "beta")))
    with sync_playwright() as p:
        br = p.chromium.launch(); pg = br.new_page(viewport={"width": 1400, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/state"); pg.wait_for_selector("#fleets .card", timeout=15000)
        txt = pg.inner_text("#fleets")
        check("/state: the gamma card says 'no report' + 'no fleet report filed yet' and names its members", "no report" in txt and "no fleet report filed yet" in txt and "gamma-manager" in txt, txt[:300])
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.evaluate("localStorage.setItem('dashLayout','cards')")
        pg.goto(f"http://127.0.0.1:{PORT}/fleet/gamma"); pg.wait_for_selector("#cards .prof", timeout=15000)
        try: pg.wait_for_function("document.querySelector('#cards .prof').textContent.includes('gamma-manager')", timeout=6000)
        except Exception: pass   # the check below then fails with the page text
        pt = pg.inner_text("#cards .prof")
        check("/fleet/gamma: 'no fleet report filed yet' line and the members listed WITHOUT opening anything", "no fleet report filed yet" in pt and "gamma-manager" in pt and "gamma-codex" in pt, pt[:400])
        check("no page errors", not errs, errs)
        br.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
