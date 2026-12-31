#!/usr/bin/env python3
"""Disk usage (rolling walk of ~/Agent): the walker is metadata-only (never opens a file), never follows a symlink, never crosses a mount, counts a hard link once, sizes are blocks*512, and its pace
is CAPPED (sleeps add up to entries/rate); the scheduler walks ONE host and ONE org at a time (oldest measurement first), stamps each row with its own `at`, skips a dead host, runs a remote walk
over ssh with the script on stdin under nice; the view ranks orgs across hosts (row age = its STALEST host), nests projects, sizes fleets through their agents' cwd; /state shows the panel with
'measured <age> ago'; an org page gets a Disk line. A fake tree in a temp dir; ssh/nice are fakes."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import builtins, http.server, json, os, shlex, subprocess, sys, tempfile, threading, time, types, urllib.request
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app, diskwalk
check = _t.checker("gw", width=100, cut=230)
root = tempfile.mkdtemp(); A = os.path.join(root, "Agent")
def put(rel, n):
    p = os.path.join(A, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f: f.write(b"x" * n)
put("alpha/proj1/a.bin", 100000); put("alpha/proj1/sub/b.bin", 50000); put("alpha/proj2/c.bin", 20000); put("alpha/loose.txt", 4096); put("beta/p/d.bin", 8000)
os.link(os.path.join(A, "alpha/proj1/a.bin"), os.path.join(A, "alpha/proj2/a-hard.bin"))
os.symlink(os.path.join(A, "beta"), os.path.join(A, "alpha/proj2/to-beta")); os.symlink(os.path.join(A, "beta"), os.path.join(A, "shortcut")); os.makedirs(os.path.join(A, ".hidden"))
check("list: real directories only (no symlink, no dot-dir)", diskwalk.list_dirs(A), ["alpha", "beta"])
real_open = builtins.open
def no_open(*a, **k): raise AssertionError(f"walker opened a file: {a}")
builtins.open = no_open
try:
    r = diskwalk.measure(A, "alpha", rate=0)
finally:
    builtins.open = real_open
blk = lambda rel: os.lstat(os.path.join(A, rel)).st_blocks * 512
want_total = os.lstat(os.path.join(A, "alpha")).st_blocks * 512 + sum(os.lstat(os.path.join(A, d)).st_blocks * 512 for d in ("alpha/proj1", "alpha/proj1/sub", "alpha/proj2")) + blk("alpha/proj1/a.bin") + blk("alpha/proj1/sub/b.bin") + blk("alpha/proj2/c.bin") + blk("alpha/loose.txt") + os.lstat(os.path.join(A, "alpha/proj2/to-beta")).st_blocks * 512
check("measure: metadata only (no file opened), sizes are blocks*512, a hard link counted once, a symlink counted as the link itself", (r["bytes"], r["links"]), (want_total, 1))
check("measure: per-project split with the org's own loose files apart", sorted(r["projects"]), ["(files)", "proj1", "proj2"])
check("measure: nothing counted twice: files = 4 distinct (a.bin, b.bin, c.bin, loose) + the hard link entry", r["files"], 5)
# mount crossing: an entry whose st_dev differs is neither entered nor counted
class Ent:
    def __init__(s, e): s._e = e; s.name = e.name; s.path = e.path
    def stat(s, follow_symlinks=False):
        st = s._e.stat(follow_symlinks=False)
        if s.name != "proj2": return st
        return types.SimpleNamespace(st_mode=st.st_mode, st_dev=st.st_dev + 1, st_blocks=st.st_blocks, st_nlink=st.st_nlink, st_ino=st.st_ino)
real_scandir = os.scandir
class SD:
    def __init__(s, p): s._it = real_scandir(p)
    def __enter__(s): return s
    def __exit__(s, *a): s._it.close()
    def __next__(s): return Ent(next(s._it))
    def __iter__(s): return s
diskwalk.os.scandir = SD
try: rm = diskwalk.measure(A, "alpha", rate=0)
finally: diskwalk.os.scandir = real_scandir
check("measure: a directory on another filesystem is skipped (counted in `mounts`, not entered)", (rm["mounts"], "proj2" in rm["projects"], rm["bytes"] < r["bytes"]), (1, False, True))
# pace: 1000 entries at 500/s must sleep ~2 s in total (fake clock)
big = os.path.join(A, "big"); os.makedirs(big)
for i in range(999): open(os.path.join(big, f"f{i}"), "w").close()
slept = []; now = [0.0]
def fsleep(x): slept.append(x); now[0] += x
rp = diskwalk.measure(A, "big", rate=500, sleep=fsleep, clock=lambda: now[0])
check("pace: sleeps add up to entries/rate (the walk is CAPPED, not just niced)", (rp["entries"], round(sum(slept), 1), len(slept) >= 9), (999, round(999 // 100 * 100 / 500, 1), True))
check("pace: the (fake) clock ran exactly as long as the cap demands for the entries checked", abs(now[0] - 900 / 500) < 0.01, True)
# scheduler
app.DISK_FILE = os.path.join(root, "disk.json"); app._DISK["hosts"] = {}
calls = []; order = []
def fake_call(host, tail, local, timeout):
    calls.append((host, tuple(tail), local)); order.append(host)
    if host == "dead": return None
    if tail[0] == "list": return ["alpha", "beta", "../evil", "gamma"]
    n = tail[1]; return {"name": n, "bytes": 1000 * (len(n) + (7 if host == "far" else 0)), "projects": {"p": 1000}, "files": 1, "entries": 3, "secs": 1, "eps": 1999.5, "cpu_pct": 3.1, "rate": 2000, "at": int(time.time()) - (9 if n == "gamma" else 1)}
app._disk_call = fake_call; app._disk_host_label = lambda: "here"
app._DISK["hosts"] = {"here": {"orgs": {"alpha": {"bytes": 1, "at": 500}, "beta": {"bytes": 1, "at": 5}}, "pass": {}}}
app.disk_pass(hosts=["here", "dead", "far"], pause=0)
meas = [c[1][1] for c in calls if c[1][0] == "measure" and c[0] == "here"]
check("scheduler: oldest measurement first (never-measured gamma, then beta, then alpha), the path-like name is refused", meas, ["gamma", "beta", "alpha"])
hs = [h for i, h in enumerate(order) if i == 0 or h != order[i - 1]]
check("scheduler: ONE host at a time (here, dead, far each in one block, never interleaved)", hs, ["here", "dead", "far"])
check("scheduler: a dead host is skipped, the rest still walked; local = a niced child, other = ssh", (sorted(app._DISK["hosts"]), [c[2] for c in calls if c[0] == "far"][:1], [c[2] for c in calls if c[0] == "here"][:1]), (["far", "here"], [False], [True]))
check("scheduler: each row has its own measured-at and the pass is timed", (all(r["at"] for r in app._DISK["hosts"]["here"]["orgs"].values()), "secs" in app._DISK["hosts"]["here"]["pass"], sorted(app._DISK["hosts"]["here"]["orgs"])), (True, True, ["alpha", "beta", "gamma"]))
check("scheduler: the cache file is written (atomic) and reloads", (json.load(open(app.DISK_FILE))["hosts"]["far"]["orgs"]["alpha"]["bytes"], os.path.exists(app.DISK_FILE + f".tmp{os.getpid()}")), (12000, False))
# remote command: script on stdin, niced, args quoted
ran = []
def frun(argv, **kw): ran.append((argv, kw.get("input"))); return types.SimpleNamespace(returncode=0, stdout='["x"]', stderr="")
app.subprocess = types.SimpleNamespace(run=frun, TimeoutExpired=subprocess.TimeoutExpired, Popen=subprocess.Popen, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError)
src = open(os.path.join(HERE, "srv", "usage.py")).read(); ns = {}  # the moved code (refactor S3) lives in srv/usage.py
exec(compile(src[src.index("def _disk_remote_cmd"):src.index("def disk_pass")], "disk", "exec"), {**app.__dict__}, ns)
ns["_disk_call"].__globals__.update(app.__dict__); ns["_disk_call"].__globals__.update(_disk_remote_cmd=ns["_disk_remote_cmd"], shlex=shlex, shutil=__import__("shutil")); ns["_disk_call"].__globals__["subprocess"] = app.subprocess
ns["_disk_call"]("far", ["measure", "a b", "--rate", "5"], False, 30); ns["_disk_call"]("here", ["list"], True, 30)
check("remote walk: ssh BatchMode, `nice -n 19 python3 -` with the args quoted and the walker source on stdin", (ran[0][0][0], "-oBatchMode=yes" in ran[0][0], ran[0][0][-1].startswith("sh -c ") and "nice -n 19 $IO python3 - measure 'a b' --rate 5" in shlex.split(ran[0][0][-1])[-1], "def measure" in (ran[0][1] or "")), ("ssh", True, True, True))
check("local walk: `nice -n 19` + this python + diskwalk.py, no ssh", (ran[1][0][:3], ran[1][0][-1]), (["nice", "-n", "19"], "list"))
# view
app._DISK["hosts"] = {"here": {"orgs": {"alpha": {"bytes": 5000, "at": 1000, "projects": {"p1": 3000, "p2": 2000}}, "beta": {"bytes": 9000, "at": 900, "projects": {"q": 9000}}}, "pass": {"at": 1100, "secs": 100}},
                      "far": {"orgs": {"alpha": {"bytes": 1000, "at": 400, "projects": {"p1": 1000}}}, "pass": {}}}
json.dump({"v": 1, "orgs": [{"org": "Alpha Inc", "folder": "alpha", "fleets": ["fa"]}]}, open(os.path.join(root, "orgs.json"), "w")); app.ORGS_FILE = os.path.join(root, "orgs.json")
rows = [{"name": "a1", "fleet": "fa", "cwd": "/home/x/Agent/alpha/p1/sub", "remote": False}, {"name": "a2", "fleet": "fa", "cwd": "/home/x/Agent/alpha/p1", "remote": False}, {"name": "far:a3", "fleet": "fa", "cwd": "/home/y/Agent/alpha/p1", "remote": True},
        {"name": "b1", "fleet": "fb", "cwd": "/home/x/Agent/beta/nothere", "remote": False}, {"name": "c1", "fleet": "fc", "cwd": "/tmp/elsewhere", "remote": False}]
v = app.disk_view(1200, rows)
check("view: orgs ranked by total size across hosts, folder -> org name, per-host split", [(o["org"], o["bytes"], o["hosts"]) for o in v["orgs"]], [("beta", 9000, {"here": 9000}), ("Alpha Inc", 6000, {"here": 5000, "far": 1000})])
al = v["orgs"][1]
check("view: a row is only as fresh as its STALEST host (at=400 -> 800 s old)", (al["at"], al["age_s"]), (400, 800))
check("view: projects merged across hosts and ranked", [(p["name"], p["bytes"], p["hosts"]) for p in al["projects"]], [("p1", 4000, {"here": 3000, "far": 1000}), ("p2", 2000, {"here": 2000})])
fa = [f for f in v["fleets"] if f["fleet"] == "fa"][0]
check("view: a fleet's size = its agents' DISTINCT project folders per host (a1+a2 share p1 here; far has its own)", (fa["bytes"], len(fa["projects"]), fa["unmeasured"]), (4000, 2, 0))
check("view: a project not measured counts as 'unmeasured'; a cwd outside ~/Agent adds nothing", ([f["unmeasured"] for f in v["fleets"] if f["fleet"] == "fb"], [f["bytes"] for f in v["fleets"] if f["fleet"] == "fc"]), ([1], [0]))
# endpoint + pages
app.CACHE["data"] = {"generated": 1, "map_dir": "x", "counts": {}, "rows": rows}; app.CACHE["t"] = time.time() + 10**9
app._DISK["hosts"]["here"]["orgs"]["alpha"]["at"] = int(time.time()) - 7200; app._DISK["hosts"]["far"]["orgs"]["alpha"]["at"] = int(time.time()) - 7300
app._DISK["hosts"]["here"]["orgs"]["beta"]["at"] = int(time.time()) - 60
app._DISK["hosts"]["here"]["orgs"]["beta"]["skipped"] = "skipped: denied disk"
app._DISK["hosts"]["here"]["pass"] = {"at": int(time.time()) - 30, "secs": 5400, "orgs": 2}; app._DISK["hosts"]["here"]["orgs"]["beta"].update(eps=1990.2, cpu_pct=3.3, rate=2000)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
j = json.loads(urllib.request.urlopen(B + "/api/disk", timeout=30).read())
check("/api/disk serves the view", ([o["org"] for o in j["orgs"]], j["total"]), (["beta", "Alpha Inc"], 15000))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); check.finish()
errs = []
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 390, "height": 800}); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/state"); pg.wait_for_selector("#disk details", timeout=30000)
    check("/state: Disk panel lists orgs biggest first, each with 'measured <age> ago'", (pg.locator("#disk details").count(), "beta" in pg.inner_text("#disk details:first-child"), " s ago" in pg.inner_text("#disk details:first-child"), "measured 2 h ago" in pg.inner_text("#disk details:nth-child(2)")), (2, True, True, True))
    check("/state: a skipped org row says why (host: reason)", "here: skipped: denied disk" in pg.inner_text("#disk details:first-child"), True)
    pg.click("#disk details:nth-child(2) summary"); check("/state: an org expands to its projects", ("p1" in pg.inner_text("#disk details:nth-child(2)"), pg.locator("#disk details[open]").count()), (True, 1))
    check("/state: per-host walker numbers (entries/s, CPU, full-pass time) are shown", ("1990.2 entries/s" in pg.inner_text("#disk") and "3.3%" in pg.inner_text("#disk") and "last full pass 2 h" in pg.inner_text("#disk")), True)
    check("/state: fleet sizes are listed", "fa" in pg.inner_text("#diskf") and "4 kB" in pg.inner_text("#diskf"), True)
    check("/state: phone width, no sideways scroll", pg.evaluate("document.documentElement.scrollWidth<=innerWidth+1"), True)
    pg.goto(B + "/"); pg.wait_for_function("typeof loadDisk==='function'", timeout=30000); pg.evaluate("loadDisk()"); pg.wait_for_function("DISKV&&DISKV.orgs.length===2", timeout=15000)
    line = pg.evaluate("diskLine('Alpha Inc')")
    check("org page: Disk line content", ("6 kB" in line, "here 5 kB" in line and "far 1 kB" in line, "ago" in line, "/state#disk-h" in line), (True, True, True, True))
    check("org page: an org with no measurement has no line", pg.evaluate("diskLine('Nobody')"), "")
    check("no page errors", page_errors(errs), [])
    br.close()
check.finish()