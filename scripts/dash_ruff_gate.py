#!/usr/bin/env python3
"""Dash bug-class ruff gate: fail only on findings that are not in the baseline.

`dash/` (41k lines) sits outside the strict `ruff select=ALL` scope of `make lint`, and a
style sweep of it is not wanted. This runs a small BUG-class rule set on it instead and
compares the per-file, per-rule finding COUNTS with `scripts/dash_ruff_baseline.json`:

  * a (file, rule) pair above its baseline count, or a pair not in the baseline  -> FAIL
  * counts at or below the baseline                                              -> pass
    (a lower count prints a hint to ratchet the baseline down with --update)

Counts, not line numbers, so an edit that only shifts lines never trips the gate. Fixing a
finding and adding a new one of the same rule in the same file nets to zero by design; the
gate is a ratchet, not a line-level diff.

    python3 scripts/dash_ruff_gate.py            # check (make dash-ruff, make check, prepush)
    python3 scripts/dash_ruff_gate.py --update   # rewrite the baseline from the current tree
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

__all__ = ["RULES", "check", "main", "scan"]

REPO = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "dash_ruff_baseline.json"
# Bug classes only: pyflakes (unused/undefined/redefined names), bugbear (B023 closure over a
# loop variable, B006 mutable default, ...), syntax errors, pylint errors, subprocess without
# check=, loop-variable overwrite, preexec_fn. No style, no complexity, no typing.
RULES = "F,B,E9,PLE,PLW1509,PLW1510,PLW2901"


def scan(root: Path, target: str = "dash") -> list[dict]:
    """Ruff's bug-class findings (JSON dicts) for `root/target` and every plugin's dash.py."""
    cmd = [
        sys.executable,
        "-m",
        "ruff",
        "check",
        "--isolated",
        "--no-cache",
        "--target-version",
        "py310",
        "--select",
        RULES,
        "--output-format",
        "json",
        target,
        # a plugin's dash side runs inside the dash: dash rules (pyproject excludes it from core's)
        *sorted(str(p.relative_to(root)) for p in root.glob("plugins/*/dash.py")),
    ]
    r = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=False)
    if r.returncode not in (0, 1):  # 1 = findings; anything else = ruff itself broke
        raise RuntimeError(f"ruff failed (rc {r.returncode}): {r.stderr.strip()}")
    return json.loads(r.stdout)


def _counts(findings: list[dict], root: Path) -> dict[str, dict[str, int]]:
    out: dict[str, Counter] = {}
    for f in findings:
        rel = str(Path(f["filename"]).resolve().relative_to(root.resolve()))
        out.setdefault(rel, Counter())[f["code"] or "E999"] += 1
    return {k: dict(sorted(v.items())) for k, v in sorted(out.items())}


def check(root: Path, baseline: dict[str, dict[str, int]]) -> tuple[list[str], list[str]]:
    """Return (new findings as report lines, (file, rule) pairs now below the baseline)."""
    findings = scan(root)
    now = _counts(findings, root)
    bad = {
        (path, code)
        for path, codes in now.items()
        for code, n in codes.items()
        if n > baseline.get(path, {}).get(code, 0)
    }
    new = [
        f"{path}:{f['location']['row']}: {f['code'] or 'E999'} {f['message']}"
        for f in findings
        for path in [str(Path(f["filename"]).resolve().relative_to(root.resolve()))]
        if (path, f["code"] or "E999") in bad
    ]
    better = [
        f"{path} {code} {n}->{now.get(path, {}).get(code, 0)}"
        for path, codes in baseline.items()
        for code, n in codes.items()
        if now.get(path, {}).get(code, 0) < n
    ]
    return new, better


def main(argv: list[str] | None = None, root: Path = REPO, baseline: Path = BASELINE) -> int:
    """CLI entry. Exit 0 = no new findings (or baseline rewritten), 1 = new findings."""
    args = sys.argv[1:] if argv is None else argv
    if "--update" in args:
        data = _counts(scan(root), root)
        baseline.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
        print(
            f"dash-ruff: baseline rewritten, {sum(sum(c.values()) for c in data.values())} findings"
        )
        return 0
    new, better = check(root, json.loads(baseline.read_text()))
    for line in new:
        print(line)
    if better:
        print(
            f"dash-ruff: {len(better)} (file, rule) pairs improved; --update ratchets: {better[:3]}"
        )
    if new:
        print(
            f"dash-ruff: FAIL, {len(new)} findings in (file, rule) pairs above the baseline "
            "(fix them; do not --update to hide new ones)"
        )
        return 1
    print("dash-ruff: ok, no new findings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
