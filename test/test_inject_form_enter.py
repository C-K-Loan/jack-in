"""review-1216 / #1186: the tmux keystroke path (_inject) fired Enter into a form that opened
after the paste. The pen withholds this Enter (_withhold_enter, P0 2026-12-15); _inject now
re-checks too."""

import types

import pytest
from test_formsend import READY
from test_prm import pane as form_pane

from cct import messaging
from cct.errors import EXIT_BLOCKED, CctError


class Tmux:
    def __init__(self, form=True, capture_raises=False):
        self.pasted, self.enters, self.form, self.capture_raises = False, 0, form, capture_raises

    def has_human_client(self, name):
        return False

    def capture_pane(self, name, scrollback=0):
        if self.pasted and self.capture_raises:
            raise CctError("gone")
        # idle prompt until our paste lands; then the turn opens an AskUserQuestion
        return form_pane("claude-ask-real-navigate.txt") if self.pasted and self.form else READY

    def run(self, *a, **kw):
        self.pasted = self.pasted or "paste-buffer" in a  # branchless: _inject pastes in ONE run
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def send_enter(self, name):
        self.enters += 1
        return True


def _inject(tmp_path, monkeypatch, tmux):
    monkeypatch.setattr(messaging, "_clear_or_recover_residue", lambda *a, **k: None)
    monkeypatch.setattr(messaging, "_note_typed", lambda *a, **k: None)
    monkeypatch.setattr("cct.tmuxctl.await_typed", lambda *a, **k: None)
    monkeypatch.setattr(messaging, "_verify_input_line", lambda *a, **k: None)
    cfg = types.SimpleNamespace(test_hook=lambda k: "", cct_dir=str(tmp_path))
    messaging._inject(cfg, types.SimpleNamespace(tmux=tmux), "t", "claude", "hello from a replay")


def test_tmux_inject_withholds_enter_from_a_form_opened_after_the_paste(tmp_path, monkeypatch):
    tmux = Tmux()
    with pytest.raises(CctError) as ei:
        _inject(tmp_path, monkeypatch, tmux)
    assert tmux.enters == 0, "Enter fired into an open AskUserQuestion"
    e = ei.value
    assert e.exit_code == EXIT_BLOCKED and e.queueable and e.bounce_reason == "dialog"
    assert "Enter NOT pressed" in str(e) and "QUEUED" in e.park_note


def test_tmux_inject_still_presses_enter_when_no_form(tmp_path, monkeypatch):
    tmux = Tmux(form=False)
    _inject(tmp_path, monkeypatch, tmux)
    assert tmux.enters == 1


def test_tmux_inject_unreadable_pane_does_not_strand_the_text(tmp_path, monkeypatch):
    tmux = Tmux(capture_raises=True)
    _inject(tmp_path, monkeypatch, tmux)
    assert tmux.enters == 1


def test_replay_unenters_a_row_whose_enter_was_withheld_for_a_form(tmp_path, monkeypatch):
    """The replayer marks `entered` before the Enter; a form refusal fired NO key, so the row goes
    back to `open` (else a transcript-less engine would never retype it)."""
    import io

    from cct import outbox

    row = {"id": "m1", "pane_text": "hello"}
    calls = []
    monkeypatch.setattr(outbox, "inflight", lambda cfg, name: [row])
    monkeypatch.setattr(outbox, "_found", lambda jf, r: False)
    monkeypatch.setattr(outbox, "_pane_ready", lambda *a: True)
    monkeypatch.setattr(outbox, "_mark_twins", lambda *a: None)
    monkeypatch.setattr(outbox, "unenter", lambda cfg, name, msg_id: calls.append(msg_id))
    monkeypatch.setattr("cct.errlog.note", lambda *a, **k: None)
    monkeypatch.setattr(outbox, "_say", lambda *a, **k: None)

    def refuse(*a, **k):
        err = CctError("form", EXIT_BLOCKED)
        err.queueable = True
        raise err

    monkeypatch.setattr(messaging, "_inject", refuse)
    live = (None, None, None, [row])
    got = outbox._replay_keys(None, None, "t", "claude", (row, "retype"), live, None, io.StringIO())
    assert got == ("stop", "") and calls == ["m1"]
    # a refusal that is not queueable leaves the journal alone
    monkeypatch.setattr(messaging, "_inject", lambda *a, **k: (_ for _ in ()).throw(CctError("x")))
    outbox._replay_keys(None, None, "t", "claude", (row, "retype"), live, None, io.StringIO())
    assert calls == ["m1"]
