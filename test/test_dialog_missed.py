"""Sweep 2026-12-24 (prompts), the MISSED reads: an open question is never idle, for any reader.

Six rows of the screen do not reach the cursor row of a claude question. Every reader that decides
"keys may go in" (monitor, rename and the titler, peek, the send path) must agree on every capture.
"""

import os
import types

import pytest
from test_dialog_frame import MANAGE, MENU_HINTS, RULE, SHORT, box, seen
from test_formsend import _state
from test_prm import FORMPANES
from test_prm import pane as form_pane

from cct import engines, monitor, peek, prompts, rename, shadow, state

READY_WORDS = ("idle", "idle_bg", "input_busy")
FORMS = sorted(os.listdir(FORMPANES))
SHELL = "  ⏵⏵ bypass permissions on · 1 shell · esc to interrupt · ↓ to manage\n"
TALL = "line one\n" + "".join(f"  line {n}\n" for n in range(2, 9)) + "  last"


class Tmux:
    """A tmux whose one pane shows `text`; no cursor, so the text alone decides."""

    def __init__(self, text):
        self.text = text

    def capture_pane(self, name, scrollback=0):
        return self.text

    def pane_dead(self, name):
        return False

    def cursor(self, name):
        return None

    def capture_pane_esc(self, name):
        return ""

    def display(self, name, fmt):
        return ""

    def window_activity(self, name):
        return None


def _monitor(monkeypatch, engine, text, gate=None):
    monkeypatch.setattr(monitor.mapping_mod, "load_listing", lambda cfg, n: {"engine": engine})
    monkeypatch.setattr("cct.wedge.detect", lambda *a, **k: {})
    monkeypatch.setattr(
        monitor.transcripts, "time_gate_error", lambda c, m, e, raw, tail: gate or raw
    )
    return monitor.classify(None, types.SimpleNamespace(tmux=Tmux(text)), "t")


def _may_rename(engine, text):
    return rename._pane_takes_keys(
        types.SimpleNamespace(tmux=Tmux(text)), engines.ENGINES[engine], "t"
    )


# ── B2: every reader, every dialog capture ────────────────────────────────────────────────────────
@pytest.mark.parametrize("fname", FORMS)
def test_dmi_01_no_reader_calls_an_open_dialog_ready(fname, monkeypatch):
    engine, text = fname.split("-")[0], form_pane(fname)
    assert engines.form_open(engine, text)
    assert peek.pane_state(engine, text) == "blocked"
    assert _monitor(monkeypatch, engine, text) == "blocked"
    assert not _may_rename(engine, text)


def test_dmi_02_a_tall_list_and_a_picker_are_blocked(monkeypatch):
    picker = " Resume Session\n\n ❯ one\n   2 hours ago\n   two\n   3 hours ago\n   three\n"
    picker += "   1 day ago\n\n ↑↓ to navigate · Enter to select · Esc to cancel\n"
    ask = f"{RULE}\n  Ask · Choice\n\n  Which?\n  ❯ 1. Red\n       warm\n    2. Blue\n       cold\n"
    ask += f"    3. Green\n       calm\n    4. Type something else\n\n  ↑/↓ to navigate\n{RULE}\n"
    for text in (picker, ask):
        assert _monitor(monkeypatch, "claude", text) == "blocked"
        assert _state(text, monkeypatch) == "blocked"
        assert not _may_rename("claude", text)


def test_dmi_03_a_replayed_error_over_a_question_is_not_ready(monkeypatch):
    """The time gate re-reads the same six rows, so the whole-screen step comes after it."""
    text = form_pane("claude-ask-real-navigate.txt")
    assert _monitor(monkeypatch, "claude", text, gate="idle") == "blocked"
    assert engines.on_screen("claude", text, "rate_limited") == "rate_limited"
    assert engines.on_screen("claude", "ok\n❯ \n", "idle") == "idle"  # no frame: the tail decides


@pytest.mark.parametrize("foot", [MANAGE, SHORT])
def test_dmi_04_an_idle_pane_with_prose_stays_idle_for_every_reader(foot, monkeypatch):
    said = "● Do you want me to go on?\n  1. yes\n  2. no\n\n✻ Baked for 2s\n\n"
    text = said + box(foot=foot)
    assert peek.pane_state("claude", text) == "idle"
    assert _monitor(monkeypatch, "claude", text) == "idle"
    assert _state(text, monkeypatch) == "idle"
    assert _may_rename("claude", text)


def test_dmi_05_the_state_graph_sees_a_tall_question():
    sweep = types.SimpleNamespace(snapshot=lambda: types.SimpleNamespace(procs={}))
    text = form_pane("claude-ask-real-navigate.txt")
    world = types.SimpleNamespace(tmux=Tmux(text))
    obs = shadow._read_probes(sweep, world, "t", "claude", {}, 0.0)[0]
    assert isinstance(obs, state.Obs) and obs.tail == "dialog"


MULTI = "claude-ask-other-typing-multi.txt"
NARROW = [
    (MULTI, "Esc to cancel", "Esc to\ncancel"),
    (MULTI, "Enter to submit · Esc to cancel", ""),
    ("codex-exec-approval-live.txt", "the following command?", "the\n  following command?"),
    ("codex-patch-approval-live.txt", "the following edits?", "the\n  following edits?"),
]


@pytest.mark.parametrize(("fname", "whole", "wrapped"), NARROW)
def test_dmi_11_a_question_wrapped_by_a_narrow_pane_is_blocked(fname, whole, wrapped, monkeypatch):
    engine, text = fname.split("-")[0], form_pane(fname)
    assert whole in text
    text = text.replace(whole, wrapped).replace("to cancel\n", "to\n  cancel\n")
    assert engines.form_open(engine, text)
    assert _monitor(monkeypatch, engine, text) == "blocked"
    assert not _may_rename(engine, text)


@pytest.mark.parametrize("hint", MENU_HINTS)
@pytest.mark.parametrize("cursor", ["❯ Dark", "  Dark"])
def test_dmi_12_a_menu_without_numbers_is_blocked_for_every_reader(hint, cursor, monkeypatch):
    text = f"{RULE}\n   Select\n\n {cursor}\n   Light\n\n{hint}\n"
    assert peek.pane_state("claude", text) == "blocked"
    assert _monitor(monkeypatch, "claude", text) == "blocked"
    assert not _may_rename("claude", text)


# ── B8 (and a tall draft for the state readers) ───────────────────────────────────────────────────
@pytest.mark.parametrize("foot", [MANAGE, SHORT, SHELL])
def test_dmi_06_a_tall_draft_is_a_draft_and_no_unknown_prompt(foot):
    text = "● ok\n\n" + box(TALL, foot)
    assert peek.pane_state("claude", text) in ("input_busy", "cooking")
    assert not _may_rename("claude", text)
    assert seen("claude", text) is None
    assert not prompts.maybe_unknown("claude", text)
    assert prompts.maybe_unknown("claude", "a screen\nnobody knows\n")


# ── B6: the spinner ───────────────────────────────────────────────────────────────────────────────
def test_dmi_07_a_reply_row_that_ends_in_an_ellipsis_is_not_a_spinner():
    for row in ("● Waiting for the gate run…", "  ⎿  Running tests…"):
        assert peek.pane_state("claude", f"● Pushed.\n\n{row}\n\n" + box(foot=SHELL)) == "idle_bg"


def test_dmi_08_a_spinner_over_its_task_list_is_a_running_turn(monkeypatch):
    tasks = "  ⎿  ☐ run the tests\n" + "".join(f"     ☐ task {n}\n" for n in range(9))
    turn = "✻ Wrangling… (1m 8s · ↓ 2.9k tokens)\n" + tasks + "\n"
    assert peek.pane_state("claude", turn + box(foot=SHELL)) == "cooking"
    assert _state(turn + "❯ [from a] queued\n" + box(foot=SHELL), monkeypatch) == "cooking"
    ended = turn + "● Finished.\n\n"
    assert peek.pane_state("claude", ended + box(foot=SHELL)) == "idle_bg"
    assert peek.pane_state("claude", box(foot=SHELL)) == "idle_bg"  # nothing above the box


# ── B7: "esc to cancel" is the busy row of three engines ──────────────────────────────────────────
@pytest.mark.parametrize("engine", ["gemini", "qwen", "agy"])
def test_dmi_09_a_busy_turn_with_a_numbered_list_is_not_a_form(engine):
    turn = "✦ Plan:\n  1. read the file\n  2. patch it\n\n ⠋ Thinking (esc to cancel, 7s)\n"
    for text in (turn, turn + "\n > Type your message or @path/to/file\n"):
        assert engines.form_open(engine, text) == ""
        assert engines.classify(engine, text) == "cooking"
    assert engines.form_open("claude", "  1. React\n  2. Vue\n\n  Esc to cancel\n") == "dialog"


@pytest.mark.parametrize(
    ("engine", "ready"),
    [("gemini", " >   Type your message or @path/to/file"), ("aider", "> "), ("vibe", "> ")],
)
def test_dmi_10_a_phrase_above_the_drawn_input_row_is_history(engine, ready):
    said = "Press enter to continue is what the installer says.\n"
    assert engines.form_open(engine, f"{said}\n{ready}\n") == ""
    assert engines.form_open(engine, said) == "continue"  # no input row drawn: held


# ── the other side: a question with no box under it is still seen, a quiet screen is no dialog ────
def test_dmi_13_a_yes_no_question_at_the_bottom_is_still_a_prompt():
    asked = "Installing 3 packages\nProceed? (y/N)"
    assert seen("claude", asked).kind == "yes-no"
    assert seen("claude", asked + "\n\n" + box()) is None  # the same words above the input box


def test_dmi_14_the_state_graph_keeps_the_tail_of_a_screen_with_no_dialog():
    sweep = types.SimpleNamespace(snapshot=lambda: types.SimpleNamespace(procs={}))
    world = types.SimpleNamespace(tmux=Tmux("● Done.\n\n❯\n"))
    assert shadow._read_probes(sweep, world, "t", "claude", {}, 0.0)[0].tail == "prompt"
