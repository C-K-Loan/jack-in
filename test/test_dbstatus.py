"""DBS: queued status, offline local visibility, replica mirrors and reader routing."""

import io
import json
import os
import sqlite3
from pathlib import Path

import pytest
from conftest import REPO
from test_db import _fake_ssh, _on_env, _primary_env, _q

from cct import db, dbq, dbstatus, lifecycle, rename, status
from cct.config import Config
from cct.errors import CctError, failed
from cct.resolve import World


def _on(iso, monkeypatch):
    iso.env["CCT_DB_STORES"] = "orgs,fleet_reports,agent_status"
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)
    return Config.from_env({**_primary_env(iso), "CCT_MAP_DIR": iso.cfg.map_dir})


def _rec(name="agent", identifier="engine", **extra):
    return {
        "session_name": name,
        "identifier": identifier,
        "state": "working",
        "reason": "Q: Ship?",
        "updated_at": "2026-11-10T10:00:00Z",
    } | extra


def _op(cfg, rec=None, ident="stable", verb="set", **args):
    return db.make_op(
        cfg,
        "agent_status",
        verb,
        ({"ident": ident, **args} if args else {"ident": ident, "body": json.dumps(rec or _rec())}),
        writer="test",
    )


def _state(cfg, name, reason="new"):
    return status.agent_status(cfg, World(cfg), "working", reason, name=name, out=io.StringIO())


def test_dbs_01_primary_ownership_replay_checks_and_tombstone(iso, monkeypatch):
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    rec = _rec(extra={"opaque": [1, "x"]}, tasks=[{"task": "old", "extension": True}])
    op = _op(cfg, rec)
    assert db.apply(cfg, [op])[0]["outcome"] == db.APPLIED
    assert db.apply(cfg, [op])[0]["outcome"] == db.FOUND
    assert status.record(cfg, "agent", "engine") == rec
    assert dbstatus.records(cfg) == [rec]
    alien = _op(cfg) | {"host": "another-host"}
    assert db.apply(cfg, [alien])[0]["outcome"] == db.REFUSED
    assert _q(cfg, "SELECT writer_host FROM agent_status") == [(cfg.host_label,)]
    con = sqlite3.connect(db.primary_path(cfg))
    try:
        for key in ("identifier", "session_name", "state"):
            with pytest.raises(sqlite3.IntegrityError):
                con.execute(f"UPDATE agent_status SET {key} = 'forged'")  # noqa: S608 — fixed column list
    finally:
        con.close()
    # Existing session aliases move to a canonical key; a drop preserves the last body.
    assert db.apply(cfg, [_op(cfg, rec, ident="canonical")])[0]["outcome"] == db.APPLIED
    drop = _op(cfg, verb="drop", ident="canonical", identifier="engine", session_name="agent")
    assert db.apply(cfg, [drop])[0]["outcome"] == db.APPLIED
    assert _q(cfg, "SELECT deleted FROM agent_status") == [(1,)]
    assert status.record(cfg, "agent", "engine") == {}
    assert dbstatus.records(cfg) == []
    assert not (Path(cfg.status_dir) / "engine.json").exists()
    # Tombstones without a prior record are valid too.
    assert (
        db.apply(
            cfg, [_op(cfg, verb="drop", ident="absent", identifier="gone", session_name="gone")]
        )[0]["outcome"]
        == db.APPLIED
    )


@pytest.mark.parametrize(
    ("args", "host"),
    [
        ({"ident": "../escape", "body": "{}"}, "host"),
        ({"ident": "safe", "body": "{"}, "host"),
        ({"ident": "safe", "body": []}, "host"),
        ({"ident": "safe", "body": "{}", "extra": True}, "host"),
        ({"ident": "safe", "body": json.dumps(_rec())}, ""),
    ],
)
def test_dbs_02_primary_refuses_malformed_ops(iso, monkeypatch, args, host):
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    op = _op(cfg, **args) | {"host": host}
    assert db.apply(cfg, [op])[0]["outcome"] == db.REFUSED
    assert _q(cfg, "SELECT COUNT(*) FROM agent_status") == [(0,)]


def test_dbs_03_queue_before_network_and_pending_overlay_survives_stale_pull(iso, monkeypatch):
    pcfg = _on(iso, monkeypatch)
    db.init(pcfg)
    ssh = _fake_ssh(iso)
    cfg = Config.from_env(_on_env(iso, ssh))
    name = iso.name("agent")
    iso.write_mapping(name, uuid="engine", cct_uuid="stable")
    assert _state(cfg, name, "first") == 0
    assert not Path(iso.db_hop_log).exists()  # no bootstrap or network in foreground
    assert len(dbq.pending(cfg, "agent_status")) == 1
    assert status.record(cfg, name, "engine")["reason"] == "first"
    assert dbq.drain(cfg, "agent_status", out=io.StringIO()) == 1
    stale = Path(db.replica_path(cfg)).read_bytes()
    header = db.snapshot_header(pcfg, stale)
    assert _q(pcfg, "SELECT ident FROM agent_status") == [("stable",)]
    assert not list(Path(dbstatus.marker_dir(cfg)).glob("*.json"))
    assert _state(cfg, name, "Q: latest?") == 0
    # Old pull cannot overwrite the hot mirror or the queued view.
    db.install_replica(cfg, stale, header, accept_rewind=True, force_mirror=True, out=io.StringIO())
    assert status.record(cfg, name, "engine")["reason"] == "Q: latest?"
    mirror = Path(cfg.status_dir) / "engine.json"
    assert json.loads(mirror.read_text())["reason"] == "Q: latest?"
    assert status.inbox_rows(cfg, World(cfg), show_all=True)[0]["text"] == "latest?"
    dead = Config.from_env(_on_env(iso, _fake_ssh(iso, dead=("db-primary",))))
    with pytest.raises(CctError, match="the primary 'db-primary' is unreachable"):
        dbq.drain(dead, "agent_status", out=io.StringIO())
    assert len(dbq.pending(cfg, "agent_status")) == 1
    assert dbq.drain(cfg, "agent_status", out=io.StringIO()) == 1
    assert status.record(cfg, name, "engine")["reason"] == "Q: latest?"
    # A failed wake/journal still leaves an independently durable marker for recovery.
    original = dbq.write_queued

    def broken(*a, **kw):
        raise OSError("disk queue unavailable")

    monkeypatch.setattr(dbq, "write_queued", broken)
    assert _state(cfg, name, "recover me") == 0
    monkeypatch.setattr(dbq, "write_queued", original)
    assert dbq.pending(cfg, "agent_status") == []
    assert dbq.drain(cfg, out=io.StringIO()) == 1
    assert _q(pcfg, "SELECT body FROM agent_status")[0][0].find("recover me") > 0
    status.drop(cfg, name, "engine")
    assert status.record(cfg, name, "engine") == {}
    assert dbstatus.records(cfg) == []
    db.install_replica(cfg, stale, header, accept_rewind=True, force_mirror=True, out=io.StringIO())
    assert not mirror.exists()
    assert dbq.drain(cfg, "agent_status", out=io.StringIO()) == 1
    assert _q(pcfg, "SELECT deleted FROM agent_status") == [(1,)]
    assert not mirror.exists()


def test_dbs_04_import_extensions_tasks_known_types_and_off_bytes(iso, monkeypatch, capsys):
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    name = iso.name("agent")
    iso.write_mapping(name, uuid="engine", cct_uuid="stable")
    rec = _rec(name, measured={"mail_ok": True}, done_today=["shipped"], state_extension="legacy")
    path = Path(cfg.status_dir) / "engine.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec))
    before = path.read_bytes()
    assert dbstatus.import_files(cfg, [str(path), "--dry-run"]) == 0
    assert path.read_bytes() == before and dbq.pending(cfg, "agent_status") == []
    assert "carried verbatim: measured" in capsys.readouterr().err
    assert dbstatus.import_files(cfg, [str(path), "--apply"]) == 0
    assert dbq.drain(cfg, "agent_status", out=io.StringIO()) == 1
    status.set_task(cfg, World(cfg), "ship", name=name, out=io.StringIO())
    _state(cfg, name)
    status.set_task(cfg, World(cfg), done="landed", name=name, out=io.StringIO())
    latest = status.record(cfg, name, "engine")
    assert latest["measured"] == rec["measured"] and latest["done_today"] == rec["done_today"]
    assert latest["tasks"][0]["task"] == "ship"
    assert list(latest)[:5] == list(rec)[:5]
    assert dbq.drain(cfg, "agent_status", out=io.StringIO()) == 3
    assert json.loads(path.read_text()) == latest
    # OFF follows the old writer exactly, including no queue or marker work.
    off = Config.from_env(
        {**_primary_env(iso), "CCT_DB_STORES": "orgs", "CCT_MAP_DIR": iso.cfg.map_dir}
    )
    assert dbstatus.diverged(off) == []
    monkeypatch.setattr(status, "_now", lambda: "fixed")
    _state(off, name)
    assert path.read_text() == json.dumps(
        status._compose(latest, state="working", reason="new", updated_at="fixed", on=""), indent=2
    )
    assert dbq.pending(cfg, "agent_status") == []


@pytest.mark.parametrize(
    ("record", "why"),
    [
        ([], "expected the five-field status record"),
        ({}, "expected the five-field status record"),
        (_rec(state=2), "state must be a string"),
        (_rec(tasks={}), "tasks must be an array"),
        (_rec(tasks=[{}]), "task history entries need task strings"),
        (_rec(tasks=[{"task": "x", "outcome": False}]), r"tasks\.outcome must be a string"),
        (_rec(identifier=".."), "invalid identifier/path component"),
        (_rec(identifier="/bad"), "invalid identifier/path component"),
        (_rec(identifier=""), "invalid identifier/path component"),
        (_rec(identifier=None), "identifier must be a string"),
    ],
)
def test_dbs_05_import_refuses_bad_known_types(iso, monkeypatch, record, why):
    cfg = _on(iso, monkeypatch)
    source = Path(iso.state_dir) / "import.json"
    source.write_text(json.dumps(record))
    with pytest.raises(CctError, match=why):
        dbstatus.import_files(cfg, [str(source), "--apply"])
    assert dbq.pending(cfg, "agent_status") == []


def test_dbs_06_mirror_guard_force_cleanup_and_host_separation(iso, monkeypatch):
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    db.apply(cfg, [_op(cfg)])
    path = Path(cfg.status_dir) / "engine.json"
    meta = db.replica_meta(cfg)
    dbstatus.export(cfg, meta)
    assert json.loads(path.read_text()) == _rec()
    path.write_text(json.dumps(_rec(reason="hand edit")))
    dbstatus.export(cfg, meta)
    side = Path(str(path) + ".db-export")
    assert json.loads(path.read_text())["reason"] == "hand edit"
    assert json.loads(side.read_text()) == _rec()
    assert "MIRROR DIVERGED: agent-status/engine.json" in db.render_status(db.status(cfg))
    dbstatus.export(cfg, meta, force=True)
    assert json.loads(path.read_text()) == _rec() and not side.exists()
    # Other hosts' process records never enter this host's mirror namespace.
    db.apply(cfg, [_op(cfg, _rec("remote", "remote"), ident="remote") | {"host": "remote-host"}])
    dbstatus.export(cfg, meta)
    assert not (Path(cfg.status_dir) / "remote.json").exists()
    # A legacy filename change removes only an unedited previous export.
    db.apply(cfg, [_op(cfg, _rec(identifier="new-engine"))])
    dbstatus.export(cfg, meta)
    assert not path.exists()
    assert (Path(cfg.status_dir) / "new-engine.json").exists()
    path.write_text("hand edit")
    meta["mirrors"]["agent-status/engine.json"] = "old hash"
    meta["mirrors"]["fleet-reports/untouched.json"] = "irrelevant"
    dbstatus.export(cfg, meta)
    assert path.read_text() == "hand edit"
    assert meta["mirrors"]["fleet-reports/untouched.json"] == "irrelevant"
    # Diverged deletes preserve hand edits and offer the tombstone alongside.
    new_path = Path(cfg.status_dir) / "new-engine.json"
    new_path.write_text(json.dumps(_rec(reason="manual", identifier="new-engine")))
    db.apply(cfg, [_op(cfg, verb="drop", identifier="new-engine", session_name="agent")])
    dbstatus.export(cfg, meta)
    assert new_path.exists()
    assert json.loads(Path(str(new_path) + ".db-export").read_text()) == {"deleted": True}
    dbstatus.export(cfg, meta, force=True)
    assert not new_path.exists()


@pytest.mark.parametrize("sink", ["marker", "mirror", "queue", "lock", "backend", "backend-os"])
def test_dbs_07_status_never_fails_agent_on_local_backend_errors(iso, monkeypatch, capsys, sink):
    cfg = _on(iso, monkeypatch)
    name = iso.name("agent")
    original = dbstatus.write_json_atomic

    def broken(path, obj, **kw):
        if (sink == "marker" and "agent-status-local" in path) or (
            sink == "mirror" and path.startswith(cfg.status_dir)
        ):
            raise OSError(f"unwritable {sink}")
        return original(path, obj, **kw)

    def fail(*a, **kw):
        raise OSError("injected backend failure")

    if sink in ("marker", "mirror"):
        monkeypatch.setattr(dbstatus, "write_json_atomic", broken)
    elif sink == "queue":
        monkeypatch.setattr(dbq, "write_queued", fail)
    elif sink == "lock":
        monkeypatch.setattr(dbstatus, "locked", fail)
    else:

        def unexpected(*a, **kw):
            if sink == "backend-os":
                raise OSError("backend failure")
            raise RuntimeError("backend failure")

        monkeypatch.setattr(dbstatus, "write", unexpected)
    assert _state(cfg, name) == 0
    assert "WARNING telemetry backend" in capsys.readouterr().err
    # Validation is still a refusal before attempting telemetry.
    with pytest.raises(CctError, match="unknown state"):
        status.agent_status(cfg, World(cfg), "invalid", name=name)
    if sink == "mirror":
        assert status.record(cfg, name)["reason"] == "new"
    if sink == "marker":
        assert len(dbq.pending(cfg, "agent_status")) == 1
    if sink == "lock":
        off = Config.from_env({**_primary_env(iso), "CCT_DB_STORES": "orgs"})
        monkeypatch.setattr(status, "locked", fail)
        with pytest.raises(OSError):
            _state(off, name)


def test_dbs_08_missing_old_new_or_broken_replica_and_recovery_race(iso, monkeypatch, capsys):
    cfg = _on(iso, monkeypatch)
    assert dbstatus.record(cfg, "absent", "") is None
    assert dbstatus.records(cfg) is None
    dbstatus.export(cfg, {})
    dbstatus.recover(cfg)  # no network bootstrap even when no replica/markers exist
    db.init(cfg)
    con = sqlite3.connect(db.primary_path(cfg))
    con.execute("PRAGMA user_version=4")
    con.close()
    assert dbstatus.record(cfg, "absent", "") is None
    con = sqlite3.connect(db.primary_path(cfg))
    con.execute("PRAGMA user_version=99")
    con.close()
    with pytest.raises(CctError, match="schema 99"):
        db.open_local(cfg)
    assert status.record(cfg, "absent") == {}
    assert status.inbox_rows(cfg, World(cfg), show_all=True) == []
    assert "WARNING telemetry backend" in capsys.readouterr().err
    # A malformed local marker is treated like a corrupt legacy file by the foreground.
    Path(dbstatus.marker_dir(cfg)).mkdir(parents=True, exist_ok=True)
    marker = Path(dbstatus.marker_dir(cfg)) / "absent.json"
    marker.write_text(json.dumps({"op": {"op": "set", "args": {"body": "{"}}}))
    assert status.record(cfg, "absent") == {}
    monkeypatch.setattr(dbstatus, "drop", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    status.drop(cfg, "absent")
    # Recovery rechecks the marker under the file lock: an exporter may have removed it.
    marker.write_text(
        json.dumps(
            {"identifier": "absent", "op": _op(cfg, _rec("absent", "absent"), ident="absent")}
        )
    )
    original = dbstatus.read_json

    def disappeared(path):
        return None if path == str(marker) else original(path)

    monkeypatch.setattr(dbstatus, "_read_con", lambda *a: None)
    monkeypatch.setattr(dbstatus, "_markers", lambda *a: [json.loads(marker.read_text())])
    monkeypatch.setattr(dbstatus, "read_json", disappeared)
    dbstatus.recover(cfg)


def test_dbs_10b_drain_refreshes_the_replica_at_most_once_per_minimum(iso, monkeypatch):
    """Every refresh rewrites the whole replica file: a drain refreshes only a stale replica."""
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    env = _on_env(iso, _fake_ssh(iso))
    local = Config.from_env(env)
    assert local.db_pull_min_s == 60.0
    pulls = []
    original = db.pull

    def counting(*a, **kw):
        pulls.append(1)
        return original(*a, **kw)

    monkeypatch.setattr(db, "pull", counting)
    for name in ("one", "two"):
        source = Path(iso.state_dir) / f"{name}.json"
        source.write_text(json.dumps(_rec(name, name)))
        dbstatus.import_files(local, [str(source), "--apply"])
    monkeypatch.setattr(db, "replica_age", lambda c: 1000.0)
    assert dbq.drain(local, "agent_status", out=io.StringIO()) == 2
    assert len(pulls) == 1  # an old replica: the first drain refreshes
    monkeypatch.setattr(db, "replica_age", lambda c: 1.0)  # seconds old after that refresh
    source = Path(iso.state_dir) / "three.json"
    source.write_text(json.dumps(_rec("three", "three")))
    dbstatus.import_files(local, [str(source), "--apply"])
    assert dbq.drain(local, "agent_status", out=io.StringIO()) == 1
    assert len(pulls) == 1  # new ops, but the replica is seconds old: no rewrite
    assert dbq.drain(local, "agent_status", out=io.StringIO()) == 0
    assert len(pulls) == 1  # no new ops: no rewrite
    monkeypatch.setattr(db, "replica_age", lambda c: 61.0)
    source.write_text(json.dumps(_rec("four", "four")))
    dbstatus.import_files(local, [str(source), "--apply"])
    assert dbq.drain(local, "agent_status", out=io.StringIO()) == 1
    assert len(pulls) == 2  # a stale replica: exactly one refresh
    monkeypatch.setattr(db, "pull", original)
    assert original(local, out=io.StringIO())  # `cct db pull` is never throttled


@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (["--bad"], "usage: cct agent-status import"),
        (["a", "b"], "usage: cct agent-status import"),
        (["--dry-run", "--apply"], "usage: cct agent-status import"),
        (["missing"], "cannot read missing"),
    ],
)
def test_dbs_09_import_arguments_and_failed_local_journal(iso, monkeypatch, argv, why):
    cfg = _on(iso, monkeypatch)
    with pytest.raises(CctError, match=why):
        dbstatus.import_files(cfg, argv)


def test_dbs_10_cli_import_and_large_snapshot_refresh_failure(iso, monkeypatch):
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    ssh = _fake_ssh(iso)
    env = _on_env(iso, ssh)
    local = Config.from_env(env)
    source = Path(iso.state_dir) / "import.json"
    source.write_text(json.dumps(_rec(extra="x" * (1 << 20))))
    assert "dry run" in iso.run("agent-status", "import", str(source), env=env, check=0).stderr
    dbstatus.import_files(local, [str(source), "--apply"])
    original = db.pull

    def failed_pull(*a, **kw):
        raise failed("refresh failed after commit")

    monkeypatch.setattr(db, "pull", failed_pull)
    assert dbq.drain(local, "agent_status", out=io.StringIO()) == 1
    assert len(list(Path(dbstatus.marker_dir(local)).glob("*.json"))) == 1
    assert status.record(local, "agent", "engine")["extra"] == "x" * (1 << 20)
    monkeypatch.setattr(db, "pull", original)
    db.pull(local, out=io.StringIO())
    assert not list(Path(dbstatus.marker_dir(local)).glob("*.json"))

    def broken(*a, **kw):
        raise OSError("queue unwritable")

    monkeypatch.setattr(dbq, "write_queued", broken)
    with pytest.raises(CctError, match="queue write failed"):
        dbstatus.import_files(local, [str(source), "--apply"])
    source.write_text("{")
    with pytest.raises(CctError, match="cannot read"):
        dbstatus.import_files(local, [str(source)])


def test_dbs_11_dash_replica_pending_and_host_routing(iso, monkeypatch):
    import subprocess
    import sys

    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    db.apply(
        cfg,
        [_op(cfg), _op(cfg, _rec("remote-agent", "remote"), ident="remote") | {"host": "host-b"}],
    )
    db.apply(cfg, [_op(cfg, _rec(), ident="agent")])  # the unmapped agent is keyed by its name
    env = _on_env(iso)
    local = Config.from_env(env)
    body = db.snapshot_bytes(cfg)
    db.install_replica(local, body, db.snapshot_header(cfg, body))
    _state(local, "agent", "pending local")
    script = r"""
import json, os, sqlite3, types, app, statusdb
app._DC["st"] = (0, [])
app.STATUS_DIR = os.environ["CCT_DIR"] + "/status"
# Divergent file content never replaces DB-backed reads, including the nudge source.
with open(app.STATUS_DIR + "/engine.json", "w") as fh: json.dump({"reason":"hand edit"}, fh)
local = app.load_status_files()
assert len(local) == 1 and local[0]["reason"] == "pending local", local
assert app.declared_for("agent", "", local, None)["reason"] == "pending local"
app._remote_hosts = lambda: ["host-b"]
app.subprocess.run = lambda *a, **kw: types.SimpleNamespace(returncode=255,stdout="")
remote = app._remote_status_once()
assert remote["hosts"]["host-b"][0]["session_name"] == "remote-agent", remote
assert remote["ok"] == set()  # telemetry isn't proof that ssh is reachable
# A queued drop hides the primary record; malformed markers do not crash the dash.
p = os.environ["CCT_DB_DIR"] + "/agent-status-local/remote.json"
with open(p,"w") as fh: json.dump({"op":{"host":"host-b","op":"drop","args":{"ident":"remote"}}},fh)
assert "host-b" not in statusdb.rows()
with open(p,"w") as fh: fh.write("{")
assert statusdb.rows()["host-b"][0]["identifier"] == "remote"
# Newer schema/missing DB expose an error, never stale legacy records; local overlay survives.
con = sqlite3.connect(os.environ["CCT_DB_DIR"] + "/replica.sqlite")
con.execute("PRAGMA user_version=99"); con.close()
assert len(statusdb.rows()[next(iter(statusdb.local_hosts() & set(statusdb.rows())))]) == 1
assert "error" in statusdb.READ_STATE
os.environ["CCT_DB_DIR"] += "/missing"
assert statusdb.rows() == {}
os.environ["CCT_DB_STORES"] = "orgs"
assert statusdb.rows() is None and statusdb.READ_STATE == {}
app._DC["st"] = (0, [])
assert any(r.get("reason") == "hand edit" for r in app.load_status_files())
print("dash status replica/overlay/host/OFF: passed")
"""
    r = subprocess.run(
        [sys.executable, "-c", script],
        cwd=os.path.join(REPO, "dash"),
        env={
            **env,
            "CCT_DB_DIR": local.db_dir,
            # the two spellings of one machine: the dash has no built-in host table
            "CCT_DASH_HOST_META": "host-b=linux/host-b,host-b=linux/host-b",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "passed" in r.stdout


def test_dbs_12_first_pull_recovery_and_untracked_pending_mirror(iso, monkeypatch):
    cfg = _on(iso, monkeypatch)
    cfg.ensure_dirs()
    name = iso.name("agent")
    _state(cfg, name)
    extra = Path(cfg.status_dir) / "extra.json"
    extra.write_text(json.dumps(_rec("another", "another")))
    (Path(cfg.status_dir) / "bad.json").write_text("{")
    (Path(cfg.status_dir) / "empty.json").write_text("{}")
    assert sorted(r["session_name"] for r in dbstatus.records(cfg)) == sorted([name, "another"])
    assert dbstatus._outcome(None, {}) == ""
    dbstatus.recover(cfg)  # already pending, no duplicate/reordering
    assert len(dbq.pending(cfg, "agent_status")) == 1
    # A newly queued filename can be absent from an old snapshot but present in old metadata.
    db.init(cfg)
    meta = {"mirrors": {f"agent-status/{name}.json": "old"}}
    dbstatus.export(cfg, meta)
    assert (Path(cfg.status_dir) / (name + ".json")).exists()
    bad = _op(cfg, verb="drop", extra="invalid")
    assert db.apply(cfg, [bad])[0]["outcome"] == db.REFUSED


def test_dbs_13_refused_telemetry_is_terminal_and_does_not_hide_primary(iso, monkeypatch):
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    # The key is already bound to another host; the local command still returns success.
    foreign = _op(cfg, _rec("agent", "agent"), ident="agent") | {"host": "foreign"}
    db.apply(cfg, [foreign])
    assert _state(cfg, "agent", "rejected local value") == 0
    pending = dbq.pending(cfg, "agent_status")[0]["line"]
    assert dbq.drain(cfg, "agent_status", out=io.StringIO()) == 1
    assert dbq.pending(cfg, "agent_status") == []
    assert status.record(cfg, "agent") == {}
    assert dbstatus.records(cfg) == []
    assert not list(Path(dbstatus.marker_dir(cfg)).glob("*.json"))
    con = db.open_local(cfg)
    assert dbstatus._outcome(con, pending) == db.REFUSED
    con.close()
    # Crash after primary refusal but before local settlement: recovery discards it too.
    marker = {"op": pending, "identifier": "agent"}
    path = Path(dbstatus.marker_dir(cfg)) / "agent.json"
    path.write_text(json.dumps(marker))
    mirror = Path(cfg.status_dir) / "agent.json"
    mirror.write_text("hand edit after refusal")
    dbstatus.recover(cfg)
    assert not path.exists() and mirror.read_text() == "hand edit after refusal"
    assert dbq.drain(cfg, "agent_status", out=io.StringIO()) == 0
    # A writer that supersedes a refused value while settlement waits must keep its marker.
    _state(cfg, "agent", "superseding value")
    current = json.loads(path.read_text())
    refused_result = [{"op_id": current["op"]["op_id"], "outcome": db.REFUSED}]
    original = dbstatus.read_json
    monkeypatch.setattr(dbstatus, "_markers", lambda *a: [current])
    monkeypatch.setattr(dbstatus, "read_json", lambda p: None if p == str(path) else original(p))
    dbstatus.settle(cfg, refused_result)  # disappeared under lock
    assert path.exists()
    monkeypatch.setattr(dbstatus, "read_json", lambda p: marker if p == str(path) else original(p))
    dbstatus.settle(cfg, refused_result)  # superseded under lock
    assert path.exists()
    monkeypatch.setattr(dbstatus, "read_json", original)
    dbstatus.settle(cfg, refused_result)
    assert not path.exists() and not mirror.exists()


@pytest.mark.parametrize(
    "raw", ['{"state":"working","state":"done"}', '{"opaque":NaN}', '{"opaque":1e999}']
)
def test_dbs_14_preview_rejects_json_that_cannot_be_carried_losslessly(iso, monkeypatch, raw):
    cfg = _on(iso, monkeypatch)
    source = Path(iso.state_dir) / "bad-json.json"
    source.write_text(raw)
    with pytest.raises(CctError, match="cannot read"):
        dbstatus.import_files(cfg, [str(source), "--apply"])
    assert dbq.pending(cfg, "agent_status") == []


def test_dbs_15_import_cannot_overwrite_a_live_update_during_preparation(iso, monkeypatch):
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    name = iso.name("agent")
    iso.write_mapping(name, uuid="engine")
    source = Path(cfg.status_dir) / "engine.json"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(json.dumps(_rec(name)))
    original = db.make_op

    def intervening(*a, **kw):
        op = original(*a, **kw)
        source.write_text(json.dumps(_rec(name, reason="source edit during import")))
        return op

    monkeypatch.setattr(db, "make_op", intervening)
    with pytest.raises(CctError, match="source changed during preparation"):
        dbstatus.import_files(cfg, [str(source), "--apply"])
    assert json.loads(source.read_text())["reason"] == "source edit during import"
    assert dbq.pending(cfg, "agent_status") == []


def test_dbs_16_dash_test_harness_isolates_both_readers_from_host_profile(iso):
    import subprocess
    import sys

    r = subprocess.run(
        [sys.executable, str(Path(REPO) / "dash/tests/test_db_isolation.py")],
        env=iso.env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "hostile host profile cannot leak" in r.stdout


def test_dbs_17_live_writer_wins_over_unsupported_manual_mirror_edits(iso, monkeypatch):
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    name = iso.name("agent")
    _state(cfg, name, "first")
    dbq.drain(cfg, "agent_status", out=io.StringIO())
    path = Path(cfg.status_dir) / (name + ".json")
    path.write_text(json.dumps(_rec(name, name, reason="unsupported manual edit", hand_added=True)))
    _state(cfg, name, "live writer is newer")
    assert json.loads(path.read_text())["reason"] == "live writer is newer"
    assert "hand_added" not in json.loads(path.read_text())
    assert not Path(str(path) + ".db-export").exists()
    assert dbq.drain(cfg, "agent_status", out=io.StringIO()) == 1
    assert status.record(cfg, name)["reason"] == "live writer is newer"


def test_dbs_18_unreadable_mirror_is_preserved_by_export(iso, monkeypatch):
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    db.apply(cfg, [_op(cfg)])
    path = Path(cfg.status_dir) / "engine.json"
    path.write_text(json.dumps(_rec(reason="manual edit must survive a failed read")))
    original = path.read_bytes()

    def unreadable(*a, **kw):
        raise PermissionError("mirror cannot be read")

    monkeypatch.setattr(dbstatus, "open", unreadable, raising=False)
    dbstatus.export(cfg, {})
    assert path.read_bytes() == original
    assert json.loads(Path(str(path) + ".db-export").read_text()) == _rec()


@pytest.mark.parametrize("verb", ["status", "task"])
def test_dbs_19_uuid_roll_uses_one_stable_lock_for_both_writers(iso, monkeypatch, verb):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager

    from conftest import wait_for

    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    name = iso.name("agent")
    iso.write_mapping(name, uuid="old-engine", cct_uuid="stable")
    attempted, published = threading.Event(), threading.Event()
    owner = threading.get_ident()
    original_lock, original_publish = dbstatus.locked, dbstatus._publish

    @contextmanager
    def watched(path):
        if threading.get_ident() != owner and path == str(
            Path(dbstatus.marker_dir(cfg)) / "stable.json"
        ):
            attempted.set()
        with original_lock(path):
            yield

    def publish(*a, **kw):
        published.set()
        return original_publish(*a, **kw)

    monkeypatch.setattr(dbstatus, "locked", watched)
    monkeypatch.setattr(dbstatus, "_publish", publish)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with dbstatus.locked_record(cfg, name, "old-engine"):
            iso.write_mapping(name, uuid="new-engine", cct_uuid="stable")
            if verb == "status":
                future = pool.submit(_state, cfg, name, "after roll")
            else:
                future = pool.submit(
                    status.set_task, cfg, World(cfg), "after roll", name=name, out=io.StringIO()
                )
            wait_for(lambda: attempted.is_set() or published.is_set(), desc="writer attempted lock")
            assert attempted.is_set() and not published.is_set()
        assert future.result(timeout=10) == 0
    assert published.is_set()
    field = "reason" if verb == "status" else "task"
    assert status.record(cfg, name, "new-engine")[field] == "after roll"


@pytest.mark.parametrize("verb", ["status", "task"])
def test_dbs_19b_one_status_write_loads_the_mapping_once(iso, monkeypatch, verb):
    from cct import mapping

    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    name = iso.name("agent")
    iso.write_mapping(name, uuid="engine-1", cct_uuid="stable")
    loads, original = [], mapping.load_for_status

    def counted(c, n):
        loads.append(n)
        return original(c, n)

    monkeypatch.setattr(mapping, "load_for_status", counted)
    if verb == "status":
        assert _state(cfg, name, "once") == 0
    else:
        assert status.set_task(cfg, World(cfg), "once", name=name, out=io.StringIO()) == 0
    assert loads == [name]  # identity, lock, read and write share the one load
    # The record is keyed and readable exactly as when every step loaded the mapping itself.
    marker = json.loads((Path(dbstatus.marker_dir(cfg)) / "stable.json").read_text())
    assert marker["op"]["args"]["ident"] == "stable" and marker["identifier"] == "engine-1"
    field = "reason" if verb == "status" else "task"
    assert dbstatus._held() == {}  # the key is held only while the lock is
    assert status.record(cfg, name, "engine-1")[field] == "once"
    assert len(loads) == 2  # a read outside the lock works the key out itself, as before
    with dbstatus.locked_record(cfg, name, "engine-1") as ident:
        assert ident == "stable" and len(loads) == 3  # no mapping handed in: the lock loads it
        assert status.record(cfg, name, "engine-1")[field] == "once"
        assert dbstatus.record(cfg, name, "other-engine")[field] == "once"  # not the held slot
    assert len(loads) == 4 and dbstatus._held() == {}


def test_dbs_19c_a_roster_row_reads_its_status_with_the_mapping_it_holds(iso, monkeypatch):
    """`cct ls --json` and `cct who` hold every mapping from one batch read; each live row's
    status read loaded that row's mapping again for the key. With the mapping handed in, none."""
    from cct import fleet, mapping

    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    name = iso.name("agent")
    iso.write_mapping(name, uuid="engine-1", cct_uuid="stable")
    assert _state(cfg, name, "roster") == 0
    held = mapping.load(cfg, name)
    loads, original = [], mapping.load_for_status

    def counted(c, n):
        loads.append(n)
        return original(c, n)

    monkeypatch.setattr(mapping, "load_for_status", counted)
    want = fleet._status_fields(cfg, name, "engine-1")  # no mapping handed in: as before
    assert want["state"] == "working" and loads == [name]
    assert fleet._status_fields(cfg, name, "engine-1", held) == want and loads == [name]
    assert dbstatus._held() == {}  # the key is held for that one read only
    # A row the batch could not read ({}) and a row without one take the real load.
    assert fleet._status_fields(cfg, name, "engine-1", {}) == want and len(loads) == 2
    with dbstatus.keyed_by(cfg, name, "engine-1", None):
        assert dbstatus._held() == {}
    # The key is exactly the one the load works out, also for a row without an engine uuid.
    with dbstatus.keyed_by(cfg, name, "", held):
        assert dbstatus._held() == {(cfg.db_dir, name, name): "stable"}
        assert dbstatus.record(cfg, name, "")["reason"] == "roster" and len(loads) == 2
    with dbstatus.keyed_by(cfg, name, "engine-1", {"uuid": "engine-1"}):
        assert dbstatus._ident(cfg, name, "engine-1") == "engine-1"  # no stable id: the uuid
    # Inside a status write's lock the lock's key stays, and stays held after the read.
    with dbstatus.locked_record(cfg, name, "engine-1", mapped=held):
        with dbstatus.keyed_by(cfg, name, "engine-1", {"cct_uuid": "another"}):
            assert dbstatus._ident(cfg, name, "engine-1") == "stable"
        assert dbstatus._held() == {(cfg.db_dir, name, "engine-1"): "stable"}
    with pytest.raises(CctError), dbstatus.keyed_by(cfg, name, "engine-1", held):
        raise failed("a reader that fails")
    assert dbstatus._held() == {} and len(loads) == 2


@pytest.mark.parametrize("store", ["db", "file"])
@pytest.mark.parametrize("odd", ["a:b", "x/y", "..", "with space"])
def test_dbs_19d_a_row_with_an_odd_id_never_aborts_the_roster(iso, monkeypatch, capsys, store, odd):
    """An id that is no valid status key raised inside `status.record`, which warns and reads
    the file. Working the key out in the roster raised BEFORE that guard and took the whole
    `cct ls --json` / `cct who` down, also with the status store in files (found in review)."""
    from cct import fleet, mapping

    cfg = _on(iso, monkeypatch) if store == "db" else iso.cfg
    if store == "db":
        db.init(cfg)
    good, bad = iso.name("good"), iso.name("bad")
    iso.write_mapping(good, uuid="engine-1", cct_uuid="stable")
    iso.write_mapping(bad, uuid=odd)
    assert _state(cfg, good, "kept") == 0
    capsys.readouterr()
    held = {"uuid": odd}  # the batch's record of the odd row: no stable id, an odd uuid
    with dbstatus.keyed_by(cfg, bad, odd, held):
        assert dbstatus._held() == {}  # no shortcut for it
    want = fleet._status_fields(cfg, bad, odd)  # the row as it was before the shortcut
    warned = capsys.readouterr().err
    assert fleet._status_fields(cfg, bad, odd, held) == want == {}
    assert capsys.readouterr().err == warned  # the same warning (DB) or none (files)
    assert ("invalid identifier" in warned) == (store == "db")
    rows = [fleet._status_fields(cfg, n, u, m) for n, u, m in ((bad, odd, held),)]
    rows.append(fleet._status_fields(cfg, good, "engine-1", mapping.load(cfg, good)))
    assert rows == [{}, {"state": "working"}]  # the good row beside it is still there
    assert dbstatus._held() == {}


def _roster_rig(iso, monkeypatch):
    """Two agents with a status each, and a count of the local DB opens."""
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    names = [iso.name("one"), iso.name("two")]
    for i, n in enumerate(names):
        iso.write_mapping(n, uuid=f"engine-{i}", cct_uuid=f"stable-{i}")
        assert _state(cfg, n, f"row {i}") == 0
    opens, original = [], db.open_local

    def counted(c):
        opens.append(1)
        return original(c)

    monkeypatch.setattr(db, "open_local", counted)
    return cfg, names, opens


def test_dbs_19e_a_roster_reads_its_status_rows_through_one_connection(iso, monkeypatch):
    """Each live row of `cct ls --json` / `cct who --json` opened the local DB for its status.
    Inside the roster's loop the connection is kept; the rows read are the same."""
    cfg, names, opens = _roster_rig(iso, monkeypatch)
    want = [dbstatus.record(cfg, n, "") for n in names]
    assert [r["reason"] for r in want] == ["row 0", "row 1"] and len(opens) == 2
    got = [dbstatus.record(cfg, n, "") for n in dbstatus.rows_on_one_connection(cfg, names * 2)]
    assert got == want * 2 and len(opens) == 3  # four rows, one open
    assert dbstatus._HELD.roster is None  # closed and forgotten after the last row
    with dbstatus.one_connection(cfg):
        box = dbstatus._HELD.roster
        assert dbstatus.record(cfg, names[0], "") == want[0] and len(opens) == 4
        kept = box["con"]
        with dbstatus.one_connection(cfg):  # a nested block is the outer one
            assert dbstatus._HELD.roster is box
            assert dbstatus.record(cfg, names[1], "") == want[1] and len(opens) == 4
        assert dbstatus._HELD.roster is box and box["con"] is kept
        # a write between two rows is read by the kept connection, as by a fresh one
        assert _state(cfg, names[0], "changed") == 0
        seen = len(opens)
        assert dbstatus.record(cfg, names[0], "")["reason"] == "changed" and len(opens) == seen
        # another profile's DB is not this roster's: its own open, closed after the read
        other = Config.from_env({**_primary_env(iso), "CCT_DIR": str(Path(iso.state_dir, "o"))})
        assert dbstatus.record(other, names[0], "") is None and box["con"] is kept
    with pytest.raises(sqlite3.ProgrammingError):
        kept.execute("SELECT 1")  # closed with the block
    # the status store in files: nothing to keep
    with dbstatus.one_connection(iso.cfg):
        assert dbstatus._HELD.roster is None


def test_dbs_19f_the_kept_connection_is_used_only_where_a_fresh_open_reads_the_same(
    iso, monkeypatch
):
    cfg, names, opens = _roster_rig(iso, monkeypatch)
    want = dbstatus.record(cfg, names[0], "")
    path = db.primary_path(cfg)
    with dbstatus.one_connection(cfg):
        box = dbstatus._HELD.roster

        def row():
            before = len(opens)
            assert dbstatus.record(cfg, names[0], "") == want
            return len(opens) - before

        assert (row(), row()) == (1, 0)
        # the path names another file now (a replica installed, a primary restored)
        first, box["file"] = box["con"], (0, 0)
        assert (row(), row()) == (1, 0) and box["con"] is not first
        # the schema version moved under the kept connection
        box["version"] -= 1
        assert (row(), row()) == (1, 0)
        # the kept connection fails its check: a fresh one, no error for the row
        box["con"].close()
        assert (row(), row()) == (1, 0)
        # the path changed hands DURING an open: that connection serves its row and no other
        ids = iter([(1, 1), (1, 2)])
        real = dbstatus._file_id
        monkeypatch.setattr(dbstatus, "_file_id", lambda p: next(ids, None) or real(p))
        assert row() == 1 and box["file"] is None
        assert (row(), row()) == (1, 0)
        # a row that fails drops the connection: the next row opens afresh, as it always did
        with pytest.raises(CctError), dbstatus._reading(cfg):
            raise failed("a row that fails")
        assert "con" not in box and (row(), row()) == (1, 0)
        # no usable local DB: nothing is kept, every row asks again
        os.replace(path, path + ".away")
        assert dbstatus._file_id(path) is None
        assert dbstatus.record(cfg, "absent", "") is None and "con" not in box
        os.replace(path + ".away", path)
        assert (row(), row()) == (1, 0)


@pytest.mark.parametrize("old_key", ["name", "uuid"])
def test_dbs_20_acknowledged_alias_marker_never_masks_a_newer_row(iso, monkeypatch, old_key):
    import subprocess
    import sys

    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    name = iso.name("agent")
    if old_key == "uuid":
        iso.write_mapping(name, uuid="new-engine")  # keyed by its session before it had a cct id
    original_export = db.export_mirrors
    monkeypatch.setattr(db, "export_mirrors", lambda *a, **kw: None)
    _state(cfg, name, "old alias")
    assert dbq.drain(cfg, "agent_status", out=io.StringIO()) == 1
    marker = dbstatus._markers(cfg)[0]
    iso.write_mapping(name, uuid="new-engine", cct_uuid="stable")
    newer = _rec(name, "new-engine", reason="new authoritative row")
    db.apply(cfg, [_op(cfg, newer)])
    assert status.record(cfg, name, "new-engine") == newer
    assert dbstatus.records(cfg) == [newer]
    script = """
import statusdb
rows = statusdb.rows()
assert [r['reason'] for rs in rows.values() for r in rs] == ['new authoritative row'], rows
"""
    r = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(REPO) / "dash"),
        env=cfg.env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    monkeypatch.setattr(db, "export_mirrors", original_export)
    dbstatus.export(cfg, {})
    assert not dbstatus._markers(cfg)
    old_path = Path(dbstatus.marker_dir(cfg)) / (marker["op"]["args"]["ident"] + ".json")
    old_path.write_text(json.dumps(marker))
    dbstatus.recover(cfg)
    assert not old_path.exists()
    # A second export/recovery may find a marker retired while it waited for the lock.
    monkeypatch.setattr(dbstatus, "_markers", lambda *a: [marker])
    dbstatus.export(cfg, {})
    dbstatus.recover(cfg)


def test_dbs_21_legacy_alias_import_cannot_replace_an_intervening_live_write(iso, monkeypatch):
    cfg = _on(iso, monkeypatch)
    db.init(cfg)
    name = iso.name("agent")
    iso.write_mapping(name, uuid="new-engine", cct_uuid="stable")
    _state(cfg, name, "before import")
    dbq.drain(cfg, "agent_status", out=io.StringIO())
    old = Path(cfg.status_dir) / "old-engine.json"
    old.write_text(json.dumps(_rec(name, "old-engine", reason="old alias")))
    original = db.make_op
    once = [True]

    def intervening(*a, **kw):
        op = original(*a, **kw)
        if once:
            once.clear()
            _state(cfg, name, "live newer than the whole import")
        return op

    monkeypatch.setattr(db, "make_op", intervening)
    with pytest.raises(CctError, match="status changed during preparation"):
        dbstatus.import_files(cfg, [cfg.status_dir, "--apply"])
    assert status.record(cfg, name, "new-engine")["reason"] == "live newer than the whole import"
    assert len(dbq.pending(cfg, "agent_status")) == 1


def test_dbs_22_schema_four_migration_preserves_transcript_index(iso, monkeypatch):
    from contextlib import closing

    from cct import transcriptbackup

    cfg = _on(iso, monkeypatch)
    env = {**cfg.env, "CCT_DB_STORES": "orgs,fleet_reports,transcripts,agent_status"}
    cfg = Config.from_env(env)
    db.init(cfg)
    fixture = Path(REPO) / "contracts/fixtures/transcript-index.json"
    pointer = json.loads(fixture.read_text()) | {"host": cfg.host_label}
    op = db.make_op(cfg, "transcripts", "set", {"record": pointer}, writer="test")
    assert db.apply(cfg, [op])[0]["outcome"] == db.APPLIED
    # Reconstruct the prior layout with its populated transcript and audit rows.
    with closing(sqlite3.connect(db.primary_path(cfg))) as con, con:
        con.execute("DROP TABLE agent_status")
        con.execute("UPDATE meta SET value='4' WHERE key='schema'")
        con.execute("PRAGMA user_version=4")
    rows = _q(cfg, "SELECT * FROM transcripts")
    audit = _q(cfg, "SELECT * FROM ops")
    assert transcriptbackup.records(cfg) == [pointer]
    assert dbstatus.records(cfg) is None

    iso.run("db", "migrate", env=env, check=0)
    assert _q(cfg, "PRAGMA user_version") == [(db.SCHEMA_VERSION,)]
    assert _q(cfg, "SELECT value FROM meta WHERE key='schema'") == [(str(db.SCHEMA_VERSION),)]
    assert _q(cfg, "SELECT * FROM transcripts") == rows
    assert _q(cfg, "SELECT * FROM ops") == audit
    assert db.apply(cfg, [op])[0]["outcome"] == db.FOUND
    assert db.apply(cfg, [_op(cfg)])[0]["outcome"] == db.APPLIED
    assert transcriptbackup.records(cfg) == [pointer]
    assert dbstatus.records(cfg) == [_rec()]


def _mode(iso, monkeypatch, mode):
    cfg = _on(iso, monkeypatch)
    if mode == "file":
        return Config.from_env({**cfg.env, "CCT_DB_STORES": "orgs"})
    db.init(cfg)
    return cfg


def _drain(cfg, mode):
    if mode != "file":
        dbq.drain(cfg, "agent_status", out=io.StringIO())


@pytest.mark.parametrize("mode", ["file", "queued", "drained"])
def test_dbs_23_the_turn_counts_every_finished_turn(iso, monkeypatch, mode):
    """`cct wait --fresh` ends on a HIGHER turn: a write that restores the old one hangs it."""
    cfg = _mode(iso, monkeypatch, mode)
    name = iso.name("agent")
    turns = []
    for state in ("working", "idle", "working", "idle", "working", "done"):
        assert status.agent_status(cfg, World(cfg), state, name=name, out=io.StringIO()) == 0
        if mode == "drained":
            _drain(cfg, mode)
        turns.append(status.record(cfg, name).get("turn", 0))
    assert turns == [0, 1, 1, 2, 2, 3]
    status.set_task(cfg, World(cfg), "ship", name=name, out=io.StringIO())
    assert status.record(cfg, name)["turn"] == 3
    if mode != "file":
        dbstatus.write(cfg, name, _rec(name, name, turn=1))  # a late writer with an old turn
        assert status.record(cfg, name)["turn"] == 3


@pytest.mark.parametrize("engine", ["engine-a", ""])
@pytest.mark.parametrize("mode", ["file", "queued", "drained"])
def test_dbs_24_a_reused_name_neither_reads_nor_deletes_the_renamed_agent(
    iso, monkeypatch, mode, engine
):
    cfg = _mode(iso, monkeypatch, mode)
    world, old, new = World(cfg), iso.name("role"), iso.name("role-old")
    iso.write_id_record(old, "id-a", engine_uuid=engine)
    reason = "HARD: needs a key | Q: which key?"
    status.agent_status(cfg, world, "blocked", reason, on="human", name=old, out=io.StringIO())
    if mode == "drained":
        _drain(cfg, mode)
    assert rename.rename_session(cfg, world, old, new, send_tui=False) == 0
    moved = status.record(cfg, new, engine)
    assert (moved["session_name"], moved["identifier"]) == (new, engine or new)
    assert (moved["state"], moved["reason"], moved["on"]) == ("blocked", reason, "human")
    # The name is free now: a fresh agent takes it.
    fresh = "engine-b" if engine else ""
    iso.write_id_record(old, "id-b", engine_uuid=fresh)
    assert status.record(cfg, old, fresh) == {}
    assert _state(cfg, old, "a fresh start") == 0
    for _ in range(2):  # before and after the queue reached the primary and the mirrors
        assert status.record(cfg, old, fresh)["reason"] == "a fresh start"
        assert status.record(cfg, new, engine) == moved
        rows = status.inbox_rows(cfg, world, show_all=True)
        assert [(r["who"], r["kind"]) for r in rows] == [(new, "HARD"), (new, "Q")]
        mirror = Path(cfg.status_dir) / f"{engine or new}.json"
        assert json.loads(mirror.read_text()) == moved
        _drain(cfg, mode)
    if mode != "file":
        found = _q(cfg, "SELECT ident, session_name, deleted FROM agent_status ORDER BY ident")
        assert found == [("id-a", new, 0), ("id-b", old, 0)]


def test_dbs_25_a_row_left_under_the_old_name_survives_the_next_agent(iso, monkeypatch):
    """Renamed before the row followed: the name still matches, the identity does not."""
    import subprocess
    import sys

    cfg = _mode(iso, monkeypatch, "db")
    name = iso.name("role")
    left = _rec(name, "engine-a", state="blocked", reason="Q: which key?")
    db.apply(cfg, [_op(cfg, left, ident="id-a")])
    iso.write_id_record(name, "id-b", engine_uuid="engine-b")
    assert status.record(cfg, name, "engine-b") == {}
    _state(cfg, name, "fresh")
    script = (
        "import statusdb; rows = statusdb.rows().values();"
        "print(sorted(r['identifier'] for h in rows for r in h))"
    )
    for _ in range(2):  # the pending overlay, then the primary rows
        assert sorted(r["identifier"] for r in dbstatus.records(cfg)) == ["engine-a", "engine-b"]
        dash = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(Path(REPO) / "dash"),
            env=cfg.env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert dash.stdout.strip() == "['engine-a', 'engine-b']", dash.stderr
        dbq.drain(cfg, "agent_status", out=io.StringIO())
    assert _q(cfg, "SELECT ident, deleted FROM agent_status ORDER BY ident") == [
        ("id-a", 0),
        ("id-b", 0),
    ]
    dbstatus.export(cfg, {}, force=True)
    assert json.loads((Path(cfg.status_dir) / "engine-a.json").read_text()) == left


def test_dbs_26_a_name_keyed_row_is_rekeyed_and_its_tombstone_keeps_the_body(iso, monkeypatch):
    cfg = _mode(iso, monkeypatch, "db")
    old, new = iso.name("bare"), iso.name("bare-old")
    _state(cfg, old, "Q: mine?")
    dbq.drain(cfg, "agent_status", out=io.StringIO())
    status.renamed(cfg, old, new)  # no mapping: the name is the only key
    status.renamed(cfg, old, new)  # a retried rename changes nothing
    assert len(dbq.pending(cfg, "agent_status")) == 2
    assert status.record(cfg, old) == {} and status.record(cfg, new)["reason"] == "Q: mine?"
    dbq.drain(cfg, "agent_status", out=io.StringIO())
    iso.write_id_record(old, "id-b")
    _state(cfg, old, "fresh")
    dbq.drain(cfg, "agent_status", out=io.StringIO())
    rows = _q(cfg, "SELECT ident, deleted, json_extract(body, '$.reason') FROM agent_status")
    assert sorted(rows) == sorted(
        [(new, 0, "Q: mine?"), (old, 1, "Q: mine?"), ("id-b", 0, "fresh")]
    )
    # The tombstone shares its mirror file with the live agent: the newest row owns the file.
    dbstatus.export(cfg, {}, force=True)
    assert json.loads((Path(cfg.status_dir) / f"{old}.json").read_text())["reason"] == "fresh"


def test_dbs_27_a_status_that_cannot_follow_never_fails_the_rename(iso, monkeypatch, capsys):
    cfg = _mode(iso, monkeypatch, "file")
    folder = Path(cfg.status_dir)
    folder.mkdir(parents=True, exist_ok=True)
    src, dst = folder / "old.json", folder / "new.json"
    status.renamed(cfg, "old", "new", "engine")  # no record at all
    assert list(folder.iterdir()) == []
    src.write_text("{")
    (folder / "engine.json").write_text("{")
    status.renamed(cfg, "old", "new", "engine")  # unreadable records stay as they are
    assert src.read_text() == "{" and not dst.exists()
    assert (folder / "engine.json").read_text() == "{"
    src.write_text(json.dumps(_rec("old", "engine-x")))
    dst.write_text("another agent's record")
    status.renamed(cfg, "old", "new")  # an occupied target is never clobbered
    assert src.exists() and dst.read_text() == "another agent's record"
    assert capsys.readouterr().err.count("; kept") == 2
    dst.unlink()
    status.renamed(cfg, "old", "new")
    assert json.loads(dst.read_text()) == _rec("new", "engine-x") and not src.exists()

    def broken(*a, **kw):
        raise OSError("disk")

    monkeypatch.setattr(status, "renamed", broken)
    rename._sweep_satellites(cfg, "old", "new")
    assert "the status record of old (disk)" in capsys.readouterr().err
    monkeypatch.undo()
    on = _on(iso, monkeypatch)
    monkeypatch.setattr(dbstatus, "rename", broken)
    status.renamed(on, "old", "new")
    assert "WARNING telemetry backend: disk" in capsys.readouterr().err


@pytest.mark.parametrize("replica", [True, False])
def test_dbs_28_a_queued_drop_beside_a_later_status_keeps_the_inbox(
    iso, monkeypatch, capsys, replica
):
    cfg = _on(iso, monkeypatch)
    if replica:
        db.init(cfg)
    gone, alive = iso.name("a-gone"), iso.name("b-alive")  # markers are read in this order
    _state(cfg, gone, "Q: stale?")
    status.drop(cfg, gone)
    _state(cfg, alive, "Q: open?")
    assert [r["session_name"] for r in dbstatus.records(cfg)] == [alive]
    (Path(cfg.status_dir) / f"{alive}.json").unlink()  # no mirror file to fall back to
    capsys.readouterr()
    rows = status.inbox_rows(cfg, World(cfg), show_all=True)
    assert [(r["who"], r["text"]) for r in rows] == [(alive, "open?")]
    assert "WARNING" not in capsys.readouterr().err
