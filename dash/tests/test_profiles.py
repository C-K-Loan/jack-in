#!/usr/bin/env python3
"""The 'Agent profiles' tab (USER 12-07), read-only: profiles.build() reads roles / engines / runners, their docs, skills (config dirs + project + enabled plugins), settings, agent counts and the GAPS where
there is no single source; file_view() is an allow-list (a settings.json is never shown). UI: Chromium desktop + WebKit iPhone 15 with /api/profiles and /api/profile-file mocked."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, tempfile
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
import profiles as P
import _check
from _check import check
# ---- the pure builder against a fake home
home = tempfile.mkdtemp()
def w(rel, text):
    p = os.path.join(home, rel); os.makedirs(os.path.dirname(p), exist_ok=True); open(p, "w").write(text); return p
w("Agent/doc-a.md", "# doc A\nrules"); w("Agent/doc-b.md", "# doc B")
w(".claude/skills/alpha/SKILL.md", "---\nname: alpha\ndescription: does alpha things\n---\nbody"); w(".claude-b/skills/beta/SKILL.md", "---\nname: beta\ndescription: beta thing\n---\n")
w(".claude/settings.json", json.dumps({"model": "sonnet", "effortLevel": "high", "permissions": {"defaultMode": "acceptEdits", "allow": ["Bash(*)"]}, "hooks": {"PreToolUse": []}, "enabledPlugins": {"zed@mk": True}, "secret_token": "SHH"}))
w(".claude/plugins/cache/mk/zed/1.0/skills/zskill/SKILL.md", "---\ndescription: plugin skill\n---\n")
w(".cct/yolo", "forever")
proj = w("proj/.claude/skills/pskill/SKILL.md", "---\ndescription: project skill\n---\n")
roles_text = "role profiles (on); default 'dev'\ndev:\n  ok      ~/Agent/doc-a.md\n  MISSING ~/Agent/nope.md\nempty: (no docs)\nmaster:\n  ok      ~/Agent/doc-a.md\n  ok      ~/Agent/doc-b.md\n"
rows = [{"name": "m1", "engine": "claude", "state": "live", "tags": ["role-master"]}, {"name": "d1", "engine": "claude", "state": "live", "tags": []}, {"name": "d2", "engine": "codex", "state": "live", "tags": ["x"]},
        {"name": "old", "engine": "claude", "state": "dormant", "tags": ["role-master"]}]
home2 = tempfile.mkdtemp(); os.makedirs(home2 + "/.cct"); open(home2 + "/.cct/config", "w").write("CCT_DEFAULT_MANAGER_MODEL=fable\n")
runner = {"flag": False, "orgs": [{"org": "CCT", "runner": "scope"}, {"org": "Ghost", "runner": "container"}], "profiles": [{"org": "Ghost", "fleet": "gs", "runner": "container", "enabled": True, "user": "cct-org-ghost", "image": "cct-org-agent", "engines": ["opencode", "claude"], "secrets": ["mistral_key"], "state": "/home/cct-org-ghost/state", "folder": "~/Agent/ghost", "net": {"mode": "full", "allow": []}, "limits": {"mem_max": 536870912, "cpu_quota": 100, "pids": 64}}]}
lc = w("cct/cct/lifecycle.py", 'DEFAULT_MODEL = "sonnet"\nMANAGER_MODEL = "opus"\n')
w("Agent/cct/reviews/briefs/_footer.md", "dispatch footer text"); w("Agent/cct/reviews/briefs/one.md", "a brief")
rows += [{"name": "ops-manager", "engine": "claude", "state": "live", "tags": []}, {"name": "host-a:x-master", "engine": "claude", "state": "live", "tags": []}]
v = P.build(home, rows, roles_text, runner, host="h1", project_dirs=[os.path.join(home, "proj")], lifecycle_py=lc)
byid = {p["id"]: p for p in v["profiles"]}
check("the roles from `cct roles` are profiles, docs with exists/size", [(f["path"], f["exists"]) for f in byid["role:dev"]["files"]] == [("~/Agent/doc-a.md", True), ("~/Agent/nope.md", False)])
check("agents using a role: master counts only the RUNNING tagged agent (not the dormant one)", byid["role:master"]["users"]["n"] == 1, byid["role:master"]["users"])
check("dev counts the running agents with no role tag", byid["role:dev"]["users"]["n"] == 4, byid["role:dev"]["users"])
check("engines: claude 4, codex 1 running", (byid["engine:claude"]["users"]["n"], byid["engine:codex"]["users"]["n"]) == (4, 1))
check("the model is shown BY NAME: managers/masters opus, the rest sonnet (read from cct's own lifecycle.py), on every role card", "opus for *-manager / *-master" in byid["role:master"]["model"] and "sonnet for the rest" in byid["role:dev"]["model"], byid["role:master"]["model"])
check("model cards: *-manager/*-master names -> opus, running count (ops-manager + host-a:x-master)", ("opus" in byid["model:manager"]["model"], byid["model:manager"]["users"]["n"]), (True, 2))
check("... and every other claude name -> sonnet", "sonnet" in byid["model:other"]["model"] and byid["model:other"]["users"]["n"] == 2, byid["model:other"])
check("an override in ~/.cct/config (CCT_DEFAULT_MANAGER_MODEL) wins and is named", "fable" in P.build(home2, rows, roles_text, runner, lifecycle_py=lc)["profiles"][0]["model"] and "CCT_DEFAULT_MANAGER_MODEL" in P.build(home2, rows, roles_text, runner, lifecycle_py=lc)["profiles"][0]["model"])
foot = byid["briefs:dispatch"]
check("the dispatch footer is listed under 'Manager dispatch briefs' (readable), not as a gap", foot["files"][0]["exists"] and foot["group"] == "Manager dispatch briefs" and not any("footer" in g["what"].lower() for g in v["gaps"]), foot["files"])
cp = byid.get("runner:container:Ghost/gs", {})
check("container profile rows from `cct org runner --json` profiles: user, image, net, limits (512 MB), secret NAMES, engines", all(x in cp.get("note", "") for x in ("cct-org-ghost", "cct-org-agent", "net full", "mem 512 MB", "pids 64", "mistral_key")) and cp.get("engine") == "opencode, claude", cp.get("note"))
check("... a runner without profiles adds no such card", not any(k.startswith("runner:container:CCT") for k in byid))
check("runners: scope=1 org, container=1 org, flag OFF said", byid["runner:scope"]["users"]["n"] == 1 and byid["runner:container"]["users"]["n"] == 1 and "OFF" in byid["runner:container"]["note"])
names = {k: [s["name"] for s in sk["skills"]] for k, sk in v["skillsets"].items()}
check("skills: ~/.claude (+ its enabled plugin), ~/.claude-b and the project each listed", names.get(".claude") == ["alpha", "zskill"] and names.get(".claude-b") == ["beta"] and any(x == ["pskill"] for x in names.values()), names)
st = {s["dir"].rsplit("/", 1)[-1]: s for s in v["settings"]}
check("settings summary: permission mode, hooks, plugins, effort", (st[".claude"]["permission_mode"], st[".claude"]["hooks"], st[".claude"]["plugins"], st[".claude"]["effort"]) == ("acceptEdits", ["PreToolUse"], ["zed@mk"], "high"))
check("the summary never carries unknown keys (no secret leaks through)", "SHH" not in json.dumps(v))
check("gaps are named (model/effort not in roles, skills per config dir, only this host)", all(any(k in g["what"] for g in v["gaps"]) for k in ("Model and effort", "per config dir", "Only THIS host")), [g["what"] for g in v["gaps"]])
check("the yolo state shows in the permission gap", any("forever" in g["detail"] for g in v["gaps"]))
allow = v["paths"]
a = os.path.join(home, "Agent/doc-a.md")
check("file_view: a listed doc is readable", P.file_view(a, allow).get("text", "").startswith("# doc A"))
check("file_view: a skill file is readable", "alpha" in P.file_view(os.path.join(home, ".claude/skills/alpha/SKILL.md"), allow).get("text", ""))
check("file_view: settings.json is refused (it is not even listed)", "error" in P.file_view(os.path.join(home, ".claude/settings.json"), allow))
check("file_view: an unlisted file and a ../ path are refused", "error" in P.file_view("/etc/passwd", allow) and "error" in P.file_view(home + "/Agent/../.cct/yolo", allow))
# ---- the same module run as a REMOTE would (piped to python3 -, its own HOME)
import subprocess as sp
rs = P.remote_script([{"name": "r-manager", "engine": "claude", "state": "live", "tags": []}], "far")
env = {"HOME": home, "PATH": "/usr/bin:/bin"}
r = sp.run([sys.executable, "-", "build"], input=rs, capture_output=True, text=True, env=env, timeout=60)
rv = json.loads(r.stdout) if r.returncode == 0 else {}
check("remote driver: the piped module builds on its own host (host name, skills of ITS home, ITS rows)", (rv.get("host"), [s["name"] for s in rv.get("skillsets", {}).get(".claude", {}).get("skills", [])][:1], {p["id"]: p for p in rv.get("profiles", [])}.get("model:manager", {}).get("users", {}).get("n")) == ("far", ["alpha"], 1), (r.stderr[-200:], rv.get("host")))
r2 = sp.run([sys.executable, "-", "file", os.path.join(home, ".claude/skills/alpha/SKILL.md")], input=rs, capture_output=True, text=True, env=env, timeout=60)
check("remote driver: file mode reads a listed file there", "alpha" in r2.stdout, r2.stdout[:120])
r3 = sp.run([sys.executable, "-", "file", "/etc/passwd"], input=rs, capture_output=True, text=True, env=env, timeout=60)
check("remote driver: an unlisted path is refused there too", "error" in r3.stdout, r3.stdout[:120])
# ---- UI
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip UI: no playwright"); sys.exit(1 if _check.bad else 0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
pub = {k: x for k, x in v.items() if k != "paths"}
import urllib.parse as UP
pub2 = {**pub, "host": "far"}
HOSTS = {"hosts": [{"host": "h1", "local": True, "ok": True, "data": pub}, {"host": "far", "local": False, "ok": True, "data": pub2}, {"host": "down", "local": False, "ok": False, "error": "ssh failed", "data": None}]}
FILEQ = []
def route(ctx):
    ctx.route("**/api/profiles*", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(HOSTS)))
    def pf(r):
        q = UP.parse_qs(UP.urlparse(r.request.url).query); FILEQ.append((q.get("host") or [""])[0])
        res = P.file_view(q["path"][0], allow)
        if (q.get("host") or [""])[0] == "far" and "text" in res: res["text"] = "[from far] " + res["text"]
        r.fulfill(status=200, content_type="application/json", body=json.dumps(res))
    ctx.route("**/api/profile-file*", pf)
def run(pg, label, touch):
    pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0", timeout=30000)
    if touch and pg.locator("#dock .dkph").count() and pg.locator("#dock .dkph").is_visible():
        pg.tap("#dock .dkph"); pg.wait_for_timeout(500)   # the phone opens on the Recent chats home: 'dashboard >' goes to the dashboard first
    pg.evaluate("show('profiles')"); pg.wait_for_selector("#pf .pfc", timeout=15000)
    check(f"{label}: the tab shows the gaps, the role cards and the agent counts", pg.locator("#pf .pfgap li").count() >= 6 and pg.locator("#pf .pfc[data-pid='role:master'] .pfn").inner_text().startswith("1 agent"))
    check(f"{label}: the nav tab is there", pg.locator("nav .tab[data-t=profiles]").count() == 1)
    ov = pg.evaluate("document.documentElement.scrollWidth-document.documentElement.clientWidth")
    check(f"{label}: no sideways overflow", ov <= 1, ov)
    f = pg.locator("#pf .pfc[data-pid='role:master'] .pff").first
    (f.tap if touch else f.click)(); pg.wait_for_function("!document.getElementById('pfv').hidden && document.getElementById('pfvb').textContent.includes('doc A')", timeout=8000)
    check(f"{label}: clicking a file shows its text", "# doc A" in pg.inner_text("#pfvb"))
    (pg.tap if touch else pg.click)("#pfvx"); pg.wait_for_timeout(200)
    check(f"{label}: three host buttons (this host, a reachable remote, a failed one)", pg.locator(".pfhb").count() == 3)
    hb = pg.locator(".pfhb").nth(1); (hb.tap if touch else hb.click)(); pg.wait_for_timeout(300)
    check(f"{label}: the other host's profiles show, and its files are fetched FROM that host", "far" in pg.inner_text("#pf .sub"), pg.inner_text("#pf .sub")[:80])
    f2 = pg.locator("#pf .pfc[data-pid='role:master'] .pff").first; (f2.tap if touch else f2.click)(); pg.wait_for_function("document.getElementById('pfvb').textContent.includes('[from far]')", timeout=8000)
    check(f"{label}: the file request carried host=far", FILEQ[-1] == "far", FILEQ)
    (pg.tap if touch else pg.click)("#pfvx"); pg.wait_for_timeout(200)
    hb = pg.locator(".pfhb").nth(2); (hb.tap if touch else hb.click)(); pg.wait_for_timeout(300)
    check(f"{label}: an unreachable host says why", "ssh failed" in pg.inner_text("#pf"))
    hb = pg.locator(".pfhb").nth(0); (hb.tap if touch else hb.click)(); pg.wait_for_timeout(300)
    check(f"{label}: the close button puts it away", pg.evaluate("document.getElementById('pfv').hidden"))
    pg.locator("#pf .pfsk summary").first.click(); pg.wait_for_timeout(200)
    sk = pg.locator("#pf .pfsk [data-pf]").first
    (sk.tap if touch else sk.click)(); pg.wait_for_timeout(500)
    check(f"{label}: a skill opens its SKILL.md", "alpha" in pg.inner_text("#pfvb") or "beta" in pg.inner_text("#pfvb") or "project skill" in pg.inner_text("#pfvb"), pg.inner_text("#pfvb")[:80])
try:
    with sync_playwright() as p:
        br = p.chromium.launch(); ctx = br.new_context(viewport={"width": 1300, "height": 900}); route(ctx); run(ctx.new_page(), "desktop", False); br.close()
        br = p.webkit.launch(); ctx = br.new_context(**p.devices["iPhone 15"]); route(ctx); run(ctx.new_page(), "iPhone", True); br.close()
finally:
    srv.terminate()
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
