"""Round 2, W3 live fixes (RC12 log): Job without UI limits, boxd's own act, WSB first contact."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_sbie_w3 import Api, Clock, Ops, Rig, Src, gui_for, snapshot

from plugins.sbie import sbiewinui
from plugins.sbie.sbieflow import WSB_IMAGES
from plugins.sbie.sbiesignals import ExcusedFirstContact, InputSignal, InputTracker

ROOT = Path(__file__).resolve().parent.parent


# --- (1) the Job: no UI restriction bit, everything else kept ---------------------------------
def test_job_has_no_ui_restriction_and_keeps_the_other_bounds():
    # RC12 W3-Q: each of 0x2 / 0x4 / 0x10 / 0x80 alone blinds the worker; UI_LIMITS=0 worked
    assert sbiewinui.UI_LIMITS == 0
    text = Path(sbiewinui.__file__).read_text()
    assert "JOB_UI_LIMIT" not in text and "wintypes.DWORD(UI_LIMITS)" not in text
    base = sbiewinui.job_limit_flags(no_children=False)
    final = sbiewinui.job_limit_flags(no_children=True)
    # kill-on-close | process memory | job memory | die-on-exception (exact), then + active process
    assert base == 0x2000 | 0x100 | 0x200 | 0x400 == 0x2700
    assert final == base | 0x8 == 0x2708
    for bit in (0x2, 0x4, 0x10, 0x80):  # not a UI bit smuggled into the limit flags either
        assert sbiewinui.UI_LIMITS & bit == 0
    # memory + CPU caps stay, one process in the end (the 12.11 bounds)
    assert sbiewinui.CPU_ENABLE_HARD_CAP == 0x5 and 0 < sbiewinui.CPU_RATE <= 2500
    assert 0 < sbiewinui.WORKER_MEMORY <= 1 << 30
    assert "ActiveProcessLimit = 1" in text and "JOB_CPU_RATE, cpu_t(" in text


# --- (2) boxd's own act is not the user's input ---
@pytest.mark.parametrize("action", ["invoke", "expand", "collapse", "toggle", "select"])
def test_an_input_producing_act_is_boxds_own(rig, action):
    els = snapshot(rig)
    rig.worker.replies = [{"ok": True}]
    rig.worker.on_call = lambda: rig.raw.__setitem__(0, rig.clock.t)  # Notepad File menu (W3-R)
    rep = rig.call(verb="act", box="Cell_01", element=els[1]["id"], action=action)
    assert rep == {"ok": True}
    assert rig.api.terminated == [] and rig.audit == []  # no input_abort, no box killed
    rig.worker.on_call = None
    assert rig.tracker.poll() == 1.0  # last REAL input did not move: no 15-min busy either
    assert InputSignal(rig.tracker).busy() is False


def test_set_text_is_not_excused_and_real_input_during_it_aborts(rig):
    els = snapshot(rig)
    rig.worker.replies = [{"ok": True}]
    rig.worker.on_call = rig.user_types
    rep = rig.call(verb="act", box="Cell_01", element=els[0]["id"], action="set_text", value="x")
    assert rep == {"ok": False, "error": "input_abort"}
    assert rig.api.terminated == ["Cell_01"]


@pytest.mark.parametrize("offset", [-0.5, 1.0])
def test_input_outside_the_act_window_is_still_the_users(rig, offset):
    els = snapshot(rig)
    rig.worker.replies = [{"ok": True}]
    rig.worker.on_call = lambda: rig.raw.__setitem__(0, rig.clock.t + offset)
    rep = rig.call(verb="act", box="Cell_01", element=els[1]["id"], action="invoke")
    assert rep == {"ok": False, "error": "input_abort"}  # before the act began / after it ended
    assert rig.api.terminated == ["Cell_01"]


def test_the_act_window_closes_with_the_act(rig):
    els = snapshot(rig)
    rig.worker.replies = [{"ok": False, "error": "gone"}]
    assert rig.call(verb="act", box="Cell_01", element=els[1]["id"], action="invoke")["ok"] is False
    rig.clock.t += 2.0  # The user types after the act returned: not excused
    rig.user_types()
    assert rig.tracker.poll() == rig.raw[0]


# --- (3) a Windows Sandbox first contact that boxd started ------------------------------------
class Fg:
    def __init__(self, wsb=True):
        self.wsb = wsb

    def __call__(self):
        if self.wsb is None:
            raise OSError("GetForegroundWindow")
        return self.wsb


def mk(raw0=1.0):
    clock, raw = Clock(1000.0), [raw0]
    return clock, raw, InputTracker(lambda: raw[0], clock)


def test_input_while_a_wsb_window_is_foreground_is_the_sandboxs():
    clock, raw, tr = mk()
    tr.poll()
    with tr.excusing(Fg(True)):
        clock.t = 1100.0
        raw[0] = 1099.0  # 100 s into a cold boot, nobody at the PC (W2-T)
        assert tr.poll() == 1.0
    assert InputSignal(tr).busy() is False


@pytest.mark.parametrize("who", [False, None])  # another window is foreground / unreadable
def test_input_with_another_foreground_window_is_the_users_even_during_the_run(who):
    clock, raw, tr = mk()
    tr.poll()
    with tr.excusing(Fg(who)):
        clock.t = 1100.0
        raw[0] = 1099.0
        assert tr.poll() == 1099.0  # real user input is still detected
    assert InputSignal(tr).busy() is True


def test_the_excuse_is_bounded_to_the_run():
    clock, raw, tr = mk()
    tr.poll()
    raw[0] = 999.0  # before the run: the user's
    assert tr.poll() == 999.0
    with tr.excusing(Fg(True)):
        clock.t = 1010.0
    clock.t = 1011.0
    raw[0] = 1011.0  # after the run (past the slack): the user's
    assert tr.poll() == 1011.0


def test_exit_classifies_pending_input_while_the_window_is_still_open():
    clock, raw, tr = mk()
    tr.poll()
    answers = [True, False]  # WSB is foreground at the exit poll; gone after the block
    with tr.excusing(lambda: answers.pop(0)):
        clock.t = 1050.0
        raw[0] = 1049.9  # nobody polled yet
    assert tr.poll() == 1.0  # exit's own poll saw it while WSB was foreground
    assert answers == [False]


def test_a_broken_clock_at_exit_does_not_break_first_contact():
    clock, raw, tr = mk()
    tr.poll()
    tr.raw = lambda: 1 / 0
    with tr.excusing(Fg(True)):
        clock.t = 1001.0
    assert tr._excuses[0].end == 1001.0


def test_closed_excuses_are_pruned_open_ones_are_kept():
    clock, raw, tr = mk()
    tr.poll()
    with tr.excusing(Fg(True)):
        pass
    open_block = tr.excusing(Fg(True))
    open_block.__enter__()
    clock.t = 2000.0
    tr.poll()
    assert tr._excuses == [open_block]
    open_block.__exit__()


class FakeFirstContact:
    def __init__(self, on_boot=None, error=None):
        self.on_boot, self.error, self.calls = on_boot, error, []

    def run(self, staged, exe_rel, argv, nonce):
        self.calls.append(("run", staged, exe_rel, argv, nonce))
        return self._go("report")

    def extract(self, staged, archive_rel, nonce, sevenzip_dir):
        self.calls.append(("extract", staged, archive_rel, nonce, sevenzip_dir))
        return self._go(("report", "tree"))

    def _go(self, out):
        if self.on_boot:
            self.on_boot()
        if self.error:
            raise self.error
        return out


def test_excused_first_contact_delegates_and_excuses_both_entry_points():
    clock, raw, tr = mk()
    tr.poll()
    inner = FakeFirstContact(on_boot=lambda: raw.__setitem__(0, clock.t))
    fc = ExcusedFirstContact(inner, tr, Fg(True))
    assert fc.run("S", "setup.exe", ["a"], "n1") == "report"
    assert fc.extract("S", "a.zip", "n2", "7z") == ("report", "tree")
    assert [c[0] for c in inner.calls] == ["run", "extract"]
    assert tr.poll() == 1.0 and all(e.end != float("inf") for e in tr._excuses)


def test_excused_first_contact_closes_the_excuse_when_the_run_raises():
    clock, raw, tr = mk()
    tr.poll()
    fc = ExcusedFirstContact(FakeFirstContact(error=OSError("wsb")), tr, Fg(True))
    with pytest.raises(OSError, match="wsb"):
        fc.run("S", "setup.exe", [], "n")
    assert tr._excuses[0].end != float("inf")


def test_build_gui_excuses_only_when_our_sandbox_window_is_foreground():
    src = Src(Ops())
    rows = [(10, 1, "WindowsSandbox.exe"), (11, 10, "WindowsSandboxClient.exe"), (12, 1, "x.exe")]
    src.procs = lambda: rows
    gui = gui_for(src, Api())
    gui.wsb_started(10)
    seen = []
    src.foreground_pid = lambda: seen[-1]
    fc = gui.excuse_first_contact(FakeFirstContact())
    assert isinstance(fc, ExcusedFirstContact)
    for pid, want in [(11, True), (12, False), (0, False)]:
        seen.append(pid)
        assert fc.who() is want
    assert set(WSB_IMAGES) == {
        "windowssandbox.exe",
        "windowssandboxclient.exe",
        "windowssandboxremotesession.exe",
    }


def test_real_wiring_and_worker_comments_match():
    main = (ROOT / "plugins" / "sbie" / "sbiemain.py").read_text()
    assert "excuse_first_contact(" in main  # the real first contact is wrapped
    assert "on_pid=guis[0].wsb_started" in main  # and boxd's own launcher pid reaches the guard
    text = (ROOT / "plugins" / "sbie" / "etc" / "uia-worker.ps1").read_text()
    assert "NO UI restrictions" in text


@pytest.fixture
def rig():
    return Rig()
