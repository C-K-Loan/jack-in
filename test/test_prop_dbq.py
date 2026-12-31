"""The DB write queue as properties (Fable lane 4, implicit invariants; theme: DB).

`cct/dbq.py` promises "every intent reaches the primary once, in the writer's order". Stated
here against the real queue and a real primary in one sandbox (the hop is the in-process
`db.apply`), over generated programs of queued writes, through-writes, drains and drainers that
die between the hop and the close, with two ops to a hop so a program crosses batch borders:

  Q1  NOTHING LOST, NOTHING TWICE. Once the queue is drained, every op that was journaled is in
      the primary's log exactly once and no row is in flight, however often a row was re-sent.
  Q2  THE WRITER'S ORDER, while one drainer works at a time: the primary's log is the order the
      ops were journaled in, so the value a key ends with is the last one written.
  Q3  PENDING IS WHAT NOBODY WILL FINISH: after every step the pending rows are exactly the
      queued ops not yet answered, in journal order; a through-write leaves none behind.

Counterexample W11 (the last test, strict xfail: no fix PR yet, the marker goes when one lands):
Q2 is FALSE as soon as the through-write's own drain of the earlier rows does not happen, and
it is skipped silently in two cases: another drainer holds the one drain lock (`drain` answers
0 at once), or the hop of that drain fails (the error is swallowed). The through-write then
ships its own op FIRST and the earlier one is applied after it: the stale value wins. Write-up
with the repro: reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 2".

Not covered here: a lost answer (W3, test_db.py), refused ops and their tombstones
(test_dbq_lost_refusal.py), the replica (#1429).
"""

import fcntl
import io
import itertools
import sqlite3

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from conftest import Iso
from hypothesis import example, given
from hypothesis import strategies as st

from cct import db, dbq
from cct.config import Config
from cct.errors import failed

STORE = db.TEST_STORE
_key = itertools.count()
STEPS = st.lists(st.sampled_from(["queue", "through", "drain", "crash"]), max_size=7)


@pytest.fixture(scope="module")
def cfg():
    box = Iso()
    cfg = Config.from_env({**box.env, "CCT_DB": "on", "CCT_DB_PRIMARY": "local"})
    db.init(cfg)
    batch, dbq.BATCH = dbq.BATCH, 2  # two ops to a hop: a short program crosses batch borders
    yield cfg
    dbq.BATCH = batch
    box.kill_server()


def _op(cfg, key, value):
    return db.make_op(cfg, STORE, "set", {"key": key, "value": str(value)}, writer="w@box")


def _log(cfg, ids):
    """The ops of this example in the primary's log, in apply order, and the key's value."""
    con = sqlite3.connect(db.primary_path(cfg))
    try:
        rows = con.execute("SELECT op_id FROM ops WHERE store = ? ORDER BY seq", (STORE,))
        return [i for (i,) in rows if i in ids]
    finally:
        con.close()


def _value(cfg, key):
    con = sqlite3.connect(db.primary_path(cfg))
    try:
        return con.execute("SELECT value FROM test_kv WHERE key = ?", (key,)).fetchone()[0]
    finally:
        con.close()


def _dying_drain(cfg):
    """A drainer that dies after the hop, before it closes a row: the rows stay `sent`."""
    real, died = dbq._settle, []
    dbq._settle = lambda *_a, **_k: died.append(1) or (_ for _ in ()).throw(KeyboardInterrupt)
    try:
        with pytest.raises(KeyboardInterrupt):
            dbq.drain(cfg, out=io.StringIO())
    finally:
        dbq._settle = real
    return died


def _run(cfg, key, steps):
    """Run `steps`; check Q3 after each. Returns the op ids in journal order."""
    ids, waiting = [], []
    for n, step in enumerate(steps):
        if step in ("queue", "through"):
            op = _op(cfg, key, n)
            ids.append(op["op_id"])
        if step == "queue":
            dbq.write_queued(cfg, [op], wake=False)
            waiting.append(op["op_id"])
        elif step == "through":
            assert [r["outcome"] for r in dbq.write_through(cfg, [op], out=io.StringIO())] == [
                db.APPLIED
            ]
            waiting = []
        elif step == "crash" and waiting:
            assert _dying_drain(cfg) == [1]
        else:
            assert dbq.drain(cfg, out=io.StringIO()) == len(waiting)
            waiting = []
        assert [r["id"] for r in dbq.pending(cfg, STORE)] == waiting  # Q3
        assert [r["id"] for r in dbq.inflight(cfg, STORE)] == waiting
    return ids


@given(STEPS)
@example(["queue", "queue", "queue", "crash", "queue", "through", "queue", "crash", "drain"])
@example(["crash", "drain", "through", "queue", "crash", "crash"])
def test_q1_q2_q3_every_op_reaches_the_primary_once_in_the_writers_order(cfg, steps):
    key = f"k{next(_key)}"
    ids = _run(cfg, key, [*steps, "queue"])
    dbq.drain(cfg, out=io.StringIO())
    assert dbq.inflight(cfg, STORE) == []  # Q1
    assert _log(cfg, set(ids)) == ids  # Q1 and Q2
    assert _value(cfg, key) == str(len(steps))  # the last value written is the one that stays


def _lock_held(cfg, hold):
    """Another drainer is at work: it holds the host's one drain lock (None when `hold` is off)."""
    return dbq._drain_lock(cfg) if hold else None


# no `raises=`: with both pinned examples failing, hypothesis reports them as one ExceptionGroup
@pytest.mark.xfail(strict=True, reason="W11: a through-write overtakes the rows it could not drain")
@given(st.integers(1, 3), st.booleans())
@example(1, True)
@example(2, False)
def test_w11_a_through_write_never_overtakes_an_earlier_queued_write(cfg, earlier, by_lock):
    key = f"k{next(_key)}"
    ops = [_op(cfg, key, n) for n in range(earlier + 1)]
    dbq.write_queued(cfg, ops[:-1], wake=False)
    lock = _lock_held(cfg, by_lock)
    real, hops = dbq._ship, []

    def first_hop_fails(c, batch, **kw):
        hops.append(len(batch))
        if len(hops) == 1 and not by_lock:
            raise failed("the primary did not answer in time")
        return real(c, batch, **kw)

    dbq._ship = first_hop_fails
    try:
        dbq.write_through(cfg, ops[-1:], out=io.StringIO())
    finally:
        dbq._ship = real
        for fh in filter(None, [lock]):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()
    dbq.drain(cfg, out=io.StringIO())  # the queue is empty again for the next example
    ids = [op["op_id"] for op in ops]
    assert _log(cfg, set(ids)) == ids and _value(cfg, key) == str(earlier)
