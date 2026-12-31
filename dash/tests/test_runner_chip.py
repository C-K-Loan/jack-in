#!/usr/bin/env python3
"""Runner chip (cct-master 12-06): every agent's Org cell carries a small chip with its org's runner (scope / container) and, for a container, the network mode (none / allowlist / full), with a tooltip that
explains it. Source: `cct org runner --json` (org_runners() in the app, cached; a failing or odd answer = no chip, never an error). Unit part: parsing. Browser part (Chromium, fixture server, /api/state
patched with org_runners): chip text, colour class, tooltip."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time, types, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
import app
import _check
from _check import check
def fake(stdout, rc=0):
    app._cct = lambda args, timeout: types.SimpleNamespace(returncode=rc, stdout=stdout, stderr="")
    app._RUNNERS_C["t"] = 0.0
    return app.org_runners()
good = {"flag": True, "orgs": [{"org": "ghost", "runner": "container", "net": {"mode": "allowlist", "allow": ["api.mistral.ai:443", 5]}}, {"org": "cct", "runner": "scope"},
                               {"org": "acme", "runner": "container", "net": {"mode": "none", "allow": []}}, {"org": "x", "runner": "container", "net": {"mode": "weird", "allow": []}}, {"nope": 1}, "junk"]}
v = fake(json.dumps(good))
check("scope org: runner scope, no net", v.get("cct") == {"runner": "scope"}, v)
check("container + allowlist: mode and the (string) hosts only", v.get("ghost") == {"runner": "container", "net": {"mode": "allowlist", "allow": ["api.mistral.ai:443"]}}, v.get("ghost"))
check("container + none", v.get("acme") == {"runner": "container", "net": {"mode": "none", "allow": []}}, v.get("acme"))
check("an unknown net mode is dropped (container without net), junk entries skipped", v.get("x") == {"runner": "container"} and len(v) == 4, v)
check("a failing command gives {} (no chip, no error)", fake("", 1) == {} and fake("not json") == {} and fake("[1]") == {})
first = fake(json.dumps(good)); app._cct = lambda *a: (_ for _ in ()).throw(AssertionError("called again")); second = app.org_runners()
check("the answer is cached for a minute (the 2nd call does not run cct again)", second == first and len(second) == 4, second)
if os.environ.get("DASH_NO_BROWSER"): sys.exit(1 if _check.bad else 0)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if _check.bad else 0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1500, "height": 900}); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
        def state(route):
            r = route.fetch(); j = r.json(); orgs = sorted({o.get("org") for o in j.get("orgs", []) if o.get("org")} | {"USER"})
            kinds = [{"runner": "scope"}, {"runner": "container", "net": {"mode": "allowlist", "allow": ["api.mistral.ai:443"]}}, {"runner": "container", "net": {"mode": "none", "allow": []}}, {"runner": "container", "net": {"mode": "full", "allow": []}}]
            j["org_runners"] = {o: kinds[i % 4] for i, o in enumerate(orgs)}
            route.fulfill(response=r, body=json.dumps(j), headers={k: v for k, v in r.headers.items() if k.lower() not in ("content-length", "etag", "content-encoding")})
        pg.route("**/api/state*", state)
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0", timeout=30000); pg.wait_for_timeout(1200)
        pg.evaluate("(()=>{const o=Object.keys(ORGRUN);rows.forEach((r,i)=>{r.org=o[i%o.length]});render()})()"); pg.wait_for_timeout(500)   # (the fixture's rows carry no org label)
        chips = pg.evaluate("[...document.querySelectorAll('#tb tr.row .rchip')].map(e=>({t:e.textContent,c:e.className,tip:e.title}))")
        txt = {c["t"] for c in chips}
        check("rows carry a runner chip next to the org", len(chips) > 0, chips[:2])
        check("scope chip says 'scope'", "scope" in txt, txt)
        check("container chips say the net mode: allowlist / none / full (as many as the fixture's orgs give)", len(txt & {"container · allowlist", "container · none", "container · full"}) >= 1, txt)
        sc = next((c for c in chips if c["t"] == "scope"), None); al = next((c for c in chips if c["t"] == "container · allowlist"), None)
        check("tooltips explain: scope = on the host; allowlist names the hosts", (sc is None or "directly on the host" in sc["tip"]) and (al is None or "api.mistral.ai:443" in al["tip"]), (sc, al))
        check("a colour class per net mode", all(("rc-scope" in c["c"]) if c["t"] == "scope" else any(k in c["c"] for k in ("rc-none", "rc-allowlist", "rc-full")) for c in chips), [c["c"] for c in chips][:4])
        check("no page errors", not errs, errs[:3]); b.close()
finally:
    srv.terminate()
sys.exit(1 if _check.bad else 0)
