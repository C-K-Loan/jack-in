#!/usr/bin/env python3
"""The agent list's context-size column: `cct ls --json --active` carries `context_tokens` per LIVE row only when cct knows it (read from the transcript's last usage). The dash caches it with the
queued counts (one `cct ls` per LSQ_TTL_S), serves 0 for an agent whose size is unknown or whose cct is older (no field), and puts it on the recent-chats rows and the chat poll."""
from _page import page_source
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:90} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
def fake(stdout, rc=0):
    return lambda *a, **k: types.SimpleNamespace(returncode=rc, stdout=stdout)
real = subprocess.run
try:
    live = [{"name": "big", "queued": 2, "context_tokens": 142387}, {"name": "fresh"}, {"name": "zero", "context_tokens": 0}, {"name": "bad", "context_tokens": "9"}, "junk", {"context_tokens": 5}]
    subprocess.run = fake(json.dumps({"live": live}))
    app._lsq_refresh()
    check("a live row with context_tokens is cached; unknown / zero / non-int / nameless rows are not", app._LSQ["x"], {"big": 142387})
    check("the queued counts still come from the same call", app._LSQ["m"], {"big": 2})
    app._LSQ["t"] = 0.0   # a STALE cache: agent_ctx still starts nothing (only agent_queued refreshes)
    subprocess.run = lambda *a, **k: (_ for _ in ()).throw(AssertionError("agent_ctx ran a subprocess"))
    check("agent_ctx serves the cache, 0 for an unknown agent", (app.agent_ctx("big"), app.agent_ctx("fresh")), (142387, 0))
    subprocess.run = fake("", rc=1)
    app._lsq_refresh()
    check("a failing `cct ls` empties both maps (never a stale size)", (app._LSQ["m"], app._LSQ["x"]), ({}, {}))
    subprocess.run = fake("[1]")
    app._lsq_refresh()
    check("a malformed answer empties both maps", (app._LSQ["m"], app._LSQ["x"]), ({}, {}))
finally:
    subprocess.run = real
html = page_source()
check("the chat strip and the recent row render the figure (ctxTxt, dkctx, j.ctx / x.ctx)", all(t in html for t in ("function ctxTxt(", 'class="dkctx"', "ctxTxt(j.ctx)", "ctxTxt(x.ctx)")))
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
