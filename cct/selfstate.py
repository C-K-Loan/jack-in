"""Whether an agent's own status word is contradicted by what is seen of it. For DISPLAY only.

Nothing may decide by it (no reaper, sweep, notice or count): a heartbeat or a redraw also counts
as activity, and a real "I am stuck" must not vanish for that. Pure: it reads nothing itself.
"""

from __future__ import annotations

import calendar
import time

STAMP_HOLDS = 10  # minutes an agent may go on after it wrote `blocked` (its last words)
PANE_HOLDS = 2  # minutes its pane may still read `working` then: a stamp is written mid-turn
_CONTRADICTABLE = ("blocked", "waiting", "idle", "done")  # `working` is never stale by activity


def _epoch(stamp: object) -> float | None:
    try:
        return float(calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return None


def stale_by(state: object, stamp: object, word: str | None, ago: float | None, now: float) -> str:
    """'' (the self-report stands), "pane" or "activity" (what contradicts it).

    `word` is what its pane reads (None = not read), `ago` the minutes since it was active on this
    computer (None = unknown). No stamp, a bad one or one in the future is never stale.
    """
    said = str(state or "").strip().lower()
    then = _epoch(stamp)
    if said not in _CONTRADICTABLE or then is None or then > now:
        return ""
    if said == "blocked" and word == "blocked":
        return ""  # the pane confirms it, whatever the activity says
    if word == "working" and now - then > PANE_HOLDS * 60:
        return "pane"
    if ago is not None and (now - then) / 60 - ago > STAMP_HOLDS:
        return "activity"
    return ""


def said(state: object, stamp: object, by: str, now: float) -> str:
    """The words for a stale self-report, saying no more than is known."""
    then = _epoch(stamp)
    mins = int(now - (then or now)) // 60
    age = (
        f"{mins // 1440} d" if mins >= 2880 else f"{mins // 60} h" if mins >= 60 else f"{mins} min"
    )
    tail = " (stale)" if by == "pane" else ", active since"
    return f"said {str(state).strip().lower()} {age} ago{tail}"
