"""Global pane-injection lock and PER-PANE min-gap. Carries feature 13 (verified send).

throttle(cfg, target=<pane>) is a context manager wrapped around every pane injection (send,
the inbox/outbox drains, --brief kickoffs, the monitor nudge, `cct rename`'s in-TUI line) so
concurrent writers never interleave keystrokes into one input line.
- Lock: exclusive fcntl.flock on the EXACT path cfg.send_lock (parent dir created), held
  across the caller's body. Path, lock type and stamp format are shared (COMPAT_MAP C7,
  INTEGRATION C7): any other build or reader of these files must flock the same path.
- Min-gap (#99 PR-2): with cfg.send_throttle > 0, sleep the rest of the gap since the stamp of
  THE PANE THE BODY TYPES INTO -- <cfg.send_stamp_dir>/<target>.last -- or, with target=None,
  the legacy global stamp cfg.send_stamp (the C7 path; the unit pins use it). A missing or
  garbage stamp counts as 0. Stamps are floored to whole seconds, so the enforced gap is in
  (gap-1, gap]: cfg.send_throttle is an upper bound.
- THE LOCK IS NEVER HELD DURING A SLEEP. The gap is slept BEFORE the lock is taken; the stamp
  is re-read under the lock and if it MOVED meanwhile (someone typed into this pane while we
  waited) the lock is RELEASED, the rest of THEIR gap is slept outside it, and the lock is
  taken again (looping only while the pane keeps being written, which the gap itself rate-
  limits). Measured on the herdr bench (issue #99): with the gap slept while HOLDING the
  lock, every injection in the fleet -- brief kickoff, the titler's /rename, each fanout
  member -- paid every other injection's 6 s, so a 1:1 send after a spawn-with-brief took
  ~11.5 s and a 10-fanout 70 s median / 166 s p95, while the verify itself was 0.0 s in all
  70 bench sends. A first cut slept the re-check's remainder UNDER the lock (bounded, once):
  a 10-fanout with ten briefs in flight still queued 8-17 s per sender on the lock, because
  a brief landing on a pane between a sender's stamp read and its acquire made that sender
  sleep up to 6 s while holding the fleet's only lock. The lock is now held for the
  keystrokes only.
- X-08: a stamp in the future (backward clock jump) never sleeps. This guards cct's own sleep
  only: the legacy bash build (~/.local/bin/cct.old-bash-monolith) has no such guard and
  sleeps while HOLDING the shared lock.
- Per-target FIFO TICKET (M18, `take_ticket`): parallel `cct send`s to ONE pane land in the order
  they were submitted. The lock above is not fair (wake order is arbitrary), so a sender takes a
  ticket file <cfg.send_stamp_dir>/<target>.q/<n>-<pid> at submit (n = a counter handed out under
  a flock, so same-instant senders are still strictly ordered) and proceeds only once no
  EARLIER ticket of a live process is left; it releases after its first injection (the order is
  then fixed in the engine's own queue). Different targets have different directories and never
  wait on each other.
- Stamp: after the body, write str(int(time.time())) to the pane's stamp file (plain integer
  epoch seconds); a write OSError is swallowed. gap=False neither sleeps nor stamps.
"""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import os
import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from . import privdirs
from .errors import failed

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .config import Config

__all__ = ["Ticket", "defer_unlocked", "take_ticket", "throttle"]


# 10 ms: the wait ends at most this late after the holder lets go.
_LOCK_POLL = 0.01


def _acquire(fh: Any, path: str, timeout: float) -> None:
    """LOCK_EX with a deadline (COR): one SIGSTOPped or hung sender must not block the fleet.

    A blocking LOCK_EX has no timeout, so a holder that never returned held every injection on
    the box until someone noticed. Polled LOCK_NB, 10 ms apart (was 50, so a send behind a
    short holder woke up to 50 ms late), up to `timeout` seconds (CCT_SEND_LOCK_TIMEOUT, 0 =
    wait forever); then rc 3 naming the lock, which is the one thing the operator needs to go
    and look at.
    """
    if timeout <= 0:
        fcntl.flock(fh, fcntl.LOCK_EX)
        return
    deadline = time.monotonic() + timeout
    while not _try_lock(fh):
        if time.monotonic() >= deadline:
            raise failed(
                f"cct: the injection lock {path} has been held by another process for over"
                f" {timeout:g}s — a sender is hung or stopped (ps for 'cct send'; kill it,"
                f" or raise CCT_SEND_LOCK_TIMEOUT)"
            )
        time.sleep(_LOCK_POLL)


def _try_lock(fh: Any) -> bool:
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def stamp_path(cfg: Config, target: str | None) -> str:
    """The min-gap stamp the body paces against: the pane's own file, or the legacy global one."""
    if target is None:
        return cfg.send_stamp
    return os.path.join(cfg.send_stamp_dir, f"{target}.last")


def _read_stamp(path: str) -> float:
    try:
        with open(path) as sf:
            return float(sf.read().strip() or 0)
    except (OSError, ValueError):
        return 0.0


def _remaining(gap_s: float, last: float) -> float:
    """Seconds of the gap still owed to `last`: 0 once elapsed, or for a stamp in the future."""
    now = time.time()
    # a backward clock jump must never deadlock or firestorm (X-08)
    return gap_s - (now - last) if 0 < now - last < gap_s else 0.0


def _sleep_remaining(gap_s: float, last: float) -> None:
    rest = _remaining(gap_s, last)
    if rest > 0:
        time.sleep(rest)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _age(path: str) -> float:
    try:
        return time.time() - os.stat(path).st_mtime
    except OSError:
        return 0.0


_BEAT_S = 1.0  # a waiting ticket refreshes its mtime this often


_SERVED = threading.local()  # the tickets this thread's `wait` was served, until released


class Ticket:
    """A place in one target's send queue; `release` is idempotent."""

    def __init__(self, path: str, qdir: str, timeout: float) -> None:
        """`path` is our ticket file inside `qdir`; `timeout` bounds the wait (0 = forever)."""
        self.path = path
        self.qdir = qdir
        self.timeout = timeout
        self.released = False

    def _ahead(self) -> bool:
        """True while a live, unexpired ticket older than ours is still queued."""
        mine = os.path.basename(self.path)
        try:
            names = sorted(os.listdir(self.qdir))
        except OSError:
            return False
        for name in (n for n in names if n < mine):  # only tickets taken before ours
            num, _, pid = name.partition("-")
            if not (num.isdigit() and pid.isdigit()):
                continue  # not a ticket of ours: never order behind, never delete
            stale = self.timeout > 0 and _age(os.path.join(self.qdir, name)) > self.timeout
            if stale or not _pid_alive(int(pid)):
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(self.qdir, name))  # a dead sender's place
                continue
            return True
        return False

    def wait(self) -> None:
        """Block until every earlier live ticket is gone.

        Bounded by construction: a ticket UNTOUCHED for the lock timeout is expired in `_ahead`, so
        no sender waits longer than CCT_SEND_LOCK_TIMEOUT (0 = forever) behind a hung one. A
        waiter refreshes its own ticket's mtime while it waits (a heartbeat), so a live sender
        queued behind a long backlog is never voided by age and later arrivals cannot overtake
        it (review3 #9); only the one that stopped touching its place (hung) expires.

        W7: a thread that already holds a served ticket never waits for another. That send is a
        nested one (an alert made mid-delivery): waiting would be on itself (same target), or on
        a sender that is waiting for us the same way (targets swapped).
        """
        held = [t for t in getattr(_SERVED, "tickets", []) if not t.released]
        _SERVED.tickets = [*held, self]
        if held:
            return
        every = min(_BEAT_S, self.timeout / 4) if self.timeout > 0 else _BEAT_S
        beat = time.monotonic()
        while self._ahead():
            time.sleep(0.02)
            if time.monotonic() - beat >= every:
                beat = time.monotonic()
                with contextlib.suppress(OSError):
                    os.utime(self.path)

    def release(self) -> None:
        """Give the place up (also on every exit path); a missing file is fine."""
        self.released = True
        with contextlib.suppress(OSError):
            os.unlink(self.path)


def take_ticket(cfg: Config, target: str) -> Ticket:
    """Join `target`'s FIFO now (submit order = ticket number order); `.wait()` to be served.

    The number is a MONOTONIC COUNTER handed out under an flock, and the ticket file is created
    before the lock is released, so a larger number can never exist without every smaller one
    already being visible: two senders arriving in the same instant are ordered by who won the
    counter, never by a clock reading taken before the file existed. An unwritable ticket
    directory degrades to no ordering rather than a failed send.
    """
    qdir = os.path.join(cfg.send_stamp_dir, f"{target}.q")
    path = os.path.join(qdir, f"{0:020d}-{os.getpid()}")
    with contextlib.suppress(OSError):
        privdirs.makedirs(qdir)
        with open(os.path.join(qdir, "next"), "a+") as counter:
            fcntl.flock(counter, fcntl.LOCK_EX)  # held for microseconds: never across a sleep
            counter.seek(0)
            raw = counter.read().strip()
            number = int(raw) + 1 if raw.isdigit() else 1
            counter.seek(0)
            counter.truncate()
            counter.write(str(number))
            counter.flush()
            path = os.path.join(qdir, f"{number:020d}-{os.getpid()}")
            open(path, "x").close()
    return Ticket(path, qdir, cfg.send_lock_timeout)


_AFTER_UNLOCK: contextvars.ContextVar[list[Callable[[], None]] | None] = contextvars.ContextVar(
    "cct_after_unlock", default=None
)


def defer_unlocked(fn: Callable[[], None]) -> None:
    """Run `fn` once the global send lock is released (now, when it is not held).

    A notification (an alert DM, a 'recovered' note) is itself a send: made while holding the lock
    it waits on the very lock it holds (a second fd, 300 s) and stalls every send on the machine.
    """
    pending = _AFTER_UNLOCK.get()
    if pending is None:
        fn()
    else:
        pending.append(fn)


@contextmanager
def throttle(cfg: Config, *, gap: bool = True, target: str | None = None) -> Iterator[None]:
    """Hold the global injection lock around the body; pace it against `target`'s last injection.

    `target` is the pane the body types into: its min-gap stamp is per pane (module header), so
    sends to DIFFERENT panes never pay each other's gap and the SAME pane is still paced.
    The lock is never held during a sleep: a stamp that moved while we slept releases the lock
    and sleeps the rest of the rival's gap outside it (module header).
    `gap=False` takes the LOCK ONLY: no min-gap sleep before the body and no stamp after it.
    For a keystroke that must not interleave with anyone's paste but is not itself a message
    (the titler's /rename): the message that follows pays the gap as it always did.
    """
    gap_s = cfg.send_throttle if gap else 0.0
    stamp = stamp_path(cfg, target)
    last = _read_stamp(stamp) if gap_s > 0 else 0.0
    privdirs.makedirs(os.path.dirname(cfg.send_lock) or ".")
    # fd is held across the yield (flock lifetime); a with-block would close it
    # before the caller's injection runs.
    fh = open(cfg.send_lock, "a")  # noqa: SIM115
    after: list[Callable[[], None]] = []
    token = _AFTER_UNLOCK.set(after)
    try:
        while True:
            if gap_s > 0:
                _sleep_remaining(gap_s, last)  # OUTSIDE the lock: nobody waits on our pacing
            _acquire(fh, cfg.send_lock, cfg.send_lock_timeout)
            moved = _read_stamp(stamp) if gap_s > 0 else last
            if moved == last or _remaining(gap_s, moved) <= 0:
                break
            # someone typed into THIS pane while we slept: pace against THEM -- but never
            # while holding the fleet's only lock (module header: the fanout measurement)
            fcntl.flock(fh, fcntl.LOCK_UN)
            last = moved
        yield
        if gap:
            try:
                privdirs.makedirs(os.path.dirname(stamp) or ".")
                with open(stamp, "w") as sf:
                    sf.write(str(int(time.time())))
            except OSError:
                pass
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        _AFTER_UNLOCK.reset(token)
        for fn in after:  # the lock is free now: notifications may send
            with contextlib.suppress(Exception):
                fn()
