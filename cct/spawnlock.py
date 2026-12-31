"""One spawn of a NAME at a time (fable-invariants W9).

The race: `resolve; upsert mapping; [archive: not live, moved it]; new-session` left a live
engine under an ARCHIVED name (send and attach refused "archived", unarchive refused "live", only
`kill` got out), and two spawns / wakes of one dormant name both passed "not live" and both ran
`tmux new-session` (one died on "duplicate session" with its text never typed).

A per-name flock, `<cct_dir>/spawn-locks/<name>.lock`, is held by every path that brings a name
up (spawn, send-revive, restart, restore, recover, adopt) from the liveness decision to the
`new-session`; `archive` takes it NON-blocking and refuses "is being spawned". Lock order, always
the same: this name lock OUTSIDE, the host-wide `tmux new-session` lock (tmuxctl) INSIDE. The
lock is re-entrant in a thread (a revive that holds it calls create_session, which asks again).
A holder that dies releases it (flock), so a waiter never waits on a corpse; a live wedged holder
makes the waiter refuse after `wait` seconds rather than start a second engine.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import threading
import time
from typing import TYPE_CHECKING

from . import privdirs
from .errors import EXIT_BLOCKED, CctError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .config import Config

_HELD: dict[tuple[str, int], int] = {}  # (name, thread) -> depth, for re-entrancy
_POLL_S = 0.05


def lock_path(cfg: Config, name: str) -> str:
    """The lock file of one name (names are validated slugs; a path separator is refused)."""
    if not name or "/" in name or name.startswith("."):
        raise CctError(f"cct: '{name}' is not a session name", EXIT_BLOCKED)
    return os.path.join(cfg.cct_dir, "spawn-locks", f"{name}.lock")


def busy(cfg: Config, name: str) -> bool:
    """True while someone holds the spawn lock of `name`. A look: it creates and keeps nothing."""
    try:
        with open(lock_path(cfg, name)) as fh:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except (OSError, CctError):  # never spawned here, or not a name that can be
        return False
    return False


@contextlib.contextmanager
def spawn_lock(
    cfg: Config, name: str, *, wait: float = 90.0, verb: str = "spawn"
) -> Iterator[None]:
    """Hold the spawn lock of `name`; wait up to `wait` s (0 = one try), then refuse.

    No place for the lock file (read-only CCT_DIR): go on unlocked, as the tmux lock does:
    starting an agent beats refusing it.
    """
    key = (name, threading.get_ident())
    if key in _HELD:  # this thread already holds it (a revive calling create_session)
        _HELD[key] += 1
        try:
            yield
        finally:
            _HELD[key] -= 1
        return
    path = lock_path(cfg, name)
    try:
        privdirs.makedirs(os.path.dirname(path))
        fh = open(path, "a")  # noqa: SIM115 -- held across the yield
    except OSError:
        yield
        return
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if time.monotonic() >= deadline:
                    raise CctError(
                        f"cct {verb}: '{name}' is being spawned right now"
                        f"{f' (waited {wait:g}s)' if wait else ''}: try again in a moment",
                        EXIT_BLOCKED,
                    ) from e
                time.sleep(_POLL_S)
        _HELD[key] = 1
        try:
            yield
        finally:
            del _HELD[key]
    finally:
        fh.close()  # closing releases the flock
