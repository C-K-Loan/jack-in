#!/usr/bin/env python3
"""CPU + RAM per org/fleet (dash/procusage.py + the app's sampler): a FAKE /proc tree in a temp dir. Org by cwd under ~/Agent/<folder>; else by the tmux pane's agent
(an agent that cd'd to /tmp); else the parent's org; else 'other'. CPU = tick delta / elapsed (percent of one core) keyed by (pid, start time) so a reused pid never counts; the
first pass has no baseline (None, never a wrong number). RAM = summed RSS. comm with spaces/parentheses parses. Fleets come through the pane. /api/disk carries `proc`; the
panel shows it; CCT_DASH_PROC_SAMPLE=0 is honoured in main()'s source."""
import _bootstrap  # isolate the host profile/DB before importing the app
import http.server, json, os, sys, tempfile, threading, urllib.request
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app, procusage
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
P = tempfile.mkdtemp(); PG = procusage.PAGE; CK = procusage.CLK
def proc(pid, ppid, cwd, ticks, rss_pages, start=100, comm="x"):
    d = os.path.join(P, str(pid)); os.makedirs(d, exist_ok=True)
    f = ["S", str(ppid)] + ["0"] * 9 + [str(ticks), "0", "0", "0", "20", "0", "1", "0", str(start), "0", str(rss_pages)]
    open(os.path.join(d, "stat"), "w").write(f"{pid} ({comm}) " + " ".join(f))
    try: os.unlink(os.path.join(d, "cwd"))
    except OSError: pass
    if cwd: os.symlink(cwd, os.path.join(d, "cwd"))
AR = "/home/u/Agent"
proc(1, 0, "/", 0, 1)                                        # init: other
proc(10, 1, f"{AR}/alpha/proj", 0, 100, comm="a b) (c")      # cwd in org folder alpha (comm with spaces + parens)
proc(11, 10, "/tmp", 0, 50)                                  # child cd'd to /tmp: inherits alpha
proc(20, 1, "/tmp", 0, 10)                                   # a tmux pane process of agent bravo-1, cwd outside ~/Agent
proc(21, 20, "/tmp/scratch", 5 * CK, 20)                  # its child: org + fleet through the pane
proc(30, 1, "/var/lib", 0, 5)                                # unrelated
proc(40, 1, f"{AR}/zzz-folder-not-in-orgs/p", 0, 7)          # folder unknown to orgs.json keeps its own name
OTH = {50: ("chrome", 100), 51: ("chrome", 40), 52: ("gnome-shell", 200), 53: ("Xorg", 30), 54: ("sshd", 5), 55: ("kworker/0:1", 1), 56: ("tiny", 1)}
for pid, (c, rp) in OTH.items(): proc(pid, 1, "/var/lib", 0, rp, comm=c)
snap = procusage.snapshot(P)
check("snapshot reads ppid, ticks, rss (pages*PAGE), start and cwd; comm with spaces/parens parses", (snap[10]["ppid"], snap[10]["rss"], snap[10]["start"], snap[10]["cwd"]), (1, 100 * PG, 100, f"{AR}/alpha/proj"))
w = procusage.attribute(snap, AR, {"alpha": "Alpha Org"}, {20: "Bravo Org"})
check("org by cwd (folder -> orgs.json name), child with cwd /tmp inherits it", (w[10], w[11]), ("Alpha Org", "Alpha Org"))
check("outside ~/Agent: the tmux pane's agent org, and the pane's child with a scratch cwd", (w[20], w[21]), ("Bravo Org", "Bravo Org"))
check("unrelated process -> other; unknown folder keeps its own name", (w[30], w[40]), ("other", "zzz-folder-not-in-orgs"))
check("a cwd-less process (permission denied) inherits through its parent, never crashes", procusage.attribute({5: {"ppid": 10, "cwd": ""}, 10: snap[10]}, AR, {}, {})[5], "alpha")
_ts = {7: {"ppid": 1, "cwd": f"{AR}/alpha/proj", "comm": "tmux: server"}, 8: {"ppid": 7, "cwd": f"{AR}/bravo/p", "comm": "bash"}, 9: {"ppid": 1, "cwd": f"{AR}/alpha/proj", "comm": "tmux"}}
check("the shared tmux server is its own 'shared' group, not the org where it started; a process under no pane still follows cwd", [procusage.attribute(_ts, AR, {}, {})[k] for k in (7, 8, 9)], ["shared", "bravo", "alpha"])
_pn = {20: {"ppid": 7, "cwd": f"{AR}/alpha/proj", "comm": "claude"}, 21: {"ppid": 20, "cwd": f"{AR}/bravo/p", "comm": "node"}}
check("pane ancestry beats cwd: a child of an agent pane stays in that agent's org even with another org's cwd", procusage.attribute({**_ts, **_pn}, AR, {}, {20: "Pane Org"})[21], "Pane Org")
_r = procusage.rollup({7: {"cpu": 1.0, "rss": 10}, 9: {"cpu": 0.0, "rss": 5}}, {7: "shared", 9: "alpha"}, {7: _ts[7], 9: _ts[9]})
check("rollup: 'shared' lists its process names like 'other', an org does not", ([c["comm"] for c in _r["shared"]["top"]], "top" in _r["alpha"]), (["tmux: server"], False))
check("a ppid cycle terminates", procusage.attribute({1: {"ppid": 2, "cwd": ""}, 2: {"ppid": 1, "cwd": ""}}, AR, {}, {}), {1: "other", 2: "other"})
t = [0.0]; sm = procusage.Sampler(P, clock=lambda: t[0])
_, per0 = sm.sample()
check("first pass: no baseline -> cpu None (not a wrong number), rss is there", (per0[10]["cpu"], per0[10]["rss"]), (None, 100 * PG))
proc(10, 1, f"{AR}/alpha/proj", 3 * CK, 100, comm="a b) (c"); proc(11, 10, "/tmp", CK, 50)   # +3 s and +1 s of CPU
proc(21, 20, "/tmp/scratch", 8 * CK, 20, start=999)          # same pid, NEW start time: a reused pid; +3 s of ticks vs the old process must NOT count
for pid, tk in {50: 4, 51: 2, 52: 3, 53: 1, 54: 0, 55: 0, 56: 0}.items(): proc(pid, 1, "/var/lib", tk * CK, OTH[pid][1], comm=OTH[pid][0])   # seconds of CPU over the next 10 s
t[0] = 10.0
snap2, per = sm.sample()
check("cpu = ticks delta / CLK / elapsed in percent of one core (3 s over 10 s = 30%, 1 s = 10%)", (round(per[10]["cpu"], 2), round(per[11]["cpu"], 2)), (30.0, 10.0))
check("a reused pid (new start time) contributes 0, not a bogus delta", per[21]["cpu"], 0.0)
roll = procusage.rollup(per, procusage.attribute(snap2, AR, {"alpha": "Alpha Org"}, {20: "Bravo Org"}))
check("rollup sums per org: cpu 40%, rss 150 pages, 2 procs for Alpha", (roll["Alpha Org"]["cpu"], roll["Alpha Org"]["rss"], roll["Alpha Org"]["procs"]), (40.0, 150 * PG, 2))
top = procusage.rollup(per, procusage.attribute(snap2, AR, {"alpha": "Alpha Org"}, {20: "Bravo Org"}), snap2)["other"]["top"]
check("other: its top 5 process NAMES, summed per name (both chromes = 60%), biggest CPU first, never a pid", ([(c["comm"], c["cpu"], c["procs"]) for c in top], any("pid" in c for c in top)), ([("chrome", 60.0, 2), ("gnome-shell", 30.0, 1), ("Xorg", 10.0, 1), ("x", 0.0, 2), ("sshd", 0.0, 1)], False))
check("other: a group without `snap` (or an org) carries no `top`", ("top" in procusage.rollup(per, {10: "g"})["g"], "top" in roll["Alpha Org"]), (False, False))
check("rollup: the first-pass group stays None", procusage.rollup(per0, {10: "g"})["g"]["cpu"], None)
# the app's pass: rows give pane -> org and fleet
app.AGENT_ROOT = AR; app._disk_folder_orgs = lambda: {"alpha": "Alpha Org"}
app._PROC.update(at=None, orgs={}, fleets={}, hist={}, peak={}); app.PROC_FILE = os.path.join(P, "proc.json")
rows = [{"name": "bravo-1", "org": "Bravo Org", "fleet": "bravo-fleet"}, {"name": "ghost", "org": "X"}]
t[0] = 20.0; sm2 = procusage.Sampler(P, clock=lambda: t[0])
app.proc_pass(sm2, rows, {"bravo-1": {"pid": 20}, "ghost": {"pid": 0}, "nonrow": {"pid": 30}}, now=1000)
t[0] = 30.0; proc(10, 1, f"{AR}/alpha/proj", 6 * CK, 100, comm="a b) (c")
app.proc_pass(sm2, rows, {"bravo-1": {"pid": 20}}, now=1010)
v = app.proc_view(1015)
check("app pass: orgs and fleets filled, fleet only through the pane (no 'other' fleet), age counted", (sorted(v["orgs"]), sorted(v["fleets"]), v["age_s"]), (["Alpha Org", "Bravo Org", "other", "zzz-folder-not-in-orgs"], ["bravo-fleet"], 5))
check("the app pass hands `snap` over: other carries its top names, orgs do not", ("top" in v["orgs"]["other"], any("top" in v["orgs"][o] for o in v["orgs"] if o != "other")), (True, False))
check("the second pass has numbers, history holds one point per measured pass, peaks are kept", (v["orgs"]["Alpha Org"]["cpu"], len(v["hist"]["Alpha Org"]), v["peak"]["Alpha Org"]["cpu"]), (30.0, 1, 30.0))
app.proc_save(); check("peaks are saved atomically (no tmp left)", (json.load(open(app.PROC_FILE))["peak"]["Alpha Org"]["rss"] > 0, [f for f in os.listdir(P) if f.startswith("proc.json.tmp")]), (True, []))
app.PROC_KEEP = 3
for i in range(6): t[0] += 10; app.proc_pass(sm2, rows, {}, now=1100 + i)
check("history is bounded (one hour of minutes in production)", len(app.proc_view(2000)["hist"]["Alpha Org"]), 3)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
j = json.loads(urllib.request.urlopen(B + "/api/disk", timeout=30).read())
check("/api/disk carries `proc` next to the disk rows", ("orgs" in j, sorted(j["proc"])[:3], "Alpha Org" in j["proc"]["orgs"]), (True, ["age_s", "at", "cg"], True))
html = urllib.request.urlopen(B + "/state", timeout=30).read().decode()
check("the /state page has the CPU and RAM block and draws it", ('id="procp"' in html, "drawProc(dj.proc)" in html), (True, True))
src = open(os.path.join(HERE, "app.py")).read()
check("the sampler thread is behind CCT_DASH_PROC_SAMPLE and only starts where the disk thread does (the dash host)", ('CCT_DASH_PROC_SAMPLE", "1") != "0"' in src, src.index("proc_loop, daemon") > src.index("disk_loop, daemon")), (True, True))
srv.shutdown()
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
