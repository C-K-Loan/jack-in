"""TTL reaper: "the TTL follows the identity, not the name", checked on the REAL `cct.ttl.sweep`,
`cct.ttl.record` and `cct rename`'s record move, driven through every interleaving of the operator
verbs around them.

The world is two names, `x` and `y`, and three identities:
  T  a throwaway agent spawned with a TTL (claude: uuid known at spawn; codex: uuid empty in the
     mapping until the id is captured)
  U  a second throwaway with its own TTL, so a record can meet another one at a rename target
     (deep run only: 20 times the states)
  R  a REAL agent, spawned under either name with no TTL
and the files `<cct_dir>/ttl/{x,y}.json`. Between sweeps an operator may kill, archive, rename
either way, spawn, and time passes. Every transition that touches a record runs the real function
against a temp cct dir and a fake World; nothing here re-implements ttl.py.

Properties:
  never_harms_real   the sweep never warns, kills or archives R
  ttl_cannot_escape  a live T or U always has ITS OWN TTL record under its CURRENT name

Run: python3 -m formal.ttl_reaper
"""

from __future__ import annotations

import contextlib
import functools
import io
import os
import shutil
import tempfile
from typing import Any, Callable, Iterator, NamedTuple

from formal import mc

TIMES = (50.0, 200.0, 600.0, 1000.0)  # a TTL is 100 s; each later step clears WARN_GRACE (300 s)
NAMES = ("x", "y")
TTL_S = 100.0


class Slot(NamedTuple):
    ident: str  # "T" | "U" | "R"
    live: bool
    captured: bool  # does the MAPPING show the engine uuid yet (codex: not at spawn)
    started: float


class St(NamedTuple):
    x: Slot | None = None
    y: Slot | None = None
    recs: tuple[str, str] = ("", "")  # the raw bytes of ttl/x.json and ttl/y.json
    t: int = 0
    spawned: str = ""
    harmed: str = ""  # ghost: what the sweep did to R


class _Tmux:
    def __init__(self) -> None:
        self.killed: list[str] = []

    def kill_session(self, name: str) -> None:
        self.killed.append(name)


class _World:
    def __init__(self, s: St) -> None:
        self.tmux = _Tmux()
        self.slots = {n: sl for n, sl in zip(NAMES, (s.x, s.y)) if sl}

    def has_live(self, name: str) -> bool:
        return name in self.slots and self.slots[name].live and name not in self.tmux.killed

    def mapping(self, name: str) -> dict[str, Any] | None:
        sl = self.slots.get(name)
        if sl is None:
            return None
        uuid = "engine-" + sl.ident if sl.captured else ""
        return {"uuid": uuid, "cct_uuid": "cct-" + sl.ident, "started_at": sl.started, "project": "p"}


class _Did(NamedTuple):
    recs: tuple[str, str]
    warned: list[str]
    killed: list[str]
    archived: list[str]


@contextlib.contextmanager
def _patched(world: _World, warned: list[str], archived: list[str]) -> Iterator[None]:
    """The real ttl/rename code on a fake pane, mapping store and archive."""
    from cct import archive, bus, mapping, messaging, monitor

    swaps: list[tuple[Any, str, Any]] = [
        (os, "fsync", lambda fd: None),  # a throwaway store: waiting for the disk proves nothing
        (archive, "run", lambda cfg, w, names, **k: archived.extend(names)),
        (bus, "log_message", lambda *a, **k: None),
        (messaging, "send", lambda cfg, w, name, text, **k: warned.append(name) or 0),
        (monitor, "classify", lambda cfg, w, name: "idle"),
        (mapping, "load", lambda cfg, name, **k: world.mapping(name)),
        (mapping, "load_all_listing", lambda cfg, **k: {n: world.mapping(n) for n in world.slots}),
    ]
    saved = [(mod, attr, getattr(mod, attr)) for mod, attr, _ in swaps]
    try:
        for mod, attr, fake in swaps:
            setattr(mod, attr, fake)
        yield
    finally:
        for mod, attr, real in saved:
            setattr(mod, attr, real)


class Rig:
    """One temp cct dir for a whole search; `run` loads a state's records, calls, reads them back."""

    def __init__(self, tmp: str) -> None:
        from cct.config import Config

        self.cfg = Config.from_env(
            {"HOME": tmp, "CCT_DIR": tmp + "/cct", "CCT_PROFILE": tmp + "/none", "CCT_HOST": "box"}
        )
        self.paths = [os.path.join(self.cfg.cct_dir, "ttl", n + ".json") for n in NAMES]
        os.makedirs(os.path.dirname(self.paths[0]))
        self.cache: dict[Any, _Did] = {}

    def run(self, s: St, key: str, call: Callable[[Any, _World], object]) -> _Did:
        k = (key, s.x, s.y, s.recs, s.t)
        if k in self.cache:
            return self.cache[k]
        for path, raw in zip(self.paths, s.recs):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
            if raw:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(raw)
        world, warned, archived = _World(s), [], []
        with _patched(world, warned, archived), contextlib.redirect_stderr(io.StringIO()):
            call(self.cfg, world)
        after = []
        for path in self.paths:
            raw = ""
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    raw = fh.read()
            after.append(raw)
        self.cache[k] = _Did((after[0], after[1]), warned, world.tmux.killed, archived)
        return self.cache[k]


def _sweep(rig: Rig, s: St) -> St:
    """One real `ttl.sweep` over the state `s`; returns the state it leaves behind."""
    from cct import ttl

    did = rig.run(s, "sweep", lambda cfg, w: ttl.sweep(cfg, w, io.StringIO(), now=TIMES[s.t]))
    slots, harmed = {"x": s.x, "y": s.y}, s.harmed
    for n in NAMES:
        sl = slots[n]
        hits = [w for w, hit in (("warned", did.warned), ("killed", did.killed), ("archived", did.archived)) if n in hit]
        if sl and sl.ident == "R" and hits and not harmed:
            harmed = "+".join(hits)
        if n in did.archived:
            slots[n] = None
        elif sl and n in did.killed:
            slots[n] = sl._replace(live=False)
    return s._replace(x=slots["x"], y=slots["y"], recs=did.recs, harmed=harmed)


def _spawn(rig: Rig, s: St, name: str, ident: str, captured: bool) -> St:
    """The mapping, then (T and U) the real `ttl.record`, as `cct <name> --ttl` does it."""
    from cct import ttl

    now = TIMES[s.t]
    out = s._replace(**{name: Slot(ident, True, captured, now)}, spawned=s.spawned + ident)
    if ident == "R":
        return out  # no --ttl, not a test name: nothing touches a record left under the name

    def record(cfg: Any, w: _World) -> None:
        m = w.mapping(name) or {}
        ttl.record(cfg, name, m["uuid"], TTL_S, "--ttl", now=now, ident=m["cct_uuid"])

    return out._replace(recs=rig.run(out, "record " + name, record).recs)


def _rename(rig: Rig, s: St, old: str, new: str) -> St:
    """The mapping moves first, then the real satellite move `cct rename` runs."""
    from cct import rename

    out = s._replace(**{old: None, new: getattr(s, old)})
    did = rig.run(out, "rename " + old, lambda cfg, w: rename._sweep_satellites(cfg, old, new))
    return out._replace(recs=did.recs)


def step_on(rig: Rig, who: str):
    def step(s: St):
        for name, other in (NAMES, NAMES[::-1]):
            sl: Slot | None = getattr(s, name)
            if sl is None:
                if "T" not in s.spawned:
                    yield f"spawn {name} --ttl (claude)", _spawn(rig, s, name, "T", True)
                    yield f"spawn {name} --ttl (codex)", _spawn(rig, s, name, "T", False)
                elif "U" in who and "U" not in s.spawned:
                    yield f"spawn {name} --ttl (second)", _spawn(rig, s, name, "U", True)
                if "R" not in s.spawned:
                    yield f"spawn {name} (real agent)", _spawn(rig, s, name, "R", True)
                    yield f"spawn {name} (real codex agent)", _spawn(rig, s, name, "R", False)
                continue
            if not sl.captured:
                yield f"codex id captured {name}", s._replace(**{name: sl._replace(captured=True)})
            if sl.live:
                yield f"cct kill {name}", s._replace(**{name: sl._replace(live=False)})
            else:
                yield f"cct archive {name}", s._replace(**{name: None})  # leaves the record behind
            if getattr(s, other) is None:
                yield f"cct rename {name} {other}", _rename(rig, s, name, other)
        if s.t + 1 < len(TIMES):
            yield "time passes", s._replace(t=s.t + 1)
        yield "monitor sweep", _sweep(rig, s)

    return step


def never_harms_real(s: St) -> bool:
    return not s.harmed


def ttl_cannot_escape(s: St) -> bool:
    for sl, raw in zip((s.x, s.y), s.recs):
        if sl and sl.live and sl.ident != "R" and f'"cct-{sl.ident}"' not in raw:
            return False
    return True


PROPS = {"never_harms_real": never_harms_real, "ttl_cannot_escape": ttl_cannot_escape}


@functools.lru_cache(maxsize=None)
def search(who: str) -> mc.Result:
    """Every interleaving with the identities `who`; one search answers both properties."""
    tmp = tempfile.mkdtemp(prefix="formal-ttl-")
    try:
        return mc.check([St()], step_on(Rig(tmp), who), PROPS)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_never_harms_real() -> None:
    """PROOF (W1): the sweep never touches an agent that was not spawned with a TTL."""
    mc.must_hold("ttl never_harms_real", search("TR"))


def test_ttl_cannot_escape() -> None:
    """PROOF (W1): a rename, or a name reused by somebody else, never frees a TTL agent."""
    mc.must_hold("ttl cannot_escape", search("TR"))


def test_two_ttl_agents() -> None:
    """PROOF (W1, deep): both, with a second TTL agent whose record can meet a leftover one."""
    mc.must_hold("ttl two agents", search("TUR"))


if __name__ == "__main__":
    test_never_harms_real()
    test_ttl_cannot_escape()
    test_two_ttl_agents()
