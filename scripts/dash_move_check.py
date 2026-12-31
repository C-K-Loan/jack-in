#!/usr/bin/env python3
"""Prove a dash refactor slice moved code without changing it (dash refactor plan, slice S0).

Reads dash/app.py at a base ref and the head working tree (dash/app.py + dash/srv/*.py). Every
top-level def, class or simple assignment the base app.py defined and the head app.py no longer
defines must exist in dash/srv with an identical `ast.dump` (so comments and layout may change,
code may not). A name that vanished from both is LOST; one that moved but differs is CHANGED.
The output goes into the PR body of every slice. Exit 0 = every moved name is AST-equal.

    python3 scripts/dash_move_check.py [--base origin/main]
"""

from __future__ import annotations

import argparse
import ast
import subprocess
import sys
from pathlib import Path

__all__ = ["compare", "defs", "main"]

APP = "dash/app.py"
SRV = "dash/srv"


def _names(node: ast.stmt) -> list[str]:
    """The names a top-level statement defines: def/class, `A = ...`, `A: T = ...`."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.Assign):
        return [t.id for t in node.targets if isinstance(t, ast.Name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    return []


def defs(src: str) -> dict[str, list[str]]:
    """Map each top-level name in `src` to the ast.dump of every statement that defines it."""
    out: dict[str, list[str]] = {}
    for node in ast.parse(src).body:
        for name in _names(node):
            out.setdefault(name, []).append(ast.dump(node))
    return out


def compare(
    base_app: str, head_app: str, head_srv: dict[str, str]
) -> tuple[list[str], list[str], list[str]]:
    """Return (moved, changed, lost) names: base app.py names missing from head app.py."""
    base, head = defs(base_app), defs(head_app)
    srv: dict[str, list[str]] = {}
    for src in head_srv.values():
        for name, dumps in defs(src).items():
            srv.setdefault(name, []).extend(dumps)
    moved: list[str] = []
    changed: list[str] = []
    lost: list[str] = []
    for name, dumps in base.items():
        if name in head:
            continue
        if name not in srv:
            lost.append(name)
        elif sorted(srv[name]) == sorted(dumps):
            moved.append(name)
        else:
            changed.append(name)
    return moved, changed, lost


def main(argv: list[str] | None = None) -> int:
    """Print the move report for `--base` (default origin/main) against the working tree."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--base", default="origin/main", help="git ref holding the pre-move dash/app.py"
    )
    args = ap.parse_args(argv)
    base_app = subprocess.run(
        ["git", "show", f"{args.base}:{APP}"], capture_output=True, text=True, check=True
    ).stdout
    head_srv = {str(p): p.read_text(encoding="utf-8") for p in sorted(Path(SRV).glob("*.py"))}
    moved, changed, lost = compare(base_app, Path(APP).read_text(encoding="utf-8"), head_srv)
    print(f"dash_move_check: base {args.base}, {len(head_srv)} srv modules")
    print(f"moved, AST-equal: {len(moved)}" + "".join(f"\n  {n}" for n in moved))
    for label, names in (("CHANGED", changed), ("LOST", lost)):
        for n in names:
            print(f"{label}: {n}")
    ok = not changed and not lost
    print("dash_move_check: " + ("OK" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
