#!/usr/bin/env python3
"""S6 e2e: the codex context figure travels from the REAL rollout capture to the dash row.
The real capture (dash/tests/fixtures/codex-rollout-fake.jsonl, a `codex exec` run against the
fake-model harness on 0.174) is seeded into a real CODEX_HOME sessions tree; cct's own ls field
reader (the real locate ladder -> the real rollout reader) turns its newest token_count event
into the live row's `context_tokens`, and the dash's ls-cache turns that row into agent_ctx —
the figure the recent-chats row and the chat strip render as the ctx column (ctxTxt)."""
import _bootstrap  # noqa: F401  (isolate the host profile/DB before importing the app)
import json, os, subprocess, sys, tempfile, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))                    # dash/
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the repo root: the REAL cct readers
import app
from cct import config, fleet
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:90} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
def fake(stdout, rc=0):
    return lambda *a, **k: types.SimpleNamespace(returncode=rc, stdout=stdout)
real = subprocess.run
try:
    fixture = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "codex-rollout-fake.jsonl")
    with open(fixture, "rb") as fh:
        data = fh.read()
    uuid = json.loads(data.split(b"\n")[0])["payload"]["id"]  # the capture's own session_meta id
    home = tempfile.mkdtemp(prefix="codex-ctx-e2e-")
    rollout = os.path.join(home, "codex", "sessions", "2026", "12", "20", f"rollout-2026-12-20T22-26-25-{uuid}.jsonl")
    os.makedirs(os.path.dirname(rollout))
    with open(rollout, "wb") as fh:
        fh.write(data)
    env = {"HOME": home, "CCT_DIR": os.path.join(home, "cct"), "CCT_CODEX_DIR": os.path.join(home, "codex"),
           "CCT_ROOT": os.path.join(home, "agent"), "CCT_CLAUDE_DIR": os.path.join(home, "claude")}
    cfg = config.Config.from_env(env)
    field = fleet._context_field(cfg, {"engine": "codex", "uuid": uuid})
    check("cct's ls field reads the capture's newest token_count (its last_token_usage prompt) through the real locate ladder", field, {"context_tokens": 111})
    row = {"name": "codex-agent", "engine": "codex", **field}  # the live row cct ls --json emits
    subprocess.run = fake(json.dumps({"schema": 1, "live": [row]}))
    app._lsq_refresh()
    check("the dash caches the codex figure from the same `cct ls` call claude's comes on", app._LSQ["x"], {"codex-agent": 111})
    app._LSQ["t"] = 0.0  # a STALE cache: agent_ctx still starts nothing (agent_queued owns the refresh)
    subprocess.run = lambda *a, **k: (_ for _ in ()).throw(AssertionError("agent_ctx ran a subprocess"))
    check("agent_ctx serves it: the figure the recent row and the chat strip render", app.agent_ctx("codex-agent"), 111)
finally:
    subprocess.run = real
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
