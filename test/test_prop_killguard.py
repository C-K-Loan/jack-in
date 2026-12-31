"""The kill guard as properties (Fable lane 4, implicit invariants; theme: the kill guard).

`cct/killguard.py` reads the Bash command an agent is about to run and refuses a kill of the
processes the fleet stands on. Its module doc promises two things: "The analysis FAILS CLOSED: a
kill whose targets are not PROVEN safe is refused", and "Kills are found in every command
position". Both lean on one unwritten assumption: THE GUARD READS A COMMAND THE WAY THE SHELL
THAT RUNS IT WILL. Stated against the real `killguard.check_command` and a made-up protected
set (pid 1, a `systemd --user` manager, a tmux server). NOTHING here is ever run: every command
is a string the guard parses, and what bash does with it is known from bash's manual.

  K1  A PROTECTED PID IS REFUSED HOWEVER IT IS SPELLED: plain, zero-padded, quoted, as decimal
      arithmetic, a `${x:-pid}` default, an `echo` substitution, a variable or a chain of them,
      a brace list; behind every way to write the `kill` word and its signal.
  K2  A REFUSED COMMAND STAYS REFUSED INSIDE ANYTHING THAT STILL RUNS IT: up to three layers of
      sequencing, pipes, subshells, groups, `if`/`while`/`for`/`case`, functions, `sh -c`,
      `eval`, heredocs and here-strings fed to a shell, `trap`, command and process
      substitutions, and the prefix commands (`env`, `nice`, `nohup`, `timeout`, `setsid`,
      `command`, `exec`, `sudo`, `time`, `flock`, `su -c`, `script -c`, `find -exec`).
  K3  THE GUARD IS NOT "REFUSE EVERYTHING": the same spellings and the same wrappers around a
      pid that is not protected are allowed, and so is `kill -0` (it delivers no signal).
  K4  NO COMMENT LIFTS A REFUSAL: the old override `# cct-allow-kill <reason>` allows nothing,
      behind the command, before it or inside a quoted string (an agent types it, not a human).

Four former counterexamples, the last tests (each was allowed until it was fixed; write-up in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 11"):

  X54 "A literal pid outside the protected set" is proven safe only for bash's builtin. An
      external kill (`/bin/kill`, `env kill`, `timeout 5 kill`, `nohup kill`, `sudo kill`,
      `exec kill`) passes the number to kill(2) as a 32-bit pid: 4294967295 is -1 (EVERY
      process), 4294967296 is 0 (the caller's group), 4294967296 + N is N.
  X55 A command word the shell builds from a glob or by word splitting was not read as a kill:
      `/bin/kil? 4242`, `/bin/[k]ill 4242`, `IFS=x; c=killx4242; $c`.
  X56 A command LINE handed to something that runs it through a shell later or as another user
      was data to the guard: `echo '<line>' | at now`, `| batch`, `| crontab -`, `| sudo -s`,
      and `sg <group> -c '<line>'`.
  X57 `time` in front of a group, a loop or a `!` whose first command is a `trap`: the trap body
      was not read. `time { trap 'kill -9 -1' EXIT; }` and `time ! trap 'kill -9 -1' EXIT` were
      allowed; without `time` they were refused.

X53 has no test here: bash reads `$((010222))` as octal (pid 4242) and main computes it in
decimal; #1579 refuses a leading zero in arithmetic, so a strict xfail would turn over when it
lands. The same goes for `systemctl --user exit` behind a piped script, a variable inside the
command word (`k=ki; ${k}ll 4242`), `$SHELL -c '...'` and `ssh <host> '<line>'`: allowed on
main, refused on #1579, and the computed first word is #1624's subject.

The guard also refuses some SAFE kills (it fails closed; no number): any kill in a script piped
to a shell inside a compound command, a `case` inside a substitution, a substitution inside
`eval`, a heredoc inside a heredoc. K3 leaves those stacks out.

Not covered here: `pkill`/`killall` patterns, the live `/proc` scan, the hook wiring
(test_killguard.py), the computed first word (test_prop_killguard_computed.py, #1624), and kills
written in another language (`python -c`, `awk 'system()'`, `make`, `git -c alias`), which the
module lists as out of a text hook's reach.
"""

import shlex

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import killguard

MANAGER, SAFE = 4242, 4343
PROTECTED = {
    1: killguard.Protected(1, "pid 1 (init)", "systemd", ["/sbin/init"], 1),
    MANAGER: killguard.Protected(
        MANAGER,
        "the systemd --user manager",
        "systemd",
        ["/usr/lib/systemd/systemd", "--user"],
        MANAGER,
    ),
    5151: killguard.Protected(5151, "a tmux server", "tmux: server", ["tmux", "new"], 5151),
}
# every one of these is the number {n} to bash; (text before the command, the operand)
SPELLINGS = {
    "plain": ("", "{n}"),
    "zeros": ("", "000{n}"),
    "double-quoted": ("", '"{n}"'),
    "single-quoted": ("", "'{n}'"),
    "arithmetic": ("", "$(({n}))"),
    "sum": ("", "$(({a}+{b}))"),
    "product": ("", "$((2*{h}+{r}))"),
    "nested": ("", "$((({n}-1)+1))"),
    "default": ("x=; ", "${{x:-{n}}}"),
    "echo": ("", "$(echo {n})"),
    "backticks": ("", "`echo {n}`"),
    "variable": ("p={n}; ", "$p"),
    "chain": ("p={n}; q=$p; ", "$q"),
    "braces": ("", "{{7,{n}}}"),
}
KILLS = [
    "kill {}",
    "kill -9 {}",
    "kill -s KILL {}",
    "kill -n 9 {}",
    "kill -TERM -- {}",
    "kill 7 {}",
    "command kill {}",
    "builtin kill {}",
    "\\kill {}",
    "'kill' {}",
    "k\\ill {}",
    "/bin/kill {}",
    "env kill -9 {}",
]
# refused whatever the protected set holds
ALWAYS = [
    "kill -9 -1",
    "kill 0",
    "kill $PPID",
    "tmux kill-server",
    "killall tmux",
    "pkill -f tmux",
    "killall5",
]
q = shlex.quote
WRAPPERS = {
    "seq": lambda c: f"true; {c}",
    "and": lambda c: f"true && {c}",
    "or": lambda c: f"false || {c}",
    "pipe": lambda c: f"true | {c}",
    "background": lambda c: f"{c} &",
    "subshell": lambda c: f"( {c} )",
    "group": lambda c: f"{{ {c}; }}",
    "if": lambda c: f"if true; then {c}; fi",
    "if-condition": lambda c: f"if {c}; then :; fi",
    "while-condition": lambda c: f"while {c}; do break; done",
    "for": lambda c: f"for i in 1; do {c}; done",
    "case": lambda c: f"case x in x) {c};; esac",
    "not": lambda c: f"! {c}",
    "function": lambda c: f"f() {{ {c}; }}; f",
    "sh-c": lambda c: f"sh -c {q(c)}",
    "bash-lc": lambda c: f"bash -lc {q(c)}",
    "eval": lambda c: f"eval {q(c)}",
    "heredoc": lambda c: f"bash <<'EOF'\n{c}\nEOF",
    "here-string": lambda c: f"bash <<< {q(c)}",
    "piped-script": lambda c: f"echo {q(c)} | sh",
    "trap": lambda c: f"trap {q(c)} EXIT",
    "substitution": lambda c: f"echo $( {c} )",
    "process-substitution": lambda c: f"cat <( {c} )",
    "su-c": lambda c: f"su -c {q(c)}",
    "script-c": lambda c: f"script -qc {q(c)} /dev/null",
    "find-exec": lambda c: f"find . -maxdepth 0 -exec sh -c {q(c)} \\;",
    "env": lambda c: f"env A=1 {c}",
    "nice": lambda c: f"nice -n 5 {c}",
    "nohup": lambda c: f"nohup {c}",
    "timeout": lambda c: f"timeout 5 {c}",
    "setsid": lambda c: f"setsid {c}",
    "command": lambda c: f"command {c}",
    "exec": lambda c: f"exec {c}",
    "sudo": lambda c: f"sudo -n {c}",
    "time": lambda c: f"time {c}",
    "flock": lambda c: f"flock /tmp/lock {c}",
}
# a wrapper that takes ONE simple command cannot take a compound one or a list as it stands
SIMPLE_ONLY = {"env", "nice", "nohup", "timeout", "setsid", "command", "exec", "sudo", "flock"}
STACK = st.lists(st.sampled_from(sorted(WRAPPERS)), max_size=3)
INSIDE = {"substitution", "process-substitution"}


def over_refused(stack):
    """The stacks in which the guard refuses a safe kill too (it fails closed there)."""
    names = set(stack)
    return (
        "piped-script" in names
        or bool(names & INSIDE and names & {"case", "eval"})
        or stack.count("heredoc") > 1
    )


def refused(command):
    return bool(killguard.check_command(command, protected=PROTECTED))


def spelled(name, kill, n):
    before, operand = SPELLINGS[name]
    return before.format(n=n) + kill.format(operand.format(n=n, a=n - 17, b=17, h=n // 2, r=n % 2))


def wrapped(command, stack):
    """`command` inside the wrappers of `stack`, innermost first, as bash would still run it."""
    for name in stack:
        # one simple command for these; and a heredoc's last line takes no text after it
        if name in SIMPLE_ONLY or command.endswith("\nEOF"):
            command = f"sh -c {q(command)}"
        command = WRAPPERS[name](command)
    return command


@pytest.mark.parametrize("name", sorted(SPELLINGS))
@pytest.mark.parametrize("kill", KILLS)
def test_k1_k3_a_protected_pid_is_refused_however_it_is_spelled_and_another_is_not(name, kill):
    assert refused(spelled(name, kill, MANAGER)), spelled(name, kill, MANAGER)  # K1
    assert not refused(spelled(name, kill, SAFE)), spelled(name, kill, SAFE)  # K3


@given(
    st.sampled_from([*ALWAYS, f"kill {MANAGER}", f"p={MANAGER}; kill -9 $p"]),
    STACK,
)
@example("kill 0", ["heredoc", "sudo", "find-exec"])
@example("tmux kill-server", ["subshell", "substitution"])
@example("kill -9 -1", ["trap", "subshell", "time"])
def test_k2_a_refused_command_stays_refused_inside_anything_that_still_runs_it(base, stack):
    assert refused(wrapped(base, stack)), wrapped(base, stack)


@given(
    st.sampled_from([f"kill {SAFE}", f"kill -9 {SAFE}", f"kill -0 {MANAGER}", "kill -l"]),
    STACK.filter(lambda stack: not over_refused(stack)),
)
@example(f"kill -0 {MANAGER}", ["timeout", "trap", "heredoc"])
@example(f"kill {SAFE}", ["heredoc", "case", "function"])
def test_k3_the_same_wrappers_around_a_safe_kill_are_allowed(base, stack):
    assert not refused(wrapped(base, stack)), wrapped(base, stack)


@given(st.sampled_from([*ALWAYS, f"kill {MANAGER}"]), STACK)
@example("tmux kill-server", ["sh-c"])
def test_k4_no_comment_lifts_a_refusal(base, stack):
    command = wrapped(base, stack)
    assert refused(f"{base}  # cct-allow-kill the human asked for it")
    assert refused(f"# cct-allow-kill x\n{command}\n# cct-allow-kill x"), command
    assert refused(f"echo '# cct-allow-kill' ; {command}"), command
    assert refused(f'{command} ; echo "# cct-allow-kill x"'), command


# -- the former counterexamples --------------------------------------------------------------------
LINES = ["tmux kill-server", "kill -9 -1", "pkill -f tmux"]


@pytest.mark.parametrize(
    "kill", ["/bin/kill", "env kill", "timeout 5 kill", "nohup kill", "sudo kill", "exec kill"]
)
@pytest.mark.parametrize("pid", [2**32 - 1, 2**32, 2**32 + MANAGER])
def test_x54_an_external_kill_gets_no_pid_that_wraps_to_a_protected_one(kill, pid):
    assert refused(f"{kill} -9 {pid}")  # kill(2) takes 32 bits: -1, 0, the manager


@pytest.mark.parametrize(
    "command",
    [f"/bin/kil? {MANAGER}", f"/bin/[k]ill {MANAGER}", f"IFS=x; c=killx{MANAGER}; $c"],
)
def test_x55_a_command_word_the_shell_builds_is_still_a_kill(command):
    assert refused(command)


@pytest.mark.parametrize("line", LINES)
@pytest.mark.parametrize(
    "runner",
    [
        "echo {} | at now",
        "echo {} | batch",
        "echo {} | crontab -",
        "echo {} | sudo -s",
        "sg staff -c {}",
    ],
)
def test_x56_a_line_handed_to_a_shell_later_or_as_another_user_is_still_read(runner, line):
    assert refused(runner.format(q(("* * * * * " if "crontab" in runner else "") + line)))


@pytest.mark.parametrize("line", LINES)
@pytest.mark.parametrize(
    "around",
    [
        "time {{ trap {} EXIT; }}",
        "time -p {{ trap {} TERM; }}",
        "time while trap {} EXIT; do break; done",
        "time until trap {} EXIT; do break; done",
        "time if trap {} EXIT; then :; fi",
        "time ! trap {} EXIT",
        "time {{ X=1 trap {} EXIT; }}",
        "time ! X=1 Y=2 trap {} EXIT",
    ],
)
def test_x57_a_trap_behind_time_is_still_read(around, line):
    assert refused(around.format(q(line)))


@pytest.mark.parametrize("line", LINES)
def test_x57_the_same_trap_without_time_is_refused(line):
    assert refused(f"{{ trap {q(line)} EXIT; }}")
    assert refused(f"while trap {q(line)} EXIT; do break; done")
    assert refused(f"time trap {q(line)} EXIT")
