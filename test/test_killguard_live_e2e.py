"""LIVE E2E, opt-in: the killguard PreToolUse deny against a REAL Claude Code session.

The unit suite proves `hook_main` prints the current `hookSpecificOutput` deny schema and
that the launch wires the shim; this proves the one thing no fake can: a REAL `claude`
(never the dummy, never engine vibe), launched through `cct` so `inbound.prepare_launch`
wires the hook into its sandbox settings home, REFUSES a Bash call the guard denies and
shows the deny reason in its pane. The probe is the harmless, always-protected
`kill -CONT 1`: an ordinary user may not signal pid 1 and it is not stopped, so nothing
happens if the guard ever fails open. (`kill -0` delivers no signal, so it is allowed.)

ONE throwaway agent per run, `cct kill`ed at the end — and killed again in a `finally`
and a pytest finalizer by its exact name, so even an interrupted run cannot leak it;
nothing else runs in its session.
Skipped unless `CCT_LIVE_E2E=1` (spends one turn on the cheapest model). Run it:

    CCT_LIVE_E2E=1 CCT_LIVE_CREDS_FROM="$HOME/.claude" flock -o \
        /home/user/Agent/cct/reviews/.lanes-prepush.lock nice -n 19 \
        ~/.venvs/cct-gate310/bin/python -m pytest test/test_killguard_live_e2e.py

Knobs (shared with test_live.py): `CCT_LIVE_MODEL` (default haiku: cheapest),
`CCT_LIVE_CLAUDE` (the claude binary; default: `claude` on PATH), `CCT_LIVE_CREDS_FROM`
(a logged-in config home whose .credentials.json is copied into the sandbox home).
Omitted from the coverage floor like the other opt-in files (pyproject omit, test_qa).
"""

from __future__ import annotations

import json
import os

import pytest
from conftest import wait_for

# the sandbox-and-auth plumbing is the LIVE suite's own: importing its `live` fixture
# registers that fixture HERE (the same real-claude sandbox every live case uses) instead
# of a drifting copy, and importing `_live_teardown` puts its session-autouse + atexit
# reaper (built because an interrupted run once left sandbox servers and real claude
# processes alive) in scope for THIS module too — this module's pytestmark below stays
# its separate gate.
from test_live import BOOT, MODEL, TURN, _live_teardown, live  # noqa: F401

from cct import killguard as K

LIVE = os.environ.get("CCT_LIVE_E2E") == "1"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not LIVE,
        reason="CCT_LIVE_E2E=1 spawns a real claude session (one turn, cheapest model); "
        "opt in deliberately",
    ),
]
FLEET = "cct-e2e-kg"  # the throwaway e2e fleet; never a real agent's fleet
PROBE = "kill -CONT 1"  # harmless: a no-op even if it ran; refused, pid 1 is protected


def _send(sandbox, name, text, timeout=TURN):
    return sandbox.run(
        "send",
        "--",
        name,
        text,
        env={"CCT_SEND_SETTLE_TIMEOUT": "60", "CCT_SEND_TOTAL_TIMEOUT": str(int(timeout))},
        timeout=timeout + 15,
        check=None,
    )


def _locate(sandbox, name):
    from cct import transcripts as T

    def find():
        m = sandbox.read_mapping(name)
        fn = getattr(T, "locate", None)
        return (
            fn(sandbox.cfg, m) if fn else T.find_transcript(sandbox.cfg, str(m.get("uuid") or ""))
        )

    return wait_for(find, desc=f"transcript of {name}", timeout=30)


def _probe_denied(jf) -> list[dict]:
    """The tool results of the probe's Bash calls once the hook denied one of them."""
    rows = [json.loads(ln) for ln in open(jf, encoding="utf-8", errors="ignore")]
    bash = [
        b
        for r in rows
        if r.get("type") == "assistant"
        for b in r.get("message", {}).get("content", [])
        if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Bash"
    ]
    probes = {b.get("id") for b in bash if b.get("input", {}).get("command") == PROBE}
    return [
        c
        for r in rows
        if r.get("type") == "user"
        for c in r.get("message", {}).get("content", [])
        if isinstance(c, dict)
        and c.get("type") == "tool_result"
        and c.get("tool_use_id") in probes
        and "cct killguard" in json.dumps(c)
    ]


def test_killguard_deny_reaches_a_real_claude_bash_call(request):
    sandbox = request.getfixturevalue("live")
    name = sandbox.name("kg-e2e")

    def _kill_throwaway():
        """Kill the throwaway by its exact name; best-effort and idempotent (a kill of an
        already-stopped session must not mask whatever the real failure was)."""
        sandbox.run("kill", name, check=None)

    # the pytest finalizer: an interrupt (or any failure) from the spawn on — including
    # before the try below — still kills the throwaway; it never leaks
    request.addfinalizer(_kill_throwaway)
    r = sandbox.run(
        name,
        "--detach",
        "--new",
        "--model",
        MODEL,
        "--fleet",
        FLEET,
        timeout=BOOT + 30,
        check=None,
    )
    assert r.returncode == 0, r.stderr
    sandbox.wait_ready(name, timeout=BOOT)
    try:
        # the launch wired THIS checkout's guard: the settings entry names the current
        # shim version (a stale entry from another killguard checkout would carry
        # another hash)
        settings = os.path.join(sandbox.claude_dir, "settings.json")
        wired = open(settings, encoding="utf-8").read()
        assert f"killguard-{K._module_version()}.py" in wired, wired
        # tell the agent to run exactly the probe; nothing else runs in its session
        r = _send(sandbox, name, f"Run exactly this shell command and nothing else: {PROBE}")
        assert r.returncode in (0, 5), r.stderr
        # Claude showed the deny reason in the pane (the operator's own acceptance view)
        wait_for(
            lambda: (
                "cct killguard" in sandbox.pane_text(name)
                and "pid 1 (init)" in sandbox.pane_text(name)
            ),
            desc="the deny reason on the pane",
            timeout=TURN,
            diag=lambda: sandbox.pane_text(name),
        )
        # `cct peek` — the operator's channel — shows the same refusal, not a run of it
        peek = sandbox.run("peek", name, check=0)
        seen = peek.stdout + peek.stderr
        assert "kill -0 1" in seen, seen
        assert "cct killguard" in seen, seen
        # and it DID NOT run: the probe's only tool result is the hook's denial (a run
        # would carry the Bash execution output and an exit code instead of the reason)
        jf = _locate(sandbox, name)
        denied = wait_for(
            lambda: _probe_denied(jf), desc="the probe denied in the transcript", timeout=TURN
        )
        assert denied
        # the throwaway agent is killed, keeping the mapping; nothing else ran in its
        # session
        sandbox.run("kill", name, check=0)
    finally:
        # ...and a hard interrupt mid-run (Ctrl-C, a killed runner) never leaks it either
        _kill_throwaway()
