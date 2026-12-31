"""Egress limits and the request log of a cell's broker (permission profiles S7).

gluetun has no per-client limits, so these are the ONLY caps that protect the shared exit IP.
They apply in `web-vpn` and `allowlist` mode (the counters, not the VPN-only rules), per cell:

  rate      new connections per minute (token bucket, burst = rate)        -> 429 + Retry-After
  hostrate  new connections per minute per destination registrable domain  -> 429 + Retry-After
  conns     concurrent tunnels                                             -> 503
  down/up   bytes per UTC day, persisted (atomic) so a restart does not reset them
            -> new connections 429 until 00:00 UTC; live tunnels are CUT when they cross it

A tunnel is also cut at 512 MiB, 1 h of life or 300 s idle. Every connection that reached a limit
check leaves ONE line in `<cct dir>/egress/<cell>.req.jsonl` when it ends: host, port, method,
bytes, verdict. Never a path, a query, a header or a body (they carry tokens and personal data).

Pure policy plus a little file IO; the clock, the wall clock and the log writer are injected, so
the gate runs it with no sleeping and no network.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import math
import os
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any

from . import privdirs

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["Bucket", "Limits", "Ticket", "clean_host", "registrable", "used"]

TUNNEL_BYTES = 512 << 20  # per tunnel, up + down
TUNNEL_S = 3600.0  # per tunnel lifetime
FLUSH_S = 5.0  # a live tunnel persists the day's counters at most this often
MAX_HOSTS = 1024  # per-host buckets kept; idle (full) ones are dropped past this
HOST_MAX = 253
# the second-level labels of two-letter country domains (`bbc.co.uk`): a deliberately small list,
# no public-suffix database. A miss only groups two sites of one tenant (or splits one site's
# subdomains), which the per-host bucket tolerates either way.
_SECOND = frozenset({"co", "com", "org", "net", "gov", "edu", "ac", "or", "ne", "go"})


def clean_host(host: str) -> str:
    """The host as asked, for the log: lowercase, cut at any `/ ? # @ space`, length-capped."""
    host = host.strip().lower()
    for sep in "/?#@ ":
        host = host.partition(sep)[0]
    return host[:HOST_MAX]


def registrable(host: str) -> str:
    """`a.b.example.com` -> `example.com`, `x.bbc.co.uk` -> `bbc.co.uk`; an IP literal as is."""
    host = clean_host(host).rstrip(".")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        return host
    labels = host.split(".")
    if len(labels) <= 2:
        return host
    take = 3 if len(labels[-1]) == 2 and labels[-2] in _SECOND else 2
    return ".".join(labels[-take:])


class Bucket:
    """A token bucket: `rate` tokens a minute, a burst of `rate`; starts full."""

    def __init__(self, now: float) -> None:
        """A full bucket as of `now`."""
        self.tokens: float | None = None
        self.stamp = now

    def wait(self, rate: int, now: float) -> float:
        """Seconds until one token is there (0 when there is one now). Refills; takes nothing."""
        if rate <= 0:  # a hand-edited or replicated row (the CLI refuses 0): nothing passes
            return 60.0
        cap = float(rate)
        if self.tokens is None:
            self.tokens = cap
        else:
            self.tokens = min(cap, self.tokens + (now - self.stamp) * rate / 60.0)
        self.stamp = now
        return 0.0 if self.tokens >= 1.0 else (1.0 - self.tokens) * 60.0 / rate

    def take(self) -> None:
        """Spend one token (only after `wait` said 0)."""
        assert self.tokens is not None  # noqa: S101 -- wait() always ran first
        self.tokens -= 1.0

    def full(self, rate: int, now: float) -> bool:
        """True when idle long enough to hold nothing worth remembering."""
        self.wait(rate, now)
        return (self.tokens or 0.0) >= rate


def _day(wall: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(wall))


def _to_midnight(wall: float) -> int:
    return max(1, 86400 - int(wall) % 86400)


def _read(path: str, day: str) -> tuple[int, int]:
    """(down, up) counted today, or (0, 0): no file, other day, or a file we cannot read."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("day") == day:
            return max(0, int(data["down"])), max(0, int(data["up"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return 0, 0


def used(path: str, wall: float | None = None) -> dict[str, int]:
    """`{down, up}` bytes counted today in the budget file at `path` (for `cct org net`)."""
    down, up = _read(path, _day(time.time() if wall is None else wall))
    return {"down": down, "up": up}


class Ticket:
    """One connection through the limits: admitted or refused, counts bytes, logs at the end."""

    def __init__(self, owner: Limits, host: str, port: int, lim: dict[str, int]) -> None:
        """A connection to `host:port` under the limits `lim`; `code` 0 means admitted."""
        self.owner, self.raw, self.port, self.lim = owner, host, port, lim
        self.host = clean_host(host)
        self.code, self.why, self.retry = 0, "", 0
        self.ip, self.kind, self.method = "", "CONNECT", "TLS"
        self.up = self.down = 0
        self.verdict = "ALLOW"
        self.t0 = owner.wall()
        self.m0 = owner.clock()
        self._held = False
        self._closed = False

    def deny(self, why: str) -> None:
        """Record that this connection was refused (by the limits or by the rules).

        The raw CONNECT host is agent text: wherever a reason quotes it, the log gets the cleaned
        host instead (a path or a token in the host part must not reach the request log).
        """
        self.verdict = "DENY"
        self.why = (why if self.raw == self.host else why.replace(self.raw, self.host))[:200]

    def cut(self, why: str) -> str:
        """Record that a live tunnel was cut; returns `why`."""
        self.verdict, self.why = "CUT", why
        return why

    def charge(self, n: int, outbound: bool) -> str:
        """Count `n` bytes (`outbound` = cell -> web). `''` to go on, else why to cut now."""
        if outbound:
            self.up += n
        else:
            self.down += n
        why = self.owner.charge(n, outbound, self.lim)
        if not why and self.up + self.down > TUNNEL_BYTES:
            why = "tunnel: more than 512 MiB in one tunnel"
        if not why and self.owner.clock() - self.m0 >= TUNNEL_S:
            why = "tunnel: open for 1 h"
        return self.cut(why) if why else ""

    def expired(self) -> str:
        """`''` while the tunnel may live, else why it is cut (its hour is up)."""
        if self.owner.clock() - self.m0 >= TUNNEL_S:
            return self.cut("tunnel: open for 1 h")
        return ""

    def close(self) -> None:
        """End of the connection: free the slot, persist the counters, write the log line."""
        if self._closed:
            return
        self._closed = True
        self.owner.release(self._held)
        self.owner.record(self)


class Limits:
    """The counters of ONE cell: per-cell and per-host buckets, live tunnels, the day's bytes."""

    def __init__(
        self,
        path: str,
        cell: str,
        log: Callable[[dict[str, Any]], None],
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        """`path`: the budget file; `cell`: the name in log lines; `log` gets one dict per line."""
        self.path, self.cell, self._log = path, cell, log
        self.clock, self.wall = clock, wall
        self._lock = threading.Lock()
        self._cell_bucket = Bucket(clock())
        self._hosts: dict[str, Bucket] = {}
        self._live = 0
        self._day = _day(wall())
        self._down, self._up = _read(path, self._day)
        self._dirty = False
        self._flushed = clock()

    # -- admission ----------------------------------------------------------------------------
    def admit(self, host: str, port: int, lim: dict[str, int]) -> Ticket:
        """A ticket for a new connection: `code` 0 when it may go, else the refusal."""
        t = Ticket(self, host, port, lim)
        with self._lock:
            now, wall = self.clock(), self.wall()
            self._roll(wall)
            for k, used_k in (("down", self._down), ("up", self._up)):
                if used_k >= lim[k]:
                    t.code, t.retry = 429, _to_midnight(wall)
                    t.deny(f"{k}: daily budget used up ({used_k}/{lim[k]} bytes); resets 00:00 UTC")
                    return t
            if self._live >= lim["conns"]:
                t.code = 503
                t.deny(f"conns: {lim['conns']} tunnels are open already")
                return t
            key = registrable(host)
            bucket = self._hosts.setdefault(key, Bucket(now))
            for name, b, per in (
                ("rate", self._cell_bucket, f"{lim['rate']}/min for the cell"),
                ("hostrate", bucket, f"{lim['hostrate']}/min for {key}"),
            ):
                wait = b.wait(lim[name], now)
                if wait > 0:
                    t.code, t.retry = 429, max(1, math.ceil(wait))
                    t.deny(f"{name}: more than {per} (retry in {t.retry}s)")
                    return t
            self._cell_bucket.take()
            bucket.take()
            self._live += 1
            t._held = True  # noqa: SLF001 -- the ticket frees this slot on close
            self._trim(now, lim["hostrate"])
        return t

    def _trim(self, now: float, rate: int) -> None:
        """Past MAX_HOSTS, forget the buckets that are full again (nothing to remember)."""
        if len(self._hosts) > MAX_HOSTS:
            self._hosts = {k: b for k, b in self._hosts.items() if not b.full(rate, now)}

    # -- bytes --------------------------------------------------------------------------------
    def _roll(self, wall: float) -> None:
        """A new UTC day starts at zero."""
        day = _day(wall)
        if day != self._day:
            self._day, self._down, self._up, self._dirty = day, 0, 0, True

    def charge(self, n: int, outbound: bool, lim: dict[str, int]) -> str:
        """Add `n` bytes to today's total. `''` while under budget, else why to cut."""
        with self._lock:
            self._roll(self.wall())
            if outbound:
                self._up += n
            else:
                self._down += n
            self._dirty = True
            if self.clock() - self._flushed >= FLUSH_S:
                self._flush()
            if self._down > lim["down"]:
                return f"down: daily budget of {lim['down']} bytes crossed; resets 00:00 UTC"
            if self._up > lim["up"]:
                return f"up: daily budget of {lim['up']} bytes crossed; resets 00:00 UTC"
        return ""

    def _flush(self) -> None:
        """Persist the day's counters (atomic replace); a failure never stops traffic."""
        self._dirty = False
        self._flushed = self.clock()
        with contextlib.suppress(OSError):
            d = os.path.dirname(self.path)
            privdirs.makedirs(d)
            fd, tmp = tempfile.mkstemp(dir=d, prefix=".budget-")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"day": self._day, "down": self._down, "up": self._up}, fh)
            os.replace(tmp, self.path)

    # -- end of a connection ------------------------------------------------------------------
    def release(self, held: bool) -> None:
        """Free the connection slot (if the ticket held one) and persist what is pending."""
        with self._lock:
            if held:
                self._live -= 1
            if self._dirty:
                self._flush()

    def record(self, t: Ticket) -> None:
        """The log line of a finished connection: no path, no query, no header, no body."""
        self._log(
            {
                "ts_start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t.t0)),
                "ts_end": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.wall())),
                "cell": self.cell,
                "agent": self.cell,  # the broker sees the cell, not which agent in it
                "kind": t.kind,
                "method": t.method,
                "host": t.host,
                "ip": t.ip,
                "port": t.port,
                "bytes_up": t.up,
                "bytes_down": t.down,
                "verdict": t.verdict,
                "why": t.why,
            }
        )

    def live(self) -> int:
        """Tunnels open right now."""
        with self._lock:
            return self._live
