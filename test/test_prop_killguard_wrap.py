"""Bug-class properties: the kill guard finds a kill in EVERY command position (#1353, #1475).

The guard began as a matrix of command strings that grew one review repro at a time: each round
found another shell position where `kill <the fleet's pid>` went unseen (after `;`, inside
`if`, behind `sudo`, in a `bash -c` payload, in a `$(...)`). The class is "the same command in
another wrapper", so here the wrappers are generated: a command the guard refuses, or allows, is
nested one to three levels deep in shell syntax (lists, groups, loops, functions), behind
prefix programs (`sudo`, `env`, `timeout`, ...) and inside code that reaches a shell (`-c`
payloads, `eval`, here-strings, `trap`, substitutions, a script piped into `bash`).

  K1  a refused kill is refused in every nest (never run: the guard only reads the text); so
      is a command that ends the user session, in every nest the guard can parse
  K2  a kill that is proven safe stays allowed in every nest the guard says it can read:
      wrapping adds no false refusal. (Left out, refused by design: a script piped into a
      shell, `eval` of a substitution, and a `case` arm inside a substitution.)
  K3  the same words as DATA (an echo, a grep pattern, a commit message) are never refused
  K4  no comment lifts a refusal: the old override on its own last line changes nothing
  N4  the commands that end the whole user session, `systemctl --user exit`
      and `loginctl terminate-user`, are refused in every nest like a kill is, also where the
      guard cannot parse and falls back to reading the text.
"""

import shlex

from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import killguard as K

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=400)

PROTECTED = {
    1: K.Protected(1, "pid 1 (init)", ""),
    500: K.Protected(
        500,
        "the user's systemd --user manager",
        "systemd",
        ["/usr/lib/systemd/systemd", "--user"],
        500,
    ),
    600: K.Protected(
        600,
        "a tmux server (the default socket) hosting live agent sessions",
        "tmux: server",
        ["/usr/bin/tmux", "new-session", "-d", "-s", "host-a"],
        600,
    ),
    700: K.Protected(700, "cct-daemon", "python3", ["python3", "/opt/cct/bin/cct", "daemon"], 700),
    800: K.Protected(
        800,
        "the cct dash (the fleet dashboard)",
        "python3",
        ["/usr/bin/python3", "/opt/cct/dash/app.py"],
        800,
    ),
}

REFUSED = [
    "kill 1",
    "kill -9 500",
    "kill -s KILL 600",
    "kill 700 800",
    "kill -9 -1",
    "kill $PPID",
    "pkill -f tmux",
    "pkill -x systemd",
    "killall systemd",
    "tmux kill-server",
]
SESSION_ENDERS = [
    "systemctl --user exit",
    "systemctl --user start exit.target",
    "loginctl terminate-user 1000",
]
SAFE = [
    "kill 900",
    "kill -0 1",
    "kill -s TERM 900 901",
    "kill -15 901",
]  # by pid only: a kill by pattern (pkill, killall) is refused outright once #1579 is in

q = shlex.quote


def _dq(c):
    escaped = c.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'bash -c "{escaped}"'


# A wrapper is (what it takes, what it gives, how): "simple" is one external command with its
# arguments, "any" is any command list. A prefix program can only run a simple command.
SYNTAX = {
    "then": lambda c: f"true; {c}",
    "first": lambda c: f"{c}; true",
    "and": lambda c: f"true && {c}",
    "or": lambda c: f"false || {c}",
    "and_after": lambda c: f"{c} && true",
    "or_after": lambda c: f"{c} || true",
    "newline": lambda c: f"true\n{c}",
    "no_space": lambda c: f"true;{c}",
    "continued": lambda c: f"true && \\\n{c}",
    "background": lambda c: f"{c} & wait",
    "after_background": lambda c: f"true & {c}",
    "piped_on": lambda c: f"{c} | cat",
    "subshell": lambda c: f"( {c} )",
    "group": lambda c: f"{{ {c}; }}",
    "if_body": lambda c: f"if true; then {c}; fi",
    "if_condition": lambda c: f"if {c}; then :; fi",
    "else_body": lambda c: f"if false; then :; else {c}; fi",
    "while_body": lambda c: f"while true; do {c}; break; done",
    "until_condition": lambda c: f"until {c}; do :; done",
    "for_body": lambda c: f"for i in 1 2; do {c}; done",
    "negated": lambda c: f"! {c}",
    "function": lambda c: f"f() {{ {c}; }}; f",
    "function_keyword": lambda c: f"function f {{ {c}; }}\nf",
    "case_arm": lambda c: f"case x in x) {c};; esac",
    "quiet": lambda c: f"{{ {c}; }} 2>/dev/null",
}
PREFIX = {
    "sudo": lambda c: f"sudo {c}",
    "env": lambda c: f"env FOO=1 {c}",
    "assignment": lambda c: f"FOO=1 {c}",
    "timeout": lambda c: f"timeout 5 {c}",
    "nice": lambda c: f"nice -n 19 {c}",
    "nohup": lambda c: f"nohup {c}",
    "setsid": lambda c: f"setsid {c}",
    "stdbuf": lambda c: f"stdbuf -o0 {c}",
    "ionice": lambda c: f"ionice -c3 {c}",
    "strace": lambda c: f"strace -f {c}",
    "flock": lambda c: f"flock /tmp/lock {c}",
    "taskset": lambda c: f"taskset -c 1 {c}",
    "redirected": lambda c: f"{c} >/dev/null 2>&1",
}
SHELL_PREFIX = {  # a builtin in front of a simple command: no prefix program can run IT
    "command": lambda c: f"command {c}",
    "exec": lambda c: f"exec {c}",
    "timed": lambda c: f"time {c}",
}
PAYLOAD = {
    "bash_c": lambda c: f"bash -c {q(c)}",
    "sh_c": lambda c: f"sh -c {q(c)}",
    "bash_lc": lambda c: f"bash -lc {q(c)}",
    "bash_c_double_quoted": _dq,
    "here_string": lambda c: f"bash <<< {q(c)}",
    "su_c": lambda c: f"su -c {q(c)}",
    "script_c": lambda c: f"script -c {q(c)} /dev/null",
    "substitution": lambda c: f"echo $( {c} )",
    "process_substitution": lambda c: f"cat <( {c} )",
}
BUILTIN_PAYLOAD = {  # code that reaches the shell through a builtin: no prefix program runs it
    "eval": lambda c: f"eval {q(c)}",
    "trap": lambda c: f"trap {q(c)} EXIT",
    "source": lambda c: f"source <(echo {q(c)})",
}
FED = {  # a script printed into a shell
    "echo_into_bash": lambda c: f"echo {q(c)} | bash",
    "echo_into_sh_s": lambda c: f"echo {q(c)} | sh -s",
    "printf_into_bash": lambda c: f"printf '%s\\n' {q(c)} | bash",
    "through_tee": lambda c: f"echo {q(c)} | tee /tmp/copy | bash",
}
DATA = {
    "echo": lambda c: f"echo {q(c)}",
    "echo_to_file": lambda c: f"echo {q(c)} > /home/user/notes.txt",
    "grep": lambda c: f"grep -r {q(c)} /etc",
    "commit_message": lambda c: f"git commit -m {q(c)}",
    "cct_send": lambda c: f"cct send reviewer {q(c)}",
    "comment": lambda c: f"ls -la  # {c}",
    "echo_bare_words": lambda c: f"echo {c}",
    "grep_bare_words": lambda c: f"git log --grep {c}",
}

GIVES_SIMPLE = {**PREFIX, **PAYLOAD}
TAKES_ANY = {**SYNTAX, **PAYLOAD, **BUILTIN_PAYLOAD, **FED}
TAKES_SIMPLE = {**PREFIX, **SHELL_PREFIX}
EVERY = {**TAKES_ANY, **TAKES_SIMPLE}
STEP = st.sampled_from(sorted(EVERY))
NEST = st.lists(STEP, min_size=1, max_size=3)


def _nest(command, steps, table=None):
    """`command` wrapped by each step in turn; a prefix program that cannot run what it is given
    (a list, a builtin) is skipped, so every result is shell a person could have typed."""
    table = table or EVERY
    simple = True
    for step in steps:
        if step not in table or (step in TAKES_SIMPLE and not simple):
            continue
        command = table[step](command)
        simple = step in GIVES_SIMPLE
    return command


def _refusals(command):
    return K.check_command(command, protected=PROTECTED)


@BUGPROP
@given(st.sampled_from(REFUSED), NEST)
@example("kill $PPID", ["then"]).via("the 2026-12-21 incident form")
@example("kill 1", ["sudo", "bash_c", "if_body"])
@example("kill -9 500", ["eval", "function", "substitution"])
@example("tmux kill-server", ["printf_into_bash", "group"])
@example("kill 1", ["group", "sudo"]).via("a prefix that cannot run a list is skipped")
def test_k1_a_refused_kill_is_refused_in_every_nest(command, steps):
    nested = _nest(command, steps)

    assert _refusals(nested), nested


READABLE = {k: v for k, v in EVERY.items() if k not in {*FED, "case_arm", "eval"}}
PARSED = {k: v for k, v in EVERY.items() if k not in {*FED, "case_arm", "source"}}


@BUGPROP
@given(st.sampled_from(SESSION_ENDERS), NEST)
@example("systemctl --user exit", ["bash_c", "sudo", "if_body"])
@example("loginctl terminate-user 1000", ["eval", "function"])
def test_k1_a_session_ending_command_is_refused_in_every_parsed_nest(command, steps):
    nested = _nest(command, steps, PARSED)

    assert _refusals(nested), nested


@BUGPROP
@given(st.sampled_from(SAFE), NEST)
@example("kill 900", ["sudo", "bash_c", "if_body"])
@example("kill -0 1", ["eval", "function", "substitution"])
def test_k2_a_proven_safe_kill_stays_allowed_in_every_readable_nest(command, steps):
    nested = _nest(command, steps, READABLE)

    assert _refusals(nested) == [], nested


@BUGPROP
@given(st.sampled_from([*REFUSED, *SESSION_ENDERS]), st.sampled_from(sorted(DATA)), NEST)
@example("kill -9 1", "echo_to_file", ["then"])
@example("kill 700 800", "echo_bare_words", ["sudo", "if_body"]).via("words of a plain command")
def test_k3_the_same_words_as_data_are_never_refused(command, how, steps):
    nested = _nest(DATA[how](command), steps, {**SYNTAX, **TAKES_SIMPLE})

    assert _refusals(nested) == [], nested


@BUGPROP
@given(st.sampled_from(REFUSED), NEST)
@example("kill 1", ["bash_c"])
def test_k4_no_override_comment_lifts_the_refusal_of_any_nest(command, steps):
    nested = _nest(command, steps, {**SYNTAX, **TAKES_SIMPLE, **PAYLOAD})

    assert _refusals(nested), nested
    assert _refusals(nested + "\n# cct-allow-kill reviewed by a human"), nested


@BUGPROP
@given(st.sampled_from(SESSION_ENDERS), NEST)
@example("systemctl --user exit", ["printf_into_bash"])
@example("loginctl terminate-user 1000", ["echo_into_bash", "group"])
def test_n4_a_session_ending_command_is_refused_in_every_nest(command, steps):
    nested = _nest(command, steps)

    assert _refusals(nested), nested
