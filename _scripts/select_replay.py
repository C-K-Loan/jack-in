#!/usr/bin/env python3
"""Replay select_tests over recent merges and the red gate logs.

For each merge: its tier and what would run. For each red gate: would the selection have caught it.

    select_replay.py [--n 30] [--ref origin/main] [--logs DIR] [--map PATH] [--minutes-full 10.0]

Reads the gate logs (`gate-main-<sha>.log`: FAILED lines, coverage rows with Missing). Prints one
line per merge, then one verdict per red gate. A red is CAUGHT when a merge in its window is HIGH
(the full gate would have run) or the failing test file is in the selection (or the always-run
set), or the file whose lines went uncovered is in the merge's cover list (selected tests under
100% coverage of the touched files). Stdlib only; the tree it classifies against is the CURRENT
checkout (importers and test names), so an old merge is judged by today's module graph.
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("select_tests", HERE / "select_tests.py")
if _spec is None or _spec.loader is None:
    raise SystemExit("select_tests.py not found")
st = importlib.util.module_from_spec(_spec)
sys.modules["select_tests"] = st
_spec.loader.exec_module(st)


def merges(ref: str, n: int) -> list[tuple[str, str]]:
    """[(sha, subject)] of the last n first-parent commits, oldest first."""
    out = st.git("log", "--first-parent", "--format=%H\t%s", f"-{n}", ref)
    return [tuple(line.split("\t", 1)) for line in reversed(out.splitlines())]  # type: ignore[misc]


def red_facts(log: str) -> dict[str, set[str]]:
    """What a red gate log blames: failing test files and files with uncovered lines."""
    text = Path(log).read_text(encoding="utf-8", errors="replace")
    failed = set(re.findall(r"^FAILED (test/[\w/]+\.py)::", text, re.MULTILINE))
    missing = {
        m.group(1)
        for m in re.finditer(r"^((?:cct|test|scripts)/\S+\.py)\s+\d+\s+(\d+)\s", text, re.MULTILINE)
        if int(m.group(2)) > 0
    }
    return {"failed": failed, "missing": missing}


def main(argv: list[str]) -> int:
    """Run the replay and print the report."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--ref", default="origin/main")
    ap.add_argument("--logs", default="")
    ap.add_argument("--map", default="")
    ap.add_argument("--minutes-full", type=float, default=10.0)
    a = ap.parse_args(argv)
    total_core = len(list((st.ROOT / "test").glob("test_*.py")))
    total_dash = len(st.dash_tests())
    facts = st.tree_facts()
    rows, tiers, saved = {}, {"LOW": 0, "MEDIUM": 0, "HIGH": 0}, 0.0
    for sha, subject in merges(a.ref, a.n):
        res = st.select(f"{sha}^", sha, st.changed(f"{sha}^", sha), a.map or None, facts)
        rows[sha[:8]] = res
        tiers[res["tier"]] += 1
        dash = total_dash if st.DASH_ALL in res["dash_tests"] else len(res["dash_tests"])
        frac = (len(res["core_tests"]) / total_core) * a.minutes_full + (dash / total_dash) * 4.5
        if not res["full"]:
            saved += (a.minutes_full + 4.5) - frac
        print(
            f"{sha[:8]} {res['tier']:<6} core {len(res['core_tests']):>3}/{total_core} "
            f"dash {len(res['dash_tests']) if st.DASH_ALL not in res['dash_tests'] else 'all'} "
            f"bench {','.join(res['bench']) or '-'}  {subject[:60]}"
        )
    print(
        f"\nTIERS {tiers}; full-gate minutes saved (core {a.minutes_full:g} + sharded dash 4.5): "
        f"{saved:.0f} of {len(rows) * (a.minutes_full + 4.5):.0f}"
    )
    if not a.logs:
        return 0
    order = [sha[:7] for sha, _ in merges(a.ref, a.n)]
    caught = missed = 0
    prev = ""
    for short in order:
        log = Path(a.logs) / f"gate-main-{short}.log"
        if not log.exists():
            continue
        start, prev = prev, short
        if "EXIT=0" in log.read_text(errors="replace"):
            continue
        red = red_facts(str(log))
        lo = order.index(start) + 1 if start else max(0, order.index(short) - 5)
        window = order[lo : order.index(short) + 1]
        blamed = red["failed"] | red["missing"]
        hit, culprits = None, []
        for w in window:
            files = {p for _, p in st.changed(f"{w}^", w)}
            if files & blamed or any(
                t.replace("test/test_", "cct/") in " ".join(files) for t in red["failed"]
            ):
                culprits.append(w)
        for w in culprits or window:
            res = rows.get(w) or st.select(f"{w}^", w, st.changed(f"{w}^", w), a.map or None, facts)
            seen = red["failed"] & set(res["core_tests"]) or red["missing"] & set(res["cover"])
            if res["full"] or seen:
                hit = (w, res["tier"], "culprit" if culprits else "window")
        verdict = "CAUGHT" if hit else "MISSED"
        caught += bool(hit)
        missed += not hit
        why = f"failed={sorted(red['failed'])} missing={sorted(red['missing'])}"
        print(f"red {short}: {verdict} {hit or ''} culprits={culprits} {why}")
    print(f"\nREDS caught {caught}, missed {missed}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
