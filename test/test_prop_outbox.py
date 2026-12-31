"""Bug-class properties: the cross-host OUTBOX never loses, repeats or reorders a queued send.

One pass of `netoutbox.drain` over a generated backlog (a few targets, some of which answer a
transient refusal), with a batching far side or a one-hop-per-row far side:

  O1  no row is carried twice in one pass (#450: the index advanced by the chunk's length, not by
      the rows passed over, so the row behind a blocked target's row was sent again)
  O2  every row to a healthy target is delivered and closed; a refusing target keeps ALL its rows,
      in queue order, and only its head was tried
  O3  each target sees its rows in queue order
"""

import itertools

import proptest_gens as g
import pytest
from conftest import Iso
from hypothesis import example, given
from hypothesis import strategies as st

from cct import errors, netoutbox

_host = itertools.count()


@pytest.fixture(scope="module")
def cfg():
    box = Iso()
    yield box.cfg
    box.kill_server()


def _answer(row, refusing):
    return (errors.EXIT_FAILED, "busy") if row["name"] in refusing else (0, "")


@g.BUGPROP
@given(g.BACKLOG, g.REFUSING, st.integers(2, 4), st.booleans())
@example(["a", "b", "b", "a", "b"], {"a"}, 2, True)
@example(["b", "a", "b", "a", "b", "b"], {"a"}, 2, True)
def test_o1_o2_o3_one_pass_carries_each_row_at_most_once_in_order(
    cfg, backlog, refusing, batch_max, batching
):
    host = f"h{next(_host)}"
    rows = [
        (netoutbox.queue(cfg, host, {"name": t, "msg": f"m{i}", "high": False, "origin": ""}), t)
        for i, t in enumerate(backlog)
    ]
    carried = []

    def hop(row):
        carried.append(row["id"])
        return _answer(row, refusing)

    def batch(chunk):
        if not batching:
            return None
        got, latched = {}, set()
        for row in chunk:
            carried.append(row["id"])
            got[row["id"]] = None if row["name"] in latched else _answer(row, refusing)
            latched |= {row["name"]} & refusing
        return got

    done, down = netoutbox.drain(cfg, host, hop, batch=batch, batch_max=batch_max)

    assert not down
    assert len(carried) == len(set(carried))  # O1
    target = dict(rows)
    healthy = [rid for rid, t in rows if t not in refusing]
    kept = [rid for rid, t in rows if t in refusing]
    assert done == dict.fromkeys(healthy, 0)  # O2
    assert [r["id"] for r in netoutbox.pending(cfg, host)] == kept
    heads = {next(rid for rid, name in rows if name == t) for t in refusing & set(backlog)}
    assert heads <= set(carried)
    if not batching:
        assert set(carried) & set(kept) == heads
    queue_order = [rid for rid, _ in rows]
    for t in set(backlog):  # O3
        seen = [rid for rid in carried if target[rid] == t]
        assert seen == sorted(seen, key=queue_order.index)
