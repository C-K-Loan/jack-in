#!/usr/bin/env bash
# Sourced by prepush.sh: mypy through the dmypy daemon without leaking it. Every dev worktree used to leave a
# ~200 MB daemon behind forever (233 of them held 47.5 GB). Now the daemon (a) exits by itself after
# PREPUSH_DMYPY_TIMEOUT idle seconds (default 1800: repeated runs in one session still hit the warm daemon)
# and (b) is stopped by the EXIT trap when this run started it. PREPUSH_KEEP_DMYPY=1 keeps it for the
# idle timeout. A daemon that was already running (not ours) is never stopped.
DMYPY_SF=${DMYPY_SF:-.dmypy.json}
DMYPY_STARTED=0
prepush_dmypy_stop() {
  if [ "$DMYPY_STARTED" = 1 ] && [ -z "${PREPUSH_KEEP_DMYPY:-}" ]; then
    dmypy --status-file "$DMYPY_SF" stop >/dev/null 2>&1 || true
  fi
  DMYPY_STARTED=0
  [ -z "${MYPY_OUT:-}" ] || rm -f "$MYPY_OUT"  # prepush.sh's mypy output, on every way out
}
# prepush_mypy <outfile>: runs mypy, output into <outfile>, returns mypy's rc.
prepush_mypy() {
  if command -v dmypy >/dev/null 2>&1; then
    dmypy --status-file "$DMYPY_SF" status >/dev/null 2>&1 || DMYPY_STARTED=1
    dmypy --status-file "$DMYPY_SF" run --timeout "${PREPUSH_DMYPY_TIMEOUT:-1800}" -- >"$1" 2>&1
  else
    python3 -m mypy >"$1" 2>&1
  fi
}
trap prepush_dmypy_stop EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
