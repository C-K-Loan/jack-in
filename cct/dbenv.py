"""Read-only diagnosis of inherited DB overrides in live engines."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import clip, engines, mapping, ptyhost
from .config import _load_profile

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World


def _engine_pids(cfg: Config, world: World, name: str, rec: dict[str, Any]) -> list[int]:
    if rec.get("pty"):
        pid = ptyhost.engine_pid(cfg, mapping.session_ident(rec, name))
        return [pid] if pid else []
    # Legacy panes have no holder record. Inspect only the actual engine executables,
    # rather than reporting the shell and all of its MCP/tool children as engines.
    binary = os.path.basename(engines.get(cfg, str(rec.get("engine") or "claude")).binary(cfg))
    found = []
    for pid in sorted(ptyhost._pane_pids(world, name)):  # noqa: SLF001 -- shared pane process-tree reader
        try:
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            continue
        if comm == binary:
            found.append(pid)
    return found


def diagnose(cfg: Config, world: World) -> dict[str, Any]:
    """Compare explicit ENGINE overrides with the literal host profile, never change either."""
    profile_path = cfg.process_env.get("CCT_PROFILE") or os.path.join(cfg.home, ".cct", "config")
    profile = _load_profile(profile_path)
    rows = []
    unreadable = []
    checked = 0
    for name in sorted(world.live_names()):
        rec = world.mapping(name) or {}
        pids = _engine_pids(cfg, world, name, rec)
        if not pids:
            unreadable.append(name)
        for pid in pids:
            env = clip._read_environ(pid)  # noqa: SLF001 -- shared read-only proc environ reader
            if not env:
                unreadable.append(f"{name} (pid {pid})")
                continue
            checked += 1
            differences = {
                k: {"engine": v, "profile": profile.get(k)}
                for k, v in sorted(env.items())
                if k.startswith("CCT_DB") and v != profile.get(k)
            }
            if differences:
                rows.append({"name": name, "pid": pid, "differences": differences})
    return {"profile": profile_path, "checked": checked, "sessions": rows, "unreadable": unreadable}


def render(result: dict[str, Any]) -> str:
    """Render actionable names and values, with coverage gaps stated explicitly."""
    lines = [f"DB engine env: {result['checked']} checked; profile {result['profile']}"]
    for row in result["sessions"]:
        for key, values in row["differences"].items():
            lines.append(
                f"  {row['name']} pid={row['pid']} {key}: engine={values['engine']!r} "
                f"profile={values['profile']!r}"
            )
    lines.append(f"{len(result['sessions'])} session(s) with DB overrides differing from profile")
    lines.extend(f"  env unavailable: {name}" for name in result["unreadable"])
    return "\n".join(lines)
