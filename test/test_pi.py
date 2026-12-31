"""pi engine (pi coding agent): v1 driver.

Markers are MEASURED: test/fixtures/pi-*.txt are captures of pi 1.6.0 (120x40 tmux pane,
loopback fake model, 2026-12-08). pi has no prompt glyph, so the driver reads two things:

* ready is the footer's context meter ('0.0%/128k (auto)'), the bottom row idle AND busy;
* busy is the editor's top rule carrying a spinner frame ('── ⠧ Working ───'), a few rows above
  the footer, so it rides `turn_near_prompt` like gemini's turn row.

The session id is pinned at spawn (`--session-id`) and revived with `--session <id>` after the
same store preflight gemini uses; pi's glob carries the full id.
"""

import os
import pathlib
from types import SimpleNamespace

import pytest
from conftest import DUMMY

PI_ENV = {"CCT_ENGINE_CMD_PI": DUMMY, "DUMMY_PI": "1"}
READY = "%/128k (auto)"
SID = "11111111-2222-3333-4444-555555555555"
FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _pane(name):
    body = pathlib.Path(__file__).parent.joinpath("fixtures", name).read_text()
    return "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))


def _tail(pane):
    """What monitor / messaging actually classify: the last 6 non-blank rows."""
    return "\n".join([ln for ln in pane.splitlines() if ln.strip()][-6:])


def _store(home, sid):
    d = os.path.join(home, ".pi", "agent", "sessions", "--home-user-ws--")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"2026-12-08T03-09-06-195Z_{sid}.jsonl")
    pathlib.Path(path).write_text('{"type":"session","version":3,"id":"%s"}\n' % sid)
    return path


def test_pi_01_idle_and_finished_captures_are_idle():
    from cct.engines import classify

    for fx in ("pi-idle.txt", "pi-done.txt"):
        pane = _pane(fx)
        assert classify("pi", pane) == "idle", fx
        assert classify("pi", _tail(pane)) == "idle", fx


def test_pi_02_busy_capture_is_cooking_not_idle():
    # The footer (the ready row) is the bottom row while a turn runs too, so bottom-row
    # precedence alone reads a working pi as idle.
    from cct.engines import classify

    pane = _pane("pi-busy.txt")
    assert "── ⠧ Working ─" in pane and "%/128k (auto)" in pane
    assert classify("pi", pane) == "cooking"
    assert classify("pi", _tail(pane)) == "cooking"


def test_pi_03_every_spinner_frame_is_busy_and_a_bare_rule_is_not():
    from cct import engines
    from cct.engines import classify

    e = engines.ENGINES["pi"]
    assert {m[3] for m in (e.busy_marker, *e.busy_extra)} == set(FRAMES)
    busy = _pane("pi-busy.txt")
    for frame in FRAMES:
        assert classify("pi", busy.replace("⠧", frame)) == "cooking", frame
        # the label is not what is matched: a turn labelled otherwise is still a turn
        assert classify("pi", busy.replace("⠧ Working", frame + " Compacting")) == "cooking"
    # the word alone, in an answer, is not a turn row
    idle = _pane("pi-idle.txt")
    assert classify("pi", " I am Working on it ─ see below\n" + idle) == "idle"


def test_pi_04_argv():
    from cct import engines

    cfg = SimpleNamespace(env={})
    e = engines.ENGINES["pi"]
    assert e.launch_argv(cfg) == ["pi"]
    # no yolo flag exists: pi never asks before running a tool
    assert e.launch_argv(cfg, model="openrouter/x", session_id=SID, yolo=True) == [
        "pi",
        "--session-id",
        SID,
        "--model",
        "openrouter/x",
    ]


def test_pi_05_resume_is_by_id_and_only_when_the_store_has_it(tmp_path):
    from cct import engines

    home = str(tmp_path)
    cfg = SimpleNamespace(env={}, home=home)
    e = engines.ENGINES["pi"]
    assert e.resume_argv(cfg) is None
    assert e.resume_argv(cfg, session_id=SID) is None
    path = _store(home, SID)
    assert e.session_file(cfg, SID) == path
    assert e.resume_argv(cfg, model="M", session_id=SID, yolo=True) == [
        "pi",
        "--session",
        SID,
        "--model",
        "M",
    ]


@pytest.mark.integration
def test_pi_06_spawn_records_the_pinned_id(iso):
    name = iso.name("spawn")
    iso.run(name, "--detach", "--new", "--engine", "pi", env=PI_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    m = iso.read_mapping(name)
    argv = iso.dummy_launches()[-1]["argv"]
    assert m["engine"] == "pi" and m["uuid"]
    assert argv[argv.index("--session-id") + 1] == m["uuid"]


@pytest.mark.integration
def test_pi_07_revive_resumes_by_id_when_the_store_has_the_session(iso):
    name = iso.name("resume")
    _store(iso.env["HOME"], SID)
    # the dummy refuses a resume without ITS transcript, like the real CLI without a session
    dummy_tx = iso.transcript_path(iso.agent_root, SID)
    os.makedirs(os.path.dirname(dummy_tx), exist_ok=True)
    pathlib.Path(dummy_tx).write_text("")
    iso.write_mapping(name, uuid=SID, cwd=iso.agent_root, engine="pi")
    iso.run(name, "--detach", env=PI_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    assert argv[argv.index("--session") + 1] == SID
    assert "--session-id" not in argv
    m = iso.read_mapping(name)
    assert m["resume_status"] == "resumed" and m["uuid"] == SID


@pytest.mark.integration
def test_pi_08_revive_of_a_session_the_store_lost_starts_fresh_with_a_new_pinned_id(iso):
    name = iso.name("lost")
    iso.write_mapping(name, uuid=SID, cwd=iso.agent_root, engine="pi")
    iso.run(name, "--detach", env=PI_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    m = iso.read_mapping(name)
    assert m["resume_status"] == "fresh-fallback"
    assert m["uuid"] and m["uuid"] != SID
    assert argv[argv.index("--session-id") + 1] == m["uuid"]
