"""A claude turn that ENDED in an `API Error:` line leaves the pane idle with work pending.

Seen 2026-12-03 (a live dev): "API Error: Sonnet 5.5's safeguards flagged this message ...
[reasoning_extraction]". The pane went back to an empty prompt and sat there ~15 min; nothing
noticed. The monitor (auto mode) now sees "idle, and the last thing on screen is an API error"
and does two things:

Primary detector: the TRANSCRIPT. claude writes the error as an assistant row with
`isApiErrorMessage: true` (model "<synthetic>"; a safeguard flag also carries
`stop_details: {type: refusal, category: ...}`), and when that is the last user/assistant row the
turn ended in the error. The row's uuid also names the occurrence exactly. Only when no transcript
can be read is the pane's shape (an `API Error:` row above the prompt) the fallback.

* ONE plain nudge to the agent per `_WINDOW` (30 min): continue, do not re-paste what was flagged.
* If the SAME kind of error ends a turn again within the window (after the nudge), tell the
  agent's fleet manager ONCE, suggesting a model switch typed into the pane.

Only transient/refusal kinds are handled (safeguard flag, overloaded, 5xx). Usage limits, rate
limits and auth have their own paths and are never matched here. A dormant or busy pane is never
touched, and neither is one a human is attached to. Best effort: a failure never stops a sweep.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import TYPE_CHECKING, Any

from . import errlog
from .procutil import read_json_dict, write_json_tmp

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = ["detect", "visit"]

_WINDOW = 1800.0  # at most one nudge per agent per this many seconds; also the escalation window
_LOOKBACK = 8  # rows above the prompt that can still belong to the ending turn
_PROMPT = "\u276f"  # claude's prompt glyph (escaped: it is an ambiguous character to the linter)
_IDLE = ("idle", "idle_bg")
_NUDGE_HEAD = "Your last turn ended"  # how a nudge we typed is recognised in the scrollback
_OTHER_PATHS = re.compile(
    r"usage limit|rate.?limit|\b429\b|\b401\b|authenticat|invalid api key|credit balance|/login",
    re.IGNORECASE,
)
_OTHER_ERRORS = ("rate_limit", "authentication_failed", "billing_error", "oauth_org_not_allowed")
_SERVER = re.compile(
    r"\b5\d\d\b|internal server error|service unavailable|bad gateway|gateway time-?out|api_error",
    re.IGNORECASE,
)
_LABELS = {
    "safeguard": "a safeguard flag on the message",
    "overloaded": "the API was overloaded",
    "server": "a server error",
}


def _is_border(row: str) -> bool:
    s = row.strip()
    return bool(s) and set(s) <= set("─━═-│ ")


def detect(pane: str) -> tuple[str, int, list[str]] | None:
    """(kind, row index of the error, rows) when the pane's LAST event is a handled API error."""
    rows = [ln for ln in pane.splitlines() if ln.strip()]
    prompt = next((i for i in range(len(rows) - 1, -1, -1) if _PROMPT in rows[i]), None)
    if prompt is None:
        return None
    found: list[int] = []
    for i in range(prompt - 1, max(prompt - 1 - _LOOKBACK, -1), -1):
        row = rows[i]
        if _is_border(row):
            continue
        if row.lstrip().startswith(("\u25cf", _PROMPT)):
            break  # assistant output or a user line: the error (if any) is not the last event
        found.append(i)
    text = "\n".join(rows[i] for i in sorted(found))
    if "API Error:" not in text or _OTHER_PATHS.search(text):
        return None
    kind = _kind_of_text(text)
    if kind is None:
        return None
    err_idx = min(i for i in found if "API Error:" in rows[i])
    return kind, err_idx, rows


_TAIL_BYTES = 65536


def _last_turn_row(jf: str) -> dict[str, Any] | None:
    """The newest user/assistant record of a transcript (tail read), None when unreadable."""
    try:
        with open(jf, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - _TAIL_BYTES))
            lines = fh.read().decode("utf-8", "ignore").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            d = json.loads(line)
        except ValueError:
            continue  # a window opened mid-record, or a torn write
        if isinstance(d, dict) and d.get("type") in ("user", "assistant"):
            return d
    return None


def _kind_of_row(row: dict[str, Any]) -> str | None:
    """The handled kind of an API-error assistant row, None for anything else."""
    if row.get("type") != "assistant" or not row.get("isApiErrorMessage"):
        return None
    msg = row.get("message") or {}
    blocks = msg.get("content")
    text = (
        " ".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        if isinstance(blocks, list)
        else str(blocks or "")
    )
    details = msg.get("stop_details") or {}
    if _OTHER_PATHS.search(text) or str(row.get("error") or "") in _OTHER_ERRORS:
        return None
    if details.get("type") == "refusal" or "safeguards" in text.lower():
        return "safeguard"
    return _kind_of_text(text)


def _kind_of_text(text: str) -> str | None:
    low = text.lower()
    if "safeguards" in low or "reasoning_extraction" in low:
        return "safeguard"
    if "overloaded" in low or re.search(r"\b529\b", low):
        return "overloaded"
    if _SERVER.search(text):
        return "server"
    return None


def from_transcript(cfg: Config, name: str) -> tuple[bool, str, str]:
    """(readable, kind, row uuid): kind is '' when the newest turn row is not a handled error."""
    from . import mapping, transcripts

    jf = transcripts.locate(cfg, mapping.load_listing(cfg, name))
    row = _last_turn_row(jf) if jf else None
    if row is None:
        return False, "", ""
    kind = _kind_of_row(row)
    return True, kind or "", str(row.get("uuid") or "") if kind else ""


def _path(cfg: Config, name: str) -> str:
    return os.path.join(cfg.cct_dir, "apierr", f"{name}.json")


def _read(cfg: Config, name: str) -> dict[str, Any] | None:
    return read_json_dict(_path(cfg, name))


def _write(cfg: Config, name: str, rec: dict[str, Any]) -> None:
    write_json_tmp(_path(cfg, name), rec)


def _nudge_text(kind: str) -> str:
    return (
        f"{_NUDGE_HEAD} with an API error ({_LABELS[kind]}). Continue your task; "
        f"do not re-paste the text that was flagged."
    )


def _escalate(cfg: Config, world: World, name: str, kind: str) -> None:
    from . import alerts, boxstuck

    dest = boxstuck._manager(cfg, name)  # noqa: SLF001 — the one "who manages this agent" lookup
    route = alerts._route(cfg, world, dest)  # noqa: SLF001 — one route table
    if route in ("live", "park", "relay"):
        alerts._deliver(  # noqa: SLF001
            cfg,
            world,
            dest,
            route,
            f"[cct auto-alert] '{name}' has had its turn end in an API error twice in "
            f"{int(_WINDOW // 60)} min ({_LABELS[kind]}), even after cct nudged it to continue. "
            f"Retrying probably will not help. Look with `cct peek {name} --full`; if it keeps "
            f"happening, switch its model by typing `/model <other>` into its pane.",
        )


def visit(cfg: Config, world: World, name: str, engine_name: str, state: str, now: float) -> str:
    """One monitor visit. Returns what happened: '', 'nudged', 'escalated' or 'refused'."""
    if engine_name != "claude" or state not in _IDLE:
        return ""  # never a dormant, busy, blocked or capped pane
    with errlog.swallow(cfg, "apierr", "api-error monitor visit failed"):
        readable, kind, uuid = from_transcript(cfg, name)
        err_idx = -1
        rows: list[str] = []
        if not readable:  # no transcript to read: the pane's shape is the fallback
            hit = detect(world.tmux.capture_pane(name, scrollback=50))
            if hit is not None:
                kind, err_idx, rows = hit
        if not kind:
            return ""
        rec = _read(cfg, name)
        if rec is None or now - float(rec.get("nudged") or 0) >= _WINDOW:
            if world.tmux.has_human_client(name):
                return "refused"  # a person is looking: no keystrokes under them
            from .throttle import throttle

            with throttle(cfg, target=name):
                world.tmux.send_literal(name, _nudge_text(kind))
                time.sleep(0.3)
                world.tmux.send_enter(name)
            _write(cfg, name, {"nudged": now, "kind": kind, "uuid": uuid, "escalated": False})
            return "nudged"
        # inside the window: only a NEW error can escalate. Transcript: another row uuid.
        # Pane fallback: our nudge row sits above the error.
        again = (
            uuid != rec.get("uuid")
            if readable
            else any(_NUDGE_HEAD in rows[i] for i in range(err_idx))
        )
        if again and rec.get("kind") == kind and not rec.get("escalated"):
            rec["escalated"] = True  # claimed BEFORE the send: it never repeats
            _write(cfg, name, rec)
            _escalate(cfg, world, name, kind)
            return "escalated"
    return ""
