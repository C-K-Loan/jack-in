"""crush engine (Charm's Crush): v1 driver, NO precise resume.

Markers are MEASURED: test/fixtures/crush-*.txt are captures of Crush 0.102.0 (120x40
tmux pane, loopback fake model, 2026-12-08). The composer placeholder follows the state
('> Ready?' fresh, '> Ready!' after a turn, '> Prrr...' while busy) and the footer under it
carries 'esc cancel' only while a turn runs.

Crush mints its own session uuid (no flag sets it) and its `--continue` is newest-of-project, so
cct has nothing precise to resume: a revive starts a fresh session, like opencode. Crush also has
no model flag, so --model is refused. Not measured: a tool-permission dialog.
"""

import pathlib
from types import SimpleNamespace

import pytest
from conftest import DUMMY

CRUSH_ENV = {"CCT_ENGINE_CMD_CRUSH": DUMMY, "DUMMY_CRUSH": "1"}
READY = "> Ready"
SID = "11111111-2222-3333-4444-888888888888"


def _pane(name):
    body = pathlib.Path(__file__).parent.joinpath("fixtures", name).read_text()
    return "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))


def _tail(pane):
    """What monitor / messaging actually classify: the last 6 non-blank rows."""
    return "\n".join([ln for ln in pane.splitlines() if ln.strip()][-6:])


def test_crush_01_idle_and_finished_captures_are_idle():
    from cct.engines import classify

    for fx in ("crush-idle.txt", "crush-done.txt"):
        pane = _pane(fx)
        assert classify("crush", pane) == "idle", fx
        assert classify("crush", _tail(pane)) == "idle", fx


def test_crush_02_busy_capture_is_cooking_not_idle():
    from cct.engines import classify

    pane = _pane("crush-busy.txt")
    assert "esc cancel" in _tail(pane) and "> Ready" not in pane
    assert classify("crush", pane) == "cooking"
    assert classify("crush", _tail(pane)) == "cooking"
    # the words in an answer are not the footer
    assert classify("crush", "press esc cancel to stop\n" + _pane("crush-idle.txt")) == "idle"


def test_crush_03_a_pane_without_a_composer_is_blocked():
    from cct.engines import classify

    assert classify("crush", "Choose a provider\n  openai\n  anthropic") == "blocked"


def test_crush_04_argv_and_the_missing_model_flag():
    from cct import engines
    from cct.errors import CctError

    cfg = SimpleNamespace(env={})
    e = engines.ENGINES["crush"]
    assert e.launch_argv(cfg) == ["crush"]
    # a session id is not passed: crush cannot take one
    assert e.launch_argv(cfg, session_id=SID, yolo=True) == ["crush", "-y"]
    with pytest.raises(CctError, match="no model flag"):
        e.launch_argv(cfg, model="gpt-5")


def test_crush_05_there_is_no_precise_resume():
    from cct import engines

    cfg = SimpleNamespace(env={}, home="/nonexistent")
    e = engines.ENGINES["crush"]
    assert e.resume_argv(cfg) is None
    assert e.resume_argv(cfg, session_id=SID, yolo=True) is None


@pytest.mark.integration
def test_crush_06_spawn_launches_without_a_session_flag(iso):
    name = iso.name("spawn")
    iso.run(name, "--detach", "--new", "--engine", "crush", env=CRUSH_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    assert iso.read_mapping(name)["engine"] == "crush"
    assert "--session-id" not in argv and "--session" not in argv


@pytest.mark.integration
def test_crush_07_revive_starts_fresh_never_resumes(iso):
    name = iso.name("revive")
    iso.write_mapping(name, uuid=SID, cwd=iso.agent_root, engine="crush")
    iso.run(name, "--detach", env=CRUSH_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    assert not {"--resume", "--session", "--session-id", "--continue"} & set(argv)
    m = iso.read_mapping(name)
    assert m["resume_status"] == "fresh-fallback"
