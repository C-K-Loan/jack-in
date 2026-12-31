"""P0: boxd answers status/items/procs/kill while an install runs; the first-contact limit scales.

Fakes only. The pipe pool runs real threads against a fake `PipeOps`; the install is a fake that
blocks on an Event, so nothing here sleeps.
"""

from __future__ import annotations

import json
import re
import threading

import pytest
from test_sbie import FakeSbie, Locks
from test_sbie import call as boxd_call
from test_sbie_w2 import FC, Checker, mk
from test_sbie_w2b import Unp
from test_sbie_w2b import mk as mk_archive
from test_sbie_w2b import run as run_archive

from plugins.sbie import sbiecfg, sbieflow, sbiemain, sbiepipe
from plugins.sbie.sbiebox import AuditLog, Boxd
from plugins.sbie.sbieflow import busy_detail

GB = 1 << 30
SINCE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


class Sbie(FakeSbie):
    """The test_sbie driver fake plus attribution: pid 10 is boxed, every other client is not."""

    def box_of(self, pid):
        return "Cell_01" if pid == 10 else None


class Held:
    """An installer whose `install` blocks until `release` (the hour-long install, in a test)."""

    def __init__(self):
        self.release, self.started = threading.Event(), threading.Event()
        self.state = None

    def running(self):
        return self.state

    def install(self, item, box, mode):
        self.state = {"box": box, "item": item, "since": "2026-12-18T10:00:00Z", "phase": "staging"}
        self.started.set()
        assert self.release.wait(10)
        self.state = None
        return {"ok": True, "verdict": "installed"}

    def items(self):
        return {"ok": True, "items": []}


def boxd_with(installer):
    api, log = Sbie(), []
    return Boxd(api, Locks(), [], log.append, installer=installer), api, log


# ---- Boxd: what is served and what answers busy while an install runs -------------------------


def test_status_items_procs_kill_are_served_and_everything_else_is_busy_during_an_install():
    held = Held()
    boxd, _api, log = boxd_with(held)
    result = {}
    th = threading.Thread(
        target=lambda: result.update(boxd_call(boxd, verb="install", item="g", box="Cell_01"))
    )
    th.start()
    assert held.started.wait(10)
    st = boxd_call(boxd, verb="status")
    assert st["ok"] and st["install_running"] == held.state
    assert boxd_call(boxd, verb="items")["ok"]
    assert [p["pid"] for p in boxd_call(boxd, verb="procs", box="Cell_01")["procs"]] == [10, 11, 12]
    assert boxd_call(boxd, verb="kill", box="Cell_01", pid=11) == {"ok": True, "killed": [11]}
    detail = "install g into Cell_01 since 2026-12-18T10:00:00Z"
    for req in (
        {"verb": "launch", "box": "Cell_02", "relpath": "a.exe"},
        {"verb": "reset", "box": "Cell_01"},
        {"verb": "install", "item": "h", "box": "Cell_02"},
        {"verb": "ui", "box": "Cell_01"},
    ):
        assert boxd_call(boxd, **req) == {"ok": False, "error": "busy", "detail": detail}
    held.release.set()
    th.join(10)
    assert result["ok"]
    assert "install_running" not in boxd_call(boxd, verb="status")
    assert log  # every answer was audited


def test_a_second_install_that_got_past_the_check_is_busy_with_the_detail(tmp_path):
    inst, _ = mk(tmp_path)
    assert inst.install("x", "Cell_01", "auto") != {"ok": False, "error": "busy"}
    inst.lock.acquire()
    assert inst.install("x", "Cell_01", "auto") == {"ok": False, "error": "busy"}  # no state
    inst._running = {"box": "Cell_03", "item": "a", "since": "t", "phase": "install"}
    rep = inst.install("x", "Cell_01", "auto")
    assert rep == {"ok": False, "error": "busy", "detail": "install a into Cell_03 since t"}


def test_busy_detail_text():
    assert busy_detail({"box": "B", "item": "i", "since": "t"}) == "install i into B since t"


# ---- Installer: the phases of running() -------------------------------------------------------


def test_running_reports_the_phase_of_each_step_and_clears_afterwards(tmp_path):
    seen: list[tuple[str, str]] = []

    def snap(who):
        r = inst.running()
        assert r["box"] == "Cell_01" and SINCE.match(r["since"]), r
        seen.append((who, r["phase"]))

    class C(Checker):
        def verdict(self, staged):
            snap("check")
            return ("PASS", "")

    class F(FC):
        def run(self, *a):
            snap("fc")
            return super().run(*a)

    inst, parts = mk(tmp_path, checker=C(), first_contact=F())
    real_run = parts["runner"].run

    def run(*a, **kw):
        snap("run")
        return real_run(*a, **kw)

    parts["runner"].run = run
    assert inst.running() is None
    rep = inst.install("2026-12-16-app", "Cell_01", "auto")
    assert rep["ok"] and seen == [("check", "staging"), ("fc", "first_contact"), ("run", "install")]
    assert inst.running() is None
    inst._phase("unpack")  # outside an install: a no-op, never a crash
    assert inst.running() is None


def test_running_shows_unpack_and_first_contact_for_an_archive(tmp_path):
    phases: list[str] = []

    class U(Unp):
        def list(self, box, view, tag):
            phases.append(inst.running()["phase"])
            return super().list(box, view, tag)

        def extract(self, box, view, dest, tag):
            phases.append(inst.running()["phase"])
            return super().extract(box, view, dest, tag)

    app = [{"App/app.exe": b"MZ" + b"\0" * 64}]  # first contact and the box unpack the same
    inst, _p, _u = mk_archive(
        tmp_path, {"g.zip": b"PK"}, levels=app, unpacker=U(tmp_path / "br", app)
    )
    assert run_archive(inst)["verdict"] == "extracted"
    assert phases == ["unpack", "unpack"]


# ---- the pipe pool ----------------------------------------------------------------------------


class PoolOps:
    """A fake pipe with a really blocking `accept`: `feed(line)` connects a client."""

    def __init__(self):
        self.q, self.cv = [], threading.Condition()
        self.created, self.out, self.woke, self.cur = [], [], 0, {}

    def create(self, *, first):
        with self.cv:
            self.created.append(first)
            return len(self.created)

    def feed(self, line):
        with self.cv:
            self.q.append(line)
            self.cv.notify()

    def accept(self, handle):
        with self.cv:
            assert self.cv.wait_for(lambda: self.q, 10)
            self.cur[handle] = self.q.pop(0)
        if self.cur[handle] is None:
            raise OSError("wake")

    def wake(self):
        self.woke += 1
        self.feed(None)

    def client_pid(self, handle):
        return 5

    def read_line(self, handle, limit):
        return self.cur[handle]

    def write(self, handle, data):
        with self.cv:
            self.out.append(json.loads(data))
            self.cv.notify_all()

    def close(self, handle):
        pass


def test_the_pool_answers_status_while_one_instance_runs_an_install():
    held = Held()
    boxd, api, log = boxd_with(held)
    ops, stopped, polled = PoolOps(), threading.Event(), threading.Event()

    def stop():  # the pool's own polling loop (not an instance thread) looked and saw "run on"
        if not threading.current_thread().name.startswith("boxd-pipe"):
            polled.set()
        return stopped.is_set()

    th = threading.Thread(
        target=sbiepipe.serve,
        args=(ops, boxd, api, log.append, stop, 99),
        kwargs={"instances": 3},
    )
    th.start()
    ops.feed(b'{"verb": "install", "item": "g", "box": "Cell_01"}')
    assert held.started.wait(10)
    ops.feed(b'{"verb": "status"}')
    with ops.cv:
        assert ops.cv.wait_for(lambda: ops.out, 10)
    assert ops.out[0]["install_running"]["item"] == "g"  # answered while the install is held
    held.release.set()
    with ops.cv:
        assert ops.cv.wait_for(lambda: len(ops.out) == 2, 10)
    assert polled.wait(10)
    stopped.set()  # serve wakes the idle instances itself and waits for every loop
    th.join(10)
    assert not th.is_alive() and ops.woke >= 1
    assert ops.created[0] is True and set(ops.created[1:]) == {False}


def test_serve_bounds_the_instances_and_refuses_a_boxed_boxd():
    api = Sbie()
    boxd = Boxd(api, Locks(), [], [].append)
    for n in (0, sbiepipe.MAX_INSTANCES + 1):
        with pytest.raises(ValueError, match="instances"):
            sbiepipe.serve(PoolOps(), boxd, api, [].append, lambda: True, 99, instances=n)
    with pytest.raises(sbiepipe.PipeTaken):
        sbiepipe.serve(PoolOps(), boxd, api, [].append, lambda: True, 10, instances=2)


class Dies(PoolOps):
    """Every re-created instance fails: the pool loses its instances."""

    def create(self, *, first):
        if not first:
            raise OSError("no more instances")
        return super().create(first=first)

    def accept(self, handle):
        raise OSError("gone")


def test_a_lost_instance_is_audited_and_raised_when_nobody_asked_for_the_stop():
    api, log = Sbie(), []
    boxd = Boxd(api, Locks(), [], log.append)
    with pytest.raises(OSError, match="no more"):
        sbiepipe.serve(Dies(), boxd, api, log.append, lambda: False, 99, instances=2)
    assert any(r["error"] == "pipe_instance" for r in log)


def test_a_lost_instance_during_a_stop_is_only_audited():
    api, log = Sbie(), []
    boxd = Boxd(api, Locks(), [], log.append)
    stopping = threading.Event()
    ops = Dies()
    orig = ops.accept

    def accept(handle):
        stopping.set()
        return orig(handle)

    ops.accept = accept
    sbiepipe.serve(ops, boxd, api, log.append, stopping.is_set, 99, instances=2)
    assert any(r["error"] == "pipe_instance" for r in log)


def test_the_audit_log_writes_whole_lines_from_many_threads(tmp_path):
    audit = AuditLog(str(tmp_path / "a.log"))

    def spam(i):
        for _ in range(40):
            audit.write({"n": i, "pad": "x" * 500})

    ths = [threading.Thread(target=spam, args=(i,)) for i in range(6)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    lines = (tmp_path / "a.log").read_text().splitlines()
    assert len(lines) == 240 and all(json.loads(x)["pad"] == "x" * 500 for x in lines)


def test_main_hands_its_instance_count_to_serve(tmp_path, monkeypatch):
    (tmp_path / "locks").mkdir()
    seen = {}
    monkeypatch.setattr(sbiemain, "serve", lambda *a: seen.update(n=a[7]))
    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path)],
        make_api=Sbie,
        make_ops=lambda sddl: PoolOps(),
        instances=2,
    )
    assert rc == 0 and seen["n"] == 2


# ---- first-contact limit: config, size scaling, guest file, host wait ----------------------------


def test_the_limit_is_base_plus_per_gb_rounded_up_and_capped():
    cfg = sbiecfg.BoxdConfig()
    assert cfg.fc_limit_s(0) == 600  # an empty item: the old 10 minutes
    assert cfg.fc_limit_s(1) == 660  # a started GB counts
    assert cfg.fc_limit_s(GB) == 660
    assert cfg.fc_limit_s(int(14.6 * GB)) == 25 * 60  # 10 + 15 min
    assert cfg.fc_limit_s(64 * GB) == 3600  # the cap
    assert cfg.fc_limit_s(-5) == 600
    assert (
        sbiecfg.BoxdConfig(fc_base_min=5, fc_per_gb_min=2, fc_cap_min=9).fc_limit_s(3 * GB) == 540
    )


@pytest.mark.parametrize(
    ("raw", "want", "why"),
    [
        ({}, (10, 1, 60), ""),
        ({"fc_base_min": 20, "fc_per_gb_min": 0, "fc_cap_min": 90}, (20, 0, 90), ""),
        ({"fc_base_min": 0}, (10, 1, 60), "fc_base_min"),
        ({"fc_per_gb_min": 61}, (10, 1, 60), "fc_per_gb_min"),
        ({"fc_cap_min": "60"}, (10, 1, 60), "fc_cap_min"),
        ({"fc_cap_min": True}, (10, 1, 60), "fc_cap_min"),
        ({"fc_base_min": 30, "fc_cap_min": 20}, (10, 1, 60), "below"),
    ],
)
def test_fc_config_is_validated_all_or_nothing(raw, want, why):
    got, err = sbiecfg.parse_fc(raw)
    assert got == want and (why in err if why else err == "")


def test_the_start_audit_line_carries_the_limits_and_a_bad_value(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"fc_cap_min": 999}))
    rec = sbiemain._start_record(sbiecfg.load_config(str(path)), False)
    assert rec["first_contact_min"] == [10, 1, 60] and "fc_cap_min" in rec["first_contact_error"]
    path.write_text(json.dumps({"fc_base_min": 15, "fc_per_gb_min": 2, "fc_cap_min": 45}))
    rec = sbiemain._start_record(sbiecfg.load_config(str(path)), False)
    assert rec["first_contact_min"] == [15, 2, 45] and "first_contact_error" not in rec


def test_the_start_audit_line_says_when_the_quarantine_is_unset(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"quarantine": r"\\host-a\drop\quarantine"}))
    rec = sbiemain._start_record(sbiecfg.load_config(str(path)), False)
    assert "quarantine" not in rec and "quarantine_error" not in rec
    path.write_text(json.dumps({"quarantine": 5}))  # refused: still unset, and the reason is kept
    rec = sbiemain._start_record(sbiecfg.load_config(str(path)), False)
    assert rec["quarantine"] == "unset" and "not a path string" in rec["quarantine_error"]


class FCLimit(FC):
    limit_s = 600  # what WsbFirstContact has: the Installer sets it per item

    def run(self, *a):
        self.seen = self.limit_s
        return super().run(*a)


def test_the_installer_sets_the_guest_limit_from_the_staged_size(tmp_path, monkeypatch):
    fc = FCLimit()
    inst, _ = mk(tmp_path / "a", first_contact=fc)
    assert inst.install("2026-12-16-app", "Cell_01", "auto")["ok"] and fc.seen == 660
    fc2 = FCLimit()
    inst, _ = mk(tmp_path / "b", first_contact=fc2)
    monkeypatch.setattr(sbieflow, "_sz", lambda _e: int(14.6 * GB))
    inst.install("2026-12-16-app", "Cell_01", "auto")
    assert fc2.seen == 1500
    fc3 = FCLimit()
    inst, _ = mk(tmp_path / "c", first_contact=fc3)
    inst.cfg = sbiecfg.BoxdConfig(
        fc_base_min=5, fc_per_gb_min=0, fc_cap_min=5, roots=inst.cfg.roots
    )
    inst.install("2026-12-16-app", "Cell_01", "auto")
    assert fc3.seen == 300


def test_wsb_boot_writes_the_limit_and_the_host_waits_longer_than_the_guest(tmp_path):
    from test_sbie_fix2 import Ops, boot

    ops = Ops(report=None)
    boot(tmp_path, ops, limit_s=3000)
    assert (tmp_path / "work" / "n1" / "guest" / "limit.txt").read_text() == "3000"
    assert 3000 + sbieflow.WSB_MARGIN_S <= ops.t < 3000 + sbieflow.WSB_MARGIN_S + 10
    ops = Ops(report=None)
    (tmp_path / "d").mkdir()
    boot(tmp_path / "d", ops)  # the default: the old 10 min guest limit, 15 min host wait
    assert (tmp_path / "d" / "work" / "n1" / "guest" / "limit.txt").read_text() == "600"
    assert sbieflow.WSB_WAIT_S == 900 and ops.t >= 900


def test_the_guest_script_reads_the_limit_file_with_the_old_default():
    text = open("plugins/sbie/etc/firstcontact.ps1", encoding="utf-8").read()
    assert "C:\\Guest\\limit.txt" in text and "$limitS = 600" in text
    assert "WaitForExit($limitS * 1000)" in text and "WaitForExit(600000)" not in text


# ---- sweep B5 / B6: an unexpected error never ends the pipe or goes unanswered ---------------


class Crashes(Boxd):
    """The first request dies with a non-OSError (a bug in a verb), the next ones are normal."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.n = 0

    def handle(self, line):
        self.n += 1
        if self.n == 1:
            raise RuntimeError("verb bug")
        return super().handle(line)


def test_a_verb_bug_is_audited_and_the_accept_loop_keeps_serving():
    api, log, ops = Sbie(), [], PoolOps()
    boxd = Crashes(api, Locks(), [], log.append)
    ops.feed(b'{"verb": "status"}')
    ops.feed(b'{"verb": "status"}')
    sbiepipe.serve(ops, boxd, api, log.append, lambda: bool(ops.out), 99, instances=1)
    assert ops.out[0]["ok"] is True
    assert [r["reason"] for r in log if r.get("error") == "rpc_failed"] == ["RuntimeError"]


class DiesBadly(Dies):
    def create(self, *, first):
        if not first:
            raise RuntimeError("no more instances")
        return PoolOps.create(self, first=first)


def test_an_instance_lost_to_a_non_oserror_is_audited_and_raised():
    api, log = Sbie(), []
    boxd = Boxd(api, Locks(), [], log.append)
    with pytest.raises(RuntimeError, match="no more"):
        sbiepipe.serve(DiesBadly(), boxd, api, log.append, lambda: False, 99, instances=2)
    assert any(r["reason"] == "RuntimeError" for r in log if r.get("error") == "pipe_instance")


class Vanishes(Held):
    """The staged installer was removed under the install (Defender): an OSError after staging."""

    def install(self, item, box, mode):
        raise FileNotFoundError("staged exe gone")


def test_an_io_error_after_staging_answers_and_leaves_an_outcome_line():
    boxd, _api, log = boxd_with(Vanishes())
    rep = boxd_call(boxd, verb="install", item="g", box="Cell_01")
    assert rep == {"ok": False, "error": "io_failed", "reason": "FileNotFoundError"}
    assert [r["error"] for r in log if r.get("phase") != "intent"] == ["io_failed"]


def test_start_record_and_stderr_say_when_no_gpu_url_is_set(tmp_path, capsys):
    path = tmp_path / "config.json"
    path.write_text('{"gpu_url": ""}')
    cfg = sbiecfg.load_config(str(path))
    assert cfg.gpu_url_error == ""
    assert sbiemain._start_record(cfg, False)["gpu_hold"] == "off (no gpu_url)"
    assert "gpu_url is empty" in capsys.readouterr().err
    path.write_text(json.dumps({"gpu_url": "http://192.0.2.7/state"}))
    assert "gpu_hold" not in sbiemain._start_record(sbiecfg.load_config(str(path)), False)
    assert capsys.readouterr().err == ""


def test_boxd_refuses_to_start_when_config_json_has_no_gpu_url_key(tmp_path, capsys):
    (tmp_path / "config.json").write_text("{}")
    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path)],
        make_api=lambda: pytest.fail("boxd went on to start"),
        make_ops=lambda s: pytest.fail("boxd went on to start"),
    )
    assert rc == 7 and "config.json has no gpu_url; set it" in capsys.readouterr().err
    rec = json.loads((tmp_path / "audit.log").read_text().splitlines()[-1])
    assert rec["ok"] is False and rec["error"] == "bad_config"


def _no_start(tmp_path, *extra):
    return sbiemain.main(
        [*extra, "--data", str(tmp_path)],
        make_api=lambda: pytest.fail("boxd started something"),
        make_ops=lambda s: pytest.fail("boxd started something"),
    )


# a roots block boxd accepts, ready to open a JSON object with
R = json.dumps(
    {
        "roots": {
            "stage_root": "C:\\CellStage",
            "apps_root": "C:\\CellApps",
            "box_root": "C:\\Sandbox",
        }
    }
)[:-1]


@pytest.mark.parametrize(
    ("text", "rc", "line"),
    [
        (R + ', "gpu_url": ""}', 0, ""),
        (R + ', "gpu_url": "http://192.0.2.7/state"}', 0, ""),
        ('{"gpu_url": ""}', 2, "boxd: config.json: the roots block is missing or refused"),
        ('{"gpu_url": "", "roots": {"stage_root": "secret-host"}}', 2, "roots block is missing"),
        ("{}", 2, 'boxd: config.json has no gpu_url; set it, or "" to switch the GPU check off'),
        (R + ', "gpu_url": "ftp://secret-host"}', 2, "gpu_url is bad: not an http(s) URL"),
        ('{"gpu_url": "", "input_gate": "no"}', 2, "boxd: config.json: input_gate must be"),
        ("[1]", 2, "missing or not a JSON object"),
        ("{", 2, "missing or not a JSON object"),
        (None, 2, "missing or not a JSON object"),
    ],
)
def test_check_config_says_what_is_wrong_and_starts_nothing(tmp_path, capsys, text, rc, line):
    if text is not None:
        (tmp_path / "config.json").write_text(text)
    assert _no_start(tmp_path, "--check-config") == rc
    out = capsys.readouterr()
    assert line in out.err and "secret-host" not in out.err + out.out
    assert len(out.err.splitlines()) == (1 if rc else 0)
    assert ("config.json ok" in out.out) is (rc == 0)
    assert not (tmp_path / "audit.log").exists()


def test_a_start_still_needs_allow_sid(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        _no_start(tmp_path)
    assert exc.value.code == 2 and "--allow-sid" in capsys.readouterr().err
