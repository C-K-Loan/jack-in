#!/usr/bin/env python3
"""Per-org usage from cgroup files (dash/cgroupusage.py): a FAKE cgroup tree in a temp dir. Reads memory.current/high/max, pids,
memory.events and cpu.stat of cct-<org>.slice (org names escaped like cct/runner.py: '-' would nest); a slice that does not exist is
absent, not an error; 'max' is None; near-limit at 85% of the throttle point else the hard cap; cpu% from usage_usec deltas; OOM kills
reported once per increase, never for an org without a baseline; the app attaches it to /api/disk proc and posts ONE inbox item per OOM."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import os, sys, tempfile
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import cgroupusage as cg
check = _t.checker("gw", width=100, cut=230)
R = tempfile.mkdtemp()
def sl(name, mem, high, mx, pids, pmax, usec, oom=0, parent=""):
    d = os.path.join(R, parent, name) if parent else os.path.join(R, name); os.makedirs(d, exist_ok=True)
    for f, v in (("memory.current", mem), ("memory.high", high), ("memory.max", mx), ("pids.current", pids), ("pids.max", pmax)):
        open(os.path.join(d, f), "w").write(f"{v}\n")
    open(os.path.join(d, "memory.events"), "w").write(f"low 0\nhigh 3\nmax 1\noom {oom}\noom_kill {oom}\n")
    if usec is not None: open(os.path.join(d, "cpu.stat"), "w").write(f"usage_usec {usec}\nuser_usec 1\n")
G = 1 << 30
sl("cct-alpha.slice", 20 * G, 25 * G, 34 * G, 120, 4000, 5_000_000)
sl("cct-org_f.slice", 1 * G, "max", "max", 10, "max", None)
check("unit_part escapes '-' (org org-f) and blanks", (cg.unit_part("org-f"), cg.unit_part("A b"), cg.unit_part("")), ("org_f", "a_b", "unassigned"))
s = cg.snapshot(["alpha", "org-f", "ghost"], R)
check("an org with no slice is absent (no error)", sorted(s["orgs"]), ["alpha", "org-f"])
check("numbers read", (s["orgs"]["alpha"]["mem"], s["orgs"]["alpha"]["mem_high"], s["orgs"]["alpha"]["pids"]), (20 * G, 25 * G, 120))
check("'max' is None; cpu.stat absent is None", (s["orgs"]["org-f"]["mem_max"], s["orgs"]["org-f"]["pids_max"], s["orgs"]["org-f"]["cpu_usec"]), (None, None, None))
check("memory.events counters", (s["orgs"]["alpha"]["high"], s["orgs"]["alpha"]["max"], s["orgs"]["alpha"]["oom_kill"]), (3, 1, 0))
check("a missing root has no host slice and no orgs", cg.snapshot(["alpha"], os.path.join(R, "nope")), {"host": None, "orgs": {}})
check("near: 20G of a 25G throttle point (80%) is not near; 22G is", (cg.near_limit(s["orgs"]["alpha"]), cg.near_limit({**s["orgs"]["alpha"], "mem": 22 * G})), (False, True))
check("near falls back to the hard cap; pids count; unlimited and absent never are", (cg.near_limit({"mem": 9, "mem_high": None, "mem_max": 10, "pids": 1, "pids_max": None}), cg.near_limit({"mem": 1, "mem_high": None, "mem_max": None, "pids": 90, "pids_max": 100}), cg.near_limit(s["orgs"]["org-f"]), cg.near_limit(None)), (True, True, False, False))
check("cpu%: 2 s of usage over 4 s = 50% of one core; no baseline / backwards / no cpu data = None", (cg.cpu_pct({"cpu_usec": 1_000_000}, {"cpu_usec": 3_000_000}, 4), cg.cpu_pct(None, {"cpu_usec": 1}, 4), cg.cpu_pct({"cpu_usec": 9}, {"cpu_usec": 1}, 4), cg.cpu_pct({"cpu_usec": None}, {"cpu_usec": 1}, 4), cg.cpu_pct({"cpu_usec": 1}, {"cpu_usec": 2}, 0)), (50.0, None, None, None, None))
a, b = {"alpha": {"oom_kill": 1}, "x": {"oom_kill": 5}}, {"alpha": {"oom_kill": 3}, "x": {"oom_kill": 5}, "new": {"oom_kill": 9}}
check("OOM kills: only an increase over a baseline, by the delta; a new org has no baseline", cg.new_oom_kills(a, b), {"alpha": 2})
check("OOM: nothing without a previous pass, and a counter that reset is skipped", (cg.new_oom_kills(None, b), cg.new_oom_kills({"alpha": {"oom_kill": 9}}, {"alpha": {"oom_kill": 1}})), ({}, {}))

import app
posted = []
app._cg_post = lambda text: posted.append(text)
app._CG.update(prev=None, t=None)
app.cg_pass(["alpha"], now=100.0, snap=cg.snapshot(["alpha"], R), post=app._cg_post)
check("first pass: usage attached, no cpu baseline, no OOM post", (app._PROC["cg"]["orgs"]["alpha"]["mem"], app._PROC["cg"]["orgs"]["alpha"]["cpu"], posted), (20 * G, None, []))
sl("cct-alpha.slice", 22 * G, 25 * G, 34 * G, 120, 4000, 9_000_000, oom=2)
app.cg_pass(["alpha"], now=104.0, snap=cg.snapshot(["alpha"], R), post=app._cg_post)
v = app._PROC["cg"]["orgs"]["alpha"]
check("second pass: cpu% from the delta, near warning, OOM item posted once with org and count", (v["cpu"], v["near"], v["oom_kill"], len(posted), "alpha" in posted[0] and "2" in posted[0]), (100.0, True, 2, 1, True))
app.cg_pass(["alpha"], now=108.0, snap=cg.snapshot(["alpha"], R), post=app._cg_post)
check("no new kill = no second item", len(posted), 1)
app._PROC["cg"] = {}
app.cg_pass(["alpha"], now=112.0, snap={"host": None, "orgs": {}}, post=app._cg_post)
check("no slices on this host: the cg block is empty (flag off changes nothing)", app._PROC["cg"], {"host": None, "orgs": {}})
# the panel: drawProc is extracted from the page source and run under node (pure JS, no browser, no server)
import shutil, subprocess
node = shutil.which("node")
if node:
    src = open(os.path.join(HERE, "srv", "reports.py")).read()  # the panel JS moved with the reports slice
    js = src[src.index("const bsz=b=>"):src.index('document.addEventListener("toggle"', src.index("const bsz=b=>"))]
    GBJ = "1073741824"
    prog = ("const E=x=>x,age=x=>x;const el={};const $=(id)=>({set textContent(v){el[id]=v},set innerHTML(v){el[id]=v}});\n" + js + "\n"
        "const base={at:1,age_s:5,host:'h',ncpu:4,fleets:{},hist:{},remotes:{}};\n"
        "drawProc({...base,orgs:{alpha:{cpu:1,rss:1e9,procs:3,top:[]},beta:{cpu:0,rss:1,procs:1,top:[]}},"
        f"cg:{{host:{{mem:5e9,mem_max:5e10,pids:50}},orgs:{{alpha:{{mem:22*{GBJ},mem_high:25*{GBJ},mem_max:34*{GBJ},pids:120,pids_max:4000,cpu:12.4,near:true,high:2,oom_kill:1}}}}}}}});\n"
        "const a=el.procp;drawProc({...base,orgs:{alpha:{cpu:1,rss:1e9,procs:3,top:[]}},cg:{}});\n"
        "console.log(JSON.stringify([a.includes('cgroup: mem 22G of 25G high / 34G max'),a.includes('120/4000 pids'),a.includes('NEAR ITS LIMIT'),a.includes('1 OOM kill'),a.includes('throttled 2x'),a.includes('cct.slice (host guard)'),(a.match(/cgroup: mem/g)||[]).length,el.procp.includes('cgroup')]))")
    r = subprocess.run([node, "-e", prog], capture_output=True, text=True, timeout=30)
    check("panel: the org row shows mem vs high/max, pids, near warning, throttle and OOM counts, once; the host guard line; nothing without cg", r.stdout.strip() or r.stderr[-200:], "[true,true,true,true,true,true,1,false]")
else:
    print("skip panel check: no node")
print("DONE", "FAIL" if check.bad else "ok"); sys.exit(1 if check.bad else 0)
