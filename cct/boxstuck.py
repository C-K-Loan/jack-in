"""A pane whose input box holds text cct cannot prove is its own (M21e 1): flag it, never clear it.

The residue guard refuses to type onto unprovable box text and never discards it. On an
UNATTENDED pane that text can sit for hours, and a refusal nobody sees looks like a dead agent.
Each refusal, and each monitor visit that still sees the text, is a CHECK on that pane. The pane is
FLAGGED (shown by `cct peek`) only when the text has been present across at least two checks that
SPAN `_AFTER_SECS`: a burst of refusals is not age (one dev, 2026-12-02: three sends inside
20 s after a resume flagged it and alerted about a box that was empty by the time anyone looked).
Refusals on a pane still starting or just resumed (`_SETTLE_SECS`) are not counted at all, and the
box is re-read right before any alert: an empty box drops it. A flag alerts the fleet's manager
ONCE (what it can do: wait, peek); only text still there after `_HUMAN_SECS` is posted to the
human's dash inbox, once. The flag ends the moment a later send finds the box clear or provably
ours. Best effort and stdlib only: a failure here never changes a send's outcome.
"""

from __future__ import annotations

import contextlib
import os
import time
from typing import TYPE_CHECKING, Any

from . import errlog, mapping, registry
from .procutil import read_json_dict, write_json_tmp

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = [
    "clear",
    "flag",
    "flagged_names",
    "heal",
    "held_clear",
    "held_info",
    "note_held",
    "note_refusal",
]

_AFTER_CHECKS = 2  # text seen on at least this many checks ...
_AFTER_SECS = 120.0  # ... that span at least this long
_SETTLE_SECS = 90.0  # a pane (re)started this recently is still coming up: its box is not stuck
_HUMAN_SECS = 600.0  # still there after this long: tell the human (dash inbox), once
_HELD_SECS = 900.0  # inbound refused this long (whatever the box shows now): tell the owner, once
_MANAGER_ROLES = ("manager", "master", "lead", "architect", "co-manager")


def _path(cfg: Config, name: str) -> str:
    return os.path.join(cfg.cct_dir, "box-stuck", f"{name}.json")


def _read(cfg: Config, name: str) -> dict[str, Any] | None:
    return read_json_dict(_path(cfg, name))


def _write(cfg: Config, name: str, rec: dict[str, Any]) -> None:
    write_json_tmp(_path(cfg, name), rec)


def _span(rec: dict[str, Any]) -> float:
    """Seconds between the first and the latest check that saw the text."""
    first = float(rec.get("first") or 0)
    return float(rec.get("last") or first) - first if first else 0.0


def _flagged(rec: dict[str, Any], now: float) -> bool:  # noqa: ARG001 — `now` kept for callers
    """Age, never a count alone: >= 2 checks whose first and last are `_AFTER_SECS` apart."""
    return int(rec.get("checks") or rec.get("count") or 0) >= _AFTER_CHECKS and (
        _span(rec) >= _AFTER_SECS
    )


def _settling(cfg: Config, name: str, now: float) -> bool:
    """Is `name` still starting or just resumed (mapping `started_at` within `_SETTLE_SECS`)?"""
    started = float((mapping.load_listing(cfg, name) or {}).get("started_at") or 0)
    settle = float(cfg.test_hook("CCT_TEST_BOXSTUCK_SETTLE") or _SETTLE_SECS)  # integration hook
    return bool(started) and 0 <= now - started < settle


def flagged_names(cfg: Config) -> list[str]:
    """Every pane that has a refusal record (flagged or still counting), for a periodic visit."""
    try:
        files = os.listdir(os.path.join(cfg.cct_dir, "box-stuck"))
    except OSError:
        return []
    return sorted(f[:-5] for f in files if f.endswith(".json"))


def flag(cfg: Config, name: str) -> dict[str, Any] | None:
    """The stuck record for `name` once it is flagged (count or age reached), else None."""
    rec = _read(cfg, name)
    return rec if rec and _flagged(rec, time.time()) else None


def clear(cfg: Config, name: str) -> None:
    """The box is clear or provably ours again: forget the refusals."""
    with contextlib.suppress(OSError):
        os.unlink(_path(cfg, name))


def _manager(cfg: Config, name: str) -> str:
    """The manager of `name`'s fleet (registry role), else the sentinel's alert target."""
    fleet = str((mapping.load_listing(cfg, name) or {}).get("fleet") or "")
    if fleet:
        agents, _ = registry.fleet_agents(cfg, fleet)
        for e in agents:
            who = str(e.get("name") or "")
            if who and who != name and str(e.get("role") or "") in _MANAGER_ROLES:
                return who
    return str(cfg.alert_target)


def _still_stuck(cfg: Config, world: World | None, name: str) -> bool:
    """Re-read the box right before alerting; False (and the flag cleared) when it is empty now."""
    if world is None:
        return True
    from . import engines

    try:
        engine = str((mapping.load_listing(cfg, name) or {}).get("engine") or "claude")
        text = engines.input_line_text(engine, world.tmux.capture_pane(name, scrollback=50))
    except Exception:  # noqa: BLE001 — unreadable pane: keep the alert, it is the safer error
        return True
    if text:
        return True
    clear(cfg, name)
    return False


def _alert(cfg: Config, world: World, name: str, rec: dict[str, Any]) -> None:
    if not _still_stuck(cfg, world, name):
        return
    _tell_owner(
        cfg,
        world,
        name,
        f"[cct auto-alert] Messages to '{name}' are parked in its outbox: its input box has "
        f"held text for {int(_span(rec))}s that cct cannot prove is its own, so cct will not "
        f"type over it. Nothing is lost and nothing needs doing yet: they deliver by "
        f"themselves when the box clears. You can wait, or look with `cct peek {name} --full`. If "
        f"it is still there after {int(_HUMAN_SECS // 60)} min the human is told on the dash.",
    )


def _tell_owner(cfg: Config, world: World, name: str, text: str) -> None:
    """Deliver `text` to the manager of `name` (a dormant one falls back to the alert target)."""
    from . import alerts

    dest = _manager(cfg, name)
    route = alerts._route(cfg, world, dest)  # noqa: SLF001 — one route table
    if route == "park" and cfg.alert_target and dest != cfg.alert_target:
        # A DORMANT manager only PARKS the alert: nobody sees it (one manager's box sat
        # stuck for 50 min and the alert went to the sleeping manager above it). Tell the
        # fleet's alert target instead.
        dest = str(cfg.alert_target)
        route = alerts._route(cfg, world, dest)  # noqa: SLF001
    if dest != name and route in ("live", "park", "relay"):  # W7: never alert the stuck box itself
        alerts._deliver(cfg, world, dest, route, text)  # noqa: SLF001


def _tell_human(cfg: Config, world: World | None, name: str, rec: dict[str, Any]) -> None:
    """Text still in the box after `_HUMAN_SECS`: one item for the human's dash inbox."""
    if rec.get("human") or _span(rec) < _HUMAN_SECS or not _still_stuck(cfg, world, name):
        return
    from . import items

    rec["human"] = True  # claimed BEFORE the post, like `alerted`
    _write(cfg, name, rec)
    items.post(
        cfg,
        world,  # type: ignore[arg-type]  # a None world only comes from unit tests
        "fyi",
        f"'{name}' has had unsent text in its input box for {int(_span(rec) // 60)} min and cct "
        f"will not type over it; its messages are parked and deliver when it clears. Look with "
        f"`cct peek {name} --full`, then clear the line or submit it.",
        sender="cct auto-alert",
        clip=True,
    )


def _check(cfg: Config, world: World | None, name: str, rec: dict[str, Any], now: float) -> None:
    """One more check saw the text: record it, then alert the manager once and the human once."""
    rec["checks"] = int(rec.get("checks") or 0) + 1
    rec["last"] = now
    if _flagged(rec, now) and not rec.get("alerted"):
        rec["alerted"] = True  # claimed BEFORE the send: an alert never repeats
        _write(cfg, name, rec)
        _alert(cfg, world, name, rec)  # type: ignore[arg-type]
    else:
        _write(cfg, name, rec)
    if _flagged(rec, now):
        _tell_human(cfg, world, name, _read(cfg, name) or rec)


def note_refusal(cfg: Config, world: World, name: str) -> None:
    """Count one refusal as a check (never on a settling pane); alert only on age."""
    with errlog.swallow(
        cfg, "boxstuck", "counting a refusal or raising the stuck-box alert failed"
    ):
        now = time.time()
        if _settling(cfg, name, now):
            return
        rec = _read(cfg, name) or {"first": now, "count": 0, "alerted": False}
        rec["count"] = int(rec.get("count") or 0) + 1
        _check(cfg, world, name, rec, now)


def _held_path(cfg: Config, name: str) -> str:
    return os.path.join(cfg.cct_dir, "box-held", f"{name}.json")


def held_clear(cfg: Config, name: str) -> None:
    """A send got through: the held-inbound incident for `name` is over."""
    with contextlib.suppress(OSError):
        os.unlink(_held_path(cfg, name))


def held_info(cfg: Config, name: str) -> dict[str, Any] | None:
    """The open held-inbound incident for `name` ({first, count, by}), or None (read-only)."""
    return read_json_dict(_held_path(cfg, name)) or None


def note_held(cfg: Config, world: World, name: str, by: str = "") -> None:
    """Inbound to `name` was refused again: after `_HELD_SECS` of it, tell the owner once.

    Unlike the stuck-box flag this does NOT look at the box: a stale stash over an EMPTY input
    line held cct-master's inbound for 10 h and nobody was told (the stuck-box re-read saw an
    empty line and cleared its own flag). The incident ends at the first delivery.
    """
    with errlog.swallow(cfg, "boxstuck", "counting a held inbound or raising its alert failed"):
        now = time.time()
        rec = read_json_dict(_held_path(cfg, name)) or {"first": now, "alerted": False}
        rec["count"] = int(rec.get("count") or 0) + 1  # refusals so far: sends waiting
        rec["by"] = by  # "form-open:multi-tab", "draft recovery pending"...: why they wait
        held = now - float(rec.get("first") or now)
        if held >= _HELD_SECS and not rec.get("alerted"):
            rec["alerted"] = True  # claimed BEFORE the send: an incident alerts once
            write_json_tmp(_held_path(cfg, name), rec)
            _tell_owner(
                cfg,
                world,
                name,
                f"[cct auto-alert] Inbound to '{name}' has been refused for {int(held // 60)} min "
                f"(a pending input draft / stash blocks delivery). Senders' messages wait in the "
                f"outbox and deliver once it clears. Look with `cct peek {name} --full` and "
                f"`cct draft {name}`.",
            )
        else:
            write_json_tmp(_held_path(cfg, name), rec)


def heal(cfg: Config, world: World, name: str, engine_name: str) -> None:
    """The monitor's visit (Fable 4 #8).

    Forget a flag whose box is empty again; a visit that still sees the text is a CHECK, which
    is how a pane with no further refusals ever reaches the age that flags it.
    """
    rec = _read(cfg, name)
    if rec is None:
        return
    # silence is right: a pane that cannot be read leaves the stuck flag as it is
    with contextlib.suppress(Exception):
        from . import engines

        if not engines.input_line_text(engine_name, world.tmux.capture_pane(name, scrollback=50)):
            clear(cfg, name)
            return
        _check(cfg, world, name, rec, time.time())
