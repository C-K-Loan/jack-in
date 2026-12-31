#!/bin/sh
# One command for the whole dash suite: every tests/test_*.py (unit + fixture-mode browser tests). Exit 1 if any file fails.
# Sharded across CCT_DASH_JOBS workers (default 4; 1 = the old serial loop) by tests/run_sharded.py, which prints the
# same per-file `ok    tests/x.py` / `FAIL  tests/x.py` lines and `ALL GREEN` / `SOME FAILED` the gate scripts grep.
# sh tests/run_all.sh [tests/test_x.py ...]   (screenshots: python3 tests/test_ui_suite.py --update-shots)
cd "$(dirname "$0")/.." || exit 2
exec python3 tests/run_sharded.py "$@"
