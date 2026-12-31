#!/usr/bin/env python3
"""cct db pull is the dash's most expensive poll (541 MB RSS, 7.5 s): remote ROWS refresh every REMOTE_POLL_S (30 s)
but the pull runs at most every PULL_POLL_S (120 s), and a failed/slow pull still waits its turn."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os; os.environ["CCT_DB_PRIMARY"] = "replica-test"   # these checks are about a REPLICA pulling; on the primary host (the gate host) the dash skips the pull
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:78} -> {got!r}"[:200] + ("" if ok else f"   expected {want!r}"))
check("rows still refresh every 30 s", app.REMOTE_POLL_S, 30.0)
check("the pull is gated at 120 s", app.PULL_POLL_S, 120.0)
app._REMOTE["pull_t"] = 1000.0
check("119 s after a pull: not due", app._pull_due(1119.0), False)
check("120 s after a pull: due", app._pull_due(1120.0), True)
check("a fresh process pulls at once (real clock)", (app._REMOTE.__setitem__("pull_t", 0.0), app._pull_due(__import__("time").time()))[1], True)

# the real loop on a fake clock: 130 s watched = rows refresh ~4x, the pull runs twice (t=0 and t>=120)
clock = [10_000.0]; pulls = []; rows = []
class Stop(Exception): pass
app.time.time = lambda: clock[0]
def sleep(n):
    th = app._PULL["th"]   # D2: the pull runs in its own thread beside the cycle. This fake clock jumps 30 s in no real time, so let the (instant, fake) pull end first:
    if th is not None: th.join(5)   # in real life a pull has 30 s of real time per cycle, and one still running when the next is due is skipped on purpose
    clock[0] += n
    if clock[0] > 10_000.0 + 130: raise Stop
app.time.sleep = sleep
app.VIEW["t"] = 10_000.0 + 10**6   # always "watched"
app.reportdb.config = lambda *a, **k: {"x": 1}
app._remote_rows_once = lambda: rows.append(clock[0]) or []
app._remote_status_once = lambda: {}
app.subprocess.run = lambda argv, **kw: pulls.append(clock[0])
app._REMOTE.update(rows=[], t=0.0, pull_t=0.0)
try: app.remote_loop()
except Stop: pass
app._PULL["th"].join(5)
check("the pull never ran inside the cycle's own thread", app._PULL["th"].name, "db-pull")
check("pull runs at t=0 and again >=120 s later, not every 30 s", len(pulls), 2)
check("rows still refreshed every ~30 s (>= 4 cycles in 130 s)", len(rows) >= 4, True)
sys.exit(1 if bad else 0)
