"""qwen engine (Qwen Code, a Gemini CLI fork): v1 driver.

Markers are MEASURED: test/fixtures/qwen-*.txt are captures of Qwen Code 0.28.4 (120x40
tmux pane, loopback fake model, 2026-12-08). The composer shows a placeholder when empty (a hint
only: `ready_is_placeholder`), the turn row ('esc to cancel') is the 6th non-blank row from the
bottom, and a tool approval replaces the composer, so it reads `blocked` through the generic
dialog ladder ('1. yes' behind a selector glyph) with no marker of its own.

The session id is pinned at spawn (`--session-id`) and revived with `--resume <id>` after the
store preflight; the transcript is `~/.qwen/projects/<cwd>/chats/<id>.jsonl`.
NOT verified live: that `--session-id <uuid>` names that file `<uuid>.jsonl` (the captured file
was named by an id qwen generated itself).
"""

import os
import pathlib
from types import SimpleNamespace

import pytest
from conftest import DUMMY

QWEN_ENV = {"CCT_ENGINE_CMD_QWEN": DUMMY, "DUMMY_QWEN": "1"}
READY = "Type your message or @path/to/file"
SID = "11111111-2222-3333-4444-777777777777"


def _pane(name):
    body = pathlib.Path(__file__).parent.joinpath("fixtures", name).read_text()
    return "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))


def _tail(pane):
    """What monitor / messaging actually classify: the last 6 non-blank rows."""
    return "\n".join([ln for ln in pane.splitlines() if ln.strip()][-6:])


def _store(home, sid):
    d = os.path.join(home, ".qwen", "projects", "-home-user-ws", "chats")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{sid}.jsonl")
    pathlib.Path(path).write_text('{"uuid":"u","sessionId":"%s","type":"user"}\n' % sid)
    return path


def test_qwen_01_idle_and_finished_captures_are_idle():
    from cct.engines import classify

    for fx in ("qwen-idle.txt", "qwen-done.txt"):
        pane = _pane(fx)
        assert classify("qwen", pane) == "idle", fx
        assert classify("qwen", _tail(pane)) == "idle", fx


def test_qwen_02_busy_capture_is_cooking_not_idle():
    # The composer is drawn BELOW the turn row while a turn runs, and the turn row is the 6th
    # non-blank row from the bottom: the very edge of the classified tail.
    from cct.engines import classify

    pane = _pane("qwen-busy.txt")
    assert "esc to cancel" in pane and "Type your message or @path/to/file" in pane
    assert "esc to cancel" in _tail(pane)
    assert classify("qwen", pane) == "cooking"
    assert classify("qwen", _tail(pane)) == "cooking"
    # the words in an answer are not a turn row
    assert classify("qwen", "press esc to cancel it\n" + _pane("qwen-idle.txt")) == "idle"


def test_qwen_03_a_tool_approval_dialog_is_blocked_not_idle_and_not_cooking():
    from cct.engines import classify

    pane = _pane("qwen-approval.txt")
    assert "Waiting for user confirmation" in pane and "Type your message" not in pane
    assert classify("qwen", pane) == "blocked"
    assert classify("qwen", _tail(pane)) == "blocked"


def test_qwen_04_argv():
    from cct import engines
    from cct.version import code_root

    cfg = SimpleNamespace(env={}, home="/h")
    e = engines.ENGINES["qwen"]
    pre = ["env", f"QWEN_CODE_SYSTEM_SETTINGS_PATH={code_root()}/etc/engines/qwen-settings.json"]
    assert e.launch_argv(cfg) == [*pre, "qwen"]
    assert e.launch_argv(cfg, model="qwen3-coder", session_id=SID, yolo=True) == [
        *pre,
        "qwen",
        "--session-id",
        SID,
        "-m",
        "qwen3-coder",
        "--approval-mode",
        "yolo",
    ]


def test_qwen_05_resume_is_by_id_and_only_when_the_store_has_it(tmp_path):
    from cct import engines

    home = str(tmp_path)
    cfg = SimpleNamespace(env={}, home=home)
    e = engines.ENGINES["qwen"]
    assert e.resume_argv(cfg) is None
    assert e.resume_argv(cfg, session_id=SID) is None
    path = _store(home, SID)
    assert e.session_file(cfg, SID) == path
    from cct.version import code_root

    pre = ["env", f"QWEN_CODE_SYSTEM_SETTINGS_PATH={code_root()}/etc/engines/qwen-settings.json"]
    assert e.resume_argv(cfg, model="M", session_id=SID, yolo=True) == [
        *pre,
        "qwen",
        "--resume",
        SID,
        "-m",
        "M",
        "--approval-mode",
        "yolo",
    ]


@pytest.mark.integration
def test_qwen_06_spawn_records_the_pinned_id(iso):
    name = iso.name("spawn")
    iso.run(name, "--detach", "--new", "--engine", "qwen", env=QWEN_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    m = iso.read_mapping(name)
    argv = iso.dummy_launches()[-1]["argv"]
    assert m["engine"] == "qwen" and m["uuid"]
    assert argv[argv.index("--session-id") + 1] == m["uuid"]


@pytest.mark.integration
def test_qwen_07_revive_resumes_by_id_when_the_store_has_the_session(iso):
    name = iso.name("resume")
    _store(iso.env["HOME"], SID)
    # the dummy refuses a resume without ITS transcript, like the real CLI without a session
    dummy_tx = iso.transcript_path(iso.agent_root, SID)
    os.makedirs(os.path.dirname(dummy_tx), exist_ok=True)
    pathlib.Path(dummy_tx).write_text("")
    iso.write_mapping(name, uuid=SID, cwd=iso.agent_root, engine="qwen")
    iso.run(name, "--detach", env=QWEN_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    assert argv[argv.index("--resume") + 1] == SID
    assert "--session-id" not in argv
    m = iso.read_mapping(name)
    assert m["resume_status"] == "resumed" and m["uuid"] == SID


@pytest.mark.integration
def test_qwen_08_revive_of_a_session_the_store_lost_starts_fresh_with_a_new_pinned_id(iso):
    name = iso.name("lost")
    iso.write_mapping(name, uuid=SID, cwd=iso.agent_root, engine="qwen")
    iso.run(name, "--detach", env=QWEN_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    m = iso.read_mapping(name)
    assert m["resume_status"] == "fresh-fallback"
    assert m["uuid"] and m["uuid"] != SID
    assert argv[argv.index("--session-id") + 1] == m["uuid"]


def test_qwen_self_update_is_switched_off_by_a_system_settings_file(tmp_path):
    # same hazard and mechanism as gemini (test_gem_12): the engine's SYSTEM settings file wins
    # over the user's, and the shipped one sets general.enableAutoUpdate to false.
    import json
    import os
    import pathlib
    from types import SimpleNamespace

    from cct import engines
    from cct.version import code_root

    cfg = SimpleNamespace(env={}, home=str(tmp_path))
    argv = engines.ENGINES["qwen"].launch_argv(cfg)
    assert argv[0] == "env" and argv[2] == "qwen"
    name, _, path = argv[1].partition("=")
    assert name == "QWEN_CODE_SYSTEM_SETTINGS_PATH"
    assert path == os.path.join(code_root(), "etc/engines/qwen-settings.json")
    assert json.loads(pathlib.Path(path).read_text()) == {"general": {"enableAutoUpdate": False}}
