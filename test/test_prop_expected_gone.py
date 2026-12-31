"""Bug-class properties: a kill marker explains only the death of the session it ended (#1445).

`cct kill` leaves an expected-gone marker so the watcher, auto-revive and the pty holder read the
pane's disappearance as "cct did this" and leave the agent alone. Before #1445 the marker stayed
on disk for good: the agent was launched again, its tmux server crashed days later, and the old
marker made that real death read as the old kill. Nothing revived the agent and nothing said so.

The real `panegone.expect`, `started` and `is_expected` run here on a temp dir over a generated
history of two agents on a simulated clock (kills, launches, launches reported late, waits):

  X1  after a launch, the kill before it explains nothing: the next death is unexpected
  X2  a kill of the NEW session stays explained, also when the launch is reported after it
  X3  a kill explains a death for a limited time only: 600 s, or CCT_AUTOREVIVE_MAX_AGE if that
      is longer (an unreadable value changes nothing)
  X4  one agent's kills and launches never change what is expected of another
"""

import itertools
import os
from unittest.mock import patch

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import panegone
from cct.config import Config

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=200)

START = 1_800_000_000.0
AGENTS = ["alpha", "beta"]
WAIT = st.sampled_from([0, 1, 30, 599, 600, 601, 3599, 3600, 3601, 90_000])
EVENT = st.tuples(
    WAIT,
    st.sampled_from(AGENTS),
    st.sampled_from(["kill", "launch", "launch", "launch_reported_late"]),
)
MAX_AGE = st.sampled_from(["", "60", "3600", "an hour"])

_dirs = itertools.count()


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("expectedgone")


def _cfg(home, max_age):
    root = home / f"d{next(_dirs)}"
    return Config.from_env(
        {
            "HOME": str(root),
            "CCT_DIR": str(root / "cct"),
            "CCT_HOST": "boxa",
            "CCT_AUTOREVIVE_MAX_AGE": max_age,
        }
    )


def _kill(cfg, name, now):
    """`cct kill` at `now`: the marker is written, with the simulated time as its file time."""
    panegone.expect(cfg, name)
    marker = os.path.join(panegone._marker_dir(cfg), name)
    os.utime(marker, (now, now))


def _expected(cfg, now):
    with patch.object(panegone.time, "time", lambda: now):
        return {name: panegone.is_expected(cfg, name) for name in AGENTS}


@BUGPROP
@given(st.lists(EVENT, min_size=1, max_size=8), MAX_AGE)
@example([(0, "alpha", "kill"), (5, "alpha", "launch"), (90_000, "alpha", "launch")], "").via(
    "#1445: killed, launched again, and the old marker was still there days later"
)
@example([(0, "alpha", "launch"), (5, "alpha", "kill"), (1, "alpha", "launch_reported_late")], "")
@example([(0, "alpha", "kill"), (601, "beta", "kill")], "an hour")
@example([(0, "alpha", "kill"), (3600, "beta", "kill"), (1, "beta", "launch")], "3600")
def test_x1_to_x4_a_kill_marker_explains_only_the_death_it_caused(home, history, max_age):
    cfg = _cfg(home, max_age)
    limit = max(panegone.EXPECT_TTL, float(max_age) if max_age.isdigit() else 0.0)
    now = START
    killed_at = {}  # the model: when each agent's CURRENT session was killed, if it was
    for wait, name, what in history:
        now += wait
        if what == "kill":
            _kill(cfg, name, now)
            killed_at[name] = now
        else:
            launched = now - 10 * (what == "launch_reported_late")
            panegone.started(cfg, name, launched)
            if killed_at.get(name, launched + 1) <= launched:  # X1; a later kill stays (X2)
                del killed_at[name]

        assert _expected(cfg, now) == {  # X3 at once, X4 for the agent nothing happened to
            agent: agent in killed_at and now - killed_at[agent] <= limit for agent in AGENTS
        }
    later = now + limit + 1
    assert _expected(cfg, later) == dict.fromkeys(AGENTS, False)  # X3: nothing lasts
