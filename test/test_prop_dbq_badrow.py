"""Bug-class property: a queued DB write this cct can never ship does not hold the rows behind it.

The real write queue drains into a real primary in one sandbox (the hop is the in-process
`db.apply`, two ops to a hop so a short queue crosses batch borders). The queue is generated:
good writes, writes whose op this cct does not know (what a rollback or a downgrade leaves
behind), and writes of another integration contract (what an upgrade will be able to ship), in
every order.

  D1  every good write reaches the primary, once and in the order it was queued, wherever the
      other two kinds sit (#837: the whole batch was validated at once, so one unknown op kept
      every later row, and every later store, pending for good)
  D2  an unknown op is closed as refused and tombstoned, never applied and never left in flight;
      a write of another contract is not applied and stays in flight for the upgrade
  D3  a second drain ships nothing and changes none of the three
"""

import io
import itertools
import sqlite3

import proptest_gens as g
import pytest
from conftest import Iso
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import db, dbq
from cct.config import Config

STORE = db.TEST_STORE
_key = itertools.count()
QUEUE = st.lists(st.sampled_from(["good", "unknown", "other-contract"]), min_size=1, max_size=7)


@pytest.fixture(scope="module")
def cfg():
    box = Iso()
    cfg = Config.from_env({**box.env, "CCT_DB": "on", "CCT_DB_PRIMARY": "local"})
    db.init(cfg)
    batch, dbq.BATCH = dbq.BATCH, 2
    yield cfg
    dbq.BATCH = batch
    box.kill_server()


def _state(cfg, ids):
    """(applied, refused, in flight): this example's op ids in each place, in order."""
    con = sqlite3.connect(db.primary_path(cfg))
    try:
        log = con.execute("SELECT op_id FROM ops WHERE store = ? ORDER BY seq", (STORE,))
        applied = [i for (i,) in log if i in ids]
    finally:
        con.close()
    refused = [r["id"] for r in dbq.refused_rows(cfg) if r["id"] in ids]
    return applied, refused, [r["id"] for r in dbq.inflight(cfg, STORE) if r["id"] in ids]


@settings(g.BUGPROP, deadline=None, max_examples=40)
@given(QUEUE)
@example(["unknown", "other-contract", "good"])  # 837
@example(["good", "unknown", "good", "unknown", "good"])
def test_d1_d2_d3_a_row_that_cannot_ship_does_not_hold_the_rows_behind_it(cfg, queue):
    key, ids = f"badrow-{next(_key)}", {"good": [], "unknown": [], "other-contract": []}
    for n, kind in enumerate(queue):
        op = db.make_op(cfg, STORE, "set", {"key": key, "value": str(n)}, writer="w@box")
        op.update(
            {"unknown": {"op": "from-a-newer-cct"}, "other-contract": {"contract": "v9"}}.get(
                kind, {}
            )
        )
        dbq._open(cfg, op, dbq.MODE_QUEUE)
        ids[kind].append(op["op_id"])
    ours = {i for kind in ids.values() for i in kind}
    want = (ids["good"], ids["unknown"], ids["other-contract"])

    assert dbq.drain(cfg, out=io.StringIO()) == len(ids["good"])
    assert _state(cfg, ours) == want  # D1, D2
    assert dbq.drain(cfg, out=io.StringIO()) == 0
    assert _state(cfg, ours) == want  # D3
