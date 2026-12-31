"""WO-LITESTREAM: every rewrite of the primary file pauses Litestream; a stale replica alerts once.

Prod Litestream is never touched: `db._systemctl` is a fake that records the order of events.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time

import pytest
from test_db import _alert_rows, _op, _primary_env

from cct import db, dbalerts, dbcli, dbcompact, errlog, monitor
from cct.config import Config
from cct.errors import CctError

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _no_confirm_wait(monkeypatch):
    monkeypatch.setattr(db, "LITESTREAM_CONFIRM_S", 0.0)


def _host(iso, **more):
    """A primary host whose Litestream replica dir exists (and holds one fresh file)."""
    lsdir = os.path.join(iso.state_dir, "ls-replica")
    os.makedirs(lsdir, exist_ok=True)
    wal = os.path.join(lsdir, "0001.wal")
    with open(wal, "w", encoding="utf-8") as fh:
        fh.write("x")
    env = {**_primary_env(iso), "CCT_DB_LITESTREAM_DIR": lsdir, "CCT_ALERT_TARGET": "ops-agent"}
    return Config.from_env({**env, **more}), wal


def _fake_systemctl(monkeypatch, events, *, on_start=None):
    def fake(*args):
        events.append(args[0])
        if args[0] == "start" and on_start:
            on_start()
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(db, "_systemctl", fake)


def test_ls_01_init_wipe_pauses_litestream_around_the_move_aside_and_the_recreate(iso, monkeypatch):
    cfg, _ = _host(iso)
    db.init(cfg)
    db.apply(cfg, [_op(cfg, "add", org="A")])
    assert db.status(cfg)["seq"] == 1
    seen = []
    events = []
    _fake_systemctl(monkeypatch, events, on_start=lambda: seen.append(db.status(cfg)["seq"]))
    db.init(cfg, wipe=True)
    assert events == ["is-active", "stop", "start"]
    assert seen == [0]  # the NEW, empty file existed before Litestream came back
    events.clear()
    db.init(cfg)  # a plain init/migrate rewrites no file: Litestream is left alone
    assert events == []


def test_ls_02_compact_apply_pauses_litestream_around_the_vacuum(iso, monkeypatch, tmp_path):
    cfg, _ = _host(iso)
    db.init(cfg)
    events = []
    _fake_systemctl(monkeypatch, events)
    real = dbcompact._vacuum_and_prove

    def spy(con, before):
        events.append("vacuum")
        return real(con, before)

    monkeypatch.setattr(dbcompact, "_vacuum_and_prove", spy)
    dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path / "bk"))
    assert events == ["is-active", "stop", "vacuum", "start"]


def test_ls_03_the_restart_is_confirmed_by_a_fresh_replica_file_or_warns(iso, monkeypatch, capsys):
    cfg, wal = _host(iso)
    old = time.time() - 600
    os.utime(wal, (old, old))
    events = []
    _fake_systemctl(monkeypatch, events, on_start=lambda: os.utime(wal))  # a new snapshot lands
    with db._litestream_paused(cfg, "rewrite"):
        pass
    assert "restarted, fresh replica file seen" in capsys.readouterr().err
    os.utime(wal, (old, old))
    monkeypatch.setattr(db, "LITESTREAM_CONFIRM_S", 0.1)  # one poll sleep, then give up
    _fake_systemctl(monkeypatch, events)
    with db._litestream_paused(cfg, "rewrite"):
        pass
    err = capsys.readouterr().err
    assert "WARNING" in err and "wrote no fresh file in 0.1s" in err


def test_ls_04_paused_runs_a_command_between_stop_and_restart(iso, monkeypatch, capsys):
    cfg, _ = _host(iso)
    db.init(cfg)
    events = []
    _fake_systemctl(monkeypatch, events)
    cmd = [sys.executable, "-c", "import sys; sys.exit(7)"]
    assert dbcli.cmd_db(cfg, ["paused", "--", *cmd]) == 7  # its own rc, restart still happened
    assert events == ["is-active", "stop", "start"]
    events.clear()
    assert dbcli.cmd_db(cfg, ["paused", "--", "/no/such/command"]) != 0
    assert events == ["is-active", "stop", "start"]  # even a command that cannot run
    assert "cannot run /no/such/command" in capsys.readouterr().err
    for bad in (["paused"], ["paused", "x"], ["paused", "--"]):
        with pytest.raises(CctError, match="paused"):
            dbcli.cmd_db(cfg, bad)
    replica = Config.from_env({**cfg.__dict__.get("env", {}), **_replica_env(iso)})
    with pytest.raises(CctError, match="paused: this host is not the DB primary"):
        dbcli.cmd_db(replica, ["paused", "--", "true"])  # only the primary host rewrites the file


def _replica_env(iso):
    return {**iso.env, "CCT_DB": "on", "CCT_DB_PRIMARY": "some-other-host"}


def test_ls_05_a_stale_replica_alerts_once_per_incident_and_says_when_it_recovers(iso):
    cfg, wal = _host(iso)
    db.init(cfg)
    stale = time.time() - 600
    os.utime(wal, (stale, stale))
    for _ in range(3):  # status three times, and a monitor sweep: ONE alert
        db.status(cfg)
    monitor._db_sweep(cfg, open(os.devnull, "w", encoding="utf-8"))
    rows = _alert_rows(cfg, "litestream-stale")
    assert (
        len(rows) == 1 and rows[0]["to"] == "ops-agent" and "replication is dead" in rows[0]["text"]
    )
    errs = [r for r in errlog.read(cfg.cct_dir) if r["signature"] == "litestream replica stale"]
    assert len(errs) == 1 and errs[0]["component"] == "db"
    os.utime(wal)  # Litestream is writing again
    db.status(cfg)
    db.status(cfg)
    assert len(_alert_rows(cfg, "litestream-recovered")) == 1  # one recovery line, not two
    assert len(_alert_rows(cfg, "litestream-stale")) == 1
    os.utime(wal, (stale, stale))  # a NEW incident alerts again
    db.status(cfg)
    assert len(_alert_rows(cfg, "litestream-stale")) == 2


def test_ls_06_no_replica_dir_or_no_operator_target_stays_quiet(iso):
    cfg, wal = _host(iso)
    stale = time.time() - 600
    os.utime(wal, (stale, stale))
    quiet = Config.from_env({**cfg.__dict__.get("env", {}), **_quiet_env(iso, cfg)})
    assert dbalerts.litestream(quiet, 600.0, 120.0) == "alert"  # the error row is still written
    assert not os.path.exists(quiet.bus) or not _alert_rows(quiet, "litestream-stale")
    assert dbalerts.litestream(quiet, None, 120.0) == ""  # not configured: no verdict at all
    assert dbalerts.litestream(quiet, 5.0, 120.0) == "recovered"
    assert dbalerts.litestream(quiet, 5.0, 120.0) == ""  # and a healthy replica is not news
    ledger = os.path.join(quiet.db_dir, "litestream-alert.json")
    with open(ledger, "w", encoding="utf-8") as fh:
        fh.write("{}")  # a ledger another process just emptied: nothing to recover from
    assert dbalerts.litestream(quiet, 5.0, 120.0) == ""


def _quiet_env(iso, cfg):
    return {
        **_primary_env(iso),
        "CCT_DB_LITESTREAM_DIR": cfg.db_litestream_dir,
        "CCT_ALERT_TARGET": "human",
    }


def test_ls_07_status_json_keeps_reporting_hard_and_age_when_alerts_are_on(iso):
    cfg, wal = _host(iso)
    db.init(cfg)
    stale = time.time() - 600
    os.utime(wal, (stale, stale))
    st = db.status(cfg)
    assert st["hard"] and "cct-litestream.service" in st["hard"][0]
    assert json.dumps(st)


def _unit(monkeypatch, *, active=True, journal=""):
    """Fake systemd: is-active answers `active`, the journal prints `journal`."""
    rc = 0 if active else 3
    monkeypatch.setattr(db, "_systemctl", lambda *a: subprocess.CompletedProcess(a, rc, "", ""))
    monkeypatch.setattr(
        db, "_journalctl", lambda *a: subprocess.CompletedProcess(a, 0, journal, "")
    )


def _age(path, secs):
    t = time.time() - secs
    os.utime(path, (t, t))


def test_ls_08_an_idle_db_with_an_old_replica_is_healthy(iso, monkeypatch):
    """#1155: nothing changed since the newest replica file, so its age proves nothing."""
    cfg, wal = _host(iso)
    db.init(cfg)
    _unit(monkeypatch)
    _age(wal, 300)
    _age(db.primary_path(cfg), 900)  # the primary was last written long before the replica file
    for suffix in ("-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            _age(db.primary_path(cfg) + suffix, 900)
    age, why = db.litestream_health(cfg)
    assert age is not None and age > 120 and why == ""
    st = db.status(cfg)
    assert st["hard"] == [] and not os.path.exists(cfg.bus)  # no alert row, bus never written
    assert dbalerts.litestream(cfg, age, 120.0, why) == ""


def test_ls_09_a_written_db_with_an_old_replica_alerts_once(iso, monkeypatch):
    cfg, wal = _host(iso)
    db.init(cfg)
    _unit(monkeypatch)
    _age(wal, 300)  # primary written just now, replica 300 s old: replication fell behind
    _, why = db.litestream_health(cfg)
    assert "primary changed" in why
    db.status(cfg)
    db.status(cfg)
    assert len(_alert_rows(cfg, "litestream-stale")) == 1


def test_ls_10_a_journal_error_alerts_even_with_a_fresh_replica(iso, monkeypatch):
    cfg, _wal = _host(iso)
    db.init(cfg)
    _unit(monkeypatch, journal='level=INFO msg=ok\nlevel=ERROR msg="sync error" err="EOF"\n')
    age, why = db.litestream_health(cfg)
    assert age is not None and age < 120 and "sync error" in why
    assert "sync error" in db.status(cfg)["hard"][0]
    assert len(_alert_rows(cfg, "litestream-stale")) == 1


def test_ls_11_a_stopped_unit_with_an_old_replica_alerts_but_a_fresh_one_does_not(iso, monkeypatch):
    cfg, wal = _host(iso)
    db.init(cfg)
    _unit(monkeypatch, active=False)
    assert db.litestream_health(cfg)[1] == ""  # just paused for a rewrite: replica still fresh
    _age(wal, 300)
    _age(db.primary_path(cfg), 900)
    for suffix in ("-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            _age(db.primary_path(cfg) + suffix, 900)
    assert "not active" in db.litestream_health(cfg)[1]  # idle DB, but the unit is dead


def test_ls_12_no_systemctl_or_journalctl_means_no_verdict_from_them(iso, monkeypatch):
    cfg, wal = _host(iso)
    db.init(cfg)

    def missing(*_a):
        raise FileNotFoundError("no systemd here")

    monkeypatch.setattr(db, "_systemctl", missing)
    monkeypatch.setattr(db, "_journalctl", missing)
    _age(wal, 300)
    _age(db.primary_path(cfg), 900)
    for suffix in ("-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            _age(db.primary_path(cfg) + suffix, 900)
    assert db.litestream_health(cfg)[1] == ""


def test_ls_13_the_real_unit_is_never_asked_by_a_test_by_default(iso):
    """Guard: conftest fakes systemctl/journalctl, so a test cannot read the dev's own unit."""
    assert db._systemctl("is-active").returncode == 0 and db._journalctl("-u", "x").stdout == ""


def test_ls_14_unconfigured_litestream_has_no_health_verdict(iso):
    cfg = Config.from_env(_primary_env(iso))
    assert db.litestream_health(cfg) == (None, "")
