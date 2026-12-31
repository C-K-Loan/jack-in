#!/usr/bin/env python3
"""/state: ONE read-only master page. Top: waiting on the human (every fleet's needs_human, oldest first), in flight (open PRs with the CI verdict), went live (the deployed tip's commits of the last 7 days);
below: one card per fleet report (cooking line, roadmap counts, age, stale mark) linking /fleet/<name> and /fleet/<name>/raw. The digest is cached and refreshed in the background (a viewer never waits on
git/gh); a failing source degrades to a warning and keeps its last good value. Auto-refresh only while visible; phone width has no sideways scroll. git and gh are fakes."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, subprocess, sys, tempfile, threading, time, types, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CCT_DASH_REPO", "example-org/demo-app")  # no repo by default; the page needs one to ask gh
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
now = int(time.time())
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
d = tempfile.mkdtemp(); app.REPORT_DIR = os.path.join(d, "reports"); os.makedirs(app.REPORT_DIR)
def report(fleet, **kw):
    doc = {"v": 1, "fleet": fleet, "manager": fleet + "-manager", "ts": iso(now - kw.pop("age", 60)), "cooking": kw.pop("cooking", "cooking " + fleet), "roadmap": kw.pop("roadmap", []), "lanes": [], "needs_human": kw.pop("needs", [])}
    json.dump(doc, open(os.path.join(app.REPORT_DIR, fleet + ".json"), "w"))
report("alpha", cooking="shipping <b>the</b> thing", roadmap=[{"item": "a", "state": "active"}, {"item": "b", "state": "queued"}, {"item": "c", "state": "done"}, {"item": "d", "state": "blocked"}])
report("beta", age=7200, needs=[{"item": "pick the colour", "why": "two options", "since": iso(now - 3600), "blocks": "the logo"}, {"item": "approve spend", "since": iso(now - 86400)}])
report("gamma", cooking="")
ST = {"git_fail": False, "gh_fail": False, "prs": [{"number": 7, "title": "feat: seven", "headRefName": "feat/seven", "isDraft": False, "updatedAt": iso(now), "reviewDecision": "",
      "statusCheckRollup": [{"conclusion": "SUCCESS"}, {"conclusion": "FAILURE"}]}, {"number": 8, "title": "fix: eight", "headRefName": "fix/eight", "isDraft": True, "updatedAt": iso(now), "reviewDecision": "APPROVED", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}],
      "log": [f"abc1234\x1f{iso(now - 100)}\x1fdash: a thing (#501)", f"def5678\x1f{iso(now - 9000)}\x1fcct: no pr ref"], "calls": []}
def run(cmd, **kw):
    ST["calls"].append(list(cmd))
    if cmd[0] == "git" and "log" in cmd:
        if ST["git_fail"]: return types.SimpleNamespace(returncode=128, stdout="", stderr="x")
        return types.SimpleNamespace(returncode=0, stdout="\n".join(ST["log"]) + "\n", stderr="")
    if cmd[0] == "git": return types.SimpleNamespace(returncode=0, stdout="abc1234\n", stderr="")
    if cmd[0] == "gh":
        if ST["gh_fail"]: return types.SimpleNamespace(returncode=1, stdout="", stderr="auth")
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(ST["prs"]), stderr="")
    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError)
app.STATE_TTL_S = 0.3
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": []}; app.CACHE["t"] = time.time() + 10**9
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
def api():
    for _ in range(60):
        j = json.loads(urllib.request.urlopen(B + "/api/master-state", timeout=30).read())
        if not j["ops"]["loading"] and not j["ops"]["busy" if False else "warn"] or j["ops"]["live"] or j["ops"]["prs"]: return j
        time.sleep(0.2)
    return j
j = api()
check("fleets: one card each; needs first, then fresh before stale", [f["fleet"] for f in j["fleets"]], ["beta", "alpha", "gamma"])
a = [f for f in j["fleets"] if f["fleet"] == "alpha"][0]
check("a card carries the cooking line and the roadmap counts", (a["cooking"], a["counts"]), ("shipping <b>the</b> thing", {"queued": 1, "active": 1, "blocked": 1, "done": 1}))
check("age and stale: beta (2 h) is stale, alpha is not", ([f["stale"] for f in j["fleets"]], j["fleets"][0]["age_s"] >= 7200), ([True, False, False], True))
check("waiting on the human: every needs_human item, oldest first, with fleet/why/blocks", [(w["fleet"], w["item"]) for w in j["waiting"]], [("beta", "approve spend"), ("beta", "pick the colour")])
check("went live: the deployed tip's commits (git log of HEAD, 7 days), PR number parsed", (j["ops"]["prod"], j["ops"]["live_total"], [c["pr"] for c in j["ops"]["live"]]), ("abc1234", 2, [501, None]))
check("in flight: open PRs with the CI verdict (a failure wins), draft and review state", [(p["n"], p["ci"], p["draft"], p["review"]) for p in j["ops"]["prs"]], [(7, "fail", False, ""), (8, "pass", True, "APPROVED")])
git = [c for c in ST["calls"] if c[0] == "git" and "log" in c][0]; gh = [c for c in ST["calls"] if c[0] == "gh"][0]
check("git is asked for HEAD of the prod checkout for 7 days; gh lists open PRs of the repo (read-only verbs)", (git[:2], "--since=7.days.ago" in git, gh[:4], "--state" in gh), (["git", "-C"], True, ["gh", "pr", "list", "--repo"], True))
n0 = len(ST["calls"]); app.STATE_TTL_S = 3600; urllib.request.urlopen(B + "/api/master-state", timeout=30).read(); urllib.request.urlopen(B + "/api/master-state", timeout=30).read()
check("inside the TTL no further git/gh run", len(ST["calls"]) - n0, 0)
app.STATE_TTL_S = 0.3; ST["gh_fail"] = True; ST["git_fail"] = True; time.sleep(0.5); urllib.request.urlopen(B + "/api/master-state", timeout=30).read(); time.sleep(1.5)
j2 = json.loads(urllib.request.urlopen(B + "/api/master-state", timeout=30).read())
check("a failing source warns and keeps its last good value", (len(j2["ops"]["warn"]), [p["n"] for p in j2["ops"]["prs"]], j2["ops"]["live_total"]), (2, [7, 8], 2))
ST["gh_fail"] = ST["git_fail"] = False
st = urllib.request.urlopen(B + "/state", timeout=30); html = st.read().decode()
check("/state is a read-only HTML page (no POST route for it)", (st.status, "text/html" in st.headers["Content-Type"], "fetch(\"/api/master-state\"" in html and "method:" not in html), (200, True, True))
check("no name configured: the waiting header and the pill word are neutral", ("Waiting on you <" in html, 'need ${HN||"you"}' in html, "__HU__" not in html and "__HUMAN_NAME__" not in html), (True, True, True))
check("auto-refresh is guarded by visibility", "setInterval(()=>{if(!document.hidden)load()},30000)" in html, True)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
errs = []
with sync_playwright() as p:
    br = p.chromium.launch(); ctx = br.new_context(viewport={"width": 1200, "height": 900}); pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.clock.install(); pg.goto(B + "/state"); pg.wait_for_selector("#fleets .card", timeout=30000); pg.wait_for_function("document.querySelectorAll('#flight .card').length>0", timeout=30000)
    txt = lambda s: pg.inner_text(s)
    check("sections: waiting, in flight, went live, fleets are all on the page", (pg.locator("#waiting .card").count(), pg.locator("#flight .card").count(), pg.locator("#live .card").count(), pg.locator("#fleets .card").count()), (2, 2, 2, 3))
    check("cooking text is escaped (shown, not rendered as HTML)", ("<b>the</b>" in txt("#fleets"), pg.locator("#fleets b b").count()), (True, 0))
    hrefs = pg.evaluate("[...document.querySelectorAll('#fleets a')].map(a=>a.getAttribute('href'))")
    check("each fleet card links its profile and its raw report", [h for h in hrefs if "alpha" in h], ["/fleet/alpha", "/fleet/alpha/raw"])
    check("PR numbers link to GitHub", pg.evaluate("[...document.querySelectorAll('#flight a')].map(a=>a.href)")[0], "https://github.com/example-org/demo-app/pull/7")
    check("the stale and the need marks show on beta's card", ("need you" in txt("#fleets .card:first-child"), "ago" in txt("#fleets .card:first-child")), (True, True))
    # auto-refresh while visible: change a report, advance the page clock 31 s
    report("delta", cooking="brand new"); time.sleep(0.1)
    pg.clock.run_for(31000); pg.wait_for_function("document.querySelectorAll('#fleets .card').length===4", timeout=20000)
    check("after 30 s the page re-reads and shows the new fleet", pg.locator("#fleets .card").count(), 4)
    # hidden: no refresh
    pg.evaluate("Object.defineProperty(document,'hidden',{get:()=>true,configurable:true})"); report("epsilon"); n = pg.evaluate("performance.now()")
    pg.clock.run_for(65000); time.sleep(1)
    check("while the tab is hidden it does not poll", pg.locator("#fleets .card").count(), 4)
    pg.set_viewport_size({"width": 390, "height": 844}); pg.evaluate("Object.defineProperty(document,'hidden',{get:()=>false,configurable:true})")
    check("phone width: no sideways scroll", pg.evaluate("document.documentElement.scrollWidth<=innerWidth+1"), True)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
