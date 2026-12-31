"""DBOP: profile inheritance, operator alerts, env diagnosis and safe reconciliation."""

import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeWorld, wait_for
from test_db import _bus, _q
from test_dbsmall import _cfg, _json_file, _task
from test_dbstatus import _on, _op, _rec
from test_pty import launch

from cct import clip, db, dbalerts, dbcli, dbenv, dbq, dbsmall, dbstatus, ptyhost
from cct.config import Config
from cct.errors import CctError


def test_dbop_01_resolved_profile_never_becomes_inherited_env(iso):
    profile = Path(iso.env["CCT_PROFILE"])
    profile.write_text("CCT_DB=on\nCCT_DB_STORES=orgs\nCCT_ALERT_TARGET=operator\n")
    env = {k: v for k, v in iso.env.items() if k != "CCT_ALERT_TARGET"}  # the profile must win
    cfg = Config.from_env(env)
    assert cfg.db_enabled and cfg.db_stores == {"orgs"} and cfg.alert_target == "operator"
    assert cfg.env["CCT_DB_STORES"] == "orgs"
    assert "CCT_DB" not in cfg.child_env() and "CCT_ALERT_TARGET" not in cfg.child_env()
    child = cfg.child_env()
    child["CCT_DB"] = "off"
    assert "CCT_DB" not in cfg.child_env()  # callers get independent copies
    deliberate = Config.from_env({**env, "CCT_DB": "off", "CCT_DB_STORES": "tasks"})
    assert not deliberate.db_enabled and deliberate.db_stores == {"tasks"}
    assert deliberate.child_env()["CCT_DB"] == "off"  # CFG-05 remains env > profile


def test_dbop_02_running_pty_engine_sees_next_profile_change_and_queues_status(iso):
    profile = Path(iso.env["CCT_PROFILE"])
    profile.write_text("CCT_DB=on\nCCT_DB_PRIMARY=local\nCCT_DB_STORES=orgs\n")
    db.init(Config.from_env(iso.env))
    pen = launch(iso, "profile")
    rec = pen.record()
    engine_env = clip._read_environ(rec["engine_pid"])
    holder_env = clip._read_environ(rec["holder_pid"])
    assert engine_env and holder_env
    assert not any(k.startswith("CCT_DB") for k in engine_env)
    assert not any(k.startswith("CCT_DB") for k in holder_env)
    iso.write_mapping(pen.name, uuid=pen.sid, cct_uuid="stable", pty=True)
    profile.write_text("CCT_DB=on\nCCT_DB_PRIMARY=local\nCCT_DB_STORES=orgs,agent_status\n")
    # Same running engine, next real CLI call. No restart or environment patch.
    iso.run(
        "agent-status", "working", "profile refreshed", "--name", pen.name, env=engine_env, check=0
    )
    cfg = Config.from_env(engine_env)

    # The CLI call above woke a detached `_dbq-drain` that holds the one-drainer-per-host lock
    # while it ships; our own drain then returns 0 at once (by design) and the row may not be
    # in yet. Wait on the row itself, draining whenever the lock is free.
    def shipped():
        dbq.drain(cfg, "agent_status", out=io.StringIO())
        return _q(cfg, "SELECT ident, state FROM agent_status") == [("stable", "working")]

    wait_for(shipped, timeout=60, desc="the status row shipped to the primary")
    assert _q(cfg, "SELECT ident, state FROM agent_status") == [("stable", "working")]
    assert dbstatus.record(cfg, pen.name, pen.sid)["reason"] == "profile refreshed"
    assert not dbstatus.diverged(cfg)
    assert ptyhost.engine_pid(cfg, pen.ident) == rec["engine_pid"]


@pytest.mark.parametrize("target", ["operator", "human", "off", ""])
def test_dbop_03_operator_only_alerts_and_persistent_content_dedupe(iso, target):
    cfg = replace(iso.cfg, alert_target=target)
    path = str(Path(cfg.status_dir) / "status.json")
    # Absence is cheap; real notifications are serialized across competing pulls.
    dbalerts.mirror(cfg, path, None)
    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(lambda _: dbalerts.mirror(cfg, path, "A"), range(4)))
    dbalerts.mirror(replace(cfg), path, "A")  # new config/process, same content
    count = 1 if target == "operator" else 0
    assert len(_bus(iso, "db")) == count
    dbalerts.mirror(cfg, path, "B")
    assert len(_bus(iso, "db")) == count * 2
    dbalerts.mirror(cfg, path, None)  # adopted, so the same later edit alerts again
    dbalerts.mirror(cfg, path, "B")
    assert len(_bus(iso, "db")) == count * 3
    assert all(r["to"] == "operator" for r in _bus(iso, "db"))
    op = db.make_op(cfg, "orgs", "add", {"org": "X"}, writer="human@host")
    dbq._tombstone(cfg, op, {"detail": "conflict"}, io.StringIO())
    assert len(_bus(iso, "db")) == count * 4
    assert all(r["to"] != "human" for r in _bus(iso, "db"))


def test_dbop_04_doctor_reports_engine_overrides_against_host_profile(iso, monkeypatch, capsys):
    profile = Path(iso.env["CCT_PROFILE"])
    profile.write_text("CCT_DB=on\nCCT_DB_STORES=orgs,mappings\n")
    # Doctor's own stale env must not become the comparison baseline.
    cfg = Config.from_env({**iso.env, "CCT_DB_STORES": "orgs"})
    world = FakeWorld(cfg, live=["stale", "clean", "unreadable", "gone"])
    monkeypatch.setattr(
        clip,
        "_read_environ",
        lambda p: {
            5: {"CCT_DB": "on", "CCT_DB_STORES": "orgs", "CCT_DB_DIR": "/old", "SECRET": "hidden"},
            10: {},
        }.get(p, {"CCT_DB": "on", "CCT_DB_STORES": "orgs,mappings"}),
    )
    # Distinct PIDs for clean/stale despite both names having five characters.
    monkeypatch.setattr(
        dbenv,
        "_engine_pids",
        lambda c, w, n, r: {"stale": [5], "clean": [6], "unreadable": [10], "gone": []}[n],
    )
    before = dict(cfg.env)
    report = dbenv.diagnose(cfg, world)
    assert report["checked"] == 2 and [r["name"] for r in report["sessions"]] == ["stale"]
    assert report["sessions"][0]["differences"] == {
        "CCT_DB_STORES": {"engine": "orgs", "profile": "orgs,mappings"},
        "CCT_DB_DIR": {"engine": "/old", "profile": None},
    }
    assert cfg.env == before and "SECRET" not in dbenv.render(report)
    assert "env unavailable: gone" in dbenv.render(report)
    monkeypatch.setattr(dbenv, "diagnose", lambda *a: report)
    assert dbcli.cmd_db(cfg, ["doctor", "--env", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == report
    assert dbcli.cmd_db(cfg, ["doctor", "--env"]) == 0
    assert "stale pid=5" in capsys.readouterr().out
    for args in (["doctor"], ["doctor", "--env", "extra"], ["doctor", "--env", "--bad"]):
        with pytest.raises(CctError, match="doctor --env"):
            dbcli.cmd_db(cfg, args)


def test_dbop_05_doctor_identifies_pty_and_legacy_engines_read_only(iso, monkeypatch):
    cfg = iso.cfg
    world = FakeWorld(cfg)
    monkeypatch.setattr(ptyhost, "engine_pid", lambda *a: 42)
    assert dbenv._engine_pids(cfg, world, "n", {"pty": True}) == [42]
    monkeypatch.setattr(ptyhost, "engine_pid", lambda *a: None)
    assert dbenv._engine_pids(cfg, world, "n", {"pty": True}) == []
    monkeypatch.setattr(ptyhost, "_pane_pids", lambda *a: {1, 2, 3})

    def comm(path):
        if str(path) == "/proc/3/comm":
            raise FileNotFoundError
        return (
            os.path.basename(cfg.env["CCT_ENGINE_CMD_CLAUDE"])
            if str(path) == "/proc/1/comm"
            else "shell"
        )

    monkeypatch.setattr(Path, "read_text", comm)
    assert dbenv._engine_pids(cfg, world, "n", {}) == [1]
    monkeypatch.setattr(dbenv, "_load_profile", lambda p: {})
    assert dbenv.diagnose(replace(cfg, process_env={}), FakeWorld(cfg))["sessions"] == []


def test_dbop_06_status_import_cannot_clobber_newer_primary_or_tombstone(iso, monkeypatch):
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    original = _rec(updated_at="2026-11-11T01:14:56Z", measured={"mail_ok": True})
    op = _op(cfg, original)
    assert db.apply(cfg, [op])[0]["outcome"] == db.APPLIED

    def imported(rec):
        return _op(cfg, rec) | {"op": "import"}

    for rec in (
        original,
        original | {"reason": "old", "updated_at": "2026-11-10T22:04:00Z"},
        original | {"reason": "same instant", "updated_at": "2026-11-11T02:14:56+01:00"},
    ):
        assert db.apply(cfg, [imported(rec)])[0]["outcome"] == db.NOOP
    for stamp in ("broken", "2026-11-12T00:00:00"):
        assert (
            db.apply(cfg, [imported(original | {"updated_at": stamp})])[0]["outcome"] == db.REFUSED
        )
    future = original | {"reason": "recovered", "updated_at": "2026-11-11T01:15:00Z"}
    assert db.apply(cfg, [imported(future)])[0]["outcome"] == db.APPLIED
    # A queued import meets a newer primary write after preview; both mirror and DB keep it.
    source = _json_file(
        Path(iso.state_dir) / "import.json",
        future | {"reason": "file-only after preview", "updated_at": "2026-11-11T01:30:00Z"},
    )
    dbstatus.import_files(cfg, [str(source), "--apply"])
    newest = future | {"reason": "live", "updated_at": "2026-11-11T02:00:00Z"}
    assert db.apply(cfg, [_op(cfg, newest)])[0]["outcome"] == db.APPLIED
    dbq.drain(cfg, "agent_status", out=io.StringIO())
    assert dbstatus.record(cfg, "agent", "engine") == newest
    assert json.loads((Path(cfg.status_dir) / "engine.json").read_text()) == newest
    assert not dbstatus.diverged(cfg) and not _bus(iso, "db")
    drop = _op(cfg, verb="drop", identifier="engine", session_name="agent")
    assert db.apply(cfg, [drop])[0]["outcome"] == db.APPLIED
    assert db.apply(cfg, [imported(newest)])[0]["outcome"] == db.NOOP


@pytest.mark.parametrize("store", ["tasks", "settings"])
def test_dbop_07_reconcile_is_idempotent_and_refuses_primary_conflicts(iso, monkeypatch, store):
    cfg = _cfg(iso)
    db.init(cfg)
    row = (
        _task()
        if store == "tasks"
        else {"scope_kind": "global", "scope": "", "key": "x", "value": 1}
    )
    doc = {"v": 1, "future": {"keep": True}, store: [row]}
    if store == "tasks":
        doc |= {"project": "demo", "next": 2}
    source = _json_file(
        Path(iso.state_dir) / ("demo.json" if store == "tasks" else "settings.json"), doc
    )
    args = ["import", store, str(source), "--reconcile"]
    assert dbcli.cmd_db(cfg, [*args, "--dry-run"]) == 0
    for _ in range(2):
        assert dbcli.cmd_db(cfg, [*args, "--apply"]) == 0
    changed = doc | {store: [row | ({"title": "newer"} if store == "tasks" else {"value": 2})]}
    source.write_text(json.dumps(changed))
    with pytest.raises(CctError, match=r"conflict.*DB kept"):
        dbsmall.import_files(cfg, store, str(source), apply=True, reconcile=True)
    # Exercise the primary guard independently of the local preflight (stale replica/race).
    operation = db.make_op(
        cfg, store, "import", {"body": json.dumps(changed), "reconcile": True}, writer="test"
    )
    assert db.apply(cfg, [operation])[0]["outcome"] == db.REFUSED
    with pytest.raises(CctError, match="document field"):
        dbsmall.check_reconcile(doc, doc | {"future": {}}, store)
    with pytest.raises(CctError, match="supports tasks and settings"):
        dbsmall.import_files(cfg, "projects", str(source), apply=False, reconcile=True)


@pytest.mark.parametrize("store", ["tasks", "settings"])
def test_dbop_08_reconcile_reports_every_conflicting_row_side_by_side(iso, store, capsys):
    cfg = _cfg(iso)
    db.init(cfg)
    rows = (
        [_task(num=1), _task(num=2)]
        if store == "tasks"
        else [{"scope_kind": "global", "scope": "", "key": key, "value": 1} for key in ("x", "y")]
    )
    doc = {"v": 1, store: rows}
    if store == "tasks":
        doc |= {"project": "demo", "next": 3}
    source = _json_file(Path(iso.state_dir) / "demo.json", doc)
    assert dbsmall.import_files(cfg, store, str(source), apply=True) == 0
    capsys.readouterr()
    changed = doc | {
        store: [
            r | ({"title": "mirror edit"} if store == "tasks" else {"value": True}) for r in rows
        ]
    }
    source.write_text(json.dumps(changed))
    before = _q(cfg, "SELECT COUNT(*) FROM ops")
    with pytest.raises(CctError, match="2 conflict"):
        dbcli.cmd_db(cfg, ["import", store, str(source), "--reconcile", "--dry-run"])
    report = capsys.readouterr().out
    assert report.count("REFUSED") == 2
    if store == "tasks":
        assert "demo-1" in report and "demo-2" in report
        assert 'title: mirror="mirror edit" | DB="Seed task"' in report
    else:
        assert "'x'" in report and "'y'" in report
        assert "value: mirror=true | DB=1" in report
    assert _q(cfg, "SELECT COUNT(*) FROM ops") == before


def test_dbop_09_mapping_preview_reports_all_mirror_and_v2_conflicts(iso, capsys):
    from test_dbmappings import _import, _primary, _put, _record, _write_pair

    from cct import dbmappingimport, ids

    cfg = _primary(iso)
    db.init(cfg)
    for name in ("first", "second"):
        rec = _record(name, name, account="primary-new")
        assert _put(cfg, _import(cfg, rec))["outcome"] == db.APPLIED
        _write_pair(cfg, rec | {"account": "file-only"})
    before = _q(cfg, "SELECT COUNT(*) FROM ops")
    for apply in (False, True):
        with pytest.raises(CctError, match="differs from the existing DB record"):
            dbmappingimport.run(cfg, apply=apply)
        report = capsys.readouterr().out
        assert "primary:first (first)" in report and "primary:second (second)" in report
        assert report.count('account: mirror="file-only" | DB="primary-new"') == 4
    assert _q(cfg, "SELECT COUNT(*) FROM ops") == before
    # Drift only in the legacy projection is explicitly reported even when v2 matches DB.
    for name in ("first", "second"):
        rec = _record(name, name, account="primary-new")
        _write_pair(cfg, rec, legacy=ids.to_legacy(rec) | {"account": "legacy-edit"})
    assert dbmappingimport.run(cfg) == 0
    report = capsys.readouterr().out
    assert report.count("MIRROR DRIFT") == 2
    assert 'account: mirror="legacy-edit" | DB="primary-new"' in report


def test_dbop_10_conflict_report_distinguishes_absence_null_and_typed_values():
    from cct import dbconflicts

    out = io.StringIO()
    dbconflicts.report(
        "row",
        {"added": None, "same": {}, "typed": True},
        {"removed": None, "same": {}, "typed": 1},
        out,
    )
    assert out.getvalue().splitlines() == [
        "  REFUSED row",
        "    added: mirror=null | DB=<absent>",
        "    removed: mirror=<absent> | DB=null",
        "    typed: mirror=true | DB=1",
    ]


def test_dbop_11_mapping_report_covers_source_collisions_before_first_db(iso, capsys):
    import sqlite3

    from test_dbmappings import _primary, _record, _write_pair

    from cct import dbmappingimport

    cfg = _primary(iso)
    _write_pair(cfg, _record("first", "first", uuid="same-conversation"))
    _write_pair(cfg, _record("second", "second", uuid="same-conversation"))
    for version in (None, 7, 8):
        if version is not None:
            db.init(cfg)
            if version == 7:
                with sqlite3.connect(db.primary_path(cfg)) as con:
                    con.execute("DROP TABLE mappings")
                    con.execute("PRAGMA user_version=7")
        with pytest.raises(CctError, match="conversation same-conversation belongs"):
            dbmappingimport.run(cfg)
        report = capsys.readouterr().out
        assert "REFUSED primary:second (second)" in report
        assert 'engine_uuid: mirror="same-conversation" | DB=<absent>' in report


def test_dbop_12_mapping_report_includes_ownership_and_allows_archived_reuse(iso, capsys):
    from test_dbmappings import _import, _primary, _put, _record, _write_pair

    from cct import dbmappingimport

    cfg = _primary(iso)
    db.init(cfg)
    rec = _record("remote", "remote-id")
    assert _put(cfg, _import(cfg, rec, owner="other"))["outcome"] == db.APPLIED
    _write_pair(cfg, rec)
    with pytest.raises(CctError, match="belongs to other:remote"):
        dbmappingimport.run(cfg)
    report = capsys.readouterr().out
    assert "REFUSED ownership remote-id" in report
    assert 'owner: mirror="primary" | DB="other"' in report
    # Use a separate staged source with a new identity reusing an archived name.
    source = replace(cfg, map_dir=str(Path(iso.state_dir) / "staged"))
    archived = _record("reusable", "archived", archive={"state": "archived"})
    assert _put(cfg, _import(cfg, archived))["outcome"] == db.APPLIED
    _write_pair(source, _record("reusable", "new"))
    assert dbmappingimport.run(cfg, source.map_dir) == 0
    report = capsys.readouterr().out
    assert "REFUSED" not in report and "MIRROR DRIFT" not in report
