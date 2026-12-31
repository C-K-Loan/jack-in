"""W7: a send made while its thread holds a served ticket never waits, on itself or on a peer."""

import contextlib
import dataclasses
import tempfile
import threading
from unittest import mock

import proptest_gens  # noqa: F401 -- loads the hypothesis profile
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import boxstuck, config, throttle

TARGETS = st.sampled_from(["x", "y", "z"])


def _cfg(tmp):
    return dataclasses.replace(
        config.Config.from_env({"HOME": tmp, "CCT_DIR": tmp + "/cct"}),
        send_stamp_dir=tmp,
        send_lock_timeout=300.0,
    )


class _Slept(Exception):
    pass


@given(st.lists(TARGETS, max_size=4), TARGETS, st.lists(TARGETS, max_size=5))
@example([], "x", ["x"])  # the self-wait
@example(["y"], "x", ["y"])  # the swapped pair: a peer holds y
def test_only_the_outermost_ticket_ever_waits(peers, first, nested):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _cfg(tmp)
        other = [throttle.take_ticket(cfg, t) for t in peers]  # other senders, ahead of us
        with mock.patch.object(throttle.time, "sleep", side_effect=_Slept):
            outer = throttle.take_ticket(cfg, first)
            ahead = first in peers
            with pytest.raises(_Slept) if ahead else contextlib.nullcontext():
                outer.wait()  # FIFO still holds for a send that is not nested
            for t in other:
                t.release()
            outer.wait()
            inner = [throttle.take_ticket(cfg, t) for t in nested]
            late = [throttle.take_ticket(cfg, t) for t in peers]
            for t in inner:
                t.wait()
        for t in [*inner, *late, outer]:
            t.release()


def test_a_released_ticket_no_longer_skips_the_queue(tmp_path):
    cfg = _cfg(str(tmp_path))
    done = throttle.take_ticket(cfg, "x")
    done.wait()
    done.release()
    holder = throttle.take_ticket(cfg, "y")  # taken, never waited on
    mine = throttle.take_ticket(cfg, "y")
    with mock.patch.object(throttle.time, "sleep", side_effect=_Slept), pytest.raises(_Slept):
        mine.wait()
    mine.release()
    holder.release()


def test_a_ticket_served_in_another_thread_does_not_count(tmp_path):
    cfg = _cfg(str(tmp_path))
    elsewhere = throttle.take_ticket(cfg, "x")
    t = threading.Thread(target=elsewhere.wait)
    t.start()
    t.join(10)
    mine = throttle.take_ticket(cfg, "x")
    with mock.patch.object(throttle.time, "sleep", side_effect=_Slept), pytest.raises(_Slept):
        mine.wait()
    mine.release()
    elsewhere.release()


@pytest.mark.parametrize(("dest", "told"), [("stuck", []), ("boss", ["boss"])])
def test_the_stuck_box_alert_never_goes_to_the_stuck_box(tmp_path, dest, told):
    cfg = dataclasses.replace(_cfg(str(tmp_path)), alert_target=dest)
    got = []
    with (
        mock.patch.object(boxstuck, "_manager", return_value=dest),
        mock.patch("cct.alerts._route", return_value="live"),
        mock.patch("cct.alerts._deliver", side_effect=lambda c, w, d, r, t: got.append(d)),
    ):
        boxstuck._tell_owner(cfg, None, "stuck", "text")
    assert got == told
