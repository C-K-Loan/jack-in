#!/usr/bin/env python3
"""The delta stores (_SB /api/state bases, _SS /api/sessions bases) and the gzip cache (_GZ) are shared by every request thread. Under a thread hammer none of them may raise
(next(iter(d)) racing a concurrent pop gave 'dictionary changed size during iteration' = one HTTP 500) and each stays within its bound (SB_KEEP / 8)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import os, sys, threading, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
check = _t.checker("oe")
sys.setswitchinterval(1e-6)   # the GIL hands over every few bytecodes: the race window is hit on purpose
errs, N, T = [], 3000, 16
def fake(base):
    h = types.SimpleNamespace(headers={"X-Delta-Base": base} if base else {}, _extra={}, _etag_over=None)
    return h
def worker(i, store, fn):
    try:
        for n in range(N):
            h = fake('"' + str((i * 7 + n) % 40) + '"')
            app.H._maybe_delta(h, {"i": i, "n": n, "pad": "x" * 20}, store, fn)
            app._gz(b"body-%d-%d" % (i, n % 50))
    except Exception as e:
        errs.append(repr(e))
for store, fn, name in ((app._SB, app.state_delta, "state"), (app._SS, app.sessions_delta, "sessions")):
    errs.clear(); store.clear(); app._GZ.clear()
    ts = [threading.Thread(target=worker, args=(i, store, fn)) for i in range(T)]
    [t.start() for t in ts]; [t.join() for t in ts]
    check(f"{name}: {T} threads x {N} polls: no exception", not errs, errs[:2])
    check(f"{name}: the base store stays within SB_KEEP", len(store) <= app.SB_KEEP, len(store))
    check(f"{name}: the gzip cache stays within 8", len(app._GZ) <= 8, len(app._GZ))
check.finish()