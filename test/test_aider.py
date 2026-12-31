"""aider engine (aider-chat): v1 driver, session pinned by a history FILE cct names.

Markers are MEASURED: test/fixtures/aider-*.txt are captures of aider 0.86.2 (120x40 tmux
pane, loopback fake model, 2026-12-08). Idle is a bare `>` row between two rules (the marker IS
the prompt glyph), `Waiting for <model>` exists only until the first token, the reply then
streams as plain text (`silent_stream`, cct/streaming.py), and a (Y)es/(N)o question has no `>`
row at all, so it is `blocked` and never `idle`.

Aider has no session ids. cct mints a uuid and names the history file with it:
`--chat-history-file ~/.cct/aider/<id>.md` (created at launch, measured) and, on a revive,
`--restore-chat-history` ("Restored previous conversation history.", measured). The file is also
the resume preflight. The launch flags switch off the first-run prompts and the update/analytics
noise. Not measured: file-edit confirmation prompts, a real edit.
"""

import pathlib
from types import SimpleNamespace

import pytest
from conftest import DUMMY

AIDER_ENV = {"CCT_ENGINE_CMD_AIDER": DUMMY, "DUMMY_AIDER": "1"}
READY = ">"
SID = "11111111-2222-3333-4444-bbbbbbbbbbbb"


def _pane(name):
    body = pathlib.Path(__file__).parent.joinpath("fixtures", name).read_text()
    return "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))


def _tail(pane):
    """What monitor / messaging actually classify: the last 6 non-blank rows."""
    return "\n".join([ln for ln in pane.splitlines() if ln.strip()][-6:])


def _store(home, sid):
    path = pathlib.Path(home, ".cct", "aider", f"{sid}.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# aider chat started at 2026-12-08 16:50:53\n")
    return str(path)


def test_aider_01_idle_and_finished_captures_are_idle():
    from cct.engines import classify

    for fx in ("aider-idle.txt", "aider-done.txt"):
        pane = _pane(fx)
        assert classify("aider", pane) == "idle", fx
        assert classify("aider", _tail(pane)) == "idle", fx


def test_aider_02_the_spinner_row_is_cooking_not_idle():
    from cct.engines import classify

    pane = _pane("aider-busy.txt")
    assert "Waiting for openai/fake-model" in _tail(pane)
    assert classify("aider", pane) == "cooking"
    assert classify("aider", _tail(pane)) == "cooking"
    assert classify("aider", "I am waiting for the build\n" + _pane("aider-idle.txt")) == "idle"


def test_aider_03_a_streaming_pane_is_input_busy_and_a_question_is_blocked():
    # The marker ladder alone reads the stream as a draft on the echoed `> prompt` row (what the
    # pane-activity clause in cct/streaming.py then corrects); a (Y)es/(N)o question has no `>`
    # row, and must never be `idle`: a message typed there answers the question.
    from cct.engines import classify

    stream = _pane("aider-stream.txt")
    assert classify("aider", stream) == "input_busy"
    assert classify("aider", _tail(stream)) == "input_busy"
    ask = _pane("aider-dialog.txt")
    assert classify("aider", ask) == "blocked"
    assert classify("aider", _tail(ask)) == "blocked"


def test_aider_04_argv(tmp_path):
    from cct import engines

    cfg = SimpleNamespace(env={}, home=str(tmp_path))
    e = engines.ENGINES["aider"]
    hist = f"{tmp_path}/.cct/aider/{SID}.md"
    argv = e.launch_argv(cfg, session_id=SID, model="gpt-5", yolo=True)
    assert argv[0] == "aider" and "--no-gitignore" in argv and "--no-show-model-warnings" in argv
    assert argv[argv.index("--chat-history-file") + 1] == hist
    assert argv[argv.index("--input-history-file") + 1] == hist[:-3] + ".input"
    assert argv[-3:] == ["--model", "gpt-5", "--yes-always"]
    assert "--restore-chat-history" not in argv


def test_aider_05_resume_restores_the_history_file_and_only_when_it_exists(tmp_path):
    from cct import engines

    home = str(tmp_path)
    cfg = SimpleNamespace(env={}, home=home)
    e = engines.ENGINES["aider"]
    assert e.resume_argv(cfg, session_id=SID) is None
    path = _store(home, SID)
    assert e.session_file(cfg, SID) == path
    argv = e.resume_argv(cfg, model="M", session_id=SID)
    assert argv[argv.index("--chat-history-file") + 1] == path
    assert argv[-3:] == ["--restore-chat-history", "--model", "M"]


@pytest.mark.integration
def test_aider_06_spawn_pins_the_history_file(iso):
    name = iso.name("spawn")
    iso.run(name, "--detach", "--new", "--engine", "aider", env=AIDER_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    m = iso.read_mapping(name)
    argv = iso.dummy_launches()[-1]["argv"]
    assert m["engine"] == "aider" and m["uuid"]
    assert argv[argv.index("--chat-history-file") + 1].endswith(f"/.cct/aider/{m['uuid']}.md")


@pytest.mark.integration
def test_aider_07_revive_restores_when_the_history_file_exists(iso):
    name = iso.name("resume")
    _store(iso.env["HOME"], SID)
    dummy_tx = iso.transcript_path(iso.agent_root, SID)
    pathlib.Path(dummy_tx).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(dummy_tx).write_text("")
    iso.write_mapping(name, uuid=SID, cwd=iso.agent_root, engine="aider")
    iso.run(name, "--detach", env=AIDER_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    assert "--restore-chat-history" in argv
    m = iso.read_mapping(name)
    assert m["resume_status"] == "resumed" and m["uuid"] == SID


@pytest.mark.integration
def test_aider_08_revive_without_a_history_file_starts_fresh_with_a_new_one(iso):
    name = iso.name("lost")
    iso.write_mapping(name, uuid=SID, cwd=iso.agent_root, engine="aider")
    iso.run(name, "--detach", env=AIDER_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    m = iso.read_mapping(name)
    assert m["resume_status"] == "fresh-fallback" and m["uuid"] and m["uuid"] != SID
    assert "--restore-chat-history" not in argv
    assert argv[argv.index("--chat-history-file") + 1].endswith(f"/{m['uuid']}.md")


@pytest.mark.integration
def test_aider_09_a_reply_that_streams_is_cooking(iso):
    # Real tmux clock end to end: plain words for 8 s (no marker, no composer), then the prompt.
    import time

    from cct import monitor
    from cct.resolve import World

    name = iso.name("stream")
    iso.run(
        name,
        "--detach",
        "--new",
        "--engine",
        "aider",
        env={**AIDER_ENV, "STREAM_SECONDS": "8"},
        check=0,
    )
    world = World(iso.cfg)
    deadline = time.time() + 6
    seen = ""
    while time.time() < deadline and seen != "cooking":
        seen = monitor.classify(iso.cfg, world, name)
        time.sleep(0.5)
    assert seen == "cooking"


ECHOED = "> make me a page\n\nSure:\n\n<html>\n<div>"  # an echoed prompt, reply text below it
ARROW = "> go\nthe map a ->"


def test_aid_20_a_streaming_reply_is_never_idle_because_it_contains_a_gt():
    # REAL BUG (Fable review of #930): ready_marker ">" matched as a substring anywhere on a row,
    # so a reply that prints "->" or "a > b" read idle and a send typed into the running reply.
    from cct.engines import classify as cls

    for pane in (ECHOED, ARROW, "the map a ->", "x > y\nmore output", "<html>\n<div>"):
        for empty in (None, False):
            assert cls("aider", pane, input_empty=empty) not in ("idle", "idle_bg"), (pane, empty)
    assert cls("aider", ECHOED) == "input_busy"  # the echoed prompt row, text after it
    assert cls("aider", "the map a ->") == "blocked"  # no prompt row at all: placeholder rule


def test_aid_21_the_cursor_path_does_not_find_a_prompt_inside_output():
    from cct import engines

    # the cursor of a streaming pane sits at the end of the LAST row, which here ends in ">":
    # the substring rule took "<div>" for the prompt row and read the input as empty (idle)
    assert engines.input_is_empty("aider", ECHOED, (5, 5)) is None
    assert engines.input_is_empty("aider", "the map a ->", (12, 0)) is None  # no prompt row
    assert engines.input_is_empty("aider", "x > y\nmore", (5, 0)) is None
    assert engines.input_is_empty("aider", ">", (1, 0)) is True  # the live bare prompt still reads
    assert engines.input_is_empty("aider", "diff> ", (6, 0)) is True


def test_aid_22_every_aider_prompt_shape_is_idle_when_empty_and_busy_with_a_draft():
    from cct.engines import classify as cls

    for prompt in (">", "> ", "diff> ", "ask> ", "architect> ", "multi> ", "Ask> "):
        assert cls("aider", "some output\n" + prompt) == "idle", prompt
    assert cls("aider", "some output\n> hello there") == "input_busy"  # a draft in the box
    assert cls("aider", "some output\ndiff> hello") == "input_busy"
    assert cls("aider", "out\nthirteenletter> x") == "blocked"  # 13 letters: not a mode word


def test_aid_23_the_input_readers_use_the_same_predicate():
    from cct import engines

    assert engines.input_line_text("aider", "out\nask> hello there") == "hello there"
    assert engines.input_line_text("aider", "out\nthe map a -> b") is None
    assert engines.input_start_col("aider", "architect> ") == 11
    assert engines.input_start_col("aider", "the map a ->") is None
    assert engines.tail_kind("aider", "out\ndiff> ") == "prompt"
    assert engines.tail_kind("aider", "x -> y\nmore output") == "none"


def test_aid_24_the_shared_predicate_keeps_the_substring_rule_for_every_other_engine():
    from cct import engines

    claude = engines.ENGINES["claude"]
    assert engines._prompt_end(claude, "x ❯ draft") == 3  # a substring anywhere: unchanged
    assert engines._prompt_end(claude, "no prompt here") == -1
    assert engines._prompt_end(claude, "X ❯ y", lower=True) == 3
    assert engines.input_start_col("claude", "❯ hello") == 2


def test_aid_25_the_dim_text_reader_follows_the_same_rule():
    from cct import engines

    bright = "\x1b[1mask> \x1b[0mhello"
    assert engines.nondim_after_prefix("aider", bright) == "hello"
    assert engines.nondim_after_prefix("aider", "\x1b[2m> hint\x1b[0m") is None  # marker dim
    assert engines.nondim_after_prefix("aider", "the map a ->") is None  # not a prompt row
    assert engines.nondim_after_prefix("claude", "\x1b[1m❯ hi") == "hi"
