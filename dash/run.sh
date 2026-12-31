#!/bin/sh
# Start cct-dash in the background on 127.0.0.1:${CCT_DASH_PORT:-8765}, replacing the one this
# script started from this folder before. Any other program on the port is left alone (exit 1), and
# success is reported only once the new dash answers there. Log: ${CCT_DIR:-~/.cct}/dash.log.
set -u
cd "$(dirname "$0")" || exit 1
here=$(pwd -P)
P=${CCT_DASH_PORT:-8765}
LOG=${CCT_DIR:-$HOME/.cct}/dash.log

listeners() { ss -ltnpH "sport = :$P" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u; }
answers() {
    python3 -c 'import socket, sys; socket.create_connection(("127.0.0.1", int(sys.argv[1])), 1)' \
        "$P" 2>/dev/null
}

for pid in $(listeners); do
    args=$(ps -o args= -p "$pid")
    if [ "$args" != "python3 app.py" ] || [ "$(readlink "/proc/$pid/cwd")" != "$here" ]; then
        echo "run.sh: port $P is used by pid $pid ($args), not by a dash started from $here;" \
            "stop it yourself or set CCT_DASH_PORT" >&2
        exit 1
    fi
    kill "$pid"
done
n=0
while answers; do
    n=$((n + 1))
    [ "$n" -le 100 ] || { echo "run.sh: port $P is still in use" >&2; exit 1; }
    sleep 0.1
done

(umask 077 && mkdir -p "$(dirname "$LOG")" && : >"$LOG" && chmod 600 "$LOG") || exit 1
setsid nohup python3 app.py >"$LOG" 2>&1 </dev/null &
new=$!
n=0
until answers; do
    n=$((n + 1))
    if ! kill -0 "$new" 2>/dev/null || [ "$n" -gt 300 ]; then
        echo "run.sh: cct-dash did not start on port $P; the end of $LOG:" >&2
        tail -n 15 "$LOG" >&2
        exit 1
    fi
    sleep 0.1
done
echo "cct-dash on http://127.0.0.1:$P (pid $new, log $LOG)"
