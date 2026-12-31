"""RC7 live-log fixes for W1 (sbiewin): a fake SbieDll answering like the real 5.73.8.

Every constant below is copied from BOXD_RC7_LIVE_TEST_2026-12-17.md (finding A, F and step 5/6).
"""

from __future__ import annotations

import json

import pytest

from plugins.sbie import sbiewin
from plugins.sbie.sbiebox import Boxd, SbieError

# --- the real captured values -------------------------------------------------------------------
RC_ACCESS_VIOLATION = -1073741819  # 0xC0000005: what boxd's 4-arg EnumProcessEx call got
RC_INVALID_CID = -1073741813  # 0xC000000B: QueryProcess on an unboxed pid (explorer 7772)
LIVE_PIDS = [14432, 35436, 25092]  # 5-arg call: rc 0, count 3 (35436 = the boxed notepad)
NOTEPAD = 35436


class Dll:
    """SbieDll 5.73.8: EnumProcessEx is `(box, all_sessions, which_session, pids*, count*)`."""

    def __init__(self, rc_enum=0, rc_query=None):
        self.rc_enum, self.rc_query = rc_enum, rc_query or {}
        self.enum_calls, self.boxes_left = [], ["Cell_01", "Desktop", "Cell_02"]

    def SbieApi_EnumBoxes(self, idx, buf):  # noqa: N802
        if idx + 1 >= len(self.boxes_left):
            return -1
        buf.value = self.boxes_left[idx + 1]
        return idx + 1

    def SbieApi_EnumProcessEx(self, box, all_sessions, which_session, pids, count):  # noqa: N802
        self.enum_calls.append((box, all_sessions, which_session))
        if self.rc_enum:
            return self.rc_enum
        if box != "Cell_01":
            count._obj.value = 0
            return 0
        for i, p in enumerate(LIVE_PIDS):  # NO count prefix in the array
            pids[i] = p
        count._obj.value = len(LIVE_PIDS)
        return 0

    def SbieApi_QueryProcess(self, pid, box, image, sid, session):  # noqa: N802
        pid = pid.value
        if pid in self.rc_query:
            return self.rc_query[pid]
        if pid == NOTEPAD:
            box.value, image.value = "Cell_01", "notepad.exe"
            return 0
        if pid in LIVE_PIDS:
            box.value, image.value = "Cell_01", "other.exe"
            return 0
        return RC_INVALID_CID  # explorer and every unboxed pid


def api(dll=None, runs=None, sleeps=None):
    runs = [] if runs is None else runs
    sleeps = [] if sleeps is None else sleeps
    a = sbiewin.WinSbieApi(
        dll or Dll(),
        start="Start.exe",
        run=lambda cmd, **kw: runs.append(cmd),
        sleep=sleeps.append,
    )
    a._ppids = lambda: {14432: 1, NOTEPAD: 14432}  # Toolhelp32 is Windows-only
    a._start = lambda pid: 7  # GetProcessTimes too
    return a


def test_enum_process_is_the_five_arg_call_and_reads_the_real_pids():
    dll = Dll()
    assert api(dll)._pids("Cell_01") == LIVE_PIDS
    assert dll.enum_calls == [("Cell_01", False, sbiewin.ALL_SESSIONS)]
    assert api(dll)._pids("Cell_02") == []  # an empty box is rc 0 + count 0: a real empty list


def test_a_nonzero_status_is_an_error_never_a_silent_empty_list():
    """Finding A: rc -1073741819 used to be ignored and `procs` answered []."""
    with pytest.raises(SbieError, match=r"SbieApi_EnumProcessEx: 0xc0000005"):
        api(Dll(rc_enum=RC_ACCESS_VIOLATION))._pids("Cell_01")
    boxd = Boxd(api(Dll(rc_enum=RC_ACCESS_VIOLATION)), Locks(), [], lambda r: None)
    rep = json.loads(boxd.handle('{"verb": "procs", "box": "Cell_01"}'))
    assert rep == {
        "ok": False,
        "error": "sbie_failed",
        "reason": "SbieApi_EnumProcessEx: 0xc0000005",
    }


class Locks:
    def locked(self, box):
        return False


def test_procs_and_boxes_through_the_real_shapes():
    a = api()
    assert a.boxes() == ["Cell_01", "Desktop", "Cell_02"]
    assert a.procs("Cell_01") == [
        {"pid": 14432, "ppid": 1, "image": "other.exe", "start": 7},
        {"pid": NOTEPAD, "ppid": 14432, "image": "notepad.exe", "start": 7},
        {"pid": 25092, "ppid": 0, "image": "other.exe", "start": 7},
    ]


def test_box_of_real_answers_and_the_precedence_slip():
    a = api()
    assert a.box_of(NOTEPAD) == "Cell_01"  # live: box 'Cell_01' image 'notepad.exe'
    assert a.box_of(7772) is None  # explorer: rc -1073741813, empty buffer
    # finding F: a non-zero status with a filled buffer used to return the box (rc ignored)
    with pytest.raises(SbieError, match="SbieApi_QueryProcess: 0xc0000022"):
        api(Dll(rc_query={NOTEPAD: -1073741790})).box_of(NOTEPAD)  # 0xC0000022 access denied


def test_box_of_rc0_with_an_empty_box_name_is_unboxed():
    class Empty(Dll):
        def SbieApi_QueryProcess(self, pid, box, image, sid, session):  # noqa: N802
            return 0

    assert api(Empty()).box_of(5) is None


def test_a_pid_that_vanished_while_listing_has_an_empty_image():
    gone = Dll(rc_query={25092: RC_INVALID_CID})
    assert api(gone).procs("Cell_01")[2] == {"pid": 25092, "ppid": 0, "image": "", "start": 7}


def test_kill_whole_box_reports_the_pids_that_really_went():
    """Finding A, step 6: the notepad was gone but the reply said `killed: []`."""
    state = {"alive": list(LIVE_PIDS)}

    class Dying(Dll):
        def SbieApi_EnumProcessEx(self, box, a, s, pids, count):  # noqa: N802
            for i, p in enumerate(state["alive"]):
                pids[i] = p
            count._obj.value = len(state["alive"])
            return 0

    runs, sleeps = [], []
    a = api(Dying(), runs, sleeps)
    a.run = lambda cmd, **kw: (runs.append(cmd), state.update(alive=[25092]))  # one survivor
    left = a.terminate_box("Cell_01")
    assert runs == [["Start.exe", "/box:Cell_01", "/terminate"]]
    assert left == [14432, NOTEPAD]  # 25092 is still in the box after the poll: not reported
    assert len(sleeps) == sbiewin.TERMINATE_POLLS

    state["alive"] = list(LIVE_PIDS)
    a.run = lambda cmd, **kw: state.update(alive=[])
    assert a.terminate_box("Cell_01") == LIVE_PIDS
    assert a.terminate_box("Cell_01") == []  # nothing in the box: nothing killed


def test_terminate_polls_until_the_driver_agrees():
    seq = iter([LIVE_PIDS, LIVE_PIDS, []])

    class Slow(Dll):
        def SbieApi_EnumProcessEx(self, box, a, s, pids, count):  # noqa: N802
            cur = next(seq)
            for i, p in enumerate(cur):
                pids[i] = p
            count._obj.value = len(cur)
            return 0

    sleeps = []
    assert api(Slow(), None, sleeps).terminate_box("Cell_01") == LIVE_PIDS
    assert sleeps == [0.25]  # one wait: the first look after /terminate still saw them


def test_delete_sandbox_runs_the_silent_delete():
    runs = []
    api(None, runs).delete_sandbox("Cell_01")
    assert runs == [["Start.exe", "/box:Cell_01", "delete_sandbox_silent"]]


def test_check_rc_formats_the_unsigned_status():
    sbiewin.check_rc("x", 0)
    with pytest.raises(SbieError, match="x: 0xc000000b"):
        sbiewin.check_rc("x", RC_INVALID_CID)
