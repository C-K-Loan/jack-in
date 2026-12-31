"""agy engine (Google Antigravity) — v1 single-account driver.

Covers the observed-marker driver: bare-idle launch (option A, no injected
kickoff), the first-run trust-modal auto-accept in the spawn ready-poll, the
engine-aware `--model` flag, and `--continue` resume (codex `resume --last`
parity; supports_session_id=False). The classify marker table lives in
test_mon.py::test_mon_agy_marker_table.

v1 resume-by-name limitation (documented): agy captures no uuid (v1), and the
resolve ladder resumes a name only when the mapping holds a uuid, so a bare
`cct <name>` on a uuid-less agy mapping starts FRESH. The (B) hardening —
lazy cwd-matched conversation-id capture — is what makes resume-by-name and
concurrent-safe resume work; until it lands, agy resume rides forced-resume
paths and uses --continue (globally-newest, can cross under concurrency).
"""

import pytest
from conftest import DUMMY

pytestmark = pytest.mark.integration

AGY_ENV = {"CCT_ENGINE_CMD_AGY": DUMMY, "DUMMY_AGY": "1"}
READY = "? for shortcuts"


def test_agy_01_spawn_trust_gate_and_bare_idle(iso):
    # agy's first launch in a new cwd shows a BLOCKING 'Do you trust the contents
    # of this project?' modal; the spawn ready-poll must auto-accept it (Enter)
    # BEFORE the TUI can reach ready. Reaching the ready marker proves the accept
    # (the dummy blocks on the modal until Enter arrives).
    name = iso.name("trust")
    iso.run(name, "--detach", "--new", "--engine", "agy", "--yolo", env=AGY_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    assert iso.read_mapping(name)["engine"] == "agy"
    argv = iso.dummy_launches()[-1]["argv"]
    # option A bare-idle launch: yolo flag present, NO injected -i kickoff, and
    # NO --session-id (supports_session_id=False).
    assert "--dangerously-skip-permissions" in argv
    assert "-i" not in argv
    assert "--session-id" not in argv


def test_agy_02_forced_resume_uses_continue(iso):
    # When a resume IS reached (here via a seeded uuid standing in for the (B)
    # captured conversation id), agy resumes with `--continue` (codex --last
    # parity), never --session-id. resume_status flips to 'resumed'.
    name = iso.name("resume")
    iso.write_mapping(name, uuid="agy-conv-seed", cwd=iso.agent_root, engine="agy")
    iso.run(name, "--detach", env=AGY_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    assert "--continue" in argv
    assert "--session-id" not in argv
    assert iso.read_mapping(name)["resume_status"] == "resumed"


def test_agy_03_model_flag_is_double_dash(iso):
    # agy takes `--model M` (not `-m`), selecting from the `agy models` list.
    name = iso.name("model")
    iso.run(
        name,
        "--detach",
        "--new",
        "--engine",
        "agy",
        "--model",
        "Gemini 3.1 Pro (High)",
        env=AGY_ENV,
        check=0,
    )
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    assert "--model" in argv and "Gemini 3.1 Pro (High)" in argv
    assert "-m" not in argv


def test_agy_04_resume_argv_is_continue_unit():
    # Driver contract (pure): resume_argv yields --continue (+ model/yolo),
    # independent of any session_id (supports_session_id=False).
    from types import SimpleNamespace

    from cct import engines

    cfg = SimpleNamespace(env={})  # command()/override() only read cfg.env
    e = engines.ENGINES["agy"]
    assert e.resume_argv(cfg, session_id="ignored") == ["agy", "--continue"]
    assert e.resume_argv(cfg, model="M", yolo=True) == [
        "agy",
        "--model",
        "M",
        "--dangerously-skip-permissions",
        "--continue",
    ]
