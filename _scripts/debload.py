#!/usr/bin/env python3
"""Find tests that add no unique coverage — the DEBLOAD candidate finder.

Produce the data first (the runner does this with `--cov-context=test`):

    PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest -p xdist.plugin -p pytest_cov.plugin \
        -n 12 --cov=cct --cov=test --cov=scripts --cov-branch --cov-context=test \
        --cov-report= --cov-fail-under=0
    python3 _scripts/debload.py .coverage

TWO WAYS THIS MEASUREMENT LIES, both hit while building it:

1. pytest-cov emits ONE CONTEXT PER PHASE — `<nodeid>|setup`, `|run`, `|teardown`. Counting
   phases as tests turned 1149 tests into 3673 contexts and reported 68 % of them as adding
   nothing, because setup and teardown usually don't. Aggregated at the test id it is 4.2 %.
   A number that moves by 16x on an aggregation bug is not a number; it is a shape you were
   hoping for.

2. cct's coverage arrives mostly through SUBPROCESSES, which carry no test attribution at
   all — they land in the empty context (10125 lines, measured). So "adds no unique
   IN-PROCESS coverage" is a PREFILTER, never a verdict: a test can be the only thing
   driving a subprocess path and still show zero unique lines here.

And the finding that matters more than either: on this suite every candidate it produces is
a PARAMETRIZED ARM. Siblings execute the same lines by construction, so no arm owns a line,
and line coverage cannot tell an arm that pins a distinct INPUT from a redundant one. Only
mutation can. Treat the output as a list to investigate with the mutation runner, never as a
list to delete.
"""

from __future__ import annotations

import collections
import sys

from coverage import CoverageData


def main() -> int:
    """Report per-test unique coverage, aggregated at the test id."""
    path = sys.argv[1] if len(sys.argv) > 1 else ".coverage"
    data = CoverageData(basename=path)
    data.read()

    per_test: dict[str, set[tuple[str, int]]] = collections.defaultdict(set)
    subprocess_lines: set[tuple[str, int]] = set()
    for f in data.measured_files():
        for line, ctxs in (data.contexts_by_lineno(f) or {}).items():
            for c in ctxs:
                if c:
                    per_test[c.split("|", 1)[0]].add((f, line))  # strip the |phase suffix
                else:
                    subprocess_lines.add((f, line))

    owner: dict[tuple[str, int], list[str]] = collections.defaultdict(list)
    for test, points in per_test.items():
        for p in points:
            owner[p].append(test)
    unique = dict.fromkeys(per_test, 0)
    for holders in owner.values():
        if len(holders) == 1:
            unique[holders[0]] += 1

    zero = sorted(t for t in per_test if unique[t] == 0)
    print(f"tests with contexts        : {len(per_test)}")
    print(f"subprocess lines (no owner): {len(subprocess_lines)}")
    pct = 100 * len(zero) / max(1, len(per_test))
    print(f"adding ZERO unique lines   : {len(zero)}  ({pct:.1f}%)")
    print("\nby file:")
    for f, n in collections.Counter(t.split("::")[0] for t in zero).most_common():
        print(f"  {n:5d}  {f}")
    parametrized = [t for t in zero if t.endswith("]")]
    print(f"\nof those, PARAMETRIZED ARMS: {len(parametrized)}/{len(zero)}")
    print("(an arm's siblings cover its lines; deleting it loses INPUT coverage that")
    print(" line coverage cannot see. Verify with a mutation before touching one.)")
    print("\ncandidates:")
    for t in zero:
        print(f"  {len(per_test[t]):5d} lines  {t}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
