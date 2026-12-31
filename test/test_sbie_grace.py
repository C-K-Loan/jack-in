"""P0 sbie: the launch input grace (one input jump right after boxd's own launch is not the user's)
and `launch` returning the pid(s) of the started exe. Fake clocks and fakes only."""

from __future__ import annotations

import pytest
from test_sbie_w2 import IID, ITEM, Run, tree
from test_sbie_w2 import mk as mk_installer

from plugins.sbie import sbieflow, sbieschema, sbiesignals
from plugins.sbie.sbiesignals import LAUNCH_GRACE_S, ExcusedFirstContact, InputSignal, InputTracker


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def rig(owner="Cell_41"):
    clock, raw, audit, fg = Clock(1000.0), [1.0], [], [owner]
    tr = InputTracker(lambda: raw[0], clock)
    tr.on_grace = audit.append
    tr.foreground_owner = lambda: fg[0]
    tr.poll()  # baseline: the first poll is the user's (fail closed), idle since 1.0
    return clock, raw, tr, audit, fg


def test_many_jumps_inside_the_window_with_the_box_in_front_are_not_the_users():
    clock, raw, tr, audit, _ = rig()
    tr.launched("Cell_41")
    for k in range(1, 5):  # the program's fullscreen switch: several jumps
        clock.t, raw[0] = 1000.0 + 3 * k, 1000.0 + 3 * k - 1
        assert tr.poll() == 1.0
    assert InputSignal(tr).busy() is False
    assert audit[0] == {
        "verb": "input_grace",
        "ok": True,
        "reason": "launch",
        "box": "Cell_41",
        "since_launch_s": 2.0,
    }
    assert len(audit) == 4 and audit[-1]["since_launch_s"] == 11.0


def test_a_jump_with_a_non_box_window_in_front_is_the_users():
    clock, raw, tr, audit, fg = rig()
    tr.launched("Cell_41")
    fg[0] = None  # The user's own window is in front
    clock.t, raw[0] = 1004.0, 1003.0
    assert tr.poll() == 1003.0
    assert InputSignal(tr).busy() is True
    assert audit == []


def test_a_jump_after_the_window_is_the_users_even_with_the_box_in_front():
    clock, raw, tr, audit, _ = rig()
    tr.launched("Cell_41")
    clock.t, raw[0] = 1000.0 + LAUNCH_GRACE_S + 2, 1000.0 + LAUNCH_GRACE_S + 1
    assert tr.poll() == raw[0]
    assert InputSignal(tr).busy() is True
    clock.t, raw[0] = 1040.0, 999.0  # before the launch
    assert tr.poll() == 999.0
    assert audit == []


def test_without_a_launch_input_is_the_users_as_before():
    clock, raw, tr, audit, _ = rig()
    clock.t, raw[0] = 1004.0, 1003.0
    assert tr.poll() == 1003.0
    assert InputSignal(tr).busy() is True
    assert audit == []


def test_an_unreadable_or_missing_foreground_reader_is_the_users():
    clock, raw, tr, audit, _ = rig()
    tr.launched("Cell_41")
    tr.foreground_owner = lambda: 1 / 0
    clock.t, raw[0] = 1003.0, 1002.0
    assert tr.poll() == 1002.0
    tr.foreground_owner = None
    clock.t, raw[0] = 1005.0, 1004.0
    assert tr.poll() == 1004.0
    assert audit == []


def test_the_grace_needs_no_audit_sink_and_a_failing_sink_does_not_break_the_gate():
    clock, raw, tr, _, _ = rig()
    tr.on_grace = None
    tr.launched("Cell_41")
    clock.t, raw[0] = 1003.0, 1002.0
    assert tr.poll() == 1.0

    clock, raw, tr, _, _ = rig()
    tr.on_grace = lambda rec: 1 / 0
    tr.launched("Cell_41")
    clock.t, raw[0] = 1003.0, 1002.0
    assert tr.poll() == 1.0


def test_old_launches_expire():
    clock, raw, tr, _, _ = rig()
    tr.launched("Cell_41")
    clock.t, raw[0] = 1200.0, 1199.0
    assert tr.poll() == 1199.0
    assert tr._launches == []  # older than a minute: dropped


def test_a_windows_sandbox_start_arms_the_grace():
    clock, raw, tr, audit, _ = rig("windowssandbox")

    class Inner:
        def run(self, *a):
            return "r"

        def extract(self, *a):
            return ("r", "t")

    fc = ExcusedFirstContact(Inner(), tr, lambda: False)  # the sandbox is NOT the foreground window
    clock.t = 1000.0
    fc.run("S", "a.exe", [], "n")
    fc.extract("S", "a.zip", "n", "7z")
    assert len(tr._launches) == 2
    clock.t, raw[0] = 1005.0, 1003.0
    assert tr.poll() == 1.0
    assert audit and audit[0]["verb"] == "input_grace"


def test_the_gui_wires_the_launch_hook_the_audit_sink_and_the_foreground_owner():
    from test_sbie_w3 import Api, Ops, Src, gui_for

    class FgSrc(Src):
        pid = 7

        def procs(self):
            return [(8, 1, "WindowsSandboxClient.exe"), (9, 1, "notepad.exe")]

        def foreground_pid(self):
            return self.pid

    class FgApi(Api):
        def box_of(self, pid):
            return {7: "Cell_42"}.get(pid)

    src, lines = FgSrc(Ops()), []
    gui = gui_for(src, FgApi(), audit=lines.append)
    gui.launched("Cell_42")
    assert sbiesignals.LAUNCH_GRACE_S == 20.0 and gui.guard.tracker._launches
    own = gui.guard.tracker.foreground_owner
    assert own() == "Cell_42"
    src.pid = 0  # no foreground window
    assert own() is None
    src.pid = 8  # a sandbox client nobody of ours started: not ours by name alone
    assert own() is None
    gui.wsb_started(8)
    assert own() == "windowssandbox"
    src.pid = 9  # a pid in no box
    assert own() is None


# --- launch returns the pid(s) of the started exe -------------------------------------------------
class Procs:
    """A box process list that shows the exe only after `after` polls."""

    def __init__(self, after, image=r"D:\CellApps\g\bin\APP.EXE"):
        self.after, self.image, self.n = after, image, 0

    def __call__(self, box):
        self.n += 1
        if self.n <= self.after:
            return [{"pid": 3, "ppid": 1, "image": r"C:\Windows\System32\cmd.exe"}]
        return [{"pid": 3, "ppid": 1, "image": ""}, {"pid": 42, "ppid": 3, "image": self.image}]


class Time:
    def __init__(self):
        self.t, self.slept = 0.0, []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def launcher(tmp_path, procs, **kw):
    root = tmp_path / "br"
    tree(root, {"drive/D/CellApps/g/bin/app.exe": b"x"})
    tm = Time()
    inst, p = mk_installer(
        tmp_path, runner=Run(root), procs=procs, sleep=tm.sleep, now=tm.now, **kw
    )
    return inst, p, tm


def test_launch_returns_the_pids_of_the_started_exe_case_insensitively(tmp_path):
    inst, _, tm = launcher(tmp_path, Procs(after=2))
    assert inst.launch("Cell_01", "g/bin/app.exe") == {"ok": True, "pids": [42]}
    assert tm.slept == [sbieflow.LAUNCH_POLL_S] * 2


def test_launch_notes_an_exe_that_never_appeared_after_5_seconds(tmp_path):
    inst, _, tm = launcher(tmp_path, Procs(after=10**6))
    assert inst.launch("Cell_01", "g/bin/app.exe") == {
        "ok": True,
        "pids": [],
        "note": "exe not seen in the box within 5 s",
    }
    assert tm.t >= sbieflow.LAUNCH_SEEN_S


def test_launch_survives_an_unreadable_process_list(tmp_path):
    calls = []

    def procs(box):
        calls.append(box)
        if len(calls) == 1:
            raise OSError("driver")
        return [{"pid": 9, "ppid": 1, "image": "D:/CellApps/g/bin/app.exe"}]

    inst, _, _ = launcher(tmp_path, procs)
    assert inst.launch("Cell_01", "g/bin/app.exe") == {"ok": True, "pids": [9]}


def test_launch_arms_the_input_grace_before_it_starts_the_exe(tmp_path):
    order = []
    arm = lambda box: order.append(("armed", box))  # noqa: E731
    inst, p, _ = launcher(tmp_path, Procs(after=0), on_launch=arm)
    real_run = p["runner"].run
    p["runner"].run = lambda *a, **k: (order.append("run"), real_run(*a, **k))[1]
    assert inst.launch("Cell_01", "g/bin/app.exe")["ok"] is True
    assert order == [("armed", "Cell_01"), "run"]


@pytest.mark.parametrize("bad", ["../x.exe", "g/none.exe"])
def test_a_refused_launch_does_not_arm_the_grace(tmp_path, bad):
    armed = []
    inst, _, _ = launcher(tmp_path, Procs(after=0), on_launch=armed.append)
    assert inst.launch("Cell_01", bad)["ok"] is False
    assert armed == []


# --- install answers ok:false for a failed verdict; the process gets a box-local TEMP -----------
@pytest.mark.parametrize(
    ("code", "timed_out", "ok", "verdict"),
    [
        (0, False, True, "installed"),
        (3010, False, True, "needs_reboot"),
        (1, False, False, "silent_failed"),
        (None, True, False, "timeout"),
    ],
)
def test_install_ok_follows_the_verdict(tmp_path, code, timed_out, ok, verdict):
    inst, _ = mk_installer(tmp_path, runner=Run(tmp_path / "br", code=code, timed_out=timed_out))
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["ok"] is ok and rep["verdict"] == verdict
    if not ok:
        assert rep["error"] == "install_failed" and verdict in rep["detail"]
        assert "install_failed" in sbieschema.ERRORS
    else:
        assert "error" not in rep


def test_a_failed_install_with_no_exit_code_says_so(tmp_path):
    inst, _ = mk_installer(
        tmp_path,
        runner=Run(tmp_path / "br", code=None, timed_out=False, write=["drive/C/x/drivers/a.sys"]),
    )
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["verdict"] == "needs_driver" and "no exit code" in rep["detail"]


def test_manual_install_stays_ok(tmp_path):
    inst, _ = mk_installer(tmp_path)
    assert inst.install(ITEM, "Cell_01", "manual")["ok"] is True


def test_install_gives_the_runner_a_box_local_tmp_dir(tmp_path):
    seen = []
    inst, p = mk_installer(tmp_path)
    real = p["runner"].run
    p["runner"].run = lambda *a, **k: (seen.append(k.get("tmp")), real(*a, **k))[1]
    inst.install(ITEM, "Cell_01", "auto")
    assert seen == ["D:\\CellApps\\" + IID + "\\_tmp"]


# --- the grace is for the box boxd launched into, never the user's own boxes ---
def test_the_users_own_box_in_front_during_our_launch_window_is_the_users():
    clock, raw, tr, audit, fg = rig("Desktop2")
    tr.launched("Cell_41")
    clock.t, raw[0] = 1004.0, 1003.0
    assert tr.poll() == 1003.0 and InputSignal(tr).busy() is True
    assert audit == []


def test_another_cell_box_in_front_is_not_the_launched_one():
    clock, raw, tr, audit, _ = rig("Cell_42")
    tr.launched("Cell_41")
    clock.t, raw[0] = 1004.0, 1003.0
    assert tr.poll() == 1003.0 and audit == []


def test_the_launched_box_in_front_is_graced_and_the_older_launch_is_ignored():
    clock, raw, tr, audit, _ = rig("Cell_41")
    tr.launched("Cell_40")
    clock.t = 1002.0
    tr.launched("Cell_41")
    clock.t, raw[0] = 1004.0, 1003.0
    assert tr.poll() == 1.0
    assert audit[0]["box"] == "Cell_41" and audit[0]["since_launch_s"] == 1.0


def test_a_non_cell_box_is_never_graced_even_if_it_was_named_at_launch():
    clock, raw, tr, audit, _ = rig("Desktop2")
    tr.launched("Desktop2")
    clock.t, raw[0] = 1004.0, 1003.0
    assert tr.poll() == 1003.0 and audit == []


def test_the_windows_sandbox_session_is_graced_only_by_its_own_launch():
    clock, raw, tr, audit, _ = rig("windowssandbox")
    tr.launched("Cell_41")  # a boxed exe launch: the sandbox window is not its box
    clock.t, raw[0] = 1004.0, 1003.0
    assert tr.poll() == 1003.0 and audit == []
    clock.t = 1005.0
    tr.launched("windowssandbox")
    clock.t, raw[0] = 1006.0, 1005.5
    assert tr.poll() == 1003.0 and audit[0]["box"] == "windowssandbox"
