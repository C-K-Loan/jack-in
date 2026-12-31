"""Shadow mode for the pane state graph (#77 slice 1): measure, change nothing user-visible.

With ``CCT_STATE_SHADOW=1`` the monitor sweep steps `state.step` for every live session next to
`monitor.classify` and compares the two. Disagreements and UNKNOWNs are written to
``<cct_dir>/shadow/disagreements.jsonl`` (rotated), the pane tail that caused each distinct one to
``<cct_dir>/corpus/<engine>/<hash>.txt`` (the prompt catalog's raw material), and per-engine tick
counts to ``<cct_dir>/shadow/stats.json`` so a disagreement RATE can be computed. Nothing is
printed, nothing goes to the bus, and any exception inside is swallowed and counted: a measuring
instrument must never break the thing it measures. docs/STATE-GRAPH.md has the design.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from . import engines, errlog, mapping, privacy, privdirs, probes, state
from .jsonio import append_jsonl, locked, read_json, write_json_atomic

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = ["Sweep", "agrees", "begin", "enabled", "finish", "observe"]

LOG_MAX_BYTES = 1 << 20  # disagreements.jsonl rotates past this, all kept (errlog.rotate)
CORPUS_MAX_PER_ENGINE = 200
CORPUS_LINES = 40

# what each new state agrees with, in the OLD classifier's words (docs/STATE-GRAPH.md)
_AGREES = {
    state.SPAWN: ("booting",),
    state.BOOTING: ("booting",),
    state.READY: ("idle", "idle_bg"),
    state.DRAFTING: ("input_busy",),
    state.THINKING: ("cooking",),
    state.TOOLING: ("cooking",),
    state.SETTLING: ("cooking",),
    state.DIALOG: ("blocked",),
    state.NEEDS_LOGIN: ("needs_login",),
    state.CAPPED: ("usage_capped", "rate_limited"),
    state.DEAD: ("dead-pane",),
    state.EXITED: ("dead-pane", "dormant"),
}
_OVERLAYS = ("wedged", "dormant")  # old words that are not pane states: never compared


def enabled(cfg: Config) -> bool:
    """True when the operator turned the shadow on (default OFF: it walks /proc per pane)."""
    return cfg.state_shadow


def agrees(new: str, old: str) -> bool:
    """Does the graph's state mean what the glyph classifier's word means?"""
    return old in _AGREES.get(new, ())


@dataclass
class Sweep:
    """One monitor sweep's shared shadow context: ONE /proc read for every pane."""

    cfg: Config
    snap: probes.Snapshot | None = None
    errors: int = 0
    counts: dict[str, dict[str, int]] = field(default_factory=dict)

    def snapshot(self) -> probes.Snapshot:
        """The sweep's single process-table read, taken on first use."""
        if self.snap is None:
            self.snap = probes.snapshot()
        return self.snap

    def count(self, eng: str, key: str) -> None:
        """Bump a per-engine counter."""
        row = self.counts.setdefault(eng, {})
        row[key] = row.get(key, 0) + 1


def begin(cfg: Config) -> Sweep | None:
    """A sweep context, or None when the shadow is off (callers just skip)."""
    return Sweep(cfg) if enabled(cfg) else None


def _dir(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "shadow")


def _load(cfg: Config, name: str) -> dict[str, Any]:
    rec = read_json(os.path.join(_dir(cfg), f"{name}.json"))
    return rec if isinstance(rec, dict) else {}


def _machine(rec: dict[str, Any]) -> state.Machine:
    m = rec.get("machine")
    if not isinstance(m, dict):
        return state.Machine()
    try:
        return state.Machine(
            state=str(m["state"]),
            since=float(m["since"]),
            busy_streak=int(m["busy_streak"]),
            idle_streak=int(m["idle_streak"]),
        )
    except (KeyError, TypeError, ValueError):
        return state.Machine()  # a corrupt record restarts the machine, it never raises


def _read_probes(
    sweep: Sweep, world: World, name: str, eng: str, rec: dict[str, Any], now: float
) -> tuple[state.Obs, list[int], str]:
    pane = world.tmux.capture_pane(name)
    rows = [ln for ln in pane.splitlines() if ln.strip()]
    tail = engines.tail_kind(eng, "\n".join(rows[-6:]))
    if tail in ("none", "prompt") and engines.form_open(eng, pane):
        tail = "dialog"  # a tall question: its cursor row is above the six rows (sweep B2)
    snap = sweep.snapshot()
    pid_s = world.tmux.display(name, "#{pane_pid}")
    pids = probes.tree(snap, int(pid_s)) if pid_s.isdigit() else None
    known = bool(snap.procs)  # an empty snapshot means /proc is unreadable: UNKNOWN, not "gone"
    base = rec.get("baseline")
    # first sight: whatever already runs under the pane IS the baseline (MCP servers, LSPs)
    baseline = set(base) if isinstance(base, list) else set((pids or [])[1:])
    prev_cpu = {int(k): int(v) for k, v in (rec.get("cpu") or {}).items()}
    net = probes.net_open(snap, pids) if pids else (False if known else None)
    work = probes.work_of(snap, pids or [], baseline, prev_cpu)
    act = world.tmux.window_activity(name)
    draft = None
    if tail == "prompt":
        from .messaging import _input_empty

        empty = _input_empty(world.tmux, name, eng)
        draft = None if empty is None else not empty
    obs = state.Obs(
        pane_dead=world.tmux.pane_dead(name),
        engine_alive=(pids is not None) if known else None,
        net=net,
        work=work if pids else (False if known else None),
        out_quiet=None if act is None else max(0.0, now - act),
        tail=tail,
        draft=draft,
    )
    return obs, pids or [], pane


def _norm_tail(pane: str) -> str:
    rows = [ln for ln in pane.splitlines() if ln.strip()][-CORPUS_LINES:]
    return re.sub(r"\d+", "#", re.sub(r"\s+", " ", "\n".join(rows).lower()))


def _corpus(cfg: Config, eng: str, pane: str, why: dict[str, Any], *, name: str) -> None:
    """Keep ONE example per distinct normalised tail, capped per engine (the catalog's raw data).

    Never a private agent's screen: this is the one writer of `corpus/`, so the check is here. A
    name without a mapping (renamed or archived since its pane was read) may be one: not kept.
    """
    m = mapping.load_listing(cfg, name)
    if not m or privacy.is_private(cfg, name):
        return
    d = os.path.join(cfg.cct_dir, "corpus", eng)
    key = hashlib.sha256(_norm_tail(pane).encode()).hexdigest()[:16]
    path = os.path.join(d, key + ".txt")
    if os.path.exists(path):
        return
    privdirs.makedirs(d)
    if len(os.listdir(d)) >= CORPUS_MAX_PER_ENGINE:
        return
    rows = [ln for ln in pane.splitlines() if ln.strip()][-CORPUS_LINES:]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(why, sort_keys=True) + "\n" + "\n".join(rows) + "\n")


def _log(cfg: Config, row: dict[str, Any]) -> None:
    path = os.path.join(_dir(cfg), "disagreements.jsonl")
    privdirs.makedirs(_dir(cfg))
    with contextlib.suppress(OSError):
        if os.path.getsize(path) > LOG_MAX_BYTES:
            errlog.rotate(path)
    append_jsonl(path, row)


def _observe(sweep: Sweep, world: World, name: str, eng: str, old: str, now: float) -> None:
    cfg = sweep.cfg
    rec = _load(cfg, name)
    obs, pids, pane = _read_probes(sweep, world, name, eng, rec, now)
    machine = state.step(_machine(rec), obs, now)
    kids = pids[1:]
    snap = sweep.snapshot()
    keep = {
        "machine": asdict(machine),
        "cpu": {str(p): snap.procs.get(p, (0, 0))[1] for p in kids},
        # the baseline is re-taken at every READY (and on first sight): MCP servers, LSPs, `cct mcp`
        "baseline": kids
        if machine.state == state.READY or "baseline" not in rec
        else rec["baseline"],
    }
    privdirs.makedirs(_dir(cfg))
    write_json_atomic(os.path.join(_dir(cfg), f"{name}.json"), keep)
    sweep.count(eng, "ticks")
    if machine.state == state.UNKNOWN:
        sweep.count(eng, "unknown")
    elif old in _OVERLAYS:
        sweep.count(eng, "skipped")
    elif agrees(machine.state, old):
        sweep.count(eng, "agree")
    else:
        sweep.count(eng, "disagree")
    if machine.state == state.UNKNOWN or not (old in _OVERLAYS or agrees(machine.state, old)):
        why = {"old": old, "new": machine.state, "obs": asdict(obs), "since": machine.since}
        _log(cfg, {"ts": int(now), "name": name, "engine": eng, **why})
        _corpus(cfg, eng, pane, {"engine": eng, **why}, name=name)


def observe(sweep: Sweep | None, world: World, name: str, eng: str, old: str, now: float) -> None:
    """Step one session's machine and record any disagreement. Never raises, never prints."""
    if sweep is None:
        return
    try:
        _observe(sweep, world, name, eng, old, now)
    except Exception:  # noqa: BLE001 — an instrument must never break the thing it measures
        sweep.errors += 1


def finish(sweep: Sweep | None) -> None:
    """Fold this sweep's counters into ``stats.json`` (read-modify-write under a lock)."""
    if sweep is None or not (sweep.counts or sweep.errors):
        return
    path = os.path.join(_dir(sweep.cfg), "stats.json")
    try:
        privdirs.makedirs(_dir(sweep.cfg))
        with locked(path):
            stats = read_json(path)
            stats = stats if isinstance(stats, dict) else {}
            stats.setdefault("engines", {})
            for eng, row in sweep.counts.items():
                tot = stats["engines"].setdefault(eng, {})
                for key, n in row.items():
                    tot[key] = tot.get(key, 0) + n
            stats["errors"] = stats.get("errors", 0) + sweep.errors
            stats["updated"] = int(time.time())
            write_json_atomic(path, stats)
    except OSError:
        pass  # same rule: never break the sweep
