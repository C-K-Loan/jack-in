"""HERDR-SPEED D: the wait between typing a slash command and its Enter ends when it shows."""

import pytest

from cct.errors import CctError
from cct.tmuxctl import await_typed


class _Clock:
    def __init__(self):
        self.t = 0.0
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


class _Tmux:
    def __init__(self, clock, appears_at=None, boom=False, shown="/rename a-b"):
        self.clock, self.appears_at, self.boom, self.shown = clock, appears_at, boom, shown
        self.reads = 0

    def capture_pane(self, name):
        self.reads += 1
        if self.boom:
            raise CctError("no pane")
        if self.appears_at is not None and self.clock.t >= self.appears_at:
            return f"header\n❯ {self.shown}\n"
        return "header\n❯ \n"


def _run(tmux, clock, **kw):
    await_typed(tmux, "x", "/rename a-b", sleep=clock.sleep, clock=clock.now, **kw)
    return clock.t


def test_atp_01_visible_at_once_ends_after_the_floor_not_the_full_budget():
    c = _Clock()
    assert _run(_Tmux(c, appears_at=0.0), c) == pytest.approx(0.05)


def test_atp_02_a_slow_tui_is_waited_for_until_the_line_shows():
    c = _Clock()
    spent = _run(_Tmux(c, appears_at=0.2), c)
    assert 0.2 <= spent <= 0.3  # waited for the echo (+floor, capped at the old fixed wait)


def test_atp_03_never_visible_costs_exactly_the_old_fixed_wait():
    c = _Clock()
    t = _Tmux(c)
    assert _run(t, c) == pytest.approx(0.3)
    assert t.reads >= 5  # it kept looking


def test_atp_04_an_unreadable_pane_keeps_the_whole_fixed_wait():
    c = _Clock()
    t = _Tmux(c, boom=True)
    assert _run(t, c) == pytest.approx(0.3)
    assert t.reads == 1  # did not hammer an unreadable pane


def test_atp_05_a_wrapped_line_still_matches_whitespace_free():
    c = _Clock()
    t = _Tmux(c, appears_at=0.0, shown="/ren ame\n  a-b")
    assert _run(t, c) == pytest.approx(0.05)


def test_atp_06_the_injection_lock_is_polled_every_10ms_not_50(monkeypatch):
    from cct import throttle

    answers = iter([False, False, False, True])
    slept = []
    monkeypatch.setattr(throttle, "_try_lock", lambda fh: next(answers))
    monkeypatch.setattr(throttle.time, "sleep", slept.append)
    throttle._acquire(object(), "/x/lock", 5.0)
    assert slept == [0.01, 0.01, 0.01]
