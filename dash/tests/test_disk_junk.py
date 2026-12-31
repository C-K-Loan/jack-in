#!/usr/bin/env python3
"""Junk rollup of the disk walk: node_modules, .venv/venv, .git/objects, __pycache__, .cache, .next, target, dist, build are each ONE row (their total); a junk folder is walked at most once a day
(cache file on the walking host), in between its total comes from the cache and the walk never descends into it; totals are the same with and without the rollup; what the rollup saved is
reported (dirs visited vs dirs_skipped); a junk folder that vanished drops out of the cache; the first (cache-filling) walk is still paced. The view sums junk per org across hosts; /state shows it."""
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import http.server, json, os, sys, tempfile, threading, time, urllib.request
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app, diskwalk
check = _t.checker("gw", width=100, cut=230)
root = tempfile.mkdtemp(); A = os.path.join(root, "Agent"); CF = os.path.join(root, "junk.json")
def put(rel, n):
    p = os.path.join(A, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f: f.write(b"x" * n)
for i in range(20): put(f"org/proj/node_modules/pkg{i}/index.js", 3000)
for d in (".venv", "venv", "__pycache__", ".cache", ".next", "target", "dist", "build"): put(f"org/other/{d}/f.bin", 5000)
put("org/proj/.git/objects/ab/cd", 9000); put("org/proj/.git/config", 100); put("org/proj/src/a.py", 5000); put("org/proj/src/objects/real.py", 4000)
walked = []
real_scandir = os.scandir
def spy(p): walked.append(str(p)); return real_scandir(p)
def measure(**k):
    walked.clear(); diskwalk.os.scandir = spy
    try: return diskwalk.measure(A, "org", rate=0, **k)
    finally: diskwalk.os.scandir = real_scandir
plain = measure()
check("the 10 junk kinds are each ONE row; a plain 'objects' dir (not under .git) is not junk", (plain["junk"]["count"], sorted(j["p"] for j in plain["junk"]["top"] if j["p"].endswith("objects"))), (10, ["proj/.git/objects"]))
r1 = measure(cache_path=CF)
check("first walk with a cache: same totals as without it", (r1["bytes"], r1["projects"], r1["entries"]), (plain["bytes"], plain["projects"], plain["entries"]))
check("first walk: nothing saved yet (dirs_skipped 0), every junk row freshly walked", (r1["dirs_skipped"], [j["cached"] for j in r1["junk"]["top"]].count(True)), (0, 0))
r2 = measure(cache_path=CF)
under = [w for w in walked if any(f"/{n}" in w for n in ("node_modules", ".venv", "/venv", "__pycache__", ".cache", ".next", "/target", "/dist", "/build", ".git/objects"))]
check("second walk: the junk folders are NOT descended into (not one scandir under them)", under, [])
check("second walk: SAME bytes and project split as the full walk (the cache holds the totals)", (r2["bytes"], r2["projects"]), (plain["bytes"], plain["projects"]))
check("second walk: visited fewer directories and entries; saved + visited = what a full walk visits", (r2["dirs"] < r1["dirs"], r2["entries"] < r1["entries"], r2["dirs"] + r2["dirs_skipped"], r2["entries"] + r2["entries_skipped"]), (True, True, r1["dirs"], r1["entries"]))
check("second walk: every junk row comes from the cache", [j["cached"] for j in r2["junk"]["top"]].count(True), 10)
put("org/proj/node_modules/new/late.js", 50000)
r3 = measure(cache_path=CF)
check("inside the day a change in junk is NOT re-measured (the cached total stands)", r3["bytes"], plain["bytes"])
c = json.load(open(CF))
for k in c: c[k]["at"] -= 25 * 3600
json.dump(c, open(CF, "w"))
r4 = measure(cache_path=CF)
check("after a day every junk folder is walked again and the new bytes appear", (r4["bytes"] > plain["bytes"], r4["dirs_skipped"], r4["junk"]["top"][0]["p"]), (True, 0, "proj/node_modules"))
import shutil; shutil.rmtree(os.path.join(A, "org/other/dist"))
r5 = measure(cache_path=CF)
check("a junk folder that is gone drops out of the cache file", (any(k.endswith("other/dist") for k in json.load(open(CF))), r5["junk"]["count"]), (False, 9))
# the cache walk is still paced (junk entries count against the cap)
slept = []; now = [0.0]
def fs(x): slept.append(x); now[0] += x
os.remove(CF)
diskwalk.CHUNK = 10
rp = diskwalk.measure(A, "org", rate=50, sleep=fs, clock=lambda: now[0], cache_path=CF)
diskwalk.CHUNK = 100
check("the cache-filling walk is paced: junk entries count against the entries/s cap", (rp["entries"] > 40, abs(sum(slept) - (rp["entries"] // 10 * 10) / 50) < 0.01), (True, True))
# view + panel
app.DISK_FILE = os.path.join(root, "disk.json")
mk = lambda r, host_extra=0: {"bytes": r["bytes"] + host_extra, "projects": r["projects"], "files": r["files"], "entries": r["entries"], "secs": 5, "eps": 2000, "cpu_pct": 3, "rate": 2000, "at": int(time.time()) - 120, "dirs": r["dirs"], "dirs_skipped": r["dirs_skipped"], "entries_skipped": r["entries_skipped"], "junk": r["junk"]}
app._DISK["hosts"] = {"here": {"orgs": {"org": mk(r2)}, "pass": {"at": int(time.time()) - 10, "secs": 60}}, "far": {"orgs": {"org": mk(r2)}, "pass": {}}}
v = app.disk_view(time.time(), [])
o = v["orgs"][0]
check("view: junk bytes and folder counts add up across hosts, biggest junk folders listed with their host", (o["junk_bytes"], o["junk_count"], o["junk_top"][0]["p"], len(o["junk_top"])), (2 * r2["junk"]["bytes"], 20, "proj/node_modules", 8))
check("view: per-host numbers say how many directories the rollup saved", (v["hosts"]["here"]["last"]["dirs"], v["hosts"]["here"]["last"]["dirs_skipped"]), (r2["dirs"], r2["dirs_skipped"]))
app.CACHE["data"] = {"generated": 1, "map_dir": "x", "counts": {}, "rows": []}; app.CACHE["t"] = time.time() + 10**9
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); check.finish()
errs = []
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(viewport={"width": 390, "height": 800}); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(B + "/state"); pg.wait_for_selector("#disk details", timeout=30000); pg.click("#disk details summary")
    t = pg.inner_text("#disk")
    check("/state: the org shows its junk total and the biggest junk folders", ("of which junk" in t, "proj/node_modules" in t), (True, True))
    check("/state: the walker line says directories visited with vs without the rollup", f"{r2['dirs']} directories visited, {r2['dirs'] + r2['dirs_skipped']} without the junk rollup" in t, True)
    check("/state: phone width, no sideways scroll", pg.evaluate("document.documentElement.scrollWidth<=innerWidth+1"), True)
    check("no page errors", page_errors(errs), [])
    br.close()
check.finish()