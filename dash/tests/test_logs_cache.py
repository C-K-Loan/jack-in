#!/usr/bin/env python3
"""M19 item 5: /api/logs took 1.4 s on a busy host because every request rebuilt 30000 events + the whole summary and re-encoded 1.2 MB. Now: (1) the snapshot is memoized (30 s TTL)
keyed on the sources (bus / identity / comm files, the DB files, the state ring) so any real change shows at once; (2) a DB bus row is converted once (per host+seq); (3) the encoded body is
reused per snapshot."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import logs
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:200] + ("" if ok else f"   expected {want!r}"))
tmp = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
def row(k): return json.dumps({"ts": "2026-11-21T06:%02d:%02dZ" % (k // 60 % 60, k % 60), "from": "x", "to": f"t{k}", "kind": "send", "text": f"m{k}"}) + "\n"
tmp.write("".join(row(k) for k in range(20000))); tmp.close()
logs.BUS = tmp.name; logs._bus.update(off=0, size=0, ev=[]); logs.IDJ = logs.COMM = tmp.name + ".none"; logs._snap.clear()
t = time.time(); a = logs.snapshot(); cold = time.time() - t
t = time.time(); b = logs.snapshot(); warm = time.time() - t
check("a repeat request inside the TTL returns the SAME snapshot object", a is b)
check("...and costs under 5 ms (cold was %.0f ms)" % (cold * 1000), warm < 0.005)
with open(tmp.name, "a") as fh:
    fh.write(row(20001))
c = logs.snapshot()
check("a new bus row shows at once (the source changed), not after the TTL", (c is not a, c["total"] == a["total"] + 1), (True, True))
logs.STATE_RING = [{"ts": "2026-11-21T07:00:00Z", "name": "z", "old": "idle", "new": "working", "text": ""}]
d = logs.snapshot()
check("a new state-ring entry shows at once", d is not c and d["total"] == c["total"] + 1, True)
logs._snap["v"] = (logs._snap["v"][0], time.time() - 31, logs._snap["v"][2])
check("past the TTL it is rebuilt (the 24 h delivery counts age)", logs.snapshot() is not d, True)
check("the output is the same shape as before", sorted(d) == sorted(["generated", "total", "kinds", "delivery_all_loaded", "delivery_last_24h", "sources", "gaps", "events"]), True)
# DB rows: converted once per (host, seq)
rows = [{"bus_host": "h", "bus_seq": k, "ts": "2026-11-21T06:00:%02dZ" % k, "from": "x", "to": "y", "kind": "send", "text": "t"} for k in range(30)]
logs._evc.clear()
e1 = logs._db_events(rows); e2 = logs._db_events(rows + [dict(rows[0], bus_seq=99)])
check("a DB row is converted once: the same event object comes back the next time", all(e2[k] is e1[k] for k in range(30)), True)
check("a new row is converted; a row that left the window is forgotten", (len(e2), len(logs._evc)), (31, 31))
e3 = logs._db_events(rows[:5])
check("the cache follows the window (no unbounded growth)", len(logs._evc), 5)
# the HTTP route never builds inline (cold build took 48 s on a busy user while the dash was starting): placeholder, then stale-while-revalidate, prewarmed in the background
import threading as _th
def wait_built(pred, secs=15):
    t = time.time()
    while time.time() - t < secs:
        if pred(): return True
        time.sleep(0.05)
    return False
logs._snap.clear(); logs._bg["running"] = False
real_snapshot_inner = logs._snapshot
release = _th.Event(); built = []
def slow(limit):
    release.wait(30); v = real_snapshot_inner(limit); built.append(1); return v
logs._snapshot = slow
first = logs.snapshot_nowait()
check("cold: snapshot_nowait answers with a building placeholder while the build is still held", (built, first.get("building"), first["events"], sorted(first)[:3]), ([], True, [], ["building", "delivery_all_loaded", "delivery_last_24h"]))
release.set()
check("...and the build finishes in the background", wait_built(lambda: logs._snap.get("v") is not None), True)
ready = logs.snapshot_nowait()
check("then the real snapshot is served (no building flag, events present)", (ready.get("building"), len(ready["events"]) > 0), (None, True))
with open(tmp.name, "a") as fh:
    fh.write(row(20002))
release.clear(); built.clear(); stale = logs.snapshot_nowait()
check("a change: the OLD snapshot is served while the rebuild is still held (stale-while-revalidate)", (built, stale is ready), ([], True))
release.set()
check("...and the next answer has the new row", wait_built(lambda: logs.snapshot_nowait() is not ready and logs.snapshot_nowait()["total"] == ready["total"] + 1), True)
n0 = _th.active_count(); [logs.snapshot_nowait() for _ in range(20)]
check("20 rapid calls start at most one build thread at a time", _th.active_count() - n0 <= 1, True)
logs._snapshot = real_snapshot_inner
real_inner2 = logs._snapshot
def boom(limit): raise RuntimeError("bus unreadable")
logs._snap.clear(); logs._bg["running"] = False; logs._snapshot = boom
b1 = logs.snapshot_nowait(); time.sleep(0.5)
check("a failing build leaves the placeholder (no crash, no stuck 'running' flag)", (b1.get("building"), logs._bg["running"]), (True, False))
logs._snapshot = real_inner2

# the HTTP route itself (a missing module-level name here took /api/logs down on main after #358 merged: unit tests only called logs.snapshot())
import http.client, http.server, threading
import app
app.dashlogs = logs
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
def get(**h):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20); c.request("GET", "/api/logs", headers=h); r = c.getresponse(); return r.status, r.read()
logs._snap.clear(); logs._bg["running"] = False
st, b1 = get()
check("GET /api/logs on a cold dash answers 200 at once with building:true", (st, json.loads(b1).get("building")), (200, True))
wait_built(lambda: not json.loads(get()[1]).get("building"))
st, b1 = get(); st2, b2 = get()
check("GET /api/logs answers 200 with the snapshot JSON, twice (second from the encoded-body cache)", (st, st2, json.loads(b1)["total"] > 0, b1 == b2), (200, 200, True, True))
os.unlink(tmp.name)
sys.exit(1 if bad else 0)
