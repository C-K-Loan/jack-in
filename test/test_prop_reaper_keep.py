"""W2: whatever a sweep is doing when the KEEP lands, the session is not reaped while it holds."""

import dataclasses
import io
import tempfile
from unittest import mock

import proptest_gens  # noqa: F401 -- loads the hypothesis profile
from hypothesis import example, given
from hypothesis import strategies as st

from cct import messaging, monitor, reaper, status
from cct.config import Config

NOW = 1_000_000.0
DEFER = 3600.0
# the moments of one sweep a KEEP can land at (mark_asked's inside: formal/reaper_keep.py, threads)
MOMENTS = ["between sweeps", "while the ask goes out", "after decide"]
STEPS = st.lists(
    st.tuples(st.integers(1, 2000), st.sampled_from([None, *MOMENTS])), min_size=1, max_size=8
)


class _Tmux:
    def __init__(self):
        self.killed = 0

    def window_activity(self, name):
        return NOW - 86400

    def kill_session(self, name):
        self.killed += 1
        return True


@given(STEPS)
@example([(1, None), (901, "after decide")])  # the order that reaped before the fix
def test_a_kept_session_is_not_reaped(steps):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config.from_env({"HOME": tmp, "CCT_DIR": tmp + "/cct", "CCT_PROFILE": tmp + "/none"})
        cfg = dataclasses.replace(cfg, env={**cfg.env, "CCT_REAP_KEEP_DEFER": str(DEFER)})
        cfg.ensure_dirs()
        world = type("W", (), {"tmux": _Tmux()})()
        clock, moment, kept_until, late = [NOW], [None], [0.0], []

        def at(here):
            if moment[0] == here:
                moment[0] = None
                kept_until[0] = reaper.record_keep(cfg, "x", now=clock[0])

        def send(*_a, **_kw):
            at("while the ask goes out")
            return 0

        def guards(*_a):
            at("after decide")

        with (
            mock.patch.object(messaging, "send", send),
            mock.patch.object(monitor, "reap_block", guards),
            mock.patch.object(monitor, "log_message", return_value=None),
            mock.patch.object(status, "drop", return_value=None),
        ):
            for dt, moment[0] in steps:
                clock[0] += dt
                at("between sweeps")
                before = world.tmux.killed
                monitor._reap_stage(
                    cfg,
                    world,
                    "x",
                    "on",
                    3600,
                    (),
                    clock[0],
                    io.StringIO(),
                    900.0,
                    {},
                    [5],
                    lambda: clock[0],
                )
                late.append(world.tmux.killed > before and kept_until[0] > clock[0])
        assert not any(late), late
