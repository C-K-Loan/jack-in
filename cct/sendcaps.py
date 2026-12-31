"""Burst cap and loop guard for agent-to-agent sends. Over a limit a send is QUEUED, never dropped.

State: `<outbox_dir>/sendcaps.json`, one row `[slot, sender, target, text hash]` per admitted or
queued send, where `slot` is the time the message may be typed. `admit` answers that time under
one flock and prunes rows older than the longest window. A state file that cannot be read or
written admits the send: a limit must never cost a message.

The state lock is waited for LOCK_WAIT seconds, then the send is ADMITTED: a stopped or hung
holder must never hang every agent send on the host.

Burst: at most CCT_SEND_BURST slots per sender and target in any CCT_SEND_BURST_WINDOW.
Loop: the same text passing between two agents IN BOTH DIRECTIONS at most CCT_SEND_LOOP times
in any CCT_SEND_LOOP_WINDOW. 0 turns a limit off.
"""

from __future__ import annotations

import hashlib
import os
import time
from typing import TYPE_CHECKING, Any

from . import privdirs
from .errors import CctError
from .jsonio import read_json, write_json_atomic
from .throttle import _acquire

if TYPE_CHECKING:
    from .config import Config

__all__ = ["admit"]

LOCK_WAIT = 2.0  # seconds to wait for the host-wide limiter lock; then the send is admitted
BURST, BURST_WINDOW = 20, 60
LOOP, LOOP_WINDOW = 6, 600
AHEAD = 6 * 3600  # a slot later than this is a clock that went back, not a queue


def _limit(cfg: Config, key: str, default: int) -> int:
    try:
        return max(0, int(cfg.env.get(key) or default))
    except ValueError:
        return default


def _sound(raw: Any, after: float, before: float) -> list[list[Any]]:
    """The rows that can be counted; a damaged row, or one from a clock that went back, is not."""
    return [
        r
        for r in (raw if isinstance(raw, list) else [])
        if isinstance(r, list)
        and len(r) == 4
        and type(r[0]) in (int, float)
        and all(isinstance(x, str) for x in r[1:])
        and after < r[0] <= before
    ]


def admit(cfg: Config, sender: str, target: str, text: str) -> tuple[float, str]:
    """Book a slot for this send: `(0.0, "")` = type it now, else `(not before, why)`."""
    burst = _limit(cfg, "CCT_SEND_BURST", BURST)
    window = _limit(cfg, "CCT_SEND_BURST_WINDOW", BURST_WINDOW)
    loop = _limit(cfg, "CCT_SEND_LOOP", LOOP)
    loop_window = _limit(cfg, "CCT_SEND_LOOP_WINDOW", LOOP_WINDOW)
    digest = hashlib.sha256(" ".join(text.split()).encode("utf-8", "replace")).hexdigest()[:16]
    state = os.path.join(cfg.outbox_dir, "sendcaps.json")  # not *.jsonl: never a target
    try:
        privdirs.makedirs(cfg.outbox_dir)
        with open(state + ".lock", "a") as lock:
            try:
                _acquire(lock, state + ".lock", LOCK_WAIT)
            except CctError:
                return 0.0, ""  # a stopped holder must never block or cost a message
            now = time.time()
            keep = now - max(window, loop_window)
            rows = _sound(read_json(state), keep, now + max(AHEAD, window, loop_window))
            mine = sorted(r[0] for r in rows if r[1:3] == [sender, target])
            slot, why = now, ""
            if mine and mine[-1] > now:  # earlier ones are still queued: go behind them
                slot, why = mine[-1], "earlier messages from you are still queued"
            if burst and len(mine) >= burst and mine[-burst] + window > slot:
                slot = mine[-burst] + window
                why = f"burst cap: {burst} sends per {window}s to one target"
            pair = [r for r in rows if r[3] == digest and {r[1], r[2]} == {sender, target}]
            pair.sort()
            if (
                loop
                and len(pair) >= loop
                and any(r[1] == target for r in pair)
                and pair[-loop][0] + loop_window > slot
            ):
                slot = pair[-loop][0] + loop_window
                why = f"loop guard: the same text went back and forth {len(pair)} times"
            write_json_atomic(state, [*rows, [slot, sender, target, digest]])
    except OSError:
        return 0.0, ""
    return (slot, why) if why else (0.0, "")
