"""goose engine (Block's goose): v1 driver, session pinned by NAME.

Markers are MEASURED: test/fixtures/goose-*.txt are captures of goose 1.60.2 (120x40 tmux
pane, loopback fake model, 2026-12-08). The empty composer is a placeholder (`> Enter to send`,
only a hint), the spinner row `(Ctrl+C to interrupt)` exists until the first token, and the reply
then streams as plain text with no marker at all: that phase is `silent_stream` (cct/streaming.py).

Goose's own ids are dates and cannot be set, but a session NAME can: cct mints a uuid and starts
`goose session --name <uuid>`; a revive is `goose session --resume --name <uuid>`, after checking
the name in goose's sqlite store (a resume of an unknown name exits). First run: a usage-data
chooser parks a detached spawn, so cct launches goose under `env GOOSE_TELEMETRY_OFF=1`.
Not measured: a tool-permission dialog, the dash chat reader (sqlite).
"""

import pathlib
import sqlite3
import time
from types import SimpleNamespace

import pytest
from conftest import DUMMY

GOOSE_ENV = {"CCT_ENGINE_CMD_GOOSE": DUMMY, "DUMMY_GOOSE": "1"}
READY = "Enter to send"
SID = "11111111-2222-3333-4444-aaaaaaaaaaaa"


def _pane(name):
    body = pathlib.Path(__file__).parent.joinpath("fixtures", name).read_text()
    return "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))


def _tail(pane):
    """What monitor / messaging actually classify: the last 6 non-blank rows."""
    return "\n".join([ln for ln in pane.splitlines() if ln.strip()][-6:])


def _store(home, name):
    path = pathlib.Path(home, ".local/share/goose/sessions/sessions.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("create table if not exists sessions (id text, name text)")
    db.execute("insert into sessions values ('20261208_1', ?)", (name,))
    db.commit()
    db.close()
    return str(path)


def test_goose_01_idle_and_finished_captures_are_idle():
    from cct.engines import classify

    for fx in ("goose-idle.txt", "goose-done.txt"):
        pane = _pane(fx)
        assert classify("goose", pane) == "idle", fx
        assert classify("goose", _tail(pane)) == "idle", fx


def test_goose_02_the_spinner_row_is_cooking_not_idle():
    from cct.engines import classify

    pane = _pane("goose-busy.txt")
    assert "(Ctrl+C to interrupt)" in _tail(pane) and "Enter to send" not in pane
    assert classify("goose", pane) == "cooking"
    assert classify("goose", _tail(pane)) == "cooking"
    assert (
        classify("goose", "press (Ctrl+C to interrupt) any time\n" + _pane("goose-idle.txt"))
        == "idle"
    )


def test_goose_03_a_streaming_pane_and_the_usage_chooser_have_no_composer_so_they_are_blocked():
    # The marker ladder alone cannot tell a stream from a dialog: that is what the pane-activity
    # clause (cct/streaming.py, test_streaming.py) adds on top. Never `idle`: nothing is typed.
    from cct.engines import classify

    for fx in ("goose-stream.txt", "goose-telemetry.txt"):
        pane = _pane(fx)
        assert classify("goose", pane) == "blocked", fx
        assert classify("goose", _tail(pane)) == "blocked", fx


def test_goose_04_argv(tmp_path):
    from cct import engines

    cfg = SimpleNamespace(env={}, home=str(tmp_path))
    e = engines.ENGINES["goose"]
    assert e.launch_argv(cfg, session_id=SID) == [
        "env",
        "GOOSE_TELEMETRY_OFF=1",
        "goose",
        "session",
        "--name",
        SID,
    ]
    assert e.launch_argv(cfg, session_id=SID, model="gpt-5")[-2:] == ["--model", "gpt-5"]
    # an operator's own command is theirs: no env prefix is added to it
    own = SimpleNamespace(env={"CCT_ENGINE_CMD_GOOSE": "/opt/goose"}, home=str(tmp_path))
    assert e.launch_argv(own, session_id=SID)[:3] == ["/opt/goose", "session", "--name"]
    assert e.binary(own) == "/opt/goose" and e.binary(cfg) == "goose"


def test_goose_05_resume_is_by_name_and_only_when_the_store_has_it(tmp_path):
    from cct import engines

    home = str(tmp_path)
    cfg = SimpleNamespace(env={}, home=home)
    e = engines.ENGINES["goose"]
    assert e.resume_argv(cfg, session_id=SID) is None  # no store: a resume would exit
    path = _store(home, SID)
    assert e.session_file(cfg, SID) == path
    assert e.resume_argv(cfg, model="M", session_id=SID) == [
        "env",
        "GOOSE_TELEMETRY_OFF=1",
        "goose",
        "session",
        "--resume",
        "--name",
        SID,
        "--model",
        "M",
    ]
    assert e.resume_argv(cfg, session_id="never-pinned") is None


@pytest.mark.integration
def test_goose_06_spawn_pins_the_name(iso):
    name = iso.name("spawn")
    iso.run(name, "--detach", "--new", "--engine", "goose", env=GOOSE_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    m = iso.read_mapping(name)
    argv = iso.dummy_launches()[-1]["argv"]
    assert m["engine"] == "goose" and m["uuid"]
    assert argv[argv.index("--name") + 1] == m["uuid"] and argv[1:3] == ["session", "--name"]


@pytest.mark.integration
def test_goose_07_revive_resumes_by_name_when_the_store_has_the_session(iso):
    name = iso.name("resume")
    _store(iso.env["HOME"], SID)
    dummy_tx = iso.transcript_path(iso.agent_root, SID)
    pathlib.Path(dummy_tx).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(dummy_tx).write_text("")
    iso.write_mapping(name, uuid=SID, cwd=iso.agent_root, engine="goose")
    iso.run(name, "--detach", env=GOOSE_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    assert argv[1:5] == ["session", "--resume", "--name", SID]
    m = iso.read_mapping(name)
    assert m["resume_status"] == "resumed" and m["uuid"] == SID


@pytest.mark.integration
def test_goose_08_revive_of_a_session_the_store_lost_starts_fresh_with_a_new_name(iso):
    name = iso.name("lost")
    iso.write_mapping(name, uuid=SID, cwd=iso.agent_root, engine="goose")
    iso.run(name, "--detach", env=GOOSE_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    m = iso.read_mapping(name)
    assert m["resume_status"] == "fresh-fallback" and m["uuid"] and m["uuid"] != SID
    assert "--resume" not in argv and argv[argv.index("--name") + 1] == m["uuid"]


@pytest.mark.integration
def test_goose_09_a_reply_that_streams_is_cooking_then_idle(iso, monkeypatch):
    # The real tmux clock end to end: the dummy prints plain words (no marker, no composer) for
    # a few seconds, then the prompt. During the stream monitor.classify must say cooking, after
    # it idle. The window is shortened (classify runs in this process) so the test does not wait
    # out the production 6 s: that was 8.7 s of the PR gate.
    from cct import monitor, streaming
    from cct.resolve import World

    monkeypatch.setattr(streaming, "STREAM_WINDOW_S", 1.0)
    name = iso.name("stream")
    env = {**GOOSE_ENV, "STREAM_SECONDS": "3"}
    iso.run(name, "--detach", "--new", "--engine", "goose", env=env, check=0)
    world = World(iso.cfg)
    deadline = time.time() + 6
    seen = ""
    while time.time() < deadline and seen != "cooking":
        seen = monitor.classify(iso.cfg, world, name)
        time.sleep(0.2)
    assert seen == "cooking"
    iso.wait_ready(name, marker=READY, timeout=40)
    deadline = time.time() + 5
    while time.time() < deadline and seen != "idle":  # the window closes 1 s after the last output
        seen = monitor.classify(iso.cfg, world, name)
        time.sleep(0.2)
    assert seen == "idle"
