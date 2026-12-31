"""Busy-while-streaming (cct/streaming.py): a silent-stream engine's pane that is still printing
reads `cooking`; the measured reason is in the module docstring."""

import dataclasses

import pytest

from cct import engines, monitor, streaming
from cct.tmuxctl import Frame

NOW = 1_000_000.0
STREAM_PANE = "> hello\nfake reply from\n"  # no composer: the marker ladder says `blocked`


class _Tmux:
    """The slice of Tmux that monitor.classify touches on a live, idle-looking pane."""

    def __init__(self, text, act):
        self.text, self.act = text, act

    def pane_dead(self, name):
        return False

    def capture_pane(self, name, scrollback=None):
        return self.text

    def capture_pane_esc(self, name):
        return ""

    def cursor(self, name):
        return None

    def window_activity(self, name):
        return self.act


class _World:
    def __init__(self, cfg, tmux):
        self.cfg, self.tmux = cfg, tmux


@pytest.fixture
def silent(monkeypatch):
    """qwen's row with the flag on: markers are real, only the streaming clause is under test."""
    row = dataclasses.replace(engines.ENGINES["qwen"], silent_stream=True)
    monkeypatch.setitem(engines.ENGINES, "qwen", row)
    return row


def test_str_01_a_pane_that_printed_a_moment_ago_is_cooking(silent):
    t = _Tmux("", NOW - 2)
    for state in ("blocked", "input_busy"):
        assert streaming.promote(t, "n", "qwen", state, NOW) == "cooking"


def test_str_02_a_pane_that_went_quiet_keeps_its_verdict(silent):
    t = _Tmux("", NOW - streaming.STREAM_WINDOW_S)
    assert streaming.promote(t, "n", "qwen", "blocked", NOW) == "blocked"
    assert streaming.promote(_Tmux("", NOW - 600), "n", "qwen", "input_busy", NOW) == "input_busy"


def test_str_03_only_blocked_and_input_busy_are_promoted(silent):
    t = _Tmux("", NOW)
    for state in ("idle", "cooking", "needs_login", "usage_capped", "rate_limited", "dead-pane"):
        assert streaming.promote(t, "n", "qwen", state, NOW) == state


def test_str_04_an_engine_without_the_flag_is_never_promoted():
    t = _Tmux("", NOW)
    assert not engines.ENGINES["claude"].silent_stream
    assert streaming.promote(t, "n", "claude", "blocked", NOW) == "blocked"
    assert streaming.promote(t, "n", "no-such-engine", "blocked", NOW) == "blocked"
    assert streaming.promote(t, "n", "", "blocked", NOW) == "blocked"


def test_str_05_an_unreadable_clock_never_promotes(silent):
    assert streaming.promote(_Tmux("", None), "n", "qwen", "blocked", NOW) == "blocked"
    assert streaming.promote(object(), "n", "qwen", "blocked", NOW) == "blocked"  # a double


def test_str_06_the_clock_defaults_to_now(silent):
    import time

    assert streaming.promote(_Tmux("", int(time.time())), "n", "qwen", "blocked") == "cooking"


def test_str_07_monitor_classify_reads_a_streaming_pane_as_cooking(iso, silent):
    name = iso.name("stream")
    iso.write_mapping(name, uuid="", engine="qwen")
    live = _World(iso.cfg, _Tmux(STREAM_PANE, 9_999_999_999))
    quiet = _World(iso.cfg, _Tmux(STREAM_PANE, 1))
    assert engines.classify("qwen", STREAM_PANE) == "blocked"  # what the ladder says alone
    assert monitor.classify(iso.cfg, live, name) == "cooking"
    assert monitor.classify(iso.cfg, quiet, name) == "blocked"


class _FrameTmux(_Tmux):
    """`_Tmux` plus the one-exec `frame` read, counted."""

    def __init__(self, text, act, dead=False):
        super().__init__(text, act)
        self.dead, self.calls = dead, []

    def frame(self, name, scrollback=None):
        self.calls.append("frame")
        return Frame(dead=self.dead, cursor=None, scroll="", plain=self.text, esc="")


def test_str_08_classify_takes_all_its_reads_in_one_frame_and_agrees_with_the_loose_reads(
    iso, silent
):
    name = iso.name("stream")
    iso.write_mapping(name, uuid="", engine="qwen")
    framed, loose = _FrameTmux(STREAM_PANE, NOW), _Tmux(STREAM_PANE, NOW)
    assert monitor.classify(iso.cfg, _World(iso.cfg, framed), name) == "blocked"
    assert framed.calls == ["frame"]  # one exec carried the dead flag, the pane and the cursor
    assert monitor.classify(iso.cfg, _World(iso.cfg, loose), name) == "blocked"
    assert monitor.classify_with_pane(iso.cfg, _World(iso.cfg, framed), name)[1] == STREAM_PANE


def test_str_09_a_dead_framed_pane_is_dead_without_a_pane_and_a_blank_one_is_dormant(iso):
    dead = _FrameTmux("❯ \n", NOW, dead=True)
    assert monitor.classify_with_pane(iso.cfg, _World(iso.cfg, dead), "n") == ("dead-pane", None)
    blank = _FrameTmux("  \n", NOW)
    assert monitor.classify_with_pane(iso.cfg, _World(iso.cfg, blank), "n") == ("dormant", "  \n")
