"""DBR: fleet report primary writes, local reads, history, migration and per-store rollback."""

import io
import json
import os
import sqlite3
import threading
from pathlib import Path

import pytest
from conftest import REPO
from test_db import _fake_ssh, _on_env, _primary_env, _q

from cct import (
    db,
    dbq,
    dbreports,
    dbsmall,
    dbstatus,
    fleetreport,
    lifecycle,
    mapping,
    orgs,
    registry,
)
from cct.config import Config
from cct.errors import CctError


def _on(iso):
    iso.env["CCT_DB_STORES"] = "orgs,fleet_reports"
    return Config.from_env(_primary_env(iso))


def _report(fleet="f"):
    return {
        "v": 1,
        "fleet": fleet,
        "manager": "m",
        "host": "h",
        "ts": "2026-11-10T10:00:00Z",
        "cooking": "central",
        "roadmap": [{"item": "ship", "state": "active"}],
        "lanes": [{"lane": "dev", "agents": ["a"]}],
        "needs_human": [{"item": "go"}],
    }


def _import_op(cfg, rep=None, **args):
    return db.make_op(
        cfg,
        "fleet_reports",
        "import",
        args or {"fleet": "f", "body": json.dumps(rep or _report())},
        writer="tester",
    )


def _set_op(cfg, **patch):
    return db.make_op(
        cfg,
        "fleet_reports",
        "set",
        {"fleet": "f", "manager": "m", "host": "h", "ts": "2026-11-10T11:00:00Z", "patch": patch},
        writer="tester",
    )


def test_dbr_01_primary_merge_history_and_replay(iso):
    cfg = _on(iso)
    db.init(cfg)
    imported = _import_op(cfg)
    first = db.apply(cfg, [imported])[0]
    set_a, set_b = _set_op(cfg, cooking="new"), _set_op(cfg, roadmap_done=["ship"])
    # Both intents were built from the old snapshot. The second must retain the first's change.
    results = db.apply(cfg, [set_a, set_b])
    assert [r["outcome"] for r in results[:-1]] == ["applied", "applied"]
    rep = dbreports.show(cfg, "f")
    assert rep["cooking"] == "new" and rep["roadmap"][0]["state"] == "done"
    assert _q(cfg, "SELECT manager, host, ts, seq FROM fleet_reports") == [
        ("m", "h", rep["ts"], results[1]["seq"])
    ]
    history = _q(
        cfg, "SELECT seq, body, fleet, manager, host, ts FROM fleet_report_history ORDER BY seq"
    )
    assert len(history) == 3 and history[0][0] == first["seq"]
    assert json.loads(history[0][1]) == _report()
    assert json.loads(history[-1][1]) == rep
    assert db.apply(cfg, [set_a])[0]["outcome"] == "found"
    assert len(_q(cfg, "SELECT * FROM fleet_report_history")) == 3
    assert db.apply(cfg, [_set_op(cfg)])[0]["outcome"] == "applied"  # every set, even identical
    assert len(_q(cfg, "SELECT * FROM fleet_report_history")) == 4
    # Generated fields cannot drift, and the record's body is the original import text.
    assert history[0][1] == imported["args"]["body"]
    con = db._connect_rw(db.primary_path(cfg))
    try:
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE fleet_reports SET manager='forged'")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE fleet_reports SET fleet='other'")
    finally:
        con.close()
    # Invalid handlers leave no report/history changes, but a refusal in the audit log.
    bad = _set_op(cfg, roadmap=[("bad", "wrong", "")])
    assert db.apply(cfg, [bad])[0]["outcome"] == "refused"
    assert len(_q(cfg, "SELECT * FROM fleet_report_history")) == 4
    with pytest.raises(CctError, match="nothing applied"):
        db.apply(
            cfg, [_set_op(cfg, cooking="rollback"), bad.copy() | {"op_id": "a" * 32}], atomic=True
        )
    assert dbreports.show(cfg, "f")["cooking"] == "new"


def test_dbr_a_report_with_the_new_field_name_loses_nothing(iso, old_names):
    cfg = _on(iso)
    db.init(cfg)
    rep = _report()
    rep["needs_human"] = rep.pop("needs_human")
    body = json.dumps(rep)
    db.apply(cfg, [_import_op(cfg, rep)])
    assert _q(cfg, "SELECT body FROM fleet_reports") == [(body,)]  # stored word for word
    assert dbreports.show(cfg, "f") == _report()
    db.apply(cfg, [_set_op(cfg, cooking="new")])  # an update of something else
    assert [e["item"] for e in dbreports.show(cfg, "f")["needs_human"]] == ["go"]
    db.apply(cfg, [_set_op(cfg, needs_done=["go"])])  # and it can be closed
    assert dbreports.show(cfg, "f")["needs_human"] == []
    with pytest.raises(CctError, match="future"):  # and its rows are checked like the old ones
        dbreports.check_record(rep | {"needs_human": [{"item": "x", "future": "lost"}]})


def _card(cfg, fleet="f"):
    return json.loads(Path(fleetreport.report_path(cfg, fleet)).read_text())


def test_dbr_two_applies_on_the_primary_never_lose_a_mirror_hash(iso, monkeypatch):
    """The second apply's export runs while the first is between its stamp and its write."""
    cfg = _on(iso)
    db.init(cfg)
    db.apply(cfg, [_import_op(cfg)])
    real, paused, other = dbreports.write_json_atomic, threading.Event(), []

    def slow(path, *a, **k):
        if not other and path == fleetreport.report_path(cfg, "f"):
            other.append(threading.Thread(target=db.apply, args=(cfg, [_set_op(cfg, cooking="b")])))
            other[0].start()
            other[0].join(timeout=2)  # under the export lock it cannot finish before we do
            paused.set()
        real(path, *a, **k)

    monkeypatch.setattr(dbreports, "write_json_atomic", slow)
    db.apply(cfg, [_set_op(cfg, cooking="a")])
    other[0].join(timeout=30)
    assert paused.is_set() and not other[0].is_alive()
    assert dbreports.diverged(cfg) == []
    assert _card(cfg)["cooking"] == "b"


def test_dbr_mirror_writes_that_fail_twice_do_not_turn_the_file_into_a_hand_edit(iso, monkeypatch):
    cfg = _on(iso)
    db.init(cfg)
    db.apply(cfg, [_import_op(cfg)])
    real = dbreports.write_json_atomic

    def full_disk(path, *a, **k):
        raise OSError("no space left")

    monkeypatch.setattr(dbreports, "write_json_atomic", full_disk)
    for text in ("two", "three"):
        db.apply(cfg, [_set_op(cfg, cooking=text)])
    assert _card(cfg)["cooking"] == "central"
    monkeypatch.setattr(dbreports, "write_json_atomic", real)
    db.apply(cfg, [_set_op(cfg, cooking="four")])
    assert _card(cfg)["cooking"] == "four" and dbreports.diverged(cfg) == []


def test_dbr_a_store_that_fails_to_export_does_not_strand_the_status_mirrors(iso, monkeypatch):
    """The status files are written first and their hashes are only in memory: a later store that
    raises must not lose them, or each of those files counts as hand-edited for good."""
    iso.env["CCT_DB_STORES"] = "orgs,fleet_reports,agent_status"
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)
    cfg = Config.from_env({**_primary_env(iso), "CCT_MAP_DIR": iso.cfg.map_dir})
    db.init(cfg)

    def state(reason):
        rec = {
            "session_name": "agent",
            "identifier": "engine",
            "state": "working",
            "reason": reason,
        }
        body = json.dumps(rec | {"updated_at": "2026-11-10T10:00:00Z"})
        op = db.make_op(
            cfg, "agent_status", "set", {"ident": "stable", "body": body}, writer="tester"
        )
        db.apply(cfg, [op])

    def mirrored():
        return json.loads(Path(cfg.status_dir, "engine.json").read_text())["reason"]

    state("one")
    assert mirrored() == "one"

    def unwritable(*a, **k):
        raise OSError("read-only")

    with monkeypatch.context() as broken:
        broken.setattr(dbsmall, "export", unwritable)
        state("two")
    assert mirrored() == "two"
    state("three")
    assert mirrored() == "three" and dbstatus.diverged(cfg) == []


def test_dbr_force_mirror_on_the_primary_keeps_the_old_file_aside(iso):
    cfg = _on(iso)
    db.init(cfg)
    db.apply(cfg, [_import_op(cfg)])
    path = Path(fleetreport.report_path(cfg, "f"))
    stale = json.dumps({**_report(), "cooking": "stale copy"})
    path.write_text(stale)
    env = _primary_env(iso)
    r = iso.run("db", "pull", env=env)
    assert r.returncode != 0 and "IS the primary" in r.stderr
    iso.run("db", "pull", "--force-mirror", env=env, check=0)
    assert _card(cfg)["cooking"] == "central" and dbreports.diverged(cfg) == []
    kept = list(path.parent.glob("f.json.aside-*"))
    assert [k.read_text() for k in kept] == [stale]
    iso.run("db", "pull", "--force-mirror", env=env, check=0)  # nothing left to keep
    assert list(path.parent.glob("f.json.aside-*")) == kept


def test_dbr_keep_aside_copies_nothing_where_there_is_no_file(tmp_path):
    out = io.StringIO()
    db.keep_aside(str(tmp_path / "gone.json"), out)
    assert list(tmp_path.iterdir()) == [] and out.getvalue() == ""


def test_dbr_02_cli_hop_replica_show_and_mirror_guard(iso):
    cfg = _on(iso)
    db.init(cfg)
    ssh = _fake_ssh(iso)
    env = _on_env(iso, ssh)
    manager = iso.name("mgr")
    iso.write_mapping(manager, uuid="mgr-id", fleet="f")
    registry.upsert(iso.cfg, iso.name("repo"), manager, fleet="f", role="manager")
    r = iso.run(
        "fleet-report", "set", "--name", manager, "--cooking", "first", "--json", env=env, check=0
    )
    rep = json.loads(r.stdout)["report"]
    assert rep["cooking"] == "first"
    local = Config.from_env(env)
    path = Path(fleetreport.report_path(local, "f"))
    assert json.loads(path.read_text()) == rep
    hops = Path(iso.db_hop_log).read_text()
    assert sum("db apply" in line for line in hops.splitlines()) == 1  # the card read may pull once
    iso.run("fleet-report", "show", "--fleet", "f", "--json", env=env, check=0)
    assert Path(iso.db_hop_log).read_text() == hops  # reads stay local
    path.write_text(json.dumps({**rep, "cooking": "hand edit"}))
    shown = iso.run("fleet-report", "show", "--fleet", "f", "--json", env=env, check=0)
    assert json.loads(shown.stdout)["cooking"] == "first"
    r = iso.run("fleet-report", "set", "--name", manager, "--cooking", "second", env=env, check=0)
    assert "applied to primary" in r.stderr and "mirror-diverged" in r.stderr
    assert json.loads(path.read_text())["cooking"] == "hand edit"
    assert json.loads(Path(str(path) + ".db-export").read_text())["cooking"] == "second"
    status = iso.run("db", "status", env=env, check=0)
    assert "MIRROR DIVERGED: fleet-reports/f.json" in status.stdout
    assert any(
        json.loads(l).get("status") == "mirror-diverged"
        for l in Path(local.bus).read_text().splitlines()
    )
    iso.run("fleet-report", "import", str(path), "--apply", env=env, check=0)
    assert dbreports.show(local, "f")["cooking"] == "hand edit"
    assert not Path(str(path) + ".db-export").exists()
    path.write_text('{"broken":')
    iso.run("db", "pull", "--force-mirror", env=env, check=0)
    assert json.loads(path.read_text())["cooking"] == "hand edit"
    # A stale read is still network-free and names the refresh verb.
    meta_path = Path(local.db_dir) / "replica.meta.json"
    meta = json.loads(meta_path.read_text())
    meta["pulled_at"] = 1
    meta_path.write_text(json.dumps(meta))
    assert "cct db pull" in iso.run("fleet-report", "show", "--fleet", "f", env=env, check=0).stderr
    assert dbreports.show(local, "absent") is None
    # Large history no longer fits the inline trailer: successful writes refresh via pull.
    large = _report()
    large["roadmap"][0]["note"] = "x" * (1 << 20)
    db.apply(cfg, [_import_op(cfg, large)])
    r = iso.run(
        "fleet-report", "set", "--name", manager, "--cooking", "large", "--json", env=env, check=0
    )
    assert json.loads(r.stdout)["report"]["cooking"] == "large"
    # the replica was fresh, so the refresh after the oversize write is the rows pull (cct-db c)
    assert "db rows-since" in Path(iso.db_hop_log).read_text().splitlines()[-1]


def test_dbr_03_import_preview_unknown_keys_and_verbatim_atomic_batch(iso):
    cfg = _on(iso)
    db.init(cfg)
    env = _primary_env(iso)
    directory = Path(iso.state_dir) / "imports"
    directory.mkdir()
    f = directory / "f.json"
    f.write_text(json.dumps(_report(), indent=1) + "\n")
    for flag in ([], ["--dry-run"]):
        r = iso.run("fleet-report", "import", str(directory), *flag, env=env, check=0)
        assert "dry run" in r.stderr and "import f" in r.stdout
    assert _q(cfg, "SELECT COUNT(*) FROM ops") == [(0,)]
    g = directory / "g.json"
    g.write_text(
        json.dumps(_report("g") | {"roadmap": [{"item": "x", "state": "active", "future": "lost"}]})
    )
    for flags in ([], ["--apply"]):
        r = iso.run("fleet-report", "import", str(directory), *flags, env=env, check=1)
        assert "unsupported keys" in r.stderr and "future" in r.stderr
    assert _q(cfg, "SELECT COUNT(*) FROM ops") == [(0,)]
    g.write_text(json.dumps(_report("g")))
    iso.run("fleet-report", "import", str(directory), "--apply", env=env, check=0)
    assert _q(cfg, "SELECT body FROM fleet_reports WHERE fleet='f'") == [(f.read_text(),)]
    assert len(_q(cfg, "SELECT * FROM fleet_report_history")) == 2
    iso.run("fleet-report", "import", str(directory), "--apply", env=env, check=0)
    assert len(_q(cfg, "SELECT * FROM fleet_report_history")) == 2
    for args in (["--bad"], ["--dry-run", "--apply"], ["one", "two"]):
        iso.run("fleet-report", "import", *args, env=env, check=1)
    g.write_text("not json")
    iso.run("fleet-report", "import", str(g), env=env, check=1)
    g.write_text(json.dumps(_report("different")))
    assert "filename" in iso.run("fleet-report", "import", str(g), env=env, check=1).stderr
    iso.run("fleet-report", "import", str(directory / "missing"), env=env, check=1)
    txt = directory / "f.txt"
    txt.write_text(json.dumps(_report()))
    iso.run("fleet-report", "import", str(txt), env=env, check=1)
    # Empty default directory is a legal zero-op preview and apply.
    iso.run("fleet-report", "import", env=env, check=0)
    empty = directory / "empty"
    empty.mkdir()
    iso.run("fleet-report", "import", str(empty), "--apply", env=env, check=0)


def test_dbr_04_store_off_preserves_legacy_bytes_and_drain(iso):
    manager = iso.name("mgr")
    iso.write_mapping(manager, uuid="m", fleet="f")
    registry.upsert(iso.cfg, iso.name("repo"), manager, fleet="f", role="manager")
    env = {**iso.env, "CCT_DB": "on", "CCT_DB_STORES": "orgs", "CCT_DB_PRIMARY": "unreachable"}
    path = Path(fleetreport.report_path(iso.cfg, "f"))
    path.parent.mkdir(parents=True)
    seed = _report()
    path.write_text(json.dumps(seed, indent=2))
    # Freeze both clocks: byte-for-byte parity of output and disk on the same input.
    from conftest import FakeWorld

    cfg = Config.from_env(env)
    assert not db.enabled(cfg, "fleet_reports") and db.enabled(cfg, "orgs")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(fleetreport, "_now", lambda: "2026-11-10T11:00:00Z")
        world = FakeWorld(iso.cfg)
        # Identity resolution reads the supplied --name mapping; the world is otherwise idle.
        first = fleetreport.set_report(iso.cfg, world, name=manager, cooking="same")
        data = path.read_bytes()
        path.write_text(json.dumps(seed, indent=2))
        second = fleetreport.set_report(cfg, world, name=manager, cooking="same")
    assert first == second and path.read_bytes() == data
    assert not Path(cfg.db_dir).exists() and not Path(cfg.db_queue_dir).exists()
    assert fleetreport.show(cfg, "f")[0] == json.loads(data)
    iso.run("fleet-report", "import", "--dry-run", env=env, check=1)
    # A queued row for a disabled store is neither sent nor closed.
    pcfg = _on(iso)
    db.init(pcfg)
    op = _set_op(pcfg)
    dbq._open(pcfg, op, dbq.MODE_QUEUE)
    off = Config.from_env({**_primary_env(iso), "CCT_DB_STORES": "orgs"})
    assert dbq.drain(off, "fleet_reports") == 0
    assert len(dbq.pending(off, "fleet_reports")) == 1
    with pytest.raises(CctError, match="CCT_DB_STORES"):
        db.apply(off, [op])
    # Org rollback uses the file branches independently of reports.
    only_reports = Config.from_env({**_primary_env(iso), "CCT_DB_STORES": "fleet_reports"})
    assert orgs.add_fleet(only_reports, "Local", "local")
    assert orgs.registry_doc(only_reports)[1]["role"] == "file"
    # #70: `org add` is a file write while the orgs store is off (it used to refuse rc 1)
    iso.run(
        "org", "add", "Off", env={**_primary_env(iso), "CCT_DB_STORES": "fleet_reports"}, check=0
    )
    assert any(o["org"] == "Off" for o in orgs.registry_doc(only_reports)[0]["orgs"])


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (None, "object"),
        ({"roadmap": "bad"}, "array"),
        ({"roadmap": ["bad"]}, "object"),
        ({"lanes": [{"lane": "l", "agents": "bad"}]}, "array of strings"),
        ({"lanes": [{"lane": "l", "agents": [1]}]}, "array of strings"),
        ({"roadmap": [{"item": "x", "state": "active", "note": 1}]}, "string"),
        ({"needs_human": [{"item": "x", "future": "lost"}]}, "needs_human[0].future"),
        ({"roadmap": [{"item": "x", "state": "active", "future": "lost"}]}, "roadmap[0].future"),
        ({"lanes": [{"lane": "x", "future": "lost"}]}, "lanes[0].future"),
        ({"manager": 1}, "string"),
        ({"v": True}, "integer"),
        ({"v": 1.0}, "integer"),
        ({"fleet": "."}, "cannot"),
        ({"fleet": ".."}, "cannot"),
        ({"v": 2}, "v must be 1"),
    ],
)
def test_dbr_05_import_refuses_bad_contract_records(change, message):
    rep = _report() | change if change is not None else []
    with pytest.raises(CctError) as err:
        dbreports.check_record(rep)
    assert message in str(err.value)


def test_dbr_06_primary_validation_and_snapshot_compatibility(iso):
    cfg = _on(iso)
    db.init(cfg)
    imported = _import_op(cfg)
    assert db.apply(cfg, [imported])[0]["outcome"] == "applied"
    bad_args = [
        {"fleet": "f", "body": 1},
        {"fleet": "f", "body": "bad"},
        {"fleet": "other", "body": json.dumps(_report())},
        {"fleet": "f", "body": json.dumps(_report() | {"cooking": {"wrong": "type"}})},
    ]
    for args in bad_args:
        assert db.apply(cfg, [_import_op(cfg, **args)])[0]["outcome"] == "refused"
    bad_set = [
        {},
        {"fleet": "f", "manager": "m", "host": "h", "ts": "t", "patch": []},
        {"fleet": "f", "manager": "m", "host": "h", "ts": "t", "patch": {"unknown": 1}},
        {"fleet": ["bad"], "manager": "m", "host": "h", "ts": "t", "patch": {}},
        {"fleet": "f", "manager": "m", "host": "h", "ts": "t", "patch": {"roadmap": [1]}},
    ]
    for args in bad_set:
        op = db.make_op(cfg, "fleet_reports", "set", args, writer="t")
        assert db.apply(cfg, [op])[0]["outcome"] == "refused"
    assert _q(cfg, "SELECT COUNT(*) FROM fleet_report_history") == [(1,)]
    # Use an existing, unused audit seq so a missing CHECK cannot be masked by the FK.
    audit = db.make_op(cfg, "orgs", "add", {"org": "Audit"}, writer="t")
    unused_seq = db.apply(cfg, [audit])[0]["seq"]
    # Direct mismatching INSERTs must be rejected without using an op validator.
    con = db._connect_rw(db.primary_path(cfg))
    try:
        for table in ("fleet_reports", "fleet_report_history"):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                con.execute(
                    f"INSERT INTO {table}(fleet, body, manager, host, ts, seq) "  # noqa: S608 -- two fixed test tables
                    "VALUES ('wrong', ?, 'm', 'h', ?, ?)",
                    (json.dumps(_report()), _report()["ts"], unused_seq),
                )
        for key in ("manager", "host", "ts"):
            with pytest.raises(sqlite3.IntegrityError):
                con.execute(f"UPDATE fleet_reports SET {key} = 'wrong'")  # noqa: S608 -- fixed keys
    finally:
        con.close()
    # Regression: SQLite 3.37.2 VACUUM INTO from a REOPENED read-only connection must work.
    snapshot = Path(iso.state_dir) / "read-only-snapshot.sqlite"
    con = sqlite3.connect(f"file:{db.primary_path(cfg)}?mode=ro", uri=True)
    try:
        con.execute("VACUUM INTO ?", (str(snapshot),))
    finally:
        con.close()
    replica = sqlite3.connect(f"file:{snapshot}?mode=ro&immutable=1", uri=True)
    try:
        assert replica.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert (
            replica.execute("SELECT body FROM fleet_reports").fetchone()[0]
            == imported["args"]["body"]
        )
    finally:
        replica.close()
    # Optional host is kept absent in body and lifted as an empty string.
    nohost = _report("other")
    del nohost["host"]
    db.apply(cfg, [_import_op(cfg, fleet="other", body=json.dumps(nohost))])
    assert _q(cfg, "SELECT host FROM fleet_reports WHERE fleet='other'") == [("",)]


def test_dbr_07_exports_skip_disabled_and_old_schema_and_preserve_edits(iso):
    cfg = _on(iso)
    db.init(cfg)
    meta = {}
    path = Path(fleetreport.report_path(cfg, "f"))
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_report() | {"cooking": "legacy"}))
    db.apply(cfg, [_import_op(cfg)])
    assert json.loads(path.read_text())["cooking"] == "legacy"
    assert Path(str(path) + ".db-export").exists()
    assert "fleet-reports/f.json" not in db.replica_meta(cfg).get("mirrors", {})
    dbreports.export(cfg, meta, force=True)
    assert json.loads(path.read_text()) == _report()
    dbreports.export(cfg, meta)  # unchanged bytes
    path.write_text(json.dumps(_report(), indent=1))  # same semantics, different whitespace
    dbreports.export(cfg, meta)
    assert path.read_text() == json.dumps(_report(), indent=2)
    db._export_primary_mirror(cfg)
    # Primary status must also persist the warning after an edit.
    path.write_text("broken")
    assert dbreports.diverged(cfg) == ["fleet-reports/f.json"]
    assert "MIRROR DIVERGED" in db.render_status(db.status(cfg))
    path.unlink()
    assert dbreports.diverged(cfg) == []
    # Neither store selected: no file changes; explicit empty profile value is a kill switch.
    disabled = Config.from_env({**_primary_env(iso), "CCT_DB_STORES": ""})
    assert disabled.db_stores == frozenset()
    db.export_mirrors(disabled, {})
    assert not path.exists()
    # A v2 snapshot can still serve orgs, but report reads ask for migration rather than SQL error.
    con = db._connect_rw(db.primary_path(cfg))
    try:
        con.execute("PRAGMA user_version = 2")
    finally:
        con.close()
    dbreports.export(cfg, {})
    with pytest.raises(CctError, match="schema 3"):
        dbreports.show(cfg, "f")
    assert dbreports._applied_report(cfg, "absent") is None


def test_dbr_08_failure_is_loud_and_no_local_fallback(iso, monkeypatch):
    cfg = _on(iso)
    db.init(cfg)
    manager = iso.name("mgr")
    iso.write_mapping(manager, uuid="m", fleet="f")
    ssh = _fake_ssh(iso, dead=("db-primary",))
    env = _on_env(iso, ssh)
    iso.run("fleet-report", "set", "--name", manager, "--cooking", "lost", env=env, check=3)
    assert _q(cfg, "SELECT COUNT(*) FROM fleet_reports") == [(0,)]
    assert not Path(fleetreport.report_path(iso.cfg, "f")).exists()
    # A committed operation without a refreshable replica must never pretend to have read it.
    monkeypatch.setattr(orgs, "write_ops", lambda *a, **kw: [])
    with pytest.raises(CctError, match="replica needs"):
        dbreports.set_report(cfg, "f", "m", "h", "t", {})


def test_dbr_09_dashboard_reads_replica_and_all_history_transitions(iso):
    import subprocess
    import sys

    cfg = _on(iso)
    db.init(cfg)
    db.apply(cfg, [_import_op(cfg)])
    db.apply(cfg, [_set_op(cfg, roadmap_done=["ship"])])
    db.apply(cfg, [_set_op(cfg, roadmap_drop=["ship"], cooking="latest")])
    # The replica sees all three states at once, including the intermediate done state.
    env = _on_env(iso)
    local = Config.from_env(env)
    body = db.snapshot_bytes(cfg)
    db.install_replica(local, body, db.snapshot_header(cfg, body))
    script = r"""
import json, os, sqlite3, app, reportdb
app.subprocess.run = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("network on read"))
app.REPORT_DIR = os.environ["CCT_DIR"] + "/fleet-reports"
path = app.REPORT_DIR + "/f.json"
with open(path) as fh: mirror = json.load(fh)
with open(path, "w") as fh: json.dump({**mirror, "cooking": "hand edit"}, fh)
remote = {"foreign": {"f": {**mirror, "cooking": "future remote", "ts": "2099-01-01"}}}
reports = app.fleet_reports(2000000000, remote)
assert reports["f"]["cooking"] == "latest", reports
assert reports["f"]["db_seq"] == 3
assert reportdb.READ_STATE["role"] == "replica"
events = app.journal_load("f")
assert any(e["k"] == "state" and e["to"] == "done" and e["seq"] == 2 for e in events), events
assert any(e["k"] == "pruned" and e["seq"] == 3 for e in events), events
app.JOURNAL_DIR = os.environ["CCT_DIR"] + "/no-local-journal"
app.journal_update(reports)
assert not os.path.exists(app.JOURNAL_DIR)
assert app._hist_n("f") == 1
assert app._done_recent("f", app._iso("2026-11-10T12:00:00Z"))[0]["item"] == "ship"
# Missing/newer replicas do not resurrect divergent local/remote reports.
os.environ["CCT_DB_DIR"] += "/missing"
assert app.fleet_reports(2000000000, remote) == {}
assert "error" in reportdb.READ_STATE
# OFF uses exactly the old file/remote ladder.
os.environ["CCT_DB_STORES"] = "orgs"
assert reportdb.rows() is None
assert app.fleet_reports(2000000000, remote)["f"]["cooking"] == "future remote"
# The dashboard honors the same literal profile format and env-over-profile precedence.
for k in ("CCT_DB", "CCT_DB_STORES", "CCT_DB_DIR", "CCT_DB_PRIMARY"):
    os.environ.pop(k, None)
profile = os.environ["CCT_PROFILE"]
with open(profile, "w") as fh:
    fh.write('export CCT_DB="on"\nCCT_DB_STORES=\'orgs, fleet_reports\' # rollout\n'
             'CCT_DB_PRIMARY=local\n')
assert reportdb.config()[1] is True
os.environ["CCT_DB"] = "off"
assert reportdb.config() is None
print("dashboard replica/history/OFF/profile: passed")
"""
    r = subprocess.run(
        [sys.executable, "-c", script],
        cwd=os.path.join(REPO, "dash"),
        env={**env, "CCT_DB_DIR": local.db_dir},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "passed" in r.stdout


def test_dbr_10_v2_migration_and_read_only_vacuum(iso):
    cfg = _on(iso)
    db.init(cfg)
    con = db._connect_rw(db.primary_path(cfg))
    try:
        con.execute("DROP TABLE fleet_reports")
        con.execute("DROP TABLE fleet_report_history")
        con.execute("PRAGMA user_version = 2")
    finally:
        con.close()
    db.init(cfg)
    snapshot = Path(iso.state_dir) / "v3-snapshot.sqlite"
    con = sqlite3.connect(f"file:{db.primary_path(cfg)}?mode=ro", uri=True)
    try:
        con.execute("VACUUM INTO ?", (str(snapshot),))
    finally:
        con.close()
    copied = sqlite3.connect(f"file:{snapshot}?mode=ro&immutable=1", uri=True)
    try:
        assert copied.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert copied.execute("SELECT COUNT(*) FROM fleet_reports").fetchone()[0] == 0
    finally:
        copied.close()


def test_dbr_11_committed_write_refresh_failure_names_applied(iso, monkeypatch):
    cfg = Config.from_env(
        {**iso.env, "CCT_DB": "on", "CCT_DB_STORES": "fleet_reports", "CCT_DB_PRIMARY": "remote"}
    )
    monkeypatch.setattr(orgs, "write_ops", lambda *a, **kw: [])
    monkeypatch.setattr(dbreports, "_applied_report", lambda *a: None)

    def unavailable(*a, **kw):
        from cct.errors import failed

        raise failed("primary unreachable")

    monkeypatch.setattr(dbreports, "_applied_report", unavailable)
    with pytest.raises(CctError, match="applied on primary; local verification failed"):
        dbreports.set_report(cfg, "f", "m", "h", "t", {})
    monkeypatch.setattr(dbreports, "_applied_report", lambda *a: None)
    monkeypatch.setattr(db, "pull", unavailable)
    with pytest.raises(CctError, match="applied on primary; replica refresh failed") as err:
        dbreports.set_report(cfg, "f", "m", "h", "t", {})
    assert err.value.exit_code == 3
    monkeypatch.setattr(db, "pull", lambda *a: {})
    with pytest.raises(CctError, match="applied; local replica needs"):
        dbreports.set_report(cfg, "f", "m", "h", "t", {})


@pytest.mark.parametrize(
    ("fleet", "extensions"),
    [
        ("social-scrapers", {"done_today": ["Imported today's posts", "Checked scraper output"]}),
        (
            "home-project",
            {
                "measured": {
                    "ok24": 23,
                    "runs24": 24,
                    "mail_ok": True,
                    "sample": {"status": "ok", "error": None},
                }
            },
        ),
    ],
)
def test_dbr_12_top_level_extensions_survive_script_import_merge_and_mirrors(
    iso, fleet, extensions
):
    cfg = _on(iso)
    db.init(cfg)
    ssh = _fake_ssh(iso)
    env = _on_env(iso, ssh)
    local = Config.from_env(env)
    manager = iso.name("mgr")
    iso.write_mapping(manager, uuid="script-manager", fleet=fleet)
    registry.upsert(iso.cfg, iso.name("repo"), manager, fleet=fleet, role="manager")
    source = Path(iso.state_dir) / "generated" / f"{fleet}.json"
    source.parent.mkdir()
    rep = _report(fleet) | extensions
    original = json.dumps(rep, indent=1, ensure_ascii=False) + "\n"
    source.write_text(original)
    preview = iso.run("fleet-report", "import", str(source), "--dry-run", env=env, check=0)
    for key in extensions:
        assert f"NOTE {source}: carried verbatim: {key}" in preview.stderr
    assert _q(cfg, "SELECT COUNT(*) FROM ops") == [(0,)]
    assert source.read_text() == original
    # A generated single-card file is the script's write path; imported text is kept verbatim.
    iso.run("fleet-report", "import", str(source), "--apply", env=env, check=0)
    assert _q(cfg, "SELECT body FROM fleet_reports") == [(original,)]
    shown = iso.run("fleet-report", "show", "--fleet", fleet, "--json", env=env, check=0)
    assert json.loads(shown.stdout) == rep
    mirror = Path(fleetreport.report_path(local, fleet))
    assert json.loads(mirror.read_text()) == rep
    repeat = iso.run("fleet-report", "import", str(source), "--apply", env=env, check=0)
    assert "0 applied" in repeat.stderr
    assert _q(cfg, "SELECT COUNT(*) FROM fleet_report_history") == [(1,)]
    merged = iso.run(
        "fleet-report", "set", "--name", manager, "--cooking", "merge", "--json", env=env, check=0
    )
    merged = json.loads(merged.stdout)["report"]
    for key, value in extensions.items():
        assert merged[key] == value
        assert json.loads(mirror.read_text())[key] == value
        assert dbreports.show(local, fleet)[key] == value
        assert (
            json.loads(
                _q(cfg, "SELECT body FROM fleet_report_history ORDER BY seq DESC LIMIT 1")[0][0]
            )[key]
            == value
        )
    if fleet == "home-project":
        assert json.loads(mirror.read_text())["measured"]["mail_ok"] is True
    # --fresh deliberately replaces the whole card; opaque extensions drop just as in file mode.
    fresh = iso.run("fleet-report", "set", "--name", manager, "--fresh", "--json", env=env, check=0)
    fresh = json.loads(fresh.stdout)["report"]
    for key in extensions:
        assert key not in fresh
        assert key not in json.loads(mirror.read_text())
        assert key not in dbreports.show(local, fleet)
    # A later wholesale script import restores its complete generated card, including extensions.
    iso.run("fleet-report", "import", str(source), "--apply", env=env, check=0)
    assert json.loads(mirror.read_text()) == rep
    assert source.read_text() == original


def test_dbr_13_script_import_refreshes_mirror_past_inline_limit(iso, monkeypatch):
    cfg = _on(iso)
    db.init(cfg)
    ssh = _fake_ssh(iso)
    env = _on_env(iso, ssh)
    local = Config.from_env(env)
    source = Path(iso.state_dir) / "home-project.json"
    card = _report("home-project") | {
        "measured": {"ok24": 23, "runs24": 24, "mail_ok": True},
        "padding": "x" * (1 << 20),
    }
    source.write_text(json.dumps(card))
    # No replica exists yet, and this report/history cannot fit the inline snapshot trailer.
    iso.run("fleet-report", "import", str(source), "--apply", env=env, check=0)
    mirror = Path(fleetreport.report_path(local, "home-project"))
    assert json.loads(mirror.read_text())["measured"]["mail_ok"] is True
    assert "db snapshot" in Path(iso.db_hop_log).read_text().splitlines()[-1]
    card["measured"]["mail_ok"] = False
    source.write_text(json.dumps(card))
    iso.run("fleet-report", "import", str(source), "--apply", env=env, check=0)
    assert json.loads(mirror.read_text())["measured"]["mail_ok"] is False
    assert db.replica_meta(local)["seq"] == _q(cfg, "SELECT MAX(seq) FROM ops")[0][0]

    def unavailable(*a, **kw):
        from cct.errors import failed

        raise failed("primary unreachable")

    # A failed post-commit refresh must state that the write already landed on the primary.
    monkeypatch.setattr(db, "pull", unavailable)
    with pytest.raises(CctError, match="applied on primary; mirror refresh failed") as err:
        dbreports._refresh_import_mirror(local, [{"seq": db.replica_meta(local)["seq"] + 1}])
    assert err.value.exit_code == 3


def test_dbr_check_flags_ride_the_patch_only_when_given(iso):
    """--needs-check/--roadmap-check re-confirm by exact text through the primary hop.

    An unset flag adds no patch key (an older primary refuses keys it does not know).
    """
    cfg = _on(iso)
    db.init(cfg)
    env = _on_env(iso, _fake_ssh(iso))
    manager = iso.name("mgr")
    iso.write_mapping(manager, uuid="mgr-id", fleet="f")
    base = ("fleet-report", "set", "--name", manager, "--json")
    iso.run(*base, "--needs-human", "pay a?", "--roadmap-add", "wall=blocked", env=env, check=0)
    r = iso.run(*base, "--needs-check", "pay a?", "--roadmap-check", "wall", env=env, check=0)
    rep = json.loads(r.stdout)["report"]
    assert [n["item"] for n in rep["needs_human"]] == ["pay a?"]
    assert rep["needs_human"][0]["checked"] and rep["roadmap"][0]["checked"]


def test_dbr_a_recommendation_goes_through_the_primary_hop(iso):
    cfg = _on(iso)
    db.init(cfg)
    env = _on_env(iso, _fake_ssh(iso))
    manager = iso.name("mgr")
    iso.write_mapping(manager, uuid="mgr-id", fleet="f")
    base = ("fleet-report", "set", "--name", manager, "--json")
    r = iso.run(*base, "--needs-human", "pay a?", env=env, check=0)
    assert "needs row 'pay a?' has no recommendation" in r.stderr
    token = f"#{fleetreport.item_id('pay a?')}=pay it"
    r = iso.run(*base, "--needs-recommendation", token, env=env, check=0)
    assert json.loads(r.stdout)["report"]["needs_human"][0]["recommendation"] == "pay it"
    assert "no recommendation" not in r.stderr


def test_dbr_check_that_matches_nothing_is_refused_by_the_primary(iso):
    """A check/done/drop naming no row is an error through the primary hop too, never
    'applied'; a prefix of the row text names it."""
    cfg = _on(iso)
    db.init(cfg)
    env = _on_env(iso, _fake_ssh(iso))
    manager = iso.name("mgr")
    iso.write_mapping(manager, uuid="mgr-id", fleet="f")
    base = ("fleet-report", "set", "--name", manager, "--json")
    iso.run(*base, "--needs-human", "pay the long supplier invoice?", env=env, check=0)
    r = iso.run(*base, "--needs-check", "pay the lng", env=env, check=None)
    assert r.returncode != 0 and "matches nothing" in r.stderr
    r = iso.run(*base, "--needs-check", "pay the long", env=env, check=0)
    assert json.loads(r.stdout)["report"]["needs_human"][0]["checked"]


def test_dbr_set_message_says_which_store_is_authoritative(iso):
    """infra-master read 'mirror <path>' as 'every host's file changed'. It is THIS host's file;
    the dash and the nudger read the central DB, and the other mirrors follow the next pull."""
    cfg = _on(iso)
    db.init(cfg)
    env = _on_env(iso, _fake_ssh(iso))
    manager = iso.name("mgr")
    iso.write_mapping(manager, uuid="mgr-id", fleet="f")
    r = iso.run("fleet-report", "set", "--name", manager, "--needs-human", "x", env=env, check=0)
    assert "applied to primary; this host's mirror" in r.stderr
    assert "central DB, not the mirror" in r.stderr and "next `cct db pull`" in r.stderr


def test_dbr_parent_grant_keeps_the_holder_and_host_on_the_primary(iso):
    cfg = _on(iso)
    db.init(cfg)
    for fleet in ("infra", "home-infra"):
        orgs.add_fleet(cfg, "Org-ops", fleet, create_org=True)
    orgs.set_parent(cfg, "home-infra", "infra")
    boss = iso.name("infra-master")
    iso.write_mapping(boss, uuid="u-boss", fleet="infra")
    mapping.set_fields(iso.cfg, boss, role="master")
    rep = {**_report("home-infra"), "manager": "sub-manager", "host": "elsewhere"}
    db.apply(cfg, [_import_op(cfg, fleet="home-infra", body=json.dumps(rep))])
    env = _on_env(iso, _fake_ssh(iso))
    iso.run("db", "pull", env=env, check=0)
    iso.run(
        "fleet-report", "set", "--name", boss, "--fleet", "home-infra", "--cooking", "up",
        env=env, check=0,
    )  # fmt: skip
    assert dbreports.show(cfg, "home-infra")["cooking"] == "up"
    assert _q(cfg, "SELECT manager, host FROM fleet_reports") == [("sub-manager", "elsewhere")]
