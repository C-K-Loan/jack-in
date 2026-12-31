"""One durable SENDER-side bus row per send that did NOT deliver (M24 finding 2).

Before this, only 2 of 5 failure kinds left a record: a dialog-blocked send lived in the
RECEIVER's journal, an unknown-target refusal (rc 3) was recorded nowhere, and a send queued while
the link was down (rc 9) left no trace of when it was queued or how long it waited. Delivered
sends already have their bus row (local) or are mirrored from the receiver (cross-host).

The row is kind="send-outcome" on the sender's bus, so `cct log`, the dash and the benches read it
with no new store. `status` says which outcome (`refused` rc 2/3/4/6/7, `queued` rc 9,
`delivered-late` for a queued message a later pass delivered) and the additive `rc`, `queued_at`,
`settled_at`, `wait_s` fields carry the numbers. The text is the refusal's own message, never the
payload. Nothing is typed anywhere and no agent is told: this is a record, not a notice. A bus
failure never turns a send's verdict into a crash.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from . import errlog
from .bus import log_message
from .errors import (
    EXIT_BLOCKED,
    EXIT_CONTESTED,
    EXIT_FAILED,
    EXIT_NEEDS_LOGIN,
    EXIT_QUEUED,
    EXIT_TAMPER,
)

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = ["KIND", "record", "record_late"]

KIND = "send-outcome"
_REFUSED = (EXIT_BLOCKED, EXIT_FAILED, EXIT_NEEDS_LOGIN, EXIT_CONTESTED, EXIT_TAMPER)


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def record(
    cfg: Config, world: World, target: str, rc: int, note: str, started: float, origin: str = ""
) -> None:
    """Write the row for a send that ended with `rc`; delivered / usage verdicts write nothing."""
    if rc != EXIT_QUEUED and rc not in _REFUSED:
        return
    from .messaging import resolved_sender

    with errlog.swallow(cfg, "send-outcome", "send-outcome bus row failed"):
        sender = resolved_sender(cfg, world, origin)
        now = time.time()
        extra = (
            {"rc": str(rc), "queued_at": _iso(started)} if rc == EXIT_QUEUED else {"rc": str(rc)}
        )
        extra["settled_at"] = _iso(now)
        extra["wait_s"] = f"{now - started:.1f}"
        log_message(
            cfg, sender, target, "", "normal", KIND, note.strip()[:300] or f"rc {rc}",
            status="queued" if rc == EXIT_QUEUED else "refused", extra=extra,
        )  # fmt: skip


def record_late(
    cfg: Config, host: str, row: dict[str, object], rc: int, settled: float | None = None
) -> None:
    """A message queued while `host` was unreachable has now been settled by a later pass."""
    now = settled if settled is not None else time.time()
    queued = float(str(row.get("ts") or now))
    origin = str(row.get("origin") or "")
    with errlog.swallow(cfg, "send-outcome", "late send-outcome bus row failed"):
        log_message(
            cfg, origin.partition("@")[0] or "human-cli", f"{host}:{row['name']}", "", "normal",
            KIND, f"queued message settled by a later pass (rc {rc})",
            status="delivered-late" if rc in (0, 5, 8) else "refused",
            extra={"rc": str(rc), "queued_at": _iso(queued), "settled_at": _iso(now),
                   "wait_s": f"{now - queued:.1f}"},
        )  # fmt: skip
