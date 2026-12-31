#!/usr/bin/env python3
"""Opus dash review F10: profiles_view rebuilds the remote hosts in parallel under a lock (two tabs = one round of ssh builds), and opening one file (rebuild=False) never starts an ssh build."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:86} -> {got!r}"[:200] + ("" if ok else f"   expected {want!r}"))
calls = []
def fake_remote(h, mode, path=""):
    calls.append((h, mode))
    try: both.wait(); met.append(h)          # passes only when the other host's build is inside too
    except threading.BrokenBarrierError: pass
    return {"host": h, "paths": []}
both = threading.Barrier(2, timeout=5); met = []
app._prof_remote = fake_remote
app._remote_hosts = lambda: ["h1", "h2"]
app.dashprofiles.local_inputs = lambda: ({}, {}, None, [])
app.dashprofiles.build = lambda *a, **k: {"host": "me", "paths": []}
app._prof_rows = lambda h: []
app._PROF.update(t=0.0, v=None, host_t={}, hosts={})
ths = [threading.Thread(target=app.profiles_view) for _ in range(2)]
[t.start() for t in ths]; [t.join() for t in ths]
check("two tabs at once: each host built once", sorted(calls), [("h1", "build"), ("h2", "build")])
check("the two hosts were built side by side (each was inside its build at the same moment)", sorted(met), ["h1", "h2"])
calls.clear(); app._PROF.update(t=0.0, host_t={}, hosts={})
pv = app.profiles_view(rebuild=False)
check("rebuild=False with nothing cached: no ssh, only the local host", (calls, [h["host"] for h in pv["hosts"]]), ([], ["me"]))
app.profiles_view(); calls.clear(); app._PROF["host_t"] = {"h1": 0, "h2": 0}
pv = app.profiles_view(rebuild=False)
check("rebuild=False with stale cache: no ssh, cached hosts still served", (calls, [h["host"] for h in pv["hosts"]]), ([], ["me", "h1", "h2"]))
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
