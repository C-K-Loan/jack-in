"""P0 sbie: graced input (WSB foreground / launch) never arms the 15-min busy gate, and the grace
audit names the cell the install runs in. Fake clocks and fakes only."""

from __future__ import annotations

from test_sbie_w2 import mk as mk_installer
from test_sbie_wsbgrace import LAUNCHER, Inner, build

from plugins.sbie.sbiesignals import InputSignal, InputTracker


def test_graced_jump_then_no_input_is_not_busy():
    src, gui, tr, audit = build()
    gui.wsb_started(LAUNCHER)
    fc = gui.excuse_first_contact(Inner(lambda: None))
    fc.cell = "Cell_22"

    def during():
        src.t += 100.0
        src.raw = src.t - 1
        assert tr.poll() == 1.0

    fc.inner = Inner(during)
    fc.run("S", "a.exe", [], "n")
    src.t += 1000.0  # the next install's gate look, long after
    assert InputSignal(tr).busy() is False
    assert [a["box"] for a in audit] == ["Cell_22"]


def test_graced_jump_then_a_real_jump_is_busy_at_once():
    src, gui, tr, _ = build()
    gui.wsb_started(LAUNCHER)

    def during():
        src.t += 100.0
        src.raw = src.t - 1
        tr.poll()

    gui.excuse_first_contact(Inner(during)).run("S", "a.exe", [], "n")
    src.t += 500.0
    src.pid = 300  # The user's notepad in front, a real keypress
    src.raw = src.t - 1
    assert InputSignal(tr).busy() is True
    assert tr.last_real == src.raw


def test_a_real_jump_is_busy_as_before():
    src, _, tr, audit = build()
    src.t += 50.0
    src.raw = src.t - 1
    assert InputSignal(tr).busy() is True and audit == []


def test_a_graced_jump_first_seen_after_the_run_closed_stays_graced():
    src, gui, tr, audit = build()
    gui.wsb_started(LAUNCHER)

    def during():
        src.t += 100.0
        tr.poll()  # the box is in front here, no jump yet
        src.raw = src.t - 1  # the jump happens, nobody polls before the window closes
        src.pid = 0  # and the box is gone by the time anyone looks

    fc = gui.excuse_first_contact(Inner(during))
    fc.cell = "Cell_23"
    fc.run("S", "a.exe", [], "n")
    # __exit__ polled with the box already gone; the jump is the box's anyway
    assert tr.poll() == 1.0
    assert InputSignal(tr).busy() is False


def test_a_late_jump_with_the_box_never_in_front_is_the_users():
    src, gui, tr, _ = build()
    gui.wsb_started(LAUNCHER)
    src.pid = 300

    def during():
        src.t += 100.0
        src.raw = src.t - 1

    gui.excuse_first_contact(Inner(during)).run("S", "a.exe", [], "n")
    assert InputSignal(tr).busy() is True


def test_the_launch_grace_never_arms_busy():
    clock = [1000.0]
    raw = [1.0]
    tr = InputTracker(lambda: raw[0], lambda: clock[0])
    tr.foreground_owner = lambda: "Cell_41"
    tr.poll()
    tr.launched("Cell_41")
    clock[0], raw[0] = 1005.0, 1004.0
    assert InputSignal(tr).busy() is False
    tr.foreground_owner = lambda: None
    clock[0], raw[0] = 1010.0, 1009.0
    assert InputSignal(tr).busy() is True


def test_the_installer_tells_the_wrapper_which_cell(tmp_path):
    inst, p = mk_installer(tmp_path)
    fc = p["first_contact"]
    assert not hasattr(fc, "cell")  # a plain fake: left alone
    fc.cell = None
    inst._note_cell("Cell_9")
    assert fc.cell == "Cell_9"
