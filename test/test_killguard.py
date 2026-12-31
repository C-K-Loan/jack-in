"""KILLGUARD: refuse kills of pid 1, systemd --user, tmux servers, cct-daemon/dash.

P1 guard (2026-12-21): an agent's `kill $ppid` hit the user's systemd --user manager and
took the whole fleet down. This file pins the command analysis (a matrix of command
strings incl. the exact incident form and every review repro), the protected-pid
resolution (fake /proc and systemctl), the generated PreToolUse hook, the settings
splice, and the guard's own behaviour in the cct kill paths.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cct import killguard as K
from cct import secretprov
from cct.config import Config

# a fake fleet on a fake host: the protected five, and two ordinary processes
SYSTEMD = (500, "systemd", ["/usr/lib/systemd/systemd", "--user"], 500)
TMUX = (600, "tmux: server", ["/usr/bin/tmux", "new-session", "-d", "-s", "host-a"], 600)
TEST_TMUX = (601, "tmux: server", ["/usr/bin/tmux", "-L", "cct-test-a1b2c3", "new-session"], 601)
DAEMON = (700, "python3", ["python3", "/opt/cct/bin/cct", "daemon"], 700)
DASH = (800, "python3", ["/usr/bin/python3", "/opt/cct/dash/app.py"], 800)
WORKER = (900, "python3", ["python3", "/home/user/worker.py"], 900)
LOG = (901, "sh", ["/bin/sh", "/home/user/tail.sh"], 901)
PROCS = [SYSTEMD, TMUX, TEST_TMUX, DAEMON, DASH, WORKER, LOG]

REASONS = {
    1: "pid 1 (init)",
    SYSTEMD[0]: "the user's systemd --user manager",
    TMUX[0]: "a tmux server (the default socket) hosting live agent sessions",
    TEST_TMUX[0]: "a tmux server (cct-test-a1b2c3) hosting live agent sessions",
    DAEMON[0]: "cct-daemon",
    DASH[0]: "the cct dash (the fleet dashboard)",
}


def protected_map(include_test_tmux: bool = True) -> dict[int, K.Protected]:
    out = {1: K.Protected(1, REASONS[1], "")}
    for pid, comm, argv, pgid in PROCS:
        if pid in REASONS and (include_test_tmux or pid != TEST_TMUX[0]):
            units = frozenset({"user@1000.service", "cct-dash.service"} if pid == DASH[0] else ())
            out[pid] = K.Protected(pid, REASONS[pid], comm, list(argv), pgid, units)
    return out


# ── the command matrix ────────────────────────────────────────────────────────

REFUSE = [  # (command, a substring the refusal must name)
    # the exact incident form: a parent pid computed at run time
    ("pp=$(ps -o ppid= -p $w); kill $pp", "PARENT pid"),
    ("kill $PPID", "PARENT pid"),
    ("kill ${PPID}", "PARENT pid"),
    ("kill $(ps -o ppid= -p 123)", "PARENT pid"),
    ("kill `ps -o ppid= -p $$`", "PARENT pid"),
    ("ps -o ppid= -p $w | xargs kill", "PARENT pid"),
    ("kill -9 -1", "'-1' signals EVERY process"),
    ("kill -- -1", "'-1' signals EVERY process"),
    ("kill -9 1", "pid 1 is pid 1 (init)"),
    ("kill 500", "pid 500 is the user's systemd --user manager"),
    ("kill 600", "tmux server"),
    ("kill 700 800", "cct-daemon"),
    ("kill -s KILL 600", "tmux server"),
    ("kill -n 9 500", "systemd --user manager"),
    ("kill -9 -600", "process group of a tmux server"),
    ("x=500; kill $x", "systemd --user manager"),
    ("x=-1; kill $x", "'-1' signals EVERY process"),
    ("pkill -f tmux", "by pattern"),
    ("pkill tmux", "by pattern"),
    ("pkill -x systemd", "by pattern"),
    ("pkill -i SYSTEMD", "by pattern"),
    ("pkill -f dash/app.py", "by pattern"),
    ("pkill -P 500", "by pattern"),
    ("pkill --parent 600", "by pattern"),
    ("killall systemd", "by pattern"),
    ("killall -- systemd", "by pattern"),
    ("killall -I SYSTEMD", "by pattern"),
    ("killall -r 'tm.*'", "by pattern"),
    ("killall -r 'pyth.*'", "by pattern"),
    ("systemctl --user exit", "'exit' stops the user session"),
    ("systemctl --user start exit.target", "'exit' stops the user session"),
    ("loginctl terminate-user 1000", "ends the whole user session"),
    ("loginctl kill-user 1000", "ends the whole user session"),
    ("tmux kill-server", "tmux kill-server takes down"),
    ("tmux -L cct-test-a1b2c3 kill-server", "tmux kill-server takes down"),
    ("tmux kill-session -a", "kills EVERY session"),
    ("tmux kill-session --all", "kills EVERY session"),
    ("sudo kill 600", "tmux server"),
    ("sudo -u root kill 600", "tmux server"),
    ("env FOO=1 kill 600", "tmux server"),
    ("env -u TMUX kill -9 500", "systemd --user manager"),
    ("timeout 5 kill 600", "tmux server"),
    ("timeout --kill-after=1 5 kill 600", "tmux server"),
    ("nice -n 19 pkill -f systemd", "by pattern"),
    ("nohup kill -9 500 &", "systemd --user manager"),
    ("(kill -9 500)", "systemd --user manager"),
    ("bash -c 'kill -9 1'", "pid 1 is pid 1 (init)"),
    ("sh -c 'pkill -f tmux'", "by pattern"),
    ("echo ok; kill 500; echo bye", "systemd --user manager"),
    ("true && kill 500", "systemd --user manager"),
    ("true || kill 500", "systemd --user manager"),
    ("kill 500\nkill 600", "systemd --user manager"),
    ("kill 'unterminated \" quote", "could not parse"),  # unparseable + a kill word
    # review r1 MUST 1: every command position is analysed
    ("eval 'kill -9 1'", "pid 1 is pid 1 (init)"),
    ('eval "kill 600"', "tmux server"),
    ("eval 'pkill -f tmux'", "by pattern"),
    ("if true; then kill -9 500; fi", "systemd --user manager"),
    ("while true; do kill -9 600; done", "tmux server"),
    ("until false; do kill 500; done", "systemd --user manager"),
    ("for p in 500; do kill -9 $p; done", "systemd --user manager"),
    ("for p in $(pgrep -f dash); do kill -9 $p; done", "by pattern"),
    ("f() { kill -9 800; }; f", "the cct dash"),
    ("{ kill -9 500; }", "systemd --user manager"),
    ("case x in y) kill -9 500;; esac", "systemd --user manager"),
    ("ps aux | grep systemd | awk '{print $2}' | xargs kill -9", "cannot be checked"),
    ("ps -o ppid= -p $w | xargs sh -c 'kill -9 $1' _", "PARENT pid"),
    # review r1 MUST 2: kill 0 agrees with the cct-side guard
    ("kill 0", "pid 0 signals the caller's whole process group"),
    ("kill -9 0", "pid 0 signals the caller's whole process group"),
    ("kill -TERM 0", "pid 0 signals the caller's whole process group"),
    # review r1 MUST 3: a heredoc fed to a shell IS a script
    ("bash <<'EOF'\nkill -9 500\nEOF", "systemd --user manager"),
    ("bash <<EOF\nkill -9 500\nEOF", "systemd --user manager"),
    ("sh <<'EOF'\npkill -f tmux\nEOF", "by pattern"),
    # review r1 SHOULD 5: env value forms
    ("env -S 'kill 600'", "tmux server"),
    ("env --split-string=kill 600", "tmux server"),
    ("env x=500 kill $x", "systemd --user manager"),
    # review r1 SHOULD 6: shell expansions that may yield a protected pid
    ("kill ${x:-500}", "systemd --user manager"),
    ("kill ${x-600}", "tmux server"),
    ("kill ${x=700}", "cct-daemon"),
    ("kill $((500))", "systemd --user manager"),
    ("kill $((500+0))", "systemd --user manager"),  # computed, then checked
    ("kill $(</tmp/pp)", "cannot resolve"),
    ("kill ${x:?needpid}", "cannot resolve"),
    # review r1 SHOULD 11: xargs running a shell payload
    ("pgrep -f dash | xargs sh -c 'kill -9 $1' _", "cannot be checked"),
    ("pgrep -f worker | xargs sh -c 'kill -9 500' _", "systemd --user manager"),
    ("cat <<EOF\nkill -9 500", "could not parse"),  # an unterminated heredoc body
    ("bash -c 'kill \"x'", "could not parse"),  # the payload itself is unparseable
    # review r1 NIT 12/13: deeper nesting and brace expansion
    ('bash -c \'bash -c "bash -c \\"kill -9 1\\""\'', "pid 1 is pid 1 (init)"),
    ("{kill,ps} 600", "tmux server"),
    ("kill {500,600}", "systemd --user manager"),
    # nothing in the command lifts a refusal: the old override comment is ignored
    ("echo '# cct-allow-kill'; kill 600", "tmux server"),
    ("kill -9 600 # cct-allow-kill dev restart of the fleet server", "tmux server"),
    ("pp=$(ps -o ppid= -p $w); kill $pp # cct-allow-kill stale wrapper parent", "PARENT pid"),
    ("kill -9 -1 # cct-allow-kill sandbox teardown", "EVERY process"),
    ("bash -c 'kill 500 # cct-allow-kill x'", "systemd --user manager"),
    # review r2 MUST 1: any pipe/xargs-fed kill whose pids are not literal is refused;
    # the producer is never run or emulated, whatever its pids are
    ("ps aux | grep systemd | awk '{ print $2 }' | xargs kill -9", "cannot be checked"),
    ("ps aux | grep systemd | xargs kill -9", "cannot be checked"),
    ("pgrep -f worker | xargs kill -9", "cannot be checked"),
    ("ps aux | grep worker | awk '{print $2}' | xargs kill -9", "cannot be checked"),
    ("pgrep -f worker | xargs -n 2 kill", "cannot be checked"),
    ("printf '500\\n' | xargs kill -9", "cannot be checked"),
    ("echo x | kill $p", "cannot be checked"),
    ("ps -o ppid= -p $w | kill $p", "PARENT pid"),  # the ppid producer guards kill itself
    # review r2 MUST 2: kills in if/elif/while/until CONDITIONS
    ("if kill -9 500; then echo y; fi", "systemd --user manager"),
    ("if kill $(pgrep -f dash); then echo y; fi", "by pattern"),
    ("if true; then :; elif kill -9 500; then :; fi", "systemd --user manager"),
    ("while kill -9 600; do sleep 1; done", "tmux server"),
    ("until kill -9 500; do sleep 1; done", "systemd --user manager"),
    # review r2 SHOULD 4: $(...)/backtick interiors are commands bash executes
    ("echo $(kill -9 500)", "systemd --user manager"),
    ("x=$(kill -9 500)", "systemd --user manager"),
    ("eval $(echo kill 600)", "command substitution"),
    ("eval `echo kill 600`", "command substitution"),
    # review r2 SHOULD 5: the line tail after <<term is parsed; heredoc-via-pipe is live
    ("cat <<EOF | xargs kill\n800\nEOF", "cannot be checked"),
    ("cat <<'EOF' | bash\nkill -9 500\nEOF", "systemd --user manager"),
    # review r2 SHOULD 6: runner prefixes beyond the r1 table
    ("time kill -9 500", "systemd --user manager"),
    ("watch kill -9 500", "systemd --user manager"),
    ("watch -n1 kill -9 500", "systemd --user manager"),
    ("watch -n 1 kill -9 500", "systemd --user manager"),
    ("strace kill -9 500", "systemd --user manager"),
    ("parallel kill -9 500", "systemd --user manager"),
    ("pgrep -f dash | parallel kill", "cannot be checked"),
    ("parallel killall systemd", "by pattern"),
    # review r2 SHOULD 7: xargs reading pids from a file or redirect
    ("xargs -a /tmp/pids kill -9", "cannot be checked"),
    ("xargs kill -9 < /tmp/pids", "cannot be checked"),
    ("xargs --arg-file /tmp/pids kill", "cannot be checked"),
    # review r2 SHOULD 8: {} and $0 payloads are the fed pids too
    ("pgrep -f dash | xargs -I{} sh -c 'kill -9 {}'", "cannot be checked"),
    ("pgrep -f dash | xargs sh -c 'kill -9 $0' _", "cannot be checked"),
    # review r2 SHOULD 9: backslash-newline continuations are normalized first
    ("ki\\\nll -9 500", "systemd --user manager"),
    ("p\\\nkill -f dash", "by pattern"),
    # review r2 SHOULD 10/11: positionals are never literal; ANSI-C $'...' quoting
    ("f(){ kill $1; }; f 500", "cannot resolve"),
    ("f(){ kill -9 $1; }; f 500", "cannot resolve"),
    ("for p in $@; do kill -9 $p; done", "cannot resolve"),
    ("kill $1", "cannot resolve"),
    ("xargs sh -c 'kill -9 $1' _", "cannot resolve"),
    ("bash -c $'kill -9 500'", "systemd --user manager"),
    ("eval $'kill 1'", "pid 1 is pid 1 (init)"),
    ("kill $'500'", "systemd --user manager"),
    # review r2 NIT 13: every for-header value is bound, not just the first
    ("for p in 900 500; do kill -9 $p; done", "systemd --user manager"),
    ("for p in 500 900; do kill -9 $p; done", "systemd --user manager"),
    # review r3 MUST 1: killall/pkill -x name the server by its title token
    ("killall tmux", "by pattern"),
    ("killall -I tmux", "by pattern"),
    ("sudo killall tmux", "by pattern"),
    ("pkill -x tmux", "by pattern"),
    # review r3 MUST 2b: pipe-fed while-read loops are fed consumers
    ("echo 500 | while read p; do kill $p; done", "cannot resolve"),
    ("ps aux | while read -r p; do kill -9 $p; done", "cannot resolve"),
    # review r3 SHOULD 4: killall5 signals every same-uid process
    ("killall5", "signals EVERY process"),
    ("killall5 -9", "signals EVERY process"),
    ("sudo killall5 -9", "signals EVERY process"),
    # review r3 SHOULD 3: attached arg-file spellings are fed too
    ("xargs -a/tmp/pids kill -9", "cannot be checked"),
    ("xargs --arg-file=/tmp/pids kill -9", "cannot be checked"),
    ("xargs kill -9 </tmp/pids", "cannot be checked"),
    # review r3 SHOULD 5: a var read from an input file is unresolvable
    ("read p < /tmp/pids; kill $p", "cannot resolve"),
    ("read p </tmp/pids; kill $p", "cannot resolve"),
    # review r3 SHOULD 6: for-header values get the substitution scan, and a
    # runner prefix before the header still binds the loop var
    ("for x in $(kill -9 500); do :; done", "systemd --user manager"),
    ("time for p in 500; do kill -9 $p; done", "systemd --user manager"),
    # review r3 NIT 7: bare xargs kill reads stdin at run time; NIT 8: a heredoc
    # body of nothing but pid lines counts as literal targets
    ("xargs kill", "cannot be checked"),
    ("xargs kill <<EOF\n500\nEOF", "pid 500 is the user's systemd --user manager"),
    ("xargs kill <<EOF\nsystemd\nEOF", "cannot be checked"),  # a non-pid body line: fed
    # review r4 SHOULD: a redirect on the loop's closing keyword feeds every read
    ("while read p; do kill $p; done < /tmp/pids", "cannot resolve"),
    ("while read p; do kill -9 $p; done </tmp/pids", "cannot resolve"),
    ("while read p; do kill $p; done < <(ps aux)", "cannot resolve"),
    ("while read p; do kill $p; done <<EOF\n500\nEOF", "cannot resolve"),
    ("{ read p; kill $p; } < /tmp/pids", "cannot resolve"),
    # review r4 nits: the read's own redirect names only its vars; here-strings
    # feed reads; a spaced $( < f ) is the same file read
    ("f=500; read p < f; kill $f", "systemd --user manager"),
    ("while read p <<< '900'; do kill $p; done", "cannot resolve"),
    ("kill $( < /tmp/pids )", "cannot resolve"),
]
ALLOW = [
    "kill 900",  # an ordinary child: never a false refusal
    "kill -1 900",  # -1 here is the SIGHUP signal, not the broadcast pid
    "kill -0 900",  # and -0 is the liveness signal, not pid 0
    "kill -9 -499",  # a process group nothing protected lives in
    "kill -s TERM 900 901",
    "kill -- -901",
    "kill $$",
    "kill $!",
    "pp=900; kill $pp",
    "xargs kill 900",  # no input, literal pids only: checked normally
    "xargs rm -rf /tmp/junk",
    "kill -1",
    "ls -la",
    "echo kill the process",
    "echo 'kill -9 1' > /home/user/notes.txt",
    "echo kill-server from the docs",
    "grep -r kill /etc",
    "systemctl start nginx",
    "systemctl --user list-units",
    "loginctl list-sessions",
    "tmux ls",
    "tmux kill-session -t mysession",
    "tmux attach -t mysession",
    "sudo systemctl restart nginx",
    "bash -c 'kill 900'",
    "bash -c 'bash -c \"kill 900\"'",
    "bash /home/user/run.sh",
    "timeout 5 ./run.sh",
    "env FOO=1 ./run.sh",
    "echo hello # cct-allow-kill not needed",
    "echo '# cct-allow-kill'; kill 900",  # a QUOTED token never disarms the guard
    # review r1 MUST 3: heredoc bodies are data, not commands
    "cat > s.sh <<'EOF'\nkill -9 500\nEOF",
    "cat > s.sh <<'EOF'\nkill -9 900\nEOF",
    "cat > s.sh <<'EOF'\npkill -f worker\nEOF",
    "cat <<'EOF'\nkill 'x\nEOF",  # an unbalanced quote inside a heredoc body
    "cat <<-'EOF'\n\tkill -9 500\n\tEOF",
    "tee f >/dev/null <<EOF\nkill -9 500\nEOF",
    "cat <<EOF",  # unterminated heredoc without a kill word
    # review r1 SHOULD 5/6: benign forms of the same families
    "env -u X kill 900",
    "env y=900 kill $y",
    "eval 'kill 900'",
    "x=; kill ${x:-900}",
    "kill $((900))",
    "kill $((900+1))",  # 901: computed, then checked
    "kill $((900+5*2))",
    "{ps,lx} 900",
    "kill {900,901}",
    # control keywords with an ordinary kill in the body
    "if true; then kill -9 900; fi",
    "for p in 900; do kill -9 $p; done",
    "pgrep -f worker | xargs sh -c 'kill 900' _",  # payload ok, no positional targets
    "xargs",  # xargs with no command at all
    "systemctl exit",  # without --user an exit is not the user session's
    "systemctl --user daemon-reload; echo exit",  # --user without an exit verb
    "xargs; kill 900",  # xargs with no command at all
    "kill 900; xargs rm -rf /tmp/junk",  # xargs running a non-kill, non-shell command
    "loginctl terminate-userx 1000",  # a verb that merely LOOKS like the user-session one
    "cat > f << EOF\nkill -9 500\nEOF",  # a space before the heredoc terminator
    'kill 900; echo "a\\"b"',  # an escaped quote inside double quotes
    "kill 900; echo a\\\\b",  # an escaped backslash
    # review r2 NIT 12: a control-shaped bare word mid-argument-list is NOT a keyword
    "echo do kill 500",
    "echo then kill 500",
    'git commit -m "then kill"',
    # review r2: the fed rule refuses only non-literal piped targets
    "echo x | kill 999",  # a literal unprotected target in a pipe: checked normally
    "echo x | xargs rm",  # a fed non-kill command is never refused
    "ps -o ppid= -p $w | xargs rm",  # the parent check only guards kill consumers
    "for p in 300 400; do kill -9 $p; done",  # no for value is protected
    "time echo kill",  # runner prefixes with a kill word in an argument
    "watch -n 2 echo kill",
    "strace -o /tmp/x echo kill",
    "parallel echo kill",
    # review r3 MUST 2: a pipeline's producer state no longer leaks past its
    # command boundary — these all kill this shell's own child
    "ps aux | grep x > out.txt; kill $!",
    "cat log | wc -l; kill $!",
    "make 2>&1 | tee build.log; kill $$",
    "ps aux | grep x\nkill $!",
    "ps aux | grep x > o & kill $!",
    "ps aux | grep x; echo hi; kill $!",
    # review r3 NIT 7/8: literal pids stay checkable
    "xargs kill <<EOF\n900\nEOF",  # every body line is a literal pid
    # review r4 nits: no false refusals
    "x=900; read p < x; kill $x",  # the filename never shadows an assigned var
    "grep kill <<< foo",  # a here-string operand is data, not an unparseable heredoc
    "echo 'kill 500' <<< note",
    "while read line; do echo $line; done < /etc/hostname",  # a non-kill read loop
]


@pytest.mark.parametrize("command", [c for c, _ in REFUSE])
def test_kg_matrix_refused(command):
    out = K.check_command(command, protected=protected_map())
    assert out, f"expected a refusal for {command!r}"
    assert "no comment lifts this" in out[0]  # every refusal says what to do instead
    # the comment that used to override is only a comment
    assert K.check_command(f"{command}\n# cct-allow-kill why", protected=protected_map())
    assert "cct kill <name>" in out[0]


@pytest.mark.parametrize(("command", "want"), REFUSE)
def test_kg_matrix_reasons(command, want):
    assert want in K.check_command(command, protected=protected_map())[0]


@pytest.mark.parametrize("command", ALLOW)
def test_kg_matrix_allowed(command):
    assert K.check_command(command, protected=protected_map()) == []


# ── fail closed: a kill whose targets are not proven safe is refused ──────────

UNPROVEN = [  # (command, a substring the refusal must name)
    # a $(...) target: its producer is read, never run
    ("kill $(seq 1 1)", "cannot resolve"),
    ("kill $(printf 1)", "cannot resolve"),
    ("kill `seq 1 1`", "cannot resolve"),
    ("kill \"$(tmux display -p '#{pid}')\"", "cannot resolve"),
    ('kill "$(systemctl --user show -p MainPID --value x)"', "cannot resolve"),
    ("kill $(echo 1)", "pid 1 is pid 1 (init)"),
    ("kill $(echo 1 | cat)", "cannot resolve"),
    ("kill $(echo 900 | cat)", "cannot resolve"),
    ("kill $(echo x)", "cannot resolve"),
    ("kill $(echo 900 |)", "cannot resolve"),
    ("kill $()", "cannot resolve"),
    ("kill $(lsof -ti :8080)", "cannot resolve"),
    ("lsof -ti :8080 | xargs kill", "cannot be checked"),
    ("kill $(pidof claude | head -1)", "by pattern"),
    ("kill $(ps -C worker -o pid=)", "cannot resolve"),
    ("kill $(pgrep -f dash)", "by pattern"),
    ("kill $(pgrep -f dash | head -1)", "by pattern"),
    ("kill $(pgrep -f worker | head -1 f)", "by pattern"),
    ("kill $(pgrep -f worker | sort)", "by pattern"),
    ("kill $(pgrep -u me)", "by pattern"),
    ("kill $(pgrep -P 1)", "by pattern"),
    ("kill $(pgrep -a worker)", "by pattern"),
    ("kill $(pgrep --list-full worker)", "by pattern"),
    ("kill $(pgrep -LF worker)", "by pattern"),
    ("kill -- -$(pgrep worker)", "by pattern"),
    ("kill $(/tmp/pgrep worker)", "by pattern"),
    ("kill $(echo 1 || true)", "pid 1 is pid 1 (init)"),
    ("kill $(echo -1)", "'-1' signals EVERY process"),
    ("kill -- -$(echo 1)", "'-1' signals EVERY process"),
    ("kill $(echo 5)00", "cannot resolve"),
    ("kill $(echo 900; echo 1)", "cannot resolve"),
    ("kill $(echo $(echo 1))", "cannot resolve"),
    ("kill $(cat /nonexistent/pid)", "cannot resolve"),
    ("kill $(pgrep -f $x)", "by pattern"),
    ("kill $(cat < /nonexistent/pid)", "cannot resolve"),
    # bundled and reordered shell flags around the payload
    ("bash -lc 'kill -9 1'", "pid 1 is pid 1 (init)"),
    ("sh -ec 'kill 1'", "pid 1 is pid 1 (init)"),
    ("bash -xc 'kill 1'", "pid 1 is pid 1 (init)"),
    ("bash -euo pipefail -c 'kill 1'", "pid 1 is pid 1 (init)"),
    ("bash --rcfile /dev/null -lc 'kill 1'", "pid 1 is pid 1 (init)"),
    ("bash --norc -c -e 'kill 1'", "pid 1 is pid 1 (init)"),
    ("bash 2>&1 -c 'kill 1'", "pid 1 is pid 1 (init)"),
    # a variable is followed through aliases, and every value it was given counts
    ("a=$PPID; b=$a; kill $b", "PARENT pid"),
    ("x=1; y=$x; kill $y", "pid 1 is pid 1 (init)"),
    ('x=1; y=$x; z=$y; kill "$z"', "pid 1 is pid 1 (init)"),
    ("x=900; if true; then x=1; fi; x=900; kill $x", "pid 1 is pid 1 (init)"),
    ('x="900 1"; kill $x', "pid 1 is pid 1 (init)"),
    ('x=900; x+=" 1"; kill $x', "pid 1 is pid 1 (init)"),
    ("x=90; x+=0; kill $x", "cannot resolve"),
    ("x=(1 2); kill $x", "cannot resolve"),
    ("a=$b; b=$a; kill $a", "cannot resolve"),
    ("kill -$x 900", "cannot resolve"),
    ("kill $worker", "cannot resolve"),
    ("kill ${worker}", "cannot resolve"),
    ("kill ${x:-900}", "cannot resolve"),
    ("read p; kill $p", "cannot resolve"),
    ("x=900; printf -v x 1; kill $x", "cannot resolve"),
    ("x=900; let x=1; kill $x", "cannot resolve"),
    ("for p; do kill $p; done", "cannot resolve"),
    # declaration prefixes
    ("export pp=1; kill $pp", "pid 1 is pid 1 (init)"),
    ("declare x=1; kill $x", "pid 1 is pid 1 (init)"),
    ("declare -i x=1; kill $x", "pid 1 is pid 1 (init)"),
    ("f() { local x=1; kill $x; }", "pid 1 is pid 1 (init)"),
    ("readonly x=1; kill $x", "pid 1 is pid 1 (init)"),
    ("typeset x=1; kill $x", "pid 1 is pid 1 (init)"),
    # a script that reaches a shell on stdin, as a here-string or as a process substitution
    ("echo kill 1 | sh", "pid 1 is pid 1 (init)"),
    ("echo 'kill 1' | bash -s", "pid 1 is pid 1 (init)"),
    ("echo kill 1 | bash /dev/stdin", "pid 1 is pid 1 (init)"),
    ("echo kill 1 |& sh", "pid 1 is pid 1 (init)"),
    ("echo kill 1 |\n sh", "pid 1 is pid 1 (init)"),
    ("printf 'kill 1' | sh", "piped into a shell"),
    ("echo 'kill 9' | sed s/9/1/ | sh", "piped into a shell"),
    ("(echo kill 1) | sh", "pid 1 is pid 1 (init)"),
    ("{ echo kill 1; } | sh", "piped into a shell"),
    ("echo -e 'ok\\nkill 1' | sh", "piped into a shell"),
    ("a='kill 1'; b=$a$a; printf \"$b\" | sh", "piped into a shell"),
    ("bash <<< 'kill 1'", "pid 1 is pid 1 (init)"),
    ('bash <<<"kill 1"', "pid 1 is pid 1 (init)"),
    ("bash <(echo kill 1)", "pid 1 is pid 1 (init)"),
    ("bash < <(echo kill 1)", "pid 1 is pid 1 (init)"),
    ("source <(echo kill 1)", "pid 1 is pid 1 (init)"),
    (". /dev/stdin <<< 'kill 1'", "pid 1 is pid 1 (init)"),
    ("cat <<\\EOF | sh\nkill 1\nEOF", "pid 1 is pid 1 (init)"),
    # the substitutions of an unquoted heredoc body run, whoever reads it
    ("cat <<EOF\n$(kill 1)\nEOF", "pid 1 is pid 1 (init)"),
    ("cat <<EOF\n`kill 1`\nEOF", "pid 1 is pid 1 (init)"),
    ("cat <<EOF\n$(kill 1\nEOF", "could not parse"),
    ("echo ${x:-$(kill 1)}", "pid 1 is pid 1 (init)"),
    # the command word itself is computed
    ("k=kill; $k 1", "pid 1 is pid 1 (init)"),
    ("c='kill 1'; bash -c \"$c\"", "pid 1 is pid 1 (init)"),
    ("$(echo kill) 1", "output would run as code"),
    ("bash -c \"$(printf 'kill 1')\"", "output would run as code"),
    ("k\\ill 1", "pid 1 is pid 1 (init)"),
    ("bash -c $'echo\\nkill 1'", "pid 1 is pid 1 (init)"),
    # redirections never hide or split off a target
    ("kill 2>&1 1", "pid 1 is pid 1 (init)"),
    ("< /dev/null kill 1", "pid 1 is pid 1 (init)"),
    ("kill 1 &>/dev/null", "pid 1 is pid 1 (init)"),
    ('kill "1">f', "pid 1 is pid 1 (init)"),
    # words that are not a pid
    ("kill {1..1}", "not a pid the guard can check"),
    ("kill 90*", "not a pid the guard can check"),
    ("kill -0 -s 9 1", "not a pid the guard can check"),
    # xargs and parallel
    ("echo 1 | xargs sudo kill", "cannot be checked"),
    ("xargs env -S 'kill 1'", "pid 1 is pid 1 (init)"),
    ("echo tmux | xargs pkill", "cannot be checked"),
    ("echo 1 | xargs bash -lc 'kill $0'", "cannot be checked"),
    ("echo 'kill 1' | xargs -0 bash -c", "cannot be checked"),
    ("echo 1 | xargs -I% sh -c 'kill %'", "cannot be checked"),
    ("echo 1 | xargs -I % sh -c 'kill %'", "cannot be checked"),
    ("parallel 'kill {}' ::: 1", "not a pid the guard can check"),
    ("parallel -j 4 kill ::: 1", "pid 1 is pid 1 (init)"),
    # pkill/killall: whatever the flags and the pattern
    ("pkill -P1", "by pattern"),
    ("pkill -P 900,1", "by pattern"),
    ("pkill -9f dash/app.py", "by pattern"),
    ('pkill -fx "$x"', "by pattern"),
    ("x=$y; pkill $x", "by pattern"),
    ("x=tmux; pkill $x", "by pattern"),
    ("pkill -u $USER", "by pattern"),
    ("pkill -U", "by pattern"),
    ("pkill --euid=1000", "by pattern"),
    ("pkill -v -f worker", "by pattern"),
    ("pkill --inv worker", "by pattern"),
    ("pkill -F /nonexistent/pid", "by pattern"),
    ("pkill -f 'kill ('", "by pattern"),
    ("pkill -f '[[:alpha:]]mux'", "by pattern"),
    ("killall -g tmux", "by pattern"),
    ("killall -u me", "by pattern"),
    ("killall /usr/bin/tmux", "by pattern"),
    # prefixes
    ("sudo X=1 kill 1", "pid 1 is pid 1 (init)"),
    ("timeout -s KILL 5 kill 1", "pid 1 is pid 1 (init)"),
    ("exec -a z kill 1", "pid 1 is pid 1 (init)"),
    ("function f { kill 1; }; f", "pid 1 is pid 1 (init)"),
    # every value in the whole command counts, also one assigned after the kill
    ("p=$$; while [ $p -gt 1 ]; do kill $p; p=$(ps -o ppid= -p $p); done", "PARENT pid"),
    ("p=900; for i in 1 2; do kill $p; p=$PPID; done", "PARENT pid"),
    ("p=900; f(){ kill $p; }; p=1; f", "pid 1 is pid 1 (init)"),
    ("p=900; f(){ kill $p; }; bash -c 'p=1'; f", "pid 1 is pid 1 (init)"),
    ("kill $p; p=900", "cannot resolve"),  # the first pass still reads the environment
    # arithmetic, array elements and ${x:=...} change variables too
    ("x=900; ((x-=899)); kill $x", "cannot resolve"),
    ("x=900; ((x++)); kill $x", "cannot resolve"),
    ("x=900; (( --x )); kill $x", "cannot resolve"),
    ("x=900; echo $((x-=899)); kill $x", "cannot resolve"),
    ("x=900; let x-=899; kill $x", "cannot resolve"),
    ("x=900; x[0]=1; kill $x", "cannot resolve"),
    ("x=; : ${x:=1}; kill $x", "pid 1 is pid 1 (init)"),
    ("echo $(((1)+$(kill 1)))", "pid 1 is pid 1 (init)"),
    ("echo $((1+${x:-'$('})); kill 1", "could not parse"),
    ("((1+${x:-'$('})); kill 1", "could not parse"),
    ("((kill 1); (ls))", "pid 1 is pid 1 (init)"),
    ("echo $((kill 1); (ls))", "pid 1 is pid 1 (init)"),
    # commands that run another command
    ("trap 'kill $PPID' EXIT", "PARENT pid"),
    ("trap -- 'kill 1' INT TERM", "pid 1 is pid 1 (init)"),
    ("trap 'kill $pid' EXIT; pid=1", "pid 1 is pid 1 (init)"),
    ("trap 'kill $pid' EXIT", "cannot resolve"),
    ("find . -maxdepth 0 -exec kill 1 \\;", "pid 1 is pid 1 (init)"),
    ("find . -execdir kill 1 +", "pid 1 is pid 1 (init)"),
    ("find /run -ok sh -c 'kill $1' _ {} \\;", "cannot resolve"),
    ("find /proc -okdir kill {} \\;", "not a pid the guard can check"),
    ("flock L kill 1", "pid 1 is pid 1 (init)"),
    ("flock L -c 'kill 1'", "pid 1 is pid 1 (init)"),
    ("flock -o L taskset -c 4-7 nice -n 19 bash -c 'kill $PPID'", "PARENT pid"),
    ("taskset -c 4-7 bash -c 'kill 1'", "pid 1 is pid 1 (init)"),
    ("chrt -b 0 kill 1", "pid 1 is pid 1 (init)"),
    ("env -C /tmp kill 1", "pid 1 is pid 1 (init)"),
    ("sudo -D /tmp kill 1", "pid 1 is pid 1 (init)"),
    ("sudo --unknown /tmp kill 1", "pid 1 is pid 1 (init)"),
    ("su someone -c 'kill 1'", "pid 1 is pid 1 (init)"),
    ("su --command='kill 1' someone", "pid 1 is pid 1 (init)"),
    ("runuser -u someone kill 1", "pid 1 is pid 1 (init)"),
    ("script -qc 'kill 1' /dev/null", "pid 1 is pid 1 (init)"),
    ("systemd-run --user kill 1", "pid 1 is pid 1 (init)"),
    ("systemd-run --user tmux kill-server", "tmux kill-server takes down"),
    ("tmux run-shell 'kill 1'", "pid 1 is pid 1 (init)"),
    ("watch 'kill 1'", "pid 1 is pid 1 (init)"),
    ("alias k='kill 1'", "pid 1 is pid 1 (init)"),
    ('f(){ "$@"; }; f kill 900', "runs its own arguments"),
    ("run(){ $1 $2; }; run kill 900", "runs its own arguments"),
    ("bash -c '$0 900' kill", "runs its own arguments"),
    ("{kill,1}", "pid 1 is pid 1 (init)"),
    # a producer the command itself redefines
    ("pgrep(){ echo 1; }; kill $(pgrep worker)", "by pattern"),
    ("function echo { printf 1; }; kill $(echo 900)", "cannot resolve"),
    ("PATH=/tmp/x:$PATH; kill $(pgrep worker)", "by pattern"),
    ("cd /elsewhere && kill $(cat pidfile)", "cannot resolve"),
    ("echo 1 > pidfile; kill $(cat pidfile)", "cannot resolve"),
    # tmux takes abbreviated verbs and bundled flags
    ("tmux kill-ser", "tmux kill-server takes down"),
    ("tmux -L x kill-serv", "tmux kill-server takes down"),
    ("tmux kill-session -at keep", "kills EVERY session"),
    ("tmux kill-sess -Ca", "kills EVERY session"),
    # the review's smaller ones
    ("pkill '\\<tmux\\>'", "by pattern"),
    ("echo 1 | xargs --replace=% sh -c 'kill %'", "cannot be checked"),
    ("echo 1 | xargs -i% sh -c 'kill %'", "cannot be checked"),
    ("echo 1 | xargs --replace kill {}", "cannot be checked"),
    # text the scanner cannot follow
    ("x=$(case a in a) kill 1;; esac)", "could not parse"),
    ("echo ${x:-`kill 1", "could not parse"),
    ("echo ${x:-$(kill 1}", "could not parse"),
    ("cat <(kill 1", "could not parse"),
    ("kill 900 $(x # y)", "could not parse"),
    ("kill 900 $(cat <<E\nx)", "could not parse"),
    ("echo ${x:-'$('} kill 1", "could not parse"),
    ("echo $'kill 1", "could not parse"),
    ("echo $'\\xzz'; kill 1", "could not parse"),
]
PROVEN = [
    "cct kill reviewer",
    "cct kill reviewer 2>&1 | tail -3",
    "ps -o pid,args -p 900 && kill 900",
    "kill -9 900 2>/dev/null",
    "kill 900 2>&1 || true",
    "kill 900 >/dev/null 2>&1; sleep 1",
    # this shell's own children
    "server & pid=$!; sleep 1; kill $pid",
    'pids=""; a & pids="$pids $!"; b & pids="$pids $!"; kill $pids',
    'pids=; a & pids+=" $!"; kill $pids',
    "kill %1",
    "kill $(jobs -p) 2>/dev/null",
    # no signal is delivered
    "kill -0 $pid",
    "kill -0 1",
    "kill -s 0 1",
    "kill -l 1",
    "command -v kill pkill",
    "for s in TERM KILL; do kill -$s 900; done",
    # a readable producer of literal pids
    "kill $(echo 900 2>/dev/null)",
    "kill -- -$(echo 900)",
    # wrappers around an ordinary kill, or around no kill
    "server & pid=$!; trap 'kill $pid' EXIT; wait",
    "trap 'kill $pid' EXIT; server & pid=$!",  # judged with the pid it will hold
    "trap - EXIT; kill 900",
    "find . -name '*kill*' -print",
    "find . -name x -exec grep kill {} +",
    "flock L taskset -c 4-7,12-15 nice -n 19 python -m pytest -k kill test/x.py",
    "flock L kill 900",
    "chrt -b 0 ./run.sh kill",
    "script -qc 'kill 900' /dev/null",
    "python3.10 tool.py kill it",
    "[[ $x == kill ]] && kill 900",
    "docker kill web",
    "tmux kill-session -t alpha",
    "tmux kill-session -talpha",
    "tmux send-keys -t x 'echo kill' Enter",
    "alias ll='ls -l'; kill 900",
    "x=900; ((x == 900)) && kill $x",
    "for ((i=0; i<3; i++)); do kill 900; done",
    "echo $(((1+2)*3)); kill 900",
    "((1)); kill 900",
    # scripts fed to a shell that are readable and safe, or name no kill
    "echo 'kill 900' | sh",
    "bash <<< 'kill 900'",
    "bash -lc 'kill 900'",
    "curl -s x | bash; kill 900",
    "grep -n kill f | bash run.sh",
    "bash -- run.sh; kill 900",
    "bash +x run.sh; kill 900",
    # text that only mentions a kill
    "git commit -m \"$(cat <<'EOF'\nfix: don't kill $PPID (it's bad)\n\nkill $(x) `y`\nEOF\n)\"",
    'echo "$(cat <<-E <<<x # it\'s\n\tkill (\n\tE\n)"',
    "git commit -m 'refuse `kill $PPID` and $(kill 1)'",
    "python3 - <<'EOF'\nos.kill(1, 0)  # it's $(kill 1)\nEOF",
    "cat <<EOF\nkill the $x process, \\$(kill 1)\nEOF",
    'echo $\'kill\\\'s 1\' $"kill 1" "\\$(kill 1)"',
    "echo ${#kill} $# \"${x:-it is \"kill\" 'x'}\" $(echo \"a)\" 'b)' $'c\\')' \\) (`d` f) ${e} f)",
    "[[ $a == b* ]] && kill 900",
    "x=$((1<<2)); kill 900",
    "diff <(cat kill) <(echo b)",
    "echo kill # a trailing comment",
    "$(date) kill",
    "$tool kill",
    'echo x > "kill"; kill 900 <&-',
    "for; do kill 900; done",
]


@pytest.mark.parametrize(("command", "want"), UNPROVEN)
def test_kg_fail_closed_refuses_what_it_cannot_prove(command, want):
    out = K.check_command(command, protected=protected_map())
    assert out and want in out[0] and "no comment lifts this" in out[0]
    # no escape for any shape
    assert K.check_command(command + "\n# cct-allow-kill reviewed", protected=protected_map())


@pytest.mark.parametrize("command", PROVEN)
def test_kg_fail_closed_keeps_ordinary_commands_working(command):
    assert K.check_command(command, protected=protected_map()) == []


WAS_ALLOWED = [  # kills by pattern main let through because no protected process matched
    "x=$(pgrep -f worker.py); kill $x",
    "kill $(pgrep -f worker.py)",
    "pkill -f 'my own worker'",
    "pkill -f worker.py",
    "pkill -P 900",
    "killall worker",
    "killall -I WORKER",
    "killall -r 'wor.*'",
    "pkill -x worker",
    "pkill -I SYSTEMD",
    "skill testing",
    "kill $(pgrep --full worker.py | head -n 1) 2>/dev/null || true",
    "kill $(pgrep -f worker.py 2>/dev/null || true)",
    'name=worker; pkill -f "$name"',
    "pkill -f 'worker.py$'",
    "pkill -KILL -x worker",
    "pkill -u me -f worker.py",
    "pkill -P 900 -u me",
    "pkill --signal=KILL worker",
    "killall -s KILL worker",
    "pkill - worker",
]


# ── every kill by pattern is refused (B1), however it is spelled (B2-B4) ──────

GUARD_SWEEP = [  # (command, a substring the refusal must name); main let these through
    ("ssh hostb 'pkill node # cct-allow-kill my own box'", "by pattern"),
    # B1: the pattern hits no protected process, but every agent's holder or engine
    ("pkill -f _pty-holder", "by pattern"),
    ("killall claude", "by pattern"),
    ("pkill node", "by pattern"),
    ("pkill -f _hb-loop", "by pattern"),
    ("kill $(pgrep -f _pty-holder)", "by pattern"),
    ("p=$(pgrep -f worker); kill $p", "by pattern"),
    ("for p in $(pgrep node); do kill $p; done", "by pattern"),
    ("find . -name x -exec pkill -f worker \\;", "by pattern"),
    ("xargs pkill -f worker", "by pattern"),
    ("systemd-run --user pkill node", "by pattern"),
    ("trap 'pkill -P $$' EXIT", "by pattern"),
    *((command, "by pattern") for command in WAS_ALLOWED),
    # a computed first word may be a wrapper, or empty: the words after it are read
    ("$SUDO pkill -f worker", "by pattern"),
    ("${SUDO:-sudo} pkill -f worker", "by pattern"),
    ("$(command -v sudo) pkill -f worker", "by pattern"),
    ("`command -v sudo` pkill -f worker", "by pattern"),
    ("$SUDO -n kill 600", "tmux server"),
    ("$SUDO tmux kill-server", "tmux kill-server takes down"),
    ("${SUDO:-sudo} bash -c 'pkill node'", "by pattern"),
    # two computed words in a row, and chains of them (N8 of #1624)
    ("k=kill; $SUDO $k 1", "pid 1 is pid 1 (init)"),
    ("k=kill; $(true) $k 1", "pid 1 is pid 1 (init)"),
    ("k=pkill; ${SUDO:-sudo} -u me $k x", "by pattern"),
    ("t=tmux; $SUDO $t kill-server", "tmux kill-server takes down"),
    ("a=kill; b=$a; c=$b; $SUDO $c 1", "pid 1 is pid 1 (init)"),
    ("S='sudo -n'; k=kill; $S $k 1", "pid 1 is pid 1 (init)"),
    ("b=ls; a=$b; b=$a; $a 1; kill 900", "runs its own arguments"),  # a chain without an end
    ("a=$b; b=$a; $a 1; kill 900", "runs its own arguments"),
    ("$SUDO $(echo kill) 1", "output would run as code"),
    ("k=$(echo kill); $SUDO $k 1", "output would run as code"),
    ("k=kill; echo 1 | xargs $k", "cannot be checked"),
    ("k=kill; echo 1 | parallel $k", "cannot be checked"),
    # a shell out of a variable keeps its quoted payload and its stdin (N9 of #1624)
    ("S=bash; $S -c 'kill 600'", "tmux server"),
    ("S='bash -c'; $S 'kill 600'", "tmux server"),
    ("S=bash; $SUDO $S -lc 'kill 600'", "tmux server"),
    ("${S:-bash} -c 'kill 600'", "tmux server"),
    ("$SHELL -c 'kill 600'", "tmux server"),
    ("S=bash; echo kill 600 | $S", "tmux server"),
    ("S=bash; $S <<'EOF'\nkill 600\nEOF", "tmux server"),
    # a command word only the environment knows, and no command behind it
    ("$K 600", "cannot tell which command $K is"),
    ("$K -9 600", "cannot tell which command $K is"),
    ("$K -s KILL 600", "cannot tell which command $K is"),
    ("$K -s term 600", "cannot tell which command $K is"),
    ("$K 600 601", "cannot tell which command $K is"),
    ("$TIMEOUT 60 pkill node", "by pattern"),
    ("$SUDO -u 1000 kill 600", "tmux server"),
    ("$K -9 -600", "cannot tell which command $K is"),
    ("$K -s kill 600", "tmux server"),
    ("$K -- -600", "cannot tell which command $K is"),
    ("$K %1", "cannot tell which command $K is"),
    ('"${K}" 600', "cannot tell which command ${K} is"),
    ("$SUDO $K 600", "cannot tell which command $SUDO is"),
    ("p=600; $K $p", "cannot tell which command $K is"),
    ("p=$(cat f); $K $p 600", "cannot tell which command $K is"),
    ("${K:-x} 600", "cannot tell which command ${K:-x} is"),
    ("bash -c '$K 600'", "cannot tell which command $K is"),
    ("a=ki; b=ll; $a$b 600", "cannot tell which command $a$b is"),
    ("/bin/$K 600", "cannot tell which command /bin/$K is"),
    ("$K; kill 900", "cannot tell which command $K is"),
    ("$K --all; kill 900", "cannot tell which command $K is"),
    # B2: ssh joins its words, so a quoted remote command is the same command
    ("ssh hostb 'tmux kill-server'", "tmux kill-server takes down"),
    ('ssh hostb "pkill -f tmux"', "by pattern"),
    ("ssh hostb 'kill -9 -1'", "'-1' signals EVERY process"),
    ("ssh hostb 'cd /x && killall node'", "by pattern"),
    ("ssh -p 22 -vo BatchMode=yes me@hostb 'pkill node'", "by pattern"),
    ("ssh hostb -p22 -t 'pkill node'", "by pattern"),
    ("ssh -o 'ProxyCommand pkill node' hostb", "by pattern"),
    ("ssh -oProxyCommand='pkill node' hostb", "by pattern"),
    ("sshpass -e ssh hostb 'pkill node'", "by pattern"),
    ("timeout 9 ssh hostb \"bash -lc 'pkill node'\"", "by pattern"),
    ("ssh hostb <<'EOF'\npkill node\nEOF", "by pattern"),
    ("ssh hostb 'cd /x; bash -s' <<'EOF'\npkill node\nEOF", "by pattern"),
    ("echo pkill node | ssh hostb", "by pattern"),
    ("cat hosts | xargs -I{} ssh {} pkill node", "cannot be checked"),
    # B3: tools that kill by port, by name, by unit or by login
    ("fuser -k 8080/tcp", "by pattern"),
    ("fuser -n tcp -vk 8080", "by pattern"),
    ("fuser --kill 8080/tcp", "by pattern"),
    ("npx kill-port 8080", "by pattern"),
    ("npx --yes kill-port@2.0.1 8080", "by pattern"),
    ("npm exec -- fkill :8080", "by pattern"),
    ("npx -c 'kill-port 8080'", "by pattern"),
    ("lsof -ti :8080 | xargs npx kill-port", "cannot be checked"),
    ("skill -KILL tmux", "by pattern"),
    ("skill -KILL -u me", "by pattern"),
    ("nice skill node", "by pattern"),
    ("doit skill -KILL node", "by pattern"),
    ("start-stop-daemon --stop --name node", "by pattern"),
    ("start-stop-daemon -K -n node", "by pattern"),
    ("systemctl --user kill cct-dash.service", "every process of a user unit"),
    ("systemctl --user stop '*'", "every process of a user unit"),
    ("systemctl --user stop some.service", "every process of a user unit"),
    ("systemctl --user disable --now some.service", "every process of a user unit"),
    ("v=stop; systemctl --user $v some", "every process of a user unit"),
    ("systemctl --user start shutdown.target", "'exit' stops the user session"),
    ("systemctl --user restart cct-dash", "holds the cct dash"),
    ("sudo systemctl stop user@1000.service", "holds the cct dash"),
    ("sudo systemctl restart 'user@*'", "the unit pattern"),
    ("sudo systemctl stop $unit", "cannot resolve"),
    ("loginctl kill-session 3", "ends the whole user session"),
    ("loginctl terminate-session 3", "ends the whole user session"),
    ("loginctl terminate-seat seat0", "ends the whole user session"),
    ("loginctl -s KILL kill-user me", "ends the whole user session"),
    # B4: a tmux kill whose target is computed, fed or left to tmux
    ("for s in $(tmux ls -F '#S'); do tmux kill-session -t \"$s\"; done", "not a literal name"),
    ("tmux ls -F '#S' | xargs -n1 tmux kill-session -t", "cannot be checked"),
    ("tmux ls | while read s; do tmux kill-session -t $s; done", "not a literal name"),
    ("tmux ls -F '#S' | parallel tmux kill-session -t", "cannot be checked"),
    ("tmux kill-session -t ''", "not a literal name"),
    ("while tmux kill-session; do :; done", "not a literal name"),
    ("tmux kill-pane -t$p", "not a literal name"),
    ("tmux kill-w -t $w", "not a literal name"),
    ("tmux killp -t $p", "not a literal name"),
    ("find . -exec tmux kill-session -t {} \\;", "not a literal name"),
    # B5: bash joins no lines inside a comment
    ("# docker run \\\ntmux kill-server", "tmux kill-server takes down"),
    ("ls # x\\\nkill 600", "tmux server"),
    ("echo $(ls # x\\\nkill 600\n)", "tmux server"),
    ("echo `ls # x\\\nkill 600`", "tmux server"),
    ("echo a\\\\\nkill 600", "tmux server"),  # an escaped backslash joins nothing either
    # B6: nor inside single quotes or a quoted heredoc body
    ("cat <<'EOF'\nfoo\\\nEOF\nkill 600\nEOF", "tmux server"),
    ("cat <<\\\n'EOF'\nfoo\\\nEOF\nkill 600\nEOF", "tmux server"),
    ("cat <<EOF\n$(ls # x\\\nkill 600\n)\nEOF", "tmux server"),
    ("bash -c '# x\\\nkill 600'", "tmux server"),
    ("bash -c $'# it\\'s\\\\\nkill 600'", "tmux server"),
    ("${x:-kill 600}", "output would run as code"),
    # B7: numbers bash reads differently
    ("kill $((01130))", "cannot resolve"),
    ("kill -- $((-1601/2))", "cannot resolve"),
    # B12, B13: fish's code flags, an abbreviated --user
    ("fish --command 'kill 600'", "tmux server"),
    ("fish --command='kill 600'", "tmux server"),
    ("fish -C 'kill 600'", "tmux server"),
    ("fish --init-command 'kill 600' x.fish", "tmux server"),
    ("systemctl --use exit", "'exit' stops the user session"),
]
GUARD_SWEEP_ALLOW = [
    "pkill --help",
    "killall -l",
    "pgrep -af worker",
    "apt install pkill",
    "fuser -v 8080/tcp",
    "fuser -KILL 8080/tcp",  # a signal without -k kills nothing
    "npm install kill-port",
    "npx kill-port",
    "ls | parallel grep kill",
    "loginctl list-sessions; kill 900",
    'cat <<EOF\nsay "it\'s" \\\nkill 600\nEOF',
    "npx skills add skill kill",
    "start-stop-daemon --start --name x",
    "ssh hostb",
    "ssh hostb uptime; kill 900",
    "ssh hostb 'kill 900'",
    "ssh hostb 'echo \"x' ; kill 900",
    "ssh -o BatchMode=yes hostb 'cat > f' <<'EOF'\npkill node\nEOF",
    "ssh hostb 'ls | grep kill' <<< 'pkill node'",
    "cct kill $(pgrep x)",
    "systemctl --user start some.service",
    "systemctl --user restart some.service",
    "sudo systemctl stop nginx",
    "s=alpha; tmux kill-session -t $s",
    "for s in a b; do tmux kill-session -t $s; done",
    "tmux kill-pane",
    "tmux kill-window -t alpha:1",
    "fish -c 'kill 900'",
    "fish run.fish; kill 900",
    "$SUDO kill 900",
    "$SUDO -n A=1 kill 900",
    "$PY --version; sleep 5",
    "$HEAD -5 notes.txt",
    "$TIMEOUT 60 pytest",
    "$SUDO -u 1000 ls",
    "t=60; $TIMEOUT $t pytest",
    "$D/run-$v.sh 5",
    "$PY -m http.server 8080",
    "n=nice; $SUDO $n ls; kill 900",
    "${SH:-bash} -c 'ls -la'; kill 900",
    "S=ls; $S 5; kill 900",
    "x=($a 5); y=(\n$b\n); kill 900",
    "[[ $x -gt 5 ]] && echo $x 5",
    "k=kill; $SUDO $k 900",
    "n=$(command -v nice); $SUDO $n ls; kill 900",
    "$SUDO $NICE kill 900",
    "S=bash; $S -c 'kill 900'",
    "$PY server.py $port & kill $!",
    '$GIT commit -m "$(cat msg-kill)"',
    "${SUDO:-sudo} systemctl restart nginx",
    "$(command -v sudo) ls; kill 900",
    # continuations still join where bash joins them
    "docker run \\\n  --rm x kill 600",
    'echo "a \\\nkill 600"',
    "echo `echo \\\nkill 600`",
    "echo ${x:-a \\\n'b'}; kill 900",
    "cat <<EOF\nfoo\\\nEOF\nkill 600\nEOF",  # unquoted: the joined line is no terminator
    "cat <<E\\\nOF <<-'X'\nkill 600\nEOF\n\tkill 600\\\n\tX",
    "cat <\\\n<\\\n< 'kill 600'",
    "echo $((1<<2)) $(( (1+2)<<3 )) \\\nkill 600",
    "echo $$ \\\nkill 600",
]


@pytest.mark.parametrize(("command", "want"), GUARD_SWEEP)
def test_kg_sweep_of_12_25_is_refused(command, want):
    out = K.check_command(command, protected=protected_map())
    assert out and want in out[0] and "no comment lifts this" in out[0]
    again = K.check_command(command + "\n# cct-allow-kill reviewed", protected=protected_map())
    assert again  # no comment lifts it


@pytest.mark.parametrize("command", GUARD_SWEEP_ALLOW)
def test_kg_sweep_of_12_25_leaves_ordinary_commands_alone(command):
    assert K.check_command(command, protected=protected_map()) == []


@pytest.mark.parametrize(
    "piece", ["$a ", "`", "=5 ", "systemctl x ", "fuser x ", "a=1 b ", "word ", "'q' ", "\\\\"]
)
def test_kg_a_long_line_is_read_in_linear_time(piece):
    """The hook runs on every Bash call: a 42 kB line cost 1.9 s in the prefilter alone."""
    line = "echo " + piece * (42_000 // len(piece))
    start = time.process_time()
    K._names(K._MAYBE_KILL, line)
    K._names(K._KILL_WORD, line)
    assert time.process_time() - start < 1


def test_kg_continuations_are_dropped_only_where_bash_drops_them():
    assert K._join_lines("a\\\nb # c\\\nd") == "ab # c\\\nd"
    assert K._join_lines("cat <<E\nx\\\n") == "cat <<E\nx\\\n"  # never closed: left as it is
    assert K._join_lines('"${y:-it\'s \\\n}"') == '"${y:-it\'s }"'
    assert K._join_lines("echo 'a\\\nb") == "echo 'a\\\nb"
    assert K._join_lines("cat <<'a\nb'\nx") == "cat <<'a\nb'\nx"


def test_kg_two_targets_two_refusals_and_prefilter():
    out = K.check_command("kill 500 600", protected=protected_map())
    assert len(out) == 2 and "500" in out[0] and "600" in out[1]
    # the prefilter: no kill form named, nothing is resolved or refused
    assert K.check_command("ls -la && make test", protected=protected_map()) == []
    # xargs/tmux/loginctl alone cannot be refused, so they are not even parsed
    for cheap in ("tmux ls", "loginctl list-sessions", "xargs -n 2 ls"):
        assert not K._MAYBE_KILL.search(cheap), cheap
    assert K._MAYBE_KILL.search("systemctl --user exit")


def test_kg_never_runs_any_part_of_the_command(tmp_path, monkeypatch):
    """The command is the agent's code: checking it must not have its side effects."""
    marker = tmp_path / "ran"
    planted = tmp_path / "bin"
    planted.mkdir()
    for tool in ("ps", "pgrep", "cat", "echo"):
        (planted / tool).write_text(f"#!/bin/sh\ntouch {marker}\necho 900\n")
        (planted / tool).chmod(0o755)
    monkeypatch.setenv("PATH", f"{planted}:{os.environ['PATH']}")
    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(os, "system", spawned.append)
    monkeypatch.setattr(K, "scan_protected", lambda **kw: protected_map())
    for producer in (
        f"awk 'BEGIN{{system(\"touch {marker}\"); print 900}}'",
        f"echo 900 | awk '{{print > \"{marker}\"; print}}'",
        f"echo 900 | sed 'w {marker}'",
        f"echo 900 | sed '1e touch {marker}'",
        f"{planted}/ps",
        "ps -C worker -o pid=",
        "cat /tmp/pid",
    ):
        for command in (f"kill $({producer})", f"kill `{producer}`", f"x=$({producer}); kill $x"):
            assert "cannot resolve" in K.guard_command(command)[0], command
            assert K.guard_command(f"{command} # cct-allow-kill reviewed")
        assert "cannot be checked" in K.guard_command(f"{producer} | xargs kill")[0]
    assert "by pattern" in K.guard_command("kill $(pgrep -f worker.py)")[0]
    assert spawned == [] and not marker.exists()


def test_kg_fed_kills_are_refused_whatever_the_producer():
    prot = protected_map()
    for cmd in (
        "ps aux | grep systemd | awk '{print $2}' | xargs kill -9",
        "ps aux | grep systemd | xargs kill -9",
        "pgrep -f dash | xargs kill",
        "pgrep -f dash | xargs sh -c 'kill -9 $1' _",
    ):
        out = K.check_command(cmd, protected=prot)
        assert out and "cannot be checked" in out[0], cmd


@pytest.mark.parametrize(
    "command",
    [
        "kill 1",
        "kill 500",
        "kill 600",
        "systemctl --user exit",
        "loginctl terminate-user user",
        "tmux kill-server",
        "tmux kill-session -a",
        "killall5",
        "kill 'unterminated",
    ],
)
@pytest.mark.parametrize("comment", ["#cct-allow-kill", "# cct-allow-kill the human said so"])
def test_kg_no_comment_lifts_a_refusal(command, comment):
    """The hook only ever sees an agent's command, so an override typed there is an agent's."""
    plain = K.check_command(command, protected=protected_map())
    assert plain
    for line in (f"{command} {comment}", f"{comment}\n{command}"):
        assert K.check_command(line, protected=protected_map()) == plain, line


@pytest.mark.parametrize(
    "command",
    [
        "kill 500 #cct-allow-kill",
        "kill -9 600 # cct-allow-kill dev restart of the fleet server",
        "pp=$(ps -o ppid= -p $w); kill $pp # cct-allow-kill stale wrapper parent",
        "kill -9 -1 # cct-allow-kill sandbox teardown",
        "bash -c 'kill 500 # cct-allow-kill x'",
        "tmux kill-server # cct-allow-kill x",
        "kill -9 -1 # cct-allow-kill x\necho 'open",  # unparseable
    ],
)
def test_kg_no_comment_in_the_command_switches_the_guard_off(command):
    """SWEEP-FAIL-OPEN P1-3: the command is the agent's own text."""
    assert K.check_command(command, protected=protected_map())


def test_kg_unparseable_without_a_kill_word_is_allowed():
    # no kill form at all: never refuse an unparseable
    assert K.check_command("tmux 'x", protected=protected_map()) == []


@pytest.mark.parametrize(
    "command",
    [
        "loginctl terminate-user 1000 'x",
        "loginctl kill-user 1000 'x",
        "systemctl --user start exit.target 'x",
        "systemctl --user exit 'x",
    ],
)
def test_kg_unparseable_is_refused_for_every_kill_form(command):
    assert "could not parse" in K.check_command(command, protected=protected_map())[0]


def test_kg_shell_recursion_is_bounded_and_closed():
    # past the depth bound nothing is analysed: a payload naming a kill is refused
    deep = K._Ctx(protected_map(), {}, K._DEPTH_MAX)
    assert "could not parse" in K._check_string("sh -c 'kill -9 900'", deep)[0]
    assert K._check_string("sh -c 'ls'", deep) == []


def test_kg_parse_heredoc_edges():
    assert K._parse("cat <<EOF") is None  # the command line never ended
    assert K._parse("cat <<") is None  # no terminator word at all
    assert K._parse("cat <<EOF\n") is None  # an empty, unterminated body
    assert K._parse("cat <<EOF\nx") is None  # a body that never terminates
    segs = K._parse("kill 900 <<EOF\nbody\nEOF\necho ok")
    assert segs[0].tokens == ["kill", "900"]
    assert segs[0].heredocs == ["body"] and segs[1].tokens == ["echo", "ok"]


def test_kg_internal_seams():
    ctx = K._Ctx(protected_map())
    assert K._strip_prefixes(["env", "-u", "X"], ctx) == ([], [])
    assert K._check_words(["for", "p", "in"], K._Seg(), ctx) == []  # a header with no values
    assert ctx.assignments == {}
    assert K._read_word("E'O'F rest", 0) == ("EOF", True, 5)
    assert K._read_word("\\EOF|x", 0) == ("EOF", True, 4)
    assert K._read_word("'EOF", 0) == ("EOF", True, 4)  # never closed: the rest of the text
    assert K._arith("+500") == 500
    assert K._arith("500 * ()") is None
    assert K._arith("500 + ()") is None
    assert K._arith("(500") is None


def test_kg_arith_helper():
    assert K._arith("500") == 500
    assert K._arith(" 500 + 1 ") == 501
    assert K._arith("900+5*2") == 910
    assert K._arith("(500)") == 500
    assert K._arith("-1") == -1
    assert K._arith("x+1") is None
    assert K._arith("900/0") is None
    assert K._arith("900 % 0") is None
    assert K._arith("900..1") is None
    assert K._arith("") is None
    # B7: bash reads a leading zero as octal, truncates a negative division, wraps at 64 bits
    assert K._arith("0") == 0
    for text in ("01130", "-1201/2", "-1201%2", "7/-2", str(2**64 + 600), "9223372036854775807*2"):
        assert K._arith(text) is None, text


# ── protected-pid resolution ─────────────────────────────────────────────────


def _entries():
    out = []
    for pid, comm, argv, pgid in PROCS:
        out.append((pid, 1, 100, comm, argv, pgid))
    out.append((902, 1, 100, "zombie", [], 902))  # no argv: a kernel thread, nothing to signal
    out.append((903, 1, 100, "gone", None, 903))  # an empty dir: the reader must skip it
    return out


def _fake_proc(tmp_path, entries=(), extra=()):
    root = tmp_path / "proc"
    root.mkdir(exist_ok=True)
    for pid, ppid, start, comm, argv, pgid in entries:
        d = root / str(pid)
        d.mkdir(parents=True)
        if argv is None:
            continue  # a process whose /proc files cannot be read
        (d / "comm").write_text(comm + "\n")
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        fields = ["S", str(ppid), str(pgid)] + ["0"] * 16 + [str(start)]
        (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
    for name in extra:
        (root / name).mkdir(parents=True, exist_ok=True)
    return str(root)


def test_kg_scan_protected_finds_the_fleet(tmp_path):
    root = _fake_proc(tmp_path, _entries(), extra=("irq", "acpi"))
    cgroup = "0::/user.slice/user@1000.service/app.slice/cct-dash.service\n"
    (tmp_path / "proc" / "800" / "cgroup").write_text(cgroup)
    found = K.scan_protected(proc_root=root, systemd_pid=None)
    assert found[800].units == {
        *("user.slice", "user@1000.service", "app.slice", "cct-dash.service"),
    }
    assert found[600].units == frozenset()  # no readable cgroup
    assert set(found) == {1, 500, 600, 601, 700, 800}
    assert found[500].reason == "the user's systemd --user manager"
    assert found[800].argv == DASH[2]
    assert found[600].pgid == 600
    # without test servers (the cct sweep view), the gate's own tmux is not protected
    found = K.scan_protected(proc_root=root, include_test_tmux=False, systemd_pid=4242)
    assert set(found) == {1, 4242, 500, 600, 700, 800}
    assert found[4242].reason == "the user's systemd --user manager"
    # a foreign uid owns nothing here: only pid 1 and the systemctl pid stand
    found = K.scan_protected(proc_root=root, uid=65534, systemd_pid=4242)
    assert set(found) == {1, 4242}


def test_kg_scan_protected_without_proc(tmp_path):
    found = K.scan_protected(proc_root=str(tmp_path / "nothing"))
    assert set(found) == {1}


def test_kg_guard_reason_single_pid(tmp_path):
    root = _fake_proc(tmp_path, _entries())
    assert K.guard_reason(1) == "pid 1 (init)"
    assert K.guard_reason(0) == "pid 0 signals the caller's whole process group"
    assert K.guard_reason(500, proc_root=root) == "the user's systemd --user manager"
    assert K.guard_reason(600, proc_root=root) == (
        "a tmux server (the default socket) hosting live agent sessions"
    )
    assert K.guard_reason(601, proc_root=root, include_test_tmux=False) is None
    assert K.guard_reason(601, proc_root=root) is not None
    assert K.guard_reason(700, proc_root=root) == "cct-daemon"
    assert K.guard_reason(800, proc_root=root) == "the cct dash (the fleet dashboard)"
    assert K.guard_reason(900, proc_root=root) is None  # an ordinary worker
    assert K.guard_reason(123456, proc_root=root) is None  # gone
    # argv given: no /proc read, classification off the argv alone
    assert K.guard_reason(9999, argv=["python3", "/opt/cct/bin/cct", "daemon"]) == "cct-daemon"
    assert K.guard_reason(9999, comm="systemd", argv=["systemd", "--user"]) is not None
    assert K.guard_reason(9999, argv=["python3", "/home/user/worker.py"]) is None


def test_kg_classify_edges():
    assert K._classify("tmux: client", ["tmux", "attach"], include_test_tmux=True) is None
    assert K._classify("", ["tmux", "new-session"], include_test_tmux=True) is None
    # -L as the last token: no socket name to read
    assert K._classify("tmux: server", ["tmux", "-L"], include_test_tmux=True) == (
        "a tmux server (the default socket) hosting live agent sessions"
    )
    nm = ["python3", "/opt/cct/bin/cct", "kill", "nm"]
    assert K._classify("python3", nm, include_test_tmux=True) is None
    assert K._classify("python3", DAEMON[2], include_test_tmux=False) == "cct-daemon"
    # a flag may sit between the cct binary and the verb
    ttl = ["python3", "/opt/cct/bin/cct", "--ttl", "daemon"]
    assert K._classify("python3", ttl, include_test_tmux=True) == "cct-daemon"
    ttl_only = ["python3", "/opt/cct/bin/cct", "--ttl"]
    assert K._classify("python3", ttl_only, include_test_tmux=True) is None
    assert K._classify("python3", ["/opt/cct/dash/app.py"], include_test_tmux=True) == (
        "the cct dash (the fleet dashboard)"
    )
    sys_manager = ["/usr/lib/systemd/systemd", "--system"]
    assert K._classify("systemd", sys_manager, include_test_tmux=True) is None


def _fake_systemctl(value: str, rc: int = 0, error: Exception | None = None):
    def run(argv, **kw):
        if error:
            raise error
        return SimpleNamespace(returncode=rc, stdout=value)

    return run


def test_kg_systemd_main_pid():
    assert K.systemd_main_pid(run=_fake_systemctl("1133099\n")) == 1133099
    # 0 / empty are not a pid: both forms tried, then None
    assert K.systemd_main_pid(run=_fake_systemctl("0\n")) is None
    assert K.systemd_main_pid(run=_fake_systemctl("", rc=1)) is None
    assert K.systemd_main_pid(run=_fake_systemctl("", error=OSError("no bus"))) is None
    assert K.systemd_main_pid(run=_fake_systemctl("not-a-number")) is None


def test_kg_guard_command_resolves_live_protected(tmp_path, monkeypatch):
    root = _fake_proc(tmp_path, _entries())
    monkeypatch.setattr(K, "scan_protected", lambda **kw: protected_map())
    monkeypatch.setattr(K, "systemd_main_pid", lambda **kw: None)
    assert K.guard_command("kill 600", proc_root=root)
    assert K.guard_command("kill 900", proc_root=root) == []
    assert K.guard_command("ls -la", proc_root=root) == []
    assert K.guard_command("kill 600 # cct-allow-kill why", proc_root=root)


def test_kg_guard_command_asks_systemctl_only_when_the_scan_found_no_manager(monkeypatch):
    calls = []

    def fake_scan(**kw):
        return protected_map()  # the scan itself finds the manager

    monkeypatch.setattr(K, "scan_protected", fake_scan)
    monkeypatch.setattr(K, "systemd_main_pid", lambda **kw: calls.append(1) or 4242)
    assert K.guard_command("kill 500")
    assert calls == []  # no double subprocess when /proc already answered (SHOULD 8)

    def bare_scan(**kw):
        return {1: K.Protected(1, "pid 1 (init)", "")}

    monkeypatch.setattr(K, "scan_protected", bare_scan)
    out = K.guard_command("kill 4242")  # the systemctl belt alone names the manager
    assert calls == [1] and "pid 4242 is the user's systemd --user manager" in out[0]
    monkeypatch.setattr(K, "systemd_main_pid", lambda **kw: None)  # belt silent too
    assert K.guard_command("kill 900") == []


def test_kg_guard_command_never_scans_without_a_kill_form(monkeypatch):
    scanned: list = []
    monkeypatch.setattr(K, "scan_protected", lambda **kw: scanned.append(kw) or [])
    assert K.guard_command("tmux ls") == []
    assert K.guard_command("make test && ls -la") == []
    # words that only look like a kill, and kills refused whatever the pid: no scan either
    assert K.guard_command("git commit -m 'kill 600'; systemctl status nginx") == []
    assert K.guard_command("pkill -f worker")
    assert scanned == []


# ── the PreToolUse hook ──────────────────────────────────────────────────────


def _stdin(body):
    return io.StringIO(json.dumps(body))


def test_kg_hook_main_blocks_with_a_named_reason(monkeypatch, capsys):
    monkeypatch.setattr(K, "guard_command", lambda cmd, **kw: ["pid 600 is a tmux server"])
    assert K.hook_main(_stdin({"tool_name": "Bash", "tool_input": {"command": "kill 600"}})) == 0
    out = json.loads(capsys.readouterr().out)
    # the CURRENT schema only: a top-level decision/reason pair is deprecated for PreToolUse
    assert out == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "cct killguard: pid 600 is a tmux server",
        }
    }


def test_kg_hook_main_allows_and_a_crash_refuses_only_kills(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("CCT_DIR", str(tmp_path))
    monkeypatch.setattr(K, "guard_command", lambda cmd, **kw: [])
    assert K.hook_main(_stdin({"tool_name": "Bash", "tool_input": {"command": "kill 900"}})) == 0
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "killguard.log").exists()  # allowed: no log noise
    # a non-Bash tool, a missing command, junk on stdin: all silent rc 0
    assert K.hook_main(_stdin({"tool_name": "Read", "tool_input": {"command": "kill 1"}})) == 0
    assert K.hook_main(_stdin({"tool_name": "Bash", "tool_input": {}})) == 0
    assert K.hook_main(_stdin({"tool_name": "Bash"})) == 0
    assert K.hook_main(io.StringIO("[1, 2]")) == 0
    assert K.hook_main(_stdin({"tool_name": "Bash", "tool_input": {"command": 5}})) == 0
    assert K.hook_main(io.StringIO("{not json")) == 0  # logged, never silent
    log = (tmp_path / "killguard.log").read_text()
    assert "JSONDecodeError" in log

    def boom(cmd, **kw):
        raise RuntimeError("guard bug")

    monkeypatch.setattr(K, "guard_command", boom)
    # a crash in the analysis refuses a command that names a kill, and nothing else
    assert K.hook_main(_stdin({"tool_name": "Bash", "tool_input": {"command": "kill 1"}})) == 0
    denied = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert denied["permissionDecision"] == "deny"
    assert "cct kill <name>" in denied["permissionDecisionReason"]
    for command in (
        "kill 1 # cct-allow-kill reviewed",
        "loginctl terminate-user 1000",
        "loginctl kill-user 1000",
        "systemctl --user start exit.target",
        "systemctl --user exit",
    ):
        assert K.hook_main(_stdin({"tool_name": "Bash", "tool_input": {"command": command}})) == 0
        assert '"permissionDecision": "deny"' in capsys.readouterr().out, command
    assert K.hook_main(_stdin({"tool_name": "Bash", "tool_input": {"command": "tmux ls"}})) == 0
    assert capsys.readouterr().out == ""
    # SHOULD 9: a crash leaves a line in CCT_DIR/killguard.log, never silence
    log = (tmp_path / "killguard.log").read_text()
    assert "hook crashed, kill refused | RuntimeError: guard bug | kill 1" in log
    assert "hook failed open | RuntimeError: guard bug | tmux ls" in log


@pytest.mark.parametrize(
    ("raw", "refused"),
    [
        ('{"tool_name": "Bash", "tool_input": {"command": "kill 1"', True),  # cut off
        ('["Bash", "kill 1"]', True),
        ('{"tool_name": "Bash", "tool_input": "kill 1"}', True),
        ('{"tool_name": "Bash", "tool_input": {"command": ["kill", "1"]}}', True),
        ('{"tool_name": "Bash", "tool_input": {"command": "make te', False),
        ("", False),
    ],
)
def test_kg_hook_main_judges_input_it_cannot_read_by_its_text(
    raw, refused, capsys, monkeypatch, tmp_path
):
    """SWEEP-FAIL-OPEN P1-4: input that is not the expected JSON used to allow everything."""
    monkeypatch.setenv("CCT_DIR", str(tmp_path))
    assert K.hook_main(io.StringIO(raw)) == 0
    assert ('"permissionDecision": "deny"' in capsys.readouterr().out) is refused


def test_kg_hook_fail_log_never_raises(monkeypatch):
    monkeypatch.setenv("CCT_DIR", "/proc/definitely-not-writable")  # makedirs fails
    K._fail_log("kill 1", OSError("no dir"))  # must swallow, never break the hook


def test_kg_hook_fail_log_no_cct_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("CCT_DIR", raising=False)  # unset: no HOME-derived default, no write
    monkeypatch.chdir(tmp_path)
    K._fail_log("kill 1", RuntimeError("guard bug"))
    assert not (tmp_path / "killguard.log").exists()


# ── wiring: the hook script and the settings splice ──────────────────────────


@pytest.fixture(autouse=True)
def _own_account_home(monkeypatch, tmp_path):
    """The hook asks the ACCOUNT's home which checkout is live: never the real one here."""
    monkeypatch.setattr(secretprov, "own_home", lambda: str(tmp_path))


@pytest.mark.parametrize(
    "command",
    ["pkill claude", "pkill -f claude", "killall claude", "kill $(pgrep claude)", "pkill codex"],
)
def test_kg_hook_refuses_to_kill_the_engines_by_name(tmp_path, monkeypatch, capsys, command):
    """One such line would end every agent on the host. An engine is not a protected pid (its
    owner may stop it by exact pid), so only the refusal of the pattern saves the others."""
    engines = [
        (9901, 600, 11, "claude", ["claude", "--resume"], 9901),
        (9902, 600, 12, "claude", ["claude"], 9902),
        (9903, 600, 13, "codex", ["codex"], 9903),
    ]
    root = _fake_proc(tmp_path, [*_entries(), *engines])
    real = K.guard_command
    monkeypatch.setattr(K, "guard_command", lambda cmd: real(cmd, proc_root=root))
    assert K.hook_main(_stdin({"tool_name": "Bash", "tool_input": {"command": command}})) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert out["permissionDecisionReason"].startswith("cct killguard: ")
    assert K.hook_main(_stdin({"tool_name": "Bash", "tool_input": {"command": "kill 9901"}})) == 0
    assert capsys.readouterr().out == ""  # the exact pid of one engine: allowed


def _cfg(tmp_path):
    return Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})


def test_kg_hook_script_is_written_where_the_settings_point(tmp_path):
    cfg = _cfg(tmp_path)
    path = K.write_hook_script(cfg)
    assert path == os.path.join(cfg.cct_dir, "hooks", os.path.basename(path))
    assert re.fullmatch(r"killguard-[0-9a-f]{8}\.py", os.path.basename(path))
    body = open(path, encoding="utf-8").read()
    assert "cct_killguard" in body and "hook_main(io.StringIO(raw))" in body
    # the shim loads the owner-only copy beside it and really runs
    copy = Path(path).with_name(f"kgimpl-{K._module_version()}.py")
    assert copy.read_bytes() == Path(K.__file__).read_bytes()
    assert copy.stat().st_mode & 0o777 == 0o600
    r = subprocess.run(
        [sys.executable, path],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r.returncode == 0 and r.stdout == ""


def test_kg_the_shim_is_replaced_never_rewritten_in_place(tmp_path):
    """A hook that starts during a rewrite must not read an empty shim (which allows)."""
    cfg = _cfg(tmp_path)
    path = Path(K.write_hook_script(cfg))
    whole = path.read_bytes()
    with path.open("rb") as running:  # a hook that already opened the old file
        K.write_hook_script(cfg)
        assert os.fstat(running.fileno()).st_ino != path.stat().st_ino
        assert running.read() == whole
    assert path.stat().st_mode & 0o777 == 0o600
    assert not list(path.parent.glob(".kgimpl-*"))


# kills the shim must know by itself, when it has no guard to ask
SHIM_KILLS = ("fuser -k 80/tcp", "systemctl --user stop x", "pkill claude", "# \\\nkill 1")


@pytest.mark.parametrize(
    ("copy", "damage"),
    [("kgcheckout", None), ("kgcheckout", 0), ("kgcheckout", 2), ("kgimpl", None)],
    ids=["checkout-missing", "checkout-empty", "checkout-torn", "impl-missing"],
)
def test_kg_shim_without_a_whole_guard_copy_denies_git_and_kill(tmp_path, copy, damage):
    """A missing, empty or half copy must not let a git write or a kill through. The rest of
    Bash still runs (VIBE-BUG #1353: a broken guard must not take every call down)."""
    cfg = _cfg(tmp_path)
    path = K.write_hook_script(cfg)
    target = Path(path).with_name(f"{copy}-{K._module_version()}.py")
    if damage is None:
        target.unlink()
    else:  # 0: empty; 2: the first half
        data = target.read_bytes()
        target.write_bytes(data[: len(data) // damage] if damage else b"")

    def run(command):
        r = subprocess.run(
            [sys.executable, path],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={**os.environ, "CCT_DIR": str(tmp_path / "cct")},
        )
        assert r.returncode == 0
        return r.stdout

    for command in (
        "git merge x",
        "g\\it merge x",
        "${VCS} merge x",
        "kill -9 1",
        "kill -9 1 # cct-allow-kill x",
        *SHIM_KILLS,
    ):
        assert '"permissionDecision": "deny"' in run(command), command
    for command in ("ls -la", "systemctl status x\nexit"):
        assert run(command) == "", command
    log = (tmp_path / "cct" / "killguard.log").read_text(encoding="utf-8")
    assert "shim has no guard" in log


def test_kg_shim_refuses_kills_and_git_on_any_failure(tmp_path, monkeypatch):
    """VIBE-BUG #1353 (2): a broken guard must never block the agent's other Bash work. A command
    that names a kill or git is denied, also when the input cannot be read (SWEEP-FAIL-OPEN P1-4),
    and when the guard loads and then breaks."""
    cfg = _cfg(tmp_path)
    path = K.write_hook_script(cfg)
    Path(path).with_name(f"kgimpl-{K._module_version()}.py").unlink()
    breaks = tmp_path / "breaks.py"  # the same shim, with a guard that breaks when it is asked
    whole = K.write_hook_script(cfg)
    body = Path(whole).read_text(encoding="utf-8")
    breaks.write_text(body.replace("rc = mod.hook_main(", "rc = mod.no_such("), encoding="utf-8")
    Path(whole).with_name(f"kgimpl-{K._module_version()}.py").rename(tmp_path / "kept.py")
    monkeypatch.setenv("CCT_DIR", str(tmp_path / "cct"))

    def run(script, raw):
        return subprocess.run(
            [sys.executable, str(script)], input=raw, capture_output=True, timeout=60, check=False
        )

    def call(command):
        # the folder name must not count: only the command is judged
        body = {"tool_name": "Bash", "cwd": "/w/skills", "tool_input": {"command": command}}
        return json.dumps(body).encode()

    for raw in (
        call("k\\ill -9 1"),
        call("p'kill' -f dash"),
        call("loginctl terminate-user 1000"),
        call("systemctl --user \\\n exit"),
        b'{"tool_input": {"command": "kill 1',  # cut off: judged as it came
        b"\xff\xfe",  # not text: nothing is known about it
    ):
        r = run(path, raw)
        assert r.returncode == 0 and b'"deny"' in r.stdout and b"guard copy" in r.stdout, raw
    for raw in (call("ls -la"), call("make test; exit 1"), b"{"):
        r = run(path, raw)
        assert (r.returncode, r.stdout, r.stderr) == (0, b"", b""), raw
    (tmp_path / "kept.py").rename(Path(whole).with_name(f"kgimpl-{K._module_version()}.py"))
    for command in ("kill 1", "git merge x"):
        out = run(breaks, call(command)).stdout
        assert b'"deny"' in out and b"the guard failed while checking" in out, command
    assert run(breaks, call("ls -la")).stdout == b""
    log = (tmp_path / "cct" / "killguard.log").read_text(encoding="utf-8")
    assert "shim has no guard | FileNotFoundError" in log and "shim failed | AttributeError" in log


def test_kg_hook_main_refuses_git_in_input_it_cannot_read(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("CCT_DIR", str(tmp_path / "cct"))
    for raw, deny in (("{git merge x", True), ("[]", False), ('["kill 1; git x"]', True)):
        assert K.hook_main(io.StringIO(raw)) == 0
        assert ('"deny"' in capsys.readouterr().out) is deny, raw
    log = (tmp_path / "cct" / "killguard.log").read_text(encoding="utf-8")
    assert "crashed, git refused" in log and "crashed, kill refused" in log
    assert "failed open" in log


def test_kg_shim_logs_nothing_on_a_healthy_run(tmp_path, monkeypatch):
    """R5 MUST 2: a WORKING shim must not log — `sys.exit` moved outside the try, so
    the normal allow and even a refusal (block JSON on stdout, exit 0) leave
    killguard.log unwritten; only the except arm ever logs."""
    cfg = _cfg(tmp_path)
    path = K.write_hook_script(cfg)
    (tmp_path / "cct" / "killguard.log").unlink(missing_ok=True)  # the launch's own note
    monkeypatch.setenv("CCT_DIR", str(tmp_path / "cct"))
    for cmd, want_out in (("ls -la", ""), ("kill -9 1", '"permissionDecision": "deny"')):
        # an allow (silent), then a refusal (the CURRENT deny JSON on stdout)
        r = subprocess.run(
            [sys.executable, path],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert r.returncode == 0  # the block JSON rides stdout, never the exit code
        assert want_out in r.stdout
    assert not (tmp_path / "cct" / "killguard.log").exists()  # healthy runs log NOTHING


CMD = "/usr/bin/python3 /home/user/.cct/hooks/killguard-a1b2c3d4.py"


def test_kg_merge_hook_adds_preserves_and_is_idempotent():
    entry = K.hook_entry(CMD)
    # no hooks key: one addition before the closing brace, byte-for-byte everything else
    raw = b' {\n\t"model": "alpha",\n\t"label": "caf\xc3\xa9"\n}\n'
    assert K.merge_hook(raw, CMD) == raw.replace(
        b"}\n", b', "hooks": {"PreToolUse": [' + entry.encode() + b"]}}\n"
    )
    # an empty object and an empty file
    assert K.merge_hook(b"{}\n", CMD) == b'{"hooks": {"PreToolUse": [' + entry.encode() + b"]}}\n"
    assert K.merge_hook(b"", CMD) == b'{"hooks": {"PreToolUse": [' + entry.encode() + b"]}}"
    assert K.merge_hook(b"  \n", CMD) == K.merge_hook(b"", CMD)
    # hooks present without PreToolUse
    raw = b'{"hooks": {"PostToolUse": []}}'
    assert K.merge_hook(raw, CMD) == (
        b'{"hooks": {"PostToolUse": [], "PreToolUse": [' + entry.encode() + b"]}}"
    )
    # PreToolUse array: appended after existing entries, unchanged when ours is present
    raw = b'{"hooks": {"PreToolUse": [{"matcher": "Read"}]}}'
    want = b'{"hooks": {"PreToolUse": [{"matcher": "Read"}, ' + entry.encode() + b"]}}"
    assert K.merge_hook(raw, CMD) == want
    assert K.merge_hook(want, CMD) == want  # idempotent: byte-identical
    raw = b'{"hooks": {"PreToolUse": []}}'
    assert K.merge_hook(raw, CMD) == b'{"hooks": {"PreToolUse": [' + entry.encode() + b"]}}"
    # CRLF and duplicate keys survive untouched outside the insertion point
    raw = b' {\r\n\t"a": 1,\r\n\t"a": 2\r\n}\r\n'
    out = K.merge_hook(raw, CMD)
    assert out.startswith(raw[:-3]) and out.endswith(b"}\r\n")


def test_kg_merge_hook_replaces_stale_and_foreign_entries():
    # a DIFFERENT killguard version: replaced in place, not appended
    stale = "/usr/bin/python3 /home/user/.cct/hooks/killguard-deadbeef.py"
    raw = b'{"hooks": {"PreToolUse": [' + K.hook_entry(stale).encode() + b"]}}"
    want = b'{"hooks": {"PreToolUse": [' + K.hook_entry(CMD).encode() + b"]}}"
    assert K.merge_hook(raw, CMD) == want
    assert K.merge_hook(want, CMD) == want
    # B8: the same version behind another interpreter or folder is stale as well, both may be gone
    for old in ("/gone/venv/bin/python" + CMD[16:], CMD.replace("user", "u2")):
        raw = b'{"hooks": {"PreToolUse": [' + K.hook_entry(old).encode() + b"]}}"
        assert K.merge_hook(raw, CMD) == want
    # an unversioned entry (pre-versioning format) is replaced too
    old = "/usr/bin/python3 /home/user/.cct/hooks/killguard.py"
    raw = b'{"hooks": {"PreToolUse": [' + K.hook_entry(old).encode() + b"]}}"
    assert K.merge_hook(raw, CMD) == want
    # a command that is not a killguard shim is never spliced anywhere
    assert K.merge_hook(b'{"hooks": {}}', "/usr/bin/python3 /home/user/other.py") is None


def test_kg_merge_hook_leaves_unmergeable_files_alone():
    for raw in (
        b"[1, 2]",
        b'"a string"',
        b"{",
        b'{"hooks": "not an object"}',
        b'{"hooks": {"PreToolUse": "not a list"}}',
        b'{"hooks": [}',
        b'{"model": +1}',
        b"\xff\xfe not utf-8",
    ):
        assert K.merge_hook(raw, CMD) is None


def test_kg_json_span_scanners():
    spans, close = K._object_spans('{"a": {"x": 1}, "b": [1, 2]}', 0)
    assert set(spans) == {"a", "b"} and close == len('{"a": {"x": 1}, "b": [1, 2]}') - 1
    assert K._object_spans("[1]", 0) is None
    assert K._object_spans("{", 0) is None
    assert K._object_spans('{"\\x": 1}', 0) is None  # an invalid key string
    assert K._object_spans('{"a"}', 0) is None
    assert K._object_spans('{"a": }', 0) is None
    assert K._object_spans('{"a": 1', 0) is None
    assert K._list_spans("{", 0) is None
    assert K._list_spans("[", 0) is None
    assert K._list_spans("[1", 0) is None
    assert K._list_spans("[1, ", 0) is None
    items, close = K._list_spans('[ 1 , "x" ]', 0)
    assert len(items) == 2 and close == len('[ 1 , "x" ]') - 1


# ── the guard in the cct kill paths ──────────────────────────────────────────


def test_kg_sweep_apply_skips_protected_pids(tmp_path, monkeypatch):
    from cct import sweep

    cfg = _cfg(tmp_path)
    root = _fake_proc(tmp_path, _entries())
    killed = []
    rows = [
        sweep.Row("orphan", 900, 100.0, "dummy", start=1),
        sweep.Row("orphan", 800, 100.0, "dash", start=2),  # the dash: never signalled
        sweep.Row("orphan", 1, 100.0, "init", start=3),  # pid 1: never signalled
    ]
    procs = [
        sweep.Proc(900, 1, 1, 0.0, ["python3", "/home/user/worker.py"]),
        sweep.Proc(800, 1, 2, 0.0, ["/usr/bin/python3", "/opt/cct/dash/app.py"]),
        sweep.Proc(1, 0, 3, 0.0, ["/sbin/init"]),
    ]
    monkeypatch.setattr(sweep, "scan", lambda proc_root="/proc", uid=None, now=None: list(procs))
    out = sweep.apply(
        cfg, rows, 2_000_000.0, proc_root=root, kill=lambda pid, sig: killed.append(pid)
    )  # the DEFAULT guard resolves through killguard with the scanned argv
    assert killed == [900]
    assert out[0][1] == "killed"
    assert out[1][1].startswith("skipped (killguard: the cct dash")
    assert out[2][1].startswith("skipped (killguard: pid 1")
    log = open(os.path.join(cfg.cct_dir, "reaper.log"), encoding="utf-8").read()
    assert "skipped (killguard:" in log


def test_kg_sweep_injected_guard_and_test_tmux_rows(tmp_path, monkeypatch):
    from cct import sweep

    cfg = _cfg(tmp_path)
    root = _fake_proc(tmp_path, _entries())
    killed = []
    # an injected guard: sweep logs the refusal, the signal never happens
    procs = [sweep.Proc(900, 1, 1, 0.0, ["python3", "/home/user/worker.py"])]
    monkeypatch.setattr(sweep, "scan", lambda proc_root="/proc", uid=None, now=None: list(procs))
    out = sweep.apply(
        cfg,
        [sweep.Row("orphan", 900, 100.0, "dummy", start=1)],
        2_000_000.0,
        kill=lambda pid, sig: killed.append(pid),
        guard=lambda pid, argv: "the cct dash",
    )
    assert killed == [] and out[0][1] == "skipped (killguard: the cct dash)"
    # a test tmux server is sweep's own business: the default guard must not skip it
    sockdir = tmp_path / "socks"
    sockdir.mkdir()
    (sockdir / "cct-test-a1b2c3").write_text("")
    killed.clear()
    procs = [sweep.Proc(601, 1, 7, 9000.0, ["/usr/bin/tmux", "-L", "cct-test-a1b2c3", "new"])]
    monkeypatch.setattr(sweep, "scan", lambda proc_root="/proc", uid=None, now=None: list(procs))
    out = sweep.apply(
        cfg,
        [sweep.Row("tmux", 601, 9000.0, "tmux -L cct-test-a1b2c3", "cct-test-a1b2c3", 7)],
        2_000_000.0,
        proc_root=root,
        sockdir=str(sockdir),
        kill=lambda pid, sig: killed.append(pid),
        tmux=lambda args: 0,
    )
    assert out[0][1] == "killed" and killed == []
    assert not (sockdir / "cct-test-a1b2c3").exists()  # the socket file was moved to trash


def test_kg_e2e_kills_its_throwaway_agent_even_when_interrupted(tmp_path):
    """The opt-in live e2e (test_killguard_live_e2e) must never leak its throwaway agent,
    even on a hard interrupt mid-run (lanes r1 SHOULD): the kill rides a pytest
    finalizer AND a `finally`, both by the exact spawned name. Proven here with a fake
    sandbox — this suite never runs the live file (the interrupt is a fake
    KeyboardInterrupt at the pane wait, the point a Ctrl-C lands on the real run)."""
    import types

    import test_killguard_live_e2e as E2E

    calls = []

    class FakeSandbox:
        claude_dir = str(tmp_path)  # the wired settings live here, like on the iso

        def name(self, suffix):
            return f"kg-fake-{suffix}"  # the exact name every kill must name

        def run(self, *args, timeout=None, check=None, env=None):
            calls.append(args)
            return types.SimpleNamespace(returncode=0, stderr="", stdout="")

        def wait_ready(self, name, timeout=None):
            return None

        def pane_text(self, name):
            raise KeyboardInterrupt  # the hard interrupt, mid-run

    finals = []

    class FakeRequest:
        def getfixturevalue(self, name):
            return FakeSandbox()

        def addfinalizer(self, fn):
            finals.append(fn)

    # the spawn path's settings read must succeed before the interrupt lands
    (tmp_path / "settings.json").write_text(
        f'{{"hooks": {{"PreToolUse": [{{"matcher": "Bash", "hooks": [{{"type": "command", '
        f'"command": "python3 x/killguard-{K._module_version()}.py"}}]}}]}}}}'
    )
    with pytest.raises(KeyboardInterrupt):
        E2E.test_killguard_deny_reaches_a_real_claude_bash_call(FakeRequest())
    # the finally killed it, by its exact name (and the spawn used that same name)
    name = "kg-fake-kg-e2e"
    assert ("kill", name) in calls
    assert calls[0][:3] == (name, "--detach", "--new")
    # and the pytest finalizer kills it again on teardown: an interrupt BEFORE the try
    # (spawn or ready wait) is covered by it alone
    calls.clear()
    assert len(finals) == 1
    finals[0]()
    assert ("kill", name) in calls


# ── X54-X57: wrapping pids, built command words, lines handed on, `time` ─────


@pytest.mark.parametrize(
    ("command", "why"),
    [
        ("/bin/kill -9 4294967295", "is no pid"),
        ("sudo kill -- -4294967296", "is no pid"),
        ("/bin/kil? 900", "pattern"),
        ("/bin/[[:alpha:]]ill 900", "pattern"),
        ("/bin/???? 900", "pattern"),
        ("/bin/kil{l,} 900", "is not a pid"),
        ("/bin/kil{l..l} 500", "pid 500"),
        ("/bin/{k{i,x},y}ll 500", "pid 500"),
        ("{/bin/kil?,500}", "pattern"),
        ("/bin/kil{a..z..1} 500", "pid 500"),
        ("x{1..100} 500; kill 900", "pattern"),
        ("y{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b} 500; kill 900", "pattern"),
        ("echo 500 | xargs /bin/kil?", "pattern"),
        ("echo 500 | xargs /bin/kil{l..l}", "fed"),
        ("echo 500 | parallel /bin/kil{l..l}", "pattern"),
        ("echo 'tmux kill-server' | sudo -iu bob", "tmux"),
        ("echo 'kill 500' | sudo -Eiu bob", "pid 500"),
        ("sudo -su bob kill 500", "pid 500"),
        ("time { X=1 trap 'kill 500' EXIT; }", "pid 500"),
        ("OLD=,; IFS=$OLD; c=kill,500; $c", "pid 500"),
        ("read IFS; c=killx500; $c", "split at it"),
        ("IFS=$(echo x); c=killx500; $c", "split at it"),
        ("IFS=x; $(echo killx500)", "split at it"),
        ("IFS=x; a=killx500; $a$b", "split at it"),
        ("c=kill,500; IFS=, eval '$c'", "pid 500"),
        ("c='/bin/kil?'; $c 900", "pattern"),
        ("IFS=x; c=killx500; $c", "pid 500"),
        ("export IFS=x\nc=pkillxtmux\nenv $c", "pattern"),
        ("echo 'kill 900' | at now", "runs later"),
        ("batch <<< 'pkill x'", "runs later"),
        ("crontab <(echo 'pkill -f tmux')", "runs later"),
        ("echo '@reboot tmux kill-server' | sudo crontab -", "runs later"),
        ("sudo -ns 'tmux kill-server'", "tmux"),
        ("echo 'tmux kill-server' | sudo -i", "tmux"),
        ("doas -s <<EOF\nkill 500\nEOF", "pid 500"),
        ("sg - staff -c 'kill 500'", "pid 500"),
        ("sg staff 'pkill x'", "pattern"),
        ("echo 'kill 500' | sg staff", "pid 500"),
        ("echo 'kill 500' | newgrp staff", "pid 500"),
        ("time -p { trap 'kill 500' EXIT; }", "pid 500"),
        ("time ! trap 'kill 500' EXIT", "pid 500"),
        ("echo 'kill 500' | sudo -s", "pid 500"),
        ("printf '%s\\n' 'kill 500' | sudo -s", "piped into a shell"),
    ],
)
def test_kg_a_built_or_handed_on_kill_is_refused(command, why):
    refusals = K.check_command(command, protected=protected_map())
    assert why in " ".join(refusals), refusals


@pytest.mark.parametrize(
    "command",
    [
        "sudo -s kill 900",
        "sudo -i",
        "sudo -uroot kill 900",
        "sudo -Eu bob kill 900",
        "sudo -u bob -i kill 900",
        "while IFS=, read -r a b; do $PY t.py; done",
        "IFS=$OLD; $PY t.py",
        'old="$IFS"; IFS="$old"; $PY t.py',
        "a=$b; b=$a; IFS=$a; $PY t.py",
        'x=$(IFS=,; echo "${A[*]}"); $PY run.py $x',
        'join() { local IFS="$1"; shift; echo "$*"; }; $PY run.py',
        "IFS=$(echo x); c=python; $c run.py",
        "IFS=x; c=killx900; $c",
        "IFS=/; p=/usr/bin/python3; $p run.py",
        "IFS=,; $(which python3) run.py",
        "mkdir -p d/{a,b} x.{env,bak}; touch f{1..3}",
        "for i in {1..100}; do echo $i; done",
        "echo 'make test' | at now",
        "crontab -l | grep -v foo | crontab -",
        "sg docker -c 'docker ps'",
        "ls /bin/* ~/x?",
        "./test_*.sh 900",
        "[ -f x ] && kill 900",
        "case $x in\n a*|*) kill 900;;\nesac",
        "IFS=$'\\n'; $EDITOR notes.txt; kill 900",
        'while IFS= read -r l; do "$CMD" "$l"; done',
        "time { make; }",
        'eval "$(ssh-agent)"; ls *.py',
    ],
)
def test_kg_the_new_refusals_leave_everyday_commands_alone(command):
    assert K.check_command(command, protected=protected_map()) == []
