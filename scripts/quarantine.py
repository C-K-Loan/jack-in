#!/usr/bin/env python3
"""The flake quarantine (test/quarantine.txt): listed tests run apart, reported and not red.

    quarantine.py run -- <pytest command>             the coverage leg (`make cov`)
    quarantine.py flake [--runs N] [--dash-python PY] -- <pytest command>
                                                      the nightly: every listed test N times

`run` runs the command with every listed test deselected, then runs the listed tests alone with
--cov-append, so the lines they reach stay covered. The exit code is the first step's. A failed
listed test prints `QUARANTINED FAIL <id>` and changes nothing; a second step that DIED (no
result, no coverage written, a crashed worker, a safety guard) turns a green first step red.

Printed lines must not look like pytest results: the train gate greps its log for `^FAILED`,
`^ERROR test/` and `<number> failed` (so the count line reads
`failed=M run=N`), and the second step's output goes to a log file instead.
Dash entries (`dash/tests/test_x.py`, whole files) are honoured by dash/tests/run_sharded.py.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

LIST = Path(__file__).resolve().parent.parent / "test" / "quarantine.txt"
LOG = ".quarantine-run.log"
DASH = "dash/"
# the same two shapes _scripts/gate.sh reads: the comment starts at ` # <date>`, else at a ` #`
_COMMENTS = (
    re.compile(r"^(.*)\s#\s*\d{4}-\d{2}-\d{2}"),
    re.compile(r"^(.*)\s#[^\]]*$"),
)
_SUMMARY = re.compile(r"^=*\s*(\d+ [a-z]+(?:, \d+ [a-z]+)*) in [\d.]+s")
_RAN = ("passed", "failed", "error", "errors", "skipped", "xfailed", "xpassed")
# lines that mean the run itself is broken, whatever the tests said
_FATAL = ("node down:", "test wrote the real")


def entries(path: Path = LIST) -> list[str]:
    """The node ids (and dash files) the list names."""
    out = []
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        for shape in _COMMENTS:
            found = shape.match(line)
            if found:
                line = found.group(1)
                break
        out.append(line.strip())
    return out


def failed_ids(output: str, ids: list[str]) -> tuple[list[str], list[str]]:
    """(listed ids with a FAILED/ERROR line, FAILED/ERROR lines that name no listed id)."""
    failed: list[str] = []
    stray = []
    for line in output.splitlines():
        kind, _, rest = line.partition(" ")
        if kind not in ("FAILED", "ERROR"):
            continue
        hits = [i for i in ids if rest == i or rest.startswith((i + " - ", i + "["))]
        if not hits:
            stray.append(line)
        failed += [i for i in hits if i not in failed]
    return failed, stray


def ran_count(output: str) -> int | None:
    """Tests run, from pytest's last summary line; None when it never printed one."""
    for line in reversed(output.splitlines()):
        found = _SUMMARY.match(line)
        if found:
            parts = (part.split() for part in found.group(1).split(", "))
            return sum(int(n) for n, word in parts if word in _RAN)
    return None


def _stamp(path: Path) -> int:
    return path.stat().st_mtime_ns if path.exists() else 0


def why_dead(rc: int, output: str, failed: list[str], stray: list[str]) -> str:
    """'' when the step finished and only listed tests failed in it, else why it is broken."""
    if rc not in (0, 1):
        return f"exit code {rc}"
    if ran_count(output) is None:
        return "no result line"
    if any(mark in output for mark in _FATAL):
        return "a crashed worker or a safety guard"
    if stray or (rc == 1 and not failed):
        return "a failure that is not a listed test"
    return ""


def run(cmd: list[str], ids: list[str]) -> int:
    """The blocking run without the listed ids, then the listed ids appended and not red."""
    ids = [i for i in ids if not i.startswith(DASH)]
    if not ids:
        rc = subprocess.run(cmd, check=False).returncode
        print("QUARANTINED: failed=0 run=0")
        return rc
    main_rc = subprocess.run(
        cmd + [a for i in ids for a in ("--deselect", i)], check=False
    ).returncode
    if main_rc not in (0, 1):  # interrupted, killed or unable to start: nothing to add to
        return main_rc
    covers = any(a.startswith("--cov") for a in cmd)
    data = Path(os.environ.get("COVERAGE_FILE", ".coverage"))
    before = _stamp(data)
    extra = ["--cov-append"] if covers else []
    if any(a.startswith("--junit-xml=") for a in cmd):  # the report stays that of the main step
        extra.append("--junit-xml=" + os.devnull)
    step = subprocess.run(
        [*cmd, *extra, "-rfE", *ids],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    Path(LOG).write_text(step.stdout, encoding="utf-8")
    failed, stray = failed_ids(step.stdout, ids)
    dead = why_dead(step.returncode, step.stdout, failed, stray)
    if not dead and covers and _stamp(data) == before:
        dead = "it wrote no coverage data"
    for i in failed:
        print(f"QUARANTINED FAIL {i}")
    print(f"QUARANTINED: failed={len(failed)} run={ran_count(step.stdout) or 0}")
    if dead:
        print(f"QUARANTINE STEP DIED ({dead}): red. Output: {LOG}")
        return main_rc or 1
    return main_rc


def _can_import_playwright(python: str) -> bool:
    probe = [python, "-c", "import playwright"]
    return subprocess.run(probe, check=False, capture_output=True).returncode == 0


def flake(cmd: list[str], listed: list[str], runs: int, dash_python: str) -> int:
    """Every listed test `runs` times, one pass rate each. Red only if nothing could be measured."""
    ids = [i for i in listed if not i.startswith(DASH)]
    files = [i[len(DASH) :] for i in listed if i.startswith(DASH)]
    fails = dict.fromkeys(ids, 0)
    broken = 0
    for _ in range(runs if ids else 0):
        step = subprocess.run(
            [*cmd, "-rfE", *ids], check=False, capture_output=True, text=True, errors="replace"
        )
        failed, stray = failed_ids(step.stdout, ids)
        if why_dead(step.returncode, step.stdout, failed, stray):
            broken += 1
            continue
        for i in failed:
            fails[i] += 1
    for i in ids:
        print(f"QUARANTINE RATE {i}: {runs - broken - fails[i]}/{runs - broken}")
    if files and not _can_import_playwright(dash_python):
        print(f"QUARANTINE RATE dash: not measured, {dash_python} has no playwright")
    elif files:
        dash_fails = dict.fromkeys(files, 0)
        env = dict(os.environ, CCT_QUARANTINE_STRICT="1")
        for _ in range(runs):
            out = subprocess.run(
                [dash_python, "tests/run_sharded.py", *files],
                cwd="dash",
                env=env,
                check=False,
                capture_output=True,
                text=True,
                errors="replace",
            ).stdout.split()
            for f in files:  # `ok` must be there: a runner that died counts as a fail
                dash_fails[f] += not any(a == "ok" and b == f for a, b in zip(out, out[1:]))
        for f in files:
            print(f"QUARANTINE RATE {DASH}{f}: {runs - dash_fails[f]}/{runs}")
    if broken:
        print(f"QUARANTINE: {broken} of {runs} python runs died")
    return 1 if ids and broken == runs else 0


def main(argv: list[str]) -> int:
    """`run` or `flake`; see the module docstring."""
    if "--" not in argv or argv[0] not in ("run", "flake"):
        print(__doc__, file=sys.stderr)
        return 2
    cut = argv.index("--")
    opts, cmd = argv[1:cut], argv[cut + 1 :]
    if argv[0] == "run":
        return run(cmd, entries())
    given = dict(zip(opts[::2], opts[1::2]))
    python = given.get("--dash-python") or sys.executable
    return flake(cmd, entries(), int(given.get("--runs", "20")), python)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
