#!/usr/bin/env python3
"""Replay stored defects against a property test: does the property KILL each old bug?

usage: prop_replay.py <replay-worktree> <test file> <cct/file.py> [--profile gate|deep]

For every arm in <replay-worktree>/test/mutations that patches <cct/file.py>: apply it (each `old`
must match exactly once), run <test file> there in a subprocess, restore the file. A non-zero pytest
exit means the property KILLS that defect. Run it in a THROWAWAY worktree, never in a checkout you
are working in: it rewrites the source file (and restores it in a finally block).
ARMS=<regex> narrows the arms by id. The property file must be able to import `hypothesis`.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time


def _read(path: str) -> str:
    with open(path) as fh:
        return fh.read()


def _write(path: str, text: str) -> None:
    with open(path, "w") as fh:
        fh.write(text)


def _arms(wt: str, target: str) -> list[dict]:
    arms = [json.loads(_read(f)) for f in glob.glob(os.path.join(wt, "test/mutations/*.json"))]
    pick = re.compile(os.environ.get("ARMS", "."))
    return sorted(
        (a for a in arms if a["file"] == target and pick.search(a["id"])), key=lambda a: a["id"]
    )


def _patched(src: str, arm: dict) -> str | None:
    """The source with every hunk applied, or None when a hunk no longer matches exactly once."""
    for h in arm.get("hunks") or [{"old": arm["old"], "new": arm["new"]}]:
        if src.count(h["old"]) != 1:
            return None
        src = src.replace(h["old"], h["new"])
    return src


def child_env(profile: str) -> dict[str, str]:
    """The replay child's environment: ours plus the profile, WITHOUT the coverage hooks.

    The child runs a temp copy of the tree; under `make cov` an inherited COVERAGE_PROCESS_START /
    COV_CORE_* made it write subprocess coverage for files under /tmp, and `coverage report` then
    failed with "No source for code" (main red after #968, 2026-12-09).
    """
    drop = ("COVERAGE_PROCESS_START", "COVERAGE_FILE", "COVERAGE_RCFILE")
    keep = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith("COV_CORE_")}
    return {**keep, "CCT_PROP_PROFILE": profile}


def main(argv: list[str]) -> int:
    """Print KILLED / survive / STALE per arm and the kill count; return 0."""
    profile = argv[argv.index("--profile") + 1] if "--profile" in argv else "gate"
    wt, test, target = argv[0], argv[1], argv[2]
    path = os.path.join(wt, target)
    orig = _read(path)
    killed, arms = [], _arms(wt, target)
    try:
        for a in arms:
            src = _patched(orig, a)
            if src is None:
                print(f"STALE   {a['id']}")
                continue
            _write(path, src)
            shutil.rmtree(os.path.join(wt, "cct/__pycache__"), ignore_errors=True)
            t0 = time.time()
            env = child_env(profile)
            try:
                r = subprocess.run(
                    [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", test],
                    cwd=wt, capture_output=True, text=True, env=env, timeout=600, check=False,
                )  # fmt: skip
                rc, out = r.returncode, r.stdout
            except subprocess.TimeoutExpired:
                rc, out = 99, "TIMEOUT"
            why = next((x for x in out.splitlines() if x.startswith(("FAILED", "ERROR"))), "")[:150]
            print(f"{'KILLED ' if rc else 'survive'} {a['id']:60s} {time.time() - t0:5.1f}s {why}")
            if rc:
                killed.append(a["id"])
    finally:
        _write(path, orig)
        shutil.rmtree(os.path.join(wt, "cct/__pycache__"), ignore_errors=True)
    print(f"== {test} vs {target}: killed {len(killed)} of {len(arms)} stored defects ({profile})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
