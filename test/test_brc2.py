"""BRC2 section — the BOUNDED-PARALLEL broadcast fan-out (TEST_SPEC §62).

Unit tier on purpose: `broadcast.send` is stubbed, so these observe the FAN-OUT
SHAPE (overlap, output order, the worker bound) without tmux. The integration
behaviour of a single delivery stays in test_brc.py.

Every concurrency fact here is forced with a Barrier or an Event rather than a
sleep: a stopwatch assertion would only be PROBABLY red when the fan-out goes
sequential, and would flake on a loaded box. A barrier that nobody else reaches
times out the same way on every machine.
"""

import dataclasses
import io
import threading

import pytest

from cct import broadcast
from cct.errors import failed
from cct.resolve import World

# Generous because it is a FAILURE deadline, never a success condition: the test
# proceeds the instant both workers arrive, and only waits this long when the
# property is actually broken.
BARRIER_TIMEOUT = 20

# THE ONE PLACE A CLOCK CONSTANT IS CORRECT HERE, and it is worth saying why rather than
# letting it look like the bare-sleep habit. Proving concurrency <= N means observing the
# ABSENCE of an (N+1)th worker, and absence cannot be polled: every other fact in this file
# is a positive one, so it waits on a Barrier or an Event and returns the instant it holds.
# A barrier of N+1 parties can never clear against a pool of N, so this value is the cost of
# the proof, paid once per run, not a guess at how long something takes.
BOUND_TIMEOUT = 2.0


def _run(iso, names, workers=None, msg="hi"):
    """Drive broadcast() over explicit names, returning (rc, stderr_text)."""
    cfg = iso.cfg if workers is None else dataclasses.replace(iso.cfg, broadcast_workers=workers)
    buf = io.StringIO()
    rc = broadcast.broadcast(cfg, World(cfg), msg, names=list(names), out=buf)
    return rc, buf.getvalue()


def test_bf_05_the_fanout_holds_two_targets_in_flight_at_the_same_time(iso, monkeypatch):
    """THE point of the unit: 20 busy targets at ~15 s each was 5 minutes of wall
    clock. A two-party barrier can only be cleared if both sends are live at once,
    so the OLD sequential loop cannot pass this — it is not merely slower."""
    gate = threading.Barrier(2, timeout=BARRIER_TIMEOUT)
    monkeypatch.setattr(broadcast, "send", lambda *a, **k: (gate.wait(), 0)[1])
    rc, _ = _run(iso, ["one", "two"])
    assert rc == 0  # both cleared the barrier -> both were in flight together
    assert not gate.broken


def test_bf_06_failures_print_in_target_order_not_completion_order(iso, monkeypatch):
    """`ex.map` keeps the caller's order, so the summary is stable no matter which
    target happens to finish first. `as_completed` would reorder it by luck, and a
    broadcast whose report shuffles between runs cannot be diffed."""
    first_may_finish = threading.Event()

    def stub(_cfg, _world, name, _msg, **_kw):
        if name == "zeta":  # the LAST target finishes FIRST, deterministically
            first_may_finish.set()
            raise failed("zeta exploded")
        if name == "alpha":
            assert first_may_finish.wait(BARRIER_TIMEOUT)  # ordered by event, not by sleep
            raise failed("alpha exploded")
        return 0

    monkeypatch.setattr(broadcast, "send", stub)
    rc, err = _run(iso, ["alpha", "beta", "zeta"])
    assert rc == 3  # two of three failed
    assert err.index("alpha exploded") < err.index("zeta exploded")
    assert "2 failed" in err and "1 ok" in err


def test_bf_07_a_zero_worker_setting_degrades_to_sequential_not_a_crash(iso, monkeypatch):
    """CCT_BROADCAST_WORKERS is read straight off the environment, so 0 is reachable
    by an operator. ThreadPoolExecutor(max_workers=0) raises ValueError, which would
    turn a tuning knob into a crashed broadcast; the max(1, ...) floor makes it mean
    'sequential' instead."""
    seen = []
    monkeypatch.setattr(broadcast, "send", lambda _c, _w, n, _m, **_k: (seen.append(n), 0)[1])
    rc, err = _run(iso, ["a", "b", "c"], workers=0)
    assert rc == 0
    assert seen == ["a", "b", "c"]  # one worker, so arrival order is target order
    assert "3 ok, 0 failed" in err


def test_bf_08_one_worker_is_exactly_the_old_sequential_path(iso, monkeypatch):
    """ONE PATH, NOT TWO: the knob at 1 must reproduce what the `for` loop did, so
    there is no second code path to leave uncovered. A single-worker pool has at
    most one thread, so both facts below are forced, not lucky.

    WHAT THIS DOES NOT PROVE: that the bound is honored at all. Measured — a pool
    with max_workers=4 running this instant stub used ONE thread in 75 of 200 runs,
    because ThreadPoolExecutor reuses an idle thread instead of growing. Proving an
    upper bound needs a wait for an arrival that never comes, i.e. a timeout
    assertion, so the "knob ignored" arm is a DECLARED survivor (TEST_SPEC §62)
    rather than a test that passes for luck's reasons.
    """
    threads, arrived = set(), []

    def stub(_cfg, _world, name, _msg, **_kw):
        threads.add(threading.current_thread().name)
        arrived.append(name)
        return 0

    monkeypatch.setattr(broadcast, "send", stub)
    rc, err = _run(iso, ["a", "b", "c", "d"], workers=1)
    assert rc == 0
    assert len(threads) == 1  # one worker thread did every send
    assert arrived == ["a", "b", "c", "d"]  # and in target order, like the old loop
    assert "4 ok, 0 failed" in err


def test_bf_09_concurrency_never_exceeds_the_bound(iso, monkeypatch):
    """BRC-02's REPLACEMENT PROPERTY, pinned (TEST_SPEC §62, amending §7).

    The old spec line said "never parallel" and its test asserted only the throttle's
    min-gap, so the claim was never actually pinned — the fan-out could have gone parallel
    at any time and test_brc_02 would have stayed green. The property that replaces it is
    "bounded-parallel across targets, exactly-once per target", and this is the bounded
    half: three targets through a pool of two can never put three sends in flight, so a
    three-party barrier MUST break. Drop the cap and all three arrive, the barrier clears,
    and no exception escapes.

    TARGETS == PARTIES, AND THAT IS LOAD-BEARING. My first version used FOUR targets and
    the arm SURVIVED, because a barrier that fills RESETS: three of the four cleared it,
    the fourth then waited alone on the fresh generation and broke it on timeout, so
    BrokenBarrierError was raised whether the cap held or not and the test passed either
    way. With no spare target there is no second generation to break.

    MEASURED WHY IT IS A BARRIER AND NOT A THREAD COUNT: ThreadPoolExecutor reuses an idle
    thread instead of growing, so a pool of 4 running an instant body used exactly ONE
    thread in 75 of 200 runs. Counting threads, or counting peak overlap, would have passed
    under a broken bound more often than not.
    """
    gate = threading.Barrier(3, timeout=BOUND_TIMEOUT)  # one more party than the pool allows
    monkeypatch.setattr(broadcast, "send", lambda *a, **k: gate.wait())
    with pytest.raises(threading.BrokenBarrierError):
        _run(iso, ["a", "b", "c"], workers=2)
    assert gate.broken  # nobody ever assembled a third concurrent send


def test_bf_10_an_unconfirmed_delivery_is_reported_as_such_never_as_ok(iso, monkeypatch):
    """send() returns rc 5 (typed, Enter fired, NO transcript proof) as a plain return, and the
    fan-out used to drop that return on the floor: 'N ok' with exit 0 for N sends nobody could
    confirm. The rc is the verdict. 5 anywhere with nothing worse -> exit 5 and a '?' row;
    a 3 anywhere -> exit 3; all 0 -> exit 0, byte-identical summary to before."""
    verdict = {"a": 0, "b": 5, "c": 0}
    monkeypatch.setattr(broadcast, "send", lambda _c, _w, n, _m, **_k: verdict[n])
    rc, err = _run(iso, ["a", "b", "c"])
    assert rc == 5
    assert "2 ok, 0 failed, 1 unconfirmed" in err
    assert "? b: delivered-unconfirmed" in err and "rc 5" in err
    # a hard failure outranks an unconfirmed one
    verdict["c"] = 3
    rc, err = _run(iso, ["a", "b", "c"])
    assert rc == 3
    assert "1 ok, 1 failed, 1 unconfirmed" in err and "✗ c: rc 3" in err
    # all confirmed: the old summary, unchanged
    verdict.update(b=0, c=0)
    rc, err = _run(iso, ["a", "b", "c"])
    assert rc == 0 and "3 ok, 0 failed\n" in err and "unconfirmed" not in err


def test_bf_11_an_explicit_name_given_twice_is_delivered_once(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(broadcast, "send", lambda _c, _w, n, _m, **_k: (seen.append(n), 0)[1])
    rc, err = _run(iso, ["dup", "other", "dup"])
    assert rc == 0 and seen == ["dup", "other"] and "2 ok" in err


def test_bf_07_a_held_target_is_labelled_not_printed_as_a_bare_rc(iso, monkeypatch):
    """#129/#140 completed: a target whose harness HELD the message comes back rc 8 with no
    error text (send() returns the verdict, it does not raise), and the summary names the
    class -- `held-by-inbound-gate` -- rather than printing `rc 8`. A held target still counts
    as failed (nothing to retry, but nothing reached Claude). A refusal that RAISED with rc 8
    keeps its own message."""
    from cct.errors import EXIT_HELD, CctError

    def stub(_cfg, _world, name, _msg, **_kw):
        if name == "held":
            return EXIT_HELD
        if name == "loud":
            raise CctError("loud: held with words", EXIT_HELD)
        return 0

    monkeypatch.setattr(broadcast, "send", stub)
    rc, err = _run(iso, ["fine", "held", "loud"])
    assert rc == 3
    assert "✗ held: held-by-inbound-gate (rc 8: reached its harness, not Claude)" in err
    assert "✗ loud: loud: held with words" in err and "rc 8" not in err.split("loud:")[1]
    assert "1 ok, 2 failed" in err
