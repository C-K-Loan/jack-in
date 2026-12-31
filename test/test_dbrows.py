"""cct db pull (c): the changed-rows pull equals a full snapshot table by table, or is not used."""

import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3

import pytest
from test_db import _fake_ssh, _hops, _lcfg, _op, _primary_env, _q, _seed

from cct import db, dbrows, remote
from cct.errors import CctError


def _content(path):
    """Every table, every column, rows in key order, blobs/floats exact: what 'identical' means."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        out = {}
        for t in dbrows._tables(con):
            out[t] = sorted(repr(r) for r in con.execute(f'SELECT * FROM "{t}"'))  # noqa: S608
        out["_seq"] = repr(con.execute("SELECT * FROM sqlite_sequence ORDER BY name").fetchall())
        out["_uv"] = con.execute("PRAGMA user_version").fetchone()[0]
        return out
    finally:
        con.close()


def _more(pcfg, n, tag):
    res = db.apply(pcfg, [_op(pcfg, "add-fleet", org="A", fleet=f"{tag}{n}x{i}") for i in range(n)])
    assert all(r["outcome"] == "applied" for r in res[:-1]), res


def _kinds(iso, n0):
    return ["rows" if "rows-since" in h["cmd"] else "snap" for h in _hops(iso)[n0:]]


def test_dbw_01_a_rows_pull_equals_a_full_snapshot_table_by_table(iso):
    pcfg = _seed(iso, A=["f"], B=["h"])
    lcfg = _lcfg(iso, _fake_ssh(iso))
    db.pull(lcfg, out=io.StringIO())
    first = db.replica_meta(lcfg)
    assert first["inc_chain"] == 0 and first["full_at"] > 0
    _more(pcfg, 3, "x")
    assert (
        db.apply(pcfg, [_op(pcfg, "add-fleet", org="Nope", fleet="zz")])[0]["outcome"] == "refused"
    )
    n0 = len(_hops(iso))
    meta = db.pull(lcfg, out=io.StringIO())
    assert _kinds(iso, n0) == ["rows"]  # no snapshot hop at all
    assert meta["seq"] == _q(pcfg, "SELECT MAX(seq) FROM ops")[0][0]
    assert meta["inc_chain"] == 1 and meta["full_at"] == first["full_at"]
    full = os.path.join(iso.state_dir, "full.sqlite")
    with open(full, "wb") as fh:
        fh.write(db.snapshot_bytes(pcfg))
    assert _content(db.replica_path(lcfg)) == _content(full)
    db.pull(lcfg, out=io.StringIO())  # nothing new: still rows, still identical
    assert db.replica_meta(lcfg)["inc_chain"] == 2
    assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))


def test_dbw_02_unprovable_cases_fall_back_to_full(iso, monkeypatch):
    pcfg = _seed(iso, A=["f"])
    ssh = _fake_ssh(iso)
    lcfg = _lcfg(iso, ssh)
    db.pull(lcfg, out=io.StringIO())
    seen = [0]

    def step():
        seen[0] += 1
        _more(pcfg, 1, f"s{seen[0]}")
        return len(_hops(iso))

    def settle(n0, want):
        db.pull(lcfg, out=io.StringIO())
        assert _kinds(iso, n0) == want
        assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))

    # a tampered SMALL table travels whole, so the rows pull itself heals it
    con = sqlite3.connect(db.replica_path(lcfg))
    con.execute("DELETE FROM org_fleets WHERE fleet = 'f'")
    con.commit()
    con.close()
    settle(step(), ["rows"])
    con = sqlite3.connect(db.replica_path(lcfg))  # an EXTRA row in a small table is cleared too
    con.execute("INSERT INTO org_fleets(fleet, org, pos) VALUES ('stray', 'A', 99)")
    con.commit()
    con.close()
    settle(step(), ["rows"])
    # a tampered LARGE (delta) table cannot be healed from the newest rows: digest -> full
    monkeypatch.setitem(iso.env, "CCT_DB_ROWS_WHOLE_MAX", "1")
    lcfg = _lcfg(iso, _fake_ssh(iso))  # a primary that treats every seq table as delta
    con = sqlite3.connect(db.replica_path(lcfg))
    con.execute("DELETE FROM ops WHERE seq = (SELECT MIN(seq) FROM ops)")
    con.commit()
    con.close()
    settle(step(), ["rows", "snap"])
    assert db.replica_meta(lcfg)["inc_chain"] == 0
    # a delete on the primary of a large-table row (ops archive) -> pk digest differs -> full
    con = sqlite3.connect(db.primary_path(pcfg))
    con.execute("PRAGMA foreign_keys = OFF")
    con.execute("DELETE FROM ops WHERE seq = (SELECT MIN(seq) FROM ops)")
    con.commit()
    con.close()
    settle(step(), ["rows", "snap"])
    monkeypatch.delitem(iso.env, "CCT_DB_ROWS_WHOLE_MAX")
    lcfg = _lcfg(iso, ssh)
    # chain / age / off switch / --full never even ask
    for tweak, knob in (
        ({"inc_chain": 2}, {"CCT_DB_FULL_CHAIN": "2"}),
        ({"full_at": 1.0}, {"CCT_DB_FULL_EVERY_S": "10"}),
    ):
        meta = db.replica_meta(lcfg) | tweak
        with open(os.path.join(lcfg.db_dir, "replica.meta.json"), "w") as fh:
            json.dump(meta, fh)
        # no timer by default: an old / long chain alone never forces a full snapshot
        settle(step(), ["rows"])
        with open(os.path.join(lcfg.db_dir, "replica.meta.json"), "w") as fh:
            json.dump(meta, fh)
        n0 = step()
        db.pull(_lcfg(iso, ssh, **knob), out=io.StringIO())
        assert _kinds(iso, n0) == ["snap"]
    n0 = step()
    db.pull(_lcfg(iso, ssh, CCT_DB_PULL_INCREMENTAL="0"), out=io.StringIO())
    assert _kinds(iso, n0) == ["snap"]
    n0 = step()
    db.pull(lcfg, force_full=True, out=io.StringIO())
    assert _kinds(iso, n0) == ["snap"]
    # primary says full (too many rows / replica ahead), speaks garbage, or is too old
    real = remote.run_io_stream

    def answers(payload, rc=0):
        def run(cfg, host, args, *, deadline, sink):
            if args[:2] != ["db", "rows-since"]:
                return real(cfg, host, args, deadline=deadline, sink=sink)
            sink(payload if isinstance(payload, bytes) else json.dumps(payload).encode() + b"\n")
            return rc, b""

        monkeypatch.setattr(remote, "run_io_stream", run)

    empty = {
        "bytes": 0,
        "sha256": hashlib.sha256(b"").hexdigest(),
        "user_version": db.SCHEMA_VERSION,
    }
    for payload, rc in (
        (empty | {"mode": "full", "base": db.replica_meta(lcfg)["seq"]}, 0),
        (b"no newline at all", 0),
        (b"not json\n", 0),
        (b'{"mode": "rows", "base": 0}\n', 0),
        (b"cct: unknown db subcommand\n", 2),
    ):
        _more(pcfg, 1, f"p{seen[0]}")
        seen[0] += 1
        answers(payload, rc)
        n0 = len(_hops(iso))
        db.pull(lcfg, out=io.StringIO())
        assert _kinds(iso, n0) == ["snap"], payload
        assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))
    monkeypatch.undo()
    # more than BODY_MAX streamed
    monkeypatch.setattr(dbrows, "BODY_MAX", 10)
    n0 = step()
    settle(n0, ["rows", "snap"])
    monkeypatch.undo()
    # a malformed row list / wrong schema inside a well-formed answer
    for mutate in ("badtable", "droptable", "badbase", "badsha", "badcols", "badseq", "badrow"):
        n0 = step()
        head, body = dbrows.rows_since(pcfg, db.replica_meta(lcfg)["seq"])
        if mutate == "badtable":
            head["tables"]["extra_table"] = head["tables"]["ops"]
        elif mutate == "droptable":
            del head["tables"]["bus"]
        elif mutate == "badbase":
            head["base"] = 0
        elif mutate == "badsha":
            head["sha256"] = "0" * 64
        elif mutate == "badcols":
            c = head["tables"]["ops"]["cols"]
            head["tables"]["ops"]["cols"] = [c[1], c[0], *c[2:]]  # same columns, other order
        elif mutate == "badseq":
            head["sequence"] = {"ops": 1}
        else:  # a row with the wrong number of values (a lying primary), with a consistent sha
            body = b'["ops",[1]]\n'
            head["bytes"], head["sha256"] = len(body), hashlib.sha256(body).hexdigest()
        payload = json.dumps(head).encode() + b"\n" + body
        answers(payload)
        db.pull(lcfg, out=io.StringIO())
        assert _kinds(iso, n0) == ["snap"], mutate
        monkeypatch.undo()


def test_dbw_03_the_primary_answers_full_or_rejects_bad_input(iso, monkeypatch):
    pcfg = _seed(iso, A=["f"])
    top = _q(pcfg, "SELECT MAX(seq) FROM ops")[0][0]
    head, body = dbrows.rows_since(pcfg, top + 10)  # a replica AHEAD of the primary
    assert head["mode"] == "full" and body == b""
    head, body = dbrows.rows_since(pcfg, top)
    assert head["mode"] == "rows" and head["tables"]["ops"]["count"] == top
    head, body = dbrows.rows_since(pcfg, 0)
    assert head["mode"] == "rows" and b'"ops"' in body
    pcfg.env["CCT_DB_ROWS_MAX"] = "1"  # too many changed rows in a big table -> full
    pcfg.env["CCT_DB_ROWS_WHOLE_MAX"] = "1"
    head, body = dbrows.rows_since(pcfg, 0)
    assert head["mode"] == "full" and body == b""
    r = iso.run("db", "rows-since", "x", env=_primary_env(iso), check=1)
    assert "<seq> must be a number" in r.stderr
    r = iso.run("db", "rows-since", "0", env=_primary_env(iso), check=0)
    assert json.loads(r.stdout.splitlines()[0])["mode"] == "rows"
    with pytest.raises(CctError, match="not the DB primary"):
        dbrows.rows_since(_lcfg(iso), 0)
    os.rename(db.primary_path(pcfg), db.primary_path(pcfg) + ".away")
    with pytest.raises(CctError, match="no primary"):
        dbrows.rows_since(pcfg, 0)


def test_dbw_04_values_travel_exactly_and_the_copy_is_a_clone_or_a_copy(iso, tmp_path, monkeypatch):
    # blobs, floats, ints, NULL, unicode survive the wire byte for byte
    con = sqlite3.connect(str(tmp_path / "t.sqlite"))
    con.execute("CREATE TABLE t(a INTEGER PRIMARY KEY, b, seq INTEGER)")
    vals = [(1, b"\x00\xff\x10", 1), (2, 0.1 + 0.2, 2), (3, None, 3), (4, "ü€\n", 4), (5, 2**62, 5)]
    con.executemany("INSERT INTO t VALUES (?,?,?)", vals)
    for _a, b, _s in vals:
        assert dbrows._dec(json.loads(json.dumps(dbrows._enc(b)))) == b
    con.close()
    # reflink unsupported (the usual case) falls back to a plain copy; supported is not an error
    src, dst = tmp_path / "s", tmp_path / "d"
    src.write_bytes(b"x" * 5000)
    dbrows._clone(str(src), str(dst))
    assert dst.read_bytes() == src.read_bytes()
    monkeypatch.setattr(dbrows.fcntl, "ioctl", lambda *a: (_ for _ in ()).throw(OSError("no")))
    dst.unlink()
    dbrows._clone(str(src), str(dst))
    assert dst.read_bytes() == src.read_bytes()
    shutil.rmtree(tmp_path, ignore_errors=True)


def test_dbw_09_report_history_ships_by_seq_and_no_timer_forces_a_full_pull(iso, monkeypatch):
    """The append-only history is sent once (rows after the replica's seq), not whole each pull;
    an old replica or a long chain alone never forces a full snapshot (digests are the check)."""
    from test_dbreports import _import_op, _on, _set_op

    cfg = _on(iso)
    db.init(cfg)
    db.apply(cfg, [_import_op(cfg)])
    db.apply(cfg, [_set_op(cfg, cooking=f"c{i}") for i in range(5)])
    assert len(_q(cfg, "SELECT seq FROM fleet_report_history")) == 6  # well under WHOLE_MAX
    top = _q(cfg, "SELECT MAX(seq) FROM ops")[0][0]
    head, body = dbrows.rows_since(cfg, 0)
    assert head["tables"]["fleet_report_history"]["whole"] is False
    assert body.count(b'["fleet_report_history"') == 6
    head, body = dbrows.rows_since(cfg, top)  # replica up to date: not one history row travels
    assert b'["fleet_report_history"' not in body
    assert head["tables"]["fleet_report_history"]["count"] == 6
    db.apply(cfg, [_set_op(cfg, cooking="new")])
    head, body = dbrows.rows_since(cfg, top)  # only the one new row
    assert body.count(b'["fleet_report_history"') == 1
    assert dbrows.eligible(cfg) is None  # no replica here: unchanged semantics
    with open(db.replica_path(cfg), "wb"):
        pass
    for meta in ({"seq": 0, "user_version": db.SCHEMA_VERSION}, {"seq": 5, "user_version": 1}):
        monkeypatch.setattr(db, "replica_meta", lambda _c, m=meta: m)
        assert dbrows.eligible(cfg) is None  # no usable seq / another schema: take the full one
    # age / chain never force a full: only the opt-in knobs do (see dbw_01/02)
    assert dbrows.INC_MAX_CHAIN == 0 and dbrows.INC_FULL_EVERY_S == 0.0


def test_dbw_10_a_table_the_replica_already_holds_is_not_sent_again(iso, monkeypatch):
    """Whole-table digests from the replica: unchanged small tables stay home, changed ones ship."""
    pcfg = _seed(iso, A=["f"])
    ssh = _fake_ssh(iso)
    lcfg = _lcfg(iso, ssh)
    db.pull(lcfg, out=io.StringIO())
    _more(pcfg, 1, "x")  # org_fleets changes; every other small table is as the replica has it
    have = dbrows.parse_have(dbrows._have_arg(lcfg)[len(dbrows.HAVE_FLAG) :])
    assert have["org_fleets"] and all(len(v) == 64 for k, v in have.items() if k != dbrows._DV)
    head, body = dbrows.rows_since(pcfg, db.replica_meta(lcfg)["seq"], have)
    assert head["tables"]["org_fleets"].get("same") is None
    assert b'["org_fleets"' in body
    same = [t for t, lay in head["tables"].items() if lay.get("same")]
    assert same and all(f'["{t}"'.encode() not in body for t in same)
    head2, body2 = dbrows.rows_since(pcfg, db.replica_meta(lcfg)["seq"])  # no digests: as before
    assert len(body2) > len(body) and not any(lay.get("same") for lay in head2["tables"].values())
    # end to end through the real hop: smaller wire, byte-identical replica, one --have= token
    n0 = len(_hops(iso))
    db.pull(lcfg, out=io.StringIO())
    hop = _hops(iso)[n0]["cmd"]
    assert "rows-since" in hop and hop.count(dbrows.HAVE_FLAG) == 1
    assert _kinds(iso, n0) == ["rows"]  # installed as rows, not by falling back to a full snapshot
    assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))
    # a replica table that differs from the primary's (tampered) is NOT skipped: it heals
    con = sqlite3.connect(db.replica_path(lcfg))
    con.execute("DELETE FROM org_fleets WHERE fleet = 'f'")
    con.commit()
    con.close()
    n0 = len(_hops(iso))
    _more(pcfg, 1, "y")
    db.pull(lcfg, out=io.StringIO())
    assert _kinds(iso, n0) == ["rows"]
    assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))
    # malformed digests are ignored (everything ships), unreadable replica -> no digests at all
    for bad in ("!!!", base64_json([1, 2]), base64_json({"a": 1})):
        assert dbrows.parse_have(bad) == {}
    seen = []
    real = remote.run_io_stream

    def spy(cfg, host, args, *, deadline, sink):
        seen.append(args)
        return real(cfg, host, args, deadline=deadline, sink=sink)

    monkeypatch.setattr(remote, "run_io_stream", spy)
    monkeypatch.setattr(dbrows, "_have_arg", lambda _c: "")  # no digests: nothing is skipped
    _more(pcfg, 1, "z")
    db.pull(lcfg, out=io.StringIO())
    assert seen[0][:2] == ["db", "rows-since"] and seen[0][2:] == [seen[0][2], "--gzip"]
    assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))
    monkeypatch.undo()
    os.rename(db.replica_path(lcfg), db.replica_path(lcfg) + ".away")
    with open(db.replica_path(lcfg), "w") as fh:
        fh.write("not a database")
    assert dbrows._have_arg(lcfg) == ""


def base64_json(doc):
    import base64

    return base64.urlsafe_b64encode(json.dumps(doc).encode()).decode()


def test_dbw_11_mappings_and_fleet_reports_ship_only_the_changed_rows(iso):
    """Small but seq-bumped upsert tables travel by seq: a pull sends the rows that changed."""
    from test_dbmappings import _import, _record
    from test_dbreports import _import_op, _set_op

    iso.env["CCT_DB_STORES"] = "orgs,mappings,fleet_reports"
    iso.env["CCT_HOST"] = "primary"
    pcfg = _seed(iso, A=["f"])
    ssh = _fake_ssh(iso)
    lcfg = _lcfg(iso, ssh)
    db.apply(pcfg, [_import(pcfg, *[_record(f"n{i}", f"c{i}") for i in range(30)])])
    db.pull(lcfg, out=io.StringIO())
    seq = db.replica_meta(lcfg)["seq"]
    for t in ("mappings", "fleet_reports"):
        assert dbrows.rows_since(pcfg, seq)[0]["tables"][t]["whole"] is False
    head, body = dbrows.rows_since(pcfg, seq)
    assert b'["mappings"' not in body  # nothing changed: not one mapping row travels
    db.apply(pcfg, [_import(pcfg, _record("fresh", "c99"))])  # ONE new mapping
    head, body = dbrows.rows_since(pcfg, seq)
    assert body.count(b'["mappings"') == 1 and b"fresh" in body
    db.apply(pcfg, [_import_op(pcfg)])
    db.pull(lcfg, out=io.StringIO())
    seq = db.replica_meta(lcfg)["seq"]
    db.apply(pcfg, [_set_op(pcfg, cooking="new")])  # an UPDATE of the existing report row
    head, body = dbrows.rows_since(pcfg, seq)
    assert body.count(b'["fleet_reports"') == 1 and b'["mappings"' not in body
    n0 = len(_hops(iso))
    db.pull(lcfg, out=io.StringIO())
    assert _kinds(iso, n0) == ["rows"]  # installed as rows (no fallback to a full snapshot)
    assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))
    # a fresh replica (seq 0) still gets every row
    head, body = dbrows.rows_since(pcfg, 0)
    assert body.count(b'["mappings"') == 31


def test_dbw_12_agent_status_ships_changed_rows_and_deletes_as_a_key_list(iso):
    """A status write ships its row, not the table; a replaced ident ships as a key list."""
    from test_dbstatus import _op as _sop
    from test_dbstatus import _rec

    iso.env["CCT_DB_STORES"] = "orgs,agent_status"
    pcfg = _seed(iso, A=["f"])
    lcfg = _lcfg(iso, _fake_ssh(iso))
    db.apply(pcfg, [_sop(pcfg, _rec(f"s{i}", f"e{i}"), ident=f"id{i}") for i in range(30)])
    db.pull(lcfg, out=io.StringIO())
    seq = db.replica_meta(lcfg)["seq"]
    have = dbrows.parse_have(dbrows._have_arg(lcfg)[len(dbrows.HAVE_FLAG) :])
    assert "agent_status" in have
    head, body = dbrows.rows_since(pcfg, seq, have)
    assert head["tables"]["agent_status"]["whole"] is False
    assert b'["agent_status"' not in body and "keys" not in head["tables"]["agent_status"]
    db.apply(pcfg, [_sop(pcfg, _rec("s3", "e3", state="idle"), ident="id3")])  # one row changes
    head, body = dbrows.rows_since(pcfg, seq, have)
    assert body.count(b'["agent_status"') == 1 and "keys" not in head["tables"]["agent_status"]
    # s4 re-registers under a NEW ident: the old row is deleted, the new one is added
    db.apply(pcfg, [_sop(pcfg, _rec("s4", "e4"), ident="id4b")])
    head, body = dbrows.rows_since(pcfg, seq, have)
    assert body.count(b'["agent_status"') == 2
    assert (
        len(head["tables"]["agent_status"]["keys"]) == 30
        and ["id4"] not in (head["tables"]["agent_status"]["keys"])
    )
    n0 = len(_hops(iso))
    db.pull(lcfg, out=io.StringIO())
    assert _kinds(iso, n0) == ["rows"]  # installed as rows: the delete did not force a snapshot
    assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))
    # a replica that sent no digests (an old one) still gets the whole table
    head, body = dbrows.rows_since(pcfg, seq)
    assert head["tables"]["agent_status"]["whole"] is True and body.count(b'["agent_status"') == 30
    assert "keys" not in head["tables"]["agent_status"]


def test_dbw_13_the_replica_records_what_each_pull_cost(iso):
    """`last_pull` in the replica meta: mode, wire bytes and the biggest tables of the answer."""
    pcfg = _seed(iso, A=["f"])
    lcfg = _lcfg(iso, _fake_ssh(iso))
    db.pull(lcfg, out=io.StringIO())
    first = db.replica_meta(lcfg)["last_pull"]
    assert first["mode"] == "full" and first["bytes"] > 0
    _more(pcfg, 3, "x")
    db.pull(lcfg, out=io.StringIO())
    last = db.replica_meta(lcfg)["last_pull"]
    assert last["mode"] == "rows" and last["bytes"] > 0
    assert last["rows"]["ops"] >= 3 and len(last["rows"]) <= 5


def test_dbw_14_a_primary_restored_from_backup_that_regrows_is_not_accepted_as_rows(iso):
    """Same keys, other ops: the (pk, seq, op_id) digest refuses it and the replica re-bases."""
    iso.env["CCT_DB_ROWS_WHOLE_MAX"] = "1"  # ops ship by seq, as they do at 100k rows
    pcfg = _seed(iso, A=["f"])
    lcfg = _lcfg(iso, _fake_ssh(iso))
    db.pull(lcfg, out=io.StringIO())
    backup = os.path.join(iso.state_dir, "restore-point.sqlite")
    assert db.backup_copy(db.primary_path(pcfg), backup) == [("ok",)]
    _more(pcfg, 3, "x")
    db.pull(lcfg, out=io.StringIO())
    assert db.replica_meta(lcfg)["last_pull"]["mode"] == "rows"
    # the primary is restored from the older backup, then regrows PAST the replica's seq
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(db.primary_path(pcfg) + suffix)
    shutil.copy(backup, db.primary_path(pcfg))
    _more(pcfg, 5, "y")
    assert db._max_seq(sqlite3.connect(db.primary_path(pcfg))) > db.replica_meta(lcfg)["seq"]
    n0 = len(_hops(iso))
    db.pull(lcfg, out=io.StringIO())
    assert _kinds(iso, n0) == ["rows", "snap"]  # rows were tried, refused, then one full pull
    assert db.replica_meta(lcfg)["last_pull"]["mode"] == "full"
    assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))  # no stale x ops
    # the pk-only digest (what an old replica asks for) is blind to it: same keys on both sides
    con = sqlite3.connect(db.primary_path(pcfg))
    con.row_factory = sqlite3.Row
    assert dbrows.digest(con, "ops", whole=False, v=1) != dbrows.digest(
        con, "ops", whole=False, v=2
    )
    con.close()


def test_dbw_15_a_task_write_ships_its_row_and_receipt_not_the_tables(iso):
    """M23: tasks and small_receipts travel by seq, so one task add is two rows on the wire."""
    iso.env["CCT_DB_STORES"] = "orgs,tasks"
    pcfg = _seed(iso, A=["f"])
    args = {"project": "demo", "by": "test", "ts": "now"}
    ops = [
        db.make_op(pcfg, "tasks", "add", {**args, "title": f"t{i}"}, writer="a") for i in range(30)
    ]
    db.apply(pcfg, ops)
    lcfg = _lcfg(iso, _fake_ssh(iso))
    db.pull(lcfg, out=io.StringIO())
    seq = db.replica_meta(lcfg)["seq"]
    have = dbrows.parse_have(dbrows._have_arg(lcfg)[len(dbrows.HAVE_FLAG) :])
    one = db.make_op(pcfg, "tasks", "add", {**args, "title": "one more"}, writer="a")
    db.apply(pcfg, [one])
    head, body = dbrows.rows_since(pcfg, seq, have)
    for t in ("tasks", "small_receipts"):
        assert head["tables"][t]["whole"] is False
        assert body.count(f'["{t}"'.encode()) == 1, t
    n0 = len(_hops(iso))
    db.pull(lcfg, out=io.StringIO())
    assert _kinds(iso, n0) == ["rows"]
    assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))


def test_dbw_gz_01_delta_reply_is_gzip_and_old_hosts_still_mix(iso, monkeypatch):
    import gzip

    pcfg = _seed(iso, A=["f"])
    lcfg = _lcfg(iso, _fake_ssh(iso))
    db.pull(lcfg, out=io.StringIO())
    _more(pcfg, 300, "g")
    base = db.replica_meta(lcfg)["seq"]

    # the primary side: --gzip is honoured, `bytes`/`sha256` still describe the plain body
    def hop(*extra):
        chunks = []
        rc, _ = remote.run_io_stream(
            lcfg,
            "primary",
            ["db", "rows-since", str(base), *extra],
            deadline=30,
            sink=chunks.append,
        )
        assert rc == 0
        return b"".join(chunks)

    plain, zipped = hop(), hop("--gzip")
    ph, _, pbody = plain.partition(b"\n")
    zh, _, zbody = zipped.partition(b"\n")
    zhead = json.loads(zh)
    assert "encoding" not in json.loads(ph)  # not asked, not compressed: an old client is safe
    assert zhead["encoding"] == "gzip" and zhead["wire_bytes"] == len(zbody)
    assert gzip.decompress(zbody) == pbody and zhead["bytes"] == len(pbody)
    assert len(zbody) * 3 < len(pbody)  # the whole point: same rows, a fraction of the bytes
    # the replica side: a gzip answer installs as rows; its `last_pull.bytes` is the WIRE size
    n0 = len(_hops(iso))
    meta = db.pull(lcfg, out=io.StringIO())
    assert _kinds(iso, n0) == ["rows"]
    assert meta["last_pull"]["bytes"] < len(pbody) // 3
    assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))
    # an OLD primary ignores --gzip and answers plain: still accepted as rows
    real = remote.run_io_stream

    def old_primary(cfg, host, args, *, deadline, sink):
        return real(cfg, host, [a for a in args if a != "--gzip"], deadline=deadline, sink=sink)

    monkeypatch.setattr(remote, "run_io_stream", old_primary)
    _more(pcfg, 2, "o")
    n0 = len(_hops(iso))
    db.pull(lcfg, out=io.StringIO())
    assert _kinds(iso, n0) == ["rows"]
    assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))
    monkeypatch.undo()
    # a gzip body that is cut, corrupt or oversized is not trusted: one full snapshot instead
    good = real
    for i, mangle in enumerate((lambda b: b[:-5], lambda b: b"\x00" * 40, None)):
        _more(pcfg, 1, f"m{i}")

        def run(cfg, host, args, *, deadline, sink, _m=mangle):
            if args[:2] != ["db", "rows-since"]:
                return good(cfg, host, args, deadline=deadline, sink=sink)
            chunks = []
            rc, err = good(cfg, host, args, deadline=deadline, sink=chunks.append)
            head, _, body = b"".join(chunks).partition(b"\n")
            if _m is None:
                monkeypatch.setattr(dbrows, "BODY_MAX", 5)
            else:
                body = _m(body)
            sink(head + b"\n" + body)
            return rc, err

        monkeypatch.setattr(remote, "run_io_stream", run)
        n0 = len(_hops(iso))
        db.pull(lcfg, out=io.StringIO())
        assert _kinds(iso, n0)[-1] == "snap" and "rows" in _kinds(iso, n0)
        assert _content(db.replica_path(lcfg)) == _content(db.primary_path(pcfg))
        monkeypatch.undo()


def test_dbw_gz_02_cli_gzip_branch_in_process(iso, monkeypatch):
    import gzip
    import types

    from cct import dbcli

    pcfg = _seed(iso, A=["f"])
    buf = io.BytesIO()
    monkeypatch.setattr("sys.stdout", types.SimpleNamespace(buffer=buf))
    assert dbcli._db_rows_since(pcfg, ["0"], {"--gzip": True}) == 0
    head, _, body = buf.getvalue().partition(b"\n")
    h = json.loads(head)
    assert h["encoding"] == "gzip" and len(gzip.decompress(body)) == h["bytes"]
