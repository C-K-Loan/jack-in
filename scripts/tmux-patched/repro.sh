#!/usr/bin/env bash
# Repro of the tmux 3.4 control-mode race (incident 2026-12-18, upstream #4980) on a private
# '-L repro-<pid>' socket. Two loops attach a `tmux -C` client and detach it ~20/s each, while
# SIGSTOP/SIGCONT bursts on that server batch the identify messages so one client is half-identified
# when another detaches. A stock 3.4 server segfaults within seconds; the patched build survives.
#
#   scripts/tmux-patched/repro.sh [TMUX_BIN] [SECONDS]      (SECONDS: default 60, at most 120)
#
# TMUX_BIN defaults to $CCT_TMUX_BIN, else `tmux`. Exit 0: the server survived the whole run;
# 1: it crashed; 2: usage or setup error. Touches only its own socket; never the default server.
set -uo pipefail

TMUX_BIN="${1:-${CCT_TMUX_BIN:-tmux}}"
DURATION="${2:-60}"
if [[ "$DURATION" =~ ^[0-9]+$ ]] && ((DURATION >= 1 && DURATION <= 120)); then :; else
    echo "repro.sh: SECONDS must be 1..120" >&2
    exit 2
fi
if [[ -z "${REPRO_PINNED:-}" ]]; then  # re-exec once under the CPU guard
    export REPRO_PINNED=1
    exec taskset -c 4-7,12-15 nice -n 10 "$0" "$TMUX_BIN" "$DURATION"
fi
command -v "$TMUX_BIN" >/dev/null 2>&1 || { echo "repro.sh: no such tmux: $TMUX_BIN" >&2; exit 2; }

unset TMUX TMUX_PANE
SOCK="repro-$$"
T() { "$TMUX_BIN" -L "$SOCK" -f /dev/null "$@"; }
echo "repro.sh: $("$TMUX_BIN" -V) socket=$SOCK duration=${DURATION}s"

pids=()
cleanup() {
    for p in "${pids[@]}"; do kill "$p" 2>/dev/null; done
    [[ -n "${SERVER_PID:-}" ]] && kill -CONT "$SERVER_PID" 2>/dev/null
    T kill-server >/dev/null 2>&1
    rm -f "${TMUX_TMPDIR:-/tmp}/tmux-$(id -u)/$SOCK"  # a crashed server leaves its socket file
    wait 2>/dev/null
}
trap cleanup EXIT

T new-session -d -s s || { echo "repro.sh: cannot start the sandbox server" >&2; exit 2; }
SERVER_PID="$(T display-message -p '#{pid}')"
[[ "$SERVER_PID" =~ ^[0-9]+$ ]] || { echo "repro.sh: no server pid" >&2; exit 2; }
END=$((SECONDS + DURATION))
alive() { kill -0 "$SERVER_PID" 2>/dev/null; }

attach_loop() {  # one control client per iteration: attach, then detach it
    while ((SECONDS < END)) && alive; do
        printf 'detach-client\n' | timeout 5 "$TMUX_BIN" -L "$SOCK" -f /dev/null -C attach -t s >/dev/null 2>&1
        sleep 0.05
    done
}
stop_loop() {  # SIGSTOP/SIGCONT bursts so identify messages arrive batched
    while ((SECONDS < END)) && alive; do
        kill -STOP "$SERVER_PID" 2>/dev/null
        sleep 0.03
        kill -CONT "$SERVER_PID" 2>/dev/null
        sleep 0.2
    done
}
attach_loop & pids+=($!)
attach_loop & pids+=($!)
stop_loop & pids+=($!)
while ((SECONDS < END)) && alive; do sleep 0.2; done

kill -CONT "$SERVER_PID" 2>/dev/null
sleep 0.5
if alive && T has-session -t s 2>/dev/null; then
    echo "repro.sh: SURVIVED ${DURATION}s (server pid $SERVER_PID)"
    exit 0
fi
echo "repro.sh: CRASHED (server pid $SERVER_PID died)"
exit 1
