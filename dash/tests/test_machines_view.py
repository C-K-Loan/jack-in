#!/usr/bin/env python3
"""Machines tab (parity gap 5): srv/machines.py parses and joins what the poll already holds; the round samples each answering host once; the page route, tab and SPA path exist. No ssh, no browser."""
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import os, subprocess, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
import srv.remote as R
from srv import machines as M
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:200] + ("" if ok else f"   expected {want!r}"))

GOOD = "L\n0.50 0.40 0.30 1/200 999\nN\n8\nM\nMemTotal:       16777216 kB\nMemFree: 1 kB\nMemAvailable:   8388608 kB\n"
NONE = {"load1": None, "ncpu": None, "free_mb": None, "total_mb": None}
check("parse: load, cpus, memory in MB", M.parse(GOOD), {"load1": 0.5, "ncpu": 8, "free_mb": 8192, "total_mb": 16384})
check("parse: empty / None / garbage give None parts", (M.parse(""), M.parse(None), M.parse("L\nbad\nN\nx\nM\nMemTotal:\nMemAvailable: many kB\n")), (NONE, NONE, NONE))
check("parse: only the first line of a section counts", M.parse("L\n1.0 x\n2.0 y\nN\n4\n6\n"), {**NONE, "load1": 1.0, "ncpu": 4})

# collect: one command over the live connection; a host that does not answer keeps its sample
asked = []
def runner(rc, out="", exc=None):
    def run(h, cmd, sp, **kw):
        asked.append((h, cmd, kw))
        if exc: raise exc
        return subprocess.CompletedProcess([], rc, out, "")
    return run
got = M.collect("h1", now=100.0, run=runner(0, GOOD))
check("collect stores the sample with its time", (got["load1"], got["t"], M._STATS["h1"] is got), (0.5, 100.0, True))
check("collect asks the one STATS_CMD with a cap", (asked[0][0], asked[0][1], asked[0][2]["timeout"]), ("h1", M.STATS_CMD, 3))
check("collect: ssh failure (rc 255) keeps the old sample", (M.collect("h1", run=runner(255)), M._STATS["h1"] is got), (None, True))
check("collect: OSError and timeout are no answer", (M.collect("h1", run=runner(0, exc=OSError("x"))), M.collect("h1", run=runner(0, exc=subprocess.TimeoutExpired("ssh", 10)))), (None, None))
t0 = M.collect("h2", run=runner(0, GOOD))
check("collect without now stamps the clock", t0["t"] > 1e9, True)

d = tempfile.mkdtemp()
open(os.path.join(d, "loadavg"), "w").write("2.00 1.00 1.00 1/9 5\n")
open(os.path.join(d, "meminfo"), "w").write("MemTotal: 4194304 kB\nMemAvailable: 1048576 kB\n")
check("local_sample reads a proc tree", M.local_sample(d, ncpu=4), {"load1": 2.0, "ncpu": 4, "free_mb": 1024, "total_mb": 4096})
check("local_sample: no proc = no numbers; cpu count defaults to the machine's", (M.local_sample(d + "/nope", ncpu=2), bool(M.local_sample(d + "/nope")["ncpu"])), ({**NONE, "ncpu": 2}, True))

# table: pure join
rows = [
    {"name": "up1:a", "state": "live"}, {"name": "up1:b", "state": "live"}, {"name": "up1:c", "state": "dormant"},
    {"name": "zz1:old", "state": "dormant", "asleep": True}, {"name": "zz1: (unreachable)", "state": "dormant", "asleep": True},
    {"name": "zz2:x", "state": "live", "asleep": True},
]
stats = {"up1": {**NONE, "load1": 1.5, "ncpu": 4, "free_mb": 2048, "total_mb": 4096, "t": 90.0}, "zz1": {**NONE, "load1": 0.1, "t": 40.0}}
loc = lambda h: "linux/" + h
tb = M.table("me", "linux/me", 3, ["up1", "zz1", "new1", "empty1", "zz2"], rows, {"up1": 1, "zz1": 1, "empty1": 1, "zz2": 1}, loc, now=100.0, local={**NONE, "load1": 0.2}, stats=stats)
by = {r["host"]: r for r in tb["hosts"]}
check("this machine is first, up, with its agent count and a fresh sample", (tb["hosts"][0]["host"], by["me"]["state"], by["me"]["agents"], by["me"]["load1"], by["me"]["sample_age_s"]), ("me", "up", 3, 0.2, 0))
check("an answering host: up, live agents counted (dormant ones not), sample age", (by["up1"]["state"], by["up1"]["agents"], by["up1"]["load1"], by["up1"]["sample_age_s"], by["up1"]["loc"]), ("up", 2, 1.5, 10, "linux/up1"))
check("an unreachable host is asleep, 0 agents, keeps its last sample", (by["zz1"]["state"], by["zz1"]["agents"], by["zz1"]["load1"], by["zz1"]["sample_age_s"]), ("asleep", 0, 0.1, 60))
check("never polled = unknown, no sample", (by["new1"]["state"], by["new1"]["agents"], by["new1"]["sample_age_s"], by["new1"]["load1"]), ("unknown", 0, None, None))
check("answered with no rows at all = up with 0 agents", (by["empty1"]["state"], by["empty1"]["agents"]), ("up", 0))
check("a live row of a host marked asleep is not counted", (by["zz2"]["state"], by["zz2"]["agents"]), ("up", 0))
tb = M.table("me", "linux/me", 0, ["h2"], [], {}, loc)
check("defaults: real clock, this machine sampled from /proc, the module's own samples", (tb["t"] > 1e9, tb["hosts"][0]["state"], tb["hosts"][1]["state"]), (True, "up", "unknown"))

# the app: view, route, tab, SPA path
app._remote_hosts = lambda: ["h1"]
app._host_loc = lambda h: "linux/" + h
with R._REMOTE_LOCK:
    R._REMOTE["rows"] = [{"name": "h1:a", "state": "live"}]; R._REMOTE["host_t"] = {"h1": 1.0}
v = app.machines_view(now=50.0)
check("machines_view: this machine then each polled host, from the held rows", ([h["host"] for h in v["hosts"]][1:], v["hosts"][1]["agents"], v["hosts"][1]["state"]), (["h1"], 1, "up"))
check("/machines is a client-routed path and the page has the tab, panel and route", (bool(app.SPA_PATH_RE.fullmatch("/machines")), 'data-t="machines"' in app._PAGE_FILE, '<main id="machines" hidden>' in app._PAGE_FILE, '"/api/machines"' in app._PAGE_FILE), (True,) * 4)
check("the page lists the panel before profiles and the show() hook", ('"templates","machines","profiles"' in app._PAGE_FILE, 'if(t==="machines")loadMachines();' in app._PAGE_FILE), (True, True))

# the round: each answering host is sampled once; a sleeping host and a direct (non-round) call are not
sampled = []
M_collect = M.collect
M.collect = lambda h, *a, **k: sampled.append(h)
R._remote_hosts = lambda: ["ok1", "dead1"]
R._remote_both_host = lambda h: [{"name": f"{h}: (unreachable)"}] if h == "dead1" else [{"name": f"{h}:a"}]
R._remote_rows_host = lambda h: [{"name": f"{h}:a"}]
R._ROUND["both"] = True
R._remote_rows_once()
check("a round samples the host that answered, not the one that did not", sampled, ["ok1"])
sampled.clear(); R._ROUND["both"] = False
R._remote_rows_once()
check("a direct (non-round) read samples nobody", sampled, [])
M.collect = M_collect
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
