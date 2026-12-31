"""Bug-class properties: a kill behind a command word the guard cannot read (#1579 review).

`$SUDO pkill -f worker` is how scripts are written: the first word is a variable that holds
`sudo`, another wrapper, or nothing. The kill guard looked at the first word of a command to
know what runs, found a variable without a value it could see, and stopped: everything behind a
computed first word was allowed, whatever it was. The same held for `$(command -v sudo) kill 1`,
a backquoted form, and a quoted variable.

The rule: a command word that is computed (a variable, a `${x:-word}` form, a command
substitution) may be a wrapper or may be empty, so the words after it are read as the command.
A value the same text assigns is used: `k=kill; $k 600` is a kill of 600.

  V1  a variable whose value the text assigns: a refused kill is refused when its first word,
      or a wrapper in front of it, comes out of that variable (holds on main)
  C1  a refused kill, and a command that ends the user session, is refused behind every computed
      first word, with wrapper options between them, in every shell position
  C2  a kill that is proven safe stays allowed behind a computed first word: reading on adds no
      refusal of its own (`$SUDO kill <own pid>`)
  N8  the same when TWO computed words stand in a row and the second one has
      a value the text assigns: `k=kill; $SUDO $k 1`.
  N9  a shell that comes out of a variable, with the kill as its quoted
      `-c` payload: `S=bash; $S -c 'kill 600'`. All of C1, N8 and N9 failed before the
      kill-guard stack (#1579, #1655); they hold on main now and are plain tests.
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
}

REFUSED = [
    "kill 1",
    "kill -9 500",
    "kill -s KILL 600",
    "kill -9 -1",
    "pkill -f tmux",
    "killall systemd",
    "tmux kill-server",
]
PAYLOADS = ["bash -c 'kill 600'", "sh -c 'pkill -f tmux'"]  # the kill is one quoted word
SESSION_ENDERS = ["systemctl --user exit", "loginctl terminate-user 1000"]
SAFE = ["kill 900", "kill -0 1", "kill -s TERM 900 901", "ls -la /proc/1"]

# A first word the guard cannot read: nothing in the text says what it holds.
COMPUTED = [
    "$SUDO",
    "${SUDO}",
    '"$SUDO"',
    "$(command -v sudo)",
    "`command -v sudo`",
    '"$(command -v sudo)"',
    "$(true)",
    "${SUDO:-sudo}",
    "${SUDO:-}",
    "${SUDO:+sudo}",
    '"${SUDO:-sudo}"',
    "${RUN[@]}",
    "${S}${T}",
    "x$S",
    "$S/bin/sudo",
    "$SUDO $NICE",
    "$((1))",
]
OPTIONS = ["", " -n", " env A=1", " nice -n 5", " --"]

q = shlex.quote

# The positions of test_prop_killguard_wrap.py (#1606), the ones a computed word can stand in.
NESTS = {
    "bare": lambda c: c,
    "then": lambda c: f"true; {c}",
    "and": lambda c: f"true && {c}",
    "or_after": lambda c: f"{c} || true",
    "newline": lambda c: f"true\n{c}",
    "background": lambda c: f"{c} & wait",
    "piped_on": lambda c: f"{c} | cat",
    "subshell": lambda c: f"( {c} )",
    "group": lambda c: f"{{ {c}; }}",
    "if_body": lambda c: f"if true; then {c}; fi",
    "if_condition": lambda c: f"if {c}; then :; fi",
    "for_body": lambda c: f"for i in 1 2; do {c}; done",
    "function": lambda c: f"f() {{ {c}; }}; f",
    "case_arm": lambda c: f"case x in x) {c};; esac",
    "redirected": lambda c: f"{c} >/dev/null 2>&1",
    "bash_c": lambda c: f"bash -c {q(c)}",
    "sh_c": lambda c: f"sh -c {q(c)}",
    "here_string": lambda c: f"bash <<< {q(c)}",
    "eval": lambda c: f"eval {q(c)}",
    "trap": lambda c: f"trap {q(c)} EXIT",
    "substitution": lambda c: f"echo $( {c} )",
    "echo_into_bash": lambda c: f"echo {q(c)} | bash",
}
NEST = st.lists(st.sampled_from(sorted(NESTS)), min_size=1, max_size=2)
# Where the guard does not read at all and refuses whatever names a kill (by design, see K2 of
# test_prop_killguard_wrap.py): no "stays allowed" can be asked there.
UNREAD = {"eval", "echo_into_bash", "substitution"}
READ_NEST = st.lists(st.sampled_from(sorted(set(NESTS) - UNREAD)), min_size=1, max_size=2)


def _nest(command, steps):
    for step in steps:
        command = NESTS[step](command)
    return command


def _refusals(command):
    return K.check_command(command, protected=PROTECTED)


def _behind(head, option, command):
    return f"{head}{option} {command}"


@BUGPROP
@given(
    st.sampled_from(REFUSED),
    st.sampled_from(["sudo", "", "nice", "env", "command"]),
    st.sampled_from(["S", "SUDO", "run_as", "_x1"]),
    NEST,
)
@example("kill 1", "sudo", "S", ["bare"])
@example("tmux kill-server", "", "S", ["if_body"])
def test_v1_a_value_the_text_assigns_is_the_command_word(command, wrapper, var, steps):
    word, _, rest = command.partition(" ")
    for text in (f"{var}={word}; ${var} {rest}", f"{var}={wrapper}; ${var} {command}"):
        assert _refusals(_nest(text, steps)), _nest(text, steps)


@BUGPROP
@given(
    st.sampled_from(REFUSED + PAYLOADS + SESSION_ENDERS),
    st.sampled_from(COMPUTED),
    st.sampled_from(OPTIONS),
    NEST,
)
@example("pkill -f tmux", "$SUDO", "", ["bare"])
@example("kill 1", "$(command -v sudo)", " -n", ["bash_c"])
@example("systemctl --user exit", '"$SUDO"', "", ["if_body", "subshell"])
def test_c1_a_kill_behind_a_computed_first_word_is_refused(command, head, option, steps):
    text = _nest(_behind(head, option, command), steps)
    assert _refusals(text), text


@BUGPROP
@given(st.sampled_from(SAFE), st.sampled_from(COMPUTED), st.sampled_from(OPTIONS), READ_NEST)
@example("kill 900", "$SUDO", "", ["bare"])
@example("kill -0 1", "${SUDO:-sudo}", " -n", ["for_body"])
def test_c2_reading_on_adds_no_refusal_of_its_own(command, head, option, steps):
    text = _nest(_behind(head, option, command), steps)
    assert _refusals(text) == [], text


@BUGPROP
@given(
    st.sampled_from(REFUSED),
    st.sampled_from(["$SUDO", "$(command -v sudo)", "${SUDO:-sudo}", "$SUDO -n"]),
    NEST,
)
@example("kill 1", "$SUDO", ["bare"])
def test_n8_two_computed_words_in_a_row(command, head, steps):
    word, _, rest = command.partition(" ")
    text = _nest(f"k={word}; {head} $k {rest}", steps)
    assert _refusals(text), text


@BUGPROP
@given(st.sampled_from(PAYLOADS), st.sampled_from(["S", "SH", "run_as"]), NEST)
@example("bash -c 'kill 600'", "S", ["bare"])
def test_n9_a_shell_out_of_a_variable_keeps_its_quoted_payload(command, var, steps):
    word, _, rest = command.partition(" ")
    text = _nest(f"{var}={word}; ${var} {rest}", steps)
    assert _refusals(text), text
