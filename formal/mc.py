"""A tiny explicit-state model checker (stdlib only, like cct itself).

A model is three things:
  init      iterable of hashable states
  step      state -> iterable of (label, next_state)       every enabled transition
  props     {name: state -> bool}                          safety invariants, must hold in EVERY reachable state

`check` explores the reachable state space breadth-first, so the first violation it finds has the
SHORTEST trace. It returns a Result; `Result.ok` is the proof (for the bounded model), and
`Result.trace` is the counterexample otherwise. Optional checks:

  terminal    state -> bool: a state with no enabled transition that is NOT terminal is a DEADLOCK
  goal        state -> bool: `AG EF goal`: from every reachable state some goal state stays reachable
              (the model can never paint itself into a corner: no message is silently stuck forever)
  edge_props  {name: (state, label, next_state) -> bool}   properties of a single transition

Nothing here is clever on purpose: a proof nobody can read is not a proof. ~120 lines.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Hashable, Iterable

State = Hashable
Step = Callable[[Any], Iterable[tuple[str, Any]]]


@dataclass
class Result:
    ok: bool
    states: int
    edges: int
    violated: str = ""  # property name, "deadlock", or "goal unreachable"
    trace: list[tuple[str, Any]] = field(default_factory=list)  # [(label, state)], first label is "init"
    complete: bool = True  # False when max_states cut the search short (then ok means "none found")

    def explain(self) -> str:
        if self.ok:
            how = "exhaustive" if self.complete else "BOUNDED, not exhaustive"
            return f"OK ({how}): {self.states} states, {self.edges} transitions"
        lines = [f"VIOLATED: {self.violated} after {len(self.trace) - 1} steps ({self.states} states seen)"]
        lines += [f"  {i:2d}. {label:28s} -> {state}" for i, (label, state) in enumerate(self.trace)]
        return "\n".join(lines)


def _trace(parent: dict[Any, tuple[Any, str] | None], s: Any) -> list[tuple[str, Any]]:
    out = []
    while True:
        p = parent[s]
        if p is None:
            out.append(("init", s))
            break
        out.append((p[1], s))
        s = p[0]
    return out[::-1]


def check(
    init: Iterable[Any],
    step: Step,
    props: dict[str, Callable[[Any], bool]] | None = None,
    *,
    edge_props: dict[str, Callable[[Any, str, Any], bool]] | None = None,
    terminal: Callable[[Any], bool] | None = None,
    goal: Callable[[Any], bool] | None = None,
    max_states: int = 2_000_000,
) -> Result:
    props = props or {}
    edge_props = edge_props or {}
    parent: dict[Any, tuple[Any, str] | None] = {}
    queue: deque[Any] = deque()
    rev: dict[Any, list[Any]] = {}  # only filled when a goal is checked
    edges = 0
    complete = True
    for s in init:
        if s not in parent:
            parent[s] = None
            queue.append(s)
    while queue:
        s = queue.popleft()
        for name, p in props.items():
            if not p(s):
                return Result(False, len(parent), edges, name, _trace(parent, s))
        succ = list(step(s))
        if not succ and terminal is not None and not terminal(s):
            return Result(False, len(parent), edges, "deadlock", _trace(parent, s))
        for label, t in succ:
            edges += 1
            for name, p in edge_props.items():
                if not p(s, label, t):
                    if t not in parent:
                        parent[t] = (s, label)
                    return Result(False, len(parent), edges, name, _trace(parent, s) + [(label, t)])
            if goal is not None:
                rev.setdefault(t, []).append(s)
            if t not in parent:
                if len(parent) >= max_states:
                    complete = False
                    continue
                parent[t] = (s, label)
                queue.append(t)
    if goal is not None and complete:
        can = {s for s in parent if goal(s)}
        work = deque(can)
        while work:
            t = work.popleft()
            for s in rev.get(t, ()):
                if s not in can:
                    can.add(s)
                    work.append(s)
        for s in parent:  # insertion order = BFS order: the first hit has the shortest trace
            if s not in can:
                return Result(False, len(parent), edges, "goal unreachable", _trace(parent, s))
    return Result(True, len(parent), edges, complete=complete)


def must_hold(name: str, r: Result) -> Result:
    """Print one line per model; raise with the full trace on a violation (for scripts and pytest)."""
    print(f"{name}: {r.explain().splitlines()[0]}")
    if not r.ok:
        raise AssertionError(f"{name}\n{r.explain()}")
    return r


def must_fail(name: str, r: Result, violated: str) -> Result:
    """A model of TODAY's code that is expected to break: assert the counterexample still exists."""
    if r.ok or r.violated != violated:
        raise AssertionError(f"{name}: expected a counterexample for {violated!r}, got: {r.explain()}")
    print(f"{name}: counterexample for {violated!r} in {len(r.trace) - 1} steps (expected, see work order)")
    return r
