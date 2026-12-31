#!/usr/bin/env python3
"""Fleet -> GitHub repo mapping (issue #117 C): ~/.cct/fleet-repos.json is read-only for the dash; gh is called with an argv list (no shell), results are
cached, a failure is negative-cached and renders NOTHING, only https://github.com/ URLs survive, the page escapes titles. Browser arm skipped without playwright."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, subprocess, tempfile, time, types, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
tmp = tempfile.mkdtemp()
REAL_HOME = os.environ.get("HOME", "")   # app reads HOME at import: point it at a throwaway dir, then give the browser its real HOME back
os.environ["HOME"] = tmp
os.environ["CCT_DASH_FLEET_REPOS"] = os.path.join(tmp, "fleet-repos.json")
os.environ.setdefault("CCT_DASH_PORT", "8791")
import app
os.environ["HOME"] = REAL_HOME
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {extra}")
check("missing mapping file = {} (no error)", app.load_fleet_repos() == {})
json.dump({"alpha": ["acme/widgets", "acme/widgets", "bad repo", "../etc/passwd", 5], "bad name!": ["a/b"], "beta": "acme/x", "gamma": ["a/b;rm -rf"], "delta": ["o/r"]}, open(app.FLEET_REPOS_FILE, "w"))
check("loader keeps only valid fleet names + owner/repo, dedups", app.load_fleet_repos() == {"alpha": ["acme/widgets"], "delta": ["o/r"]}, app.load_fleet_repos())
open(app.FLEET_REPOS_FILE, "w").write("{not json")
check("a corrupt mapping file is {} (no error)", app.load_fleet_repos() == {})
json.dump({"alpha": ["acme/widgets"], "beta": ["acme/broken"]}, open(app.FLEET_REPOS_FILE, "w"))

calls = []
def run(cmd, **kw):
    calls.append(cmd)
    assert isinstance(cmd, list) and "shell" not in kw, "gh must be called with an argv list, never a shell"
    repo = cmd[cmd.index("-R") + 1]
    if repo == "acme/broken":
        return types.SimpleNamespace(returncode=1, stdout="", stderr="HTTP 404")
    if cmd[1] == "pr":
        out = [{"number": 1, "title": "good", "url": "https://github.com/acme/widgets/pull/1", "isDraft": True, "author": {"login": "ck"}, "updatedAt": "2026-11-08T10:00:00Z", "reviewDecision": ""},
               {"number": 2, "title": "evil", "url": "javascript:alert(1)", "author": None},
               {"number": "x", "title": "no number", "url": "https://github.com/acme/widgets/pull/9"}]
    else:
        out = [{"number": 7, "title": "issue", "url": "https://github.com/acme/widgets/issues/7", "author": {"login": "ck"}, "labels": [{"name": "bug"}, {"nope": 1}]}]
    return types.SimpleNamespace(returncode=0, stdout=json.dumps(out), stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL, CalledProcessError=subprocess.CalledProcessError)
v = app.fleet_repos_view("alpha", 1000)
r = v["repos"][0] if v["repos"] else {}
check("gh result is shaped: valid PR kept, javascript: URL and bad number dropped", v["mapped"] and [p["number"] for p in r.get("prs", [])] == [1] and r["prs"][0]["isDraft"] is True and r["url"] == "https://github.com/acme/widgets", v)
check("issues carry labels (non-dict/empty names skipped)", r["issues"][0]["labels"] == ["bug"], r.get("issues"))
n = len(calls)
app.fleet_repos_view("alpha", 1050)
check("second call inside the TTL is served from cache (no gh)", len(calls) == n)
app.fleet_repos_view("alpha", 1000 + app.GH_TTL_S + 1)
check("after the TTL gh is asked again", len(calls) > n)
v = app.fleet_repos_view("beta", 2000)
check("a failing gh renders nothing (repo omitted, mapped still true)", v == {"fleet": "beta", "mapped": True, "repos": []}, v)
n = len(calls)
app.fleet_repos_view("beta", 2010)
check("a failure is negative-cached (no hammering a broken gh)", len(calls) == n)
check("an unmapped fleet answers mapped:false with no gh call", app.fleet_repos_view("nope", 3000) == {"fleet": "nope", "mapped": False, "repos": []} and len(calls) == n)
check("the dash never writes the mapping file (source has no write to it)", "FLEET_REPOS_FILE, \"w\"" not in open(os.path.join(D, "app.py")).read() and "open(FLEET_REPOS_FILE" not in open(os.path.join(D, "app.py")).read())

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
    j = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/fleet-repos?fleet=alpha"))
    check("endpoint: alpha maps to acme/widgets only (acme/missing fails -> omitted)", [r["repo"] for r in j["repos"]] == ["acme/widgets"] and len(j["repos"][0]["prs"]) == 1, j)
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/fleet-repos?fleet=bad%20name!"); code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    check("endpoint rejects a bad fleet name with 400", code == 400, code)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1300, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e))); pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
        pg.goto(f"http://127.0.0.1:{PORT}/#p=f:alpha"); pg.evaluate("localStorage.setItem('dashLayout','cards')"); pg.reload()
        pg.wait_for_selector("#cards details.gh", timeout=15000)
        txt = pg.inner_text("#cards")
        check("alpha profile shows its repo with the open PR and issue", "acme/widgets" in txt and "#41" in txt and "#7" in txt and "Parser drops tokens" in txt and "bug" in txt)
        check("GitHub titles are escaped (no injected <b>)", pg.evaluate("!document.querySelector('#cards details.gh li b')") and "<b>cards</b>" in txt)
        hrefs = pg.evaluate("[...document.querySelectorAll('#cards details.gh a')].map(a=>a.href)")
        check("every link points at github.com and opens safely", all(h.startswith("https://github.com/") for h in hrefs) and pg.evaluate("[...document.querySelectorAll('#cards details.gh a')].every(a=>a.rel.includes('noopener'))"), hrefs)
        check("the section is expandable (details) and survives a poll", pg.evaluate("(()=>{const d=document.querySelector('#cards details.gh');d.open=false;render();return !document.querySelector('#cards details.gh').open})()"))
        pg.goto(f"http://127.0.0.1:{PORT}/#p=f:beta"); pg.reload(); pg.wait_for_selector("#cards .prof h2"); time.sleep(1.2)
        check("a mapped fleet whose gh fails shows no section and no error", pg.evaluate("!document.querySelector('#cards details.gh')") and "acme/broken" not in pg.inner_text("#cards") and "failed" not in pg.inner_text("#cards").lower())
        pg.goto(f"http://127.0.0.1:{PORT}/#p=f:delta"); pg.reload(); pg.wait_for_selector("#cards .prof h2"); time.sleep(1.0)
        check("an unmapped fleet shows nothing extra", pg.evaluate("!document.querySelector('#cards details.gh')"))
        check("no console errors", not errs, str(errs[:3]))
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
