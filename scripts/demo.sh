#!/usr/bin/env bash
# A full cct demo on one machine with the FAKE engine: no account, no model, no network.
#
#   scripts/demo.sh            run it; everything lives in one throwaway folder that is removed at the end
#   scripts/demo.sh --keep     keep the folder and print its path
#   scripts/demo.sh --no-dash  skip the dashboard step
#
# Every step prints what it is about to show. The script sets its own HOME, CCT_DIR and tmux
# socket, so your real ~/.cct, your engines' settings and your tmux server are never touched.
# It stops only the processes it started (its own tmux socket, its own dashboard by pid).
# One thing it cannot move: cct reads your account's own ~/.cct/config (read only) for who the
# human is, on purpose, so that no process can choose that. See docs/DEMO.md.
set -euo pipefail

# Run in a clean environment: nothing of the caller's CCT_*, TMUX* or engine variables may reach
# the demo (it would name the caller's own agent, folders or settings in the output).
if [ -z "${CCT_DEMO_CLEAN:-}" ]; then
  exec env -i PATH="$PATH" HOME="${HOME:-/}" LANG="${LANG:-C.UTF-8}" TERM="${TERM:-xterm-256color}" \
    TMPDIR="${TMPDIR:-/tmp}" PYTHONPATH="${PYTHONPATH:-}" CCT_DEMO_CLEAN=1 bash "$0" "$@"
fi

CCT_NAME=cct # the command name; the only place the demo script spells it

keep=0
dash=1
for a in "$@"; do
  case "$a" in
    --keep) keep=1 ;;
    --no-dash) dash=0 ;;
    -h | --help)
      sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "demo.sh: unknown option $a" >&2
      exit 2
      ;;
  esac
done

here=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
for need in python3 tmux curl; do
  command -v "$need" >/dev/null || {
    echo "demo.sh: $need is required" >&2
    exit 1
  }
done
[ -x "$here/test/dummy-engine/dummy-engine" ] || {
  echo "demo.sh: the fake engine test/dummy-engine/dummy-engine is missing (run from a checkout)" >&2
  exit 1
}

base=${TMPDIR:-/tmp}
[ "${#base}" -le 24 ] || base=/tmp # a long path would not fit a Unix socket name (about 100 bytes)
D=$(mktemp -d "$base/cct-demo.XXXXXXXX")
sock="cctdemo-$$"
dash_pid=""

# Everything cct reads or writes is inside $D.
export HOME="$D/home" CCT_DIR="$D/cct" CCT_ROOT="$D/agent" CCT_PROFILE="$D/cct/config"
export CCT_CLAUDE_DIR="$D/claude" CCT_CODEX_DIR="$D/codex" CCT_OPENCODE_DIR="$D/opencode"
export CCT_TRANSCRIPTS_DEST="$D/transcript-backups" CCT_HANDOFF_ROOT="$D/handoff"
export CCT_ORG_STATE_GLOB="$D/org-state/*" # no cell of this host is looked at
export CCT_TMUX_SOCKET="$sock" TMUX_TMPDIR="$D/tmux" CCT_ALLOW_TOPDIR=1
export CCT_ENGINE_CMD_DUMMY="$here/test/dummy-engine/dummy-engine"
export DUMMY_STATE_DIR="$D/dummy-state" DUMMY_CLAUDE_DIR="$D/claude"
export CCT_MCP_DEFAULT=off CCT_OUTBOX_RETRY=0 CCT_READY_TIMEOUT=20
export TERM=xterm-256color LANG="${LANG:-C.UTF-8}" PYTHONDONTWRITEBYTECODE=1
unset TMUX CCT_HUMAN
mkdir -p "$HOME" "$TMUX_TMPDIR" "$D/agent/demo" "$D/agent/sandbox"
chmod 700 "$TMUX_TMPDIR"

cct() { python3 "$here/bin/cct" "$@"; }

cleanup() {
  status=$?
  if [ -n "$dash_pid" ] && kill -0 "$dash_pid" 2>/dev/null; then
    kill "$dash_pid" 2>/dev/null || true
  fi
  tmux -L "$sock" kill-server 2>/dev/null || true # our own socket only
  if [ "$keep" = 1 ]; then
    echo "kept: $D"
  else
    case "$D" in "$base"/cct-demo.*) rm -rf -- "$D" ;; esac
  fi
  [ "$status" = 0 ] && echo "demo finished: nothing is left outside $D" || echo "demo FAILED (rc $status)" >&2
  exit "$status"
}
trap cleanup EXIT

step() { printf '\n== %s\n   %s\n' "$1" "$2"; }
run() {
  printf '$ %s %s\n' "$CCT_NAME" "$*"
  cct "$@"
}

step "1. Check this machine" "read-only: python, tmux and the state folder (writes nothing)"
run doctor || true

step "2. First-run setup" "writes one profile file inside the throwaway folder"
run init --human you --root "$D/agent" --yes

step "3. Start two agents" "named sessions in tmux, running the fake engine"
cd "$D/agent/demo"
run alice --new --detach --engine dummy
run bob --new --detach --engine dummy

step "4. List them" "live agents, by name"
run ls

step "5. Send a message" "you are told whether it landed"
run send --from you alice "hello alice, please say hi to bob"

step "6. Agents talk to each other" "alice sends to bob with the same verb"
run send --from alice bob "hi from alice"

step "7. Look without touching" "read-only tail of bob's conversation"
run peek bob 8 || true

if [ "$dash" = 1 ] && [ -f "$here/dash/app.py" ]; then
  step "8. The dashboard" "optional, local, no login: started on loopback, asked once, stopped"
  port=$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
  CCT_DASH_BIND=1 CCT_DASH_PORT="$port" python3 "$here/dash/app.py" >"$D/dash.log" 2>&1 &
  dash_pid=$!
  ok=0
  for _ in $(seq 1 60); do
    if curl -fsS -o /dev/null "http://127.0.0.1:$port/api/sessions" 2>/dev/null; then
      ok=1
      break
    fi
    sleep 0.5
  done
  if [ "$ok" = 1 ]; then
    echo "$ curl http://127.0.0.1:$port/api/sessions   # names the dashboard sees:"
    curl -fsS "http://127.0.0.1:$port/api/sessions" |
      python3 -c 'import json,sys; d=json.load(sys.stdin); print(" ", ", ".join(sorted(r["name"] for r in d.get("rows", []))))'
  else
    echo "   the dashboard did not answer in 30 s (see $D/dash.log); continuing"
  fi
  kill "$dash_pid" 2>/dev/null || true
  wait "$dash_pid" 2>/dev/null || true
  dash_pid=""
fi

step "9. Stop one agent" "the session is stopped, the conversation is kept"
run kill bob
for _ in $(seq 1 40); do # the stop is carried out in the background: wait for it
  cct ls --names 2>/dev/null | grep -qx bob || break
  sleep 0.5
done
run ls

step "10. Wake it with a message" "a send to a stopped agent resumes its conversation"
run send --from you bob "welcome back"
run ls
