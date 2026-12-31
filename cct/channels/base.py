"""The Channel interface and the rules around it (stdlib only).

A channel is an engine's own structured control path (HTTP, JSON-RPC, a socket): it acknowledges a
message in milliseconds and reports busy / idle / needs-approval as a field, where the pane path
types keystrokes and guesses the state from glyphs. The pane stays the fallback for everything.

THE RULE THAT MATTERS (Enter-at-most-once, carried over from the pane path): once any byte of the
payload may have been written, the message is in the engine's queue and unrecallable. A fallback
to the pane is allowed ONLY after `NotWrittenError`; anything that happens after the write
started is `WriteUnknownError`, which the caller reports as rc 5 "do not resend". A slow ack must
never send twice.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from cct import privdirs

if TYPE_CHECKING:
    from collections.abc import Callable

    from cct.config import Config

# Hard cap on open() and state(): a dead endpoint costs at most this once per DEAD_TTL_S.
OPEN_TIMEOUT_S = 0.2
DEAD_TTL_S = 60.0
FRESH_MS = 5000  # a channel state older than this is not trusted over the markers
SHADOW_CAP_BYTES = 1_000_000

STATES = ("idle", "busy", "needs_approval", "unknown")
MODES = ("off", "shadow", "on")


class ChannelError(Exception):
    """The channel cannot be used (open failed, endpoint dead). Base of the two below."""


class NotWrittenError(ChannelError):
    """The text was provably never written (connect refused, open failed, auth refused first)."""


class WriteUnknownError(ChannelError):
    """The write started and the outcome is unknown (timeout, reset). Never fall back: rc 5."""


@dataclass(frozen=True)
class State:
    """What the engine reports. `unknown` = no fresh signal: use the marker classifier."""

    kind: str = "unknown"
    age_ms: int = 0
    seq: int = 0


@dataclass(frozen=True)
class Receipt:
    """The engine's own acknowledgement of ONE text."""

    ok: bool
    ack_ms: int
    disposition: str  # started | queued | steered | preempted | rejected | submitted
    id: str = ""


@dataclass(frozen=True)
class Approval:
    """A pending permission request, normalised across engines."""

    id: str
    tool: str
    command: str
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class Endpoint:
    """Where an agent's channel lives. The mapping holds this; the secret stays in a 0600 file."""

    transport: str  # unix | http
    address: str
    secret_file: str = ""


@dataclass(frozen=True)
class Cursor:
    """Where the transcript is now. A byte offset for files, a message id for sqlite stores."""

    store: str
    position: str


class Channel(Protocol):
    """One engine's structured control path."""

    name: str
    busy_send: str  # what deliver() does to a RUNNING turn: queue | steer | preempt | reject

    def open(self, ep: Endpoint) -> None:
        """Connect. Raises ChannelError; the caller falls back to the pane."""

    def state(self) -> State:
        """The engine's own busy / idle / needs-approval, with its age."""

    def deliver(self, text: str, mode: str = "queue") -> Receipt:
        """Hand the engine ONE message. Raises NotWrittenError or WriteUnknownError only."""

    def interrupt(self) -> None:
        """Stop the running turn."""

    def approvals(self) -> list[Approval]:
        """The pending permission requests."""

    def answer(self, approval_id: str, decision: str) -> None:
        """Answer with allow, allow_session or deny."""

    def cursor(self) -> Cursor:
        """The transcript position."""

    def subscribe(self, cb: Callable[[State], None]) -> None:
        """Call `cb` on every state transition (push)."""

    def close(self) -> None:
        """Release the connection."""


REGISTRY: dict[str, Callable[[], Channel]] = {}


def register(name: str, factory: Callable[[], Channel]) -> None:
    """Make `Engine.channel == name` resolve to `factory()`."""
    REGISTRY[name] = factory


def mode(cfg: Config) -> str:
    """`CCT_CHANNEL`: off (default), shadow (compare, deliver nothing) or on. Junk reads off."""
    value = (cfg.env.get("CCT_CHANNEL") or "off").strip().lower()
    return value if value in MODES else "off"


class DeadMemory:
    """Remember a dead endpoint for a while so a broken channel is not retried on every send."""

    def __init__(
        self, ttl: float = DEAD_TTL_S, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """Start empty; `clock` is injectable for tests."""
        self._ttl, self._clock = ttl, clock
        self._until: dict[str, float] = {}

    def mark(self, key: str) -> None:
        """The endpoint `key` just failed."""
        self._until[key] = self._clock() + self._ttl

    def dead(self, key: str) -> bool:
        """True while `key` is inside its dead window."""
        return self._clock() < self._until.get(key, 0.0)


def _bounded(fn: Callable[[], Any], timeout: float) -> tuple[bool, Any]:
    """Run `fn` with a hard cap. (True, value) or (False, reason); never raises, never blocks.

    A DAEMON thread and a queue, not a ThreadPoolExecutor: a pool worker is joined at interpreter
    exit, so one hung `open()` would keep the whole process alive after its work was done.
    """
    box: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

    def run() -> None:
        try:
            box.put((True, fn()))
        except Exception as e:  # noqa: BLE001 - any channel failure is a reason to fall back
            box.put((False, f"{type(e).__name__}: {e}"))

    threading.Thread(target=run, daemon=True).start()
    try:
        return box.get(timeout=timeout)
    except queue.Empty:
        return False, f"timed out after {timeout * 1000:.0f} ms"


def open_channel(
    name: str,
    ep: Endpoint,
    dead: DeadMemory,
    timeout: float = OPEN_TIMEOUT_S,
) -> tuple[Channel | None, str]:
    """Open the channel `name` at `ep`, or (None, reason): the caller then uses the pane.

    Costs nothing on a known-dead endpoint, and at most `timeout` the first time it dies.
    """
    key = f"{name}@{ep.address}"
    if dead.dead(key):
        return None, "dead-memory"
    factory = REGISTRY.get(name)
    if factory is None:
        return None, f"no adapter named {name!r}"
    channel = factory()
    ok, why = _bounded(lambda: channel.open(ep), timeout)
    if not ok:
        dead.mark(key)
        return None, str(why)
    return channel, ""


def timed_state(
    channel: Channel, dead: DeadMemory, key: str, timeout: float = OPEN_TIMEOUT_S
) -> State:
    """The channel's state, or `unknown` when it is slow, broken or known dead."""
    if dead.dead(key):
        return State()
    ok, value = _bounded(channel.state, timeout)
    if not ok or not isinstance(value, State) or value.kind not in STATES:
        dead.mark(key)
        return State()
    return value


def attempt(channel: Channel, text: str, mode_: str = "queue") -> tuple[Receipt | None, str]:
    """Deliver: (receipt, "") on an ack, (None, reason) ONLY after NotWrittenError.

    `WriteUnknownError` (and any other error) propagates: the caller must answer rc 5, never retry.
    """
    try:
        return channel.deliver(text, mode_), ""
    except NotWrittenError as e:
        return None, str(e) or "not written"


# Markers a channel must never overwrite. An idle channel would otherwise turn a human's unsent
# draft (input_busy) or a dialog into "idle", and the next send would type over it.
_KEEP_ALWAYS = frozenset(
    {"needs_login", "usage_capped", "rate_limited", "dead-pane", "wedged", "dormant"}
)
_KEEP_FROM_IDLE = _KEEP_ALWAYS | {"input_busy", "blocked"}


def effective_state(marker: str, ch: State, fresh_ms: int = FRESH_MS) -> str:
    """The state cct acts on: a FRESH channel state replaces the marker reading, else markers.

    needs_approval -> blocked, busy -> cooking, idle -> idle (idle_bg survives: the channel does
    not see background work the pane does). Anything stale or unknown returns `marker` untouched.
    A channel never hides what only the pane can see: error and wedge markers always stand, and a
    channel `idle` may replace only cooking, idle and idle_bg (never input_busy or blocked: that
    is a human's draft or a dialog, and a send would type over it).
    """
    if ch.kind == "unknown" or ch.age_ms > fresh_ms or marker in _KEEP_ALWAYS:
        return marker
    if ch.kind == "needs_approval":
        return "blocked"
    if ch.kind == "busy":
        return "cooking"
    if marker in _KEEP_FROM_IDLE:
        return marker
    return "idle_bg" if marker == "idle_bg" else "idle"


def plan_send(busy_send: str, state: str, fast: bool = False) -> str:
    """What to do with a message: `now`, `steer` or `wait` (for idle), by the engine's semantics.

    A plain send never cancels or breaks running work: preempt and reject engines wait for idle
    (cct keeps its own FIFO); a pending approval always waits, and so does an unknown state for an
    engine that is not a queue. `fast` steers where the engine can.
    """
    if state == "idle" or (state == "unknown" and busy_send == "queue"):
        return "now"  # unknown: only an engine that queues can take a send blind
    if state in {"unknown", "needs_approval"}:
        return "wait"
    if fast and busy_send == "steer":
        return "steer"
    return "now" if busy_send == "queue" else "wait"


def publish_state(directory: str, kind: str, source: str, seq: int) -> None:
    """Write `<directory>/state.json` atomically: {state, since, source, seq} for push readers."""
    privdirs.makedirs(directory)
    path = os.path.join(directory, "state.json")
    tmp = f"{path}.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"state": kind, "since": time.time(), "source": source, "seq": seq}, fh)
    os.replace(tmp, path)


def read_state(directory: str) -> dict[str, Any] | None:
    """The last published state, or None when there is none or it is unreadable."""
    try:
        with open(os.path.join(directory, "state.json"), encoding="utf-8") as fh:
            got = json.load(fh)
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def shadow_log(path: str, rec: dict[str, Any], cap: int = SHADOW_CAP_BYTES) -> None:
    """Append one comparison row; at `cap` bytes the file rotates, all kept (errlog.rotate)."""
    from cct import errlog, jsonio

    try:
        if os.path.getsize(path) >= cap:
            errlog.rotate(path)
    except OSError:  # no file yet
        pass
    jsonio.append_jsonl(path, rec)
