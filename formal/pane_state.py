"""Exhaustive check of the pane state graph, on the REAL code (`cct.state.step`), not on a model of it.

State space: every Machine the graph can reach x every probe reading (3888 readings: each probe at
true / false / UNKNOWN, three quiet times around QUIET_S, all eight tails).

The streak counters grow without bound in the code; `step` only ever compares them with DEBOUNCE,
so two machines whose counters are both >= DEBOUNCE are indistinguishable. `canon` folds them
together; `test_canon_is_sound` checks that claim instead of trusting it.

Run: python3 -m formal.pane_state      (0.3 s)
"""

from __future__ import annotations

import itertools
from dataclasses import replace

from cct import state as S
from formal import mc

TRI = (True, False, None)
TAILS = ("none", "prompt", "dialog", "login", "cap", "rate", "compacting", "retry")
QUIETS = (None, 0.0, S.QUIET_S, S.QUIET_S + 1.0)
OBS = [
    S.Obs(pane_dead=d, engine_alive=a, net=n, work=w, out_quiet=q, tail=t, draft=dr)
    for d, a, n, w, q, t, dr in itertools.product((False, True), TRI, TRI, TRI, QUIETS, TAILS, TRI)
]
ALL_STATES = (
    S.SPAWN, S.BOOTING, S.READY, S.DRAFTING, S.THINKING, S.TOOLING, S.SETTLING,
    S.DIALOG, S.NEEDS_LOGIN, S.CAPPED, S.EXITED, S.DEAD, S.UNKNOWN,
)  # fmt: skip


def canon(m: S.Machine) -> S.Machine:
    return S.Machine(m.state, 0.0, min(m.busy_streak, S.DEBOUNCE), min(m.idle_streak, S.DEBOUNCE))


def override(o: S.Obs) -> str | None:
    """The rule that outranks busy/idle for this reading, in the order docs/STATE-GRAPH.md gives."""
    if o.pane_dead:
        return S.DEAD
    if o.engine_alive is False:
        return S.EXITED
    if o.tail == "dialog":
        return S.DIALOG
    if o.tail == "login":
        return S.NEEDS_LOGIN
    if o.net is None or o.work is None:
        return S.UNKNOWN
    if o.tail in ("cap", "rate") and not o.net:
        return S.CAPPED
    return None


def busy(o: S.Obs) -> bool:
    return bool(o.net or o.work)


# The model state carries one GHOST value next to the real Machine: how many busy readings in a row
# the graph has truly seen (reset by ANY other tick). The code never sees it; the properties do.
def step(ms):
    m, run = ms
    for i, o in enumerate(OBS):
        n = S.step(m, o, 1.0)
        truly = run + 1 if override(o) is None and busy(o) else 0
        yield (f"obs{i}", (canon(n), min(truly, S.DEBOUNCE)))


def obs_of(label: str) -> S.Obs:
    return OBS[int(label[3:])]


def p_priority(ms, label, mt) -> bool:
    """dead > exited > dialog > login > unknown > capped: an override always wins, from any state."""
    want = override(obs_of(label))
    return want is None or mt[0].state == want


def p_never_guess(ms, label, mt) -> bool:
    """READY / DRAFTING are never claimed on a tick whose reading does not show a prompt at rest,
    except the one debounce tick that HOLDS a READY/DRAFTING the graph already had."""
    o = obs_of(label)
    if mt[0].state not in (S.READY, S.DRAFTING):
        return True
    if override(o) is not None:
        return False
    if busy(o):
        return ms[0].state == mt[0].state  # a hold, never a fresh claim
    return o.tail == "prompt" and o.out_quiet is not None


def p_busy_follows(ms, label, mt) -> bool:
    """DEBOUNCE busy readings in a row always end in a busy state (a turn is never missed)."""
    return mt[1] < S.DEBOUNCE or mt[0].state in S.BUSY


def p_busy_needs_debounce(ms, label, mt) -> bool:
    """A busy state is ENTERED only after DEBOUNCE busy readings in a row (one blip is not a turn)."""
    if mt[0].state in S.BUSY and ms[0].state not in S.BUSY and busy(obs_of(label)):
        return mt[1] >= S.DEBOUNCE
    return True


def p_draft(ms, label, mt) -> bool:
    """DRAFTING only when the draft probe said yes on this tick, or the state was held."""
    o = obs_of(label)
    return mt[0].state != S.DRAFTING or o.draft is True or ms[0].state == S.DRAFTING


INIT = [(S.Machine(), 0)]
SAFE = {"priority": p_priority, "never_guess": p_never_guess, "busy_follows": p_busy_follows, "draft": p_draft}


def reachable() -> set:
    seen, todo = set(INIT), list(INIT)
    while todo:
        for _, t in step(todo.pop()):
            if t not in seen:
                seen.add(t)
                todo.append(t)
    return seen


def test_safety() -> None:
    mc.must_hold("pane_state safety", mc.check(INIT, step, edge_props=SAFE))


def test_debounce_counts_non_consecutive_ticks() -> None:
    """COUNTEREXAMPLE (low, shadow mode only): the streak is not reset by an override tick, so
    busy, <probe unknown>, busy enters THINKING although no two busy readings were consecutive."""
    r = mc.check(INIT, step, edge_props={"busy_needs_debounce": p_busy_needs_debounce})
    mc.must_fail("pane_state debounce", r, "busy_needs_debounce")


def test_settles() -> None:
    """Liveness under a steady reading: from EVERY reachable machine, a steady idle prompt reaches
    READY within DEBOUNCE+1 ticks and stays; a steady busy reading reaches a busy state within DEBOUNCE."""
    idle = S.Obs(net=False, work=False, out_quiet=S.QUIET_S + 1.0, tail="prompt", draft=False)
    hot = S.Obs(net=True, work=False, out_quiet=0.0, tail="none")
    for m, _ in reachable():
        a = m
        for _ in range(S.DEBOUNCE + 1):
            a = S.step(a, idle, 1.0)
        assert a.state == S.READY, (m, a)
        assert S.step(a, idle, 2.0).state == S.READY
        b = m
        for _ in range(S.DEBOUNCE):
            b = S.step(b, hot, 1.0)
        assert b.state in S.BUSY, (m, b)
    print(f"pane_state settles: OK over {len(reachable())} reachable machines")


def test_canon_is_sound() -> None:
    """Folding streaks >= DEBOUNCE loses nothing, and `since` moves exactly when the state does."""
    for st, b, i, o in itertools.product(ALL_STATES, range(S.DEBOUNCE + 1), range(S.DEBOUNCE + 1), OBS):
        m = S.Machine(st, 5.0, b, i)
        n = S.step(m, o, 9.0)
        assert n.since == (9.0 if n.state != st else 5.0), (m, o, n)
        for k in (1, 7):
            big = replace(m, busy_streak=b + k if b == S.DEBOUNCE else b, idle_streak=i + k if i == S.DEBOUNCE else i)
            assert canon(S.step(big, o, 9.0)) == canon(n), (m, o)
    print("pane_state canon: OK")


if __name__ == "__main__":
    test_safety()
    test_debounce_counts_non_consecutive_ticks()
    test_settles()
    test_canon_is_sound()
