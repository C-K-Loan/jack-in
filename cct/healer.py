"""`cct monitor --heal-dry`: what a healer WOULD fix in the live fleet, logged, never done.

We want a healer that runs every couple of minutes. Before any of it is allowed to type into a
pane, this reads every live session once per run and logs, one line per finding, what it would do
and why. It sends no key, writes no mapping and kills nothing (its own files under the monitor
dir are the only writes: a streak counter per session and the log). A day of these logs is the
evidence that decides which rules go live.

Findings (`kind`):

  resume-picker    a dormant revive sits on the resume picker (the monitor's auto-resume answers it)
  stuck-dialog     an unknown dialog on screen for >= STUCK_PASSES runs (never auto-answered)
  false-rate-limit the pane says rate-limited but the transcript's last turn is not an API error
                   (scrollback quoting a marker); the monitor's nudge rule would type 'continue'
  wedged           idle with an open modal and stale pending inbound (wedge.detect); the documented
                   recovery is `cct draft <n> --recover` THEN `cct restart <n>`
  leftover-rename  a `/rename ...` line left in the input box of an idle pane (a retitle that
                   never submitted): it would clear the line

A session a human is attached to is only reported as skipped, never as a finding to act on.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import sys
import time
from typing import TYPE_CHECKING, TextIO

from . import apierr, autoresume, engines, monitor, privdirs, wedge

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = ["Finding", "findings", "run", "sweep"]

STUCK_PASSES = 3  # consecutive runs with the same unknown dialog before it is called stuck
LOG = "heal-dry.log"


@dataclasses.dataclass(frozen=True)
class Finding:
    """One thing the healer would fix."""

    name: str
    kind: str
    detail: str
    fix: str


def _streak_path(cfg: Config, name: str) -> str:
    return os.path.join(cfg.mon_dir, "heal", f"{name}.json")


def _streak(cfg: Config, name: str, key: str) -> int:
    """Bump (key matches the last run) or reset (it does not) this session's dialog streak."""
    path = _streak_path(cfg, name)
    prev: dict[str, object] = {}
    with contextlib.suppress(OSError, ValueError):
        with open(path, encoding="utf-8") as fh:
            got = json.load(fh)
        prev = got if isinstance(got, dict) else {}
    seen = prev.get("n") if prev.get("key") == key else 0
    n = (seen if isinstance(seen, int) else 0) + 1 if key else 0  # a junk count starts over
    with contextlib.suppress(OSError):
        privdirs.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"key": key, "n": n}, fh)
    return n


def _dialog(cfg: Config, name: str, state: str, pane: str) -> tuple[list[Finding], bool]:
    """The picker / stuck-dialog findings, and whether an unknown dialog is on screen."""
    if state in ("blocked", "wedged") and autoresume.is_resume_picker(pane):
        fix = f"answer it with {cfg.auto_resume.upper()} context (autoresume)"
        return [Finding(name, "resume-picker", "the resume picker is on screen", fix)], False
    if state != "blocked":
        return [], False
    dialog = engines.matched_marker(pane, "blocked") or "dialog"
    n = _streak(cfg, name, dialog)
    if n < STUCK_PASSES:
        return [], True
    fix = "tell its manager (unknown dialogs are never answered for the agent)"
    return [Finding(name, "stuck-dialog", f"'{dialog}' on screen for {n} runs", fix)], True


def _false_rate(cfg: Config, name: str, state: str, pane: str) -> list[Finding]:
    if state != "rate_limited":
        return []
    known, kind, _uuid = apierr.from_transcript(cfg, name)
    if not known or kind:
        return []  # a real API error ended the turn: that is the monitor's own path
    marker = engines.matched_marker(pane, "rate_limited")
    return [
        Finding(
            name,
            "false-rate-limit",
            f"'{marker}' on screen but the last turn is not an API error",
            "type the 'rate limit cleared, continue' nudge (monitor's rule, 2 passes)",
        )
    ]


def _rename(name: str, state: str, eng: str, pane: str) -> list[Finding]:
    if state not in ("idle", "idle_bg"):
        return []
    line = engines.input_line_text(eng, pane) or ""
    if not line.startswith("/rename"):
        return []
    fix = "clear the input line (C-u); nothing else is typed"
    return [
        Finding(name, "leftover-rename", f"input box holds a /rename line ({len(line)} chars)", fix)
    ]


def findings(cfg: Config, world: World, name: str, now: float) -> list[Finding]:
    """What would be fixed for one live session. Read-only (the pane is only captured)."""
    if monitor.is_grid(name):
        return []
    state, pane = monitor.classify_with_pane(cfg, world, name)
    if state in ("dormant", "booting"):
        _streak(cfg, name, "")
        return []
    if world.tmux.has_human_client(name):
        return []
    if pane is None:  # a dead pane was not read by the classify
        pane = world.tmux.capture_pane(name)
    out, unknown_dialog = _dialog(cfg, name, state, pane)
    if not unknown_dialog:
        _streak(cfg, name, "")
    out += _false_rate(cfg, name, state, pane)
    warn = wedge.detect(cfg, world, name, pane=pane, state=state, now=now)
    if warn:
        hint = wedge.recovery_hint(name)
        out.append(Finding(name, "wedged", str(warn.get("warning", "wedged")), hint))
    return out + _rename(name, state, monitor.engine_of(cfg, name), pane)


def _safe(cfg: Config, world: World, name: str, now: float) -> list[Finding]:
    try:
        return findings(cfg, world, name, now)
    except Exception as e:  # noqa: BLE001 — one odd pane never stops the run
        print(f"cct heal-dry: {name}: skipped ({type(e).__name__}: {e})", file=sys.stderr)
        return []


def sweep(cfg: Config, world: World, out: TextIO, now: float | None = None) -> list[Finding]:
    """One run over every live session: print the findings and append them to the log."""
    now = time.time() if now is None else now
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    found: list[Finding] = []
    for name in world.tmux.list_session_names():
        found.extend(_safe(cfg, world, name, now))
    lines = [f"{stamp} WOULD {f.kind} {f.name} | {f.detail} | {f.fix}" for f in found]
    if not lines:
        lines = [f"{stamp} nothing to fix"]
    for ln in lines:
        print(ln, file=out)
    with contextlib.suppress(OSError):
        privdirs.makedirs(cfg.mon_dir)
        with open(os.path.join(cfg.mon_dir, LOG), "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return found


def run(cfg: Config, world: World, out: TextIO | None = None) -> int:
    """`cct monitor --heal-dry`: one dry run; 0 always (a finding is not a failure)."""
    sweep(cfg, world, out or sys.stdout)
    return 0
