"""A queued op the primary refused, whose answer was lost, still reaches its writer.

The first hop applied the batch (the primary recorded the refusal) and the answer never came
back. The drain re-sends; the primary answers `found` with `first_outcome: refused`. Settling on
`outcome == refused` alone wrote no tombstone and no bus row: the writer, long gone, never heard.
"""

import io

import pytest
from test_db import _lcfg, _op

from cct import bus, db, dbq


def _settle(iso, monkeypatch, result, *, replay):
    cfg = _lcfg(iso)
    op = _op(cfg, "add-fleet", org="ZZ", fleet="f")
    dbq._open(cfg, op, dbq.MODE_QUEUE)
    told = []
    monkeypatch.setattr(bus, "log_message", lambda _c, _f, to, *a, **k: told.append(to))
    dbq._settle(cfg, [op], [{"op_id": op["op_id"], **result}], replay=replay, out=io.StringIO())
    return [t["id"] for t in dbq.refused_rows(cfg)] == [op["op_id"]], told


def test_a_found_answer_to_a_refused_first_try_is_tombstoned(iso, monkeypatch):
    refused, told = _settle(
        iso, monkeypatch, {"outcome": db.FOUND, "first_outcome": db.REFUSED, "seq": 3}, replay=True
    )
    assert refused and told == ["tester"]


def test_a_found_answer_to_an_applied_first_try_is_not(iso, monkeypatch):
    refused, told = _settle(
        iso, monkeypatch, {"outcome": db.FOUND, "first_outcome": db.APPLIED, "seq": 3}, replay=True
    )
    assert not refused and told == []


def test_a_through_write_hears_it_itself_so_no_tombstone(iso, monkeypatch):
    refused, told = _settle(
        iso, monkeypatch, {"outcome": db.FOUND, "first_outcome": db.REFUSED, "seq": 3}, replay=False
    )
    assert not refused and told == []


def test_a_crash_between_the_tombstone_and_the_close_tells_the_writer_once(iso, monkeypatch):
    cfg = _lcfg(iso)
    op = _op(cfg, "add-fleet", org="ZZ", fleet="f")
    dbq._open(cfg, op, dbq.MODE_QUEUE)
    told = []
    monkeypatch.setattr(bus, "log_message", lambda _c, _f, to, *a, **k: told.append(to))
    res = [{"op_id": op["op_id"], "outcome": db.REFUSED, "seq": 3, "detail": "no such org"}]
    real_close = dbq._close

    def crash(*_a, **_k):
        raise KeyboardInterrupt  # the drainer dies after the tombstone, before the close

    monkeypatch.setattr(dbq, "_close", crash)
    with pytest.raises(KeyboardInterrupt):
        dbq._settle(cfg, [op], res, replay=True, out=io.StringIO())
    assert [r["id"] for r in dbq.inflight(cfg, "orgs")] == [op["op_id"]]  # still to be re-sent
    monkeypatch.setattr(dbq, "_close", real_close)
    again = [{"op_id": op["op_id"], "outcome": db.FOUND, "first_outcome": db.REFUSED, "seq": 3}]
    dbq._settle(cfg, [op], again, replay=True, out=io.StringIO())  # the re-send's answer
    assert [t["id"] for t in dbq.refused_rows(cfg)] == [op["op_id"]] and told == ["tester"]
    assert dbq.inflight(cfg, "orgs") == []


def test_a_crash_while_telling_the_writer_re_sends_and_tells_them(iso, monkeypatch):
    cfg = _lcfg(iso)
    op = _op(cfg, "add-fleet", org="ZZ", fleet="f")
    dbq._open(cfg, op, dbq.MODE_QUEUE)
    told = []

    def log(_c, _f, to, *a, **k):
        if not told:
            told.append("crash")
            raise KeyboardInterrupt  # the drainer dies on the bus row, before marker and close
        told.append(to)

    monkeypatch.setattr(bus, "log_message", log)
    res = [{"op_id": op["op_id"], "outcome": db.REFUSED, "seq": 3, "detail": "no such org"}]
    with pytest.raises(KeyboardInterrupt):
        dbq._settle(cfg, [op], res, replay=True, out=io.StringIO())
    assert [r["id"] for r in dbq.inflight(cfg, "orgs")] == [op["op_id"]] and dbq.refused_rows(
        cfg
    ) == []
    again = [{"op_id": op["op_id"], "outcome": db.FOUND, "first_outcome": db.REFUSED, "seq": 3}]
    dbq._settle(cfg, [op], again, replay=True, out=io.StringIO())
    assert told == ["crash", "tester"] and len(dbq.refused_rows(cfg)) == 1
    assert dbq.inflight(cfg, "orgs") == []
