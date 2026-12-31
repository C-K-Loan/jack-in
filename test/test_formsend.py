"""P0 2026-12-15: a send must never be typed into an open AskUserQuestion, in ANY variant.

An inbound `cct send` answered cct-master's open question: with the free "Other" row focused and
typed in, claude paints no cursor glyph and a different footer, so the form detector read the pane
as an idle prompt, the text was pasted into the row and Enter submitted it as the human's answer.
"""

import types

import pytest
from test_dialog_draft import _show, connection, reply, tx  # noqa: F401  (the `tx` face fixture)
from test_prm import pane as form_pane

from cct import engines, messaging, prompts
from cct.tmuxctl import Frame

TYPING = [
    "claude-ask-other-typing-submit-footer.txt",
    "claude-ask-other-typing-no-footer.txt",
    "claude-ask-other-typing-tabs.txt",
    "claude-ask-other-typing-multi.txt",
    "claude-ask-other-empty-focused.txt",
    "claude-ask-preview-typing.txt",
]
NAVIGATING = [
    "claude-ask-real-navigate.txt",  # REAL captures from a live probe pane (2026-12-15)
    "claude-ask-real-other-focused.txt",
    "claude-ask-real-other-typing.txt",
    "claude-ask-single.txt",
    "claude-ask-multi.txt",
    "claude-ask-multi-tab.txt",
    "claude-ask-multi-submit.txt",
    "claude-ask-free-text.txt",
]
READY = "Done.\n" + "─" * 40 + "\n❯ \n" + "─" * 40 + "\n  ? for shortcuts\n"
# a form that was answered: its rows are history ABOVE the engine's own input row
ANSWERED = form_pane("claude-ask-other-typing-no-footer.txt") + READY


@pytest.mark.parametrize("fname", TYPING + NAVIGATING)
def test_fs_01_every_ask_variant_is_an_open_form(fname):
    assert engines.form_open("claude", form_pane(fname)), fname


@pytest.mark.parametrize("fname", TYPING + NAVIGATING)
def test_fs_02_the_send_state_is_blocked_for_every_variant(fname):
    pane = form_pane(fname)
    fr = Frame(dead=False, cursor=None, scroll=pane, plain=pane, esc=pane)
    cfg = types.SimpleNamespace(
        tmux_socket="", tmux_bin="tmux", send_settle_timeout=5, send_total_timeout=5
    )
    world = types.SimpleNamespace(tmux=None)
    obs = types.SimpleNamespace(pane_text=lambda: pane)
    assert messaging._classify(cfg, None, "claude", obs, world, "n", fr) == "blocked", fname


def test_fs_03_a_normal_prompt_and_an_answered_form_are_not_forms():
    assert engines.form_open("claude", READY) == ""
    assert engines.form_open("claude", ANSWERED) == ""
    assert engines.form_open("claude", "  1. a\n  2. Chat about this\n❯ typed\n") == ""


def test_fs_04_a_typing_row_is_catalogued_as_a_question():
    det = prompts.detect("claude", form_pane(TYPING[1]))
    assert det is not None and det.kind == "question" and det.form == "single-select"


def _enter_due(f):
    f.to_engine.written += len(f.to_engine.buf)  # the paste is accepted by the engine
    f.to_engine.buf.clear()


def test_fs_05_a_form_opening_after_the_paste_withholds_the_enter(tx, monkeypatch):  # noqa: F811
    """The pre-paste check passed; the form opened in the gap. No Enter, the pasted line wiped."""
    f, s = tx, tx.stash
    f.tracker.reset()
    _show(monkeypatch, s, READY)
    a, b = connection()
    assert f._start_inject(a, {"text": "hello\nworld"})
    _enter_due(f)
    f._tick_inject()  # the paste is written
    _show(monkeypatch, s, form_pane(TYPING[0]))  # a question opens before our Enter
    f.inject.written_at -= 10
    f._tick_inject()
    assert f.inject is None
    assert bytes(f.to_engine.buf) == b"\x15\x15" and b"\r" not in bytes(f.to_engine.buf)
    rep = reply(b)
    assert rep["enter_withheld"] and any(r[0] == "draft-form" for r in s.audit_rows)


def test_fs_06_the_pen_client_maps_a_withheld_enter_to_a_form_refusal(monkeypatch):
    from cct import netoutbox, ptyhost

    monkeypatch.setattr(netoutbox, "typing_started", lambda: None)
    monkeypatch.setattr(
        ptyhost, "inject", lambda *a, **k: {"ok": True, "enter_withheld": "single-select"}
    )
    with pytest.raises(ptyhost.PenRefusedError, match=r"NOT typed") as ei:
        ptyhost.typed("sock", "hi")
    assert ei.value.form_open == "single-select"


def test_fs_07_an_unreadable_pane_at_enter_time_does_not_strand_the_text(tx, monkeypatch):  # noqa: F811
    from cct.errors import CctError

    f, s = tx, tx.stash
    f.tracker.reset()
    _show(monkeypatch, s, READY)
    a, b = connection()
    assert f._start_inject(a, {"text": "hello"})
    _enter_due(f)
    f._tick_inject()

    def boom(name, **kw):
        raise CctError("tmux gone")

    monkeypatch.setattr(s.tmux, "capture_pane", boom)
    f.inject.written_at -= 10
    f._tick_inject()
    assert bytes(f.to_engine.buf) == b"\r"  # the pre-paste check passed: the Enter goes


def test_fs_08_dialog_chrome_cursor_and_no_cursor_branches():
    """Both sides of the options test, called directly (the catalog answers first via form_open)."""
    cursor = ["  1. Alpha", "❯ 2. Beta"]
    assert engines._dialog_chrome(cursor)  # a cursor on a numbered option: a menu
    assert not engines._dialog_chrome(["  1. Alpha"])  # one option is a list, not a form
    assert not engines._dialog_chrome(["  1. Alpha", "  2. Beta"])  # no fixed row, no footer
    assert engines._dialog_chrome(["  1. Alpha", "  2. Beta", "  Esc to cancel"])
    assert engines._dialog_chrome(["  1. Alpha", "  2. Chat about this"])
    assert not engines._dialog_chrome(["  1. Alpha", "  2. Chat about this", "❯ "])  # answered


def _state(pane, monkeypatch):
    fr = Frame(dead=False, cursor=None, scroll=pane, plain=pane, esc=pane)
    cfg = types.SimpleNamespace(
        tmux_socket="", tmux_bin="tmux", send_settle_timeout=5, send_total_timeout=5
    )
    monkeypatch.setattr(messaging.transcripts, "time_gate_error", lambda c, m, e, raw, t: raw)
    obs = types.SimpleNamespace(pane_text=lambda: pane)
    return messaging._classify(cfg, None, "claude", obs, types.SimpleNamespace(tmux=None), "n", fr)


def test_fs_09_only_an_open_form_turns_the_send_state_blocked(monkeypatch):
    assert _state(READY, monkeypatch) == "idle"  # a ready prompt is untouched
    busy = "✻ Working… (3s · esc to interrupt)\n" + READY
    assert _state(busy, monkeypatch) != "blocked"
    assert _state(form_pane(TYPING[1]), monkeypatch) == "blocked"


def test_fs_10_the_pen_client_passes_a_plain_receipt_and_other_refusals(monkeypatch):
    from cct import netoutbox, ptyhost

    monkeypatch.setattr(netoutbox, "typing_started", lambda: None)
    monkeypatch.setattr(ptyhost, "inject", lambda *a, **k: {"ok": True, "written": 3})
    assert ptyhost.typed("sock", "hi")["written"] == 3
    monkeypatch.setattr(ptyhost, "inject", lambda *a, **k: {"ok": False, "reason": "inject-busy"})
    with pytest.raises(ptyhost.PenRefusedError):
        ptyhost.typed("sock", "hi")


def test_fs_11_no_form_at_enter_time_sends_the_enter(tx, monkeypatch):  # noqa: F811
    f, s = tx, tx.stash
    f.tracker.reset()
    _show(monkeypatch, s, READY)
    a, b = connection()
    assert f._start_inject(a, {"text": "hello"})
    _enter_due(f)
    f._tick_inject()
    f.inject.written_at -= 10
    f._tick_inject()
    assert bytes(f.to_engine.buf) == b"\r" and f.inject.form == ""
    f.to_engine.written += len(f.to_engine.buf)  # the Enter is accepted: the inject finishes
    f.to_engine.buf.clear()
    f._tick_inject()
    f._tick_inject()
    f._tick_inject()
    assert f.inject is None
    assert "enter_withheld" not in reply(b)  # the ordinary receipt is unchanged
