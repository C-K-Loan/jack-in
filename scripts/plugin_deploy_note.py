#!/usr/bin/env python3
"""The deploy note of every plugin manifest changed since a base ref, for a PR body.

    python3 scripts/plugin_deploy_note.py github/main [--repo DIR]

Compares committed states (merge base of <base> and HEAD, against HEAD). A new plugin's
CCT_PLUGINS addition comes first; then per plugin the new requirements, secrets, units and ports.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any

_MANIFEST = re.compile(r"plugins/([^/]+)/plugin\.json")
_KINDS = ("binaries", "credentials", "units", "config", "network", "privileges")
_SHOW = ("name", "key", "address", "step")  # the field that names an entry


def _git(repo: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True, check=True
    ).stdout


def _at(repo: str, ref: str, path: str) -> dict[str, Any] | None:
    """The manifest at `ref`, or None when the file is not there."""
    if not _git(repo, "ls-tree", "--name-only", ref, "--", path).strip():
        return None
    return dict(json.loads(_git(repo, "show", f"{ref}:{path}")))


def _label(entry: Any) -> str:
    return str(next(entry[k] for k in _SHOW if k in entry))


def _new_requirements(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """One line per requirement that is new or changed (and per one that is gone)."""
    out: list[str] = []
    before, after = old.get("requires", {}), new["requires"]
    for kind in _KINDS:
        was, now = before.get(kind, []), after.get(kind, [])
        tag = " (new or changed)" if old else ""  # in a new manifest everything is new
        out += [f"{kind}: {_label(e)}{tag}" for e in now if e not in was]
        kept = {_label(e) for e in now}
        out += [f"{kind}: {_label(e)} (removed)" for e in was if _label(e) not in kept]
    for kind in ("depends_on", "conflicts"):
        out += [f"{kind}: {n}" for n in after.get(kind, []) if n not in before.get(kind, [])]
    for kind in ("python", "host"):
        if before and before.get(kind) != after.get(kind):
            out.append(f"{kind}: now {json.dumps(after.get(kind))}")
    return out


def _section(name: str, old: dict[str, Any] | None, new: dict[str, Any]) -> list[str]:
    req = new["requires"]
    lines = [f"### {name} {new['version']} ({'new manifest' if old is None else 'changed'})"]
    lines += [f"- {x}" for x in _new_requirements(old or {}, new)]
    secrets = [c["name"] for c in req.get("credentials", [])]
    units = [u["name"] for u in req.get("units", [])]
    ports = [n["address"] for n in req.get("network", []) if n["kind"] == "listen"]
    lines.append(f"- secrets: {', '.join(secrets) or 'none'}")
    lines.append(f"- units to restart after the deploy: {', '.join(units) or 'none'}")
    lines.append(f"- listening ports: {', '.join(ports) or 'none'}")
    return lines


def note(repo: str, base: str) -> str:
    """The whole note; one line when no manifest changed."""
    start = _git(repo, "merge-base", base, "HEAD").strip()
    paths = _git(repo, "diff", "--name-only", "--no-renames", start, "HEAD").splitlines()
    added: list[str] = []
    sections: list[str] = []
    for path in paths:
        m = _MANIFEST.fullmatch(path)
        if not m:
            continue
        name = m[1]
        old, new = _at(repo, start, path), _at(repo, "HEAD", path)
        if new is None:
            sections += [f"### {name} (manifest removed)", f"- drop {name} from CCT_PLUGINS"]
            continue
        # a plugin that already existed without a manifest is not a new CCT_PLUGINS entry
        init = f"plugins/{name}/__init__.py"
        if not _git(repo, "ls-tree", "--name-only", start, "--", init).strip():
            added.append(name)
        sections += _section(name, old, new)
    if not sections:
        return "Deploy note: no plugin manifest changed."
    first = (
        f"add {','.join(added)} to CCT_PLUGINS (CCT_PLUGINS=<current>,{','.join(added)})"
        if added
        else "no CCT_PLUGINS change"
    )
    return "\n".join(["## Deploy note (plugins)", f"FIRST, before the deploy: {first}.", *sections])


def main(argv: list[str]) -> int:
    """CLI: print the note for <base-ref>; rc 64 on a usage error, 1 when git fails."""
    repo = "."
    if "--repo" in argv:
        i = argv.index("--repo")
        repo, argv = argv[i + 1], argv[:i] + argv[i + 2 :]
    if len(argv) != 1 or argv[0].startswith("-"):
        print("usage: plugin_deploy_note.py <base-ref> [--repo DIR]", file=sys.stderr)
        return 64
    try:
        print(note(repo, argv[0]))
    except subprocess.CalledProcessError as e:
        print(f"plugin_deploy_note: git failed: {e.stderr.strip()}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
