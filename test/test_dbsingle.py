"""DBSINGLE: bus and transcripts keep ONE copy of their payload (the projection row), the op keeps
a pointer; every version stays recoverable and every reader is unchanged."""

import json
import os
import time
from pathlib import Path

import pytest
from test_db import _q
from test_dbbus import _cfg as _bus_cfg
from test_dbbus import _log, _quiet
from test_transcriptbackup import setup  # noqa: F401 -- the fixture

from cct import bus, db, dbarchive, dbcli, dbq
from cct import transcriptbackup as tb
from cct.errors import EXIT_FAILED, CctError

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _fixture():
    return json.loads((Path(REPO) / "contracts/fixtures/transcript-index.json").read_text())


def _set(cfg, **changes):
    op = db.make_op(cfg, tb.STORE, "set", {"record": {**_fixture(), **changes}}, writer="t")
    assert db.apply(cfg, [op])[0]["outcome"] == "applied"
    return op


def _op_row(cfg, seq):
    return _q(cfg, f"SELECT args FROM ops WHERE seq = {seq}")[0][0]  # noqa: S608 -- test int


def _resolve(cfg, seq):
    import contextlib

    with contextlib.closing(db.open_read(cfg)) as con:
        return db.op_args(con, seq)


def test_dbsingle_01_bus_body_is_stored_once_and_the_op_still_resolves(iso, monkeypatch):
    cfg = _bus_cfg(iso)
    _quiet(monkeypatch)
    monkeypatch.setattr(bus, "stamp", lambda: "2026-11-10T22:00:00Z")
    db.init(cfg)
    _log(cfg, "x" * 500)
    ops = [r["line"] for r in dbq.pending(cfg, "bus")]
    want = dict(ops[0]["args"])
    db.apply(cfg, ops)
    body = _q(cfg, "SELECT body FROM bus")[0][0]
    assert body == want["body"]  # the projection is unchanged
    stored = _op_row(cfg, 1)
    assert "xxxx" not in stored and json.loads(stored) == {"_ref": "bus"}  # no second copy
    assert _resolve(cfg, 1) == want  # replay/restore view: the same args as written
    with pytest.raises(CctError, match="no live \\(archives not searched\\) op"):
        _resolve(cfg, 99)


def test_dbsingle_02_a_refused_bus_op_keeps_its_full_args(iso, monkeypatch):
    cfg = _bus_cfg(iso)
    _quiet(monkeypatch)
    monkeypatch.setattr(bus, "stamp", lambda: "2026-11-10T22:00:00Z")
    db.init(cfg)
    _log(cfg, "y" * 300)
    op = [r["line"] for r in dbq.pending(cfg, "bus")][0]
    op["op_id"] = "0" * 32  # not the event id: the handler refuses
    assert db.apply(cfg, [op])[0]["outcome"] == db.REFUSED
    assert "yyyy" in _op_row(cfg, 1) and _resolve(cfg, 1) == op["args"]


def test_dbsingle_03_every_transcript_version_is_kept_exactly_once(setup):  # noqa: F811
    cfg = setup
    v = [_fixture(), {**_fixture(), "sha256": "b" * 64, "size": 9}, {**_fixture(), "mtime": 77}]
    _set(cfg, **{k: v[0][k] for k in ("sha256", "size", "mtime")})
    _set(cfg, **{k: v[1][k] for k in ("sha256", "size", "mtime")})
    _set(cfg, **{k: v[2][k] for k in ("sha256", "size", "mtime")})
    args = [json.loads(_op_row(cfg, s)) for s in (1, 2, 3)]
    assert args[0] == {"_ref": "transcripts"}  # first set: nothing to preserve
    assert args[1]["prev_seq"] == 1 and args[2]["prev_seq"] == 2  # each keeps what it replaced
    assert [_resolve(cfg, s)["record"] for s in (1, 2, 3)] == v  # all three versions recoverable
    assert tb.records(cfg) == [v[2]]  # the reader is unchanged
    # the current record exists once: the row, not any op
    cur = json.dumps(v[2])
    assert cur not in _op_row(cfg, 3) and _q(cfg, "SELECT body FROM transcripts")[0][0] == cur
    # a superseded op whose successor is archived cannot be resolved from the live file
    con = db._connect_rw(db.primary_path(cfg))
    try:
        con.execute("DELETE FROM ops WHERE seq = 2")
        con.execute("UPDATE ops SET args = ? WHERE seq = 3", (json.dumps({"_ref": "transcripts"}),))
    finally:
        con.close()
    with pytest.raises(CctError, match="LOST"):
        _resolve(cfg, 1)


def test_dbsingle_04_old_full_args_stay_readable_and_are_not_copied_again(setup):  # noqa: F811
    cfg = setup
    old = db.make_op(cfg, tb.STORE, "set", {"record": _fixture()}, writer="t")
    db.apply(cfg, [old])
    con = db._connect_rw(db.primary_path(cfg))
    try:  # make op 1 look like one written before this change: full args
        con.execute("UPDATE ops SET args = ? WHERE seq = 1", (json.dumps(old["args"]),))
    finally:
        con.close()
    assert _resolve(cfg, 1) == old["args"]  # full args pass through
    _set(cfg, mtime=5)
    new = json.loads(_op_row(cfg, 2))
    assert new == {"_ref": "transcripts"}  # op 1 still holds the old record: no second copy
    assert _resolve(cfg, 1) == old["args"]


def test_dbsingle_05_schema_is_bumped_so_older_code_refuses_the_db(setup):  # noqa: F811
    """Old code overwrites a transcripts row without keeping the replaced version: it must be
    stopped by _forward_refuse. Schema 9 added no DDL (the number IS the guard); 10 added
    org_fleets.parent/kind (sub-fleets) and 11 the spawned_by field; both keep that guard."""
    assert db.SCHEMA_VERSION == 11
    assert _q(setup, "PRAGMA user_version") == [(11,)]
    with pytest.raises(CctError, match="Upgrade cct"):
        db._forward_refuse(db.SCHEMA_VERSION + 1, "x")


def _old_code_overwrite(cfg, **changes):
    """What code older than schema 9 does for a set: new row, full args, no `prev`."""
    rec = {**_fixture(), **changes}
    op = db.make_op(cfg, tb.STORE, "set", {"record": rec}, writer="t")
    con = db._connect_rw(db.primary_path(cfg))
    try:
        seq = con.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM ops").fetchone()[0]
        con.execute(
            "INSERT INTO ops(seq, op_id, store, op, args, writer, host, writer_t, applied_at, "
            "outcome) VALUES (?, ?, 'transcripts', 'set', ?, 't', 'sandbox', 0, 0, 'applied')",
            (seq, op["op_id"], json.dumps(op["args"])),
        )
        con.execute(
            "UPDATE transcripts SET body = ?, seq = ?", (json.dumps(rec), seq)
        )  # the ONE row of the fixture key
    finally:
        con.close()


def test_dbsingle_06_doctor_refs_is_loud_for_a_lost_version_and_names_it(setup, capsys):  # noqa: F811
    cfg = setup
    _set(cfg, mtime=1)
    _set(cfg, mtime=2)  # op 2 = pointer; its record lives in the row
    assert dbcli.cmd_db(cfg, ["doctor", "--refs"]) == 0
    assert "every pointer op still has its record" in capsys.readouterr().out
    _old_code_overwrite(cfg, mtime=3)  # old code replaces the row: v2 is now nowhere
    assert dbcli.cmd_db(cfg, ["doctor", "--refs"]) == EXIT_FAILED
    err = capsys.readouterr().err
    assert "1 transcript version(s) LOST" in err and "[2]" in err
    with pytest.raises(CctError, match="LOST: transcript op 2"):
        _resolve(cfg, 2)  # a real loss says LOST, not 'archived'
    with pytest.raises(CctError, match="usage"):
        dbcli.cmd_db(cfg, ["doctor", "--refs", "extra"])


def test_dbsingle_07_op_args_follows_ops_into_the_archive_files(setup):  # noqa: F811
    cfg = setup
    vs = [{"mtime": m} for m in (1, 2, 3, 4)]
    for v in vs:
        _set(cfg, **v)
    con = db._connect_rw(db.primary_path(cfg))
    try:  # ops 2 and 3 are old, 1 and 4 recent: 2 and 3 (unreferenced) move to the archive
        con.execute("UPDATE ops SET applied_at = ?", (time.time(),))
        con.execute("UPDATE ops SET applied_at = 1 WHERE seq IN (2, 3)")
    finally:
        con.close()
    assert dbarchive.archive(cfg, days=1)["moved"] == 2
    live = {r[0] for r in _q(cfg, "SELECT seq FROM ops")}
    assert live == {1, 4}
    want = [{**_fixture(), **v} for v in vs]
    # op 1 is live but its successor (op 2) is archived: only a cfg-aware read finds it
    with pytest.raises(CctError, match="archives not searched"):
        _resolve(cfg, 1)
    import contextlib

    with contextlib.closing(db.open_read(cfg)) as con:
        assert [db.op_args(con, s, cfg)["record"] for s in (1, 2, 3, 4)] == want
        assert db.lost_versions(con) == [1]  # without the archives it looks lost ...
        assert db.lost_versions(con, cfg) == []  # ... with them it is intact
        with pytest.raises(CctError, match="no live or archived op 99"):
            db.op_args(con, 99, cfg)
        with pytest.raises(CctError, match="no live \\(archives not searched\\) op 99"):
            db.op_args(con, 99)
    # a damaged archive file is skipped here (verify reports it), not a crash
    d = dbarchive.archive_dir(cfg)
    Path(d, next(e for e in os.listdir(d) if e.endswith(".gz"))).write_bytes(b"junk")
    with contextlib.closing(db.open_read(cfg)) as con, pytest.raises(CctError, match="LOST"):
        db.op_args(con, 1, cfg)


def test_dbsingle_08_a_bus_pointer_without_its_row_is_a_named_refusal(iso, monkeypatch):
    cfg = _bus_cfg(iso)
    _quiet(monkeypatch)
    db.init(cfg)
    _log(cfg)
    db.apply(cfg, [r["line"] for r in dbq.pending(cfg, "bus")])
    con = db._connect_rw(db.primary_path(cfg))
    try:
        con.execute("DELETE FROM bus")
    finally:
        con.close()
    with pytest.raises(CctError, match="LOST: bus op 1"):
        _resolve(cfg, 1)


def test_dbsingle_09_the_dash_readers_accept_the_schema_cct_writes():
    """#347 bumped SCHEMA_VERSION and main went red: the dash readers carry their own ceiling."""
    import re

    text = Path(REPO, "dash/reportdb.py").read_text()
    m = re.search(r"^SCHEMA_MAX = (\d+)$", text, re.MULTILINE)
    assert m and int(m.group(1)) >= db.SCHEMA_VERSION
