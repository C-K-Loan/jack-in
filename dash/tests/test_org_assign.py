#!/usr/bin/env python3
"""The 'Org ▾' control (#121): ANY fleet can be moved to an org (or to none) by click, and the dash writes NOTHING itself. Server: set_org_assign validates, then runs the
engine's own verbs (`cct org add-fleet | move-fleet | remove-fleet`); a no-op never calls cct; a refusal or a missing cct is reported, never swallowed. Org membership
is read from orgs.json only (an exact entry beats a `prefix*` entry; FLEET_ORG and the dash-org-assign overlay are gone). Browser: the button sits on fleet cards and
fleets-table rows; the popover lists the orgs + Orgless, marks the current one, moves the fleet. The `cct` here is a FAKE on PATH that edits the fixture's orgs.json.
Browser arm skipped without playwright."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, subprocess, tempfile, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
tmp = tempfile.mkdtemp(); REAL_HOME = os.environ.get("HOME", ""); REAL_PATH = os.environ.get("PATH", "")
os.environ["HOME"] = tmp
os.environ["CCT_DASH_ORGS"] = os.path.join(tmp, "orgs.json")
os.environ.setdefault("CCT_DASH_PORT", "8791")
import app
os.environ["HOME"] = REAL_HOME
os.environ.pop("CCT_DASH_ORGS", None)   # the fixture subprocess must use its OWN fixture files, not this test's temp ones
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {extra}")
FAKE = r"""#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
if os.environ.get("FAKE_CCT_LOG"):
    open(os.environ["FAKE_CCT_LOG"], "a").write(json.dumps(a) + "\n")
if os.environ.get("FAKE_CCT_FAIL"):
    sys.stderr.write("cct org: refused by the fake\n"); sys.exit(1)
p = os.environ.get("FAKE_CCT_ORGS") or os.path.join(os.environ["CCT_DIR"], "orgs.json")
d = json.load(open(p))
def drop(f):
    for o in d["orgs"]:
        if f in o["fleets"]: o["fleets"].remove(f)
def put(org, f): next(o for o in d["orgs"] if o["org"] == org)["fleets"].append(f)
if a[:2] == ["org", "add-fleet"]: put(a[2], a[3])
elif a[:2] == ["org", "move-fleet"]: drop(a[2]); put(a[3], a[2])
elif a[:2] == ["org", "remove-fleet"]: drop(a[2])
else: sys.exit(2)
json.dump(d, open(p, "w"))
"""
os.makedirs(os.path.join(tmp, "bin")); fake = os.path.join(tmp, "bin", "cct")
open(fake, "w").write(FAKE); os.chmod(fake, 0o755)
LOG = os.path.join(tmp, "calls.jsonl")
os.environ.update(PATH=f"{tmp}/bin:{REAL_PATH}", FAKE_CCT_LOG=LOG, FAKE_CCT_ORGS=app.ORGS_FILE)
calls = lambda: [json.loads(x) for x in open(LOG)] if os.path.exists(LOG) else []
ORGS = {"v": 1, "orgs": [{"org": "Alpha Co", "mission": "m", "fleets": ["alpha", "pre*"]}, {"org": "Gamma", "mission": "", "fleets": ["gamma"]}, {"org": "Zed", "mission": "", "fleets": ["pre-x"]}]}
open(app.ORGS_FILE, "w").write(json.dumps(ORGS))
fl = lambda: {o["org"]: o["fleets"] for o in app.load_orgs()}
check("load_orgs is orgs.json as is, with no overlay machinery left", fl() == {"Alpha Co": ["alpha", "pre*"], "Gamma": ["gamma"], "Zed": ["pre-x"]} and all("exclude" not in o for o in app.load_orgs()), fl())
check("load_orgs is cached while the file is unchanged", app.load_orgs() is app.load_orgs())
check("fleet_org: an exact entry in ANY org beats a prefix glob; the glob covers the rest; case-insensitive; unknown is ''", (app.fleet_org("pre-x"), app.fleet_org("pre-y"), app.fleet_org("ALPHA"), app.fleet_org("nope"), app.fleet_org(None)) == ("Zed", "Alpha Co", "Alpha Co", "", ""))
check("canon_org knows only the orgs.json names (case-insensitive)", app.canon_org("alpha co") == "Alpha Co" and app.canon_org("user") is None and app.canon_org("zzz") is None)
check("the retired pieces are gone", not any(hasattr(app, n) for n in ("FLEET_ORG", "FLEET_ORG_PREFIX", "load_org_assign", "load_org_base", "ORG_ASSIGN_FILE")) and '"org_assign"' not in open(os.path.join(D, "app.py")).read())
code, r = app.set_org_assign("delta", "Gamma")
check("an orgless fleet is ADDED through `cct org add-fleet`", code == 200 and calls() == [["org", "add-fleet", "Gamma", "delta"]] and "delta" in fl()["Gamma"], (code, r, calls()))
code, r = app.set_org_assign("alpha", "Gamma")
check("a listed fleet is MOVED through `cct org move-fleet`", code == 200 and calls()[-1] == ["org", "move-fleet", "alpha", "Gamma"] and "alpha" not in fl()["Alpha Co"] and "alpha" in fl()["Gamma"], (code, calls()))
code, r = app.set_org_assign("alpha", app.ORGLESS)
check("ORGLESS pulls it out through `cct org remove-fleet`", code == 200 and calls()[-1] == ["org", "remove-fleet", "alpha"] and not any("alpha" in v for v in fl().values()), (code, calls()))
n = len(calls())
check("a no-op (same org / already orgless) answers 200 and never calls cct", app.set_org_assign("gamma", "Gamma") == (200, {"ok": True, "unchanged": True}) and app.set_org_assign("alpha", app.ORGLESS)[1].get("unchanged") and len(calls()) == n, calls())
check("a fleet only a glob covers has no listed org: it is ADDED (explicitly) to the target", app.set_org_assign("pre-q", "Gamma")[0] == 200 and calls()[-1] == ["org", "add-fleet", "Gamma", "pre-q"])
n = len(calls())
check("unknown org, empty org, bad names are 400 and never call cct", [app.set_org_assign("eps", "Nope")[0], app.set_org_assign("eps", "")[0], app.set_org_assign("bad name!", "Gamma")[0], app.set_org_assign(5, "Gamma")[0], app.set_org_assign("eps", 5)[0]] == [400] * 5 and len(calls()) == n)
before = open(app.ORGS_FILE).read(); os.environ["FAKE_CCT_FAIL"] = "1"
code, r = app.set_org_assign("eps", "Gamma")
check("a refusal from cct is a 409 carrying cct's last line, and nothing changed", code == 409 and r["error"] == "cct org: refused by the fake" and open(app.ORGS_FILE).read() == before, (code, r))
del os.environ["FAKE_CCT_FAIL"]
os.environ["PATH"] = "/nonexistent"
check("no cct on PATH is a 503, not a crash", app.set_org_assign("eps", "Gamma")[0] == 503)
os.environ["PATH"] = f"{tmp}/bin:{REAL_PATH}"
check("no overlay file is ever written", not any("assign" in f for f in os.listdir(tmp)), os.listdir(tmp))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser arm: playwright not installed"); sys.exit(1 if bad else 0)
PORT = free_port()
fenv = {k: v for k, v in os.environ.items() if k not in ("FAKE_CCT_ORGS", "FAKE_CCT_LOG")}   # the fake cct edits the fixture HOME orgs.json (via the CCT_DIR the fixture sets)
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=fenv)
state = lambda: json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/state"))
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1300, "height": 900}); errs = []; pg.add_init_script("document.addEventListener('DOMContentLoaded',()=>document.body.classList.add('edit'))")   # these arms use the Org/archive buttons, which show only in edit mode
        pg.on("pageerror", lambda e: errs.append(str(e))); pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
        ev = pg.evaluate
        names = lambda: ev("[...document.querySelectorAll('#cards .prof .cgrid.big .pnm')].map(x=>x.textContent)")
        def card(n): return f"#cards .pc:has(.pnm:text-is('{n}')) button.orgb"
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.evaluate("localStorage.setItem('dashLayout','cards')")
        pg.goto(f"http://127.0.0.1:{PORT}/#p=o:ungrouped"); pg.reload(); pg.wait_for_selector("#cards .prof h2")
        check("the old #p=o:ungrouped link opens the Orgless org", ev("document.querySelector('#cards .prof h2').textContent") == "Orgless")
        pg.wait_for_function("ORGS.length>0&&![...document.querySelectorAll('#cards .prof .cgrid.big .pnm')].some(x=>x.textContent==='alpha')", timeout=15000)
        check("Orgless overview: every fleet card (not '(no fleet)') has an Org button", "delta" in names() and "eps" in names() and ev("document.querySelectorAll('#cards .prof .cgrid.big button.orgb').length") == len(names()) - 1, names())
        pg.click(card("delta")); pg.wait_for_selector(".orgpop")
        items = ev("[...document.querySelectorAll('.orgpop .opi')].map(x=>x.textContent)")
        check("popover lists the orgs + Orgless and marks the current one", items == ["Alpha Co", "Gamma Labs", "✓ Orgless (no org)"], items)
        check("opening the popover did not open a profile", ev("location.pathname").startswith("/org/"))
        pg.keyboard.press("Escape"); check("Escape closes it", ev("!document.querySelector('.orgpop')"))
        pg.click(card("delta")); pg.click(".orgpop .opi[data-org='Gamma Labs']"); time.sleep(1.2)
        check("choosing an org moves the fleet out of Orgless", "delta" not in names() and "eps" in names(), names())
        check("...and the popover is gone", ev("!document.querySelector('.orgpop')"))
        pg.click("#cards .pback"); pg.click("#vmode button[data-v=fleets]"); pg.wait_for_selector("#cards .pc[data-p='f:delta'] button.orgb")
        pg.click("#vmode button[data-v=orgs]"); pg.wait_for_selector("#cards .pc[data-p^='o:']"); pg.click("#cards .pc[data-p='o:Alpha Co']"); pg.wait_for_selector("#cards .prof .cgrid.big")
        check("org view: the fleet cards have the change-org button", set(names()) == {"alpha", "beta"} and ev("document.querySelectorAll('#cards .prof .cgrid.big button.orgb').length") == 2, names())
        pg.click(card("beta")); pg.wait_for_selector(".orgpop")
        check("the current org is ticked (beta is in Alpha Co via orgs.json)", ev("document.querySelector('.orgpop .opi.cur').textContent") == "✓ Alpha Co")
        pg.click(".orgpop .opi[data-org='Gamma Labs']"); time.sleep(1.2)
        check("moving a fleet that orgs.json places takes it out of this org's overview", names() == ["alpha"], names())
        pg.click("#cards .pback"); pg.click("#cards .pc[data-p='o:Gamma Labs']"); pg.wait_for_selector("#cards .prof .cgrid.big")
        check("...and puts it in the target org's overview", {"beta", "delta", "gamma"} <= set(names()), names())
        pg.click(card("delta")); pg.click(".orgpop .opi[data-org='@orgless']"); time.sleep(1.2)
        check("'Orgless' takes the fleet out of every org", "delta" not in names() and not any("delta" in o["fleets"] for o in state()["orgs"]), names())
        # table view: the button sits next to the hide x and must not toggle the row
        pg.click("#cards .pback"); pg.click("#vlay button[data-l=table]"); pg.click("#vmode button[data-v=fleets]"); pg.wait_for_selector("#fb tr.fr button.orgb")
        n_rep = ev("document.querySelectorAll('#fb tr.rep').length")
        pg.click("#fb tr.fr:has(.fnm:text-is('delta')) button.orgb"); pg.wait_for_selector(".orgpop")
        check("table view: the Org button opens the popover and does not expand the row", ev("document.querySelectorAll('#fb tr.rep').length") == n_rep and ev("!!document.querySelector('.orgpop')"))
        pg.click(".orgpop .opi[data-org='Gamma Labs']"); time.sleep(1.2)
        check("table view: a pick moves the fleet (the orgs state follows)", "delta" in next(o for o in state()["orgs"] if o["org"] == "Gamma Labs")["fleets"] and "org_assign" not in state())
        check("nothing in the UI says ungrouped", "ungrouped" not in pg.inner_text("body").lower())
        check("no console errors", not errs, str(errs[:3]))
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
