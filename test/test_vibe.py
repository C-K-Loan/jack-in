"""vibe engine (Mistral Vibe, PyPI `mistral-vibe`): pinned id, resume by id, no live model.

Markers are MEASURED: test/fixtures/vibe-*.txt are captures of Vibe 3.2.3 (120x40 tmux
pane, loopback fake model, no key and no network, 2026-12-11). Idle is a bare `>` row between two
rules, the turn row `Generating... (3s Esc/Ctrl+C to interrupt)` sits above it, a tool permission
dialog replaces the composer, and a host with no key shows a sign-in chooser instead of a prompt.

`--session-id <uuid>` names the store dir `~/.vibe/logs/session/unified/<uuid>/` (measured), and
`--resume <id>` reopens it. Not measured: a live Mistral reply (no Vibe key on this host), so the
Vibe budget, the model catalog and the real `Running command` row of a slow tool are untested.
"""

import json
import os
import pathlib
from types import SimpleNamespace

import pytest
from conftest import DUMMY

from cct.version import code_root

VIBE_ENV = {"CCT_ENGINE_CMD_VIBE": DUMMY, "DUMMY_VIBE": "1"}
SID = "11111111-2222-3333-4444-999999999999"
LAUNCH_ENV = ["env", "VIBE_ENABLE_AUTO_UPDATE=false", "VIBE_ENABLE_UPDATE_CHECKS=false", "vibe"]
ROLES = ["--add-dir", os.path.join(code_root(), "etc/roles")]  # the spawn prompt reads a role file


def _pane(name):
    body = pathlib.Path(__file__).parent.joinpath("fixtures", name).read_text()
    return "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))


def _tail(pane):
    """What monitor / messaging actually classify: the last 6 non-blank rows."""
    return "\n".join([ln for ln in pane.splitlines() if ln.strip()][-6:])


def _store(home, sid):
    d = pathlib.Path(home, ".vibe", "logs", "session", "unified", sid)
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"session_id": sid}))


def test_vibe_01_the_captures_classify_by_state():
    from cct.engines import classify

    want = {
        "vibe-done.txt": "idle",
        "vibe-busy.txt": "cooking",
        "vibe-approval.txt": "blocked",
        "vibe-draft.txt": "input_busy",
        "vibe-signin.txt": "blocked",
    }
    for fx, state in want.items():
        pane = _pane(fx)
        assert classify("vibe", pane) == state, fx
        assert classify("vibe", _tail(pane)) == state, fx


def test_vibe_02_a_reply_that_prints_a_gt_is_not_an_idle_prompt():
    from cct.engines import classify

    streaming = "  x -> y and a > b\n  more reply text\n" + "-" * 20 + "\n"
    assert classify("vibe", streaming) == "blocked"  # no `>` row at column 0
    # the words of a turn row quoted in an answer are not a turn row once the prompt is back
    assert classify("vibe", "see Esc/Ctrl+C to interrupt\n" + _pane("vibe-done.txt")) == "idle"
    assert classify("vibe", "Running command… (0s)\n>") == "cooking"
    # the sign-in selector is `>` far from column 0: not a prompt
    assert classify("vibe", _pane("vibe-signin.txt")) == "blocked"


def test_vibe_03_argv_pins_resumes_and_takes_a_model_alias():
    from cct import engines

    cfg = SimpleNamespace(env={}, home="/nonexistent")
    e = engines.ENGINES["vibe"]
    assert e.launch_argv(cfg) == [*LAUNCH_ENV, *ROLES]
    got = e.launch_argv(cfg, session_id=SID, model="mistral-large-4-0", yolo=True)
    assert got == [
        *LAUNCH_ENV,
        *ROLES,
        "--session-id",
        SID,
        "--model",
        "mistral-large-4-0",
        "--auto-approve",
    ]
    # an operator's own command is theirs: no env prefix
    own = SimpleNamespace(env={"CCT_ENGINE_CMD_VIBE": "/opt/vibe"}, home="/nonexistent")
    assert e.launch_argv(own)[0] == "/opt/vibe"


def test_vibe_04_resume_needs_the_store_dir_and_else_starts_fresh(tmp_path):
    from cct import engines

    cfg = SimpleNamespace(env={}, home=str(tmp_path))
    e = engines.ENGINES["vibe"]
    assert e.resume_argv(cfg) is None  # no id: nothing precise to resume
    assert e.resume_argv(cfg, session_id=SID) is None  # the store lost it (never had a message)
    _store(tmp_path, SID)
    assert e.session_file(cfg, SID).endswith(f"unified/{SID}/meta.json")
    assert e.resume_argv(cfg, session_id=SID, yolo=True) == [
        *LAUNCH_ENV,
        *ROLES,
        "--resume",
        SID,
        "--auto-approve",
    ]


def test_vibe_04b_a_resume_replays_no_model(tmp_path):
    """P0 (12-21, host-A): `vibe --resume <id> --model <alias>` exits 1 with "Error: --model only
    applies to a new session" (MEASURED on 3.2.3, --help says "new sessions only"), so every
    engine=vibe revive died the moment its pane started while `cct recover` counted it revived.
    A vibe resume must replay NO model; the recorded session's own model wins. gemini (an engine
    with no such refusal measured) keeps the flag, pinning the capability to vibe only."""
    from cct import engines

    cfg = SimpleNamespace(env={}, home=str(tmp_path))
    e = engines.ENGINES["vibe"]
    assert e.model_on_resume is False
    _store(tmp_path, SID)
    assert e.resume_argv(cfg, session_id=SID, model="mistral-large-4-0") == [
        *LAUNCH_ENV,
        *ROLES,
        "--resume",
        SID,
    ]
    g = engines.ENGINES["gemini"]
    assert g.model_on_resume is True  # the default: only the engines measured to refuse say so
    chats = tmp_path / ".gemini" / "tmp" / "x" / "chats"
    chats.mkdir(parents=True)
    (chats / f"session-1-{SID[:8]}.jsonl").write_text(json.dumps({"sessionId": SID}) + "\n")
    got = g.resume_argv(cfg, session_id=SID, model="gemini-2.5-pro")
    assert got[-2:] == ["-m", "gemini-2.5-pro"]  # no refusal measured: the flag still rides


def test_vibe_05_the_probe_row_finds_a_key_by_name_or_file(tmp_path):
    from cct import enginecheck

    row = enginecheck._auth(SimpleNamespace(env={}, home=str(tmp_path)), "vibe")
    assert row == ("none", "")
    assert enginecheck._auth(
        SimpleNamespace(env={"MISTRAL_API_KEY": "x"}, home=str(tmp_path)), "vibe"
    ) == (
        "found",
        "$MISTRAL_API_KEY",
    )
    os.makedirs(tmp_path / ".vibe")
    (tmp_path / ".vibe" / ".env").write_text("MISTRAL_API_KEY=x\n")
    assert enginecheck._auth(SimpleNamespace(env={}, home=str(tmp_path)), "vibe") == (
        "found",
        "~/.vibe/.env",
    )
    # `vibe --setup` with an api_key keeps the key in the OS keyring: only its record is a file
    os.unlink(tmp_path / ".vibe" / ".env")
    (tmp_path / ".vibe" / "auth_mechanism.json").write_text('{"mechanism": "api_key"}')
    assert enginecheck._auth(SimpleNamespace(env={}, home=str(tmp_path)), "vibe") == (
        "found",
        "~/.vibe/auth_mechanism.json",
    )


@pytest.mark.integration
def test_vibe_06_spawn_pins_the_session_id(iso):
    name = iso.name("spawn")
    iso.run(name, "--detach", "--new", "--engine", "vibe", env=VIBE_ENV, check=0)
    iso.wait_ready(name, marker=">")
    argv = iso.dummy_launches()[-1]["argv"]
    m = iso.read_mapping(name)
    assert m["engine"] == "vibe" and argv[argv.index("--session-id") + 1] == m["uuid"]
