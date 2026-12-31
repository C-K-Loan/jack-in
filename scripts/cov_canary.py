#!/usr/bin/env python3
"""QA-03 coverage-instrumentation self-guard (architect mandate 2026-07-11).

The subprocess-coverage harness is LOAD-BEARING. cct is exercised end-to-end as
`python bin/cct` SUBPROCESSES, so coverage is captured only via sitecustomize's
`coverage.process_startup()` + parallel data files + a pinned COVERAGE_FILE +
`coverage combine`. If ANY link in that chain silently breaks, cct/ reads ~0%
again and the `fail_under=100` gate would 'pass' while measuring NOTHING — the
exact naive-coverage lie that hid 0% behind a green integration suite.

This guard runs AFTER `coverage combine` and asserts a KNOWN subprocess-only
line — cli.main()'s first statement, only ever executed inside a bin/cct child,
never by an in-process unit test — is recorded covered. If instrumentation is
dead that line reads uncovered and this exits non-zero, so the gate goes RED
instead of lying green. Fix-revert: break sitecustomize and this fails.

WHAT A GREEN CANARY DOES NOT SAY, because the docstring above used to imply it.
ONE recorded bin/cct child anywhere in the run satisfies this line, so green means
"subprocess coverage was alive SOMEWHERE in this run", never "this run's children
were all recorded" and never "this test's child was recorded". It detects a chain
that is TOTALLY dead, which is what it was built for, and it cannot see a PARTIAL
loss. Measured 2026-11-10: a two-test selection whose children all recorded
nothing still ran 6 in-process workers, and a whole-file run of the same file was
green because ANOTHER CHILD IN THE SELECTION recorded the line. WHICH child is
NOT measured, and this docstring does not guess: an earlier draft of it said "one
other test's child", a reviewer census found no such test, and naming an
unmeasured cause is the exact habit this file exists to break (F1).

ITS RED IS EXACTLY AS NARROW, which is why the failure text below names causes
instead of asserting one. A red canary says "no child in THIS selection recorded
the line". The chain being broken is one cause; another is a child whose cwd
SHADOWS a relative `source` name — a `cct` directory in the sandbox agent root
sent `source = ["cct"]` to an empty directory and every child measured nothing,
with the plumbing perfectly intact (see pyproject's [tool.coverage.run] comment).
Under fail_under=100 both directions are RED, so neither can fake a pass.
"""

from __future__ import annotations

import sys
from pathlib import Path

__all__ = ["CANARY_FILE", "CANARY_MARKER", "canary_line", "load_executed", "main"]

CANARY_FILE = "cct/cli.py"
# A distinctive, stable line inside main() that runs on EVERY bin/cct invocation
# and is never executed in-process (no test calls cli.main() directly).
CANARY_MARKER = "argv = list(sys.argv[1:] if argv is None else argv)"


def canary_line(root: Path) -> int:
    """1-indexed line number of the subprocess-only canary marker in cli.py."""
    for i, line in enumerate((root / CANARY_FILE).read_text(encoding="utf-8").splitlines(), 1):
        if CANARY_MARKER in line:
            return i
    raise SystemExit(f"cov-canary: marker not found in {CANARY_FILE} — update the guard")


def load_executed(root: Path) -> set[int] | None:
    """Executed line numbers recorded for cli.py in the combined coverage data."""
    import coverage

    cov = coverage.Coverage()
    cov.load()
    return cov.get_data().lines(str((root / CANARY_FILE).resolve()))


def main() -> int:
    """0 if SOME bin/cct child recorded the canary line, else 1 (gate RED).

    "Some" is load-bearing: see the module docstring for what one recorded child does and does
    not establish about the rest of the run.
    """
    root = Path.cwd()
    lineno = canary_line(root)
    executed = load_executed(root)
    if executed is not None and lineno in executed:
        print(f"cov-canary: subprocess coverage OK (cli.py:{lineno} recorded)")
        return 0
    print(
        f"cov-canary: FAIL — cli.py:{lineno} (a subprocess-only line) is NOT covered, so NO "
        f"bin/cct child in this run recorded it. Refusing to let the gate report green. Two "
        f"causes, in the order worth checking: (1) a child whose cwd SHADOWS a relative "
        f"coverage `source` name (a sandbox directory called `cct` sent source=['cct'] to an "
        f"empty dir and every child measured nothing, plumbing intact) — compare the child's "
        f"source_match/source_pkgs_match by pointing COVERAGE_PROCESS_START at a config copy "
        f"carrying debug keys; (2) the instrumentation chain itself (sitecustomize / "
        f"process_startup / COVERAGE_FILE / combine). On a NARROWED selection this says only "
        f"that this selection's children were not recorded.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
