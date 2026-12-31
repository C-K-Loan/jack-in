#!/usr/bin/env python3
"""Dash review D2: the remote poll cycle was ONE thread doing everything in a row: `cct db pull` (up to 90 s), one ssh per host for the rows, a second ssh per host for the status files, and
only then one stamp for all hosts. A slow host or a slow pull made every host look stale (the send refusals of #660). Now:
 * the pull runs beside the cycle in its own thread (one at a time); a pull that hangs or fails never holds the rows back
 * the hosts are asked side by side (at most REMOTE_FANOUT at once); each host's rows and stamp are published the moment THAT host answered, so a fast host is fresh while a slow one is still out
 * the finished round is the same as before: rows in host order, an unreachable host's row, a host that left the config gone, status records / reports / ok set per host
 * the byte counters stay exact with several threads.
The ssh and the pull are fakes with real delays; the numbers printed are wall-clock times of one cycle, the old serial order (replayed with the same fakes) against the new one."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os; os.environ["CCT_DB_PRIMARY"] = "replica-test"   # these checks are about a REPLICA pulling; on the primary host (the gate host) the dash skips the pull
import gzip, json, os, subprocess, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
app.srv_machines.collect = lambda h, *a, **k: None   # the Machines tab's load sample is one more command per round (tested in test_machines_view.py); these checks count the round's own ssh calls
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])
DELAY = {}; DOWN = set(); PULL_S = [0.0]; LOG = []; NOW = {"n": 0, "max": 0}; SEEN = {}; LK = threading.Lock(); real_sleep = time.sleep
def top(h): return json.dumps([{"kind": "live", "name": f"agent-{h}", "engine": "claude", "state": "idle", "age": "1h"}, {"kind": "dormant", "name": f"old-{h}", "engine": "claude"}])
def stat(h): return gzip.compress(json.dumps({"keys": ["a/x.json", "r/fleet.json"], "new": {"a/x.json": ["t1", json.dumps({"session_name": f"agent-{h}", "state": "working"})], "r/fleet.json": ["t2", json.dumps({"fleet": "fleet", "host": h})]}}).encode())
TOPFAIL = set()
def fake_run(argv, **kw):
    if argv[0] == "ssh":
        h, kind = argv[-2], ("both" if "to_bytes" in argv[-1] else "stat" if "input" in kw else "top")   # both: the poll round's ONE call per host (rows + status files)
        with LK: NOW["n"] += 1; NOW["max"] = max(NOW["max"], NOW["n"]); LOG.append((kind, h))
        try:
            real_sleep(DELAY.get(h, 0.02))
            if kind in ("top", "both") and h == "slow": SEEN["at_slow"] = (sorted(r["name"] for r in app._REMOTE["rows"]), dict(app._REMOTE["host_t"]))
            if h in DOWN: return subprocess.CompletedProcess(argv, 255, b"", b"")
            if h in TOPFAIL and kind != "stat": return subprocess.CompletedProcess(argv, 0, (1).to_bytes(4, "big") + b"!" + stat(h), b"") if kind == "both" else subprocess.CompletedProcess(argv, 1, b"", b"")
            tz = gzip.compress(top(h).encode())
            return subprocess.CompletedProcess(argv, 0, {"top": tz, "stat": stat(h), "both": len(tz).to_bytes(4, "big") + tz + stat(h)}[kind], b"")
        finally:
            with LK: NOW["n"] -= 1
    if argv[1:3] == ["db", "pull"]:
        LOG.append(("pull", "")); real_sleep(abs(PULL_S[0]))
        if PULL_S[0] < 0: raise subprocess.TimeoutExpired(argv, 90)
        return subprocess.CompletedProcess(argv, 0, b"", b"")
    raise AssertionError(argv)
app.subprocess.run = fake_run
HOSTS = ["a", "b", "slow", "c"]
app._remote_hosts = lambda: list(HOSTS)
app.statusdb.rows = lambda: None
app.reportdb.config = lambda *a, **k: ("x", True)
app.resolve_org = lambda row: ("org", "", "")
class Stop(Exception): pass
def one_cycle():
    """The real remote_loop, exactly one round."""
    app._REMOTE.update(rows=[], t=0.0, pull_t=0.0, host_t={}); app._RSTAT.update(t=0.0, hosts={}, ok=set(), reports={}); app.VIEW["t"] = time.time() + 10**6; LOG.clear(); SEEN.clear(); NOW.update(n=0, max=0)
    def sleep(n): raise Stop
    app.time.sleep = sleep; t0 = time.time()
    try: app.remote_loop()
    except Stop: pass
    finally: app.time.sleep = real_sleep
    return t0, time.time() - t0
def old_cycle():
    """What the loop did before D2, replayed with the same fakes: the pull first, then every host's rows one after the other, then one stamp, then every host's status."""
    t0 = time.time(); fake_run(["cct", "db", "pull"]); rows = []
    for h in HOSTS: rows += app._remote_rows_host(h)
    stamp = time.time() - t0
    for h in HOSTS: app._remote_status_host(h)
    return stamp, time.time() - t0

# ---- 1 the numbers: a 3 s pull, three hosts at 0.1 s per ssh, one at 1.2 s
DELAY.update(a=0.1, b=0.1, c=0.1, slow=1.2); PULL_S[0] = 3.0
old_stamp, old_total = old_cycle()
t0, total = one_cycle()
ht = app._REMOTE["host_t"]; fast = max(ht[h] - t0 for h in "abc"); slow = ht["slow"] - t0; rows_done = app._REMOTE["t"] - t0
print(f"     one cycle, 4 hosts (3 x 0.1 s, 1 x 1.2 s per ssh), db pull 3.0 s:  before {old_stamp:.2f} s until ANY host is stamped, {old_total:.2f} s for the cycle;  "
      f"after {fast:.2f} s until the 3 fast hosts are stamped, {slow:.2f} s the slow one, {total:.2f} s for the cycle")
check(f"1 the fast hosts are fresh after {fast:.2f} s (before: {old_stamp:.2f} s, behind the pull and the slow host)", fast < 0.6 and old_stamp > 4.4, (fast, old_stamp))
check("1 while the slow host was still out, the fast hosts' rows were already on the dash and stamped", SEEN["at_slow"][0] == ["a:agent-a", "a:old-a", "b:agent-b", "b:old-b", "c:agent-c", "c:old-c"] and set(SEEN["at_slow"][1]) == {"a", "b", "c"}, SEEN.get("at_slow"))
check(f"1 the whole cycle takes {total:.2f} s (before {old_total:.2f} s): it no longer waits for the pull, and hosts no longer queue behind each other", total < 1.9 and old_total > 5.8 and 1.1 < slow < 1.8, (total, old_total, slow))
check("1 the finished round: rows in HOST order, every host stamped, the round stamped", [r["name"] for r in app._REMOTE["rows"]] == [f"{h}:{n}-{h}" for h in HOSTS for n in ("agent", "old")] and set(ht) == set(HOSTS) and 1.1 < rows_done < 1.9, [r["name"] for r in app._REMOTE["rows"]])
check("1 the status round: every host's records and reports, all four in the ok set", app._RSTAT["ok"] == set(HOSTS) and app._RSTAT["hosts"]["slow"] == [{"session_name": "agent-slow", "state": "working"}] and app._RSTAT["reports"]["c"] == {"fleet": {"fleet": "fleet", "host": "c"}} and app._RSTAT["t"] > 0, app._RSTAT)
check("1 one pull and ONE ssh per host for rows + status files (it was two per host)", sorted(LOG) == sorted([("pull", "")] + [("both", h) for h in HOSTS]) and NOW["max"] == 4, (sorted(LOG), NOW))
print(f"     ssh calls per poll round, 4 hosts: before 8 (rows + status, each host), after {sum(1 for k, _ in LOG if k != 'pull')}; the slow host is waited for once, not twice: cycle {total:.2f} s")
check("1 the pull was still running when the cycle ended, and a second one is not started beside it", app._PULL["th"].is_alive() and app._pull_start() is False, "")
app._PULL["th"].join(5)
check("1 ... once it ended the next one may start", not app._PULL["th"].is_alive() and app._pull_start() is True and (app._PULL["th"].join(5) or True), "")

# ---- 2 a pull that hangs or fails; a host that is down; a host that left
DELAY.update(a=0.02, b=0.02, c=0.02, slow=0.02); PULL_S[0] = -0.3; DOWN.add("b"); app._RTOP.clear(); app._RFILES.clear()
t0, total = one_cycle(); app._PULL["th"].join(5)
names = [r["name"] for r in app._REMOTE["rows"]]
check("2 a pull that times out costs the cycle nothing; the host that is down has its 'unreachable' row in its place and is stamped (the answer is fresh)", total < 1.0 and names == ["a:agent-a", "a:old-a", "b: (unreachable)", "slow:agent-slow", "slow:old-slow", "c:agent-c", "c:old-c"]
      and "b" in app._REMOTE["host_t"], (total, names))
check("2 ... and it is missing from the status round's ok set, the others are there", app._RSTAT["ok"] == {"a", "slow", "c"} and "b" not in app._RSTAT["hosts"] and "b" not in app._RSTAT["reports"], app._RSTAT["ok"])
DOWN.clear(); PULL_S[0] = 0.0; HOSTS[:] = ["a", "c"]
one_cycle(); app._PULL["th"].join(5)
check("2 a host that left the config: its rows and its stamp are gone after the next round", [r["name"] for r in app._REMOTE["rows"]] == ["a:agent-a", "a:old-a", "c:agent-c", "c:old-c"] and set(app._REMOTE["host_t"]) == {"a", "c"}, app._REMOTE["host_t"])
app._remote_both_host_real = app._remote_both_host   # (the poll round reads a host through this one call now)
def boom(h):
    if h == "c": raise RuntimeError("bug")
    return app._remote_both_host_real(h)
app._remote_both_host = boom; one_cycle(); app._PULL["th"].join(5); app._remote_both_host = app._remote_both_host_real
check("2 an unexpected error for one host does not take the other host's rows down", [r["name"] for r in app._REMOTE["rows"]] == ["a:agent-a", "a:old-a"], app._REMOTE["rows"])

# ---- 2b the one call, piece by piece
DOWN.clear(); PULL_S[0] = 0.0; HOSTS[:] = ["a", "b", "c"]; app._RTOP.clear(); app._RFILES.clear(); DOWN.add("b"); TOPFAIL.add("c")
one_cycle(); app._PULL["th"].join(5)
check("2b a host that is down: its one call failed, so the status round asks it once more by itself (as before) and it stays out of the ok set", sorted(LOG) == sorted([("pull", ""), ("both", "a"), ("both", "b"), ("stat", "b"), ("both", "c")]) and "b" not in app._RSTAT["ok"], sorted(LOG))
check("2b `cct top` failing over there: that host's row is 'unreachable', but its status files still arrived in the same call", all(r["state"] != "live" for r in app._REMOTE["rows"] if r["name"].startswith("c:")) and any(r["name"].startswith("c:") for r in app._REMOTE["rows"]) and "c" in app._RSTAT["ok"] and app._RSTAT["hosts"]["c"] == [{"session_name": "agent-c", "state": "working"}], (app._REMOTE["rows"], app._RSTAT["ok"]))
DOWN.clear(); TOPFAIL.clear(); one_cycle(); app._PULL["th"].join(5); b1 = dict(app.SSH_BYTES); one_cycle(); app._PULL["th"].join(5)
check("2b nothing is left over between rounds, and a direct call (a test, the send-time probe) still reads the rows alone", app._STAT_READY == {} and app._ROUND["both"] is False and (LOG.clear() or app._remote_rows_once()) and sorted(LOG) == [("top", "a"), ("top", "b"), ("top", "c")] and app._STAT_READY == {}, (LOG, app._STAT_READY))
junk = {"cut": (9).to_bytes(4, "big") + b"abc", "short": b"\x00\x00", "empty": b"", "nostat": (1).to_bytes(4, "big") + b"="}
real_fake = fake_run
for label, body in junk.items():
    app.subprocess.run = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, body, b"")
    app._STAT_READY.clear(); rows = app._remote_both_host("a")
    check(f"2b a damaged combined answer ({label}): the host counts as 'did not answer' for this round (no live row from it) and no status is taken from it",
          rows and all(r["state"] != "live" for r in rows) and "a" not in app._STAT_READY, (rows, app._STAT_READY))
app.subprocess.run = real_fake

# ---- 3 many hosts: bounded, exact counters
HOSTS[:] = [f"h{i:02d}" for i in range(20)]; DELAY.clear(); DELAY.update({h: 0.05 for h in HOSTS}); app._RTOP.clear(); app._RFILES.clear(); b0 = dict(app.SSH_BYTES)
t0, total = one_cycle(); app._PULL["th"].join(5)
d = {k: app.SSH_BYTES[k] - b0[k] for k in b0}
check(f"3 20 hosts at 0.05 s per ssh: {total:.2f} s (one after the other: 2.0 s), never more than REMOTE_FANOUT ({app.REMOTE_FANOUT}) ssh at once", total < 1.2 and NOW["max"] == app.REMOTE_FANOUT and len(app._REMOTE["rows"]) == 40, (total, NOW))
check("3 the byte counters are exact with 8 threads adding to them", d["calls"] == 20 and d["top"] > 0 and d["stat"] == sum(len(stat(h)) for h in HOSTS) and d["up"] > 0, d)
check("3 a send-time probe of one host (the loop is paused when nobody watches) asks only that host and publishes it the same way", (app._REMOTE.update(rows=[{"name": "h01:stale", "remote": True}, {"name": "h02:keep", "remote": True}], host_t={}) or LOG.clear() or app._refresh_host("h01")) is True
      and LOG == [("top", "h01")] and sorted(r["name"] for r in app._REMOTE["rows"]) == ["h01:agent-h01", "h01:old-h01", "h02:keep"] and set(app._REMOTE["host_t"]) == {"h01"}, (LOG, app._REMOTE["rows"]))
HOSTS[:] = ["solo"]; t0, total = one_cycle(); app._PULL["th"].join(5)
check("3 one host, no hosts: no thread pool needed, same result", [r["name"] for r in app._REMOTE["rows"]] == ["solo:agent-solo", "solo:old-solo"] and (HOSTS.clear() or one_cycle()) and app._REMOTE["rows"] == [] and app._RSTAT["ok"] == set(), app._REMOTE["rows"])
# ---- 4 a host with no status files at all answers "=" on the very first read ("exactly the files you named": none)
HOSTS[:] = ["empty", "a"]; app._RFILES.clear(); real_stat = stat
stat = lambda h: b"=" if h == "empty" else real_stat(h)
st = app._remote_status_once()
check("4 a host without any status file: it answered, so it is in the ok set with no records (was: counted as 'did not answer')", st["ok"] == {"empty", "a"} and st["hosts"]["empty"] == [] and st["reports"]["empty"] == {} and len(st["hosts"]["a"]) == 1, st)
print("FAILED" if bad else "all ok"); sys.exit(1 if bad else 0)
