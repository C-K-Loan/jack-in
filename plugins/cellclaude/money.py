"""What a call costs: the price list, the daily budget of one cell, and the usage in an answer.

All sums are whole numbers of nano-dollars. A call is charged BEFORE it is made, at the dearest
price it can cause (all input as a one-hour cache write, the whole `max_tokens` as output). Only a
final `usage` in the answer gives the difference back, so a call that breaks off, or a proxy that
dies, costs its reservation.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
from typing import Any, NamedTuple

from cct import privdirs

__all__ = ["PRICES", "WINDOW", "Budget", "Meter", "Price", "usd"]

NANO = 1_000_000_000
WINDOW = 1_000_000  # the largest context window: no request has more input tokens than this
MAX_LINE = 4 << 20  # an event line longer than this is not read for its usage


class Price(NamedTuple):
    """Nano-dollars per token (= dollars per million tokens x 1000)."""

    fresh: int
    write_5m: int
    write_1h: int
    read: int
    out: int

    def worst(self, input_tokens: int, max_tokens: int) -> int:
        """The most a call can cost."""
        return min(input_tokens, WINDOW) * self.write_1h + max_tokens * self.out

    def real(self, use: dict[str, int]) -> int:
        """What a finished call cost; cache writes of unknown age count as one-hour ones."""
        short = min(use["write_5m"], use["write"])
        return (
            use["fresh"] * self.fresh
            + short * self.write_5m
            + (use["write"] - short) * self.write_1h
            + use["read"] * self.read
            + use["out"] * self.out
        )


# The models a cell may use. A model that is not here has no price and is refused.
# From the vendor's public price page, 2026-12-26; Haiku 5.5 at its dearer (long prompt) tier.
PRICES = {
    "claude-fable-5-2": Price(8_000, 10_000, 16_000, 200, 40_000),
    "claude-opus-5-6": Price(4_000, 5_000, 8_000, 200, 20_000),
    "claude-sonnet-5-6": Price(2_000, 2_500, 4_000, 100, 10_000),
    "claude-haiku-5-5": Price(500, 625, 1_000, 50, 2_500),
}


def usd(nano: int) -> str:
    """`1234567890` -> `$1.23`."""
    return f"${nano / NANO:.2f}"


class Budget:
    """One cell's spending today, in one small file. What cannot be read or written is refused."""

    def __init__(self, path: str) -> None:
        """`path` is the counter file; its folder is made when needed."""
        self.path = path
        self._lock = threading.Lock()

    def _load(self, today: str) -> int:
        try:
            with open(self.path, encoding="utf-8") as fh:
                got = json.load(fh)
        except FileNotFoundError:
            return 0
        day, spent = got["day"], got["spent"]
        if not isinstance(day, str) or not isinstance(spent, int) or spent < 0:
            raise ValueError
        return spent if day >= today else 0  # a clock set back does not give a new budget

    def _store(self, today: str, spent: int) -> None:
        d = os.path.dirname(self.path)
        privdirs.makedirs(d)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".claude-budget-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"day": today, "spent": spent}, fh)
        os.replace(tmp, self.path)

    def reserve(self, cost: int, limit: int) -> tuple[str, str]:
        """Charge `cost` against `limit`: `(day, '')`, or `('', why not)`."""
        today = time.strftime("%Y-%m-%d")
        with self._lock:
            try:
                spent = self._load(today)
                if spent + cost > limit:
                    return "", (
                        f"this cell's budget for today does not cover the call: {usd(spent)} of"
                        f" {usd(limit)} used, the call may cost {usd(cost)}"
                    )
                self._store(today, spent + cost)
            except (OSError, ValueError, KeyError, TypeError):
                return "", "this cell's budget file cannot be read or written"
        return today, ""

    def settle(self, day: str, reserved: int, real: int) -> None:
        """Replace a reservation of `day` by the real cost. When this fails, it stands."""
        with (
            self._lock,
            contextlib.suppress(OSError, ValueError, KeyError, TypeError),
        ):
            if time.strftime("%Y-%m-%d") == day:
                self._store(day, max(0, self._load(day) - reserved + real))


def _count(value: Any) -> int:
    return value if type(value) is int and value > 0 else 0


class Meter:
    """Reads the token counts out of an answer while it passes by."""

    def __init__(self, *, stream: bool) -> None:
        """`stream`: the answer is a list of events, else one JSON object."""
        self.stream, self.final, self._seen = stream, False, False
        self.use = dict.fromkeys(("fresh", "write", "write_5m", "read", "out"), 0)
        self._buf, self._skip = b"", False

    def _take(self, usage: Any) -> bool:
        """Keep the highest count seen of each kind; False when there is no usage in it."""
        if not isinstance(usage, dict) or type(usage.get("output_tokens")) is not int:
            return False
        ages = usage.get("cache_creation")
        got = {
            "fresh": usage.get("input_tokens"),
            "write": usage.get("cache_creation_input_tokens"),
            "write_5m": ages.get("ephemeral_5m_input_tokens") if isinstance(ages, dict) else 0,
            "read": usage.get("cache_read_input_tokens"),
            "out": usage.get("output_tokens"),
        }
        for k, v in got.items():
            self.use[k] = max(self.use[k], _count(v))
        return True

    def _event(self, line: bytes) -> None:
        if not line.startswith(b"data:"):
            return
        try:
            got = json.loads(line[5:])
        except (ValueError, RecursionError):
            return
        if not isinstance(got, dict):
            return
        if got.get("type") == "message_start" and isinstance(got.get("message"), dict):
            self._take(got["message"].get("usage"))
        elif got.get("type") == "message_delta" and self._take(got.get("usage")):
            self._seen = True  # not final yet: a stream may have several of these
        elif got.get("type") == "message_stop":
            self.final = self._seen

    def feed(self, chunk: bytes) -> None:
        """The next bytes of the answer."""
        self._buf += chunk
        if not self.stream:
            return
        *lines, self._buf = self._buf.split(b"\n")
        for line in lines:
            if not self._skip:
                self._event(line)
            self._skip = False
        if len(self._buf) > MAX_LINE:
            self._buf, self._skip = b"", True

    def end(self) -> None:
        """The answer is complete (never called for one that broke off)."""
        if self.stream:
            return
        with contextlib.suppress(ValueError, RecursionError):
            got = json.loads(self._buf)
            self.final = isinstance(got, dict) and self._take(got.get("usage"))
