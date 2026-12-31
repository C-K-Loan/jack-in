"""The pane state graph (#77, docs/STATE-GRAPH.md): a PURE ``step(machine, obs, now) -> machine``.

No I/O, no clock, no sleeps: time enters as ``now`` and every timer lives in the machine value, so
each edge is a table test. The inputs are the kernel-truth probes (`cct.probes`) plus the one
per-engine text probe (`engines.tail_kind`); the glyph classifier is not consulted here. An input
the graph needs but could not read makes the state UNKNOWN: never a guess.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

__all__ = ["BUSY", "Machine", "Obs", "step"]

SPAWN, BOOTING, READY, DRAFTING = "SPAWN", "BOOTING", "READY", "DRAFTING"
THINKING, TOOLING, SETTLING = "THINKING", "TOOLING", "SETTLING"
DIALOG, NEEDS_LOGIN, CAPPED = "DIALOG", "NEEDS_LOGIN", "CAPPED"
EXITED, DEAD, UNKNOWN = "EXITED", "DEAD", "UNKNOWN"
BUSY = (THINKING, TOOLING, SETTLING)

QUIET_S = 1.5  # the pane must be this quiet, at a prompt, before SETTLING becomes READY
DEBOUNCE = 2  # consecutive ticks a busy/idle reading must hold before the state follows it


@dataclass(frozen=True)
class Obs:
    """One tick of probe readings. ``None`` = UNKNOWN (the probe could not answer)."""

    pane_dead: bool = False
    engine_alive: bool | None = True
    net: bool | None = None
    work: bool | None = None
    out_quiet: float | None = None  # seconds since the pane last changed
    tail: str = "none"  # none | prompt | dialog | login | cap | rate | compacting | retry
    draft: bool | None = None  # human text in the input box


@dataclass(frozen=True)
class Machine:
    """The graph's whole memory: where it is, since when, and the two debounce counters."""

    state: str = SPAWN
    since: float = 0.0
    busy_streak: int = 0
    idle_streak: int = 0


def _unknown(m: Machine, now: float) -> Machine:
    return replace(m, state=UNKNOWN, since=now if m.state != UNKNOWN else m.since)


def _busy_state(m: Machine, obs: Obs) -> str:
    if m.busy_streak >= DEBOUNCE or m.state in BUSY:
        # compaction and a model-call retry are both the MODEL's turn, even with no socket open
        return TOOLING if obs.net is False and obs.tail not in ("compacting", "retry") else THINKING
    # one busy tick is not a turn yet: hold where we were (a first tick has nowhere to hold)
    return BOOTING if m.state in (SPAWN, UNKNOWN) else m.state


def _rest_state(prev: str, obs: Obs) -> str:
    if obs.tail != "prompt":
        # no prompt on screen and nothing running: still booting, or a screen we cannot name
        return BOOTING if prev in (SPAWN, BOOTING) else UNKNOWN
    if obs.out_quiet is None:
        return UNKNOWN
    if obs.out_quiet > QUIET_S or prev in (READY, DRAFTING):
        return DRAFTING if obs.draft else READY
    return SETTLING


def _decide(m: Machine, obs: Obs, busy: bool) -> str:
    """The new state for a tick whose busy reading is known (net/work both answered)."""
    if busy:
        return _busy_state(m, obs)
    if m.state in BUSY:
        if m.idle_streak < DEBOUNCE:
            return m.state  # one quiet tick is not the end of a turn (net blips between calls)
        return _rest_state(SETTLING, obs)
    return _rest_state(m.state, obs)


def step(m: Machine, obs: Obs, now: float) -> Machine:
    """Advance the graph one tick. Pure: the same (m, obs, now) always gives the same Machine."""
    if obs.pane_dead:
        new = DEAD
    elif obs.engine_alive is False:
        new = EXITED
    elif obs.tail == "dialog":
        new = DIALOG
    elif obs.tail == "login":
        new = NEEDS_LOGIN
    elif obs.net is None or obs.work is None:
        return _unknown(m, now)  # busy/idle cannot be decided: say so
    elif obs.tail in ("cap", "rate") and not obs.net:
        new = CAPPED
    else:
        busy = bool(obs.net or obs.work)
        counted = replace(
            m,
            busy_streak=m.busy_streak + 1 if busy else 0,
            idle_streak=0 if busy else m.idle_streak + 1,
        )
        new = _decide(counted, obs, busy)
        m = counted
    return replace(m, state=new, since=now if new != m.state else m.since)
