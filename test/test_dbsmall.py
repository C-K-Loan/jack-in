"""DBSM: schema-6 intents, legacy mirrors, import and store isolation."""

import contextlib
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from conftest import CCT_BIN, FakeWorld
from test_db import _fake_ssh, _hops, _on_env, _primary_env

from cct import accounts, db, dbq, dbsmall, lifecycle, settings, tasks
from cct.config import Config
from cct.errors import CctError


def _cfg(iso, stores=None, **more):
    return Config.from_env(
        {
            **iso.env,
            "CCT_DB": "on",
            "CCT_DB_PRIMARY": "local",
            "CCT_DB_STORES": stores or ",".join(dbsmall.STORES),
            **more,
        }
    )


def _query(cfg, sql, args=()):
    with contextlib.closing(db.open_read(cfg)) as con:
        return [tuple(r) for r in con.execute(sql, args)]


def _json_file(path, value):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(value))
    return p


def _import(iso, cfg, store, path=None, *flags, check=0):
    return iso.run(
        "db", "import", store, *([str(path)] if path else []), *flags, env=cfg.env, check=check
    )


def _task(project="demo", num=1, **extra):
    return {
        "v": 1,
        "id": f"{project}-{num}",
        "project": project,
        "num": num,
        "title": "Seed task",
        "status": "todo",
        "priority": "medium",
        "history": [{"ts": "old", "future": [1]}],
        **extra,
    }


def test_dbsm_01_task_ids_and_updates_are_primary_intents(iso):
    cfg = _cfg(iso, "tasks")
    db.init(cfg)
    seed = _json_file(
        Path(cfg.task_dir, "demo.json"),
        {
            "v": 1,
            "project": "demo",
            "next": 9,
            "future_header": {"keep": False},
            "tasks": [_task(num=3, future_row={"keep": [None, 1]})],
        },
    )
    before = seed.read_bytes()
    preview = _import(iso, cfg, "tasks").stderr
    assert "dry run" in preview and "carried verbatim: future_header" in preview
    assert seed.read_bytes() == before and _query(cfg, "SELECT seq FROM ops") == []
    _import(iso, cfg, "tasks", seed, "--apply")
    args = {"project": "demo", "title": "Two stale callers", "by": "test", "ts": "now"}
    ops = [db.make_op(cfg, "tasks", "add", args, writer=host) for host in ("a", "b")]
    rs = db.apply(cfg, ops)
    assert [r[0] for r in _query(cfg, "SELECT num FROM tasks ORDER BY num")] == [3, 9, 10]
    assert db.apply(cfg, [ops[0]])[0]["outcome"] == db.FOUND
    assert _query(cfg, "SELECT num, seq FROM tasks WHERE num>3 ORDER BY num") == [
        (9, rs[0]["seq"]),
        (10, rs[1]["seq"]),
    ]
    r = iso.run(
        "task",
        "status",
        "demo-3",
        "done",
        "--project",
        "demo",
        "--note",
        "shipped",
        "--assign",
        "owner",
        "--json",
        env=cfg.env,
        check=0,
    )
    row = json.loads(r.stdout)
    assert (
        row["assigned_to"] == "owner"
        and row["closed_at"]
        and row["history"][-1]["note"] == "shipped"
    )
    assert row["future_row"] == {"keep": [None, 1]} and row["history"][0]["future"] == [1]
    r = iso.run(
        "task", "status", "demo-3", "todo", "--project", "demo", "--json", env=cfg.env, check=0
    )
    assert (
        json.loads(r.stdout)["closed_at"] == "" and json.loads(r.stdout)["assigned_to"] == "owner"
    )
    mirror = json.loads(seed.read_text())
    assert mirror["next"] == 11 and mirror["future_header"] == {"keep": False}
    seed.unlink()
    r = iso.run("task", "ls", "--project", "demo", "--json", env=cfg.env, check=0)
    assert [t["num"] for t in json.loads(r.stdout)] == [3, 9, 10]
    assert tasks.title(cfg, "demo-3") == "Seed task"
    r = iso.run("task", "add", "CLI receipt", "--project", "demo", "--json", env=cfg.env, check=0)
    assert json.loads(r.stdout)["id"] == "demo-11"
    assert (
        "no task"
        in iso.run("task", "status", "99", "done", "--project", "demo", env=cfg.env, check=1).stderr
    )


def test_dbsm_02_project_merge_and_primary_org_validation(iso):
    cfg = _cfg(iso, "projects,orgs")
    db.init(cfg)
    iso.run("org", "add", "Research", env=cfg.env, check=0)
    row = {"v": 1, "name": "demo", "org": "Research", "fleet": "alpha", "extension": {"x": 1}}
    p = _json_file(cfg.projects_file, {"v": 1, "projects": {"demo": row}, "head": [1, False]})
    _import(iso, cfg, "projects", p, "--dry-run")
    _import(iso, cfg, "projects", p, "--apply")
    iso.run(
        "project", "register", "--project", "demo", "--review-target", "docs", env=cfg.env, check=0
    )
    iso.run("project", "register", "--project", "other", "--org", "Missing", env=cfg.env, check=1)
    r = iso.run("project", "show", "demo", env=cfg.env, check=0)
    actual = json.loads(r.stdout)
    assert (
        actual["org"] == "Research"
        and actual["fleet"] == "alpha"
        and actual["extension"] == {"x": 1}
    )
    assert actual["review_target"] == "docs"
    assert json.loads(p.read_text())["head"] == [1, False]
    assert _query(cfg, "SELECT name, org, fleet FROM projects") == [("demo", "Research", "alpha")]
    with (
        contextlib.closing(db._connect_rw(db.primary_path(cfg))) as con,
        pytest.raises(sqlite3.IntegrityError),
    ):
        con.execute("UPDATE projects SET fleet='forged'")


def test_dbsm_03_settings_scopes_and_opaque_values(iso):
    cfg = _cfg(iso, "settings")
    db.init(cfg)
    for args, value in (
        (["model", "default"], "default"),
        (["model", "false", "--json", "--fleet", "dev"], False),
        (["model", '{"weight": 2}', "--json", "--org", "dev"], {"weight": 2}),
        (["model", "null", "--json", "--account", "b"], None),
    ):
        r = iso.run("settings", "set", *args, env=cfg.env, check=0)
        assert json.loads(r.stdout)["value"] == value
    assert (
        json.loads(
            iso.run("settings", "get", "model", "--fleet", "dev", env=cfg.env, check=0).stdout
        )
        is False
    )
    assert json.loads(
        iso.run("settings", "get", "model", "--org", "dev", env=cfg.env, check=0).stdout
    ) == {"weight": 2}
    assert len(json.loads(iso.run("settings", "ls", env=cfg.env, check=0).stdout)) == 4
    assert len(json.loads(iso.run("settings", "ls", "--global", env=cfg.env, check=0).stdout)) == 1
    p = Path(dbsmall.path(cfg, "settings"))
    doc = json.loads(p.read_text())
    doc["future"] = {"x": [1, False]}
    doc["settings"][0]["extension"] = "opaque"
    _json_file(p, doc)
    _import(iso, cfg, "settings", p, "--apply")
    iso.run("settings", "set", "model", "new", "--account", "b", env=cfg.env, check=0)
    saved = json.loads(p.read_text())
    assert saved["future"] == doc["future"] and saved["settings"][0]["extension"] == "opaque"
    assert iso.run("settings", "get", "absent", env=cfg.env, check=1).stderr.startswith(
        "cct settings: no"
    )


def test_dbsm_04_account_reads_db_and_file_mode_stays_byte_identical(iso, monkeypatch):
    iso.setup_account("b")
    cfg = _cfg(iso, "account_ownership")
    db.init(cfg)
    p = _json_file(cfg.acct_map, {"future": {"unknown": 2}})
    _import(iso, cfg, "account_ownership", p, "--apply")
    iso.run("account", "set-fleet", "dev", "b", env=cfg.env, check=0)
    assert json.loads(p.read_text()) == {"future": {"unknown": 2}, "dev": "b"}
    p.write_text('{"dev":"hand edit"}')
    assert lifecycle._fleet_account(cfg, "dev") == "b"
    assert "dev → b" in iso.run("account", "ls", env=cfg.env, check=0).stdout
    accounts.set_fleet(cfg, FakeWorld(cfg), "dev", "a", hint=False)
    assert dbsmall.read_config(cfg, "account_ownership") == {"future": {"unknown": 2}}
    assert p.read_text() == '{"dev":"hand edit"}'
    assert str(p) in db.status(cfg)["small_mirror_diverged"]
    assert "MIRROR DIVERGED" in db.render_status(db.status(cfg))

    monkeypatch.setattr(tasks, "_now", lambda: "fixed")
    left, right = (
        _cfg(iso, "orgs", CCT_DIR=str(Path(iso.state_dir, x))) for x in ("left", "right")
    )
    right.env["CCT_DB"] = "off"
    right = Config.from_env(right.env)
    assert left.task_dir != right.task_dir and left.projects_file != right.projects_file
    assert left.acct_map != right.acct_map
    for local in (left, right):
        tasks.add(local, FakeWorld(local), "file mode", project="demo")
        tasks.project_register(local, FakeWorld(local), "demo", fleet="dev")
        accounts.set_fleet(local, FakeWorld(local), "dev", "b")
        assert not Path(local.db_dir).exists()
    assert (
        Path(left.task_dir, "demo.json").read_bytes()
        == Path(right.task_dir, "demo.json").read_bytes()
    )
    assert Path(left.projects_file).read_bytes() == Path(right.projects_file).read_bytes()
    assert Path(left.acct_map).read_bytes() == Path(right.acct_map).read_bytes()
    assert settings.set_value(right, "global", "", "k", False)["value"] is False
    assert settings.set_value(right, "global", "", "k", 0)["value"] == 0


def test_dbsm_05_replica_pull_guards_typed_edits_and_off_store(iso):
    primary = str(Path(iso.state_dir, "primary-repos.json"))
    local = Path(iso.state_dir, "local-repos.json")
    iso.env.update(CCT_DB_STORES="fleet_repos", CCT_DASH_FLEET_REPOS=primary)
    pcfg = Config.from_env(_primary_env(iso))
    db.init(pcfg)
    lcfg = Config.from_env(_on_env(iso, _fake_ssh(iso), CCT_DASH_FLEET_REPOS=str(local)))
    dbsmall.write(lcfg, "fleet_repos", "edit", {"action": "put", "key": "future", "value": False})
    assert json.loads(local.read_text()) == {"future": False}
    assert any("apply --stdin" in r["cmd"] for r in _hops(iso))
    local.write_text('{"future":0}')
    assert str(local) in db.status(lcfg)["small_mirror_diverged"]
    db.pull(lcfg)
    assert local.read_text() == '{"future":0}'
    assert json.loads(Path(str(local) + ".db-export").read_text())["future"] is False
    db.pull(lcfg, force_mirror=True)
    assert json.loads(local.read_text())["future"] is False
    assert not Path(str(local) + ".db-export").exists()
    local.write_text("unreadable JSON")
    db.pull(lcfg)
    assert local.read_text() == "unreadable JSON"
    disabled = Config.from_env({**lcfg.env, "CCT_DB_STORES": "settings"})
    db.pull(disabled, force_mirror=True)
    assert local.read_text() == "unreadable JSON"
    assert db.status(disabled)["small_mirror_diverged"] == []
    all_off = Config.from_env({**lcfg.env, "CCT_DB_STORES": "orgs"})
    assert "small_mirror_diverged" not in db.status(all_off)
    db.pull(lcfg, force_mirror=True)
    local.write_text('{"new":["o/r"],"future":{"keys":true}}')
    _import(iso, lcfg, "fleet_repos", local, "--apply")
    assert dbsmall.read_config(pcfg, "fleet_repos")["future"] == {"keys": True}
    assert db.status(lcfg)["small_mirror_diverged"] == []


def test_dbsm_06_remote_receipt_after_no_inline_snapshot_and_outage(iso, monkeypatch):
    iso.env["CCT_DB_STORES"] = "tasks"
    pcfg = Config.from_env(_primary_env(iso))
    db.init(pcfg)
    lcfg = Config.from_env(_on_env(iso, _fake_ssh(iso)))
    db.pull(lcfg)  # stale but present after the write; a first-read bootstrap cannot mask the guard
    hops_before = len(_hops(iso))
    monkeypatch.setattr(db, "install_inline", lambda *a, **kw: False)
    first = tasks.add(lcfg, FakeWorld(lcfg), "first", project="demo")
    assert first["id"] == "demo-1" and any(
        "snapshot --stdout" in r["cmd"] for r in _hops(iso)[hops_before:]
    )
    p = Path(lcfg.task_dir, "demo.json")
    before = p.read_bytes()
    dead = Config.from_env(_on_env(iso, _fake_ssh(iso, dead=(lcfg.db_primary,))))
    with pytest.raises(CctError, match="unreachable"):
        tasks.add(dead, FakeWorld(dead), "must not fall back", project="demo")
    assert p.read_bytes() == before and _query(pcfg, "SELECT COUNT(*) FROM tasks") == [(1,)]
    assert dbq.pending_count(dead) == 0
    assert len(tasks.rows(lcfg, project="demo")) == 1


def _edit(iso, cfg, store, **args):
    return subprocess.run(
        [CCT_BIN, "db", "edit", store, "--stdin"],
        input=json.dumps(args),
        capture_output=True,
        text=True,
        env=cfg.env,
        cwd=iso.agent_root,
        check=False,
    )


def test_dbsm_07_overlays_merge_intent_and_keep_unknown_fields(iso):
    cfg = _cfg(iso)
    db.init(cfg)
    docs = {
        "dash_org_assign": {"v": 1, "assign": {"keep": "Org"}, "future": {"key": None}},
        "dash_favorites": {"favs": ["a", "b"], "active": "all", "future": {"key": None}},
        "dash_archive": {
            "v": 1,
            "archived": {"dev": {"x": {"ts": 1, "opaque": "keep"}}},
            "future": {"key": None},
        },
    }
    for store, doc in docs.items():
        p = _json_file(dbsmall.path(cfg, store), doc)
        _import(iso, cfg, store, p, "--apply")
    r = _edit(
        iso,
        cfg,
        "dash_org_assign",
        action="assign",
        fleet="Other.Fleet",
        org="@orgless",
        base_org="Org",
    )
    assert (
        r.returncode == 0
        and json.loads(r.stdout)["document"]["assign"]["Other.Fleet"] == "@orgless"
    )
    assert (
        _edit(
            iso,
            cfg,
            "dash_org_assign",
            action="assign",
            fleet="Other.Fleet",
            org="",
            base_org="Org",
        ).returncode
        == 0
    )
    assert (
        _edit(iso, cfg, "dash_favorites", action="favorites", active="active", updated=2).returncode
        == 0
    )
    assert (
        _edit(iso, cfg, "dash_favorites", action="favorites", favs=["a", "a"], updated=3).returncode
        == 0
    )
    favs = Path(dbsmall.path(cfg, "dash_favorites"))
    assert json.loads(favs.read_text())["active"] == "active"
    assert json.loads(Path(str(favs) + ".prev").read_text())["favs"] == ["a", "b"]
    r = _edit(
        iso,
        cfg,
        "dash_archive",
        action="archive",
        mode="archive",
        items=[{"fleet": "dev", "item": "x"}],
        ts=7,
    )
    assert r.returncode == 0 and json.loads(r.stdout)["document"]["archived"]["dev"]["x"] == {
        "ts": 7,
        "opaque": "keep",
    }
    r = _edit(
        iso,
        cfg,
        "dash_archive",
        action="archive",
        mode="unarchive",
        items=[{"fleet": "dev", "item": "x"}, {"fleet": "dev", "item": "absent"}],
    )
    assert r.returncode == 0 and json.loads(r.stdout)["changed"] == 1
    for store in docs:
        assert json.loads(Path(dbsmall.path(cfg, store)).read_text())["future"] == {"key": None}
