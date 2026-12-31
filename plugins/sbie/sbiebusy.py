"""Is the user busy? The idle gate of the Sandboxie wrapper (design 12.1 + 12.8 MUST 1, 4).

The cell may drive a box ONLY when none of these signals holds. Each is a source behind a tiny
interface: boxd's Windows side supplies the real ones (GetLastInputInfo, Pad-Activity.ps1,
Playnite/Gopher-Watch, Sunshine, the GPU state) and tests supply fakes. A source that cannot answer
counts as BUSY (fail closed). Injected input (SendInput by boxd itself) and ViGEm virtual pads are
never the user's: `real_idle_seconds` drops them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

__all__ = ["IDLE_MIN_S", "InputEvent", "Signal", "busy_reason", "busy_why", "real_idle_seconds"]

IDLE_MIN_S = 15 * 60


class Signal(Protocol):
    """One busy source. `name` is the reason a refusal shows (`user_busy:<name>`)."""

    name: str

    def busy(self) -> bool:
        """True when the user is using the PC through this source; any failure counts as busy."""


@dataclass(frozen=True)
class InputEvent:
    """One input event: `ts` seconds; `injected` = boxd's SendInput; `vigem` = virtual pad."""

    ts: float
    injected: bool = False
    source: str = "hid"


def real_idle_seconds(events: Iterable[InputEvent], now: float) -> float:
    """Seconds since the last REAL input (injected and ViGEm do not count); no event = infinity."""
    real = [e.ts for e in events if not e.injected and e.source != "vigem"]
    return now - max(real) if real else float("inf")


def busy_why(signals: Sequence[Signal], reason: str) -> str:
    """What the `reason` signal saw (pid + image), for the refusal's `detail`; '' = nothing."""
    for sig in signals:
        why = getattr(sig, "why", "")
        if sig.name == reason and why:
            return str(why)
    return ""


def busy_reason(signals: Sequence[Signal]) -> str:
    """Name of the first busy signal ('' = idle); one that raises is busy as `<name>_unknown`."""
    for sig in signals:
        try:
            if sig.busy():
                return sig.name
        except Exception:  # noqa: BLE001, PERF203 - fail closed on ANY source failure
            return f"{sig.name}_unknown"
    return ""
