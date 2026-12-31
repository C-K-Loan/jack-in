"""Enable coverage measurement in subprocesses (QA-03).

cct is exercised end-to-end by spawning `python bin/cct` as a SUBPROCESS (the iso
harness), plus detached children (_rename-when-ready/_relaunch/_hb-loop). Coverage
run against the pytest process alone sees none of that. When COVERAGE_PROCESS_START
is set, the interpreter imports this module at startup and starts a coverage run for
the subprocess too; `coverage combine` then merges every process's data. Dev-only —
never imported in a shipped context (the artifact is cct.pyz, not this repo root).
"""

import os

if os.environ.get("COVERAGE_PROCESS_START"):
    try:
        import coverage

        coverage.process_startup()
    except ImportError:
        pass
