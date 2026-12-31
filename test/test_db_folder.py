"""DBF — schema v2 folder preservation and explicit import data-loss acknowledgement."""

import copy
import json
import os
import sqlite3
from pathlib import Path

import pytest
from test_db import _fake_ssh, _lcfg, _on_env, _op, _pcfg, _primary_env, _q, _seed

from cct import db, orgs
from cct.errors import CctError

FIX = Path(__file__).parent / "fixtures" / "db"


def _v1(iso):
    cfg = _pcfg(iso)
    os.makedirs(cfg.db_dir, exist_ok=True)
    con = db._connect_rw(db.primary_path(cfg))
    try:
        con.execute("PRAGMA journal_mode = WAL")
        con.executescript((FIX / "schema-v1.sql").read_text())
        con.execute("BEGIN")
        con.execute(
            "INSERT INTO meta VALUES ('schema', '1'), ('created_at', '123'), "
            "('created_host', 'original')"
        )
        con.execute("INSERT INTO orgs VALUES ('CCT', 'cct', 'mission', 7)")
        con.execute("INSERT INTO org_fleets VALUES ('cct', 'CCT', 4)")
        con.execute("INSERT INTO org_agent_prefixes VALUES ('cct-', 'CCT', 2)")
        con.execute("INSERT INTO hidden VALUES ('fleet', 'retired*', 3)")
        con.executemany(
            "INSERT INTO ops(seq, op_id, store, op, args, writer, host, "
            "writer_t, applied_at, outcome, detail) "
            "VALUES (?, ?, 'orgs', 'add', '{}', 'tester', 'old-host', 1, 2, 'noop', 'kept')",
            [(seq, f"{seq:032x}") for seq in range(1, 110)],
        )
        con.execute("COMMIT")
    finally:
        con.close()
    return cfg


def _doc(path):
    return json.loads(Path(path).read_text())


def _file(iso, doc):
    path = Path(iso.state_dir) / "input.json"
    path.write_text(json.dumps(doc))
    return str(path)


def test_dbf_01_live_v1_primary_migration_preserves_seq_and_readers(iso):
    cfg = _v1(iso)
    original = _q(cfg, "SELECT * FROM ops ORDER BY seq")
    reader = db.open_read(cfg)
    try:
        reader.execute("BEGIN")
        before = db.orgs_doc(reader)
        assert "folder" not in before["orgs"][0]
        assert reader.execute("PRAGMA user_version").fetchone()[0] == 1
        path = db.primary_path(cfg)
        inode = os.stat(path).st_ino
        r = iso.run("db", "migrate", env=_primary_env(iso), check=0)
        assert f"schema {db.SCHEMA_VERSION}" in r.stderr and os.stat(path).st_ino == inode
        # WAL reader keeps its original snapshot while the migration commits.
        assert db.orgs_doc(reader) == before
        assert reader.execute("PRAGMA user_version").fetchone()[0] == 1
    finally:
        reader.close()
    assert _q(cfg, "PRAGMA user_version") == [(db.SCHEMA_VERSION,)]
    assert _q(cfg, "PRAGMA journal_mode") == [("wal",)]
    assert _q(cfg, "PRAGMA integrity_check") == [("ok",)]
    assert _q(cfg, "SELECT * FROM ops ORDER BY seq") == original
    assert _q(cfg, "SELECT seq FROM sqlite_sequence WHERE name='ops'") == [(109,)]
    assert _q(cfg, "SELECT org, org_key, mission, pos, folder FROM orgs") == [
        ("CCT", "cct", "mission", 7, None)
    ]
    assert _q(cfg, "SELECT fleet, org, pos FROM org_fleets") == [("cct", "CCT", 4)]
    assert _q(cfg, "SELECT * FROM org_agent_prefixes") == [("cct-", "CCT", 2)]
    assert _q(cfg, "SELECT * FROM hidden") == [("fleet", "retired*", 3)]
    assert dict(_q(cfg, "SELECT * FROM meta")) == {
        "schema": str(db.SCHEMA_VERSION),
        "created_at": "123",
        "created_host": "original",
    }
    iso.run("db", "migrate", env=_primary_env(iso), check=0)
    assert _q(cfg, "SELECT * FROM ops ORDER BY seq") == original
    assert os.stat(path).st_mode & 0o777 == 0o600


def test_dbf_02_migration_failure_rolls_back_ddl_and_version(iso):
    cfg = _v1(iso)
    con = db._connect_rw(db.primary_path(cfg))

    class FailAfterAlter:
        def execute(self, sql, *args):
            result = con.execute(sql, *args)
            if sql.startswith("ALTER TABLE"):
                raise sqlite3.OperationalError("injected after ALTER")
            return result

    try:
        with pytest.raises(sqlite3.OperationalError, match="injected after ALTER"):
            db._migrate(FailAfterAlter(), "new-host", 999)
        assert con.execute("PRAGMA user_version").fetchone()[0] == 1
        assert "folder" not in {r["name"] for r in con.execute("PRAGMA table_info(orgs)")}
        assert con.execute("SELECT COUNT(*) FROM ops").fetchone()[0] == 109
        assert con.execute("SELECT value FROM meta WHERE key='schema'").fetchone()[0] == "1"
    finally:
        con.close()
    db.init(cfg)
    assert _q(cfg, "PRAGMA user_version") == [(db.SCHEMA_VERSION,)]


def test_dbf_03_folder_fixture_round_trips_exactly_except_overlay_moves(iso):
    cfg = _pcfg(iso)
    db.init(cfg)
    env = _primary_env(iso)
    fixture = str(FIX / "orgs-with-folders.json")
    original = _doc(fixture)
    overlay = _file(iso, {"v": 1, "assign": {"orga": "Org-Beta"}})
    iso.run("org", "import", fixture, "--overlay", overlay, env=env, check=0)
    actual = json.loads(iso.run("org", "export", env=env, check=0).stdout)
    expected = copy.deepcopy(original)
    by_org = {row["org"]: row for row in expected["orgs"]}
    by_org["ORGA"]["fleets"].remove("orga")
    by_org["Org-Beta"]["fleets"].append("orga")
    assert actual == expected
    assert _doc(orgs.path(cfg)) == expected
    ops, _ = db.import_ops(cfg, original, overlay={"orga": "Org-Beta"}, writer="tester")
    assert not any(op["op"] == "set-folder" for op in ops)
    for org, folder in (("ORGA", "orga"), ("Org-Beta", "beta")):
        shown = iso.run("org", "show", org.lower(), env=env, check=0).stdout
        listed = iso.run("org", "ls", env=env, check=0).stdout
        assert f"folder: {folder}" in shown and f"folder: {folder}" in listed
        shown_json = json.loads(iso.run("org", "show", org, "--json", env=env, check=0).stdout)
        assert shown_json["folder"] == folder


def test_dbf_04_set_folder_reaches_primary_replica_mirror_and_is_idempotent(iso):
    cfg = _seed(iso, CCT=["cct"])
    ssh = _fake_ssh(iso)
    env = _on_env(iso, ssh)
    r = iso.run("org", "set-folder", "cct", "cct", env=env, check=0)
    assert "done" in r.stdout and _q(cfg, "SELECT folder FROM orgs") == [("cct",)]
    assert _doc(orgs.path(cfg))["orgs"][0]["folder"] == "cct"
    local, _ = orgs.registry_doc(_lcfg(iso, ssh))
    assert local["orgs"][0]["folder"] == "cct"
    assert _doc(orgs.path(_lcfg(iso, ssh)))["orgs"][0]["folder"] == "cct"
    r = iso.run("org", "set-folder", "CCT", "cct", env=env, check=0)
    assert "already so" in r.stdout
    iso.run("org", "set-folder", "CCT", "new-cct", env=env, check=0)
    assert _q(cfg, "SELECT folder FROM orgs") == [("new-cct",)]
    iso.run("org", "set-folder", "missing", "x", env=env, check=1)
    iso.run("org", "set-folder", "CCT", env=env, check=1)
    iso.run("org", "set-folder", "CCT", "x", check=1)  # OFF mode never mutates a file.


@pytest.mark.parametrize("folder", [None, 1, "", " padded", ".", "..", "a/b", "a\\b"])
def test_dbf_05_invalid_folders_refuse_without_mutating_rows(iso, folder):
    cfg = _seed(iso, CCT=[])
    result = db.apply(cfg, [_op(cfg, "set-folder", org="CCT", folder=folder)])
    assert result[0]["outcome"] == db.REFUSED
    assert _q(cfg, "SELECT folder FROM orgs") == [(None,)]
    doc = {"v": 1, "orgs": [{"org": "CCT", "fleets": [], "folder": folder}]}
    with pytest.raises(CctError, match="folder must"):
        db.import_ops(cfg, doc, writer="tester")


def test_dbf_06_unknown_keys_are_all_listed_and_real_import_requires_ack(iso):
    cfg = _seed(iso, CCT=[])
    doc = {
        "v": 1,
        "_what": "comment",
        "future": {"must": "not vanish silently"},
        "owner": "a",
        "orgs": [
            {
                "org": "CCT",
                "mission": "",
                "fleets": [],
                "folder": "cct",
                "budget": 1,
                "owner": "b",
                "_what": "comment",
            },
            {"org": "Gamma-Org", "fleets": [], "future": 2},
        ],
        "hidden": {"fleets": [], "agent_prefixes": [], "future": 3, "_what": "comment"},
    }
    path = _file(iso, doc)
    env = _primary_env(iso)
    seq = _q(cfg, "SELECT MAX(seq) FROM ops")
    before = Path(path).read_bytes()
    for flags, rc in ((["--dry-run"], 0), ([], 1), (["--allow-unknown-keys"], 0)):
        r = iso.run("org", "import", path, *flags, env=env, check=rc)
        for key in (
            "top-level key 'future'",
            "top-level key 'owner'",
            "org 'CCT': key 'budget'",
            "org 'CCT': key 'owner'",
            "org 'Gamma-Org': key 'future'",
            "hidden key 'future'",
        ):
            assert key in r.stderr
        assert "key '_what'" not in r.stderr and "key 'folder'" not in r.stderr
        if "--allow-unknown-keys" not in flags:
            assert _q(cfg, "SELECT MAX(seq) FROM ops") == seq
    assert Path(path).read_bytes() == before
    assert _q(cfg, "SELECT org, folder FROM orgs ORDER BY org") == [
        ("CCT", "cct"),
        ("Gamma-Org", None),
    ]
    r = iso.run("org", "import", path, env=env, check=1)
    assert "--allow-unknown-keys" in r.stderr  # Refuses even if every supported value is a noop.
    with pytest.raises(CctError, match="unsupported keys would be discarded") as exc:
        db.import_ops(cfg, doc, writer="tester")
    assert "top-level key 'future'" in str(exc.value) and "org 'CCT': key 'budget'" in str(
        exc.value
    )


def test_dbf_07_legacy_file_omission_keeps_existing_folder(iso):
    cfg = _seed(iso, CCT=[])
    db.apply(cfg, [_op(cfg, "set-folder", org="CCT", folder="cct")])
    doc = {"v": 1, "orgs": [{"org": "CCT", "mission": "CCT mission", "fleets": []}]}
    ops, _ = db.import_ops(cfg, doc, writer="tester")
    assert ops == []
    assert _q(cfg, "SELECT folder FROM orgs") == [("cct",)]
