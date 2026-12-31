#!/usr/bin/env bash
# gate.sh — run the cct gate on a remote runner, driven from the dev box.
#
# WHY THIS EXISTS (docs/RESEARCH-TESTINFRA.md, measured at 229aab2 on host-b2):
#   the suite is serial-bound, not slow: 386 s serial -> 51 s at -n 12, same commit, same
#   box, clean exit. The dev box is where the human works; the runner is a 16-core box that is
#   otherwise idle. Moving the gate there is a 7.5x win that costs no product change.
#
# WHY IT IS NOT A ONE-LINER (§4.3): three ways a green run measures almost nothing, all of
# which exit 0. Every one of them is handled in `preflight` below, and every one is
# ASSERTED rather than assumed, because a gate that exits 0 while measuring nothing is the
# X-07 lesson in a different costume.
#
#   1. `bin/cct` is `#!/usr/bin/env python3`. If the runner's tooling lives somewhere the
#      shebang cannot reach, sitecustomize hits `except ImportError: pass` and EVERY cct
#      subprocess runs uninstrumented. The tell is the data-file count: 5 versus 1124.
#   2. execnet spawns xdist workers from the pytest master's environment, so the workers
#      need PYTHONPATH to load sitecustomize or all test-side coverage is lost (92 %, and
#      unstable: a repeat run said 95 %).
#   3. The dev tooling is installed with `pip install --target`, NEVER a venv. Under a
#      venv, `test_ux_n1.py`'s stub PATH symlinks python3 to sys.executable; PEP 405
#      resolves pyvenv.cfg beside the SYMLINK, so the child cannot import coverage and
#      cct/tmuxctl.py:46 silently stops being recorded — 99 % with nothing saying why.
#      The test still PASSES. Only the coverage total moves.
#
# A FOURTH, found while building this runner: the pytest PLUGIN SET was ambient. The dev
# box autoloads 10 plugins from its shared user site, 7 declared nowhere in pyproject
# [dev] — pytest-rerunfailures among them, which RETRIES a failing test. The Makefile now
# pins the set (autoload off + the three named), and preflight asserts it.
#
# Usage:
#   _scripts/gate.sh [<sha-or-ref>] [--lane push|review] [--host <alias>] [--n <workers>]
#                    [--base <ref>] [--mutations diff|all|none] [--keep] [--json]
#
#   push lane   = prepare + fast + suite                      target ~2 min
#   review lane = fast + coverage + mutation + flake, CONCURRENT     measured ~2 min
#
# The input is a SHA, never a working tree: an rsync of a dirty tree is exactly the
# crossed-commits phantom-green the reviewer playbook's precondition check exists to catch.

set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${CCT_GATE_HOST:?set CCT_GATE_HOST to the runner host}"
LANE="review"
NWORK=12
BASE=""
MUTMODE="diff"
FLAKEN=20
KEEP=0
JSON=0
FORCE_LOAD=0
REF=HEAD

# Known-good measurement shape (host-b2, py3.12, 5fa14ba, n=12). These are FLOORS, not
# targets: the broken configurations in §4.3 produced 5 data files and 92 %, so anything
# near them means the run measured a fiction. Raise them when the suite grows; never
# lower one to make a leg pass.
# The reaper only ever touches debris older than this. The leak it contains was WEEKS
# old (3745 sandboxes, oldest 3 weeks), so an hour is generous; anything younger may
# belong to a gate run that is still in flight, possibly someone else's.
# shellcheck disable=SC2034  # read indirectly by preamble() via ${!name}
REAP_MIN_AGE=60          # minutes
# The holder renews its marker while any remote script of the run is alive (see beat below), so
# only a marker nobody has renewed for this long is a crashed run. A long run never expires.
# shellcheck disable=SC2034  # read indirectly by preamble() via ${!name}
LOCK_STALE_SECS=1800
COV_MIN_DATAFILES=500      # measured 1560 and 1574 at n=12; 1093 serial. Broken: 5.
COV_MIN_REPORT_ROWS=100    # measured 119 files in the report.

say () { printf '%s  %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
die () { printf 'gate: %s\n' "$*" >&2; exit 1; }

# shellcheck disable=SC2034  # KEEP and FORCE_LOAD are read indirectly by preamble()
while [ $# -gt 0 ]; do
  case "$1" in
    --lane) LANE="${2:-}"; shift 2 ;;
    --host) HOST="${2:-}"; shift 2 ;;
    --n) NWORK="${2:-}"; shift 2 ;;
    --base) BASE="${2:-}"; shift 2 ;;
    --mutations) MUTMODE="${2:-}"; shift 2 ;;
    --flake-n) FLAKEN="${2:-}"; shift 2 ;;
    --keep) KEEP=1; shift ;;
    --force-load) FORCE_LOAD=1; shift ;;
    --json) JSON=1; shift ;;
    -h|--help) sed -n '2,40p' "${BASH_SOURCE[0]}"; exit 0 ;;
    -*) die "unknown flag $1" ;;
    *) REF="$1"; shift ;;
  esac
done
case "$LANE" in push|review|nightly) ;; *) die "--lane must be push, review or nightly" ;; esac
case "$MUTMODE" in diff|all|none) ;; *) die "--mutations must be diff, all or none" ;; esac

SHA="$(git -C "$REPO" rev-parse --verify "${REF}^{commit}" 2>/dev/null)" \
  || die "cannot resolve '$REF' to a commit in $REPO"
SHORT="${SHA:0:12}"

# The gate measures a COMMIT. If the working tree differs from it, say so out loud rather
# than letting someone read a green gate as a verdict on what is on their disk.
DIRTY="$(git -C "$REPO" status --porcelain | wc -l | tr -d ' ')"
if [ "$SHA" = "$(git -C "$REPO" rev-parse HEAD)" ] && [ "$DIRTY" != "0" ]; then
  say "NOTE: $DIRTY uncommitted path(s) in $REPO are NOT in this gate — it runs $SHORT as committed"
fi
# #58 PREFLIGHT, mechanical: the sha is recorded, a ref that moved since the request refuses,
# a dirty tree at that sha refuses, and the verdict is stamped into the gate log so a later
# reader can tell which commit a line was about. GATE_PREFLIGHT_LOG overrides the log path.
python3 "$REPO/scripts/gate_preflight.py" --sha "$SHA" --ref "$REF" --repo "$REPO" \
  ${EXPECT_SHA:+--expect-sha "$EXPECT_SHA"} \
  --log "${GATE_PREFLIGHT_LOG:-$HOME/.cct-gate/preflight.log}" \
  || die "preflight refused $SHORT (see above) — the gate measures a commit, not a moving branch"

# The pins come from pyproject [dev], never from a copy in this script: the exact pin is
# what keeps coverage's denominator identical across clones, so a second list would be a
# second source of truth for the one thing that must not drift.
PINS="$(sed -n '/^dev = \[/,/^\]/p' "$REPO/pyproject.toml" | grep -oE '"[a-zA-Z0-9_.-]+==[0-9][^"]*"' | tr -d '"' | tr '\n' ' ')"
[ -n "$PINS" ] || die "could not read the [dev] pins out of pyproject.toml"
# shellcheck disable=SC2034  # read indirectly by preamble() via ${!name}
PINHASH="$(printf '%s' "$PINS" | cksum | cut -d' ' -f1)"

RUNTAG="${SHORT}.$$"
# shellcheck disable=SC2034  # read indirectly by preamble() via ${!name}
GATE_CALLER="$(whoami)@$(hostname)/$(basename "$REPO")"
RUNDIR="$(mktemp -d "${TMPDIR:-/tmp}/cctgate-XXXXXX")"
release_lock () { ssh "$HOST" "rm -f ~/.cct-gate/active/$RUNTAG" >/dev/null 2>&1 || true; }
trap 'rm -rf "$RUNDIR"; release_lock' EXIT

# ssh JOINS its argument list into one string and the REMOTE shell re-splits it, so local
# quoting does not survive: a pin list with spaces arrives as six arguments, and an EMPTY
# argument (an unset --base) vanishes and shifts every parameter after it into the wrong
# slot. Both were live bugs here. Ship the values as a %q-quoted preamble on stdin instead,
# ahead of the body, and let bash do the quoting it is good at.
preamble () {
  local name
  for name in "$@"; do printf '%s=%q\n' "$name" "${!name}"; done
}

say "gate $SHORT  lane=$LANE  host=$HOST  n=$NWORK"
say "pins: $PINS"

# ---------------------------------------------------------------------------------------
# (a) PREPARE — transport, bootstrap, reap. Off the measured path, and SERIAL: every leg
#     depends on all of it, and two heavy things at once on a shared box manufacture flakes.
# ---------------------------------------------------------------------------------------
prepare_remote () {
cat <<'PREP'
set -uo pipefail
G="$HOME/.cct-gate"; LIBS="$G/pylibs"; T="${GATE_TMP:-/tmp}"   # GATE_TMP: tests only
mkdir -p "$G/active"

# ONE GATE RUN PER RUNNER. Two runs do not merely contend for cores: they share the
# /tmp/cctt-sandbox- namespace and each other's reap. The reviewer is EXPECTED to run
# this independently, so an overlap is the normal case, not the exotic one.
# Check-and-claim is one step: without the flock two runs could both see an empty active/.
exec 9>"$G/lock"
flock -w 60 9 || { echo "PREP BUSY: cannot take the runner lock $G/lock"; exit 2; }
for m in "$G/active"/*; do
  [ -e "$m" ] || continue
  age=$(( $(date +%s) - $(stat -c %Y "$m" 2>/dev/null || echo 0) ))
  if [ "$age" -lt "$LOCK_STALE_SECS" ]; then
    echo "PREP BUSY: a gate run is already active on this runner: $(cat "$m" 2>/dev/null) (${age}s ago)"
    echo "PREP: refusing to overlap — legs share the sandbox namespace and would reap each other"
    exit 2
  fi
  rm -f -- "$m"   # not renewed within the ceiling: a crashed run, not a live one
done
printf 'sha=%s from=%s started=%s\n' "$SHA" "${GATE_CALLER:-unknown}" "$(date -Is)" > "$G/active/$RUNTAG"
exec 9>&-
echo "PREP lock: acquired (runtag $RUNTAG)"
[ -d "$G/repo.git" ] || git init -q --bare "$G/repo.git"

# Bootstrap is keyed by the pin list, so a bumped pin re-installs and an unchanged one
# costs nothing. --target, never a venv: see the header, failure mode 3.
if [ "$(cat "$LIBS/.pinhash" 2>/dev/null || echo none)" != "$PINHASH" ]; then
  echo "PREP bootstrap: installing pinned tooling ($PINS)"
  rm -rf "$LIBS"
  # shellcheck disable=SC2086
  python3 -m pip install -q --target="$LIBS" $PINS || exit 3
  printf '%s' "$PINHASH" > "$LIBS/.pinhash"
else
  echo "PREP bootstrap: pins unchanged, reusing $LIBS"
fi

# Reap prefix-scoped, and NEVER by a bare pattern on a shared box. pgrep matches its own
# argument list, so the reaper self-matches and would kill the shell running it — exclude
# our own pid and our parent's, then verify by reading each /proc entry.
# AGE-SCOPED, because prefix-scoped is not enough on a SHARED runner. A blanket
# `rm -rf /tmp/cctt-sandbox-*` deletes the live sandboxes of any OTHER gate run in
# flight — measured: this reaper destroyed a concurrent reviewer run's coverage leg
# mid-flight (its conftest died writing x07/report.json into a directory that had
# been removed under it) and theirs would have done the same to ours. Only debris
# older than REAP_MIN_AGE is touched; the leak this exists to contain was weeks old.
me=$$; parent=$PPID; killed=0
# Only a real directory of our own, directly under $T, with the sandbox prefix and no whitespace
# (mkdtemp never makes one). Names are read NUL-delimited and always quoted.
ours () {
  case "$1" in "$T"/cctt-sandbox-*) ;; *) return 1 ;; esac
  case "${1#"$T"/}" in */*|*[[:space:]]*) return 1 ;; esac
  [ -d "$1" ] && [ ! -L "$1" ] && [ -O "$1" ]
}
stale=()
while IFS= read -r -d '' d; do
  if ours "$d"; then stale+=("$d"); else echo "PREP reap: refusing $d"; fi
done < <(find "$T" -maxdepth 1 -name 'cctt-sandbox-*' -mmin "+$REAP_MIN_AGE" -print0 2>/dev/null)
for p in $(pgrep -f "$T/cctt-sandbox-" 2>/dev/null); do
  if [ "$p" = "$me" ] || [ "$p" = "$parent" ]; then continue; fi
  cl=$(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null || true)
  for d in "${stale[@]}"; do
    case "$cl" in *"$d"*) kill -9 "$p" 2>/dev/null && killed=$((killed+1)); break ;; esac
  done
done
before=0
for d in "${stale[@]}"; do rm -rf -- "$d" 2>/dev/null && before=$((before+1)); done
young=$(find "$T" -maxdepth 1 -name 'cctt-sandbox-*' 2>/dev/null | wc -l)
# X-07 canaries plant under the E2E sandbox root; a long-lived runner accumulates them and
# every session start walks the pile.
rm -f "$HOME"/Agent-cct-test/.x07-canary-* 2>/dev/null
echo "PREP reap: killed=$killed removed=$before (older than ${REAP_MIN_AGE}m) left_alone=$young"

# THE RUNNER IS NOT GUARANTEED IDLE. The research report measured this box at load 1.14
# with no live agents; while building this runner it was found at load 63 under a foreign
# ffmpeg render, and the coverage leg that overlapped it took 227 s instead of 117 s and
# manufactured two failures that did not reproduce. The suite spawns real processes and
# asserts on real timing, so oversubscription does not slow a leg down — it CHANGES ITS
# ANSWER. Refuse to measure, and name who is holding the box.
cores=$(nproc)
load1=$(cut -d' ' -f1 /proc/loadavg)

# Measure IDLE CPU directly, not loadavg. The 1-minute average decays over minutes, so a
# gate run refuses on the tail of the PREVIOUS gate run — measured: a push lane finished at
# load 4.19 and the review lane 7 seconds later was refused against a budget of 3 on a box
# that was in fact idle. A one-second delta off /proc/stat answers the only question that
# matters, "are there N free cores right now", and it cannot be fooled by history.
read -r _ u1 n1 s1 i1 w1 q1 x1 _ < /proc/stat
sleep 1
read -r _ u2 n2 s2 i2 w2 q2 x2 _ < /proc/stat
busy_d=$(( (u2+n2+s2+q2+x2) - (u1+n1+s1+q1+x1) ))
idle_d=$(( (i2+w2) - (i1+w1) ))
total_d=$(( busy_d + idle_d ))
if [ "$total_d" -gt 0 ]; then idle_cores=$(( idle_d * cores / total_d )); else idle_cores=0; fi
# THE INVARIANT, stated because I got it wrong once and a wrong number reads as
# reassuring: the workers consume NWORK of the idle cores we demanded, so the headroom
# left for tmux servers, sshd and the coverage writers is exactly
#
#     spare = need - NWORK
#
# and nothing else. My first comment here said "+1 leaves three", which is 16-13 — the
# number of cores ALLOWED TO BE BUSY with other work. A different quantity entirely, and
# not the one this guard protects: at need=NWORK+1 the harness had ONE spare core.
#
# GATE_SPARE_CORES is therefore the knob that matters, and 2 is a DELIBERATE choice
# rather than the report's budget. The report wants 4 spare, i.e. need=NWORK+4 — on a
# 16-core box at -n 12 that is need=16, a completely idle machine, and this runner
# carries an Android emulator and render jobs. Buying the full 4 means lowering NWORK to
# 10, which is a gate-SPEED decision rather than a threshold one. Flagged, not taken
# unilaterally.
#
# Measured at the OLD threshold (idle_cores=13/16, need=13, emulator on the box): the
# coverage leg took a documented-intermittent rename test RED, and the same sha re-run
# at 14/16 was clean. A guard that passes a run it should have refused is worse than no
# guard, because its green is the one you quote.
GATE_SPARE_CORES=2
need=$(( NWORK + GATE_SPARE_CORES ))
echo "PREP cpu: idle_cores=$idle_cores/$cores need=$need (loadavg1=$load1, for context only)"
if [ "$idle_cores" -lt "$need" ]; then
  echo "PREP BUSY: only $idle_cores of $cores cores are idle, -n $NWORK needs $need. Top consumers:"
  ps -eo pid,pcpu,etimes,user,args --sort=-pcpu 2>/dev/null \
    | awk -v me="$$" 'NR>1 && $1 != me && $0 !~ /pcpu,etimes/ {print}' \
    | head -3 | cut -c1-140 | sed 's/^/  /'
  if [ "$FORCE_LOAD" != "1" ]; then
    echo "PREP: refusing to measure on a busy box (pass --force-load to override)"
    exit 2
  fi
  echo "PREP: --force-load given; the numbers from this run are NOT comparable"
fi
echo "PREP ok $(python3 -V 2>&1) cores=$cores"
PREP
}

say "(a) prepare: push $SHORT, bootstrap, reap"
git -C "$REPO" push -q "${HOST}:.cct-gate/repo.git" "+${SHA}:refs/heads/gate/${SHA}" 2>"$RUNDIR/push.err" || {
  # The bare mirror may not exist yet — create it, then push once more.
  ssh "$HOST" 'mkdir -p ~/.cct-gate && [ -d ~/.cct-gate/repo.git ] || git init -q --bare ~/.cct-gate/repo.git' \
    || die "cannot reach $HOST (see: ssh $HOST)"
  git -C "$REPO" push -q "${HOST}:.cct-gate/repo.git" "+${SHA}:refs/heads/gate/${SHA}" \
    || { cat "$RUNDIR/push.err" >&2; die "push of $SHORT to $HOST failed"; }
}
# A ref is not the objects. `git clone` of a local path copies the object store wholesale,
# so a mirror holding only refs/gate/* still yields a working clone — and would keep doing
# so right up until a gc pruned what nothing points at. Pushing to refs/heads/ and cloning
# --branch is the version that stays true.
ssh "$HOST" "git -C ~/.cct-gate/repo.git cat-file -e ${SHA}^{tree}" \
  || die "objects for $SHORT did not land on $HOST"

{ preamble SHA PINS PINHASH NWORK FORCE_LOAD RUNTAG GATE_CALLER REAP_MIN_AGE LOCK_STALE_SECS; prepare_remote; } \
  | ssh "$HOST" bash -s > "$RUNDIR/prepare.log" 2>&1
PREP_RC=$?
sed 's/^/    /' "$RUNDIR/prepare.log" >&2
# Propagate the runner's code rather than flattening it to 1: BLOCKED (2) means "the box
# is busy, come back", and a caller that retries on 3 must not be told USAGE instead.
if [ "$PREP_RC" -ne 0 ]; then
  say "prepare failed on $HOST (rc=$PREP_RC)"
  exit "$PREP_RC"
fi
CORES="$(sed -n 's/.*cores=\([0-9]*\).*/\1/p' "$RUNDIR/prepare.log" | tail -1)"

# ---------------------------------------------------------------------------------------
# LEGS — each in its OWN clone, so no two share a .git index, and each carries the runner
# environment the three silent-failure modes demand.
# ---------------------------------------------------------------------------------------
leg_remote () {
cat <<'LEG'
set -uo pipefail
G="$HOME/.cct-gate"; LIBS="$G/pylibs"

# Renew the runner lease while this leg lives. touch -c never re-creates a released marker; the
# loop ends with this shell, and its output is closed so it cannot hold the ssh session open.
( while kill -0 $$ 2>/dev/null; do touch -c "$G/active/$RUNTAG"; sleep "${GATE_BEAT_SECS:-60}"; done ) >/dev/null 2>&1 &
beat=$!
trap 'kill "$beat" 2>/dev/null' EXIT

# The clone lives under the gate user's own dir with a fresh name: a fixed path in /tmp belongs to
# whoever makes it first, and two gates on one sha removed each other's clone. Week-old ones
# (--keep, a crashed leg) are removed here, since no reboot clears this dir.
mkdir -p -m 700 "$G/work" || exit 3
find "$G/work" -mindepth 1 -maxdepth 1 -mmin +10080 -exec rm -rf {} + 2>/dev/null
W=$(mktemp -d "$G/work/${SHA:0:12}-$LEG.XXXXXX") || exit 3
git clone -q --no-hardlinks --branch "gate/$SHA" --single-branch "$G/repo.git" "$W" || exit 3
cd "$W" || exit 3
git checkout -q --detach "$SHA" || exit 3
[ "$(git rev-parse HEAD)" = "$SHA" ] || { echo "LEG $LEG: clone is not at $SHA"; exit 3; }

# MANDATORY, both of them, and for different reasons (see the header):
#   PATH       so `#!/usr/bin/env python3` in bin/cct resolves where coverage is importable
#   PYTHONPATH so xdist workers load sitecustomize AND a symlinked python3 under a stripped
#              PATH can still import coverage (conftest.base_env forwards it to every child)
export PATH="$LIBS/bin:$PATH"
export PYTHONPATH="$LIBS:$W"
python3 -m compileall -q cct test scripts >/dev/null 2>&1   # buys back the cold-clone bytecode cost

preflight () {
  # Reproduce each silent-failure mode as a PROBE and refuse to measure if one fires.
  local stub="$W/.preflight-stub"
  rm -rf "$stub"; mkdir -p "$stub"
  ln -s "$(command -v python3)" "$stub/python3"
  # mode 1 + mode 3: a bare symlinked python3, no PATH at all, must still import coverage
  env -i PATH="$stub" PYTHONPATH="$LIBS" "$stub/python3" -c "import coverage" 2>/dev/null \
    || { echo "PREFLIGHT FAIL: a symlinked python3 under a stripped PATH cannot import coverage"; return 1; }
  # mode 2: the subprocess-coverage bootstrap must be importable from the leg tree
  python3 -c "import sitecustomize" 2>/dev/null \
    || { echo "PREFLIGHT FAIL: sitecustomize is not importable — xdist workers will run uninstrumented"; return 1; }
  # mode 4: the plugin set must be the pinned one, not whatever the box has lying around
  local ambient
  ambient=$(python3 - <<'PY'
from importlib.metadata import distributions
pinned = {"pytest-xdist", "pytest-cov"}
extra = sorted({d.metadata["Name"] for d in distributions()
                for ep in d.entry_points if ep.group == "pytest11"} - pinned)
print(",".join(extra))
PY
)
  [ -z "$ambient" ] || echo "PREFLIGHT NOTE: autoloadable plugins beyond the pins: $ambient (autoload is OFF in the Makefile)"
  grep -q 'PYTEST_DISABLE_PLUGIN_AUTOLOAD=1' Makefile \
    || { echo "PREFLIGHT FAIL: the Makefile does not pin the pytest plugin set"; return 1; }
  # mode 5: an ssh CLIENT must be on PATH. IDN-08/IDN-17 invoke `ssh -G` for real -- the bridge
  # gate resolves a host the way ssh will actually connect rather than through DNS -- and without
  # the binary `_host_addrs` returns an empty set, the gate fails as `assert '' == '127.0.0.1'`,
  # and nothing in the failure names the cause. Same family as the three modes above: a
  # stripped-PATH problem that makes a leg measure something other than the code.
  command -v ssh >/dev/null 2>&1 \
    || { echo "PREFLIGHT FAIL: no ssh client on PATH — IDN-08/IDN-17 invoke 'ssh -G' for real"; return 1; }
  echo "PREFLIGHT ok"
}

peak_datafiles () {   # the 5-vs-1124 tell, sampled while the leg runs
  local out="$1" mx=0 n
  while :; do
    n=$(ls .coverage.* 2>/dev/null | wc -l)
    [ "$n" -gt "$mx" ] && { mx=$n; echo "$mx" > "$out"; }
    sleep 0.4
  done
}

# The repeat legs deselect the list here; `make cov` reads it itself (scripts/quarantine.py:
# listed tests run apart, coverage appended), so it cannot buy a coverage hole.
# The node id is the WHOLE line minus its comment: a parametrized id may contain spaces. The
# comment starts at " # <date>", or at a " #" with no "]" after it.
DESELECT=()      # argv for pytest
MAKE_EXTRA=""    # the same, quoted for make's recipe shell ($ doubled for make itself)
dated='^(.*)[[:space:]]#[[:space:]]*[0-9]{4}-[0-9]{2}-[0-9]{2}'
plain='^(.*)[[:space:]]#[^]]*$'
if [ -f test/quarantine.txt ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line#"${line%%[![:space:]]*}"}"
    case "$line" in ''|\#*) continue ;; esac
    if [[ $line =~ $dated ]] || [[ $line =~ $plain ]]; then line="${BASH_REMATCH[1]}"; fi
    line="${line%"${line##*[![:space:]]}"}"
    DESELECT+=(--deselect "$line")
    q=\'; word="$q${line//$q/$q\\$q$q}$q"
    MAKE_EXTRA="$MAKE_EXTRA --deselect ${word//\$/\$\$}"
  done < test/quarantine.txt
fi

pytest_pinned () {   # the Makefile's pinned plugin set, for the legs that do not go through make
  PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest \
    -p xdist.plugin -p xdist.looponfail -p pytest_cov.plugin "$@"
}

started=$(date +%s)
load_start=$(cut -d' ' -f1 /proc/loadavg)
rc=0
case "$LEG" in
  fast)
    make lint format-check type pragma pyz-check; rc=$?
    ;;
  suite)
    make test N="$NWORK" PYTEST_EXTRA="$MAKE_EXTRA"; rc=$?
    ;;
  flake|flakefull)
    # §6 of the report, with the arithmetic: three green full runs bound the suite flake rate
    # at 63 % (95 % conf) — a bound that rules out nothing. The SAME budget spent on the
    # tests the diff actually touched, run 20x, bounds THOSE at 14 % and detects a 10 %
    # per-test flake with 88 % power against 27 % for the ritual.
    if [ "$LEG" = flakefull ]; then
      targets=""
    else
      targets=$(git diff --name-only --diff-filter=d "$BASE" "$SHA" -- 'test/test_*.py' 2>/dev/null | tr '\n' ' ')
      if [ -z "$targets" ]; then
        echo "flake: NOTHING MEASURED — the diff adds or changes no test file"
        rc=0; break_flake=1
      fi
    fi
    if [ "${break_flake:-0}" != "1" ]; then
      red=0
      for i in $(seq 1 "$FLAKEN"); do
        # shellcheck disable=SC2086
        pytest_pinned -q -n "$FLAKEWORKERS" "${DESELECT[@]}" $targets > "$W/flake-$i.log" 2>&1 || {
          red=$((red+1)); echo "flake: iteration $i RED"; grep -E '^FAILED ' "$W/flake-$i.log" | head -5
        }
      done
      echo "flake: ${FLAKEN} iterations over [${targets:-full suite}] red=$red"
      [ "$red" -eq 0 ] || rc=1
      if [ "$LEG" = flakefull ]; then   # the quarantined tests themselves, one pass rate each
        python3 scripts/quarantine.py flake --runs "$FLAKEN" -- env PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
          python3 -m pytest -p xdist.plugin -p xdist.looponfail -p pytest_cov.plugin -q -n "$FLAKEWORKERS" || rc=1
      fi
    fi
    ;;
  coverage)
    preflight || exit 4
    echo 0 > "$W/.peak"
    peak_datafiles "$W/.peak" & watcher=$!
    make cov N="$NWORK" > "$W/cov.log" 2>&1; rc=$?
    kill "$watcher" 2>/dev/null; wait "$watcher" 2>/dev/null
    # SHOW THE ROWS THAT FAILED, not the last 40 lines. `tail` lands on the alphabetical
    # END of the report, which is all 100% rows, and hides the handful that are missing —
    # measured, on this runner: a 99% leg whose diagnostic showed nothing but green rows.
    grep -E '^(cct|test|scripts)/' "$W/cov.log" | grep -v '100%$' | head -20
    tail -12 "$W/cov.log"
    peak=$(cat "$W/.peak"); rows=$(grep -cE '^(cct|test|scripts)/' "$W/cov.log")
    total=$(grep -E '^TOTAL' "$W/cov.log" | tail -1 | awk '{print $NF}')
    echo "COVERAGE peak_datafiles=$peak report_rows=$rows total=$total"
    # ASSERT THE MEASUREMENT, not just the verdict. Every broken configuration in §4.3
    # exited 0 with the instrumentation dead; only these numbers said so.
    if [ "$peak" -lt "$MIN_DF" ]; then
      echo "COVERAGE FAIL: $peak data files (floor $MIN_DF) — subprocess coverage did not run"; rc=4
    fi
    if [ "$rows" -lt "$MIN_ROWS" ]; then
      echo "COVERAGE FAIL: $rows report rows (floor $MIN_ROWS) — the report is not covering the tree"; rc=4
    fi
    if [ "$total" != "100%" ]; then
      echo "COVERAGE FAIL: total=$total, the gate is 100%"; [ "$rc" -eq 0 ] && rc=4
    fi
    ;;
  mutation)
    case "$MUTMODE" in
      all)  python3 _scripts/mutate.py --all  --json "$W/mutation.json"; rc=$? ;;
      diff) python3 _scripts/mutate.py --base "$BASE" --head "$SHA" --json "$W/mutation.json"; rc=$? ;;
      none) echo "mutation: skipped (--mutations none)"; rc=0 ;;
    esac
    ;;
esac
echo "LEG $LEG rc=$rc wall=$(( $(date +%s) - started ))s load=$load_start->$(cut -d' ' -f1 /proc/loadavg)"
if [ "$KEEP" = "1" ]; then echo "LEG $LEG: clone kept in $W"; else rm -rf "$W"; fi
exit "$rc"
LEG
}

run_leg () {
  local leg="$1"
  # shellcheck disable=SC2034  # read indirectly by preamble() via ${!name}
  local LEG="$leg" MIN_DF="$COV_MIN_DATAFILES" MIN_ROWS="$COV_MIN_REPORT_ROWS"
  { preamble SHA LEG NWORK BASE MUTMODE KEEP MIN_DF MIN_ROWS FLAKEN FLAKEWORKERS RUNTAG; leg_remote; } \
    | ssh "$HOST" bash -s > "$RUNDIR/$leg.log" 2>&1
  echo "$?" > "$RUNDIR/$leg.rc"
}

# LEG COMPOSITION, and why the review lane has no `suite` leg. Two -n 12 legs do not fit a
# 16-core box, and the report proved oversubscription does not merely slow a leg down — it
# CHANGES ITS ANSWER (a coverage leg run against a foreign render took 227 s instead of 117 s
# and manufactured two failures that did not reproduce). `make cov` already runs the WHOLE
# suite, instrumented, so a separate suite leg beside it would be the same tests twice,
# fighting each other for the cores. The push lane runs the fast uninstrumented suite; the
# review lane runs the instrumented one and spends the remaining cores on cheap legs.
SEQ=0
FLAKEWORKERS=2
# shellcheck disable=SC2034  # FLAKEWORKERS is read indirectly by preamble()
case "$LANE" in
  push)    LEGS="fast suite" ;;
  review)  LEGS="fast coverage mutation flake" ;;
  nightly) LEGS="fast coverage mutation flakefull"; SEQ=1; MUTMODE=all; FLAKEWORKERS="$NWORK" ;;
esac
if [ "$LANE" != push ]; then
  if [ "$MUTMODE" = diff ] && [ -z "$BASE" ]; then
    # Default the diff base to the first parent: the arms worth running on a gate are the
    # ones this commit could have broken.
    BASE="$(git -C "$REPO" rev-parse --verify "${SHA}^1" 2>/dev/null || echo "")"
    [ -n "$BASE" ] || MUTMODE=none
  fi
  # The leg clones ONE branch. Its history reaches every ANCESTOR of the sha and nothing
  # else, so a --base off that line would fail remotely with a confusing "bad revision"
  # rather than here, where the fix is obvious.
  if [ -n "$BASE" ]; then
    BASE="$(git -C "$REPO" rev-parse --verify "${BASE}^{commit}" 2>/dev/null)" \
      || die "--base does not resolve to a commit"
    git -C "$REPO" merge-base --is-ancestor "$BASE" "$SHA" \
      || die "--base $BASE is not an ancestor of $SHORT — the leg's clone will not contain it"
  fi
fi

if [ "$SEQ" = "1" ]; then
  say "(b..d) legs: $LEGS  (SEQUENTIAL, one clone each — nightly legs are all heavy)"
  for leg in $LEGS; do run_leg "$leg"; done
else
  say "(b..d) legs: $LEGS  (concurrent, one clone each)"
  for leg in $LEGS; do run_leg "$leg" & done
  wait
fi

# ---------------------------------------------------------------------------------------
# COLLECT — the runner never prints a verdict; the dev box renders one.
# ---------------------------------------------------------------------------------------
worst=0
printf '\n' >&2
printf '%-10s %-6s %s\n' LEG RC DETAIL >&2
for leg in $LEGS; do
  rc="$(cat "$RUNDIR/$leg.rc" 2>/dev/null || echo 255)"
  detail="$(grep -E "^(LEG |COVERAGE |PREFLIGHT |mutate: |flake: |QUARANTINE)" "$RUNDIR/$leg.log" 2>/dev/null | tr '\n' ' ' | cut -c1-140)"
  printf '%-10s %-6s %s\n' "$leg" "$rc" "$detail" >&2
  [ "$rc" -gt "$worst" ] && worst="$rc"
done
if [ -n "${CORES:-}" ]; then
  for leg in $LEGS; do
    endload="$(sed -n 's/.*load=[0-9.]*->\([0-9.]*\).*/\1/p' "$RUNDIR/$leg.log" 2>/dev/null | tail -1)"
    [ -n "$endload" ] || continue
    if [ "$(printf '%.0f' "$endload")" -gt "$(( CORES * 2 ))" ]; then
      say "CONTAMINATED: leg '$leg' finished at load $endload on $CORES cores — re-run before believing it"
    fi
  done
fi
printf '\n' >&2
for leg in $LEGS; do
  rc="$(cat "$RUNDIR/$leg.rc" 2>/dev/null || echo 255)"
  [ "$rc" -eq 0 ] && continue
  say "--- $leg (rc=$rc) ---"
  tail -30 "$RUNDIR/$leg.log" >&2
done

if [ "$JSON" = "1" ]; then
  printf '{"sha":"%s","lane":"%s","host":"%s","n":%s,"rc":%s,"legs":{' "$SHA" "$LANE" "$HOST" "$NWORK" "$worst"
  sep=""
  for leg in $LEGS; do
    printf '%s"%s":%s' "$sep" "$leg" "$(cat "$RUNDIR/$leg.rc" 2>/dev/null || echo 255)"
    sep=","
  done
  printf '}}\n'
fi

if [ "$worst" -eq 0 ]; then say "GATE GREEN  $SHORT  lane=$LANE"; else say "GATE RED  $SHORT  lane=$LANE  rc=$worst"; fi
exit "$worst"
