"""Operator-only DB notifications and persistent mirror alert deduplication."""

from __future__ import annotations

import contextlib
import os
import time
from contextvars import ContextVar
from typing import TYPE_CHECKING

from . import bus, errlog
from .jsonio import locked, read_json, write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .config import Config


def target(cfg: Config) -> str:
    """A DB operator alert must never enter the human/Telegram channel."""
    value = cfg.alert_target.strip()
    return "" if value.lower() in ("", "human", "off") else value


def _ledger(cfg: Config) -> str:
    return os.path.join(cfg.db_dir, "mirror-alerts.json")


# the paths an export pass found clean so far; None = no pass is running in this context
_clean: ContextVar[set[str] | None] = ContextVar("cct_mirror_clean", default=None)


@contextlib.contextmanager
def mirror_pass(cfg: Config) -> Iterator[None]:
    """One export pass: its clean mirrors reach the ledger together, in at most one write.

    A pass calls `mirror(path, None)` once per clean file (about 1,750 on the fleet primary) after
    every apply; each call used to rewrite and fsync the unchanged ledger (2 s per apply). A NEW
    alert is still written at once: that is what keeps two concurrent passes from both sending it.
    """
    clean: set[str] = set()
    token = _clean.set(clean)
    try:
        yield
    finally:
        _clean.reset(token)
        _clear(cfg, clean)


def _clear(cfg: Config, paths: set[str]) -> None:
    """Drop the alerts of `paths`; no lock and no write when the ledger names none of them."""
    ledger = _ledger(cfg)
    if paths.isdisjoint(read_json(ledger, {})):
        return
    with locked(ledger):
        state = {p: d for p, d in read_json(ledger, {}).items() if p not in paths}
        if state:
            write_json_atomic(ledger, state)
        else:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(ledger)


def mirror(cfg: Config, path: str, digest: str | None) -> None:
    """Alert once for the observed content, across pulls and concurrent processes.

    None clears the alert after adoption/export. This ledger contains notification state
    only; it never recovers writes or changes the mirror guard's persistent findings.
    """
    if digest is None:
        clean = _clean.get()
        if clean is None:
            _clear(cfg, {path})
        else:
            clean.add(path)
        return
    ledger = _ledger(cfg)
    with locked(ledger):
        state = read_json(ledger, {})
        if state.get(path) == digest:
            return
        who = target(cfg)
        if who:
            bus.log_message(
                cfg,
                "cct",
                who,
                "",
                "normal",
                "db",
                f"mirror diverged: {path}",
                status="mirror-diverged",
            )
        state[path] = digest
        write_json_atomic(ledger, state)


SCHEMA_ALERT_EVERY_S = 3600.0


def schema_old(cfg: Config, have: int, want: int, now: float) -> None:
    """Tell the operator, at most once an hour per host, that a write met an old primary schema.

    D3: only `cct db init` migrates, so an ordinary write on an old schema fails and its rows
    wait in the queue; a drain row is not something a human sees in time.
    """
    ledger = os.path.join(cfg.db_dir, "schema-alert.json")
    who = target(cfg)
    if not who:
        return
    with locked(ledger):
        last = read_json(ledger, {}).get("ts", 0.0)
        if now - last < SCHEMA_ALERT_EVERY_S:
            return
        bus.log_message(
            cfg,
            "cct",
            who,
            "",
            "normal",
            "db",
            f"primary schema is {have}, cct expects {want}: run `cct db init` on the primary "
            f"({cfg.db_primary or cfg.host_label}); writes wait in the queue until then",
            status="schema-old",
        )
        write_json_atomic(ledger, {"ts": now})


def litestream(cfg: Config, age: float | None, stale_after: float, why: str | None = None) -> str:
    """Alert ONCE per incident when the primary's Litestream replica is stale; one line on recovery.

    `age` is the seconds since the replica dir last changed (None = not configured / unknown: no
    verdict, the ledger is left alone). The incident goes to `cct errors`, and to the operator
    (CCT_ALERT_TARGET) on the bus; the next call in the same incident is silent, and the first
    healthy one afterwards sends the recovery line and clears the ledger. 2026-12-08: the replica
    was dead 7.7 h while `cct db status` said HARD the whole time and nobody was told.
    `why` is the caller's verdict from `db.litestream_health` ("" = healthy, text = the reason);
    None keeps the bare rule "older than `stale_after`". Returns "alert", "recovered" or "".
    """
    if age is None:
        return ""
    ledger = os.path.join(cfg.db_dir, "litestream-alert.json")
    stale = bool(why) if why is not None else age > stale_after
    if not stale and not os.path.exists(ledger):
        return ""
    who = target(cfg)
    with locked(ledger):
        state = read_json(ledger, {})
        if stale and state:
            return ""
        if stale:
            what = why or f"{int(age)}s old (> {stale_after:g}s)"
            text = (
                f"the Litestream replica of the cct DB is unhealthy: {what}; replication is dead "
                f"or stuck; `cct db status` says HARD. Check "
                f"`systemctl --user status cct-litestream` (never restart it mid-rewrite)"
            )
            errlog.record(cfg.cct_dir, "db", "litestream replica stale", text, age_s=int(age))
            if who:
                bus.log_message(
                    cfg, "cct", who, "", "normal", "db", text, status="litestream-stale"
                )
            write_json_atomic(ledger, {"since": time.time(), "age_s": int(age)})
            return "alert"
        if not state:
            return ""
        down = int(time.time() - float(state.get("since", time.time())))
        if who:
            bus.log_message(
                cfg,
                "cct",
                who,
                "",
                "normal",
                "db",
                f"the Litestream replica of the cct DB is fresh again ({int(age)}s old) after "
                f"about {down}s",
                status="litestream-recovered",
            )
        with contextlib.suppress(FileNotFoundError):
            os.unlink(ledger)
        return "recovered"
