"""DBCOMPACT: the one-time single-copy compaction is lossless, proven, backed up and resumable."""

# ruff: noqa: F811 -- the `setup` fixture is imported and then requested by name
import contextlib
import io
import json
import os
import sqlite3
import time
import types
from pathlib import Path

import pytest
from test_db import _fake_ssh, _hops, _lcfg, _seed
from test_dbrows import _content
from test_dbsingle import _fixture, _set
from test_transcriptbackup import setup  # noqa: F401 -- the fixture

from cct import bus, db, dbcli, dbcompact, dbq, lifecycle
from cct import transcriptbackup as tb
from cct.config import Config
from cct.errors import CctError

VER = ("sha256", "size", "mtime")


def _cfg(setup, iso):
    env = {**iso.env, "CCT_DB_STORES": "transcripts,bus"}
    env["CCT_BUS"] = os.path.join(iso.cct_dir, "messages.jsonl")
    return Config.from_env(env)


def _rows(cfg, sql, *a):
    con = sqlite3.connect(db.primary_path(cfg))
    try:
        return con.execute(sql, a).fetchall()
    finally:
        con.close()


def _exec(cfg, sql, *a):
    con = sqlite3.connect(db.primary_path(cfg))
    try:
        con.execute(sql, a)
        con.commit()
    finally:
        con.close()


def _args(cfg):
    return dict(_rows(cfg, "SELECT seq, args FROM ops"))


def _build(setup, iso, monkeypatch):
    """Bus messages and transcript versions written by the CURRENT code (pointer form)."""
    cfg = _cfg(setup, iso)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)
    monkeypatch.setattr(bus, "stamp", lambda: "2026-11-10T22:00:00Z")
    for i in range(4):
        bus.log_message(cfg, "a", "b", "p", "normal", "send", f"message {i} " + "x" * 200)
    db.apply(cfg, [r["line"] for r in dbq.pending(cfg, "bus")])
    for lp, n in (("/p/a.jsonl", 4), ("/p/b.jsonl", 1), ("/p/c.jsonl", 2)):
        for k in range(n):
            op = db.make_op(
                cfg,
                tb.STORE,
                "set",
                {"record": {**_fixture(), "local_path": lp, "size": k, "mtime": float(k)}},
                writer="t",
            )
            assert db.apply(cfg, [op])[0]["outcome"] == "applied"
    return cfg


def _uncompact(cfg, keep=()):
    """Rewrite pointer ops into the FULL args code older than the single-copy change stored."""
    con = db._connect_rw(db.primary_path(cfg))
    try:
        con.row_factory = None
        for (seq,) in con.execute("SELECT seq FROM ops WHERE args LIKE '%\"_ref\"%'").fetchall():
            if seq in keep:
                continue
            full = db.op_args(con, seq)
            con.execute("UPDATE ops SET args = ? WHERE seq = ?", (json.dumps(full), seq))
    finally:
        con.close()


def test_dbc_01_old_ops_are_rewritten_to_pointers_losslessly(setup, iso, monkeypatch, tmp_path):
    cfg = _build(setup, iso, monkeypatch)
    monkeypatch.chdir(tmp_path)  # a backup without a folder must not land in the checkout
    want = _args(cfg)
    assert all('"_ref"' in a for a in want.values())
    keep = {8}  # the NEWEST op of a chain is already a pointer (a mixed, real-world chain)
    _uncompact(cfg, keep=keep)
    full = _args(cfg)
    assert full != want
    # one chain whose row is NOT its last op's record stays untouched (never guess)
    _exec(
        cfg,
        "UPDATE transcripts SET body = json_set(body, '$.mtime', 99) WHERE local_path = ?",
        "/p/b.jsonl",
    )
    _exec(cfg, "UPDATE transcripts SET seq = 10 WHERE local_path = '/p/c.jsonl'")  # not the last op
    # a bus op whose args are not exactly its row, and odd transcripts ops, are never touched
    _exec(cfg, "UPDATE ops SET args = json_set(args, '$.extra', 1) WHERE seq = 2")
    _exec(
        cfg,
        "INSERT INTO ops(op_id, store, op, args, writer, host, writer_t, applied_at, outcome) "
        "VALUES ('odd', 'transcripts', 'set', '{\"prev_seq\": \"x\"}', 'w', 'h', 0, 0, 'applied')",
    )
    full = _args(cfg)
    untouched = {2, 9, 10, 11, 12}
    before_rows = {t: _rows(cfg, f"SELECT * FROM {t} ORDER BY 1") for t in ("bus", "transcripts")}  # noqa: S608
    before_size = os.path.getsize(db.primary_path(cfg))
    # dry-run: reports, writes nothing
    dry = dbcompact.compact(cfg)
    assert dry["ops"] > 0 and dry["skipped_chains"] == 2 and dry["projected_size"] < dry["size"]
    assert os.path.getsize(db.primary_path(cfg)) == before_size and _args(cfg) == full
    # apply
    with pytest.raises(CctError, match="--backup-dir"):  # never without a place for the copy
        dbcompact.compact(cfg, apply=True)
    res = dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path))
    assert res["ops"] == dry["ops"] and res["new_size"] < before_size
    now = _args(cfg)
    assert now == {**want, **{k: full[k] for k in untouched}}  # the pointer form new code writes
    assert {t: _rows(cfg, f"SELECT * FROM {t} ORDER BY 1") for t in before_rows} == before_rows  # noqa: S608
    assert _rows(cfg, "SELECT COUNT(*) FROM ops")[0][0] == len(want) + 1  # nothing deleted
    with contextlib.closing(db.open_read(cfg)) as con:
        assert db.lost_versions(con, cfg) == []
        assert db.epoch(con) != ""
    # the backup is a real, intact copy of the OLD state
    bk = Path(res["backup"])
    assert bk.name == "primary.sqlite" and bk.parent.name.startswith("pre-compact-")
    c = sqlite3.connect(bk)
    assert c.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert dict(c.execute("SELECT seq, args FROM ops").fetchall()) == full
    c.close()
    # a second run has nothing to do and does not re-stamp (replicas are not forced again)
    ep = _rows(cfg, "SELECT value FROM meta WHERE key = 'compact_epoch'")
    again = dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path))
    assert again["ops"] == 0
    assert _rows(cfg, "SELECT value FROM meta WHERE key = 'compact_epoch'") == ep


def test_dbc_02_the_proof_matches_op_args_and_a_lossy_change_rolls_back(
    setup, iso, monkeypatch, tmp_path
):
    cfg = _build(setup, iso, monkeypatch)
    with contextlib.closing(db.open_read(cfg)) as con:
        mine = dbcompact.resolved_hashes(con)
        import hashlib

        for seq in mine:  # independent of db.op_args, yet the same answer
            h = hashlib.sha256(dbcompact._canon(db.op_args(con, seq)).encode()).hexdigest()
            assert h == mine[seq]
    _uncompact(cfg)
    full = _args(cfg)
    real = dbcompact.plan

    def lossy(con):
        changes, stats = real(con)
        bus_seq = next(s for s, a in full.items() if '"body"' in a and '"source"' in a)
        changes[bus_seq] = json.dumps({"_ref": "transcripts"})  # resolves to something else
        return changes, stats

    monkeypatch.setattr(dbcompact, "plan", lossy)
    with pytest.raises(CctError, match="NOT lossless"):
        dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path))
    assert _args(cfg) == full  # rolled back: the old state, no epoch
    assert _rows(cfg, "SELECT COUNT(*) FROM meta WHERE key = 'compact_epoch'")[0][0] == 0
    # a change to a non-args column or a table row is caught too
    monkeypatch.setattr(dbcompact, "plan", real)
    ticks: list[int] = []
    monkeypatch.setattr(
        dbcompact, "_ops_other", lambda con, upto=None: (ticks.append(1) or len(ticks), "x")
    )
    with pytest.raises(CctError, match="NOT lossless"):
        dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path))
    before = {
        "resolved": {1: "a", 2: "b"},
        "tables": {"t": (1, "h"), "u": (1, "h"), "g": (1, "h")},
        "rows": {"t": {b"1"}, "u": {b"1"}, "g": {b"1"}},
        "ops_other": (1, "h"),
    }
    after = {
        "resolved": {1: "a", 2: "x", **dict.fromkeys(range(3, 12), "y")},
        "tables": {"t": (2, "h"), "u": (1, "z"), "g": (2, "i")},
        "rows": {"t": {b"2"}, "u": {b"2"}, "g": {b"1", b"2"}},
        "ops_other": (1, "z"),
    }
    bad, notes = dbcompact.diff(before, after)
    assert any("op 2" in b for b in bad)
    # EVERY differing table is reported, not just the first; a table that only gained rows is a note
    assert any(b.startswith("table t:") for b in bad) and any(b.startswith("table u:") for b in bad)
    assert not any("table g" in b for b in bad) and notes == [
        "table g: gained 1 row(s) written during the run"
    ]
    assert any("other than args" in b for b in bad)
    many = dict.fromkeys(range(20), "a")
    bad, _ = dbcompact.diff(
        {**before, "resolved": many}, {**before, "resolved": dict.fromkeys(many, "b")}
    )
    assert "... and 15 more ops differ" in bad


def test_dbc_03_step_zero_backup_failures_abort_before_any_write(setup, iso, monkeypatch, tmp_path):
    cfg = _build(setup, iso, monkeypatch)
    _uncompact(cfg)
    full = _args(cfg)
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(CctError, match="cannot write the backup"):
        dbcompact.compact(cfg, apply=True, backup_root=str(blocker))
    monkeypatch.setattr(dbcompact.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=0))
    with pytest.raises(CctError, match="not enough free space"):
        dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path / "a"))
    monkeypatch.undo()
    real = sqlite3.connect

    class Bad:
        def __init__(self, con):
            self.con = con

        def execute(self, sql):  # only the integrity_check is ever asked of the backup copy
            assert "integrity_check" in sql
            return types.SimpleNamespace(fetchall=lambda: [("row 1 broken",)])

        def close(self):
            self.con.close()

    def fake(path, *a, **k):
        con = real(path, *a, **k)
        return Bad(con) if "mode=ro" in str(path) and "pre-compact" in str(path) else con

    monkeypatch.setattr(sqlite3, "connect", fake)
    with pytest.raises(CctError, match="failed integrity_check"):
        dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path / "b"))
    monkeypatch.undo()
    assert _args(cfg) == full  # nothing was written to the primary
    # same-day backups never overwrite each other
    first = dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path / "c"))
    _uncompact(cfg)
    second = dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path / "c"))
    assert first["backup"] != second["backup"] and os.path.isfile(second["backup"])


def test_dbc_04_post_commit_checks_report_and_point_to_the_backup(
    setup, iso, monkeypatch, tmp_path
):
    cfg = _build(setup, iso, monkeypatch)
    _uncompact(cfg)
    monkeypatch.setattr(db, "lost_versions", lambda con, cfg=None: [1])
    with pytest.raises(CctError, match="lost versions"):
        dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path))
    monkeypatch.undo()
    _uncompact(cfg)
    real = dbcompact.snapshot_proof
    calls = []

    def tamper(con, upto=None):
        calls.append(1)
        out = real(con, upto)
        if len(calls) == 3:  # the one after VACUUM
            out["resolved"][1] = "changed"
        return out

    monkeypatch.setattr(dbcompact, "snapshot_proof", tamper)
    with pytest.raises(CctError, match=r"AFTER VACUUM the proof found.*loses nothing"):
        dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path / "d"))


def test_dbc_05_cli_and_primary_only(setup, iso, monkeypatch, tmp_path, capsys):
    cfg = _build(setup, iso, monkeypatch)
    _uncompact(cfg)
    assert dbcli.cmd_db(cfg, ["compact"]) == 0  # no flag = dry-run
    err = capsys.readouterr().err
    assert "would rewrite" in err and "nothing written" in err
    assert dbcli.cmd_db(cfg, ["compact", "--apply", "--backup-dir", str(tmp_path)]) == 0
    err = capsys.readouterr().err
    assert "rewrote" in err and "lossless proof" in err and str(tmp_path) in err
    for bad in (["compact", "x"], ["compact", "--apply", "--dry-run"]):
        with pytest.raises(CctError, match="--dry-run or --apply"):
            dbcli.cmd_db(cfg, bad)
    replica = Config.from_env({**iso.env, "CCT_DB_PRIMARY": "somewhere", "CCT_HOST": "r"})
    with pytest.raises(CctError, match="compact: this host is not the DB primary"):
        dbcompact.compact(replica)
    gone = Config.from_env({**iso.env, "CCT_DIR": str(tmp_path / "nothing")})
    with pytest.raises(CctError, match="compact: no primary at"):
        dbcompact.compact(gone)


def test_dbc_06_a_compacted_primary_makes_each_replica_do_one_full_pull(iso, monkeypatch):
    iso.env["CCT_DB_STORES"] = "orgs,transcripts"
    pcfg = _seed(iso, A=["f"])
    lcfg = _lcfg(iso, _fake_ssh(iso))
    _set(pcfg, host=pcfg.host_label, mtime=1.0)
    _set(pcfg, host=pcfg.host_label, mtime=2.0)
    _uncompact(pcfg)
    db.pull(lcfg, out=io.StringIO())
    assert db.replica_meta(lcfg)["last_pull"]["mode"] == "full"
    db.pull(lcfg, out=io.StringIO())  # nothing compacted yet: rows
    assert db.replica_meta(lcfg)["last_pull"]["mode"] == "rows"
    dbcompact.compact(pcfg, apply=True, backup_root=str(Path(iso.cct_dir) / "bk"))
    db.pull(lcfg, out=io.StringIO())
    assert db.replica_meta(lcfg)["last_pull"]["mode"] == "full"  # epoch differs: re-based
    assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))
    db.pull(lcfg, out=io.StringIO())
    assert db.replica_meta(lcfg)["last_pull"]["mode"] == "rows"  # and back to deltas
    assert time.time() > 0 and _hops(iso)


def _after_vacuum(monkeypatch, mutate):
    """Run `mutate(cfg)` against the primary exactly between VACUUM and the second proof."""
    real = dbcompact.snapshot_proof
    calls = []

    def hooked(con, upto=None):
        calls.append(1)
        if len(calls) == 3:
            mutate()
        return real(con, upto)

    monkeypatch.setattr(dbcompact, "snapshot_proof", hooked)


def test_dbc_07_litestream_and_new_writes_do_not_fail_the_proof(setup, iso, monkeypatch, tmp_path):
    cfg = _build(setup, iso, monkeypatch)
    _exec(cfg, "CREATE TABLE _litestream_seq (id INTEGER PRIMARY KEY, seq INTEGER)")
    _exec(cfg, "INSERT INTO _litestream_seq VALUES (1, 1)")
    _uncompact(cfg)

    def writes():
        _exec(cfg, "UPDATE _litestream_seq SET seq = seq + 1")  # litestream's own counter
        for i in range(3):  # new bus/transcripts writes landing after the VACUUM
            bus.log_message(cfg, "a", "b", "p", "normal", "send", f"late {i}")
        db.apply(cfg, [r["line"] for r in dbq.pending(cfg, "bus")])

    _after_vacuum(monkeypatch, writes)
    res = dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path))
    assert res["ops"] > 0 and any("table bus: gained 3" in n for n in res["notes"])
    assert not any("litestream" in n for n in res["notes"])
    assert _rows(cfg, "SELECT seq FROM _litestream_seq") == [(2,)]
    # the litestream table is outside the proof in the exact, pre-commit pass as well
    with contextlib.closing(db.open_read(cfg)) as con:
        assert "_litestream_seq" not in dbcompact._proof_tables(con)


@pytest.mark.parametrize("with_writes", [True, False])
def test_dbc_08_a_real_loss_lists_every_table_and_warns_before_any_restore(
    setup, iso, monkeypatch, tmp_path, with_writes
):
    cfg = _build(setup, iso, monkeypatch)
    _uncompact(cfg)

    def go():
        con = sqlite3.connect(db.primary_path(cfg))
        con.execute("DELETE FROM bus WHERE seq = 1")
        con.execute("DELETE FROM transcripts WHERE local_path = '/p/b.jsonl'")
        con.commit()
        con.close()
        if with_writes:
            bus.log_message(cfg, "a", "b", "p", "normal", "send", "late")
            db.apply(cfg, [r["line"] for r in dbq.pending(cfg, "bus")])

    _after_vacuum(monkeypatch, go)
    with pytest.raises(CctError) as e:
        dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path))
    msg = str(e.value)
    assert "table bus:" in msg and "table transcripts:" in msg  # ALL of them, not the first
    if with_writes:  # a restore would throw the new writes away, and it says so
        assert "would LOSE them" in msg and "read-only first" in msg and "loses nothing" not in msg
    else:
        assert "no writes happened meanwhile" in msg and "loses nothing" in msg


def test_dbc_09_a_failed_integrity_check_after_vacuum_is_reported(
    setup, iso, monkeypatch, tmp_path
):
    cfg = _build(setup, iso, monkeypatch)
    _uncompact(cfg)
    monkeypatch.setattr(dbcompact, "_integrity", lambda con: [("page 7 is broken",)])
    with pytest.raises(CctError, match=r"integrity_check failed after VACUUM.*loses nothing"):
        dbcompact.compact(cfg, apply=True, backup_root=str(tmp_path))
