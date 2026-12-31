"""DBBUS: append-only replay, exact local bytes, bounded import and cross-host reads."""

import contextlib
import io
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_db import _fake_ssh, _on_env, _primary_env, _q

from cct import bus, db, dbbus, dbq, jsonio, lifecycle
from cct.config import Config
from cct.errors import CctError


def _cfg(iso):
    iso.env["CCT_DB_STORES"] = "bus"
    iso.env["CCT_BUS"] = os.path.join(iso.cct_dir, "messages.jsonl")
    return Config.from_env(_primary_env(iso))


def _quiet(monkeypatch):
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)


def _row(text="hello", project="p"):
    return dict(
        ts="2026-11-10T22:00:00Z",
        **{
            "from": "a",
            "to": "b",
            "project": project,
            "priority": "normal",
            "kind": "send",
            "text": text,
        },
    )


def _log(cfg, text="hello"):
    bus.log_message(cfg, "a", "b", "p", "normal", "send", text)


def test_dbbus_01_migrate_preserves_audit_and_lifted_constraints(iso):
    _cfg(iso)
    cfg = Config.from_env({**_primary_env(iso), "CCT_DB_STORES": "orgs,bus"})
    db.init(cfg)
    org = db.make_op(cfg, "orgs", "add", {"org": "CCT"}, writer="tester")
    first = db.apply(cfg, [org])[0]
    assert first["outcome"] == "applied"
    con = db._connect_rw(db.primary_path(cfg))
    try:
        con.execute("DROP TABLE bus")
        con.execute("PRAGMA user_version = 6")
        con.execute("UPDATE meta SET value='6' WHERE key='schema'")
    finally:
        con.close()
    before = _q(cfg, "SELECT * FROM ops")
    inode = os.stat(db.primary_path(cfg)).st_ino
    db.init(cfg)
    assert _q(cfg, "PRAGMA user_version") == [(db.SCHEMA_VERSION,)]
    assert _q(cfg, "SELECT * FROM ops") == before
    assert os.stat(db.primary_path(cfg)).st_ino == inode
    assert _q(cfg, "SELECT org FROM orgs") == [("CCT",)]
    assert _q(cfg, "SELECT count(*) FROM bus") == [(0,)]
    op = dbbus.make_append(cfg, 0, json.dumps(_row()))
    assert db.apply(cfg, [op])[0]["seq"] > first["seq"]
    con = db._connect_rw(db.primary_path(cfg))
    try:
        for column in ("sender", "recipient", "kind", "project"):
            with pytest.raises(sqlite3.IntegrityError):
                con.execute(f"UPDATE bus SET {column} = 'drift'")  # noqa: S608 -- closed columns
    finally:
        con.close()
    assert db.snapshot_bytes(cfg).startswith(b"SQLite format 3")


@pytest.mark.parametrize(("enabled", "stores"), [("off", "bus"), ("on", "orgs"), ("on", "")])
def test_dbbus_02_off_uses_identical_local_bytes_and_no_queue(iso, monkeypatch, enabled, stores):
    cfg = Config.from_env({**iso.env, "CCT_DB": enabled, "CCT_DB_STORES": stores})
    monkeypatch.setattr(bus, "stamp", lambda: _row()["ts"])
    _log(cfg)
    assert Path(cfg.bus).read_bytes() == (json.dumps(_row()) + "\n").encode()
    assert not Path(cfg.db_queue_dir).exists() and not Path(cfg.db_dir).exists()


def test_dbbus_03_live_append_backfill_and_replay_are_one_event_each(iso, monkeypatch):
    cfg = _cfg(iso)
    _quiet(monkeypatch)
    monkeypatch.setattr(bus, "stamp", lambda: _row()["ts"])
    db.init(cfg)
    _log(cfg)
    _log(cfg)  # identical same-second messages are distinct physical events
    original = Path(cfg.bus).read_bytes()
    ops = [r["line"] for r in dbq.pending(cfg, "bus")]
    assert len(ops) == 2 and ops[0]["op_id"] != ops[1]["op_id"]
    assert [r["outcome"] for r in db.apply(cfg, ops)[:-1]] == ["applied", "applied"]
    assert [r["outcome"] for r in db.apply(cfg, ops)[:-1]] == ["found", "found"]
    assert dbq.drain(cfg, "bus") == 2
    for _ in range(2):
        assert dbbus.cmd_import(cfg, ["--apply"]) == 0
        queued = [r["line"] for r in dbq.pending(cfg, "bus")]
        assert [o["op_id"] for o in queued] == [o["op_id"] for o in ops]
        assert dbq.drain(cfg, "bus") == 2
    assert _q(cfg, "SELECT body FROM bus ORDER BY seq") == [(json.dumps(_row()),)] * 2
    assert _q(cfg, "SELECT count(*) FROM ops") == [(2,)]
    assert Path(cfg.bus).read_bytes() == original
    other = Config.from_env({**_primary_env(iso), "CCT_HOST": "another-host"})
    identical = dbbus.make_append(other, 0, ops[0]["args"]["body"])
    assert identical["op_id"] != ops[0]["op_id"]
    assert db.apply(cfg, [identical])[0]["outcome"] == "applied"
    assert _q(cfg, "SELECT count(*) FROM bus") == [(3,)]


@pytest.mark.parametrize(
    "fault",
    [
        "json",
        "scalar",
        "missing",
        "optional",
        "schema",
        "host",
        "source-type",
        "source",
        "offset-type",
        "negative",
        "identity",
        "body-type",
        "nan",
        "surrogate",
        "offset-big",
    ],
)
def test_dbbus_04_primary_refuses_bad_contracts_and_event_claims(iso, fault):
    cfg = _cfg(iso)
    db.init(cfg)
    rec = _row()
    if fault == "missing":
        rec.pop("text")
    if fault == "optional":
        rec["confirm"] = 1
    if fault == "schema":
        rec["schema"] = 999
    if fault == "nan":
        rec["bad"] = float("nan")
    if fault == "surrogate":
        rec["from"] = chr(0xD800)
    body = {"json": "{", "scalar": "[]"}.get(fault, json.dumps(rec))
    op = dbbus.make_append(cfg, 0, body)
    if fault == "host":
        op["host"] = ""
    if fault == "source-type":
        op["args"]["source"] = 2
    if fault == "source":
        op["args"]["source"] = "relative"
    if fault == "offset-type":
        op["args"]["offset"] = True
    if fault == "negative":
        op["args"]["offset"] = -1
    if fault == "offset-big":
        op["args"]["offset"] = 1 << 64
    if fault == "identity":
        op["op_id"] = "f" * 32
    if fault == "body-type":
        op["args"]["body"] = []
    assert db.apply(cfg, [op])[0]["outcome"] == "refused"
    assert _q(cfg, "SELECT count(*) FROM bus") == [(0,)]


def test_dbbus_05_import_is_preview_first_bounded_and_preserves_extensions(
    iso, monkeypatch, capsys
):
    cfg = _cfg(iso)
    _quiet(monkeypatch)
    monkeypatch.setattr(dbq, "BATCH", 2)
    text = json.dumps(_row() | {"extension": {"untouched": [1, 2]}}) + "\n"
    Path(cfg.bus).parent.mkdir(parents=True, exist_ok=True)
    Path(cfg.bus).write_text("\n" + text * 3)
    for args in ([], ["--dry-run"]):
        assert dbbus.cmd_import(cfg, args) == 0
        out = capsys.readouterr().out
        assert "dry run" in out and "carrying unknown keys verbatim: extension" in out
        assert not Path(cfg.db_queue_dir).exists() and not Path(cfg.db_dir).exists()
    dbbus.cmd_import(cfg, ["--apply"])
    assert len(dbq.pending(cfg, "bus")) == 3
    db.init(cfg)
    dbq.drain(cfg, "bus")
    assert _q(cfg, "SELECT body FROM bus ORDER BY seq") == [(text[:-1],)] * 3
    assert Path(cfg.bus).read_text() == "\n" + text * 3
    empty = Path(iso.state_dir, "empty-bus")
    empty.touch()
    assert dbbus.cmd_import(cfg, [str(empty), "--apply"]) == 0


@pytest.mark.parametrize("bad", [b'{"torn":', b"\xff\n", b"null\n", b"{bad}\n"])
def test_dbbus_06_import_validates_all_before_queueing(iso, bad):
    cfg = _cfg(iso)
    Path(cfg.bus).parent.mkdir(parents=True, exist_ok=True)
    Path(cfg.bus).write_bytes((json.dumps(_row()) + "\n").encode() + bad)
    with pytest.raises(CctError, match=r"incomplete last line|nothing queued"):
        dbbus.cmd_import(cfg, ["--apply"])
    assert not Path(cfg.db_queue_dir).exists()


def test_dbbus_07_cli_usage_and_missing_source_are_refusals(iso):
    _cfg(iso)
    env = _primary_env(iso)
    for args in (
        [],
        ["other"],
        ["import", "--bad"],
        ["import", "a", "b"],
        ["import", "--apply", "--dry-run"],
        ["import", "missing"],
    ):
        iso.run("bus", *args, env=env, check=1)
    iso.run("bus", "import", env={**env, "CCT_DB_STORES": "orgs"}, check=1)
    iso.run("bus", "import", env={**env, "CCT_DB": "off"}, check=1)
    hot = Path(iso.env["CCT_BUS"])
    hot.parent.mkdir(parents=True, exist_ok=True)
    hot.write_text(json.dumps(_row()) + "\n")
    assert "dry run" in iso.run("bus", "import", env=env, check=0).stdout


@pytest.mark.parametrize("failure", ["open", "wake", "cct"])
def test_dbbus_08_queue_failure_never_undoes_local_append(iso, monkeypatch, capsys, failure):
    cfg = _cfg(iso)

    def fail(*a):
        raise CctError("queue refused") if failure == "cct" else OSError("disk/wake failed")

    if failure == "wake":
        monkeypatch.setattr(lifecycle, "_spawn_detached", fail)
    else:
        monkeypatch.setattr(dbq, "write_queued", fail)
    _log(cfg)
    assert json.loads(Path(cfg.bus).read_text())["text"] == "hello"
    assert "local record kept; DB queue failed" in capsys.readouterr().err
    if failure == "wake":
        assert len(dbq.pending(cfg, "bus")) == 1


def test_dbbus_09_tail_offsets_cross_chunks_and_local_read_never_bootstraps(iso, monkeypatch):
    cfg = _cfg(iso)
    _quiet(monkeypatch)
    monkeypatch.setattr(dbbus, "CHUNK", 32)
    rec = json.dumps(_row("x" * 150))
    raw = f"7\n{rec}\n\n{{bad}}\n{rec}\n".encode()
    Path(cfg.bus).parent.mkdir(parents=True, exist_ok=True)
    Path(cfg.bus).write_bytes(raw)
    rows = list(dbbus.tail(cfg.bus))
    assert rows[-1] == (0, "7")
    assert rows[0] == (len(raw) - len(rec) - 1, rec)
    local = Config.from_env(_on_env(iso))
    monkeypatch.setattr(db, "pull", lambda *a, **kw: pytest.fail("read attempted network"))
    assert len(dbbus.recent(local, 10)) == 2
    assert dbbus.recent(local, 0) == []
    with pytest.raises(CctError, match="no local replica"):
        db.open_read(local, bootstrap=False)
    Path(cfg.bus).write_bytes(b"\n")
    assert dbbus.recent(local, 3) == []
    Path(cfg.bus).unlink()
    assert list(dbbus.tail(cfg.bus)) == []


def test_dbbus_10_union_hot_overlay_old_local_rows_and_stale_replica(iso, monkeypatch, capsys):
    cfg = _cfg(iso)
    _quiet(monkeypatch)
    db.init(cfg)
    _log(cfg, "local-old")
    dbq.drain(cfg, "bus")
    other = Config.from_env({**_primary_env(iso), "CCT_HOST": "another-host"})
    remote = [
        dbbus.make_append(other, i, json.dumps(_row(f"remote-{i}", "elsewhere"))) for i in range(3)
    ]
    db.apply(cfg, remote)
    assert [r["text"] for r in dbbus.recent(cfg, 1)] == ["remote-2"]
    assert dbbus.recent(cfg, 1)[0]["bus_host"] == "another-host"
    _log(cfg, "local-pending")
    assert [r["text"] for r in dbbus.recent(cfg, 2)] == ["remote-2", "local-pending"]
    assert [r["text"] for r in dbbus.recent(cfg, 10, "p")] == ["local-old", "local-pending"]
    assert len(dbbus.recent(cfg, 10, "elsewhere")) == 3
    local = Config.from_env(_on_env(iso))
    snapshot = db.snapshot_bytes(cfg)
    db.install_replica(local, snapshot, db.snapshot_header(cfg, snapshot), out=io.StringIO())
    meta = Path(local.db_dir, "replica.meta.json")
    meta.write_text(json.dumps(json.loads(meta.read_text()) | {"pulled_at": 1}))
    assert dbbus.recent(local, 1)[0]["text"] == "local-pending"
    assert "cct db pull" in capsys.readouterr().err
    out = io.StringIO()
    from cct import peek

    peek.log(local, None, n=2, as_json=True, out=out)
    assert len(json.loads(out.getvalue())) == 2


def test_dbbus_11_a_real_send_keeps_delivery_with_an_unreachable_primary(iso):
    _cfg(iso)
    ssh = _fake_ssh(iso, dead=("db-primary",))
    env = _on_env(iso, ssh)
    target = iso.name("recipient")
    iso.run(target, "--detach", check=0)
    iso.wait_ready(target)
    iso.run("send", target, "DB outage delivery", env=env, check=0)
    assert any(
        r["text"].endswith("DB outage delivery")
        for r in iso.dummy_received(iso.read_mapping(target)["uuid"])
    )
    cfg = Config.from_env(env)
    assert any(
        r["line"]["args"]["body"].find("DB outage delivery") >= 0 for r in dbq.pending(cfg, "bus")
    )
    with contextlib.suppress(CctError):
        dbq.drain(cfg, "bus")
    assert dbq.pending(cfg, "bus")


def test_dbbus_13_remote_drain_does_not_snapshot_or_export_other_stores(iso, monkeypatch):
    primary = _cfg(iso)
    db.init(primary)
    ssh = _fake_ssh(iso)
    local = Config.from_env(_on_env(iso, ssh))
    _quiet(monkeypatch)
    _log(local, "queue and ship")
    assert dbq.drain(local, "bus") == 1
    hop = json.loads(Path(iso.db_hop_log).read_text())
    assert "db apply" in hop["cmd"] and "--snapshot" not in hop["cmd"]
    assert not Path(db.replica_path(local)).exists()
    assert not Path(primary.db_dir, "primary.meta.json").exists()
    assert _q(primary, "SELECT json_extract(body, '$.text') FROM bus") == [("queue and ship",)]


def test_dbbus_14_malformed_complete_lines_need_explicit_acknowledgment(iso, monkeypatch, capsys):
    cfg = _cfg(iso)
    _quiet(monkeypatch)
    path = Path(cfg.bus)
    path.parent.mkdir(parents=True, exist_ok=True)  # the sandbox already made the state dir
    first, last = json.dumps(_row("before")), json.dumps(_row("after"))
    path.write_text(f"{first}\ncorrupt\n{last}\n")
    assert dbbus.cmd_import(cfg, ["--skip-invalid", "--dry-run"]) == 0
    seen = capsys.readouterr()
    assert "2 record(s)" in seen.out and f"SKIP byte {len(first) + 1}" in seen.err
    assert not Path(cfg.db_queue_dir).exists()
    dbbus.cmd_import(cfg, ["--skip-invalid", "--apply"])
    assert [r["line"]["args"]["body"] for r in dbq.pending(cfg, "bus")] == [first, last]
    with path.open("a") as fh:
        fh.write("partial without newline")
    with pytest.raises(CctError, match="incomplete last line"):
        dbbus.cmd_import(cfg, ["--skip-invalid", "--apply"])
    assert len(dbq.pending(cfg, "bus")) == 2


def test_dbbus_15_offset_is_the_actual_append_position_even_with_an_old_writer(iso, monkeypatch):
    cfg = _cfg(iso)
    path = Path(cfg.bus)
    old_line = (json.dumps(_row("legacy write")) + "\n").encode()

    @contextlib.contextmanager
    def mixed_writer(p, mode):
        with open(p, mode) as fh:

            def write(data):
                # An old writer releases its flock before its close flush (D8).
                with open(p, "ab") as old:
                    old.write(old_line)
                return fh.write(data)

            yield SimpleNamespace(
                write=write,
                fileno=fh.fileno,
                flush=fh.flush,
                tell=fh.tell,
                seek=fh.seek,
            )

    monkeypatch.setattr(jsonio, "open", mixed_writer, raising=False)
    offset, body = jsonio.append_jsonl_at(str(path), _row("mirrored write"))
    assert offset == len(old_line)
    assert path.read_bytes()[offset:] == (body + "\n").encode()


def test_dbbus_16_store_rollback_leaves_queue_pending(iso, monkeypatch):
    cfg = _cfg(iso)
    _quiet(monkeypatch)
    db.init(cfg)
    _log(cfg)
    off = Config.from_env({**_primary_env(iso), "CCT_DB_STORES": "orgs"})
    before = dbq.pending(cfg, "bus")
    assert len(before) == 1
    assert dbq.drain(off, "bus") == 0
    with pytest.raises(CctError, match="store bus is off"):
        db.apply(off, [before[0]["line"]])
    assert dbq.pending(cfg, "bus") == before
    assert _q(cfg, "SELECT count(*) FROM bus") == [(0,)]
    assert dbq.drain(cfg, "bus") == 1
