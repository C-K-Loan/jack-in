"""Ops-log retention: old ops move to a verifiable archive, nothing is lost, replicas converge."""

import gzip
import io
import json
import os
import sqlite3
import time

import pytest
from test_db import _op, _pcfg, _primary_env, _q, _replica_from, _seed

from cct import db, dbarchive
from cct.errors import CctError

NOW = time.time()  # ops are stamped with the real clock when applied
DAY = 86400.0


def _age(cfg, seqs, days):
    """Back-date ops rows: the apply path stamps `now`, retention needs old ones."""
    con = sqlite3.connect(db.primary_path(cfg))
    con.executemany(
        "UPDATE ops SET applied_at = ? WHERE seq = ?", [(NOW - days * DAY, s) for s in seqs]
    )
    con.commit()
    con.close()


def _all_seqs(cfg):
    return [r[0] for r in _q(cfg, "SELECT seq FROM ops ORDER BY seq")]


def _pin(cfg, seq):
    """Make a live table reference ops row `seq` (a fleet report), like a real store does."""
    body = json.dumps({"fleet": "f", "manager": "m", "host": "h", "ts": "t"})
    con = sqlite3.connect(db.primary_path(cfg))
    con.execute("PRAGMA foreign_keys = ON")
    con.execute(
        "INSERT INTO fleet_reports(fleet,body,manager,host,ts,seq) VALUES(?,?,?,?,?,?)",
        ("f", body, "m", "h", "t", seq),
    )
    con.commit()
    con.close()


def _seeded(iso, n=6):
    cfg = _seed(iso, A=[f"f{i}" for i in range(n)])
    return cfg, _all_seqs(cfg)


def _archived_rows(cfg):
    out = []
    for e in dbarchive._read_manifest(cfg)[0]:
        with gzip.open(os.path.join(dbarchive.archive_dir(cfg), e["file"]), "rt") as fh:
            out += [json.loads(ln) for ln in fh]
    return out


def test_old_unreferenced_ops_move_and_nothing_else_does(iso):
    cfg, seqs = _seeded(iso)
    before = {r[0]: r for r in _q(cfg, "SELECT * FROM ops")}
    _age(cfg, seqs, 30)
    _pin(cfg, seqs[2])  # still referenced: must stay live
    top = seqs[-1]
    r = dbarchive.archive(cfg, days=14, now=NOW)
    assert r["moved"] == len(seqs) - 2 and r["candidates"] == r["moved"]
    live = _all_seqs(cfg)
    assert live == [seqs[2], top]  # the referenced row and the newest row survive
    moved = _archived_rows(cfg)
    assert [m["seq"] for m in moved] == [s for s in seqs if s not in live]
    cols = ["seq", "op_id", "store", "op", "args", "writer", "host", "writer_t", "applied_at"]
    for m in moved:  # the row that left the table, field for field (applied_at was back-dated)
        orig = dict(zip(cols + ["outcome", "detail"], before[m["seq"]], strict=True))
        assert {k: v for k, v in m.items() if k != "applied_at"} == {
            k: v for k, v in orig.items() if k != "applied_at"
        }
    assert _q(cfg, "SELECT MAX(seq) FROM ops") == [(top,)]  # the regression guard's number


def test_archive_is_noop_when_nothing_is_old_and_dry_run_changes_nothing(iso):
    cfg, seqs = _seeded(iso)
    assert dbarchive.archive(cfg, days=14, now=NOW)["moved"] == 0  # all applied "now" in real time
    _age(cfg, seqs, 30)
    d = dbarchive.archive(cfg, days=14, dry_run=True, now=NOW)
    assert d["candidates"] == len(seqs) - 1 and d["moved"] == 0
    assert _all_seqs(cfg) == seqs and not os.path.exists(dbarchive._manifest(cfg))


def test_second_run_adds_a_second_file_and_verify_is_intact(iso):
    cfg, seqs = _seeded(iso)
    _age(cfg, seqs[:3], 30)
    assert dbarchive.archive(cfg, days=14, now=NOW)["moved"] == 3
    _age(cfg, seqs[3:-1], 20)
    assert dbarchive.archive(cfg, days=14, now=NOW)["moved"] == len(seqs) - 4
    out = io.StringIO()
    assert dbarchive.verify(cfg, out) == 0
    assert "INTACT (2 file(s)" in out.getvalue()


def test_verify_names_every_kind_of_damage(iso):
    cfg, seqs = _seeded(iso)
    _age(cfg, seqs, 30)
    dbarchive.archive(cfg, days=14, now=NOW)
    entry = dbarchive._read_manifest(cfg)[0][0]
    path = os.path.join(dbarchive.archive_dir(cfg), entry["file"])
    good = open(path, "rb").read()
    man = dbarchive._manifest(cfg)
    good_man = open(man).read()

    def check(expect):
        out = io.StringIO()
        assert dbarchive.verify(cfg, out) == 7
        assert expect in out.getvalue(), out.getvalue()

    open(path, "wb").write(good[:-3] + b"xyz")
    check("sha256 MISMATCH")
    os.unlink(path)
    check("MISSING")
    # a file that hashes right but disagrees with its manifest line
    rows = [json.loads(x) for x in gzip.decompress(good).decode().splitlines()]
    rewrite = ("\n".join(json.dumps(r, sort_keys=True) for r in reversed(rows)) + "\n").encode()
    bad = gzip.compress(rewrite, mtime=0)
    open(path, "wb").write(bad)
    import hashlib

    entry2 = {**entry, "sha256": hashlib.sha256(bad).hexdigest()}
    open(man, "w").write(json.dumps(entry2) + "\n")
    check("row count or seq order")
    entry3 = {**entry2, "first_seq": entry["first_seq"] + 1}
    open(path, "wb").write(good)
    entry3["sha256"] = hashlib.sha256(good).hexdigest()
    open(man, "w").write(json.dumps(entry3) + "\n")
    check("seq range")
    junk = b"valid hash, not gzip"
    open(path, "wb").write(junk)
    open(man, "w").write(json.dumps({**entry, "sha256": hashlib.sha256(junk).hexdigest()}) + "\n")
    check("unreadable as a gzip JSONL file")
    open(path, "wb").write(good)
    # the same rows listed twice: a duplicate across files
    entry4 = {**entry3, "first_seq": entry["first_seq"], "file": entry["file"]}
    open(man, "w").write(json.dumps(entry4) + "\n" + json.dumps(entry4) + "\n")
    check("also in an earlier file")
    open(man, "w").write(good_man + "not json\n")
    check("MANIFEST line 2: unreadable")
    open(man, "w").write(good_man)
    assert dbarchive.verify(cfg, io.StringIO()) == 0  # restored: intact again


def test_a_crash_between_the_manifest_line_and_the_delete_loses_nothing(iso, monkeypatch):
    cfg, seqs = _seeded(iso)
    _age(cfg, seqs, 30)
    real = dbarchive._delete

    def boom(*_a):
        raise RuntimeError("killed")

    monkeypatch.setattr(dbarchive, "_delete", boom)
    with pytest.raises(RuntimeError):
        dbarchive.archive(cfg, days=14, now=NOW)
    # archived AND still live: in at least one place, never neither
    assert _all_seqs(cfg) == seqs and len(_archived_rows(cfg)) == len(seqs) - 1
    monkeypatch.setattr(dbarchive, "_delete", real)
    r = dbarchive.archive(cfg, days=14, now=NOW)
    assert r["finished"] == len(seqs) - 1 and r["moved"] == 0
    assert _all_seqs(cfg) == [seqs[-1]] and dbarchive.verify(cfg, io.StringIO()) == 0
    assert len(_archived_rows(cfg)) == len(seqs) - 1  # not archived twice


def test_replay_of_an_archived_op_is_refused_not_executed_twice(iso):
    cfg = _seed(iso, A=[])
    op = _op(cfg, "add-fleet", org="A", fleet="once")
    seq = db.apply(cfg, [op])[0]["seq"]
    _age(cfg, [seq], 30)
    db.apply(cfg, [_op(cfg, "add-fleet", org="A", fleet="newer")])  # a newer top row
    assert dbarchive.archive(cfg, days=14, now=NOW)["moved"] >= 1
    assert _q(cfg, "SELECT COUNT(*) FROM ops WHERE op_id = ?", op["op_id"]) == [(0,)]
    op_old = {**op, "t": NOW - 30 * DAY}  # the sender's own clock stamp, older than the horizon
    r = db.apply(cfg, [op_old])[0]
    assert r["outcome"] == "refused" and "archive horizon" in r["detail"]
    assert _q(cfg, "SELECT COUNT(*) FROM org_fleets WHERE fleet = 'once'") == [(1,)]  # still one
    # a genuinely new op (recent writer time) is unaffected, and so is one with no stamp
    assert db.apply(cfg, [_op(cfg, "add-fleet", org="A", fleet="fresh")])[0]["outcome"] == "applied"
    nostamp = {**_op(cfg, "add-fleet", org="A", fleet="nostamp"), "t": 0}
    assert db.apply(cfg, [nostamp])[0]["outcome"] == "applied"


def test_a_replica_converges_on_the_trimmed_table(iso):
    cfg, seqs = _seeded(iso)
    _age(cfg, seqs, 30)
    dbarchive.archive(cfg, days=14, now=NOW)
    lcfg, meta = _replica_from(iso, cfg)
    assert meta["seq"] == seqs[-1]  # same MAX(seq): the seq-regression guard sees no rewind
    con = sqlite3.connect(db.replica_path(lcfg))
    assert con.execute("SELECT COUNT(*) FROM ops").fetchone() == (1,)
    assert con.execute("SELECT COUNT(*) FROM org_fleets").fetchone() == (len(seqs) - 1,)
    con.close()


def test_cli_archive_dry_run_verify_and_refusals(iso):
    cfg, seqs = _seeded(iso)
    env = _primary_env(iso)
    _age(cfg, seqs, 30)
    r = iso.run("db", "ops-archive", "--dry-run", env=env, check=0)
    assert f"would move {len(seqs) - 1} op(s)" in r.stderr
    r = iso.run("db", "ops-archive", "--days", "1", env=env, check=0)
    assert f"moved {len(seqs) - 1} op(s)" in r.stderr and "into ops-" in r.stderr
    assert "INTACT (1 file(s)" in iso.run("db", "ops-archive", "verify", env=env, check=0).stdout
    assert iso.run("db", "ops-archive", "--days", "x", env=env, check=1).returncode == 1
    assert iso.run("db", "ops-archive", "--days", "0", env=env, check=1).returncode == 1
    assert iso.run("db", "ops-archive", "extra", env=env, check=1).returncode == 1
    lenv = {"CCT_DB": "on", "CCT_DB_PRIMARY": "somewhere"}
    assert "not the DB primary" in iso.run("db", "ops-archive", env=lenv, check=1).stderr


def test_no_primary_is_a_failure_and_a_dry_manifest_is_empty(iso):
    cfg = _pcfg(iso)
    with pytest.raises(CctError, match="ops-archive: no primary at"):
        dbarchive.archive(cfg, now=NOW)
    assert dbarchive.verify(cfg, io.StringIO()) == 0  # nothing archived is not a failure
