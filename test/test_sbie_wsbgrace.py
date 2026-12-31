"""P0 sbie: input while the Windows Sandbox boxd started is the foreground window is boxd's.

Fake clocks and fake process tables only.
"""

from __future__ import annotations

from test_sbie_w3 import Api, Ops, Src, gui_for

from plugins.sbie.sbieflow import WSB_IMAGES
from plugins.sbie.sbiesignals import InputSignal, InputTracker
from plugins.sbie.sbieui import WSB_OWNER_IMAGES, WsbOwn

LAUNCHER, CLIENT, REMOTE, VMC = 100, 101, 102, 103
TABLE = [
    (LAUNCHER, 5, "WindowsSandbox.exe"),
    (CLIENT, LAUNCHER, "WindowsSandboxClient.exe"),
    (REMOTE, CLIENT, "WindowsSandboxRemoteSession.exe"),
    (VMC, REMOTE, "vmconnect.exe"),
    (200, 5, "WindowsSandboxClient.exe"),  # The user's own sandbox: no boxd ancestor
    (201, 200, "vmconnect.exe"),
    (300, 5, "notepad.exe"),
    (301, LAUNCHER, "notepad.exe"),  # our child but not a sandbox window
]


def test_owner_images_add_vmconnect_to_the_sandbox_images():
    assert set(WSB_OWNER_IMAGES) == {*WSB_IMAGES, "vmconnect.exe"}


def test_only_sandbox_images_under_the_launcher_boxd_started_are_ours():
    own = WsbOwn(lambda: TABLE)
    assert own.owns(CLIENT) is False  # nothing started yet
    own.started(LAUNCHER)
    for pid in (LAUNCHER, CLIENT, REMOTE, VMC):
        assert own.owns(pid) is True
    for pid in (0, 200, 201, 300, 301, 999):
        assert own.owns(pid) is False


def test_a_dead_launcher_still_resolves_its_client_and_a_new_run_forgets_the_old():
    rows = [r for r in TABLE if r[0] != LAUNCHER]
    own = WsbOwn(lambda: rows)
    own.started(LAUNCHER)
    assert own.owns(CLIENT) is True and own.owns(VMC) is True
    own.started(555)  # the next run
    assert own.owns(CLIENT) is False


def test_a_parent_cycle_does_not_hang():
    rows = [(1, 2, "a.exe"), (2, 1, "b.exe"), (CLIENT, 1, "windowssandboxclient.exe")]
    own = WsbOwn(lambda: rows)
    own.started(LAUNCHER)
    assert own.owns(CLIENT) is False


class Rig(Src):
    pid = CLIENT

    def procs(self):
        return TABLE

    def foreground_pid(self):
        return self.pid

    def raw_input(self):
        return self.raw


def build():
    src, audit = Rig(Ops()), []
    src.raw = 1.0
    gui = gui_for(src, Api(), audit=audit.append)
    tr = gui.guard.tracker
    tr.poll()  # baseline
    return src, gui, tr, audit


class Inner:
    def __init__(self, hook):
        self.hook = hook

    def run(self, *a):
        self.hook()
        return "report"

    def extract(self, *a):
        self.hook()
        return "report", "dir"


def test_foreground_jumps_over_minutes_are_ours_and_each_is_audited():
    src, gui, tr, audit = build()
    gui.wsb_started(LAUNCHER)

    def during():
        for k in range(1, 6):  # minutes into the run, far past the 20 s launch grace
            src.t += 100.0
            src.raw = src.t - 1
            assert tr.poll() == 1.0
        assert InputSignal(tr).busy() is False

    assert gui.excuse_first_contact(Inner(during)).run("S", "a.exe", [], "n") == "report"
    graces = [a for a in audit if a.get("verb") == "input_grace"]
    assert len(graces) == 5
    assert graces[0]["reason"] == "wsb_foreground" and graces[0]["box"] == "windowssandbox"
    assert graces[-1]["since_launch_s"] > 400


def test_any_other_foreground_window_is_the_users_and_aborts_as_today():
    src, gui, tr, audit = build()
    gui.wsb_started(LAUNCHER)

    def during():
        src.pid = 300  # The user's notepad is in front
        src.t += 100.0
        src.raw = src.t - 1
        assert tr.poll() == src.raw
        assert InputSignal(tr).busy() is True

    gui.excuse_first_contact(Inner(during)).extract("S", "a.zip", "n", "7z")
    assert audit == []


def test_the_sandbox_process_gone_means_normal_rules_after_the_run():
    src, gui, tr, audit = build()
    gui.wsb_started(LAUNCHER)
    gui.excuse_first_contact(Inner(lambda: None)).run("S", "a.exe", [], "n")
    src.t += 100.0
    src.raw = src.t - 1  # input after the run ended, sandbox window "in front" still
    assert tr.poll() == src.raw
    assert audit == []


def test_a_sandbox_not_started_by_boxd_does_not_count():
    src, gui, tr, audit = build()
    gui.wsb_started(LAUNCHER)
    src.pid = 200  # The user's own WindowsSandboxClient

    def during():
        src.t += 100.0
        src.raw = src.t - 1
        assert tr.poll() == src.raw

    gui.excuse_first_contact(Inner(during)).run("S", "a.exe", [], "n")
    assert audit == []


def test_an_excuse_without_a_reason_or_sink_is_silent():
    t = {"now": 1000.0}
    raw = [1.0]
    tr = InputTracker(lambda: raw[0], lambda: t["now"])
    tr.poll()
    with tr.excusing(lambda: True):  # a UIA act: no reason, no audit
        t["now"], raw[0] = 1001.0, 1000.0
        assert tr.poll() == 1.0
    sink = []
    tr.on_grace = sink.append
    with tr.excusing(lambda: True):
        t["now"], raw[0] = 1003.0, 1002.0
        tr.poll()
    assert sink == []
    with tr.excusing(lambda: True, "wsb_foreground"):
        tr.on_grace = lambda rec: 1 / 0  # an audit failure never makes the user busy-looking
        t["now"], raw[0] = 1005.0, 1004.0
        assert tr.poll() == 1.0
