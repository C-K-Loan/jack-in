#!/bin/sh
# The weekly OPTIMIZE suite: every bench under bench/optimize/<dimension>/, one at a time, nice'd,
# only on a quiet box, one dated report under ~/.cct/optimize-reports/. Not a gate. Options and the
# bench header are documented in run.py (`bench/optimize/run.sh --help`, `--list` runs nothing).
exec "${CCT_OPTIMIZE_PYTHON:-python3}" "$(dirname "$0")/run.py" "$@"
