# VENDORED verbatim from an outside reader's tmux_sessions.py
# (read_fleets), 2026-07-11 — the acme reader CMP-04 gates on: registries written
# by the NEW cct must parse through THIS code unchanged. Only edits: `_AGENT_ROOT`
# and the live-session set are parameterized so the fixture runs against a test
# tmpdir instead of the real ~/Agent + real tmux (X-07 discipline).
import json
from pathlib import Path


def read_fleets(agent_root: Path, live: set) -> list:
    """Aggregate every per-repo agents.json into fleets for the dashboard.

    Walks <root>/*/agents.json, groups agents by their `fleet` tag (an
    agent may be cross-repo), marks each live/dormant against running tmux sessions,
    and dedups by session_id. Returns:
      [{fleet, agents:[{name, role, engine, model, fleet, project, cwd,
                        working_on, updated_at, live}], live_count, total}]
    sorted by fleet name.
    """
    fleets = {}
    seen = set()
    for reg in sorted(agent_root.glob("*/agents.json")):
        try:
            data = json.loads(reg.read_text())
        except Exception:
            continue
        repo = data.get("project") or reg.parent.name
        for key, e in (data.get("agents") or {}).items():
            name = e.get("name") or ""
            dedup = e.get("session_id") or name
            if not name or dedup in seen:
                continue
            seen.add(dedup)
            fleet = e.get("fleet") or repo
            fleets.setdefault(fleet, {"fleet": fleet, "agents": []})
            fleets[fleet]["agents"].append(
                {
                    "name": name,
                    "role": e.get("role") or "",
                    "engine": e.get("engine") or "claude",
                    "model": e.get("model") or "",
                    "fleet": fleet,
                    "project": repo,
                    "cwd": e.get("cwd") or "",
                    "working_on": e.get("working_on") or "",
                    "updated_at": e.get("updated_at") or "",
                    "live": name in live,
                }
            )
    out = []
    for f in fleets.values():
        f["agents"].sort(key=lambda a: (not a["live"], a["name"]))
        f["live_count"] = sum(1 for a in f["agents"] if a["live"])
        f["total"] = len(f["agents"])
        out.append(f)
    out.sort(key=lambda f: f["fleet"])
    return out


if __name__ == "__main__":
    import sys

    root = Path(sys.argv[1])
    live = set(sys.argv[2].split(",")) if len(sys.argv) > 2 else set()
    json.dump(read_fleets(root, live), sys.stdout, indent=2)
    print()
