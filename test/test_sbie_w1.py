"""W1: the pipe server loop, DACL, box lock files, audit fail-closed, boxd wiring (all fakes)."""

from __future__ import annotations

import json
import os
import threading

import pytest

from plugins.sbie import sbiemain, sbienames, sbiepipe
from plugins.sbie.sbiebox import AuditLog, Boxd, FilePlayLocks, SbieError, cell_boxes
from plugins.sbie.sbiebusy import busy_reason


class Api:
    def __init__(self, own=None, me=99):
        self.pool = ["Cell_01", "Desktop", "Desktop2", "Desktop3", "Cell_02"]
        self.proc = {10: "Cell_01", 20: "Cell_02", 30: "Desktop", me: own}

    def boxes(self):
        return self.pool

    def procs(self, box):
        return [{"pid": p, "ppid": 1, "image": "x"} for p, b in self.proc.items() if b == box]

    def box_of(self, pid):
        return self.proc.get(pid)

    def kill_pid(self, box, pid):
        del self.proc[pid]
        return True


class NoLocks:
    def locked(self, box):
        return False


class FakeOps:
    def __init__(self, clients, taken=False):
        self.clients, self.taken = list(clients), taken  # (pid, line|None)
        self.cur = None
        self.out, self.created, self.closed = [], [], 0
        self.accepts, self.wakes = 0, 0

    def create(self, *, first):
        if first and self.taken:
            raise sbiepipe.PipeTaken("x")
        self.created.append(first)
        return len(self.created)

    def accept(self, handle):
        self.accepts += 1
        if not self.clients:
            raise OSError("gone")
        self.cur = self.clients.pop(0)

    def client_pid(self, handle):
        return self.cur[0]

    def read_line(self, handle, limit):
        return self.cur[1]

    def write(self, handle, data):
        self.out.append(json.loads(data))

    def close(self, handle):
        self.closed += 1


def run(ops, api=None, signals=(), audit=None):
    api = api or Api()
    log = [] if audit is None else audit
    boxd = Boxd(api, NoLocks(), list(signals), log.append)
    n = len(ops.clients)
    sbiepipe.serve(ops, boxd, api, log.append, lambda: ops.accepts > n, own_pid=99)
    return log


def test_serve_replies_one_line_per_client_and_reopens():
    ops = FakeOps([(5, b'{"verb": "status"}'), (5, b'{"verb": "procs", "box": "Cell_01"}')])
    run(ops)
    assert ops.out[0]["boxes"] == 2 and ops.out[1]["procs"][0]["pid"] == 10
    assert ops.created[0] is True and set(ops.created[1:]) == {False}


def test_boxed_client_is_refused_and_audited():
    ops = FakeOps([(10, b'{"verb": "status"}')])
    log = run(ops)
    assert ops.out == [{"ok": False, "error": "not_allowed"}]
    assert log[0]["reason"] == "boxed_client"


def test_long_or_missing_line_is_bad_request():
    ops = FakeOps([(5, None)])
    log = run(ops)
    assert ops.out[0]["error"] == "bad_request" and log[0]["reason"] == "line"


def test_io_error_is_audited_and_the_loop_continues():
    ops = FakeOps([(5, b'{"verb": "status"}')])

    def boom(handle, data):
        raise OSError("pipe broke")

    ops.write = boom
    log = run(ops)
    assert log[-1]["error"] == "rpc_failed" and log[-1]["reason"] == "OSError"


def test_squatter_and_boxed_boxd_refuse_to_serve():
    with pytest.raises(sbiepipe.PipeTaken):
        run(FakeOps([], taken=True))
    api = Api(own="Cell_01")
    with pytest.raises(sbiepipe.PipeTaken, match="inside a box"):
        run(FakeOps([]), api=api)


def test_dacl_is_protected_and_names_only_the_given_sids():
    sddl = sbiepipe.dacl_sddl(["S-1-5-21-1-2-3-1001", "S-1-5-21-1-2-3-1002"])
    # RC7 finding B: no NU deny (it also hit the local ssh token); exactly the two allow ACEs
    assert sddl == "D:P(A;;GA;;;S-1-5-21-1-2-3-1001)(A;;GA;;;S-1-5-21-1-2-3-1002)"
    assert "(D;" not in sddl
    for bad in ([], ["Everyone"], ["S-1-5-1;x"], ["S-1-"]):
        if bad == ["S-1-"]:
            assert sbiepipe.dacl_sddl(bad)  # shape only; a short SID still passes the grammar
        else:
            with pytest.raises(ValueError):
                sbiepipe.dacl_sddl(bad)


def test_cell_boxes_hides_every_other_box():
    assert cell_boxes(["Desktop", "Cell_01", "Cell_1", "Desktop3", "cell_02", "Cell_07"]) == [
        "Cell_01",
        "Cell_07",
    ]


def test_play_lock_files_fail_closed(tmp_path):
    d = tmp_path / "locks"
    d.mkdir()
    (d / "Cell_02.lock").write_text("")
    locks = FilePlayLocks(str(d))
    assert locks.locked("Cell_02") and not locks.locked("Cell_01")
    assert FilePlayLocks(str(tmp_path / "missing")).locked("Cell_01")  # unreadable = all locked


def test_mutating_verb_is_not_run_when_the_audit_log_is_unwritable():
    api = Api()

    def audit(rec):
        raise OSError("disk full")

    boxd = Boxd(api, NoLocks(), [], audit)
    rep = json.loads(boxd.handle('{"verb": "kill", "box": "Cell_01", "pid": 10}'))
    assert rep["error"] == "audit_failed" and 10 in api.proc
    # a read-only verb still answers; its after-the-fact record failing changes nothing
    assert json.loads(boxd.handle('{"verb": "procs", "box": "Cell_01"}'))["ok"] is True


def test_kill_intent_is_logged_before_the_result():
    log: list = []
    api = Api()
    boxd = Boxd(api, NoLocks(), [], log.append)
    boxd.handle('{"verb": "kill", "box": "Cell_01", "pid": 10}')
    assert [r.get("phase", "done") for r in log] == ["intent", "done"]


def test_main_wires_gate_closed_and_serves(tmp_path, capsys):
    (tmp_path / "locks").mkdir()
    ops = FakeOps([(5, b'{"verb": "reset", "box": "Cell_01"}'), (5, b'{"verb": "status"}')])
    seen = {}

    def make_ops(sddl):
        seen["sddl"] = sddl
        return ops

    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path)],
        make_api=Api,
        make_ops=make_ops,
        stop=lambda: ops.accepts > 2,
    )
    assert rc == 0 and seen["sddl"] == "D:P(A;;GA;;;S-1-5-21-9)"
    assert ops.out[0] == {
        "ok": False,
        "error": sbienames.code("user_busy"),
        "reason": "idle_gate_unwired",
    }
    assert ops.out[1]["busy"] == "idle_gate_unwired"
    first = json.loads((tmp_path / "audit.log").read_text().splitlines()[0])
    assert first["verb"] == "start" and first["gate"] == "on"


def test_probe_flag_opens_the_gate_and_says_so(tmp_path):
    (tmp_path / "locks").mkdir()
    assert sbiemain.signals_for(probe_without_gate=True) == []
    assert busy_reason(sbiemain.signals_for(probe_without_gate=False)) == "idle_gate_unwired"
    ops = FakeOps([(5, b'{"verb": "procs", "box": "Cell_01"}')])
    sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path), "--probe-without-gate"],
        make_api=Api,
        make_ops=lambda s: ops,
        stop=lambda: ops.accepts > 1,
    )
    assert ops.out[0]["ok"] is True
    assert json.loads((tmp_path / "audit.log").read_text().splitlines()[0])["gate"] == "off"


def test_main_bad_sid(tmp_path):
    assert sbiemain.main(["--allow-sid", "Everyone"], make_api=Api, make_ops=lambda s: 1 / 0) == 2


def test_second_copy_exits_3_before_any_audit_guard_or_box_action(tmp_path, capsys):
    """RC7 finding D: the lock is the first act: no audit line, no api, no gui, no terminate."""
    (tmp_path / "locks").mkdir()
    touched = []

    never = lambda *a: touched.append(a)  # noqa: E731 - one line, so no dead body to cover

    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path)],
        make_api=lambda: never("api"),
        make_ops=lambda s: FakeOps([], taken=True),
        make_gui=lambda *a: never("gui"),
        make_installer=lambda *a: never("installer"),
    )
    assert rc == 3 and touched == [] and not (tmp_path / "audit.log").exists()
    assert "owns the pipe" in capsys.readouterr().err


def test_boxed_boxd_is_audited_and_exits_3_and_closes_the_lock(tmp_path):
    (tmp_path / "locks").mkdir()
    ops = FakeOps([])
    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path)],
        make_api=lambda: Api(own="Cell_01", me=os.getpid()),
        make_ops=lambda s: ops,
        stop=lambda: True,
    )
    last = json.loads((tmp_path / "audit.log").read_text().splitlines()[-1])
    assert rc == 3 and last["error"] == "pipe_taken" and ops.closed == 1


def test_main_exits_4_when_the_driver_cannot_say_whether_boxd_is_boxed(tmp_path):
    (tmp_path / "locks").mkdir()

    class Broken(Api):
        def box_of(self, pid):
            raise SbieError("SbieApi_QueryProcess: 0xc0000022")

    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path)],
        make_api=Broken,
        make_ops=lambda s: FakeOps([]),
    )
    last = json.loads((tmp_path / "audit.log").read_text().splitlines()[-1])
    assert rc == 4 and last["error"] == "sbie_failed" and "0xc0000022" in last["reason"]


def test_pipe_busy_231_and_access_denied_both_mean_taken_only_for_the_first_instance():
    """The exact RC7 failure: `OSError: [Errno 231] CreateNamedPipeW` instead of exit 3."""
    for err in (231, 5):
        assert isinstance(sbiepipe.create_failure("p", err, first=True), sbiepipe.PipeTaken)
        exc = sbiepipe.create_failure("p", err, first=False)
        assert isinstance(exc, OSError) and exc.errno == err
    other = sbiepipe.create_failure("p", 87, first=True)
    assert isinstance(other, OSError) and str(other) == "[Errno 87] CreateNamedPipeW"


def test_client_the_driver_cannot_attribute_is_refused_with_a_reason():
    class Broken(Api):
        def box_of(self, pid):
            if pid == 5:
                raise SbieError("SbieApi_QueryProcess: 0xc0000022")
            return super().box_of(pid)

    ops = FakeOps([(5, b'{"verb": "status"}')])
    log = run(ops, api=Broken())
    assert ops.out == [{"ok": False, "error": "sbie_failed"}]
    assert log[0]["error"] == "sbie_failed" and "0xc0000022" in log[0]["reason"]


def test_a_driver_error_in_any_verb_is_an_error_reply_not_an_empty_list():
    """RC7 finding A: EnumProcessEx rc -1073741819 (0xC0000005) used to become `procs: []`."""

    class Failing(Api):
        def procs(self, box):
            raise SbieError("SbieApi_EnumProcessEx: 0xc0000005")

    log: list = []
    boxd = Boxd(Failing(), NoLocks(), [], log.append)
    rep = json.loads(boxd.handle('{"verb": "procs", "box": "Cell_01"}'))
    assert rep == {
        "ok": False,
        "error": "sbie_failed",
        "reason": "SbieApi_EnumProcessEx: 0xc0000005",
    }
    assert log[-1]["error"] == "sbie_failed"


def test_stop_file_stops_boxd_cleanly_after_the_current_verb(tmp_path):
    """RC7 finding G: clean stop, no new verb: a fresh stop file; the verb in flight finishes."""
    (tmp_path / "locks").mkdir()
    stop_file = tmp_path / "stop"
    ops = FakeOps([(5, b'{"verb": "status"}'), (5, b'{"verb": "status"}')])
    real_write = ops.write

    def write_then_stop(handle, data):
        real_write(handle, data)
        stop_file.write_text("")  # dropped while the first verb is answered
        watcher_seen.wait(5)

    watcher_seen = __import__("threading").Event()
    ops.write = write_then_stop
    ops.wake = lambda: (setattr(ops, "wakes", ops.wakes + 1), watcher_seen.set())
    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path), "--stop-file", str(stop_file)],
        make_api=Api,
        make_ops=lambda s: ops,
    )
    assert rc == 0 and len(ops.out) == 1 and ops.wakes >= 1  # the second client was never served
    last = json.loads((tmp_path / "audit.log").read_text().splitlines()[-1])
    assert last == {**last, "verb": "stop", "reason": "stop_file", "ok": True}


def test_stop_watcher_ignores_a_stale_file_and_a_missing_one(tmp_path):
    woke = []
    f = tmp_path / "stop"
    w = sbiemain.StopWatcher(str(f), 1000.0, lambda: woke.append(1), interval=0.01)
    assert w.check() is False  # no file
    f.write_text("")
    os.utime(f, (500.0, 500.0))
    assert w.check() is False and not w.requested.is_set()  # left over from before this start
    os.utime(f, (2000.0, 2000.0))
    w.start()  # the polling thread finds it, wakes the loop and ends by itself
    assert w.requested.wait(5) and woke
    w.close()


def test_stop_watcher_close_ends_the_thread_without_a_file(tmp_path):
    polled = threading.Event()

    def no_file(_path):
        polled.set()  # one full poll (check() said False, the loop went round) before close()
        raise OSError

    w = sbiemain.StopWatcher(str(tmp_path / "none"), 0.0, lambda: None, no_file, 0.01)
    w.start()
    assert polled.wait(5)
    w.close()
    assert not w._thread.is_alive()


def test_serve_does_not_run_a_verb_for_the_wake_up_connection():
    ops = FakeOps([(5, b'{"verb": "status"}')])
    stops = iter([False, True, True])  # top; right after accept (stop file seen); top again
    api = Api()
    boxd = Boxd(api, NoLocks(), [], [].append)
    sbiepipe.serve(ops, boxd, api, [].append, lambda: next(stops), own_pid=99)
    assert ops.out == [] and ops.closed == 2  # accepted, not served, closed; the spare instance too


def test_audit_log_class_unchanged_contract(tmp_path):
    AuditLog(str(tmp_path / "x")).write({"a": 1})


def test_windows_layer_imports_on_linux():
    from plugins.sbie import sbiewin

    assert {"WinPipeOps", "WinSbieApi"} <= set(sbiewin.__all__)


def _rpc():
    from pathlib import Path

    return (Path(__file__).resolve().parent.parent / "plugins/sbie/etc/rpc.ps1").read_text()


def test_rpc_script_loads_sbiedll_by_full_path_never_by_name():
    """RC7 finding C: `Unable to load DLL 'SbieDll.dll': ... (0x8007007E)`."""
    rpc = _rpc()
    assert 'DllImport("SbieDll.dll"' not in rpc and 'DllImport(@"__SBIEDLL__"' in rpc
    assert "SbieSvc" in rpc and r"C:\Program Files\Sandboxie-Plus" in rpc
    assert ".Replace('__SBIEDLL__', (Get-SbieDll))" in rpc


def test_rpc_anti_squat_never_reads_the_server_image_path():
    """12.11: boxrpc cannot open boxd's process; the owner SID + the not-boxed check replace it."""
    rpc = _rpc()
    code = "\n".join(ln for ln in rpc.splitlines() if not ln.lstrip().startswith("#"))
    for gone in ("Get-Process", ".Path", "boxd.path", "ImageName"):
        assert gone not in code, gone
    for needle in (
        "GetNamedPipeServerProcessId",
        "SbieApi_QueryProcess",
        "boxd.sid",
        "GetAccessControl().GetOwner",
        "server owner",
        "server boxed",
        "-1073741813",  # an unboxed pid answers 0xC000000B: that is the good case
    ):
        assert needle in code, needle
    assert "Fail ('pipe: ' + $_.Exception.GetType().Name)" in code  # the cause is no longer hidden
