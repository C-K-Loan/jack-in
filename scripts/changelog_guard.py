#!/usr/bin/env python3
"""The changelog guard (`make prepush`, `make changelog-check`): a PR does not edit CHANGELOG.md.

Fails when
  * a commit between the merge-base with the base ref and HEAD edits CHANGELOG.md and does not carry
    the trailer `Changelog-Assemble: yes` (what `changelog_assemble.py --commit` writes), or
  * a fragment in changelog.d/ is invalid (unknown section tag, empty, wrong shape).

    changelog_guard.py [--base origin/main]      # exit 0 ok, 1 refused, 2 no merge-base
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import changelog_assemble as ca

ROOT = ca.ROOT
REFUSAL = (
    "changelog: CHANGELOG.md edited directly: add changelog.d/<slug>.md instead "
    "(move your bullet into a fragment on your next rebase; see changelog.d/README.md)"
)


def main(argv: list[str] | None = None, root: pathlib.Path = ROOT) -> int:
    """CLI entry (see the module docstring)."""
    ap = argparse.ArgumentParser(description="refuse direct CHANGELOG.md edits; validate fragments")
    ap.add_argument(
        "--base",
        default=os.environ.get("PREPUSH_BASE", "origin/main"),
        help="the base ref (default origin/main)",
    )
    args = ap.parse_args(argv)
    problems = ca.validate(root)
    for p in problems:
        print(f"changelog: {p}")
    mb = ca.git_run(root, "merge-base", args.base, "HEAD")
    if mb.returncode:
        print(f"changelog: no merge-base with {args.base} (git fetch origin?)")
        return 2
    base = mb.stdout.strip()
    touched = ca.git_run(
        root, "log", "--format=%H", f"{base}..HEAD", "--", "CHANGELOG.md"
    ).stdout.split()
    direct = [
        c
        for c in touched
        if ca.MARKER not in ca.git_run(root, "log", "-1", "--format=%B", c).stdout
    ]
    if direct:
        print(REFUSAL)
    return 1 if problems or direct else 0


if __name__ == "__main__":
    sys.exit(main())
