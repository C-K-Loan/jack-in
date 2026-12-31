#!/usr/bin/env bash
# prepush.sh: the 60 s check a dev runs before every push (`make prepush`). On green it writes a stamp
# (the HEAD sha) the merge queue checks; no stamp for a PR head = the queue refuses the PR.
#   0. make mutations-refresh (G4): a changed arm context is committed by the dev, not hand-edited
#   0b. changelog guard: no direct CHANGELOG.md edit (add changelog.d/<slug>.md), fragments valid
#   1. ruff check + ruff format --check on the .py files this branch changed (vs origin/main)
#   2. mypy through the daemon (dmypy, idle timeout + stopped at exit, see prepush_dmypy.sh; falls back to plain mypy)
#   3. every srcscan-marked test file (they scan the whole source tree: anchors, pins, call-sites)
#      plus the test files this branch touched, one pytest run at -n 8
# Stamp: $PREPUSH_STAMP_DIR/<sha> (default ~/.cct/prepush-stamps). Needs a clean tree: a stamp for
# uncommitted edits would describe a commit nobody pushes. Checked before AND after the run, and HEAD
# must not have moved. Exit 0 = green + stamped.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)"
# Guard window: while ~/Agent/cct/reviews/.gate-pause holds an end time in the future (a measurement slot or a
# deploy guard is running), prepush must not take ~1200% CPU: re-run this very script pinned to the dev
# CPUs at nice 10 with 4 jobs. PREPUSH_PAUSE_FILE overrides the path (tests); PREPUSH_PINNED stops the loop.
PAUSE_FILE=${PREPUSH_PAUSE_FILE:-$HOME/Agent/cct/reviews/.gate-pause}
if [ -z "${PREPUSH_PINNED:-}" ] && [ -r "$PAUSE_FILE" ]; then
  pause_end=$(date -d "$(head -n1 "$PAUSE_FILE")" +%s 2>/dev/null || echo 0)
  if [ "$pause_end" -gt "$(date +%s)" ]; then
    echo "prepush: gate pause until $(head -n1 "$PAUSE_FILE"): running pinned (CPUs 4-7,12-15, nice 10, 4 jobs)"
    if taskset -c 4-7,12-15 true 2>/dev/null; then pin="taskset -c 4-7,12-15 nice -n 10"; else pin="nice -n 10"; fi
    # shellcheck disable=SC2086
    PREPUSH_PINNED=1 PREPUSH_JOBS=4 exec $pin bash "$0" "$@"
  fi
fi
# Tools: ruff and mypy come from the gate venv when the caller's PATH has no mypy (a bare shell used to die
# with MYPY FAIL). PREPUSH_VENV=<dir with bin/> overrides; else the 3.10 prepush venv, else the host-a train venv.
if ! command -v mypy >/dev/null 2>&1; then
  for v in "${PREPUSH_VENV:-}" "$HOME/.venvs/cct-gate310" "$HOME/Agent/cct-train/.venv"; do
    if [ -n "$v" ] && [ -x "$v/bin/mypy" ]; then PATH="$v/bin:$PATH"; export PATH; break; fi
  done
  command -v mypy >/dev/null 2>&1 || { echo "prepush: no mypy on PATH and none in PREPUSH_VENV, ~/.venvs/cct-gate310 or ~/Agent/cct-train/.venv: put ~/.venvs/cct-gate310/bin first on PATH"; exit 2; }
fi
# The interpreter must be the FLOOR version (pyproject requires-python ">=X.Y"): the gate venvs are 3.10, and
# a 3.12 prepush let 3.11-only calls (datetime.UTC) through to the gate. PREPUSH_PYTHON_FLOOR=X.Y overrides.
floor=${PREPUSH_PYTHON_FLOOR:-$(sed -n 's/^requires-python *= *"[>=~ ]*\([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' pyproject.toml | head -n1)}
have=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo none)
if [ -n "$floor" ] && [ "$have" != "$floor" ]; then
  echo "prepush: python3 is $have, not the floor $floor (pyproject requires-python): put ~/.venvs/cct-gate310/bin first on PATH"
  exit 2
fi
STAMPS=${PREPUSH_STAMP_DIR:-$HOME/.cct/prepush-stamps}
BASE_REF=${PREPUSH_BASE:-origin/main}
t0=$(date +%s); lap() { echo "prepush: $1 $(( $(date +%s) - t0 ))s"; }
# Tracked edits anywhere, plus untracked files where they can change a result (other scratch files pass).
dirty() { git status --porcelain --untracked-files=no; git ls-files --others --exclude-standard -- bin cct plugins test scripts _scripts dash; }
if [ -n "$(dirty)" ]; then echo "prepush: tracked changes not committed or untracked source files; commit first (the stamp is per commit)"; exit 2; fi
H=$(git rev-parse HEAD)
B=$(git merge-base "$BASE_REF" "$H") || { echo "prepush: no merge-base with $BASE_REF (git fetch origin?)"; exit 2; }
# G4: regenerate the mutation arms' `after` (anchors that match once); the dev commits the JSON
python3 _scripts/mutate.py --record-context >/dev/null 2>&1
if [ -n "$(git status --porcelain --untracked-files=no -- test/mutations)" ]; then
  echo "prepush: mutation anchors were refreshed (git diff test/mutations); commit them and run prepush again"; exit 2
fi
python3 scripts/changelog_guard.py --base "$BASE_REF" || { echo "prepush: CHANGELOG FAIL"; exit 1; }
CH=$(git diff --name-only --diff-filter=d "$B" "$H" | grep -E '^(cct|plugins|test|scripts|_scripts)/.*\.py$|^bin/cct$' || true)
if [ -n "$CH" ]; then
  # shellcheck disable=SC2086
  ruff check --force-exclude $CH || { echo "prepush: LINT FAIL"; exit 1; }
  # shellcheck disable=SC2086
  ruff format --check --force-exclude $CH || { echo "prepush: FORMAT FAIL (run: ruff format <files>)"; exit 1; }
fi
python3 scripts/dash_ruff_gate.py || { echo "prepush: DASH-RUFF FAIL (new bug-class findings in dash/; see make dash-ruff)"; exit 1; }
lap "lint+format+dash-ruff ok"
# shellcheck source=_scripts/prepush_dmypy.sh
. "$(dirname "$0")/prepush_dmypy.sh"
MYPY_OUT=$(mktemp) || { echo "prepush: no temp file for mypy"; exit 1; }  # removed by the EXIT trap
prepush_mypy "$MYPY_OUT"; rc=$?
[ $rc -eq 0 ] || { cat "$MYPY_OUT"; echo "prepush: MYPY FAIL"; exit 1; }
lap "mypy ok"
SRC=$(grep -l '^pytestmark = pytest.mark.srcscan' test/test_*.py | sort -u)
TOUCHED=$(git diff --name-only --diff-filter=d "$B" "$H" | grep -E '^test/test_.*\.py$' || true)
FILES=$(printf '%s\n%s\n' "$SRC" "$TOUCHED" | grep . | sort -u | tr '\n' ' ')
# shellcheck disable=SC2086
python3 -m pytest -p no:cacheprovider -n "${PREPUSH_JOBS:-8}" -q $FILES || { echo "prepush: TESTS FAIL"; exit 1; }
lap "tests ok"
now=$(git rev-parse HEAD)
[ "$now" = "$H" ] || { echo "prepush: HEAD moved from $H to $now during the run: not stamped, run prepush again"; exit 2; }
[ -z "$(dirty)" ] || { echo "prepush: tree became dirty during the run: not stamped, commit and run prepush again"; exit 2; }
mkdir -p "$STAMPS" && echo "$H $(date -u +%FT%TZ) $(( $(date +%s) - t0 ))s" > "$STAMPS/$H"
echo "prepush: GREEN $H stamped in $(( $(date +%s) - t0 ))s ($STAMPS/$H)"
