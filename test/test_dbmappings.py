"""DBM: mapping claims, owner projections and lifecycle recovery."""

from __future__ import annotations

import io
import json
import os
import platform
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import FakeWorld
from test_db import _on_env, _primary_env, _q
from test_relocate import layout

from cct import (
    cwdmig,
    db,
    dbbus,
    dbcli,
    dbmappingmirror,
    dbmappings,
    dbq,
    fleetreport,
    ids,
    journal,
    lifecycle,
    mapping,
    relocate,
    remote,
    rename,
    settings,
    tags,
    tmuxctl,
    transcripts,
)
from cct.config import Config
from cct.errors import CctError, failed
from cct.jsonio import read_json, write_json_atomic


def _primary(iso, **env):
    return Config.from_env(
        {**_primary_env(iso), "CCT_HOST": "primary", "CCT_DB_STORES": "orgs,mappings", **env}
    )


def _record(name, cid, **extra):
    return ids.from_legacy(name, {"engine": "claude", "uuid": "engine-" + cid, **extra}, cid)


def _op(cfg, verb, **args):
    return db.make_op(cfg, "mappings", verb, args, writer="test")


def _import(cfg, *bodies, owner=None):
    return _op(cfg, "import", bodies=list(bodies), owner=owner or cfg.host_label)


def _put(cfg, op, *, writer=None):
    if writer:
        op = {**op, "host": writer}
    return db.apply(cfg, [op])[0]


def _spawn(cfg, name, **fields):
    return mapping.upsert(cfg, name, cwd=cfg.agent_root, engine="claude", **fields)


def _move_archive(cfg, name, *, restore=False):
    return mapping.archive_mapping(cfg, name, restore=restore, check=lambda m: None)


def _install(cfg, primary):
    body = db.snapshot_bytes(primary)
    db.install_replica(cfg, body, db.snapshot_header(primary, body), out=io.StringIO())


def _replica(iso):
    return Config.from_env(
        _on_env(iso, CCT_HOST="replica", CCT_DB_STORES="orgs,mappings", CCT_DB_DEADLINE="0.2")
    )


def test_dbm_01_schema_7_upgrade_keeps_other_rows_and_readonly_vacuum(iso):
    cfg = _primary(iso, CCT_DB_STORES="orgs,bus,settings,mappings")
    p = db.init(cfg)
    org = db.make_op(cfg, "orgs", "add", {"org": "Keep"}, writer="test")
    db.apply(cfg, [org])
    row = {
        "ts": "2026-11-10T10:00:00Z",
        "from": "agent",
        "to": "human",
        "project": "demo",
        "priority": "normal",
        "kind": "normal",
        "text": "keep",
    }
    assert _put(cfg, dbbus.make_append(cfg, 0, json.dumps(row)))["outcome"] == db.APPLIED
    settings.set_value(cfg, "global", "", "model", "keep")
    bus_before = _q(cfg, "SELECT * FROM bus")
    settings_before = _q(cfg, "SELECT * FROM settings")
    audit = _q(cfg, "SELECT * FROM ops")
    with sqlite3.connect(p) as con:
        con.execute("DROP TABLE mappings")
        con.execute("PRAGMA user_version=7")
    db.init(cfg)
    assert _q(cfg, "PRAGMA user_version") == [(db.SCHEMA_VERSION,)]
    assert _q(cfg, "SELECT org FROM orgs") == [("Keep",)]
    assert _q(cfg, "SELECT * FROM bus") == bus_before
    assert _q(cfg, "SELECT * FROM settings") == settings_before
    assert _q(cfg, "SELECT * FROM ops") == audit
    assert _put(cfg, _import(cfg, _record("alpha", "c1")))["outcome"] == db.APPLIED
    with sqlite3.connect(p) as con:
        for col in ("cct_uuid", "name", "fleet", "engine", "engine_uuid", "archived"):
            with pytest.raises(sqlite3.IntegrityError):
                con.execute(f"UPDATE mappings SET {col} = 'forged'")  # noqa: S608
    with sqlite3.connect(f"file:{p}?mode=ro", uri=True) as con:
        snap = str(Path(cfg.db_dir) / "snapshot.sqlite")
        con.execute("VACUUM INTO ?", (snap,))
    with sqlite3.connect(snap) as con:
        assert con.execute("SELECT name FROM mappings").fetchall() == [("alpha",)]


def test_dbm_02b_force_new_identity_sets_the_archived_identity_aside(iso, monkeypatch):
    """D1/W12: the archived identity is renamed aside (kept), so the name never holds two."""
    monkeypatch.setattr(mapping.time, "strftime", lambda fmt, t=None: "20261208T210000Z")
    cfg = _primary(iso)
    db.init(cfg)
    name = iso.name("aside")
    cid = _spawn(cfg, name, uuid="engine-old")["cct_uuid"]
    _move_archive(cfg, name)
    assert dbmappings.set_aside(cfg, "never-archived", "x") is None  # nothing to set aside
    mapping.refuse_archived(cfg, name, force_new=True, new_identity=True)
    assert mapping.load_archived(cfg, name) is None
    [aside] = mapping.archived_names(cfg)
    assert aside.startswith(f"{name}-archived-")
    kept = mapping.load_archived(cfg, aside)
    assert kept["cct_uuid"] == cid and kept["uuid"] == "engine-old"  # kept, still archived
    new = _spawn(cfg, name, uuid="engine-new", allow_archived=True)
    assert new["cct_uuid"] != cid
    assert _move_archive(cfg, name)["archive"]["state"] == "archived"  # no dead end
    mapping.refuse_archived(cfg, name, force_new=True, new_identity=True)  # a second round
    assert len(mapping.archived_names(cfg)) == 2
    assert any(n.endswith("Z-2") for n in mapping.archived_names(cfg))  # same second: suffixed


def test_dbm_02c_both_halves_come_from_one_table_read(iso, monkeypatch):
    """`cct ls` builds its adoptable index from active AND archived mappings: one read."""
    from cct import adopt

    cfg = _primary(iso)
    db.init(cfg)
    live, gone, again = iso.name("live"), iso.name("gone"), iso.name("again")
    _spawn(cfg, live, uuid="engine-live")
    _spawn(cfg, gone, uuid="engine-gone")
    _move_archive(cfg, gone)
    _spawn(cfg, again, uuid="engine-old")
    _move_archive(cfg, again)
    mapping.refuse_archived(cfg, again, force_new=True, new_identity=True)
    _spawn(cfg, again, uuid="engine-new", allow_archived=True)  # a name in both halves
    two_reads = (mapping.load_all_listing(cfg), mapping.load_all_listing(cfg, archived=True))
    assert set(two_reads[0]) == {live, again} and gone in two_reads[1]
    reads, real = [], dbmappings.read_rows
    monkeypatch.setattr(
        dbmappings,
        "read_rows",
        lambda c, name=None, **kw: (reads.append(name), real(c, name, **kw))[1],
    )
    both = mapping.load_both_listing(cfg)
    assert both == two_reads and [list(h) for h in both] == [list(h) for h in two_reads]
    assert reads == [None]  # ONE whole-table read for the two halves
    del reads[:]
    managed = adopt._managed_uuids(cfg)
    assert reads == [None]
    assert managed["engine-live"] == live and managed["engine-gone"] == gone
    assert managed["engine-new"] == again
    del reads[:]
    adopt.unmanaged_all(cfg)  # the whole `cct ls` path: the same one read
    assert reads == [None]
    # The first record wins per name in each half, as in `load_all`.
    twice = dbmappings._records(cfg) * 2
    monkeypatch.setattr(dbmappings, "_records", lambda c, name=None: twice)
    assert dbmappings.load_both(cfg) == two_reads
    # A refusal from the one read degrades exactly as the two separate calls do.
    monkeypatch.setattr(dbmappings, "load_both", lambda c: (_ for _ in ()).throw(failed("refused")))
    assert mapping.load_both_listing(cfg) == two_reads
    # The file store has no shared read: the same two calls as before.
    assert mapping.load_both_listing(iso.cfg) == (
        mapping.load_all_listing(iso.cfg),
        mapping.load_all_listing(iso.cfg, archived=True),
    )


def test_dbm_02_primary_intents_identity_claims_and_archive_reservations(iso):
    cfg = _primary(iso)
    db.init(cfg)
    one, two = iso.name("one"), iso.name("two")
    m = _spawn(cfg, one, uuid="engine-a", tags=["x"], account="work", mcp=True, pty=False)
    cid = m["cct_uuid"]
    assert list(read_json(mapping.path(cfg, one)))[-1] == "cct_uuid"
    assert mapping.all_names(cfg) == [one]
    assert mapping.uuid_owner(cfg, "engine-a", exclude=one) is None
    assert mapping.uuid_owner(cfg, "engine-a") == one
    stale = _op(cfg, "spawn", name=one, cct_uuid=cid, existing=True, uuid="old-engine")
    assert "changed name, conversation" in _put(cfg, stale)["detail"]
    mapping.set_fields(cfg, one, measured={"ok": True})
    assert _spawn(cfg, one)["measured"] == {"ok": True}
    assert mapping.load(cfg, one)["pty"] is False
    assert mapping.load(cfg, one)["account"] == "work"
    m = _spawn(cfg, one, account="", mcp=False)
    assert m["account"] == "" and "mcp" not in m
    tag = _op(cfg, "tags", name=one, cct_uuid=cid, ops=["+y"])
    refused = _put(cfg, _op(cfg, "tags", name=one, cct_uuid=cid, ops=["+no"]), writer="other")
    assert refused["outcome"] == db.REFUSED and "belongs to primary:" in refused["detail"]  # X12
    assert _put(cfg, tag)["outcome"] == db.APPLIED
    assert _put(cfg, tag)["outcome"] == db.FOUND
    assert dbmappings.tags(cfg, one, ["+z", "+x", "-missing", "-y"]) == (
        ["x", "z"],
        ["cct tag: 'x' already set (no-op)", "cct tag: 'missing' not set — nothing to remove"],
    )
    assert cwdmig._repoint_mapping(cfg, one, "/stale", "/wrong")["cwd"] == cfg.agent_root
    assert cwdmig._repoint_mapping(cfg, one, cfg.agent_root, "/right")["cwd"] == "/right"
    assert (
        _put(cfg, _op(cfg, "rename", name=one, cct_uuid=cid, new=two), writer="other")["outcome"]
        == db.REFUSED
    )
    dest = mapping.rename_mapping(cfg, one, two)
    assert dest["cct_uuid"] == cid and dest["former_name"] == one
    assert mapping.load(cfg, one) is None
    assert not Path(mapping.path(cfg, one)).exists()
    assert mapping.rename_mapping(cfg, one, two) == dest
    assert mapping.rename_mapping(cfg, two, two) == dest
    assert mapping.rename_mapping(cfg, "missing", "missing-new") is None
    assert (
        _put(cfg, _op(cfg, "fields", name=one, cct_uuid=cid, fields={"fleet": "wrong"}))["outcome"]
        == db.REFUSED
    )
    assert _move_archive(cfg, two)["archive"]["state"] == "archived"
    assert _move_archive(cfg, two)["archive"]["state"] == "archived"
    assert mapping.load(cfg, two) is None
    assert mapping.load(cfg, two, include_archived=True)["cct_uuid"] == cid
    assert mapping.all_names(cfg, include_archived=True) == [two]
    assert mapping.archived_names(cfg) == [two]
    assert "archived" in mapping.uuid_owner(cfg, "engine-a", exclude=two)
    with pytest.raises(CctError, match="archived"):
        mapping.refuse_archived(cfg, two)
    with pytest.raises(CctError, match="--force-new-identity"):
        mapping.refuse_archived(cfg, two, force_new=True)  # `--new` alone never reuses it
    mapping.refuse_archived(cfg, two, force_new=True, new_identity=True, check=True)  # asks only
    with pytest.raises(CctError, match="claimed"):
        _spawn(cfg, two, uuid="other")
    with pytest.raises(CctError, match="conversation"):
        _spawn(cfg, two, uuid="engine-a", allow_archived=True)
    new = _spawn(cfg, two, uuid="new-engine", allow_archived=True)
    assert new["cct_uuid"] != cid
    with pytest.raises(CctError, match="both active and archived"):
        _move_archive(cfg, two, restore=True)
    mapping.rename_mapping(cfg, two, one)
    restored = _move_archive(cfg, two, restore=True)
    assert restored["archive"]["state"] == "active"
    assert restored["archive_history"][0]["state"] == "archived"
    assert mapping.load(cfg, two)["cct_uuid"] == cid
    assert mapping.load_archived(cfg, two) is None
    assert all(ev.get("db_seq") for ev in journal.read_events(cfg) if "post_image" in ev)
    with pytest.raises(CctError, match="no saved mapping"):
        _move_archive(cfg, "missing")
    with pytest.raises(CctError, match="callbacks"):
        mapping.set_fields(cfg, two, merge=lambda m: {})


def test_dbm_03_import_and_guard_idempotence(iso, capsys):
    cfg = _primary(iso)
    db.init(cfg)
    off = replace(cfg, db_stores=frozenset({"orgs"}))
    m = _spawn(off, iso.name("agent"), account="v2")
    n, cid = m["tmux_name"], m["cct_uuid"]
    ip = Path(ids.record_path(cfg, cid))
    lp = Path(mapping.path(cfg, n))
    # Real preflight shape: stale account and a legacy-only opaque rider.
    write_json_atomic(str(lp), {**m, "account": "old", "measured": {"mail_ok": True}})
    old = (ip.read_bytes(), lp.read_bytes())
    assert dbcli.cmd_db(cfg, ["import-mappings", "--dry-run"]) == 0
    assert _q(cfg, "SELECT COUNT(*) FROM mappings") == [(0,)]
    assert (ip.read_bytes(), lp.read_bytes()) == old
    assert "carried legacy fields verbatim: measured" in capsys.readouterr().out
    assert dbcli.cmd_db(cfg, ["import-mappings", "--apply"]) == 0
    assert dbcli.cmd_db(cfg, ["import-mappings", "--apply"]) == 0
    assert (ip.read_bytes(), lp.read_bytes()) == old
    assert mapping.load(cfg, n)["account"] == "v2"
    assert mapping.load(cfg, n)["measured"] == {"mail_ok": True}
    assert dbcli.cmd_db(cfg, ["export-mappings"]) == 0
    assert read_json(str(lp))["account"] == "v2"
    write_json_atomic(str(lp), {**read_json(str(lp)), "account": "hand"})
    mapping.set_fields(cfg, n, fleet="new")
    assert mapping.load(cfg, n)["fleet"] == "new"
    assert read_json(str(lp))["account"] == "hand"
    assert dbcli.cmd_db(cfg, ["export-mappings"]) == 3
    assert dbcli.cmd_db(cfg, ["export-mappings", "--force-mirror"]) == 0
    assert read_json(str(lp))["account"] == "v2"
    assert read_json(str(lp))["fleet"] == "new"
    with pytest.raises(CctError, match="before enabling"):
        ids.migrate(cfg, set(), apply=True)
    with pytest.raises(CctError, match="store mappings is off"):
        dbcli.cmd_db(off, ["import-mappings", "--apply"])
    for args in (["import-mappings", "--apply", "--dry-run"], ["export-mappings", "extra"]):
        with pytest.raises(CctError, match="usage"):
            dbcli.cmd_db(cfg, args)


def test_dbm_04_import_collision_is_atomic_and_identifies_both_owners(iso):
    cfg = _primary(iso)
    db.init(cfg)
    assert (
        _put(cfg, _import(cfg, _record("shared", "first"), owner="other"))["outcome"] == db.APPLIED
    )
    collide = _import(cfg, _record("unrelated", "new"), _record("shared", "second"))
    r = _put(cfg, collide)
    assert r["outcome"] == db.REFUSED
    assert "other/first" in r["detail"] and "primary/second" in r["detail"]
    assert _q(cfg, "SELECT name FROM mappings") == [("shared",)]
    assert "belongs to other:shared" in _put(cfg, _import(cfg, _record("other", "first")))["detail"]
    assert mapping.load(cfg, "shared") is None
    assert mapping.all_names(cfg) == []
    assert not Path(mapping.path(cfg, "shared")).exists()
    with pytest.raises(CctError, match="claimed"):
        _spawn(cfg, "shared")


def _on_the_default_server(monkeypatch, cfg):
    """A spawn there records no tmux socket, so it is one op (as on every ordinary host)."""
    sock = tmuxctl.named_socket(cfg)
    monkeypatch.setattr(tmuxctl, "default_socket", lambda: sock)


def test_dbm_05_replica_reads_receipts_after_lost_answer_and_large_snapshot(iso, monkeypatch):
    primary = _primary(iso)
    cfg = _replica(iso)
    _on_the_default_server(monkeypatch, cfg)
    db.init(primary)
    _install(cfg, primary)
    monkeypatch.setattr(db, "INLINE_SNAPSHOT_MAX", 1)
    sent = []

    def hop(config, host, argv, *, input, deadline):  # noqa: A002 — transport signature
        assert config == cfg and host == cfg.db_primary and deadline == cfg.db_deadline
        assert "--snapshot" not in argv
        ops = [json.loads(s) for s in input.splitlines()]
        sent.append(ops)
        answer = db.apply_lines(primary, input.decode(), atomic=False, snapshot=False)
        if len(sent) == 1:
            return SimpleNamespace(returncode=255, stdout=b"", stderr=b"lost after commit")
        return SimpleNamespace(returncode=0, stdout=answer.encode(), stderr=b"")

    monkeypatch.setattr(remote, "run_io", hop)
    name = iso.name("agent")
    rec = _spawn(cfg, name, uuid="engine")
    assert sent[0] == sent[1]
    assert _q(primary, "SELECT COUNT(*) FROM mappings") == [(1,)]
    assert _q(primary, "SELECT COUNT(*) FROM ops") == [(1,)]
    assert mapping.load(primary, name) is None
    assert mapping.load(cfg, name)["cct_uuid"] == rec["cct_uuid"]
    assert read_json(mapping.path(cfg, name))["cct_uuid"] == rec["cct_uuid"]
    assert dbmappingmirror.receipts(cfg)
    other = iso.name("renamed")
    assert mapping.rename_mapping(cfg, name, other)["cct_uuid"] == rec["cct_uuid"]
    assert mapping.load(cfg, name) is None
    assert not Path(mapping.path(cfg, name)).exists()
    _install(cfg, primary)
    assert not dbmappingmirror.receipts(cfg)
    assert mapping.load(cfg, other)["cct_uuid"] == rec["cct_uuid"]
    assert dbq.pending(cfg, "mappings") == []
    assert len(sent) == 3


def test_dbm_06_projection_resume_after_wal_and_identity_write(iso, monkeypatch, capfd):
    cfg = _primary(iso)
    db.init(cfg)
    m = _spawn(cfg, "first")
    cid = m["cct_uuid"]

    def stop(config, phase):
        if phase == "record":
            raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(mapping, "_crash", stop)
        assert mapping.rename_mapping(cfg, "first", "second")["cct_uuid"] == cid
    assert "committed; mirror projection needs repair" in capfd.readouterr().err
    assert Path(mapping.path(cfg, "first")).is_file()
    assert not Path(mapping.path(cfg, "second")).exists()
    assert dbmappingmirror.export(cfg)
    assert not Path(mapping.path(cfg, "first")).exists()
    assert Path(mapping.path(cfg, "second")).is_file()
    assert sum(ev.get("op") == "rename" for ev in journal.read_events(cfg)) == 1
    assert journal.replay(cfg)[cid]["name"] == "second"


@pytest.mark.parametrize(
    ("verb", "args", "detail"),
    [
        ("import", {"owner": "primary", "bodies": []}, "nonempty"),
        ("import", {"owner": "primary", "bodies": [None]}, "v2 object"),
        ("import", {"owner": "primary", "bodies": [_record("a", "names.idx")]}, "name index"),
        ("import", {"owner": "primary", "bodies": [_record("a", "a") | {"fleet": 1}]}, "string"),
        (
            "import",
            {"owner": "primary", "bodies": [_record("a", "a") | {"started_at": True}]},
            "integer",
        ),
        ("import", {"owner": "primary", "bodies": [_record("a", "a", pty=1)]}, "boolean"),
        ("import", {"owner": "primary", "bodies": [_record("a", "a", tags=[1])]}, "strings"),
        (
            "import",
            {"owner": "primary", "bodies": [_record("a", "a", archive={})]},
            "archive needs",
        ),
        (
            "import",
            {"owner": "primary", "bodies": [_record("a", "a", archive_history=[1])]},
            "objects",
        ),
        (
            "import",
            {"owner": "primary", "bodies": [_record("a", "a", nonfinite=float("nan"))]},
            "invalid JSON",
        ),
        ("import", {"owner": "primary", "bodies": [{}]}, "v2 object"),
        (
            "import",
            {"owner": "primary", "bodies": [{"name": "a", "cct_uuid": "a", "schema": 2}]},
            "record needs",
        ),
        ("import", {"owner": "../other", "bodies": [_record("a", "a")]}, "filename"),
        (
            "import",
            {"owner": "primary", "bodies": [_record("a", "a") | {"uuid": "bad"}]},
            "legacy alias",
        ),
        ("fields", {"fields": {"fleet": "\ud800"}}, "valid UTF-8"),
        ("fields", {"fields": {"cct_uuid": "other"}}, "cannot change identity"),
        ("fields", {"fields": None}, "cannot change identity"),
        ("cwd", {"old": 1, "new": "/new"}, "strings"),
        ("tags", {"ops": "string"}, "list of signed"),
        ("tags", {"ops": ["bad"]}, "ops must be"),
        ("rename", {"new": "../outside"}, "filename"),
        ("repoint-group", {"members": []}, "group needs"),
        (
            "spawn",
            {"name": "b", "cct_uuid": "b", "existing": False, "fields": None},
            "invalid spawn fields",
        ),
        (
            "spawn",
            {"name": "b", "cct_uuid": "b", "existing": False, "fields": {"unknown": 1}},
            "invalid spawn fields",
        ),
        (
            "spawn",
            {"name": "b", "cct_uuid": "b", "existing": False, "fields": {"cwd": 1}},
            "cwd must be",
        ),
        (
            "spawn",
            {"name": "b", "cct_uuid": "b", "existing": False, "fields": {"pty": 1}},
            "boolean or null",
        ),
        (
            "spawn",
            {"name": "b", "cct_uuid": "b", "existing": False, "fields": {"cwd": "/old"}},
            "integer",
        ),
        (
            "spawn",
            {
                "name": "b",
                "cct_uuid": "b",
                "existing": False,
                "fields": {"account": 1, "started_at": 0},
            },
            "string or null",
        ),
        (
            "spawn",
            {
                "name": "b",
                "cct_uuid": "b",
                "existing": False,
                "fields": {"tags": 1, "started_at": 0},
            },
            "strings or null",
        ),
        (
            "spawn",
            {"name": "b", "cct_uuid": "b", "existing": False, "fields": {"started_at": 0}},
            "needs cwd",
        ),
    ],
)
def test_dbm_07_invalid_intents_leave_rows_unchanged(iso, verb, args, detail):
    cfg = _primary(iso)
    db.init(cfg)
    assert _put(cfg, _import(cfg, _record("a", "a")))["outcome"] == db.APPLIED
    before = _q(cfg, "SELECT body FROM mappings")
    op = _op(cfg, verb, **({"name": "a", "cct_uuid": "a"} | args))
    result = _put(cfg, op)
    assert result["outcome"] == db.REFUSED
    assert detail in result["detail"]
    assert _q(cfg, "SELECT body FROM mappings") == before


def test_dbm_08_cli_tag_and_file_only_scope(iso):
    cfg = _primary(iso, CCT_JOURNAL="off")
    db.init(cfg)
    off = replace(cfg, db_stores=frozenset({"orgs"}))
    n = iso.name("legacy")
    _spawn(off, n)
    with pytest.raises(CctError, match="exists only in files"):
        _spawn(cfg, n)
    assert dbcli.cmd_db(cfg, ["import-mappings", "--apply"]) == 0
    out = io.StringIO()
    world = FakeWorld(cfg, live=[n])
    world.tmux.set_option = lambda *a: None
    assert tags.tag(cfg, world, n, ["+Go", "-missing"], out=out) == 0
    assert out.getvalue() == "go\n"
    assert journal.read_events(cfg) == []
    assert mapping.load(cfg, n)["tags"] == ["go"]
    with pytest.raises(CctError, match="no mapping"):
        dbmappings.set_fields(cfg, "missing", {"fleet": "none"}, "fleet")


def test_dbm_09_rename_after_primary_refusal_or_tmux_failure(iso, monkeypatch):
    cfg = _primary(iso)
    db.init(cfg)
    old, new = iso.name("old"), iso.name("new")
    m = _spawn(cfg, old)
    world = FakeWorld(cfg, live=[old])
    changes = []
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")
    world.tmux.set_session_env = lambda *a: changes.append(a)
    world.tmux.display = lambda *a: "$1:%2:42"
    world.tmux.rename_session = lambda *a: False
    other = _record(new, "alien")
    assert _put(cfg, _import(cfg, other, owner="other"))["outcome"] == db.APPLIED
    with pytest.raises(CctError, match="claimed"):
        rename.rename_session(cfg, world, old, new, send_tui=False)
    assert world.live == {old} and changes == []
    with pytest.raises(CctError, match="has no DB mapping"):
        rename.rename_session(
            cfg, FakeWorld(cfg, live=["manual"]), "manual", "manual-new", send_tui=False
        )
    # A second destination can commit, and a failed tmux step can be resumed.
    new = iso.name("free")
    with pytest.raises(CctError, match="mapping committed"):
        rename.rename_session(cfg, world, old, new, send_tui=False)
    assert mapping.load(cfg, new)["cct_uuid"] == m["cct_uuid"]
    assert world.live == {old}
    world.tmux.display = lambda *a: "$2:%3:43"
    with pytest.raises(CctError, match="cannot verify the original pane"):
        rename.rename_session(cfg, world, old, new, send_tui=False)
    assert world.live == {old}
    world.tmux.display = lambda *a: "$1:%2:42"

    def move(a, b):
        world.live.remove(a)
        world.live.add(b)
        return True

    world.tmux.rename_session = move
    assert rename.rename_session(cfg, world, old, new, send_tui=False) == 0
    assert world.live == {new} and changes == [(new, "CCT_SEND_ORIGIN", new)]
    assert rename.rename_session(cfg, world, old, new, send_tui=False) == 0


def test_dbm_10_atomic_group_cwd_refuses_partial_apply(iso):
    cfg = _primary(iso)
    db.init(cfg)
    members = {
        n: mapping.upsert(cfg, n, cwd="/old", uuid="engine-" + n) for n in ("first", "second")
    }
    op = dbmappings.repoint_op(cfg, members, "/old", "/target")
    mapping.set_fields(cfg, "second", cwd="/changed")
    with pytest.raises(CctError, match=r"second.*changed cwd"):
        dbmappings.send(cfg, op)
    assert mapping.load(cfg, "first")["cwd"] == "/old"
    assert mapping.load(cfg, "second")["cwd"] == "/changed"
    with pytest.raises(CctError, match=r"second.*changed cwd"):
        dbmappings.send(cfg, op)
    assert _q(cfg, "SELECT COUNT(*) FROM ops WHERE op = 'repoint-group'") == [(1,)]


def _relocate_fixture(iso, cfg, monkeypatch):
    old, new = layout(iso)
    names = ("live1", "live2", "dormant")
    files = {}
    for n in names:
        uid, jf = iso.seed_transcript(old)
        os.utime(jf, (0, 0))
        mapping.upsert(cfg, n, cwd=old, uuid=uid, engine="claude")
        files[n] = Path(jf)
    world = FakeWorld(cfg, live=names[:2])
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *_: "")

    def kill(w, n):
        w.live.remove(n)
        return True

    monkeypatch.setattr(relocate, "_kill_and_wait", kill)
    launched = []

    def prepare(cfg, w, res, sa, *, committed=None):
        def launch():
            assert committed is not None
            assert committed["cwd"] == new
            launched.append((res.name, committed["uuid"]))
            w.live.add(res.name)

        return launch

    monkeypatch.setattr(lifecycle, "prepare_session", prepare)
    return old, new, world, files, launched


@pytest.mark.parametrize("lost_reply", [False, True])
def test_dbm_11_relocate_reuses_atomic_intent_and_original_live_set(iso, monkeypatch, lost_reply):
    cfg = _primary(iso)
    db.init(cfg)
    old, new, world, files, launched = _relocate_fixture(iso, cfg, monkeypatch)
    send = dbmappings.send
    op_ids = []

    def first(config, op):
        op_ids.append(op["op_id"])
        if lost_reply:
            send(config, op)
        raise failed("primary answer unavailable")

    monkeypatch.setattr(dbmappings, "send", first)
    with pytest.raises(CctError, match="primary answer unavailable"):
        relocate.relocate(cfg, world, old, new, restart_live=True)
    assert not world.live
    assert all(not f.exists() for f in files.values())
    assert all(
        Path(iso.projects_dir, transcripts.encode(new), f.name).is_file() for f in files.values()
    )
    assert mapping.load(cfg, "live1")["cwd"] == (new if lost_reply else old)
    pending = Path(cfg.cct_dir, "relocate-pending.json")
    assert read_json(str(pending))["phase"] == "committing"
    assert relocate.relocate(cfg, world, old, new, dry_run=True) == 0

    def retry(config, op):
        op_ids.append(op["op_id"])
        return send(config, op)

    monkeypatch.setattr(dbmappings, "send", retry)
    monkeypatch.setattr(relocate, "_verify", lambda *_: None)
    assert relocate.relocate(cfg, world, old, new, restart_live=True) == 0
    assert op_ids[0] == op_ids[1]
    assert _q(cfg, "SELECT COUNT(*) FROM ops WHERE op = 'repoint-group'") == [(1,)]
    assert all(mapping.load(cfg, n)["cwd"] == new for n in files)
    assert launched == [(n, files[n].stem) for n in ("live1", "live2")]
    assert not pending.exists()


def test_dbm_12_relocate_retries_after_move_and_verify_failures(iso, monkeypatch):
    cfg = _primary(iso)
    db.init(cfg)
    old, new, world, files, launched = _relocate_fixture(iso, cfg, monkeypatch)
    dst = Path(iso.projects_dir, transcripts.encode(new))
    dst.mkdir()
    move = relocate._move

    def interrupted(config, src, dst, stopped, recent_seconds):
        for p in files.values():
            os.rename(p, Path(dst, p.name))
        raise OSError("stopped during directory merge")

    monkeypatch.setattr(relocate, "_move", interrupted)
    with pytest.raises(OSError, match="directory merge"):
        relocate.relocate(cfg, world, old, new, restart_live=True)
    assert not launched and not world.live
    monkeypatch.setattr(relocate, "_move", move)

    def unready(c, w, name, m):
        if name == "live1":
            raise failed("still starting")

    monkeypatch.setattr(relocate, "_verify", unready)
    assert relocate.relocate(cfg, world, old, new, restart_live=True) == 3
    assert world.live == {"live1", "live2"}
    assert len(launched) == 2
    monkeypatch.setattr(relocate, "_verify", lambda *_: None)
    assert relocate.relocate(cfg, world, old, new, restart_live=True) == 0
    assert len(launched) == 2


def _write_pair(cfg, rec, *, legacy=None, archived=False):
    root = mapping.archive_config(cfg) if archived else cfg
    write_json_atomic(ids.record_path(root, rec["cct_uuid"]), rec)
    write_json_atomic(
        mapping.path(root, rec["name"]), ids.to_legacy(rec) if legacy is None else legacy
    )


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("bad-body", "identity v2"),
        ("bad-stem", "filename or archive directory"),
        ("missing-mirror", "missing or unreadable"),
        ("wrong-pointer", "legacy cct_uuid disagrees"),
        ("bad-rider", "effort must be a string"),
        ("duplicate-id", "duplicate cct_uuid"),
        ("orphan", "no v2 pair"),
    ],
)
def test_dbm_13_import_refuses_broken_pairs_without_writes(iso, damage, message):
    cfg = _primary(iso)
    db.init(cfg)
    rec = _record("alpha", "cid")
    _write_pair(cfg, rec)
    rp = Path(ids.record_path(cfg, "cid"))
    lp = Path(mapping.path(cfg, "alpha"))
    if damage == "bad-body":
        rp.write_text("{")
    elif damage == "bad-stem":
        rp.rename(rp.with_name("wrong.json"))
    elif damage == "missing-mirror":
        lp.unlink()
    elif damage == "wrong-pointer":
        write_json_atomic(str(lp), {"cct_uuid": "other"})
    elif damage == "bad-rider":
        write_json_atomic(str(lp), {**ids.to_legacy(rec), "effort": 1})
    elif damage == "duplicate-id":
        _write_pair(cfg, {**rec, "archive": {"state": "archived"}}, archived=True)
    else:
        write_json_atomic(mapping.path(cfg, "unpaired"), {})
    with pytest.raises(CctError, match=message):
        dbcli.cmd_db(cfg, ["import-mappings", "--apply"])
    assert _q(cfg, "SELECT COUNT(*) FROM mappings") == [(0,)]
    assert not Path(dbq.path(cfg, "mappings")).exists()


def test_dbm_14_staged_host_dry_run_and_forward_refusal(iso):
    cfg = _primary(iso)
    staged = str(Path(iso.state_dir, "staged-mappings"))
    source = replace(cfg, map_dir=staged)
    _write_pair(source, _record("name", "one"))
    with pytest.raises(CctError, match="staged directory"):
        dbcli.cmd_db(cfg, ["import-mappings", "--host", "other"])
    with pytest.raises(CctError, match="filename"):
        dbcli.cmd_db(cfg, ["import-mappings", staged, "--host", "../other"])
    with pytest.raises(CctError, match="no mapping directory"):
        dbcli.cmd_db(cfg, ["import-mappings", str(Path(staged, "missing"))])
    assert dbcli.cmd_db(cfg, ["import-mappings", staged, "--host", "other"]) == 0
    assert not Path(db.primary_path(cfg)).exists()
    with pytest.raises(CctError, match="no local DB"):
        mapping.load(cfg, "name")
    db.init(cfg)
    assert dbcli.cmd_db(cfg, ["import-mappings", staged, "--host", "other", "--apply"]) == 0
    assert _q(cfg, "SELECT host,name FROM mappings") == [("other", "name")]
    assert not Path(mapping.path(cfg, "name")).exists()
    _write_pair(source, _record("name", "two"))
    Path(ids.record_path(source, "one")).unlink()
    with pytest.raises(CctError, match=r"other/one.*other/two"):
        dbcli.cmd_db(cfg, ["import-mappings", staged, "--host", "other"])
    empty = Path(staged, "empty")
    empty.mkdir()
    assert dbcli.cmd_db(cfg, ["import-mappings", str(empty), "--apply"]) == 0
    with sqlite3.connect(db.primary_path(cfg)) as con:
        con.execute("PRAGMA user_version=7")
    with pytest.raises(CctError, match="needs schema 8"):
        mapping.load(cfg, "name")
    with sqlite3.connect(db.primary_path(cfg)) as con:
        con.execute("PRAGMA user_version=99")
    with pytest.raises(CctError, match="schema 99"):
        dbcli.cmd_db(cfg, ["import-mappings", staged, "--host", "other"])


def test_dbm_15_stale_receipt_and_branch_lineage(iso):
    cfg = _primary(iso)
    db.init(cfg)
    parent = _spawn(cfg, "parent")
    branch = _spawn(cfg, "branch", is_branch=True, parent="parent", forked_from="a", fork_rows=2)
    assert branch["parent_cct_uuid"] == parent["cct_uuid"]
    assert branch["parent"] == "parent"
    assert mapping.rename_mapping(cfg, "parent", "renamed")["cct_uuid"] == parent["cct_uuid"]
    assert mapping.load(cfg, "branch")["parent"] == "renamed"
    branch = _spawn(cfg, "branch", is_branch=False)
    assert "parent_cct_uuid" not in branch and "forked_from" not in branch
    claim = {"name": "branch", "cct_uuid": branch["cct_uuid"]}
    op = _op(cfg, "fields", **claim, fields={"fleet": "first"})
    assert _put(cfg, op)["outcome"] == db.APPLIED
    mapping.set_fields(cfg, "branch", fleet="latest")
    assert _put(cfg, op)["outcome"] == db.FOUND
    assert read_json(mapping.path(cfg, "branch"))["fleet"] == "latest"
    assert "differs" in _put(cfg, _import(cfg, _record("branch", branch["cct_uuid"])))["detail"]
    missing = _op(cfg, "fields", name="branch", cct_uuid="missing", fields={"fleet": "x"})
    assert "no longer" in _put(cfg, missing)["detail"]


def test_dbm_16_primary_unavailable_closes_without_local_write(iso, monkeypatch):
    primary = _primary(iso)
    cfg = _replica(iso)
    db.init(primary)
    _install(cfg, primary)
    sent = []

    def dead(config, host, argv, **kw):
        sent.append(kw["input"])
        return SimpleNamespace(
            returncode=255, stdout=b"", stderr=b"ssh: connect to host p port 22: No route to host"
        )

    monkeypatch.setattr(remote, "run_io", dead)
    with pytest.raises(CctError, match=r"primary receipt .* unconfirmed"):
        _spawn(cfg, "new")
    assert len(sent) == 2 and sent[0] == sent[1]
    assert mapping.load(cfg, "new") is None
    assert not Path(mapping.path(cfg, "new")).exists()
    assert dbq.pending(cfg, "mappings") == []


@pytest.mark.parametrize("verb", ["restart", "relaunch"])
def test_dbm_17_restart_confirms_mapping_before_stopping(iso, monkeypatch, verb):
    cfg = _primary(iso, CCT_PTY="off")
    db.init(cfg)
    name = iso.name("keep")
    work = Path(iso.agent_root, "work")
    work.mkdir()
    uid, _ = iso.seed_transcript(str(work))
    mapping.upsert(cfg, name, cwd=str(work), engine="claude", uuid=uid, pty=False)
    world = FakeWorld(cfg, live=[name])
    monkeypatch.setattr(lifecycle, "self_session_id", lambda *a: ("other", "verified"))
    monkeypatch.setattr(lifecycle, "_refuse_unready_conversion", lambda *a: None)
    stopped = []
    monkeypatch.setattr(lifecycle, "_kill_and_wait", lambda w, n, **k: stopped.append(n) or False)
    monkeypatch.setattr(lifecycle, "_launch_pane", lambda *a: pytest.fail("old writer still alive"))
    call = getattr(lifecycle, verb)
    with monkeypatch.context() as patch:
        patch.setattr(dbmappings, "send", lambda *a: (_ for _ in ()).throw(failed("unavailable")))
        with pytest.raises(CctError, match="unavailable"):
            call(cfg, world, name)
    assert stopped == []
    with pytest.raises(CctError, match="mapping committed"):
        call(cfg, world, name)
    assert stopped == [name]


@pytest.mark.parametrize("is_self", [False, True])
def test_dbm_18_switch_commits_before_account_and_pane_changes(iso, monkeypatch, is_self):
    cfg = _primary(iso, CCT_PTY="off")
    db.init(cfg)
    name = iso.name("switch")
    work = Path(iso.agent_root, "work")
    work.mkdir()
    uid, _ = iso.seed_transcript(str(work))
    mapping.upsert(cfg, name, cwd=str(work), engine="claude", uuid=uid, account="from", pty=False)
    world = FakeWorld(cfg, live=[name])
    monkeypatch.setattr(lifecycle, "self_session_id", lambda *a: (name if is_self else "", "ok"))
    world.tmux.has_session = world.has_live
    events = []
    world.tmux.display = lambda *a: "claude"  # its start command: no sandbox, no scope
    world.tmux.set_session_env = lambda *a: events.append("token")
    world.tmux.set_option = lambda *a: events.append("pill")
    monkeypatch.setattr(lifecycle, "_wait_ready_marker", lambda *a: events.append("wait"))

    def respawn(*a, **kw):
        assert mapping.load(cfg, name)["account"] == ""
        events.append("pane")

    world.tmux.respawn_pane = respawn

    def offline(*a):
        raise failed("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(dbmappings, "send", offline)
        with pytest.raises(CctError, match="unavailable"):
            lifecycle.switch(cfg, world, name, "default")
    assert events == []
    assert mapping.load(cfg, name)["account"] == "from"

    def pane_failure(*a, **kw):
        raise failed("pane error")

    world.tmux.respawn_pane = pane_failure
    with pytest.raises(CctError, match="mapping committed"):
        lifecycle.switch(cfg, world, name, "default")
    assert mapping.load(cfg, name)["account"] == ""
    events.clear()
    world.tmux.respawn_pane = respawn
    assert lifecycle.switch(cfg, world, name, "default") == 0
    assert events == (["token", "pill", "pane"] if is_self else ["token", "pane", "pill", "wait"])


def test_dbm_19_projection_recovers_before_append_and_preserves_reclaimed_name(iso, monkeypatch):
    cfg = _primary(iso)
    db.init(cfg)
    m = _spawn(cfg, "old")
    lp = Path(mapping.path(cfg, "old"))
    rp = Path(ids.record_path(cfg, m["cct_uuid"]))
    rp.write_text("{")
    assert not dbmappingmirror.export(cfg)
    assert dbmappingmirror.export(cfg, force=True)
    assert [p.read_text() for p in rp.parent.glob(rp.name + ".corrupt-*")] == ["{"]
    with monkeypatch.context() as patch:

        def interrupted(*a, **kw):
            raise OSError("interrupted before append")

        patch.setattr(journal, "append_event", interrupted)
        assert mapping.rename_mapping(cfg, "old", "new")["cct_uuid"] == m["cct_uuid"]
    replacement = {"tmux_name": "old", "cct_uuid": "reclaimed"}
    write_json_atomic(str(lp), replacement)
    assert dbmappingmirror.export(cfg)
    assert read_json(str(lp)) == replacement
    assert sum(ev.get("op") == "rename" for ev in journal.read_events(cfg)) == 1
    write_json_atomic(mapping.path(cfg, "new"), replacement)
    assert not dbmappingmirror.export(cfg, force=True)


def test_dbm_19b_a_forced_export_keeps_an_unreadable_retired_mirror(iso, monkeypatch, capsys):
    cfg = _primary(iso)
    db.init(cfg)
    _spawn(cfg, "old")
    old = Path(mapping.path(cfg, "old"))
    with monkeypatch.context() as patch:

        def interrupted(*a, **kw):
            raise OSError("interrupted before append")

        patch.setattr(journal, "append_event", interrupted)
        mapping.rename_mapping(cfg, "old", "new")
    old.write_text("{torn")
    assert not dbmappingmirror.export(cfg)
    assert old.read_text() == "{torn"
    assert dbmappingmirror.export(cfg, force=True)
    assert not old.exists()
    assert [p.read_text() for p in old.parent.glob("old.json.corrupt-*")] == ["{torn"]
    assert "unreadable old mirror moved to" in capsys.readouterr().err


def test_dbm_20_relocate_saves_progress_before_commit_and_refuses_changed_group(iso, monkeypatch):
    cfg = _primary(iso)
    db.init(cfg)
    old, new, world, files, launched = _relocate_fixture(iso, cfg, monkeypatch)
    save = relocate.write_json_atomic
    pending = Path(cfg.cct_dir, "relocate-pending.json")

    def stop_before_save(path, doc):
        if doc["phase"] == "committing":
            raise OSError("interrupted after move")
        save(path, doc)

    with monkeypatch.context() as patch:
        patch.setattr(relocate, "write_json_atomic", stop_before_save)
        with pytest.raises(OSError, match="after move"):
            relocate.relocate(cfg, world, old, new, restart_live=True)
    assert read_json(str(pending))["phase"] == "moving"
    assert not world.live
    assert all(not f.parent.exists() for f in files.values())
    other = Path(new, "other")
    other.mkdir()
    with pytest.raises(CctError, match="recover pending"):
        relocate.relocate(cfg, world, old, str(other))
    world.live.add("dormant")
    with pytest.raises(CctError, match="dormant member"):
        relocate.relocate(cfg, world, old, new)
    world.live.clear()
    send = dbmappings.send

    def race(config, op):
        if op["op"] == "repoint-group":
            mapping.set_fields(cfg, "dormant", cwd="/changed")
        return send(config, op)

    with monkeypatch.context() as patch:
        patch.setattr(dbmappings, "send", race)
        with pytest.raises(CctError, match="recovery state kept"):
            relocate.relocate(cfg, world, old, new)
    assert mapping.load(cfg, "live1")["cwd"] == old
    assert mapping.load(cfg, "dormant")["cwd"] == "/changed"
    assert not launched
    assert read_json(str(pending))["phase"] == "committing"
    with pytest.raises(CctError, match="changed identity, conversation or cwd"):
        relocate.relocate(cfg, world, old, new)
    mapping.set_fields(cfg, "dormant", cwd=old)
    world.live.add("live1")
    with pytest.raises(CctError, match="started before the cwd commit"):
        relocate.relocate(cfg, world, old, new)
    world.live.clear()
    monkeypatch.setattr(relocate, "_verify", lambda *_: None)
    assert relocate.relocate(cfg, world, old, new, restart_live=True) == 0
    assert len(launched) == 2


def test_dbm_20b_a_member_that_moved_on_does_not_block_every_later_relocate(iso, monkeypatch):
    """B6: after a failed verify a changed member kept relocate-pending.json for good."""
    cfg = _primary(iso)
    db.init(cfg)
    old, new, world, _files, launched = _relocate_fixture(iso, cfg, monkeypatch)

    def unready(c, w, name, m):
        if name == "live1":
            raise failed("still starting")

    monkeypatch.setattr(relocate, "_verify", unready)
    assert relocate.relocate(cfg, world, old, new, restart_live=True) == 3
    pending = Path(cfg.cct_dir, "relocate-pending.json")
    assert read_json(str(pending))["phase"] == "resuming"
    mapping.set_fields(cfg, "live1", uuid="33333333-3333-4333-8333-333333333333")  # rolled back
    out = io.StringIO()
    assert relocate.relocate(cfg, world, old, new, restart_live=True, out=out) == 0
    assert "SKIP live1: changed since it was relocated" in out.getvalue()
    assert not pending.exists() and len(launched) == 2


def test_dbm_21_relocate_checks_pending_file_and_missing_evidence(iso, monkeypatch):
    cfg = _primary(iso)
    db.init(cfg)
    old, new, world, files, _ = _relocate_fixture(iso, cfg, monkeypatch)
    pending = Path(cfg.cct_dir, "relocate-pending.json")
    pending.write_text("{")
    with pytest.raises(CctError, match="cannot read recovery state"):
        relocate.relocate(cfg, world, old, new)
    with monkeypatch.context() as patch:
        patch.setattr(relocate, "_pending", lambda *_: None)
        assert (
            relocate._recover_db_move(cfg, world, old, new, dry_run=False, out=io.StringIO())
            is None
        )
    pending.unlink()
    with monkeypatch.context() as patch:

        def stop(*a, **kw):
            return False

        patch.setattr(relocate, "_kill_and_wait", stop)
        with pytest.raises(CctError, match="still has a live writer"):
            relocate.relocate(cfg, world, old, new, restart_live=True)
    group = relocate._groups(cfg, world, old, new)[0]
    with pytest.raises(CctError, match="interrupted group"):
        relocate._begin_db_move(cfg, world, group, io.StringIO(), 120)
    for f in files.values():
        f.unlink()
    with pytest.raises(CctError, match="no mapped uuid"):
        relocate.relocate(cfg, world, old, new)


def test_dbm_22_export_follows_a_confirmed_rewind_and_flags_missing_rows(iso, monkeypatch):
    primary = _primary(iso)
    cfg = _replica(iso)
    db.init(primary)
    empty = db.snapshot_bytes(primary)
    empty_header = db.snapshot_header(primary, empty)
    _put(primary, _import(primary, _record("name", "one"), owner=cfg.host_label))
    _install(cfg, primary)
    older = Path(db.replica_path(cfg)).read_bytes()
    header = db.snapshot_header(primary, older)

    def hop(config, host, argv, **kw):
        stdout = db.apply_lines(primary, kw["input"].decode(), atomic=False, snapshot=False)
        return SimpleNamespace(returncode=0, stdout=stdout.encode(), stderr=b"")

    monkeypatch.setattr(remote, "run_io", hop)
    mapping.set_fields(cfg, "name", fleet="latest")
    assert mapping.uuid_owner(cfg, "absent") is None
    _install(cfg, primary)
    assert dbmappingmirror.receipts(cfg) == {}
    db.install_replica(cfg, older, header, accept_rewind=True, out=io.StringIO())
    assert read_json(mapping.path(cfg, "name"))["fleet"] == ""
    out = io.StringIO()
    db.install_replica(cfg, empty, empty_header, accept_rewind=True, out=out)
    assert mapping.load(cfg, "name") is None
    assert Path(mapping.path(cfg, "name")).is_file()
    assert "mirrored identities are absent" in out.getvalue()
    assert not dbmappingmirror.export(cfg, out=out)


def test_dbm_23_through_hop_refusal_and_cwd_race(iso, monkeypatch):
    primary = _primary(iso)
    cfg = _replica(iso)
    db.init(primary)
    _install(cfg, primary)
    attempts = []

    def refused(config, host, argv, **kw):
        attempts.append(argv)
        return SimpleNamespace(
            returncode=1, stdout=b"", stderr=b"cct db apply: store mappings is off"
        )

    monkeypatch.setattr(remote, "run_io", refused)
    with pytest.raises(CctError, match="store mappings is off"):
        _spawn(cfg, "new")
    assert len(attempts) == 1
    c = cwdmig.Change("mapping", "one", "", "/old", "/new", "class")
    mapping.upsert(primary, "one", cwd="/old")
    repoint = dbmappings.repoint

    def race(config, name, old, new):
        mapping.set_fields(config, name, cwd="/newer")
        return repoint(config, name, old, new)

    monkeypatch.setattr(dbmappings, "repoint", race)
    assert cwdmig._apply_mappings(primary, [c]) == (0, 1)
    monkeypatch.setattr(dbmappings, "repoint", repoint)
    assert cwdmig._apply_mappings(primary, [c._replace(old="/newer")]) == (1, 0)


def test_dbm_24_switch_prechecks_live_pane_and_resumes_without_token(iso, monkeypatch):
    cfg = _primary(iso)
    db.init(cfg)
    _spawn(cfg, "one")
    world = FakeWorld(cfg)
    world.tmux.has_session = world.has_live
    eng = SimpleNamespace(token_env="")
    args = (cfg, world, "one", "default", "", "", False, eng, {}, "cmd", cfg.agent_root)
    with pytest.raises(CctError, match="vanished"):
        lifecycle._switch_db_mapping(*args, is_self=False)
    world.live.add("one")
    world.tmux.respawn_pane = lambda *a, **kw: None
    world.tmux.set_option = lambda *a, **kw: None
    monkeypatch.setattr(lifecycle, "_wait_ready_marker", lambda *a: None)
    lifecycle._switch_db_mapping(*args, is_self=False)
    monkeypatch.setattr(lifecycle, "_kill_and_wait", lambda *a, **k: True)
    lifecycle._stop_after_mapping(world, "one")


def test_dbm_25_status_keeps_local_identity_without_mapping_replica(iso, monkeypatch):
    from cct import status

    cfg = Config.from_env(
        _on_env(iso, CCT_HOST="replica", CCT_DB_STORES="orgs,mappings,agent_status")
    )
    off = replace(cfg, db_stores=frozenset({"orgs"}))
    rec = _spawn(off, "agent", uuid="engine")
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)
    world = FakeWorld(cfg)
    assert status.agent_status(cfg, world, "working", name="agent", out=io.StringIO()) == 0
    assert status.set_task(cfg, world, "keep going", name="agent", out=io.StringIO()) == 0
    body = status.record(cfg, "agent", "engine")
    assert body["task"] == "keep going" and body["state"] == "working"
    assert {item["line"]["args"]["ident"] for item in dbq.pending(cfg, "agent_status")} == {
        rec["cct_uuid"]
    }

    primary = _primary(iso)
    db.init(primary)
    _put(primary, _import(primary, _record("agent", rec["cct_uuid"]), owner=cfg.host_label))
    _install(cfg, primary)
    assert mapping.load_for_status(cfg, "agent")["uuid"] == "engine-" + rec["cct_uuid"]


def test_dbm_26_relocate_launches_the_committed_mapping_without_a_second_write(iso, monkeypatch):
    cfg = _primary(iso, CCT_PTY="off")
    _on_the_default_server(monkeypatch, cfg)
    db.init(cfg)
    old, new = layout(iso)
    uid, jf = iso.seed_transcript(old)
    os.utime(jf, (0, 0))
    mapping.upsert(cfg, "agent", cwd=old, uuid=uid, engine="claude", pty=False)
    world = FakeWorld(cfg, live=["agent"])
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")

    def stop(w, name):
        w.live.remove(name)
        return True

    def launch(config, w, name, cwd, *a, **kw):
        assert cwd == new and not Path(jf).exists()
        assert mapping.load(config, name)["uuid"] == uid
        w.live.add(name)

    monkeypatch.setattr(relocate, "_kill_and_wait", stop)
    monkeypatch.setattr(relocate, "_verify", lambda *a: None)
    monkeypatch.setattr(lifecycle, "_launch_pane", launch)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)
    assert relocate.relocate(cfg, world, old, new, restart_live=True) == 0
    assert world.live == {"agent"}
    assert _q(cfg, "SELECT op FROM ops WHERE store='mappings' ORDER BY seq") == [
        ("spawn",),
        ("repoint-group",),
    ]


def test_dbm_27_rename_recovers_a_moved_pane_and_refuses_a_vanished_one(iso, monkeypatch):
    cfg = _primary(iso)
    db.init(cfg)
    old, new = iso.name("before"), iso.name("after")
    _spawn(cfg, old)
    world = FakeWorld(cfg, live=[old])
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")
    world.tmux.display = lambda *a: ""
    with pytest.raises(CctError, match="vanished"):
        rename.rename_session(cfg, world, old, new, send_tui=False)
    assert mapping.load(cfg, old) is not None
    world.tmux.display = lambda *a: "$1:%2:42"

    def move(a, b):
        world.live.remove(a)
        world.live.add(b)
        return True

    def lost(*a):
        raise OSError("interrupted while setting origin")

    world.tmux.rename_session = move
    world.tmux.set_session_env = lost
    with pytest.raises(OSError, match="setting origin"):
        rename.rename_session(cfg, world, old, new, send_tui=False)
    assert world.live == {new}
    updated = []
    world.tmux.set_session_env = lambda *a: updated.append(a)
    assert rename.rename_session(cfg, world, old, new, send_tui=False) == 0
    assert updated == [(new, "CCT_SEND_ORIGIN", new)]


def test_a_made_up_store_beside_the_real_db_cannot_move_a_recorded_agent(iso, tmp_path):
    """CCT_DB_DIR opens the same road as CCT_MAP_DIR: the record keeps the server it has."""
    cfg = _primary(iso)
    db.init(cfg)
    before = mapping.upsert(cfg, "agent", cwd="/work")["tmux_socket"]
    mine = _primary(
        iso,
        CCT_TMUX_SOCKET=iso.socket + "-mine",
        CCT_DIR=str(tmp_path / "s"),
        CCT_MAP_DIR=cfg.map_dir,
        CCT_DB_DIR=cfg.db_dir,
        CCT_DB_QUEUE_DIR=cfg.db_queue_dir,
    )
    mapping.upsert(mine, "agent", cwd="/work")
    assert before == tmuxctl.named_socket(cfg) != tmuxctl.named_socket(mine)
    assert mapping.load(cfg, "agent")["tmux_socket"] == before


def _moved_server(iso, monkeypatch):
    """A recorded agent, and this same store seen from another tmux server that may take it over.

    With a primary only the account's own ~/.cct may move an agent; a test store stands in for it.
    """
    monkeypatch.setattr(tmuxctl, "store_vouches", lambda _cfg: True)
    cfg = _primary(iso)
    db.init(cfg)
    old = mapping.upsert(cfg, "agent", cwd="/work", model="m1")
    there = _primary(iso, CCT_TMUX_SOCKET=iso.socket + "-new")
    assert old["tmux_socket"] == tmuxctl.named_socket(cfg) != tmuxctl.named_socket(there)
    return there, old


def test_a_respawn_stores_its_server_in_the_same_write(iso, monkeypatch):
    """With a second write, its failure left the OLD server as the proof of who the agent is."""
    there, _old = _moved_server(iso, monkeypatch)
    real, calls = dbq.write_through, []

    def record(cfg, ops, **kw):
        calls.append([op["op"] for op in ops])
        return real(cfg, ops, **kw)

    monkeypatch.setattr(dbq, "write_through", record)
    mapping.upsert(there, "agent", cwd="/work", model="m2")
    assert calls == [["spawn", "fields"]]
    m = mapping.load(there, "agent")
    assert (m["model"], m["tmux_socket"]) == ("m2", tmuxctl.named_socket(there))


def test_a_replica_behind_the_primary_has_the_server_written_again(iso, monkeypatch):
    """The replica named this server, the primary's row did not: the spawn corrects the row."""
    there, _old = _moved_server(iso, monkeypatch)
    mapping.upsert(there, "agent", cwd="/work", model="m2")
    sock, real, writes = tmuxctl.named_socket(there), dbmappings.upsert, []
    monkeypatch.setattr(
        dbmappings, "upsert", lambda *a, **kw: dict(real(*a, **kw), tmux_socket="/gone/sock")
    )
    monkeypatch.setattr(
        dbmappings, "set_fields", lambda c, n, fields, op: writes.append(fields) or fields
    )
    assert mapping.upsert(there, "agent", cwd="/work", model="m3") == {"tmux_socket": sock}
    assert writes == [{"tmux_socket": sock}]


def test_a_refused_server_write_takes_the_whole_spawn_back(iso, monkeypatch):
    there, old = _moved_server(iso, monkeypatch)
    verbs = []

    def refuse(prev, verb, args, op):
        verbs.append(verb)
        raise db.RefusedError("no field write today")

    with monkeypatch.context() as mp:
        mp.setattr(dbmappings, "_edit", refuse)
        with pytest.raises(dbmappings.MappingRefusedError, match="no field write today"):
            mapping.upsert(there, "agent", cwd="/work", model="m2")
        with pytest.raises(dbmappings.MappingRefusedError):  # a new agent: no record at all
            mapping.upsert(there, "fresh", cwd="/work")
    assert verbs == ["fields", "fields"]  # the spawn itself was accepted both times
    assert mapping.load(there, "agent") == old and mapping.load(there, "fresh") is None
    mapping.upsert(there, "agent", cwd="/work", model="m2")  # nothing stands in a retry's way
    assert mapping.load(there, "agent")["tmux_socket"] == tmuxctl.named_socket(there)


def test_dbm_fleet_roles_and_the_card_address_count_every_host(iso):
    cfg = _primary(iso)
    db.init(cfg)
    here = _record("here-one", "c-here", fleet="f", role="")
    far = _record("far-boss", "c-far", fleet="f", role="master")
    lab = _record("far-lab", "c-lab", fleet="lab", role="master")
    mine = _record("here-lab", "c-mine", fleet="lab", role="")
    for op in (_import(cfg, here, mine), _import(cfg, far, lab, owner="elsewhere")):
        assert _put(cfg, op, writer=op["args"]["owner"])["outcome"] == db.APPLIED
    assert dbmappings.fleet_roles(cfg, "f") == {
        ("here-one", "primary"): "",
        ("far-boss", "elsewhere"): "master",
    }
    # the one stored manager is on another host: the pair is the manager's, not the writer's
    assert fleetreport._address(cfg, {}, "f", "here-one", True) == ("far-boss", "elsewhere")
    stamps = fleetreport._stamps(cfg, {}, "f", "here-one", True)
    assert stamps[2]["updated_by"] == "here-one"
    assert stamps[2]["asker"] == f"{cfg.host_label}:here-one"  # what a dash elsewhere knows


def test_dbm_fleet_roles_without_a_local_db_gives_this_hosts_receipts_only(iso, monkeypatch):
    cfg = _primary(iso)
    monkeypatch.setattr(dbmappings, "_records", lambda _cfg: [])
    monkeypatch.setattr(db, "open_local", lambda _cfg: None)
    assert dbmappings.fleet_roles(cfg, "f") == {}


def test_dbm_the_card_pair_stays_when_a_hosts_label_is_not_its_node_name(iso, monkeypatch):
    cfg = _primary(iso)  # label "primary", whatever this machine is called
    db.init(cfg)
    mine = _record("here-one", "c-here", fleet="f", role="")
    far = _record("far-one", "c-far", fleet="f", role="")
    for op in (_import(cfg, mine), _import(cfg, far, owner="farlabel")):
        assert _put(cfg, op, writer=op["args"]["owner"])["outcome"] == db.APPLIED
    assert cfg.host_label != platform.node()
    card = {"manager": "far-one", "host": "far-node-name"}  # as far-one itself wrote it
    assert fleetreport._address(cfg, card, "f", "here-one", True) == ("far-one", "far-node-name")
    rows = dbmappings.fleet_roles(cfg, "f")
    boss = {**rows, ("far-one", "farlabel"): "master"}  # then `cct role` makes it the one manager
    monkeypatch.setattr(dbmappings, "fleet_roles", lambda _cfg, _fleet: boss)
    monkeypatch.setattr(dbmappings, "enabled", lambda _cfg: True)
    assert fleetreport._address(cfg, card, "f", "here-one", True) == ("far-one", "far-node-name")
    mine_card = {"manager": "here-one", "host": cfg.host_label}  # written from outside
    pair = fleetreport._address(cfg, {**mine_card, "manager": "gone"}, "f", "here-one", True)
    assert pair == ("far-one", "farlabel")  # a new holder gets its row's label
