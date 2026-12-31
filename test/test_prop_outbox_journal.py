"""The local send journal as properties (Fable lane 4, implicit invariants; theme: send).

"At most one delivery per message" on one host rests on three rules nobody wrote down as a
check. They are stated here against the real `cct.outbox` store, over generated programs of
journal calls (several sends to one target, some by a writer that is gone, in any order,
including calls that arrive AFTER a row was closed):

  J1  THE JOURNAL IS ITS MODEL. After every call, `inflight` is exactly the sends that were
      opened and not closed, in open order, each in the state its last call left it in. A closed
      send never comes back, whatever is written about it later, and the compaction that runs on
      every close changes nothing a reader can see. A closed send's text is gone from the file.
  J2  STRANDED = IN FLIGHT AND THE WRITER IS GONE (minus the caller's own row). Only these rows
      are ever handed to the replayer, so a live sender's row is never typed by someone else.
  J3  A RETRY CLOSES ONLY ITS OWN NEVER-TYPED COPIES. `supersede_retried` closes exactly the
      stranded rows that are still `open`, not parked, and carry the same sender, text, pane
      text and priority; every other row is left as it was.
  J4  AN ENTERED ROW IS NEVER RE-TYPED WITHOUT EVIDENCE. `_decide` answers RETYPE for an entered
      row only when there is a transcript that records every message (not opencode's) and the
      verify window since the Enter has closed; with no transcript the answer is BLIND, inside
      the window it is WAIT. A row that never fired Enter is always RETYPE. `_plan` hands the
      replayer no WAIT.

Not covered here: the keystrokes of `replay` itself (test_obx.py drives those with a pane), the
send record (#1416, #1425) and the cross-host outbox (#1421, #1436).
"""

import contextlib
import itertools
import time

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from conftest import Iso
from hypothesis import example, given
from hypothesis import strategies as st

from cct import opencodeid, outbox

_seq = itertools.count()
PRIORITY = ("normal", "high")
UPDATE = {
    "entered": {"state": "entered"},
    "unenter": {"state": "open"},
    "park": {"parked": True},
}
CALL = {"entered": outbox.mark_entered, "unenter": outbox.unenter, "park": outbox.park}
# (verb, k, flag): open = payload k, flag says the writer is gone; the others pick the k-th
# opened send (closed ones included); close's flag is `replay`
OPS = st.lists(
    st.tuples(
        st.sampled_from(["open", "open", "entered", "unenter", "park", "close"]),
        st.integers(0, 5),
        st.booleans(),
    ),
    max_size=14,
)


@pytest.fixture(scope="module")
def cfg():
    box = Iso()
    yield box.cfg
    box.kill_server()


@contextlib.contextmanager
def _writer(gone):
    """Open a row as a writer that is gone: its recorded start time is not this process's."""
    real = outbox._proc_start
    outbox._proc_start = (lambda _pid: "1") if gone else real
    try:
        yield
    finally:
        outbox._proc_start = real


def _open(cfg, name, k, gone):
    with _writer(gone):
        return outbox.open_row(
            cfg,
            name,
            sender="s",
            text=f"t{k % 2}",
            pane_text=f"p{k % 2}",
            priority=PRIORITY[k // 2 % 2],
        )


def _run(cfg, name, ops):
    """Apply `ops` to the real journal and to the model, checking J1 and J2 after every call."""
    model, ids, gone = {}, [], set()
    for verb, k, flag in ops:
        if verb == "open":
            mid = _open(cfg, name, k, flag)
            ids.append(mid)
            model[mid] = {"state": "open", "parked": False, "k": k % 4}
            gone.update({mid} if flag else ())
        elif ids:
            mid = ids[k % len(ids)]
            if verb == "close":
                outbox.close(cfg, name, mid, "ok", 0, replay=flag)
                model.pop(mid, None)
            else:
                CALL[verb](cfg, name, mid)
                model.get(mid, {}).update(UPDATE[verb])
        _check(cfg, name, model, ids, gone)
    return model, ids, gone


def _check(cfg, name, model, ids, gone):
    rows = outbox.inflight(cfg, name)
    seen = [(r["id"], r["state"], bool(r.get("parked"))) for r in rows]
    assert seen == [(m, v["state"], v["parked"]) for m, v in model.items()]  # J1
    assert all(("entered_t" in r) == (r["state"] == "entered") for r in rows)
    assert outbox.has_rows(cfg, name) or not model
    closed = set(ids) - set(model)
    kept = [r for r in outbox._rows(cfg, name) if r["op"] == "open" and r["id"] in closed]
    assert kept == []  # the text of a closed send is not kept
    stranded = [m for m in model if m in gone]
    assert [r["id"] for r in outbox.stranded(cfg, name)] == stranded  # J2
    assert [r["id"] for r in outbox.stranded(cfg, name, exclude=(ids or [""])[0])] == [
        m for m in stranded if m != ids[0]
    ]


@given(OPS)
@example([("entered", 0, False), ("open", 0, True), ("close", 0, True), ("park", 0, False)])
@example(
    [("open", 1, True), ("open", 2, False), ("entered", 0, False), ("park", 1, False),
     ("close", 0, False), ("entered", 0, False), ("unenter", 1, False), ("close", 1, True)]
)  # fmt: skip
def test_j1_j2_the_journal_is_its_model_and_stranded_means_writer_gone(cfg, ops):
    name = Iso.name(f"jrn{next(_seq)}")
    model, _ids, _gone = _run(cfg, name, ops)
    # closing what is left (and one more send) removes the file: nothing is in flight. The extra
    # send matters: a call written about an ALREADY closed send leaves a file with no row in
    # flight until the next close compacts it (harmless: `has_rows` is only a hint to look).
    for mid in [*model, _open(cfg, name, 0, False)]:
        outbox.close(cfg, name, mid, "ok", 0)
    assert outbox.inflight(cfg, name) == []
    assert not outbox.has_rows(cfg, name)


@given(OPS)
@example([*[("open", k, True) for k in (0, 0, 1, 2)], ("open", 0, False), ("entered", 0, False),
          ("open", 0, True), ("park", 5, False)])  # fmt: skip
def test_j3_a_retry_closes_only_its_own_never_typed_copies(cfg, ops):
    name = Iso.name(f"jrn{next(_seq)}")
    model, ids, gone = _run(cfg, name, ops)
    assert outbox.supersede_retried(cfg, name, "0" * 32) == []  # not a row here: nothing closed
    own = _open(cfg, name, 0, False)
    twins = [
        m for m, v in model.items() if m in gone and v == {"state": "open", "parked": False, "k": 0}
    ]
    assert outbox.supersede_retried(cfg, name, own) == twins
    model = {m: v for m, v in model.items() if m not in twins}
    model[own] = {"state": "open", "parked": False, "k": 0}
    _check(cfg, name, model, [*ids, own], gone)


NOW = time.time()
ROW = st.fixed_dictionaries(
    {
        "state": st.sampled_from(["open", "entered", "", "closed"]),
        "entered_t": st.sampled_from([None, 0, "soon", NOW - 86400.0, NOW + 86400.0]),
    }
)
TRANSCRIPT = st.sampled_from([None, "", "/t/a.jsonl", "/t/a" + opencodeid.SUFFIX])


@given(ROW, TRANSCRIPT)
@example({"state": "entered", "entered_t": NOW + 86400.0}, "/t/a.jsonl")
@example({"state": "entered", "entered_t": "soon"}, "/t/a.jsonl")
@example({"state": "entered", "entered_t": 0}, None)
@example({"state": "entered", "entered_t": 0}, "/t/a" + opencodeid.SUFFIX)
@example({"state": "open", "entered_t": None}, "")
def test_j4_an_entered_row_is_never_retyped_without_evidence(cfg, row, jf):
    verdict = outbox._decide(cfg, row, jf)
    entered = row["state"] == "entered"
    window_open = entered and row["entered_t"] == NOW + 86400.0
    records_all = bool(jf) and not jf.endswith(opencodeid.SUFFIX)
    want = outbox.RETYPE
    if entered and not jf:
        want = outbox.BLIND
    elif window_open:
        want = outbox.WAIT
    elif entered and not records_all:
        want = outbox.BLIND
    assert verdict == want
    assert (verdict != outbox.RETYPE) or not entered or (records_all and not window_open)
    planned = outbox._plan(cfg, [] if window_open else [row], jf, 0.0)
    assert [v for _row, v in planned] == [] if window_open else [verdict]
