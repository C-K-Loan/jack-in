"""Bug-class properties: a revive queue that lives across events (#1445, the daemon sweep).

After an unexpected tmux death the watcher (`autorevive.tick`) revives the agents that were live,
a few at a time with a gap between the batches. The queue therefore lives for minutes, and three
bugs came from treating it as if nothing happened meanwhile:

  * a SECOND tmux death while the queue was being drained replaced the queue: the agents of the
    first death that were still waiting were never revived
  * a queued agent was revived at its turn as it had been judged at the death: one the human
    stopped with `cct kill` in between came back, one whose holder ran again was doubled
  * a holder that went down late pulled the next batch forward, so the gap that protects the
    host after a crash was gone exactly when most agents came at once

The real `tick` runs here on a temp CCT_DIR (its state file, lock, log and the spawn locks are
real) against a small world the test owns: a tmux that is up or down and has sessions, and per
agent whether it is live, crashed, still held by its pty holder, or stopped by the human.
`recover.plan` and `recover._revive` answer from that world. Generated: the fleet, the batch
size, and a sequence of ticks at generated times with generated load, tmux deaths (each agent
drawn as crashed or held), holders going down and coming back, `cct kill` of a waiting agent and
a start by hand.

  Q1  no agent is revived while it is live, held or stopped, so never twice and never against
      the human
  Q2  one tick revives at most a batch, and two batches are a gap apart unless a death lies
      between them
  Q3  nothing is lost: once the holders are down and time passes, every agent that died and was
      not stopped is live again, whatever was queued when the next death came
  N10 (expected failure) the same when tmux dies again right after a batch, before the next
      tick. The tick lists the sessions first and revives afterwards, so the agents it revived
      are not in its snapshot; they were never seen live by the watcher and the second death
      does not queue them. In Q1 to Q3 a death comes only after a tick that saw every session.
"""

import dataclasses
import itertools
import subprocess
import tempfile

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import autorevive, recover
from cct.config import Config

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=150)
GAP = 30.0
NAMES = ["agent-a", "agent-b", "agent-c", "agent-d", "agent-e", "agent-f"]


class _World:
    """tmux and the fleet as the watcher sees them; also `world.tmux`."""

    def __init__(self, names):
        self.tmux = self
        self.state = dict.fromkeys(names, "live")  # live | crashed | held | stopped
        self.up, self.server = True, itertools.count(100)
        self.ident = f"{next(self.server)}:1"
        self.revives = []  # (tick number, name, the agent's state when it was revived)
        self.ticks, self.unseen = 0, False  # unseen: tmux died and no tick has run since

    def live_names(self):
        return [n for n, s in self.state.items() if s == "live"]

    def run(self, *args):
        rows = "".join(f"{self.ident}\t{n}\n" for n in self.live_names())
        return subprocess.CompletedProcess(args, 0 if self.up else 1, rows, "")

    def has_session(self, name):
        return self.state[name] == "live"

    def pane_dead(self, name):
        return False

    def start(self, name):
        """A session of `name` appears; a dead server is replaced by a new one."""
        if not self.up:
            self.up, self.ident = True, f"{next(self.server)}:1"
        self.state[name] = "live"

    def plan(self, cfg, world):
        crashed = [n for n, s in self.state.items() if s == "crashed"]
        held = [n for n, s in self.state.items() if s == "held"]
        return {
            "was_live": [{"name": n, "kind": "crashed"} for n in crashed],
            "held": held,
            "debris": [],
        }

    def revive(self, cfg, world, name, out):
        self.revives.append((self.ticks, name, self.state[name]))
        self.start(name)
        return True


EVENT = st.one_of(
    st.tuples(st.just("tick"), st.sampled_from([1.0, 5.0, GAP, 2 * GAP]), st.booleans()),
    st.tuples(st.just("die"), st.lists(st.booleans(), min_size=6, max_size=6), st.just(0)),
    st.tuples(
        st.sampled_from(["holder_down", "holder_up", "kill", "by_hand"]),
        st.sampled_from(NAMES),
        st.just(0),
    ),
)
MOVES = {  # what an event outside the watcher does to one agent: state before -> state after
    "holder_down": ("held", "crashed"),
    "holder_up": ("crashed", "held"),
    "kill": ("crashed", "stopped"),
}
DIED = ("die", [False] * 6, 0)
TICK = ("tick", 1.0, False)


def _play(size, batch, events):
    """Run `events` against the real watcher, then let every holder go down and time pass.

    Returns the world, each tick's time, the ticks after which tmux died, and the alerts.
    """
    w = _World(NAMES[:size])
    at, deaths, alerts = {0: 1000.0}, [], []

    def tick(step, busy):
        w.ticks += 1
        at[w.ticks] = at[w.ticks - 1] + step
        autorevive.tick(cfg, w, now=at[w.ticks], load=lambda: 99.0 if busy else 0.1, out=sink)
        w.unseen = False

    real = (recover.plan, recover._revive, autorevive.items.post)
    recover.plan, recover._revive = w.plan, w.revive
    autorevive.items.post = lambda *a, **k: alerts.append(a)
    try:
        with tempfile.TemporaryDirectory(prefix="arq-") as folder, open(f"{folder}/o", "w") as sink:
            cfg = Config.from_env({"HOME": folder, "CCT_DIR": f"{folder}/cct", "PATH": "/usr/bin"})
            env = {"CCT_AUTOREVIVE_BATCH": str(batch), "CCT_AUTOREVIVE_GAP": str(GAP)}
            cfg = dataclasses.replace(cfg, env={**cfg.env, **env, "CCT_AUTOREVIVE_SETTLE": "1e9"})
            for kind, arg, busy in events:
                if kind == "tick":
                    tick(arg, busy)
                elif kind in ("die", "die_at_once"):
                    if w.up:
                        if kind == "die":  # the watcher sees every session (and is too busy
                            tick(1.0, True)  # to revive in that tick), then the server dies
                        for name, held in zip(w.live_names(), arg, strict=False):
                            w.state[name] = "held" if held else "crashed"
                        w.up, w.unseen = False, True
                        deaths.append(w.ticks)
                elif kind == "by_hand":
                    # a start by hand before the watcher saw the death is #1473's case, not this one
                    if w.state.get(arg) == "crashed" and not w.unseen:
                        w.start(arg)
                elif MOVES[kind][0] == w.state.get(arg):
                    w.state[arg] = MOVES[kind][1]
            for name in [n for n, s in w.state.items() if s == "held"]:
                w.state[name] = "crashed"  # every holder is down in the end
            for _ in range(size + 3):
                tick(GAP + 1, False)
    finally:
        recover.plan, recover._revive, autorevive.items.post = real
    return w, at, deaths, alerts


@BUGPROP
@given(st.integers(2, 6), st.integers(1, 3), st.lists(EVENT, max_size=30))
@example(6, 2, [DIED, TICK, DIED, TICK])  # a second death with four still queued
@example(3, 1, [DIED, TICK, ("kill", "agent-b", 0), ("tick", GAP, False), TICK])
@example(3, 1, [("die", [False, True, True] * 2, 0), TICK, ("holder_down", "agent-b", 0), TICK])
@example(2, 1, [DIED, TICK, ("holder_up", "agent-b", 0), ("tick", GAP, False)])
@example(2, 3, [DIED, ("tick", 1.0, True), ("by_hand", "agent-a", 0), DIED, DIED])
@example(2, 1, [("kill", "agent-a", 0), ("by_hand", "agent-a", 0), DIED, ("by_hand", "agent-a", 0)])
def test_q1_to_q3_the_queue_is_judged_again_and_loses_nobody(size, batch, events):
    w, at, deaths, alerts = _play(size, batch, events)
    wrong = [(name, was) for _, name, was in w.revives if was != "crashed"]
    assert wrong == [], (wrong, events)  # Q1
    batches = {t: [n for when, n, _ in w.revives if when == t] for t, _, _ in w.revives}
    assert all(len(names) <= batch for names in batches.values()), (batches, events)  # Q2
    close = [
        (a, b)
        for a, b in itertools.pairwise(sorted(batches))
        if at[b] - at[a] < GAP and not any(a <= d < b for d in deaths)
    ]
    assert close == [], (close, events)
    lost = sorted(n for n, s in w.state.items() if s == "crashed")
    assert lost == [], (lost, events)  # Q3
    assert len(alerts) <= len(deaths), (alerts, events)  # one alert a death at most


@pytest.mark.xfail(strict=True, reason="N10: a revived agent is not in the snapshot of its tick")
@BUGPROP
@given(st.integers(2, 6), st.integers(1, 3))
@example(2, 1)
def test_n10_a_death_right_after_a_batch_forgets_nobody(size, batch):
    w, _at, _deaths, _alerts = _play(size, batch, [DIED, TICK, ("die_at_once", [False] * 6, 0)])
    assert sorted(n for n, s in w.state.items() if s == "crashed") == []
