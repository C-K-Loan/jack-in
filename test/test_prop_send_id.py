"""The send id a caller holds: plan, claim and nested sends (Fable lane 4, implicit invariants).

`cct send` plans an id before anything is typed (`sendledger.plan`), the outbox row that opens the
send claims it (`claim_id`), and the wrapper files the rc under it (`sendasync.run_recorded`).
`cct send --async` prints that id and `--status <id>` answers from its record. The plan is one
module-level slot, so the rule nobody wrote down is about what ELSE opens a row while it is set:
a notice sent from inside the send (an alert, a "your queued message was dropped") is a send of
its own. Stated against the real `sendledger`, `outbox` and `sendasync` (the typing is left
out), over generated processes: several wrapped sends in a row (the batch receiver), each a mix
of its own row, notices nested one or two deep (some refused), ended by an rc, a refusal or a
crash, with in-process senders (monitor, ttl) in between:

  N1  ONE ROW, ONE ID. Every outbox row has its own id.
  N2  THE PLANNED ID GOES TO THE CALLER'S OWN ROW. The first row the caller opens itself carries
      it; a notice sent under `stash()` never does, however deep and whether it fails or not, and
      the plan is still there for the caller afterwards.
  N3  THE RECORD UNDER THE ID IS THE CALLER'S MESSAGE. It names the caller's target and ends
      `done` with the rc the caller saw. A crash is a failure (W3) only while the message cannot
      have left: after the caller's own row it is `unconfirmed`, never "send it again". A send
      that never reached its row leaves no record (an async child: a bare one with the rc).
  N4  NOTHING LEAKS TO THE NEXT SEND. After a wrapped send, returned, refused or crashed, no id
      is planned and no wrapper is counted: the next in-process row gets a fresh id and ends
      `done` with its own rc; every other row has its verdict on its own record.
  N5  The three notice paths below each send one row of their own, to the notice's target.

One counterexample, the last test (strict xfail: no fix PR yet; write-up with the repro in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 3"):

  X10 Only `alerts.note_unknown_sender` hides the plan. The other notices call
      `alerts._deliver` directly; three of them run when the caller has NO row of its own (a
      remote send whose ssh is refused, a queued remote message given up on, the dropped-send
      sweep after a refused send), so the notice takes the caller's id and `--status` describes
      the notice.
"""

import contextlib
import functools
import itertools
import os
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import alerts, messaging, outbox, queuewatch, remote, sendasync, sendledger
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_OK, EXIT_UNCONFIRMED, CctError

_seq = itertools.count()
ACT = st.one_of(
    st.just(("own", 0, False)),
    st.tuples(st.just("notice"), st.integers(1, 2), st.booleans()),  # depth, refused
)
END = st.one_of(
    st.tuples(st.just("return"), st.sampled_from([EXIT_OK, EXIT_UNCONFIRMED])),
    st.tuples(st.just("refuse"), st.sampled_from([EXIT_BLOCKED, EXIT_FAILED])),
    st.just(("crash", EXIT_FAILED)),
)
CLI = st.tuples(st.just("cli"), st.lists(ACT, max_size=4), END, st.booleans())  # ..., async child
ITEM = st.one_of(CLI, st.just(("inproc", [], ("return", EXIT_OK), False)))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("sendid")


def _cfg(home):
    d = home / f"w{next(_seq)}"
    env = {"HOME": str(d), "CCT_DIR": str(d / "cct"), "CCT_TEST_MODE": "1"}
    cfg = Config.from_env({**env, "CCT_ALERT_TARGET": "boss"})
    os.makedirs(cfg.cct_dir)
    sendledger.unplan()  # the plan is process state: every example starts with none
    return cfg


def _send(cfg, log, kind, to):
    """What `messaging.send` does to the outbox and the ledger, without a pane."""
    mid = outbox.open_row(cfg, to, sender="s", text="t", pane_text="t")
    outbox.mark_entered(cfg, to, mid)
    outbox.close(cfg, to, mid, "confirmed", EXIT_OK)
    log.append((kind, to, mid))
    return EXIT_OK


def _notice(cfg, log, depth, refused):
    """A notice sent from inside a send, the way `alerts.note_unknown_sender` sends it."""
    with contextlib.suppress(CctError), sendledger.stash():
        for _ in range(depth - 1):  # the notice's own send raises a notice
            _notice(cfg, log, 1, refused)
        _send(cfg, log, "notice", "boss")
        if refused:
            raise CctError("the notice target refused", EXIT_BLOCKED)


def _body(cfg, log, acts, end):
    for kind, depth, refused in acts:
        if kind == "own":
            _send(cfg, log, "own", "bob")
        else:
            _notice(cfg, log, depth, refused)
    how, rc = end
    if how == "refuse":
        raise CctError("refused", rc)
    if how == "crash":
        raise RuntimeError("died")
    return rc


@given(st.lists(ITEM, max_size=3))
@example(
    [("cli", [("notice", 2, True), ("own", 0, False), ("notice", 1, False), ("own", 0, False)],
      ("return", EXIT_UNCONFIRMED), False),
     ("inproc", [], ("return", EXIT_OK), False),
     ("cli", [("notice", 1, False)], ("refuse", EXIT_BLOCKED), False),
     ("cli", [], ("crash", EXIT_FAILED), True),
     ("cli", [("own", 0, False)], ("crash", EXIT_FAILED), False)]
)  # fmt: skip
def test_n1_n4_the_planned_id_goes_to_the_callers_own_row_and_nowhere_else(home, items):
    cfg = _cfg(home)
    rows = []  # (kind, target, id, sent inside a wrapped send) of every row of the process
    for kind, acts, end, child in [*items, ("inproc", [], ("return", EXIT_OK), False)]:
        log = []
        if kind == "inproc":  # monitor, ttl, the reaper: no plan, no wrapper
            _send(cfg, log, "inproc", "bob")
            rows += [(*row, False) for row in log]
            continue
        mid = sendledger.plan()  # cli.cmd_send
        seen = EXIT_FAILED  # what a crash is recorded as (W3)
        with contextlib.suppress(RuntimeError):
            try:
                fn = functools.partial(_body, cfg, log, acts, end)
                seen = sendasync.run_recorded(cfg, mid, fn, create=child)
            except CctError as e:
                seen = e.exit_code
        own = [m for k, _to, m in log if k == "own"]
        if end[0] == "crash" and own:  # it may have left: rc 3 would say "send it again"
            seen = EXIT_UNCONFIRMED
        assert own[:1] == [mid][: len(own)]  # N2: the caller's first own row ...
        assert mid not in [m for k, _to, m in log if k == "notice"] + own[1:]  # ... and no other
        rec = sendledger.load(cfg, mid)
        if own:  # N3
            assert (rec["to"], rec["state"], rec["rc"]) == ("bob", "done", seen)
        else:
            assert rec == (None if not child else {**rec, "state": "done", "rc": seen})
            assert "to" not in (rec or {})
        rows += [(*row, True) for row in log if row[2] != mid]

    ids = [m for _k, _to, m, _w in rows]
    assert len(set(ids)) == len(ids) and all(map(sendledger.valid_id, ids))  # N1
    for kind, to, mid, wrapped in rows:  # N4
        rec = sendledger.load(cfg, mid)
        assert rec["to"] == to
        assert rec.get("rc", rec.get("rc_verdict")) == EXIT_OK
        assert (rec["state"], "rc" in rec) == (("closed", False) if wrapped else ("done", True))
        assert kind != "inproc" or not wrapped
    assert rows[-1][0] == "inproc"  # the row after everything: nothing planned, nothing wrapped


def _queue_row():
    return {"name": "x", "origin": "boss", "msg": "hi", "sender": "boss", "target": "x"}


SITES = {
    "a queued remote message is given up on": lambda cfg: remote._notify(
        cfg, "otherhost", _queue_row(), "gave up"
    ),
    "ssh to the target host is refused": lambda cfg: remote._alert_refused(
        cfg, "otherhost", "Permission denied"
    ),
    "the sweep finds a dropped queued send": lambda cfg: queuewatch._tell(
        cfg, {**_queue_row(), "payload": "hi"}, "dropped"
    ),
}
SITE = st.sampled_from(sorted(SITES))


def _notice_with_no_row_of_the_callers_own(home, site):
    """Run a wrapped send that opens no row of its own while the real notice path fires."""
    cfg = _cfg(home)
    log = []
    mid = sendledger.plan()
    with (
        mock.patch.object(messaging, "send", lambda c, _w, to, *_a, **_kw: _send(c, log, "n", to)),
        mock.patch.object(alerts, "_route", return_value="live"),
    ):
        rc = sendasync.run_recorded(cfg, mid, lambda: (SITES[site](cfg), EXIT_FAILED)[1])
    return cfg, mid, rc, log


@given(SITE)
def test_n5_each_notice_path_is_a_send_of_its_own(home, site):
    _cfg_, _mid, rc, log = _notice_with_no_row_of_the_callers_own(home, site)
    assert rc == EXIT_FAILED
    assert [(kind, to) for kind, to, _m in log] == [("n", "boss")]


@pytest.mark.xfail(strict=True, reason="X10: a notice takes the caller's send id (no fix PR yet)")
@given(SITE)
@example(sorted(SITES)[1])
def test_x10_a_notice_sent_inside_a_send_never_takes_the_callers_id(home, site):
    cfg, mid, _rc, log = _notice_with_no_row_of_the_callers_own(home, site)
    assert (mid in [m for _k, _to, m in log], sendledger.load(cfg, mid)) == (False, None)
