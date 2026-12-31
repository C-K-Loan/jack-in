#!/usr/bin/env python3
"""Tier budget (tests): is the GATE still on course for its 10 minute wall, read from the tree alone.

STATIC: it starts no test, no browser, no server. Runtime under 2 s. Tier: OPTIMIZE today; it is the
one bench here that qualifies for the GATE (under 20 s, and every PR that adds a slow test moves it),
once tests/durations.json is complete (see README.md: `--strict` in the dash leg).

What it reports, each against a budget written at the top of this file:

  dash files / unrecorded    test files in dash/tests, and how many have NO entry in durations.json. An
                             unrecorded file is scheduled at a guessed 20 s and its real cost is
                             invisible in review: this is how a suite grows 20 files a day unnoticed.
  dash projected wall        what the dash leg costs at 4 workers on a quiet box: the larger of
                             (recorded seconds + 20 s per unrecorded file) / workers and the longest file.
  dash files over the cap    files whose recorded time is over PER_FILE_CAP (one slow file is the floor
                             of the whole leg, and the long ones are the ones that flake under load).
  fixed waits                seconds of `time.sleep(<number>)` and `wait_for_timeout(<ms>)` written in
                             the tests, per suite, counted once per call site (a lower bound: loops and
                             two-browser files pay them more than once). A fixed wait is too short on a
                             busy box and wasted on a quiet one.
  silent-skip files          dash files that print `skip` and exit 0 when Playwright is missing.
  core test files / quarantine entries

Exit 0 always, unless --strict: then 1 when any budget is exceeded. `--json FILE` writes the numbers.

    python3 bench/optimize/tests/bench_tier_budget.py [--strict] [--json out.json] [--top 15]
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))

# The budgets. They are the tier contract in numbers: raise one only with a measured gate wall next to it.
DASH_WORKERS = 4  # run_sharded.DEFAULT_JOBS
DEFAULT_COST = 20.0  # run_sharded.DEFAULT_COST: what an unrecorded file is scheduled at
DASH_WALL_BUDGET = 360.0  # s, quiet box. Core is the long leg (about 390 to 460 s); dash must stay under it
PER_FILE_CAP = 60.0  # s for one dash file
UNRECORDED_BUDGET = 0  # every dash test file has a measured duration
DASH_FIXED_WAIT_BUDGET = 400.0  # s, static count; the 2026-12-08 tree has 385. A ratchet: lower it, never raise it
CORE_FIXED_WAIT_BUDGET = 150.0  # s, the same count for test/ (sleeps the test process itself does)

SKIP = re.compile(r"""print\(\s*f?["']skip[^"']*playwright""", re.IGNORECASE)


def test_files(d: str) -> list[str]:
    return sorted(f for f in os.listdir(d) if f.startswith("test_") and f.endswith(".py"))


def _number(node: ast.AST) -> float | None:
    return float(node.value) if isinstance(node, ast.Constant) and type(node.value) in (int, float) else None


def fixed_waits(path: str) -> tuple[float, int]:
    """(seconds, call sites) of literal fixed waits the test itself executes.

    Read from the syntax tree, so a `time.sleep(300)` inside the SOURCE STRING of a child process the
    test starts and kills (test_ar, test_control_pdeath) is not counted: nobody waits for that one."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        try:
            tree = ast.parse(fh.read())
        except SyntaxError:
            return 0.0, 0
    secs, sites = 0.0, 0
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and len(node.args) == 1):
            continue
        n = _number(node.args[0])
        if n is None:
            continue
        if node.func.attr == "sleep":
            secs, sites = secs + n, sites + 1
        elif node.func.attr == "wait_for_timeout":
            secs, sites = secs + n / 1000, sites + 1
    return secs, sites


def waits_by_file(d: str) -> dict[str, tuple[float, int]]:
    return {f: fixed_waits(os.path.join(d, f)) for f in test_files(d)}


def measure(repo: str) -> dict:
    dash, core = os.path.join(repo, "dash", "tests"), os.path.join(repo, "test")
    files = test_files(dash)
    try:
        with open(os.path.join(dash, "durations.json"), encoding="utf-8") as fh:
            dur = {k: float(v) for k, v in json.load(fh).items() if isinstance(v, (int, float))}
    except (OSError, ValueError):
        dur = {}
    names = [f"tests/{f}" for f in files]
    unrecorded = [n for n in names if n not in dur]
    known = {n: dur[n] for n in names if n in dur}
    serial = sum(known.values()) + DEFAULT_COST * len(unrecorded)
    longest = max(known.values(), default=0.0)
    dw, cw = waits_by_file(dash), waits_by_file(core)
    skips = []
    for f in files:
        with open(os.path.join(dash, f), encoding="utf-8", errors="replace") as fh:
            if SKIP.search(fh.read()):
                skips.append(f)
    try:
        with open(os.path.join(core, "quarantine.txt"), encoding="utf-8") as fh:
            quarantine = sum(1 for ln in fh if ln.strip() and not ln.lstrip().startswith("#"))
    except OSError:
        quarantine = 0
    return {
        "dash_files": len(files),
        "dash_unrecorded": unrecorded,
        "dash_stale_entries": sorted(k for k in dur if k not in names),
        "dash_serial_s": round(serial, 1),
        "dash_projected_wall_s": round(max(serial / DASH_WORKERS, longest), 1),
        "dash_over_cap": dict(sorted(((k, v) for k, v in known.items() if v > PER_FILE_CAP), key=lambda kv: -kv[1])),
        "dash_slowest": dict(sorted(known.items(), key=lambda kv: -kv[1])[:15]),
        "dash_fixed_wait_s": round(sum(s for s, _ in dw.values()), 1),
        "dash_fixed_wait_sites": sum(n for _, n in dw.values()),
        "dash_fixed_wait_top": {f: round(s, 1) for f, (s, _) in sorted(dw.items(), key=lambda kv: -kv[1][0])[:15] if s},
        "dash_silent_skip_files": len(skips),
        "core_files": len(test_files(core)),
        "core_fixed_wait_s": round(sum(s for s, _ in cw.values()), 1),
        "core_fixed_wait_sites": sum(n for _, n in cw.values()),
        "core_fixed_wait_top": {f: round(s, 1) for f, (s, _) in sorted(cw.items(), key=lambda kv: -kv[1][0])[:15] if s},
        "core_quarantined": quarantine,
    }


def over_budget(m: dict) -> list[str]:
    out = []
    if len(m["dash_unrecorded"]) > UNRECORDED_BUDGET:
        out.append(f"{len(m['dash_unrecorded'])} dash test files have no entry in tests/durations.json (budget {UNRECORDED_BUDGET}): record them with `python3 tests/run_sharded.py --record tests/durations.json <files>`")
    if m["dash_projected_wall_s"] > DASH_WALL_BUDGET:
        out.append(f"dash leg projected at {m['dash_projected_wall_s']:g} s on {DASH_WORKERS} workers (budget {DASH_WALL_BUDGET:g} s)")
    if m["dash_over_cap"]:
        out.append(f"{len(m['dash_over_cap'])} dash files are over the {PER_FILE_CAP:g} s per-file cap: " + ", ".join(f"{k} {v:g}s" for k, v in m["dash_over_cap"].items()))
    if m["dash_fixed_wait_s"] > DASH_FIXED_WAIT_BUDGET:
        out.append(f"dash tests hold {m['dash_fixed_wait_s']:g} s of fixed waits (budget {DASH_FIXED_WAIT_BUDGET:g} s): wait on the condition instead")
    if m["core_fixed_wait_s"] > CORE_FIXED_WAIT_BUDGET:
        out.append(f"core tests hold {m['core_fixed_wait_s']:g} s of fixed waits (budget {CORE_FIXED_WAIT_BUDGET:g} s)")
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--strict", action="store_true", help="exit 1 when a budget is exceeded")
    ap.add_argument("--json", help="write the numbers to this file")
    ap.add_argument("--top", type=int, default=8, help="rows in each top list")
    ap.add_argument("--repo", default=REPO, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    m = measure(a.repo)
    over = over_budget(m)
    print(f"dash: {m['dash_files']} test files, {len(m['dash_unrecorded'])} without a recorded duration, {m['dash_silent_skip_files']} exit 0 without Playwright")
    print(f"dash: serial {m['dash_serial_s']:g} s, projected wall {m['dash_projected_wall_s']:g} s on {DASH_WORKERS} workers (budget {DASH_WALL_BUDGET:g} s)")
    print(f"dash: fixed waits {m['dash_fixed_wait_s']:g} s at {m['dash_fixed_wait_sites']} call sites (budget {DASH_FIXED_WAIT_BUDGET:g} s)")
    for k, v in list(m["dash_slowest"].items())[: a.top]:
        print(f"  slow  {v:6.1f} s  {k}")
    for k, v in list(m["dash_fixed_wait_top"].items())[: a.top]:
        print(f"  waits {v:6.1f} s  dash/tests/{k}")
    print(f"core: {m['core_files']} test files, fixed waits {m['core_fixed_wait_s']:g} s at {m['core_fixed_wait_sites']} call sites (budget {CORE_FIXED_WAIT_BUDGET:g} s), {m['core_quarantined']} quarantined")
    for k, v in list(m["core_fixed_wait_top"].items())[: a.top]:
        print(f"  waits {v:6.1f} s  test/{k}")
    if m["dash_stale_entries"]:
        print(f"note: durations.json names {len(m['dash_stale_entries'])} files that no longer exist")
    for line in over:
        print("OVER BUDGET: " + line)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump({"ts": int(time.time()), "numbers": m, "over_budget": over}, fh, indent=1)
            fh.write("\n")
    print(f"tier budget: {'OVER in ' + str(len(over)) + ' place(s)' if over else 'within budget'}")
    return 1 if over and a.strict else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
