"""Read-only idle/modal deadlock detection (#146). No keystrokes and no recovery.

WEDGED is a health warning layered over the pane classifier. It requires a visible
modal, no running turn, and positively pending inbound older than the configured age.
Send return codes and verification remain independent of this observation.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from . import engines, inbox, outbox, transcripts
from . import mapping as mapping_mod

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .config import Config
    from .resolve import World


def _consumed(jf: str, payload: str, since: float) -> bool:
    if transcripts.payload_ran(jf, payload, since):
        return True
    events = transcripts.queue_events(jf, payload, since)
    return bool(events and events[-1][1:] == ("remove", "absorbed_mid_turn"))


def _pending_since(cfg: Config, name: str, m: dict[str, Any]) -> Iterator[float]:
    jf = transcripts.locate(cfg, m)
    if jf:
        yield from transcripts.pending_queue(jf)
    for row in inbox.rows(cfg, name):
        ts = transcripts.iso_epoch(row.get("ts"))
        if ts is not None:
            yield ts
    for row in outbox.inflight(cfg, name):
        ts = row.get("t")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            # An entered sender can die after its payload ran. Only the target's
            # message or absorbed-mid-turn removal proves consumption; a live
            # writer alone proves nothing.
            if jf and _consumed(jf, row.get("pane_text") or row.get("text") or "", ts):
                continue
            yield ts


def recovery_hint(name: str) -> str:
    """Both steps are necessary; callers render advice and never execute it."""
    return f"cct draft {name} --recover THEN cct restart {name} (both steps required)"


def detect(
    cfg: Config,
    world: World,
    name: str,
    *,
    pane: str | None = None,
    state: str | None = None,
    m: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Health details for a WEDGED session, {} otherwise. Pass only the visible screen.

    A blocked question or a stranded draft is idle in the sense relevant here: no
    running turn can consume queued messages. Cooking/error/booting panes are excluded.
    Empty prompts below old dialog text and modal-free drafts are not this failure.
    """
    if pane is None:
        pane = world.tmux.capture_pane(name)
    m = m if m is not None else mapping_mod.load_listing(cfg, name) or {}
    eng = m.get("engine") or "claude"
    if state is None:
        from .peek import pane_state

        state = pane_state(eng, pane)
    if state not in ("idle", "idle_bg", "input_busy", "blocked"):
        return {}
    if not engines.open_modal(eng, pane):
        return {}
    # The six-row peek may say idle while a busy marker is just above it. Recheck
    # the visible screen before declaring that the engine has no running turn.
    if engines.classify(eng, pane) == "cooking":
        return {}
    now = time.time() if now is None else now
    stale = [ts for ts in _pending_since(cfg, name, m) if 0 <= ts < now - cfg.wedge_minutes * 60]
    if not stale:
        return {}
    age = int(now - min(stale))
    warning = (
        f"WARN WEDGED: idle with an open modal and pending inbound for {age // 60}m. "
        f"Inspect the pane, then {recovery_hint(name)}. Detection only; recovery is manual."
    )
    return {"warning": warning, "pending_age_s": age}
