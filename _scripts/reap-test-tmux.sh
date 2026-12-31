#!/usr/bin/env bash
# reap-test-tmux.sh: find (and, with --kill, stop) ORPHANED test tmux servers; list leftover sandbox dirs.
#
# A pytest run that is killed mid-test (gate timeout, SIGKILL) never reaches its session-end sweep, so
# its `tmux -L cct-test-<runid>-<n>` servers live on forever with parent pid 1 (found 2026-12-08: three,
# 5 and 10 days old). Run by hand between trains, DRY RUN FIRST:
#     _scripts/reap-test-tmux.sh            # report only (default)
#     _scripts/reap-test-tmux.sh --kill     # SIGTERM exactly the listed pids, nothing by pattern
# A server is an orphan only when ALL hold: its command is `tmux -L cct-test-<6 hex>-<n>`, its parent
# is pid 1, it is older than REAP_MIN_AGE seconds (default 7200), and its run is not alive: no file under
# /tmp/cctt-sandbox-<runid>-* was modified within that same age (a live run writes constantly; the
# runid is minted per pytest process and is in no pytest argv, so file activity is the evidence; the
# sandbox root's own mtime is that evidence: a live run adds a dir to it for every test).
# Leftover sandbox dirs (idle for that long) are only LISTED: nothing is deleted here.
set -uo pipefail
MIN_AGE=${REAP_MIN_AGE:-7200}
TMPD=${REAP_TMPDIR:-/tmp}   # where the sandboxes live (the tests point it elsewhere)
KILL=0
case "${1:-}" in
  "") ;;
  --kill) KILL=1 ;;
  *) echo "usage: $0 [--kill]" >&2; exit 2 ;;
esac
MIN_MIN=$(( (MIN_AGE + 59) / 60 ))
found=0 killed=0
# sandbox roots changed within the window: a live run makes a new t<NNN> dir in its root for every test,
# which moves the root's own mtime (looking deeper took minutes over 1800+ dirs of thousands of files)
ACTIVE=$(find "$TMPD" -maxdepth 1 -name 'cctt-sandbox-*' -type d -mmin "-$MIN_MIN" 2>/dev/null | sort)
echo "reap-test-tmux: $([ $KILL = 1 ] && echo KILL || echo DRY RUN), orphan = ppid 1, older than ${MIN_AGE}s, run idle"
while read -r pid ppid age args; do
  [[ "$args" =~ ^(/usr/bin/)?tmux\ -L\ cct-test-([0-9a-f]{6})-[0-9]+\  ]] || continue
  run=${BASH_REMATCH[2]}
  sock=$(printf '%s' "$args" | awk '{print $3}')
  [ "$ppid" = 1 ] || { echo "  keep  $pid $sock: parent $ppid (a live run owns it)"; continue; }
  [ "$age" -ge "$MIN_AGE" ] || { echo "  keep  $pid $sock: only ${age}s old"; continue; }
  if grep -q "^$TMPD/cctt-sandbox-$run-" <<<"$ACTIVE"; then
    echo "  keep  $pid $sock: its sandbox was written within ${MIN_MIN} min (run alive)"; continue
  fi
  found=$((found + 1))
  if [ "$KILL" = 1 ]; then
    if kill -TERM "$pid" 2>/dev/null; then killed=$((killed + 1)); echo "  KILLED $pid $sock (age ${age}s, run $run)"
    else echo "  FAILED $pid $sock (could not signal)"; fi
  else
    echo "  WOULD KILL $pid $sock (age ${age}s, run $run)"
  fi
done < <(ps -u "$(id -u)" -o pid=,ppid=,etimes=,args= 2>/dev/null)
echo "reap-test-tmux: $found orphan server(s), $killed killed"
dirs=0
echo "leftover sandbox dirs (idle > ${MIN_MIN} min; LISTED ONLY, nothing is deleted):"
while read -r mtime d; do
  grep -qxF "$d" <<<"$ACTIVE" && continue
  dirs=$((dirs + 1))
  [ "$dirs" -le "${REAP_LIST_MAX:-50}" ] && echo "  $d  ($(( ( $(date +%s) - ${mtime%.*} ) / 3600 )) h since its top level changed)"
done < <(find "$TMPD" -maxdepth 1 -name 'cctt-sandbox-*' -type d -printf '%T@ %p\n' | sort -n)
echo "reap-test-tmux: $dirs leftover sandbox dir(s) in total (first ${REAP_LIST_MAX:-50} shown)"
