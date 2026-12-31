"""DBSM: refusals, atomic import, migration gates and recovery edges."""

import contextlib
import json
from pathlib import Path

import pytest
from test_db import _fake_ssh, _on_env, _primary_env
from test_dbsmall import _cfg, _edit, _import, _json_file, _query, _task

from cct import db, dbsmall, settings
from cct.config import Config
from cct.errors import CctError


@pytest.mark.parametrize(
    ("body", "message"),
    [("[", "JSON object"), ("[]", "JSON object"), ('{"x":NaN}', "invalid JSON")],
)
def test_dbsm_09_bad_json_is_refused_before_journal(iso, body, message):
    cfg = _cfg(iso, "fleet_repos")
    db.init(cfg)
    p = Path(iso.state_dir, "input.json")
    p.write_text(body)
    assert message in _import(iso, cfg, "fleet_repos", p, "--apply", check=1).stderr
    assert _query(cfg, "SELECT seq FROM ops") == []
    assert not Path(cfg.db_queue_dir).exists()


@pytest.mark.parametrize(
    ("store", "doc", "message"),
    [
        ("tasks", {"v": 2}, "document v"),
        ("tasks", {"project": "demo", "next": 0}, "positive task number"),
        ("tasks", {"project": "demo", "tasks": {}}, "tasks must be an array"),
        ("tasks", {"project": "demo", "tasks": [1]}, "task must be an object"),
        ("tasks", {"project": "demo", "tasks": [_task(id="wrong")]}, "id/project/num disagree"),
        ("tasks", {"project": "demo", "tasks": [_task(v=True)]}, "task v"),
        ("tasks", {"project": "demo", "tasks": [_task(status="other")]}, "status/priority"),
        ("tasks", {"project": "demo", "tasks": [_task(title="")]}, "title must"),
        (
            "tasks",
            {"project": "demo", "tasks": [_task(description=3)]},
            "description must be a string",
        ),
        ("tasks", {"project": "demo", "tasks": [_task(depends_on=[True])]}, "integer array"),
        ("tasks", {"project": "demo", "tasks": [_task(history={})]}, "history must be an array"),
        ("tasks", {"project": "demo", "tasks": [_task(history=["bad"])]}, "history row"),
        ("tasks", {"project": "demo", "tasks": [_task(), _task()]}, "duplicate task number"),
        ("projects", {"projects": []}, "projects must be an object"),
        ("projects", {"projects": {"demo": {"name": "wrong"}}}, "key/name disagree"),
        ("projects", {"projects": {"demo": {"name": "demo", "tier": "wrong"}}}, "project tier"),
        ("projects", {"projects": {"demo": {"name": "demo", "status": "wrong"}}}, "project status"),
        (
            "projects",
            {"projects": {"demo": {"name": "demo", "path": "relative"}}},
            "path must be absolute",
        ),
        ("settings", {"settings": "bad"}, "settings must be an array"),
        (
            "settings",
            {"settings": [{"scope_kind": "local", "key": "x", "value": 1}]},
            "needs scope_kind",
        ),
        (
            "settings",
            {"settings": [{"scope_kind": "global", "scope": "bad", "key": "x", "value": 1}]},
            "global scope",
        ),
        (
            "settings",
            {"settings": [{"scope_kind": "fleet", "scope": "", "key": "x", "value": 1}]},
            "non-empty string",
        ),
        (
            "settings",
            {"settings": [{"scope_kind": "global", "scope": "", "key": "x" * 201, "value": 1}]},
            "longer than 200",
        ),
        (
            "settings",
            {"settings": [{"scope_kind": "global", "scope": "", "key": "x", "value": 1}] * 2},
            "duplicate scoped key",
        ),
        ("dash_org_assign", {"v": 2, "assign": {}}, "overlay v"),
        ("dash_org_assign", {"assign": []}, "assign must be an object"),
        (
            "dash_org_assign",
            {"assign": {f"f{i}": "Org" for i in range(501)}},
            "too many assignments",
        ),
        ("dash_org_assign", {"assign": {"bad fleet": "Org"}}, "invalid fleet name"),
        ("dash_favorites", {"favs": [3]}, "invalid favorites"),
        ("dash_favorites", {"active": "strange"}, "invalid active mode"),
        ("dash_favorites", {"updated": False}, "updated must be an integer"),
        ("dash_archive", {"archived": []}, "archived must be an object"),
        ("dash_archive", {"archived": {"dev": []}}, "archive fleet must be an object"),
        (
            "dash_archive",
            {"archived": {"dev": {str(i): {"ts": 0} for i in range(101)}}},
            "too many archived items",
        ),
        (
            "dash_archive",
            {"archived": {f"f{i}": {} for i in range(201)}},
            "too many archived items",
        ),
        ("dash_archive", {"archived": {"dev": {"x": {"ts": "bad"}}}}, "numeric ts"),
    ],
)
def test_dbsm_10_known_fields_refuse_both_preview_and_primary(iso, store, doc, message):
    cfg = _cfg(iso, store)
    db.init(cfg)
    p = _json_file(Path(iso.state_dir, "demo.json"), doc)
    assert message in _import(iso, cfg, store, p, check=1).stderr
    op = db.make_op(cfg, store, "import", {"body": p.read_text()}, writer="tester")
    r = db.apply(cfg, [op])[0]
    assert r["outcome"] == db.REFUSED and message in r["detail"]


@pytest.mark.parametrize(
    ("store", "intent", "message"),
    [
        ("fleet_repos", {"action": "unknown"}, "unsupported"),
        ("fleet_repos", {"action": "put", "key": "f"}, "needs value"),
        ("dash_favorites", {"action": "favorites"}, "favs and/or active"),
        (
            "dash_favorites",
            {"action": "favorites", "favs": "bad", "updated": 1},
            "invalid favorites",
        ),
        (
            "dash_archive",
            {"action": "archive", "mode": "bad", "items": []},
            "invalid archive request",
        ),
        (
            "dash_archive",
            {"action": "archive", "mode": "archive", "items": [1]},
            "archive item must be an object",
        ),
    ],
)
def test_dbsm_11_malformed_edits_never_write_a_mirror(iso, store, intent, message):
    cfg = _cfg(iso, store)
    db.init(cfg)
    r = _edit(iso, cfg, store, **intent)
    assert r.returncode == 1 and message in r.stderr
    assert not Path(dbsmall.path(cfg, store)).exists()


def test_dbsm_12_import_is_atomic_at_primary_and_disabled_ops_refuse(iso):
    cfg = _cfg(iso, "orgs,projects")
    db.init(cfg)
    root = Path(iso.state_dir, "batch")
    _json_file(root / "a.json", {"v": 1, "projects": {"valid": {"name": "valid"}}})
    _json_file(root / "b.json", {"v": 1, "projects": {"bad": {"name": "bad", "org": "Missing"}}})
    r = _import(iso, cfg, "projects", root, "--apply", check=1)
    assert "nothing applied" in r.stderr and _query(cfg, "SELECT name FROM projects") == []
    assert _query(cfg, "SELECT seq FROM ops") == []
    off = Config.from_env({**cfg.env, "CCT_DB_STORES": "orgs"})
    op = db.make_op(
        cfg, "projects", "import", {"body": (root / "a.json").read_text()}, writer="tester"
    )
    with pytest.raises(CctError, match="projects is off"):
        db.apply(off, [op])
    assert "projects is off" in _import(iso, off, "projects", root, check=1).stderr
    assert not Path(cfg.projects_file).exists()


def test_dbsm_13_import_cli_guards_paths_and_previews_empty_batch(iso):
    cfg = _cfg(iso, "tasks")
    db.init(cfg)
    wrong = _json_file(Path(iso.state_dir, "wrong.json"), {"project": "demo", "tasks": [_task()]})
    assert "filename" in _import(iso, cfg, "tasks", wrong, check=1).stderr
    assert "cannot read" in _import(iso, cfg, "tasks", wrong.with_name("gone"), check=1).stderr
    assert "store must" in _import(iso, cfg, "orgs", wrong, check=1).stderr
    for args in (
        ("import",),
        ("import", "tasks", "--other"),
        ("import", "tasks", "--apply", "--dry-run"),
        ("edit", "settings", "--stdin"),
        ("edit", "fleet_repos"),
    ):
        assert "usage:" in iso.run("db", *args, env=cfg.env, check=1).stderr
    empty = Path(iso.state_dir, "empty")
    empty.mkdir()
    assert "0 document(s)" in _import(iso, cfg, "tasks", empty, "--apply").stderr
    assert _query(cfg, "SELECT seq FROM ops") == []


def test_dbsm_14_schema5_reader_does_not_touch_legacy_files(iso):
    cfg = _cfg(iso, "settings")
    db.init(cfg)
    p = _json_file(dbsmall.path(cfg, "settings"), {"v": 1, "settings": [], "future": 9})
    before = p.read_bytes()
    with contextlib.closing(db._connect_rw(db.primary_path(cfg))) as con:
        con.execute("PRAGMA user_version=5")
    with pytest.raises(CctError, match="need schema 6"):
        dbsmall.open_store(cfg)
    meta = {}
    dbsmall.export(cfg, meta, force=True)
    assert meta == {} and p.read_bytes() == before
    db.init(cfg)
    assert _query(cfg, "PRAGMA user_version") == [(db.SCHEMA_VERSION,)]


def test_dbsm_15_failed_verification_never_invents_a_write_result(iso, monkeypatch):
    cfg = _cfg(iso, "settings")
    db.init(cfg)
    monkeypatch.setattr(dbsmall, "receipt", lambda *a: None)
    with pytest.raises(CctError, match="applied on primary"):
        settings.set_value(cfg, "global", "", "key", "committed")
    assert _query(cfg, "SELECT json_extract(body, '$.value') FROM settings") == [("committed",)]


def test_dbsm_16_refresh_failure_reports_the_commit_already_happened(iso):
    iso.env["CCT_DB_STORES"] = "settings"
    pcfg = Config.from_env(_primary_env(iso))
    db.init(pcfg)
    op = db.make_op(
        pcfg,
        "settings",
        "set",
        {"scope_kind": "global", "scope": "", "key": "x", "value": 3},
        writer="test",
    )
    result = db.apply(pcfg, [op])[:1]
    cfg = Config.from_env(_on_env(iso, _fake_ssh(iso, dead=("db-primary",))))
    with pytest.raises(CctError, match="applied on primary; replica refresh failed"):
        dbsmall.refresh(cfg, result)
    assert _query(pcfg, "SELECT key FROM settings") == [("x",)]


def test_dbsm_17_file_settings_invalid_inputs_cannot_overwrite(iso):
    p = Path(iso.state_dir, "settings.json")
    cfg = Config.from_env({**iso.env, "CCT_SETTINGS_FILE": str(p)})
    for args in ((), ("get", "x", "--fleet", "f", "--org", "o"), ("bogus",)):
        assert "usage" in iso.run("settings", *args, env=cfg.env, check=1).stderr
    assert (
        "JSON value"
        in iso.run("settings", "set", "x", "bad", "--json", env=cfg.env, check=1).stderr
    )
    with pytest.raises(CctError, match="invalid JSON"):
        settings.set_value(cfg, "global", "", "x", float("nan"))
    p.mkdir()
    with pytest.raises(CctError, match="cannot read"):
        settings.set_value(cfg, "global", "", "x", "new")
    p.rmdir()
    p.write_text("bad")
    with pytest.raises(CctError, match="JSON object"):
        settings.set_value(cfg, "global", "", "x", "new")
    assert p.read_text() == "bad"
    _json_file(
        p,
        {
            "v": 1,
            "future": 4,
            "settings": [
                {"scope_kind": "account", "scope": "b", "key": "x", "value": 9, "extra": 1}
            ],
        },
    )
    settings.set_value(cfg, "account", "b", "x", 10)
    doc = json.loads(p.read_text())
    assert doc["future"] == 4 and doc["settings"][0]["extra"] == 1
    assert (
        json.loads(iso.run("settings", "get", "x", "--account", "b", env=cfg.env, check=0).stdout)
        == 10
    )


def test_dbsm_18_a_reconciling_import_never_overwrites_a_task(iso):
    cfg = _cfg(iso, "tasks")
    db.init(cfg)

    def outcome(title):
        doc = {"v": 1, "project": "demo", "next": 2, "tasks": [_task(title=title)]}
        body = {"body": json.dumps(doc), "reconcile": True}
        return db.apply(cfg, [db.make_op(cfg, "tasks", "import", body, writer="t")])[0]["outcome"]

    assert [outcome(t) for t in ("first", "first", "other")] == [
        db.APPLIED,
        db.APPLIED,
        db.REFUSED,
    ]


def test_dbsm_19_config_table_selection_and_null_removal(iso):
    cfg = _cfg(iso, "fleet_repos")
    db.init(cfg)
    with pytest.raises(CctError, match="unknown config store"):
        dbsmall.read_config(cfg, "fleet_repos; DROP TABLE ops")
    _edit(iso, cfg, "fleet_repos", action="put", key="extension", value=None)
    r = _edit(iso, cfg, "fleet_repos", action="remove", key="extension")
    assert r.returncode == 0 and json.loads(r.stdout) == {"document": {}, "changed": 1}
    r = _edit(iso, cfg, "fleet_repos", action="remove", key="extension")
    assert json.loads(r.stdout)["changed"] == 0


def test_dbsm_20_unreadable_local_receipt_is_reported_as_applied(iso, monkeypatch):
    cfg = _cfg(iso, "settings")
    db.init(cfg)

    def unreadable(_cfg):
        raise CctError("local receipt unavailable", 3)

    monkeypatch.setattr(dbsmall, "open_store", unreadable)
    with pytest.raises(CctError, match="applied on primary; local verification failed"):
        settings.set_value(cfg, "global", "", "x", 1)
    assert _query(cfg, "SELECT key FROM settings") == [("x",)]


def test_dbsm_21_schema_five_migration_keeps_status_and_transcript_rows(iso):
    cfg = _cfg(iso, "transcripts,agent_status,settings")
    db.init(cfg)
    fixture = Path(__file__).resolve().parents[1] / "contracts/fixtures/transcript-index.json"
    pointer = {**json.loads(fixture.read_text()), "host": cfg.host_label}
    status = {
        "session_name": "agent",
        "identifier": "engine",
        "state": "working",
        "reason": "keeping this record",
        "updated_at": "2026-11-10T10:00:00Z",
    }
    ops = [
        db.make_op(cfg, "transcripts", "set", {"record": pointer}, writer="test"),
        db.make_op(
            cfg,
            "agent_status",
            "set",
            {"ident": "stable", "body": json.dumps(status)},
            writer="test",
        ),
    ]
    assert [r["outcome"] for r in db.apply(cfg, ops)[:-1]] == [db.APPLIED, db.APPLIED]
    # Reconstruct v5: populated old stores and audit, no small store or receipt tables.
    with contextlib.closing(db._connect_rw(db.primary_path(cfg))) as con:
        for name in (
            *dbsmall.STORES,
            "small_receipts",
            "task_documents",
            "projects_document",
            "settings_document",
        ):
            con.execute(f"DROP TABLE {name}")
        con.execute("UPDATE meta SET value='5' WHERE key='schema'")
        con.execute("PRAGMA user_version=5")
    before = {
        name: _query(cfg, f"SELECT * FROM {name}")  # noqa: S608 -- closed names
        for name in ("transcripts", "agent_status", "ops")
    }
    assert all(before.values())
    iso.run("db", "migrate", env=cfg.env, check=0)
    assert _query(cfg, "PRAGMA user_version") == [(db.SCHEMA_VERSION,)]
    for name, rows in before.items():
        assert _query(cfg, f"SELECT * FROM {name}") == rows  # noqa: S608 -- closed names
    assert [r["outcome"] for r in db.apply(cfg, ops)[:-1]] == [db.FOUND, db.FOUND]
    assert settings.set_value(cfg, "global", "", "new-setting", True)["value"] is True


def test_dbsm_22_status_title_lookup_is_local_and_optional(iso):
    from test_db import _hops

    from cct import tasks
    from cct.resolve import World

    iso.env["CCT_DB_STORES"] = "tasks"
    pcfg = Config.from_env(_primary_env(iso))
    db.init(pcfg)
    tasks.add(pcfg, World(pcfg), "new task", project="demo")
    local = Config.from_env(_on_env(iso, _fake_ssh(iso)))
    _json_file(
        Path(local.task_dir, "demo.json"),
        {"v": 1, "project": "demo", "tasks": [_task(title="stale mirror")]},
    )
    assert tasks.title(local, "demo-1") == "" and _hops(iso) == []
    db.pull(local)
    assert tasks.title(local, "demo-1") == "new task"
    assert tasks.title(local, "demo-2") == ""
    assert tasks.title(local, "demo-9223372036854775808") == ""
    with contextlib.closing(db._connect_rw(db.replica_path(local))) as con:
        con.execute("DROP TABLE tasks")
        con.execute("PRAGMA user_version=5")
    hops = _hops(iso)
    assert tasks.title(local, "demo-1") == "" and _hops(iso) == hops
