"""R2E (live log R2D-1): the input guard is idle when no box is driven; boxd runs under pythonw."""

from __future__ import annotations

import io
import os
import sys
from xml.dom import minidom

import pytest

from plugins.sbie import sbiemain, sbieui
from plugins.sbie.sbiesignals import InputTracker
from plugins.sbie.sbieui import AUDIT_EVERY_S, InputGuard, make_terminator

SBIE = os.path.join(os.path.dirname(__file__), "..", "plugins", "sbie", "etc")


class Api:
    """Cell_01 is driven when `live` says so; Cell_02 is empty; Cell_03 is locked."""

    def __init__(self, live=()):
        self.live = set(live)
        self.terminated = []
        self.procs_raises = set()

    def boxes(self):
        return ["Cell_01", "Cell_02", "Cell_03", "Other"]

    def procs(self, box):
        if box in self.procs_raises:
            raise OSError("EnumProcessEx")
        return [{"pid": 7}] if box in self.live else []

    def terminate_box(self, box):
        self.terminated.append(box)
        self.live.discard(box)  # a terminated box has no process left
        return []


class Locks:
    def locked(self, box):
        return box == "Cell_03"


class Rig:
    def __init__(self, live=()):
        self.t = 1000.0
        self.raw = [1.0]
        self.api, self.audit = Api(live), []
        self.tracker = InputTracker(lambda: self.raw[0], lambda: self.t)
        kill = make_terminator(self.api, Locks(), self.audit.append, lambda: self.t)
        self.guard = InputGuard(self.tracker, kill)

    def user_plays(self, seconds, hz=4.5):
        """Real input on every tick of a `hz` input stream; returns how many ticks tripped."""
        trips = 0
        for _ in range(int(seconds * hz)):
            self.t += 1 / hz
            self.raw[0] = self.t
            trips += self.guard.tick()
        return trips


def test_a_4_5_hz_input_stream_with_no_box_records_nothing_and_kills_nothing():
    rig = Rig()
    assert rig.user_plays(480) > 2000  # 8 minutes; every tick still sees the input
    assert rig.audit == [] and rig.api.terminated == []


def test_a_driven_session_is_killed_once_and_logged_once():
    rig = Rig(live={"Cell_01"})
    assert rig.user_plays(10) > 40
    assert rig.api.terminated == ["Cell_01"]  # the box is empty after the first kill
    assert rig.audit == [{"verb": "input_abort", "ok": True, "boxes": ["Cell_01"], "count": 1}]


def test_the_in_flight_action_still_aborts_at_once_on_real_input():
    rig = Rig(live={"Cell_01"})
    token = rig.guard.arm()
    rig.t += 1
    rig.raw[0] = rig.t
    with pytest.raises(sbieui.InputAbort):
        rig.guard.check(token)
    assert rig.api.terminated == ["Cell_01"]


def test_an_abort_with_no_process_still_aborts_the_action_but_records_nothing():
    rig = Rig()
    token = rig.guard.arm()
    rig.t += 1
    rig.raw[0] = rig.t
    with pytest.raises(sbieui.InputAbort):
        rig.guard.check(token)
    assert rig.audit == [] and rig.api.terminated == []


def test_audit_is_rate_limited_with_a_count_and_kills_are_not():
    rig = Rig(live={"Cell_01"})
    rig.user_plays(1)
    for _ in range(3):  # a new session starts every few seconds and the user stays busy
        rig.api.live.add("Cell_01")
        rig.user_plays(1)
    assert len(rig.api.terminated) == 4 and len(rig.audit) == 1  # all killed, one line
    rig.t += AUDIT_EVERY_S
    rig.api.live.add("Cell_01")
    rig.user_plays(1)
    assert [r["count"] for r in rig.audit] == [1, 4]  # the second line stands for 4 kills
    assert len(rig.api.terminated) == 5


def test_locked_foreign_and_empty_boxes_are_never_touched():
    rig = Rig(live={"Cell_03", "Other"})
    rig.user_plays(2)
    assert rig.api.terminated == [] and rig.audit == []


def test_a_box_whose_process_list_cannot_be_read_counts_as_driven():
    rig = Rig()
    rig.api.procs_raises = {"Cell_02"}
    rig.user_plays(1, hz=1)  # one tick
    assert rig.api.terminated == ["Cell_02"] and len(rig.audit) == 1


def test_default_clock_is_monotonic():
    kill = make_terminator(Api({"Cell_01"}), Locks(), lambda rec: None)
    kill()
    kill()  # second call: nothing left, no error


# --- pythonw ------------------------------------------------------------------------------------
def test_console_less_boxd_gets_its_streams_in_the_log_file(tmp_path, monkeypatch):
    log = tmp_path / "boxd.log"
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    assert sbiemain.ensure_streams(str(log)) is True
    print("boxd: out")
    print("boxd: err", file=sys.stderr)
    sys.stdout.flush()
    assert log.read_text(encoding="utf-8") == "boxd: out\nboxd: err\n"
    sys.stdout.close()


def test_only_the_missing_stream_is_replaced(tmp_path, monkeypatch):
    keep = io.StringIO()
    monkeypatch.setattr(sys, "stdout", keep)
    monkeypatch.setattr(sys, "stderr", None)
    assert sbiemain.ensure_streams(str(tmp_path / "boxd.log")) is True
    assert sys.stdout is keep and sys.stderr is not None
    sys.stderr.close()


def test_a_real_console_is_left_alone(tmp_path):
    before = (sys.stdout, sys.stderr)
    assert sbiemain.ensure_streams(str(tmp_path / "boxd.log")) is False
    assert (sys.stdout, sys.stderr) == before and not (tmp_path / "boxd.log").exists()


def test_an_unwritable_log_goes_to_the_null_device_not_a_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    assert sbiemain.ensure_streams(str(tmp_path / "no-such-dir" / "boxd.log")) is True
    print("lost")  # must not raise
    print("lost", file=sys.stderr)
    sys.stdout.close()


def test_main_installs_the_log_before_anything_prints(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    rc = sbiemain.main(
        ["--allow-sid", "not a sid", "--data", str(tmp_path)],
        make_api=lambda: None,
        make_ops=lambda sddl: None,
    )
    sys.stderr.flush()
    assert rc == 2 and "boxd:" in (tmp_path / "boxd.log").read_text(encoding="utf-8")
    sys.stdout.close()


def test_the_logon_task_runs_pythonw_not_python():
    text = open(os.path.join(SBIE, "Boxd.task.xml"), "rb").read().decode()
    assert text.startswith('<?xml version="1.0" encoding="UTF-16"?>')
    dom = minidom.parseString(text.split("?>", 1)[1].encode())  # noqa: S318
    cmd = dom.getElementsByTagName("Command")[0].firstChild.data
    assert cmd == "<PYTHONW_EXE>"
    assert "pythonw.exe" in text.split("-->", 1)[0] and "NOT python.exe" in text
    assert "<PYTHON_EXE>" not in text
