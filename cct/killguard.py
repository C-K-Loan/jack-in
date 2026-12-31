"""The kill guard: refuse kills of the processes the whole fleet stands on (P1, 2026-12-21).

An agent's ``kill $ppid`` hit the user's ``systemd --user`` manager (an orphaned script's
parent) and signalled ``exit.target``: the whole agent fleet went down. This module is the
fleet-wide guard, in two places:

* the AGENT side: cct had no PreToolUse Bash hook of its own, so it now wires one into
  the Claude user settings it already writes (``inbound.prepare_launch`` installs the
  entry; the generated shim runs ``hook_main``). The hook parses the Bash command and
  refuses, whatever the target:

  - every kill BY PATTERN, name, owner or port: ``pkill``, ``killall``, ``skill``,
    ``killall5``, ``fuser -k``, ``kill-port``/``fkill``, ``start-stop-daemon --stop``,
    ``kill $(pgrep ...)`` and pids fed by a pipe. The fleet rule is "an exact pid you have
    checked, or ``cct kill``": a pattern also hits other agents' engines and pty holders;
  - ``tmux kill-server``, ``tmux kill-session -a``, a tmux kill whose target is computed or
    fed, ``systemctl --user stop|kill|exit``, a ``systemctl`` stop or restart of a unit that
    holds a protected process, and the ``loginctl`` verbs that end a session.

  ``kill <pid>`` is refused when the pid is protected: pid 1, the ``systemd --user``
  manager, a tmux server, cct-daemon or the dash. Kills are found in every command
  position: after ``;``, ``&&``, ``||``, ``|``, shell control keywords (``then``/``do``/
  ``{``...), in the CONDITIONS of ``if``/``elif``/``while``/``until``, inside ``eval``
  and shell ``-c`` payloads and heredocs fed to a shell, and inside ``$(...)`` and
  backtick substitutions in any operand; heredoc BODIES piped to anything else are
  data, never commands (only the substitutions of an unquoted one run).

  The analysis FAILS CLOSED: a kill whose targets are not PROVEN safe is refused. Proven
  safe is a literal pid outside the protected set, this shell's own ``$$``/``$!``/``%job``/
  ``$(jobs -p)``, a ``$VAR`` whose every value assigned in the command is itself safe
  (aliases and ``export``/``declare``-style prefixes included). The guard
  NEVER runs any part of the command it checks. Everything else is
  refused: a PARENT pid (``$PPID``/``ps -o ppid=`` — the exact incident form), any other
  producer, a variable set outside the command, positional parameters, pids FED by a
  pipe, ``xargs``, an input file or a ``read``, and a script that names a kill and reaches a shell
  through a pipe. Code is followed into shell ``-c`` payloads (bundled flags too),
  heredocs, here-strings, ``eval``, ``source``, ``trap`` handlers, ``find -exec``, process
  substitutions, the command line given to ``ssh`` (one quoted word or several), and the
  arguments of any command not known to be a plain reader. ``kill -0``
  delivers no signal and is always allowed. A number no pid can be is refused: an external
  ``kill`` wraps it to 32 bits. So is a command word the shell builds where the guard cannot
  follow: a glob that can match a kill. An expanded command word is also judged as split by
  an ``IFS`` the command sets.
  A kill handed to ``at``, ``batch`` or ``crontab`` is refused (pids are reused by then); the
  line given to ``sudo -s``/``-i``, ``sg`` or ``newgrp`` is read like any shell's.
  NOTHING in the command lifts a refusal: only
  an agent's own Bash calls pass this hook, so an override typed there is always the agent's
  (the old ``# cct-allow-kill <reason>`` comment is ignored). The human needs none: their
  own terminal has no hook.
* the CCT side: the same refusal guards every cct path that signals a pid it did not
  spawn itself — ``cct kill`` of an orphaned holder (``lifecycle._stop_orphan``) and the
  ``cct sweep`` orphan/tmux reaper. cct's OWN supervised children (pty holder -> engine,
  daemon jobs, heartbeats) are identity-checked parents of processes it forked and are
  not guarded here.

The hook FAILS CLOSED for a command that names a kill or git: input it cannot read, a crash in the
analysis and a guard copy that is missing or does not load all refuse it. Any other command runs,
so a broken guard never blocks other Bash work. Each failure is logged to
``CCT_DIR/killguard.log``. Only claude agents have the hook (``cct doctor`` says so). One residual a
per-command TEXT hook cannot close, by design: a kill assembled outside the command string
(``bash run.sh``, ``python -c``) is out of its reach. For that the cct-side guard is the
remaining line of defence.
"""

from __future__ import annotations

import fnmatch
import functools
import hashlib
import importlib.util
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

__all__ = [
    "Protected",
    "check_command",
    "guard_command",
    "guard_reason",
    "hook_entry",
    "hook_main",
    "hook_script_path",
    "merge_hook",
    "scan_protected",
    "systemd_main_pid",
    "write_hook_script",
]

# the end of every refusal: what to do instead (there is no override, see the module docstring)
_OVERRIDE_HINT = (
    "no comment lifts this: check the pid with `ps` and kill it by its number, use `cct kill "
    "<name>` for an agent, or ask the human to run the command in their own terminal"
)
_UNPARSEABLE = (
    f"cct killguard: could not parse the command to check its kill targets; {_OVERRIDE_HINT}"
)


class _Words:
    """A regex, plus pairs "this, and later on the same line that", searched in linear time.

    As one regex a pair (`x.*y`) rescans the rest of the line from every `x`: seconds on a
    long line, on every Bash call. Looking behind the first `x` alone finds the same.
    """

    def __init__(self, word: str, *pairs: tuple[str, str]) -> None:
        self.word = re.compile(word, re.IGNORECASE)
        self.pairs = [
            (re.compile(a, re.IGNORECASE), re.compile(b, re.IGNORECASE)) for a, b in pairs
        ]

    def search(self, text: str) -> bool:
        return bool(self.word.search(text)) or any(
            (m := first.search(line)) and then.search(line, m.end())
            for line in text.split("\n")
            for first, then in self.pairs
        )


# every spelling of a kill: an unreadable command, or a crashed check, is refused on these
_KILL_FORM = (
    r"\b(?:kill|pkill|killall5?|killport|killp|killw|fkill|start-stop-daemon"
    r"|terminate-(?:user|session|seat))\b|kill-server|kill-session|\bskill\s+-"
)
_KILL_PAIRS = (
    (r"\bfuser\b", r"\s-(?:-k|\w*k)"),
    (r"\bsystemctl\b", r"\b(?:stop|exit|shutdown\.target)\b"),
)
_KILL_WORD = _Words(_KILL_FORM, *_KILL_PAIRS)
# the prefilter: only a command naming one of these is parsed at all (xargs or tmux alone
# cannot be refused); /proc is scanned later still, when a pid or a unit has to be judged.
# `$K 600` names no kill, but may be one: a computed word with a number behind it counts
_MAYBE_KILL = _Words(
    _KILL_FORM + r"|\bskill\s|\bsystemctl\b",
    *_KILL_PAIRS,
    (r"[$`]", r"\s[-%]?[0-9]"),
)
_NUMBER_SET = re.compile(r"=-?[0-9]")  # `p=600; $K $p`
_PID_MAX = 4_194_304  # the kernel's PID_MAX_LIMIT: no process has a larger number
# one `[...]` of a glob; one brace list or sequence (`{a,b}`, `{l..l}`), the innermost first
_GLOB_SET = re.compile(r"\[[!^]?\]?(?:\[[:=.][^]]*[:=.]\]|[^]])*\]")
_BRACE_PART = re.compile(
    r"\{([^{}]*,[^{}]*|(?:-?\d+\.\.-?\d+|[A-Za-z]\.\.[A-Za-z])(?:\.\.-?\d+)?)\}"
)
_BRACE_MAX = 64  # more words than this from one brace word are not followed
_WORD_BREAKS = re.compile(r"[\s;&|()<>]+")
_IFS = re.compile(r"\bIFS\b")
# these pick their victims by name, owner or port, whatever happens to match
_BY_NAME = (
    *("pkill", "killall", "skill"),
    *("kill-port", "killport", "kill-port-process", "fkill", "fkill-cli"),
)
_MAYBE_GIT = re.compile(r"\bgit\b|[$`]")  # `${VCS:-x} merge` need not spell it
_KILLS = {"kill", "killall5", "fuser", "start-stop-daemon", *_BY_NAME}
_INFO = {"-l", "-L", "--list", "--table", "-V", "--version", "-h", "--help"}  # these kill nothing
_PPIDISH = re.compile(r"\bppid\b|\$\{?PPID\}?", re.IGNORECASE)
_ASSIGN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)", re.DOTALL)
_ARRAY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ELEMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\[.*\]\+?=.*", re.DOTALL)  # x[0]=1
# the variables an arithmetic text changes: x=1, x-=1, x[0]=1, x++, --x
_ARITH_SET = re.compile(
    r"([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*(?:(?:[-+*/%&|^]|<<|>>)?=(?!=)|\+\+|--)"
    r"|(?:\+\+|--)\s*([A-Za-z_]\w*)"
)
_DEFAULT_SET = re.compile(r"([A-Za-z_]\w*):?=(.*)", re.DOTALL)  # inside ${x:=1}
_POSITIONAL_HEAD = re.compile(r"\$\{?[@*0-9]")
# a command that makes `echo` or `jobs` mean something else
_REDEFINES = re.compile(
    r"\b(?:echo|jobs)\s*\(\s*\)|\bfunction\s+(?:echo|jobs)\b"
    r"|\b(?:alias|enable|hash)\s|\bPATH="
)
_CODE_FLAG = re.compile(r"-[A-Za-z]*?c(.*)|--command(?:=(.*))?", re.DOTALL)
_FISH_CODE = re.compile(r"-[A-Za-z]*?[cC](.*)|--(?:com|in)[a-z-]*(?:=(.*))?", re.DOTALL)
_SELECTS = re.compile(r"\b(?:pgrep|pidof)\b")
_HEREDOC = re.compile(r"<(?:\\\n)*<(?:(?:\\\n)*<)?")  # `<<` or `<<<`, also over a line break
_TMUX_TARGET = re.compile(r"-[A-Za-z]*?t(.*)", re.DOTALL)
_VAR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")
_VAR_REF = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)")
_INT = re.compile(r"-?[0-9]+")
_HAS_SUB = re.compile(r"\$\(|`")
_HAS_NESTED = re.compile(r"\$[({]|`")
# a live expansion, as opposed to a regex's end-of-line `$`
_EXPANDS = re.compile(r"\$[A-Za-z0-9_({@*#?!$-]|`")
# parameter-expansion defaults (${x:-pid}, ${x-pid}, ${x=pid}) and arithmetic ($((pid)))
_PARAM_DEFAULT = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-|-|:=|=)(.*)\}", re.DOTALL)
_ARITH = re.compile(r"\$\(\((.*)\)\)")
_BRACE = re.compile(r"\{[^{}]*\}")
_JOB_SPEC = re.compile(r"%[A-Za-z0-9_+-]*|%%")
_JOBS = re.compile(r"jobs\s+-(?:p|[rs]p|p[rs])")
_REDIRECT = re.compile(r"&>>|&>|<<<|<<|<>|<&|<|>>|>&|>\||>")
_CASE_IN = re.compile(r"\bcase\s+\S+\s+in\b")
# this shell, its last background child: never one of the protected processes
_OWN_PIDS = {"$$", "$!", "${$}", "${!}", "$BASHPID", "${BASHPID}"}
_UNKNOWN = "$@"  # the value of a variable the guard cannot see (positionals are the same)
_STDIN_FILES = {"-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"}
_FLEET = "pid 1, the systemd --user manager, a tmux server, cct-daemon or the dash"
_EXPANSIVE = (
    "the kill target is a shell expansion the guard cannot resolve before it runs — it may "
    f"expand to {_FLEET}; {_OVERRIDE_HINT}"
)
_FED_KILL = (
    "the pids fed to this kill by a pipe, xargs or an input file cannot be checked before "
    f"they run — they may be {_FLEET}; {_OVERRIDE_HINT}"
)
_EVAL_SUBS = (
    "a command substitution's output would run as code — the guard cannot see whether it "
    f"kills {_FLEET}; {_OVERRIDE_HINT}"
)
_FED_SHELL = (
    "a script that names a kill is piped into a shell, and the guard cannot read what it "
    f"will run — it may kill {_FLEET}; {_OVERRIDE_HINT}"
)
_BY_PATTERN = (
    "it hits whatever matches at that moment, other agents' engines and pty holders included. "
    "Find the pid, check it with `ps -o pid,args -p <pid>`, then `kill` that exact pid, or use "
    f"`cct kill <name>`; {_OVERRIDE_HINT}"
)
_ANY_COMMAND = (
    "this runs its own arguments as a command, and this command line names a kill — it may "
    f"kill {_FLEET}; {_OVERRIDE_HINT}"
)
_BUILT_WORD = (
    "the command word is a pattern the shell expands to a file name, and it can name a kill; "
    f"write the program out; {_OVERRIDE_HINT}"
)
_SPLIT_WORD = (
    "this command sets IFS, and split at it this command word can be a kill; write the command "
    f"out; {_OVERRIDE_HINT}"
)
_LATER = (
    "a kill handed to at, batch or crontab runs later, when its pid may belong to another "
    f"process, and the guard cannot judge it; {_OVERRIDE_HINT}"
)
_CRASHED = (
    f"the guard failed while checking this kill, so nothing is known about it; {_OVERRIDE_HINT}"
)
_WHICH = (
    "is not known before it runs, and what follows is no command either, so it may be a kill "
    f"itself; write the command out; {_OVERRIDE_HINT}"
)
_COMMAND_NAME = re.compile(r"[A-Za-z_.~/][\w.+@:/~-]*")
_PIDS = re.compile(r"-?[0-9]+|%.*")
_SIGNALS = {n for s in signal.Signals for n in (s.name, s.name.removeprefix("SIG"))}
_SHIM_REFUSED = (
    "cct killguard: the guard failed while checking this command, so no git or kill command runs; "
    + _OVERRIDE_HINT
)
_POSITIONAL = re.compile(r"\$[@*0-9]")  # $0-$9, $@, $*
# the gate's own ephemeral servers (sweep.plan names them; the hook guards even those,
# but cct's sweep path passes include_test_tmux=False because plan() already owns them)
_TEST_SOCK = re.compile(r"^(cct-test-.+|rmt-[0-9a-f]{6})$")
_LINE_LIMIT = re.compile(r"(?:-[0-9]+|-n ?[0-9]+)?")
# shell control tokens: each one may OPEN a command (a condition or a body) — it is
# dropped when it leads the token list, never when it appears mid-argument-list
_CONTROL = {
    "if",
    "elif",
    "while",
    "until",
    "then",
    "else",
    "do",
    "done",
    "fi",
    "{",
    "}",
    "!",
    "esac",
    "coproc",
}
_CLOSERS = {"}", "done", "fi", "esac"}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "mksh", "ash", "rbash", "fish"}
_LEADS_TO_KILL = {
    *_SHELLS,
    *("eval", "xargs", "parallel", "find", "tmux", "systemctl", "loginctl"),
    *("su", "runuser", "script", "sudo", "env", "ssh"),
}
# commands whose arguments are text, file names or their own verbs, never a command to run
_PLAIN = {
    *("echo", "cat", "head", "tail", "less", "wc", "sort", "uniq", "cut", "tr"),
    *("grep", "egrep", "fgrep", "rg", "ag", "awk", "sed", "diff", "jq", "tee", "ls", "stat"),
    *("cd", "cp", "mv", "rm", "ln", "mkdir", "touch", "chmod", "test", "[", "[[", "case"),
    *("man", "info", "type", "which", "whereis", "pgrep", "pidof", "ps", "lsof"),
    *("git", "gh", "cct", "make", "pytest", "ruff", "mypy", "node", "cargo"),
    *("docker", "podman", "kubectl", "sqlite3", "curl"),
}
_PLAIN_RE = re.compile(r"python[0-9.]*")
_DEPTH_MAX = 4  # nested shell -c / eval payload scanning (deeper nesting is pathological)
_SHIM_RE = re.compile(r"killguard(?:-[0-9a-f]{8})?\.py")


@dataclass(frozen=True)
class Protected:
    """One process the fleet stands on."""

    pid: int
    reason: str
    comm: str
    argv: list[str] = field(default_factory=list)
    pgid: int = 0
    units: frozenset[str] = frozenset()  # the systemd units and slices it runs in


# ── what is protected ─────────────────────────────────────────────────────────


def _flag(argv: list[str], name: str) -> str:
    i = argv.index(name)
    return argv[i + 1] if i + 1 < len(argv) else ""


def _is_cct_daemon(argv: list[str]) -> bool:
    for i, a in enumerate(argv):
        if os.path.basename(a) in ("cct", "cct.pyz"):
            for t in argv[i + 1 :]:
                if not t.startswith("-"):
                    return t == "daemon"
    return False


def _is_dash(argv: list[str]) -> bool:
    return any(re.search(r"(^|/)dash/app\.py$", a) for a in argv)


def _classify(comm: str, argv: list[str], *, include_test_tmux: bool) -> str | None:
    """Why this process is protected, or None. Works off comm/argv evidence alone."""
    if comm == "systemd" and "--user" in argv:
        return "the user's systemd --user manager"
    if comm.startswith("tmux") and "client" not in comm:
        sock = _flag(argv, "-L") if "-L" in argv else ""
        if sock and _TEST_SOCK.fullmatch(sock) and not include_test_tmux:
            return None  # a gate test server: sweep.plan() owns its lifecycle
        return f"a tmux server ({sock or 'the default socket'}) hosting live agent sessions"
    if _is_cct_daemon(argv):
        return "cct-daemon"
    if _is_dash(argv):
        return "the cct dash (the fleet dashboard)"
    return None


def _read_proc(pid: int, proc_root: str) -> tuple[str, list[str], int]:
    """(comm, argv, pgid) of `pid`; empty on any error (never raises)."""
    d = os.path.join(proc_root, str(pid))
    comm, argv, pgid = "", [], 0
    with open(os.path.join(d, "comm"), encoding="utf-8", errors="replace") as fh:
        comm = fh.read().strip()
    with open(os.path.join(d, "cmdline"), "rb") as fh:
        argv = [a.decode("utf-8", "replace") for a in fh.read().split(b"\0") if a]
    with open(os.path.join(d, "stat"), encoding="utf-8", errors="replace") as fh:
        rest = fh.read().rsplit(")", 1)[1].split()
    pgid = int(rest[2]) if len(rest) > 2 else 0
    return comm, argv, pgid


def _read_units(pid: str, proc_root: str) -> frozenset[str]:
    """Every systemd unit and slice `pid` lives in, by its cgroup path; empty when unreadable."""
    try:
        with open(os.path.join(proc_root, pid, "cgroup"), encoding="utf-8") as fh:
            return frozenset(p for ln in fh for p in ln.strip().split("/")[1:] if p)
    except (OSError, ValueError):
        return frozenset()


def guard_reason(
    pid: int,
    *,
    comm: str = "",
    argv: list[str] | None = None,
    include_test_tmux: bool = True,
    proc_root: str = "/proc",
) -> str | None:
    """Why signalling `pid` is refused, or None. Reads /proc only when argv is not given."""
    if pid == 0:
        return "pid 0 signals the caller's whole process group"
    if pid == 1:
        return "pid 1 (init)"
    if argv is None or comm == "":
        try:
            r_comm, r_argv, _pgid = _read_proc(pid, proc_root)
            comm = comm or r_comm
            argv = argv if argv is not None else r_argv
        except (OSError, ValueError):
            if argv is None:
                return None  # not ours / gone / unreadable: nothing to protect
            # argv evidence stands on its own (daemon/dash shapes); the comm rules cannot fire
    return _classify(comm, argv, include_test_tmux=include_test_tmux)


def _scan_one(proc_root: str, name: str, uid: int, include_test_tmux: bool) -> Protected | None:
    """The Protected record for one /proc entry, or None (foreign, gone, or not protected)."""
    try:
        if os.stat(os.path.join(proc_root, name)).st_uid != uid:
            return None
        comm, argv, pgid = _read_proc(int(name), proc_root)
    except (OSError, ValueError):
        return None  # not ours / gone / unreadable: nothing to protect
    if not argv:
        return None  # kernel thread / zombie: nothing to signal
    reason = _classify(comm, argv, include_test_tmux=include_test_tmux)
    if reason is None:
        return None
    return Protected(int(name), reason, comm, argv, pgid, _read_units(name, proc_root))


def scan_protected(
    *,
    proc_root: str = "/proc",
    uid: int | None = None,
    include_test_tmux: bool = True,
    systemd_pid: int | None = None,
) -> dict[int, Protected]:
    """Every protected own-uid process, keyed by pid (pid 1 is always in the map)."""
    out: dict[int, Protected] = {1: Protected(1, "pid 1 (init)", "")}
    uid = os.getuid() if uid is None else uid
    try:
        names = sorted(n for n in os.listdir(proc_root) if n.isdigit())
    except OSError:
        names = []
    found = (p for name in names if (p := _scan_one(proc_root, name, uid, include_test_tmux)))
    out.update({p.pid: p for p in found})
    if systemd_pid and systemd_pid not in out:
        out[systemd_pid] = Protected(systemd_pid, "the user's systemd --user manager", "")
    return out


def _systemctl_pid(argv: list[str], run: Any) -> int | None:
    """The MainPID one systemctl query reports, or None (failed, empty or zero)."""
    try:
        r = run(argv, capture_output=True, text=True, timeout=3, check=False)
        value = (r.stdout or "").strip()
        if r.returncode == 0 and value.isdigit() and int(value) > 0:
            return int(value)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def systemd_main_pid(*, run: Any = None, uid: int | None = None) -> int | None:
    """The user manager's MainPID via systemctl (the /proc scan is the fallback, not this)."""
    run = run or subprocess.run
    uid = os.getuid() if uid is None else uid
    queries = (
        ["systemctl", "show", f"user@{uid}.service", "-p", "MainPID", "--value"],
        ["systemctl", "--user", "show", "-p", "MainPID", "--value", "init.scope"],
    )
    for query in queries:
        if pid := _systemctl_pid(query, run):
            return pid
    return None


# ── $(...) producers, read but never run ──────────────────────────────────────


def _plain_pipeline(text: str) -> list[list[str]] | None:
    """The argvs of ONE literal pipeline, or None.

    Anything a shell would add (an expansion, a glob, a second command, an input file)
    makes the words differ from what really runs, so such text is not judged at all.
    """
    segs = _parse(text)
    if segs is None or text.rstrip().endswith("|"):
        return None
    if len(segs) > 1 and segs[-1].tokens in (["true"], [":"]) and not segs[-1].producer:
        segs = segs[:-1]  # `pgrep x || true`: prints nothing of its own
    for k, seg in enumerate(segs):
        if seg.dynamic or seg.heredocs or not seg.tokens or len(seg.producer) != k:
            return None
        if any(redirect != ("2>", "/dev/null") for redirect in seg.redirects):
            return None
    return [seg.tokens for seg in segs] or None


# ── command analysis ──────────────────────────────────────────────────────────


@dataclass
class _Ctx:
    """The protected set and EVERY value each variable is given anywhere in the command.

    All values count, not the last one: which branch, loop pass or function call ran is
    unknown here. The command is walked twice, so that a value assigned AFTER a kill in the
    text (a loop body's last line) is known too; `final` marks the second walk.
    """

    protected: dict[int, Protected] | Callable[[], dict[int, Protected]]
    assignments: dict[str, list[str]] = field(default_factory=dict)
    depth: int = 0
    text: str = ""  # the whole command
    final: bool = True
    reading: bool = False  # inside `_read_on`, which looks at every later word itself

    @property
    def fleet(self) -> dict[int, Protected]:
        """The protected set (scanned on first use: most commands never need it)."""
        return self.protected() if callable(self.protected) else self.protected

    def bind(self, name: str, value: str) -> None:
        for ref in _VAR_REF.findall(value):
            if ref not in {"PPID", "BASHPID", "IFS"}:
                # a variable read before this command set it comes from the environment
                self.assignments.setdefault(ref, [_UNKNOWN])
        values = self.assignments.setdefault(name, [])
        if value not in values:
            values.append(value)

    def bind_word(self, word: str) -> bool:
        """Record a ``NAME=value``/``NAME+=value`` word; False when it is neither."""
        if m := _ELEMENT.fullmatch(word):
            self.bind(m.group(1), _UNKNOWN)
            return True
        m = _ASSIGN.fullmatch(word)
        if m is None:
            return False
        name, plus, value = m.groups()
        # `x+=" 900"` adds a word; `x+=0` changes the number already there
        self.bind(name, value if not plus or value[:1].isspace() else _UNKNOWN)
        return True


@dataclass
class _Seg:
    """One pipeline segment, as the shell would see it."""

    tokens: list[str] = field(default_factory=list)
    producer: list[_Seg] = field(default_factory=list)  # the stages piped into it
    heredocs: list[str] = field(default_factory=list)  # heredoc bodies and here-string words
    redirects: list[tuple[str, str]] = field(default_factory=list)  # (operator, word)
    subs: list[str] = field(default_factory=list)  # $(...), backtick and <(...) interiors
    sets: list[tuple[str, str]] = field(default_factory=list)  # by ${x:=1} and arithmetic
    dynamic: bool = False  # the shell expands something in it before it runs
    seps: str = ""  # the connectors between it and the segment before: ; & && || | ( ) newline
    array: bool = False  # the words of an array, `x=($a 5)`: not a command yet

    @property
    def input_redirect(self) -> bool:
        return any("<" in op for op, _word in self.redirects)


def _child(ctx: _Ctx) -> _Ctx:
    return replace(ctx, depth=ctx.depth + 1, reading=False)


def _parent_refusal(what: str) -> str:
    return (
        f"{what} resolves to a PARENT pid that cannot be checked before it runs — it may be "
        f"{_FLEET}; {_OVERRIDE_HINT}"
    )


def _too_big(n: int) -> str:
    return (
        f"'{n}' is no pid: an external kill wraps it to 32 bits, where it can be -1, 0 or a "
        f"protected process; {_OVERRIDE_HINT}"
    )


def _numeric_refusal(n: int, ctx: _Ctx) -> str | None:  # noqa: PLR0911 one per kind of number
    if n == 0:
        return f"pid 0 signals the caller's whole process group; {_OVERRIDE_HINT}"
    if n == -1:
        return f"'-1' signals EVERY process, pid 1 and the whole fleet with it; {_OVERRIDE_HINT}"
    if abs(n) > _PID_MAX:
        return _too_big(n)
    if n < 0:
        for p in ctx.fleet.values():
            if p.pgid == -n or p.pid == -n:
                return (
                    f"'{n}' targets the process group of {p.reason} (pid {p.pid}); {_OVERRIDE_HINT}"
                )
        return None
    if hit := ctx.fleet.get(n):
        return f"pid {n} is {hit.reason} — killing it takes the fleet down; {_OVERRIDE_HINT}"
    return None


def _arith(  # noqa: C901 a recursive-descent parser: one branch per lexical state
    text: str,
) -> int | None:
    """Integer arithmetic (+ - * / % parens) computed, never executed; None if not computable.

    Also None where bash counts differently: a leading zero is octal there, division
    truncates toward zero instead of flooring, and numbers wrap at 64 bits.
    """
    s = text.replace(" ", "")
    tokens = re.findall(r"\d+|[()+*/%\-]", s)
    if not tokens or "".join(tokens) != s:
        return None
    pos = 0

    def peek() -> str:
        return tokens[pos] if pos < len(tokens) else ""

    def take() -> str:
        nonlocal pos
        t = peek()
        pos += 1
        return t

    def factor() -> int | None:
        t = take()
        if t == "(":
            v = expr()
            return None if take() != ")" else v
        if t == "-":
            v = factor()
            return None if v is None else -v
        if t == "+":
            return factor()
        octal = len(t) > 1 and t[0] == "0"
        return int(t) if t.isdigit() and not octal and int(t) < 2**63 else None

    def term() -> int | None:
        v = factor()
        while v is not None and peek() in ("*", "/", "%"):
            op = take()
            r = factor()
            if r is None or (op in ("/", "%") and (r <= 0 or v < 0)):
                return None
            v = v * r if op == "*" else (v // r if op == "/" else v % r)
            v = v if abs(v) < 2**63 else None
        return v

    def expr() -> int | None:
        v = term()
        while v is not None and peek() in ("+", "-"):
            op = take()
            r = term()
            if r is None:
                return None
            v = v + r if op == "+" else v - r
        return v

    v = expr()
    return v if v is not None and pos == len(tokens) else None


def _whole_sub(token: str) -> str | None:
    """The interior when `token` is exactly one ``$(...)`` or backtick substitution."""
    for opener, closer in (("$(", ")"), ("`", "`")):
        if token.startswith(opener) and _match(token, len(opener), closer) == len(token) - 1:
            return token[len(opener) : -1]
    return None


def _sub_target_refusal(inner: str, ctx: _Ctx, sign: int) -> str | None:
    """Refusal for a ``kill $(inner)`` target, judged from its text alone.

    NOTHING in `inner` is ever run: it is the agent's code, and running it to look at its
    output would act before the decision. Two producers can be judged by reading them:
    `jobs -p` and an `echo` of literal pids. Any other is refused, and a `pgrep` is the
    same kill by pattern as `pkill`.
    """
    if _SELECTS.search(inner):
        return f"a kill of what pgrep or pidof prints is a kill by pattern: {_BY_PATTERN}"
    if _REDEFINES.search(ctx.text):
        return _EXPANSIVE
    if _JOBS.fullmatch(inner.strip()):
        return None  # this shell's own children
    stages = _plain_pipeline(inner)
    if stages is None or any(
        t[0] not in ("head", "tail") or not _LINE_LIMIT.fullmatch(" ".join(t[1:]))
        for t in stages[1:]  # fewer of the same lines are as safe as all of them
    ):
        return _EXPANSIVE
    tool, args = stages[0][0], stages[0][1:]
    if tool == "echo" and all(_INT.fullmatch(t) for t in args):
        return next((r for t in args if (r := _numeric_refusal(sign * int(t), ctx))), None)
    return _EXPANSIVE


def _var_refusal(name: str, ctx: _Ctx, seen: frozenset[str], sign: int) -> str | None:
    """Refusal for a ``$NAME`` target: every value it was given must be safe."""
    if name == "PPID":
        return _parent_refusal("$PPID")
    if name in seen:
        return None  # `x="$x 900"`: x's other values are being checked already
    values = ctx.assignments.get(name)
    if values is None:
        return _EXPANSIVE  # set outside this command
    seen = seen | {name}
    return next((r for v in values if (r := _target_refusal(v, ctx, seen, sign))), None)


def _target_refusal(  # noqa: C901, PLR0911 one return per target shape
    token: str, ctx: _Ctx, seen: frozenset[str] = frozenset(), sign: int = 1
) -> str | None:
    """Refusal for one pid operand, or None when it is PROVEN safe.

    The last line refuses: a shape that is not listed here is not known to be safe.
    `sign` is -1 behind a leading ``-`` (a process group).
    """
    token = token.strip()
    if not token or token in _OWN_PIDS or _JOB_SPEC.fullmatch(token):
        return None  # nothing, this shell, its last background child, or one of its jobs
    if _INT.fullmatch(token):
        return _numeric_refusal(sign * int(token), ctx)
    if m := _VAR.fullmatch(token):
        return _var_refusal(m.group(1), ctx, seen, sign)
    if token[0] == "-":
        return _target_refusal(token[1:], ctx, seen, -1)
    alts: list[str] = []
    if _BRACE.fullmatch(token) and "," in token:  # {500,600} expands into several targets
        alts = token[1:-1].split(",")
    elif " " in token and not _HAS_NESTED.search(token):  # an unquoted $VAR splits into words
        alts = token.split()
    if alts:
        return next((r for a in alts if (r := _target_refusal(a, ctx, seen, sign))), None)
    if m := _PARAM_DEFAULT.fullmatch(token):  # ${x:-pid}: the default, or whatever x holds
        return _target_refusal(m.group(2), ctx, seen, sign) or _var_refusal(
            m.group(1), ctx, seen, sign
        )
    if _PPIDISH.search(token):
        return _parent_refusal(token)
    if m := _ARITH.fullmatch(token):  # $((500+1)): computed, then checked
        pid = _arith(m.group(1))
        return _numeric_refusal(sign * pid, ctx) if pid is not None else _EXPANSIVE
    if (inner := _whole_sub(token)) is not None:
        return _sub_target_refusal(inner, ctx, sign)
    if "$" in token or "`" in token:
        return _EXPANSIVE
    return f"the kill target {token!r} is not a pid the guard can check; {_OVERRIDE_HINT}"


def _kill_args(args: list[str]) -> tuple[list[str], list[str]]:
    """(signals, pid targets) of a `kill`: one signal flag, then the targets."""
    signals: list[str] = []
    i = 0
    while i < len(args):
        t = args[i]
        if t == "--":
            return signals, args[i + 1 :]
        if signals or not t.startswith("-"):
            break
        if t in ("-s", "-n", "--signal"):
            signals += args[i + 1 : i + 2]
            i += 1
        else:
            signals.append(t.lstrip("-"))
        i += 1
    return signals, args[i:]


def _signal_refusal(signal: str, ctx: _Ctx) -> str | None:
    """A computed signal word (``kill -$s``) may itself split into extra targets."""
    if "$" not in signal and "`" not in signal:
        return None
    values = _literal_values(signal, ctx)
    ok = values is not None and all(re.fullmatch(r"[A-Za-z0-9]*", v) for v in values)
    return None if ok else _EXPANSIVE


def _kill_refusals(args: list[str], ctx: _Ctx, producer: list[_Seg] | None = None) -> list[str]:
    if args[:1] in (["-l"], ["-L"]):
        return []  # lists signal names
    signals, targets = _kill_args(args)
    if signals == ["0"] and not any(t.startswith("-") for t in targets):
        return []  # signal 0 delivers nothing: the plain "is it alive" check
    if producer and any(not _INT.fullmatch(t) for t in targets):
        # a pipe-fed kill with any non-literal pid: the producer decides the target
        # at run time and is never run or emulated here (r2 MUST 1)
        return [_fed_refusal(producer)]
    checks = [
        *(_signal_refusal(s, ctx) for s in signals),
        *(_target_refusal(t, ctx) for t in targets),
    ]
    return [r for r in checks if r]


def _literal_values(token: str, ctx: _Ctx) -> list[str] | None:
    """The literal texts `token` can be (itself, or a $VAR's values), or None if unknown."""
    if not _EXPANDS.search(token):
        return [token]
    m = _VAR.fullmatch(token)
    values = ctx.assignments.get(m.group(1)) if m else None
    if values is None or any(_EXPANDS.search(v) for v in values):
        return None
    return values


def _by_name(tool: str) -> Callable[[list[str], _Seg, _Ctx], list[str]]:
    """The handler of a tool that kills by name, owner or port: refused whatever it names."""

    def handler(args: list[str], _seg: _Seg, _ctx: _Ctx) -> list[str]:
        return [] if set(args) <= _INFO else [f"{tool} kills by pattern: {_BY_PATTERN}"]

    return handler


def _by_flag(tool: str, flag: str) -> Callable[[list[str], _Seg, _Ctx], list[str]]:
    """The handler of a tool that kills by port or name only when given `flag` (a regex)."""

    def handler(args: list[str], _seg: _Seg, _ctx: _Ctx) -> list[str]:
        kills = any(re.match(flag, a) for a in args)
        return [f"{tool} kills by pattern: {_BY_PATTERN}"] if kills else []

    return handler


_PREFIX_SIMPLE = {
    "sudo",
    "doas",
    "nohup",
    "nice",
    "ionice",
    "setsid",
    "command",
    "builtin",
    "exec",
    "stdbuf",
    "env",
    "timeout",
    "time",
    "watch",
    "strace",
    "busybox",
    *("flock", "taskset", "chrt"),
}
# prefixes with one operand before the command, and what it looks like
_PREFIX_OPERAND = {"timeout": ".*", "flock": ".*", "taskset": ".*", "chrt": "[0-9]+"}
_PREFIX_VALUE_FLAGS = {
    "sudo": {
        *("-u", "-g", "-p", "-C", "-D", "-h", "-R", "-T", "-U", "-r", "-t"),
        *("--user", "--group", "--chdir", "--chroot", "--host", "--prompt"),
    },
    "doas": {"-u", "-C"},
    "env": {"-u", "--unset", "-C", "--chdir"},
    "exec": {"-a"},
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "--class", "--classdata"},
    "watch": {"-n", "--interval"},
    "flock": {"-w", "--timeout", "-E", "--conflict-exit-code"},
    "chrt": {"-T", "-P", "-D"},
    "strace": {"-o", "-e", "-u"},
}
_XARGS_VALUE_FLAGS = {
    "-I",
    "-J",
    "-n",
    "-s",
    "-d",
    "-E",
    "-a",
    "-L",
    "-P",
    "--arg-file",
    "--max-args",
    "--max-chars",
    "--delimiter",
    "--max-procs",
}
_PARALLEL_VALUE_FLAGS = {"-j", "--jobs", "-a", "--arg-file", "-n", "-N", "-I", "-S", "-d"}


def _base(word: str) -> str:
    """The program a command word names: no folder, no ``@version`` (``npx kill-port@2``)."""
    return os.path.basename(word).partition("@")[0]


def _after_flags(args: list[str], value_flags: set[str]) -> list[str]:
    """`args` after its leading flags (and the values those take)."""
    while args and args[0].startswith("-"):
        args = args[2:] if args[0] in value_flags else args[1:]
    return args


def _flag_shape(base: str, flag: str, value_flags: set[str]) -> tuple[bool, bool]:
    """(starts a shell, takes the next word) of one flag of the prefix command `base`.

    sudo and doas read bundled letters: `-iu bob` is `-i -u bob`, `-ubob` is a user name.
    """
    if base not in ("sudo", "doas") or flag.startswith("--"):
        return flag in ("--shell", "--login") and base == "sudo", flag in value_flags
    shell = False
    for at, letter in enumerate(flag[1:], 1):
        if f"-{letter}" in value_flags:
            return shell, at == len(flag) - 1
        shell = shell or letter in "si"
    return shell, False


_READERS = (["read"], ["mapfile"], ["readarray"])


def _bind_prefix(words: list[str], ctx: _Ctx) -> list[str]:
    """`words` after the assignments that lead them, which are recorded."""
    command = next((w for w in words if not _ASSIGN.fullmatch(w)), None)
    while words:
        # `IFS=, read` splits what is read, not the words of any command
        temporary = words[0].startswith("IFS=") and [command] in _READERS
        if not temporary and not ctx.bind_word(words[0]):
            break
        words = words[1:]
    return words


def _strip_prefixes(  # noqa: C901, PLR0912 one branch per prefix's own quirk
    seg: list[str], ctx: _Ctx, fed: _Seg | None = None
) -> tuple[list[str], list[str]]:
    """Skip sudo/env/nice/timeout-style prefixes; env payloads and assignments are scanned.

    `fed` is the pipeline segment: a shell started by `sudo -s` reads its stdin.
    """
    while seg and (base := os.path.basename(seg[0])) in _PREFIX_SIMPLE:
        value_flags = _PREFIX_VALUE_FLAGS.get(base, set())
        seg = seg[1:]
        if base == "command" and seg and seg[0] in ("-v", "-V"):
            return [], []  # looks a command up, runs nothing
        shell = False
        while seg:
            t = seg[0]
            if base == "env" and re.match(r"-S|--split-string", t):
                # env -S 'kill 600': the value (and what follows) is a command env will run
                first = re.sub(r"^(-S|--split-string=?)", "", t)
                return [], _check_string(" ".join([first, *seg[1:]]), _child(ctx))
            if t.startswith("-"):
                starts, takes = _flag_shape(base, t, value_flags)
                shell = shell or starts
                seg = seg[2:] if takes else seg[1:]
            elif ctx.bind_word(t):  # env x=500 kill $x: a real assignment
                seg = seg[1:]
            else:
                break
        if seg and re.fullmatch(_PREFIX_OPERAND.get(base, "(?!)"), seg[0], re.DOTALL):
            seg = seg[1:]  # the duration, the lock file, the CPU list, the priority
        if shell:  # the words are one shell line; with none, the shell reads its stdin
            line = " ".join(seg)
            if out := _scan_all([line], ctx) if seg else _shell_refusals([], fed or _Seg(), ctx):
                return [], out
        if base == "time":  # a keyword: a group, a loop or an `if` may follow it
            seg = _bind_prefix(_drop_control(seg), ctx)
        if base == "flock" and seg[:1] in (["-c"], ["--command"]):
            return [], _scan_all(seg[1:], ctx)
        if base == "watch":  # joins its words into one `sh -c` line
            return [], _scan_all([" ".join(seg)], ctx)
    return seg, []


def _pid_file_flag(args: list[str]) -> bool:
    """Whether xargs/parallel reads its arguments from a file (-aFILE/--arg-file=)."""
    return any(t.startswith(("-a", "--arg-file")) for t in args)


def _producer_ppid(producer: list[_Seg]) -> bool:
    """The piped producer computes a PARENT pid (`ps -o ppid=` shapes)."""
    return any(_PPIDISH.search(t) for p in producer for t in p.tokens)


def _fed_refusal(producer: list[_Seg]) -> str:
    if _producer_ppid(producer):
        return _parent_refusal("the piped producer computes a PARENT pid")
    return _FED_KILL


def _drop_control(tokens: list[str]) -> list[str]:
    """The command after leading control keywords (they open a condition or a body).

    Mid-list they are plain arguments (`echo do kill 1` stays one echo command).
    """
    i = 0
    while i < len(tokens) and (tokens[i] in _CONTROL or tokens[i] == "function"):
        i += 2 if tokens[i] == "function" else 1  # `function name {`
    return tokens[i:]


# ── code that reaches a shell: -c payloads, stdin scripts, eval, source ───────


def _scan_all(texts: list[str], ctx: _Ctx) -> list[str]:
    return [r for t in texts for r in _check_string(t, _child(ctx))]


def _with_values(text: str, ctx: _Ctx) -> str:
    """`text` plus every value the variables in it can hold (transitively)."""
    seen: set[str] = set()
    todo, out = [text], []
    while todo:
        out.append(todo.pop())
        for name in _VAR_REF.findall(out[-1]):
            if name not in seen:
                seen.add(name)
                todo += ctx.assignments.get(name, [])
    return "\n".join(out)


def _fed_script_refusals(producer: list[_Seg], ctx: _Ctx) -> list[str]:
    """Refusals for a script the `producer` stages print into a shell.

    A lone `cat` of a heredoc and a lone plain `echo` print their text unchanged, so that
    text is scanned; any other producer that so much as names a kill is refused.
    """
    if len(producer) == 1:
        p = producer[0]
        if p.tokens == ["cat"] and p.heredocs:
            return _scan_all(p.heredocs, ctx)
        if p.tokens[:1] == ["echo"] and not any("\\" in t for t in p.tokens):
            return _scan_all([" ".join(_after_flags(p.tokens[1:], set()))], ctx)
    parts = [
        *(t for p in producer for t in [*p.tokens, *p.heredocs]),
        *(word for p in producer for _op, word in p.redirects),
    ]
    text = _with_values(" ".join(parts), ctx)
    return [_FED_SHELL] if _names(_KILL_WORD, text) else []


def _shell_args(args: list[str]) -> tuple[bool, bool, list[str]]:
    """(-c given, script on stdin, operands) of a shell invocation.

    Short flags may be bundled in any order (`-lc`), and each `o`/`O` takes a word.
    """
    has_c = stdin = False
    i = 0
    while i < len(args) and args[i][:1] in ("-", "+"):
        t = args[i]
        i += 1
        if t in ("-", "--"):
            break
        if t.startswith("--"):
            i += t in ("--rcfile", "--init-file")
            continue
        has_c = has_c or (t[0] == "-" and "c" in t)
        stdin = stdin or (t[0] == "-" and "s" in t)
        i += sum(c in "oO" for c in t[1:])
    operands = args[i:]
    return has_c, stdin or not operands or operands[0] in _STDIN_FILES, operands


def _shell_refusals(args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """A shell (or `source`): every way its code can arrive in this command string."""
    has_c, stdin, operands = _shell_args(args)
    if has_c:
        # the operands after the payload are its $0, $1...: code too, once it evals them
        return _scan_all(operands, ctx)
    out = _scan_all(seg.heredocs, ctx)
    if stdin and seg.producer:
        out += _fed_script_refusals(seg.producer, ctx)
    for word in [*operands, *(w for _op, w in seg.redirects)]:
        if word.startswith("<(") and (parsed := _parse(word[2:-1])):
            out += _fed_script_refusals(parsed, ctx)
    return out


def _eval_refusals(args: list[str], _seg: _Seg, ctx: _Ctx) -> list[str]:
    joined = " ".join(args)
    if out := _scan_all([joined], ctx):
        return out
    # eval of a command substitution runs the producer's OUTPUT as code — the guard can
    # never see it (`eval $(echo kill 600)`)
    return [_EVAL_SUBS] if _HAS_SUB.search(joined) else []


# ── one handler per command that can kill, run or bind something ──────────────


def _on_xargs(  # noqa: PLR0911 one return per kind of command it runs
    args: list[str], seg: _Seg, ctx: _Ctx
) -> list[str]:
    from_file = seg.input_redirect or _pid_file_flag(args)
    fed = bool(seg.producer or seg.heredocs or from_file)
    rest = _after_flags(args, _XARGS_VALUE_FLAGS)
    flags = args[: len(args) - len(rest)]
    rest, refusals = _strip_prefixes(rest, ctx, seg)
    if refusals or not rest:
        return refusals
    if fed and _glob_kills(os.path.basename(rest[0])):
        return [_BUILT_WORD]  # what is fed become the arguments, so none in the text is needed
    rest = [*(_braces(rest[0]) or rest[:1]), *rest[1:]]
    base = _base(rest[0])
    if base == "kill":
        targets = _kill_args(rest[1:])[1]
        lines = [ln.strip() for b in seg.heredocs for ln in b.splitlines() if ln.strip()]
        if lines and not seg.producer and not from_file and all(map(_INT.fullmatch, lines)):
            # an agent-written heredoc body of nothing but pid lines IS literal
            # (`xargs kill <<EOF\\n500\\nEOF`, r3): those pids are checked normally
            return [r for t in [*targets, *lines] if (r := _target_refusal(t, ctx))]
        # bare `xargs kill` still reads stdin at run time (r3)
        return [_fed_refusal(seg.producer)] if fed or not targets else _kill_refusals(rest[1:], ctx)
    if base in _BY_NAME and (fed or len(rest) == 1):
        return [_fed_refusal(seg.producer)]
    if base in _SHELLS:
        has_c, _stdin, operands = _shell_args(rest[1:])
        # xargs sh -c 'kill $1' _ / -I{}: the positionals ARE the fed pids, and with no
        # payload of its own the shell runs the fed text itself
        marks = ["{}", *(v for f, v in itertools.pairwise(flags) if f == "-I")]
        marks += [m.group(1) for f in flags if (m := re.fullmatch(r"(?:-[Ii]|--replace=)(.+)", f))]
        payload = " ".join(operands)
        takes_input = _POSITIONAL.search(payload) or any(mark in payload for mark in marks)
        if has_c and (not operands or (fed and takes_input)):
            return [_fed_refusal(seg.producer)]
    elif fed and not _is_plain(base) and _names(_KILL_WORD, _with_values(" ".join(rest), ctx)):
        # xargs tmux kill-session -t, xargs npx kill-port, xargs ssh host kill
        return [_fed_refusal(seg.producer)]
    return _check_words(rest, _Seg(), ctx)


def _on_parallel(args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """Parallel joins its words into one command line, run once per input line."""
    rest = _after_flags(args, _PARALLEL_VALUE_FLAGS)
    line = " ".join(t for t in rest if not t.startswith(":::"))
    fed = seg.producer or seg.input_redirect or _pid_file_flag(args)
    first = line.split(" ")[0]
    if fed and _word_builds(first):
        return [_BUILT_WORD]
    plain = _is_plain(_base(first))
    if fed and not plain and _names(_KILL_WORD, _with_values(line, ctx)):
        return [_FED_KILL]
    return _scan_all([line], ctx)


_SESSION_ENDS = {
    *("exit", "exit.target", "shutdown.target", "poweroff.target"),
    *("reboot.target", "halt.target"),
}
_RESTARTS = {
    *("restart", "try-restart", "condrestart", "force-reload", "isolate"),
    *("reload-or-restart", "try-reload-or-restart"),
}


def _unit_refusal(unit: str, ctx: _Ctx) -> str | None:
    """Refusal for stopping or restarting one unit: it must be known and hold nothing protected."""
    if _EXPANDS.search(unit):
        return _EXPANSIVE
    if re.search(r"[*?\[]", unit):
        return f"the unit pattern {unit!r} is a kill by pattern: {_BY_PATTERN}"
    for p in ctx.fleet.values():
        if {unit, f"{unit}.service"} & p.units:
            return f"the unit {unit!r} holds {p.reason} (pid {p.pid}); {_OVERRIDE_HINT}"
    return None


def _on_systemctl(args: list[str], _seg: _Seg, ctx: _Ctx) -> list[str]:
    """Systemctl: ending the user session, stopping a user unit, stopping what holds the fleet."""
    words = [v for a in args for v in _literal_values(a, ctx) or [a]]
    # any unambiguous prefix of a long flag is that flag
    user = any(w.startswith("--u") and "--user".startswith(w) for w in words)
    now = any(w.startswith("--no") and "--now".startswith(w) for w in words)
    if user and _SESSION_ENDS & set(words):
        return [
            f"'exit' stops the user session — every agent, tmux server and the dash go with it; "
            f"{_OVERRIDE_HINT}"
        ]
    stops = {"stop", "kill", *(("disable", "mask") if now else ())}
    at = next((i for i, w in enumerate(words) if w in stops | _RESTARTS), None)
    if at is None:
        return []
    if user and words[at] in stops:
        return [
            f"'systemctl --user {words[at]}' kills every process of a user unit, and agents, tmux "
            f"servers, cct-daemon and the dash run in such units; {_OVERRIDE_HINT}"
        ]
    units = [w for w in words[at + 1 :] if not w.startswith("-")]
    return [r for u in units if (r := _unit_refusal(u, ctx))]


def _on_loginctl(args: list[str], _seg: _Seg, _ctx: _Ctx) -> list[str]:
    for verb in args:
        if re.fullmatch(r"terminate-(?:user|session|seat)|kill-(?:user|session)", verb):
            return [
                f"loginctl {verb} ends the whole user session or one login of it — the agents in "
                f"it go with it; {_OVERRIDE_HINT}"
            ]
    return []


def _on_tmux(args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    def named(verb: str, least: str) -> bool:
        # tmux accepts any unambiguous prefix; `kill-se` is still two verbs
        return any(verb.startswith(a) and a.startswith(least) for a in args)

    if named("kill-server", "kill-ser"):
        return [
            f"tmux kill-server takes down the tmux server hosting live agent sessions; "
            f"{_OVERRIDE_HINT}"
        ]
    session = named("kill-session", "kill-ses")
    # -a, also bundled (`-at name`); behind a `t` the letters are the session's name
    if session and any(re.match(r"-[^-t]*a|--all$", a) for a in args):
        return [
            f"tmux kill-session -a kills EVERY session in the server, the whole fleet with it; "
            f"{_OVERRIDE_HINT}"
        ]
    if (
        session
        or named("kill-window", "kill-w")
        or named("kill-pane", "kill-p")
        or ({"killw", "killp"} & set(args))
    ):
        targets = _flag_values(args, _TMUX_TARGET)
        # a computed target (`for s in $(tmux ls ...)`) can name every session in turn, and
        # with no target tmux picks the session itself
        if (session and not targets) or any(
            not t or "{}" in t or _literal_values(t, ctx) is None for t in targets
        ):
            return [
                f"the target of this tmux kill is not a literal name, so it may be any agent's "
                f"session: name it, or use `cct kill <name>`; {_OVERRIDE_HINT}"
            ]
    # run-shell, new-window, send-keys...: a quoted argument is a command line
    lines = [a for a in args if " " in a]
    return _scan_all(lines, ctx) or _on_unknown(args, seg, ctx)


# ssh's short flags that take a value
_SSH_VALUED = "BbcDEeFIiJLlmOoPpQRSWw"


def _ssh_flags(args: list[str]) -> tuple[list[str], list[str]]:
    """(the -o values, what follows) of the ssh flags that lead `args`."""
    options: list[str] = []
    while args and args[0].startswith("-"):
        flag, args = args[0], args[1:]
        at = next((i for i, c in enumerate(flag) if c in _SSH_VALUED), None)
        if at is None:
            continue
        value = flag[at + 1 :]
        if not value:
            value, args = "".join(args[:1]), args[1:]
        if flag[at] == "o":
            options.append(value)
    return options, args


def _on_ssh(args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """Ssh joins its words into ONE line for the remote shell, so quoting them changes nothing.

    The remote command also reads ssh's own stdin (`ssh host bash <<EOF`), and with no command
    the login shell runs it. `-o ProxyCommand=...` runs here.
    """
    before, rest = _ssh_flags(args)
    after, rest = _ssh_flags(rest[1:])  # flags may also follow the host
    options = [re.split(r"[=\s]", v, maxsplit=1)[-1] for v in (*before, *after)]
    line = " ".join(rest) or "sh"
    if out := _scan_all([*options, line], ctx):
        return out
    parsed = _parse(line)
    if parsed is None:
        return []  # unreadable but naming no kill
    return [
        r
        for s in parsed
        if not (s.producer or s.heredocs or s.input_redirect)
        for r in _check_words(
            _drop_control(s.tokens),
            replace(s, producer=seg.producer, heredocs=seg.heredocs),
            _child(ctx),
        )
    ]


def _on_later(args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """at, batch, crontab: whatever can be fed to them runs later, so no kill passes."""
    stages = [*seg.producer, seg]
    words = [
        *args,
        *(t for p in seg.producer for t in p.tokens),
        *(body for p in stages for body in p.heredocs),
        *(word for p in stages for _op, word in p.redirects),
    ]
    return [_LATER] if _names(_KILL_WORD, _with_values(" ".join(words), ctx)) else []


def _on_sg(args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """``sg [-] group [-c] LINE``; with no line its shell reads stdin."""
    rest = args[args[:1] == ["-"] :][1:]
    rest = rest[rest[:1] == ["-c"] :]
    return _scan_all([" ".join(rest)], ctx) if rest else _shell_refusals([], seg, ctx)


def _on_trap(args: list[str], _seg: _Seg, ctx: _Ctx) -> list[str]:
    """The handler runs later: it is judged once every assignment is known."""
    out = _scan_all(_after_flags(args, set())[:1], ctx)
    return out if ctx.final else []


def _on_alias(args: list[str], _seg: _Seg, ctx: _Ctx) -> list[str]:
    return _scan_all([t.partition("=")[2] for t in args], ctx)


def _on_find(args: list[str], _seg: _Seg, ctx: _Ctx) -> list[str]:
    out: list[str] = []
    for i, t in enumerate(args):
        if t in ("-exec", "-execdir", "-ok", "-okdir"):
            command = list(itertools.takewhile(lambda w: w not in (";", "+"), args[i + 1 :]))
            out += _check_words(command, _Seg(), ctx)
    return out


def _flag_values(args: list[str], flag: re.Pattern[str]) -> list[str]:
    """The value of every `flag` in `args`: attached to it, or the word after it."""
    return [
        next(filter(None, m.groups()), "") or " ".join(args[i + 1 : i + 2])
        for i, t in enumerate(args)
        if (m := flag.fullmatch(t))
    ]


def _on_code_flag(args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """su/runuser/script/npx: `-c LINE` is a shell line; else they may run a command."""
    return _scan_all(_flag_values(args, _CODE_FLAG), ctx) or _on_unknown(args, seg, ctx)


def _on_npm(args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """`npm exec` runs a command like npx; its other verbs only name packages and scripts."""
    return _on_code_flag(args[1:], seg, ctx) if args[:1] in (["exec"], ["x"]) else []


def _on_fish(args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """fish: `-c`, `-C`, `--command` and `--init-command` all carry code."""
    return _scan_all(_flag_values(args, _FISH_CODE), ctx) or _shell_refusals(args, seg, ctx)


def _on_unknown(args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """A command this module does not know may run its arguments (systemd-run, unshare...).

    The first kill command among them, and the first other command that can lead to a kill,
    are checked from that word on. `skill` is also an everyday word: there it needs a flag.
    """
    heads = [_base(t) for t in args]
    for i, t in enumerate(args[1:]):
        if heads[i] == "skill" and not t.startswith("-"):
            heads[i] = ""
    for family in (_KILLS, _LEADS_TO_KILL):
        i = next((i for i, h in enumerate(heads) if h in family), -1)
        if i >= 0 and (out := _check_words(args[i:], seg, ctx)):
            return out
    return []


def _on_killall5(_args: list[str], _seg: _Seg, _ctx: _Ctx) -> list[str]:
    # signals EVERY process of this user: the same-uid `kill -9 -1` (r3)
    return [
        f"'killall5' signals EVERY process of this user — pid 1, the systemd --user "
        f"manager, every tmux server, cct-daemon and the dash with it; {_OVERRIDE_HINT}"
    ]


def _on_declare(args: list[str], _seg: _Seg, ctx: _Ctx) -> list[str]:
    for t in args:
        ctx.bind_word(t)
    return []


def _arith_sets(text: str) -> list[str]:
    """The variables an arithmetic expression changes."""
    return [a or b for a, b in _ARITH_SET.findall(text)]


def _on_input(args: list[str], _seg: _Seg, ctx: _Ctx) -> list[str]:
    """read/mapfile/let/printf -v: the variables hold data the guard cannot see (r3)."""
    for t in args:
        if _NAME.fullmatch(t):
            ctx.bind(t, _UNKNOWN)
        for name in _arith_sets(t):  # let x=1 'y -= 2'
            ctx.bind(name, _UNKNOWN)
    return []


def _on_loop(args: list[str], _seg: _Seg, ctx: _Ctx) -> list[str]:
    """for/select: the loop variable takes every listed value, or the positionals."""
    if args:
        for value in args[2:] if args[1:2] == ["in"] else [_UNKNOWN]:
            ctx.bind(args[0], value)
    return []


_HANDLERS: dict[str, Callable[[list[str], _Seg, _Ctx], list[str]]] = {
    "kill": lambda args, seg, ctx: _kill_refusals(args, ctx, seg.producer),
    **{tool: _by_name(tool) for tool in _BY_NAME},
    "fuser": _by_flag("fuser -k", r"-[^-]*k|--k"),
    "start-stop-daemon": _by_flag("start-stop-daemon --stop", r"-[^-]*K|--sto"),
    "killall5": _on_killall5,
    "eval": _eval_refusals,
    "xargs": _on_xargs,
    "parallel": _on_parallel,
    "systemctl": _on_systemctl,
    "loginctl": _on_loginctl,
    "tmux": _on_tmux,
    "trap": _on_trap,
    "alias": _on_alias,
    "find": _on_find,
    "ssh": _on_ssh,
    **dict.fromkeys(("at", "batch", "crontab"), _on_later),
    "sg": _on_sg,
    "newgrp": lambda _args, seg, ctx: _shell_refusals([], seg, ctx),
    "npm": _on_npm,
    **dict.fromkeys(("su", "runuser", "script", "npx"), _on_code_flag),
    **dict.fromkeys((*_SHELLS, "source", "."), _shell_refusals),
    "fish": _on_fish,
    **dict.fromkeys(("export", "declare", "local", "readonly", "typeset"), _on_declare),
    **dict.fromkeys(("read", "mapfile", "readarray", "let", "getopts"), _on_input),
    "printf": lambda args, seg, ctx: _on_input(args[1:2], seg, ctx) if args[:1] == ["-v"] else [],
    **dict.fromkeys(("for", "select"), _on_loop),
}


def _is_plain(base: str) -> bool:
    return base in _PLAIN or bool(_PLAIN_RE.fullmatch(base))


def _sequence(body: str) -> list[str] | None:
    """The words of ``{1..3}`` or ``{a..c}`` (bash's brace sequence); None when too many."""
    first, last, *step = body.split("..")
    number = first.lstrip("-").isdigit()
    a, b = (int(first), int(last)) if number else (ord(first), ord(last))
    by = abs(int(step[0])) or 1 if step else 1
    span = range(a, b + (1 if b >= a else -1), by if b >= a else -by)
    if abs(b - a) // by >= _BRACE_MAX:
        return None
    return [str(n) if number else chr(n) for n in span]


def _braces(word: str) -> list[str] | None:
    """The words bash's brace expansion makes of `word`; None when there are too many."""
    done: list[str] = []
    todo = [word]
    while todo:
        if len(done) + len(todo) > _BRACE_MAX:
            return None
        text = todo.pop(0)
        m = _BRACE_PART.search(text)
        if m is None:
            done.append(text)
            continue
        body = m.group(1)
        parts = body.split(",") if "," in body else _sequence(body)
        if parts is None:
            return None
        todo[:0] = [text[: m.start()] + part + text[m.end() :] for part in parts]
    return done


_KILL_LEADS = (*_KILLS, *_LEADS_TO_KILL)


def _glob_kills(base: str) -> bool:
    """Whether `base`, as a glob, can become a program that leads to a kill."""
    pattern = _GLOB_SET.sub("?", base)
    return (pattern != base or "*" in base or "?" in base) and any(
        fnmatch.fnmatchcase(name, pattern) for name in (*_KILL_LEADS, *_PREFIX_SIMPLE)
    )


def _word_builds(word: str) -> bool:
    """Whether the shell can turn `word` into a program that leads to a kill."""
    words = _braces(word)
    if words is None:
        return True
    for made in words:
        base = os.path.basename(made)
        # a bare `*` or `??` is an everyday argument: it needs a letter or a folder
        if ("/" in made or re.search(r"[A-Za-z]", base)) and _glob_kills(base):
            return True
    return words != [word] and any(os.path.basename(w) in _KILL_LEADS for w in words)


def _may_build(command: str) -> bool:
    """The prefilter for a kill spelled with no kill word: a glob, or IFS and an expansion."""
    if _IFS.search(command) and _EXPANDS.search(command):
        return True
    return any(map(_word_builds, _WORD_BREAKS.split(re.sub(r"[\\'\"]", "", command))))


def _ifs_values(value: str, ctx: _Ctx, seen: frozenset[str] = frozenset()) -> list[str]:
    """The texts this value of IFS can be; `_UNKNOWN` stands for one the guard cannot read.

    ``IFS=$OLD`` puts back what was there: it counts only for what the text itself gives OLD.
    """
    if not (m := _VAR.fullmatch(value)):
        return [_UNKNOWN if _EXPANDS.search(value) else value]
    name = m.group(1)
    if name == "IFS" or name in seen:
        return []
    values = ctx.assignments.get(name, [])
    return [t for v in values if v != _UNKNOWN for t in _ifs_values(v, ctx, seen | {name})]


def _split_refusals(head: str, args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """Refusals for an expanded command word whose text becomes a kill when split at IFS.

    Only what the text gives the word counts: where nothing does, the command word is judged
    like any other. With an IFS the guard cannot read, a value naming a kill tool is enough.
    """
    ifs = [t for v in ctx.assignments.get("IFS", []) for t in _ifs_values(v, ctx)]
    if not ifs or ctx.depth > _DEPTH_MAX:
        return []
    m = _VAR.fullmatch(head)
    texts = ctx.assignments.get(m.group(1), []) if m else [_with_values(head, ctx)]
    for text, chars in itertools.product(texts, ifs):
        if chars == _UNKNOWN:
            if any(tool in text for tool in _KILLS):
                return [_SPLIT_WORD]
            continue
        words = [w for w in re.split(rf"[\s{re.escape(chars)}]+", text) if w]
        if words == text.split():
            continue
        if not m:
            if _names(_KILL_WORD, " ".join(words)):
                return [_SPLIT_WORD]
        elif out := _check_words([*words, *args], seg, replace(ctx, depth=ctx.depth + 1)):
            return out
    return []


_SHELL_VARS = {"SHELL": ["sh"], "BASH": ["sh"]}  # what the environment always holds there


def _var_command(name: str, args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """`$NAME args`: every value the text gives NAME, split into words as the shell does.

    The other words stay the words they are (joined into a line again, a quoted `-c` payload
    would fall apart), and the command keeps its stdin. A value may start with a variable too;
    a chain that never ends is refused when the command names a kill.
    """
    if ctx.depth > _DEPTH_MAX:
        return [_ANY_COMMAND] if _names(_KILL_WORD, ctx.text) else []
    deeper = replace(ctx, depth=ctx.depth + 1)
    for value in ctx.assignments.get(name) or _SHELL_VARS.get(name, []):
        words = [value] if _HAS_NESTED.search(value) else value.split()
        if out := _check_words([*words, *args], seg, deeper):
            return out  # the first one is enough: the values of a long chain multiply
    return []


def _command_follows(args: list[str], ctx: _Ctx) -> tuple[bool, str]:
    """(whether a command name follows a computed command word, the first pid-shaped word).

    `$SUDO -n kill 900` and `$TIMEOUT 60 pytest` are prefixes, and the guard judges the command
    behind them; `$K -s KILL 600` is not. Options, numbers, signals, assignments and further
    computed words are passed over.
    """
    option = number = ""
    for word in args:
        if word.startswith("-") and not (option and _PIDS.fullmatch(word)):
            option = word
        elif option and _CODE_FLAG.fullmatch(option):
            return True, number  # `${SH:-bash} -c '...'`: that code was read
        elif (m := _VAR.fullmatch(word)) and (values := ctx.assignments.get(m.group(1))):
            number = number or next(filter(_PIDS.fullmatch, values), "")
            if all(map(_COMMAND_NAME.match, values)):
                return True, number
        elif not _EXPANDS.search(word) and not _ASSIGN.fullmatch(word):
            # a signal's name follows an option (`-s term`) or stands in capitals; a lower-case
            # `kill` is read as the command, and so are the pids behind it
            lower = option and word != "kill"
            named = _COMMAND_NAME.fullmatch(word)
            if named and (word.upper() if lower else word) not in _SIGNALS:
                return True, number
            number = number or (word if _PIDS.fullmatch(word) else "")
    return False, number


def _unknown_word_refusal(head: str, args: list[str], ctx: _Ctx) -> list[str]:
    """Refusal for a command word nothing in the text explains, unless a command follows it.

    In a command that names no kill anywhere, only a pid-shaped word behind it counts:
    `$PY --version` and `"$EDITOR"` are everyday commands.
    """
    follows, number = _command_follows(args, ctx)
    suspicious = number or _names(_KILL_WORD, ctx.text)
    return (
        [f"cannot tell which command {head} is: it {_WHICH}"]
        if (suspicious and not follows)
        else []
    )


def _read_on(head: str, args: list[str], seg: _Seg, ctx: _Ctx) -> list[str]:
    """The words after a computed command word, which may be a wrapper, a shell, or empty.

    `$SUDO pkill x`, `$SUDO $k 1`, `${SH:-bash} -c 'kill 1'`: each later word that is a
    variable is tried as the command as well.
    """
    if ctx.reading:
        return []  # the caller goes through these words already
    reading = replace(ctx, reading=True)
    for i, t in enumerate(args):
        if (
            (m := _VAR.fullmatch(t))
            and (m.group(1) in ctx.assignments or m.group(1) in _SHELL_VARS)
            and (out := _var_command(m.group(1), args[i + 1 :], seg, reading))
        ):
            return out
    after = _after_flags(args, set())
    if after and _HAS_NESTED.search(after[0]) and (out := _check_words(after, seg, reading)):
        return out
    out = _on_code_flag(args, seg, ctx)
    return out or ([] if seg.array else _unknown_word_refusal(head, args, ctx))


def _check_words(  # noqa: C901, PLR0911 one return per kind of command word
    words: list[str], seg: _Seg, ctx: _Ctx
) -> list[str]:
    """Refusals in one command position (assignments first, then prefix stripping)."""
    words, refusals = _strip_prefixes(_bind_prefix(words, ctx), ctx, seg)
    if refusals or not words:
        return refusals
    head, args = words[0], words[1:]
    if _EXPANDS.search(head) and (out := _split_refusals(head, args, seg, ctx)):
        return out
    if _POSITIONAL_HEAD.match(head):  # `run() { "$@"; }`: any words of this command
        return [_ANY_COMMAND] if _names(_KILL_WORD, ctx.text) else []
    alts = _braces(head)
    if alts is None:
        return [_BUILT_WORD]
    if alts != [head]:  # {kill,ps} 600: one of them, or kill ps 600
        alts = [alt.strip() for alt in alts if alt.strip()]
        lines = [*([alt, *args] for alt in alts), [*alts, *args]]
        return [r for line in lines for r in _check_words(line, seg, ctx)]
    if m := _VAR.fullmatch(head):  # `k=kill; $k 600`: the command word is one of its values
        if out := _var_command(m.group(1), args, seg, ctx):
            return out
        known = m.group(1) in ctx.assignments or m.group(1) in _SHELL_VARS
        return _on_code_flag(args, seg, ctx) if known else _read_on(head, args, seg, ctx)
    if _HAS_NESTED.search(head):  # the OUTPUT of $(...) or ${x:-...} is the command
        if _names(_KILL_WORD, _with_values(head, ctx)):
            return [_EVAL_SUBS]
        return _read_on(head, args, seg, ctx)
    base = _base(head)
    # without arguments it is a `case` pattern (`*)`), and a kill needs a target
    if args and _glob_kills(os.path.basename(head)):
        return [_BUILT_WORD]
    if _is_plain(base):
        return []
    if "$" in base and any(k.startswith(base.partition("$")[0]) for k in _KILLS):
        return _read_on(head, args, seg, ctx)  # `$a$b 600`, `/bin/$k 600`, `ki$x 600`
    return _HANDLERS.get(base, _on_unknown)(args, seg, ctx)


def _check_segment(seg: _Seg, ctx: _Ctx) -> list[str]:
    """Refusals in one pipeline segment: first the substitutions the shell runs for it."""
    for name, value in seg.sets:
        ctx.bind(name, value)
    return _scan_all(seg.subs, ctx) or _check_words(_drop_control(seg.tokens), seg, ctx)


def _check_string(text: str, ctx: _Ctx) -> list[str]:
    """Refusals in one command string (the Bash command, or a shell payload)."""
    parsed = _parse(text) if ctx.depth <= _DEPTH_MAX else None
    if parsed is None:
        # unparseable or nested too deep: nothing about its kill targets is known
        return [_UNPARSEABLE] if _names(_KILL_WORD, text) else []
    return [r for seg in parsed for r in _check_segment(seg, ctx)]


def _names(words: _Words | re.Pattern[str], text: str) -> bool:
    r"""Whether `text` names one of `words`, also as ``k\ill`` or behind a literal ``\n``."""
    joined = text.replace("\r\n", "\n").replace("\\\n", "")  # r2 SHOULD 9: continuations
    # the text as it stands too: behind a comment's backslash the next line is its own
    spellings = (text, joined, re.sub(r"[\\'\"]", "", joined), re.sub(r"\\[abefnrtv]", " ", joined))
    return any(words.search(t) for t in spellings)


def check_command(
    command: str, *, protected: dict[int, Protected] | Callable[[], dict[int, Protected]]
) -> list[str]:
    """Every refusal for `command` against `protected` (empty list = allowed)."""
    number = _NUMBER_SET.search(command)
    computed = number and "$" in command[number.end() :]
    if not (_names(_MAYBE_KILL, command) or computed or _may_build(command)):
        return []
    ctx = _Ctx(protected, text=command, final=False)
    if out := _check_string(command, ctx):
        return out
    ctx.final = True  # again, now that every assignment in the command is known
    return _check_string(command, ctx)


def guard_command(
    command: str,
    *,
    proc_root: str = "/proc",
    include_test_tmux: bool = True,
    run: Any = None,
) -> list[str]:
    """check_command against the live protected set (the hook's entry point)."""

    @functools.cache
    def fleet() -> dict[int, Protected]:
        protected = scan_protected(proc_root=proc_root, include_test_tmux=include_test_tmux)
        # the /proc scan IS the manager detector; systemctl is only the belt, so it runs
        # only when the scan found none (SHOULD 8: no double subprocess on every kill)
        if (not any("systemd --user" in p.reason for p in protected.values())) and (
            mpid := systemd_main_pid(run=run)
        ):
            protected[mpid] = Protected(mpid, "the user's systemd --user manager", "")
        return protected

    return check_command(command, protected=fleet)


# ── command parsing: shell-accurate segments without executing anything ──────


def _read_word(text: str, i: int) -> tuple[str, bool, int]:
    """(dequoted word, whether any of it was quoted, end) for a heredoc terminator at `i`."""
    n = len(text)
    out: list[str] = []
    quoted = False
    while i < n and text[i] not in " \t\n;&|()<>":
        if text[i] in ("'", '"'):
            j = text.find(text[i], i + 1)
            j = n if j < 0 else j
            out.append(text[i + 1 : j])
            quoted, i = True, j + 1
            continue
        if text[i] == "\\":
            quoted, i = True, i + 1
        out.append(text[i : i + 1])
        i += 1
    return "".join(out), quoted, min(i, n)


def _heredoc_start(text: str, i: int) -> tuple[str, bool, bool, int]:
    """(terminator, <<- form, quoted, end) of a heredoc operator's word, from after ``<<``."""
    dash = text[i : i + 1] == "-"
    i += dash
    while text[i : i + 1] in (" ", "\t"):
        i += 1
    term, quoted, end = _read_word(text, i)
    return term, dash, quoted, end


def _read_heredoc_body(text: str, i: int, term: str, dash: bool) -> tuple[str, int] | None:
    """The heredoc body from `i` (the first byte after the command line's newline)."""
    n = len(text)
    lines: list[str] = []
    j = i
    while True:
        eol = text.find("\n", j)
        line = text[j : n if eol == -1 else eol]
        if (line.lstrip("\t") if dash else line) == term:
            return "\n".join(lines), (eol + 1 if eol != -1 else n)
        if eol == -1:
            return None  # the text ended without a terminator line
        lines.append(line)
        j = eol + 1


def _match(  # noqa: C901, PLR0912 one branch per lexical state, like _parse
    text: str, i: int, close: str
) -> int:
    """The index of the `close` that ends the construct whose interior starts at `i`; -1 if none.

    `close` is ``)``, ``}``, ``"`` or a backtick. Quotes, nested substitutions, comments and
    heredoc bodies (their apostrophes and parens are text) are skipped.
    """
    n = len(text)
    pending: list[tuple[str, bool]] = []
    code = close == ")"
    while i < n:
        c = text[i]
        if c == close:
            return i
        if c == "\\":
            i += 2
            continue
        if close == "`":
            i += 1
            continue
        end = i
        if c == "$" and text[i + 1 : i + 2] in ("(", "{"):
            end = _match(text, i + 2, ")" if text[i + 1] == "(" else "}")
        elif c == "`":
            end = _match(text, i + 1, "`")
        elif c == '"':
            end = _match(text, i + 1, '"')
        elif c == "'" and close != '"':
            end = _ansi_end(text, i + 1) if text[i - 1] == "$" else text.find("'", i + 1)
        elif c == "(" and code:
            end = _match(text, i + 1, ")")
        elif c == "#" and code and text[i - 1] in " \t\n;(":
            end = text.find("\n", i) - 1  # a comment, up to its newline
            if end < 0:
                return -1
        elif code and text[i : i + 3] == "<<<":
            end = i + 2
        elif code and text[i : i + 2] == "<<":
            term, dash, _quoted, after = _heredoc_start(text, i + 2)
            pending.append((term, dash))
            end = after - 1
        elif c == "\n":
            for term, dash in pending:
                body = _read_heredoc_body(text, end + 1, term, dash)
                if body is None:
                    return -1
                end = body[1] - 1
            pending = []
        if end < 0:
            return -1
        i = end + 1
    return -1


def _ansi_end(text: str, i: int) -> int:
    r"""The closing quote of an ANSI-C ``$'...'`` string (``\'`` does not close it); -1 if none."""
    m = re.compile(r"(?:[^'\\]|\\.)*'", re.DOTALL).match(text, i)
    return m.end() - 1 if m else -1


def _is_arith(text: str, i: int) -> bool:
    """Whether the ``((`` at `i` is an arithmetic command, not two subshells."""
    end = _match(text, i + 1, ")")
    return end > 0 and text[end - 1] == ")" and _match(text, i + 2, ")") == end - 1


def _live_subs(text: str) -> list[str] | None:
    """The substitutions a shell expands inside heredoc or ``${...}`` text; None if unbalanced."""
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        opener = "`" if text[i] == "`" else "$(" if text[i : i + 2] == "$(" else ""
        if opener:
            end = _match(text, i + len(opener), "`" if opener == "`" else ")")
            if end < 0:
                return None
            out.append(text[i + len(opener) : end])
            i = end
        i += 1
    return out


def _heredoc_end(text: str, i: int, term: str, dash: bool, quoted: bool) -> int:
    """Where the text goes on after the heredoc body at `i`; -1 when it never ends.

    In an unquoted body a backslash at the end of a line joins the next line to it, so that
    one is no terminator; a quoted body is taken as it stands.
    """
    line = ""
    while i < len(text):
        eol = text.find("\n", i)
        eol = len(text) if eol < 0 else eol
        line, i = line + text[i:eol], eol + 1
        if not quoted and (len(line) - len(line.rstrip("\\"))) % 2:
            line = line[:-1]
            continue
        if (line.lstrip("\t") if dash else line) == term:
            return min(i, len(text))
        line = ""
    return -1


def _join_lines(  # noqa: C901, PLR0912, PLR0915 a character-level scanner like _parse
    text: str, *, body: bool = False
) -> str:
    """`text` without its line continuations, dropped only where bash drops them.

    A backslash at the end of a comment, in single quotes or in a quoted heredoc body is
    text: the next line stands on its own. `body` scans the body of an unquoted heredoc.
    The stack holds the open constructs: ``(`` and a backtick (code), ``a`` (arithmetic),
    ``{`` and, inside double quotes, ``q`` (parameter expansions), ``"``, and ``h`` (a body).
    """
    out: list[str] = []
    stack = ["h" if body else "("]
    pending: list[tuple[str, bool, bool]] = []
    prev = ""  # the last live character
    i = 0
    while i < len(text):
        c, top, end = text[i], stack[-1], i + 1
        code = top in "(`"
        if c == "\\" and text[end : end + 1] == "\n":
            i += 2
            continue
        if c == "\\" or text[i : i + 2] == "$$":
            out.append(text[i : i + 2])
            prev, i = "\\", i + 2
            continue
        if c == "'" and top not in '"qh':
            end = (_ansi_end(text, end) if prev == "$" else text.find("'", end)) + 1
            end = end or len(text)
        elif c == "#" and code and (prev in " \t\n;&|()" or prev == top):
            stops = [text.find("\n", i), text.find("`", i) if top == "`" else -1]
            end = min((s for s in stops if s >= 0), default=len(text))
        elif c in '"`':
            if top == c:
                stack.pop()
            elif not (c == '"' and top == "h"):
                stack.append(c)
        elif c == "(" and (code or top == "a" or prev == "$"):
            arith = top == "a" or (text[end : end + 1] == "(" and _is_arith(text, i))
            stack.append("a" if arith else "(")
        elif c == "{" and prev == "$":
            stack.append("q" if top in '"qh' else "{")
        elif (c == ")" and top in "(a" and len(stack) > 1) or (c == "}" and top in "{q"):
            stack.pop()
        elif code and c == "<" and (m := _HEREDOC.match(text, i)):
            op, end = m.group().replace("\\\n", ""), m.end()
            text = text[:i] + op + text[end:]
            end = i + len(op)
            if op == "<<":
                term, dash, quoted, after = _heredoc_start(text, end)
                while "\n" in term and 0 <= (k := text.find("\\\n", end)) < after:
                    text = text[:k] + text[k + 2 :]  # the word itself goes over a line break
                    term, dash, quoted, after = _heredoc_start(text, end)
                pending.append((term, dash, quoted))
                end = after
        elif c == "\n" and code and pending:
            out.append(c)
            i = end
            for term, dash, quoted in pending:
                end = _heredoc_end(text, i, term, dash, quoted)
                if end < 0:
                    return "".join(out) + text[i:]  # unterminated: _parse refuses to read it
                out.append(text[i:end] if quoted else _join_lines(text[i:end], body=True))
                i = end
            pending, prev = [], "\n"
            continue
        out.append(text[i:end])
        prev, i = text[end - 1 : end], end
    return "".join(out)


def _parse(  # noqa: C901, PLR0911, PLR0912, PLR0915 a character-level shell scanner: one branch per lexical state
    command: str,
) -> list[_Seg] | None:
    """The segments of `command`, or None when unparseable.

    A small shell scanner: quotes, backslash escapes, nested ``$(...)``/``${...}``/
    ``<(...)``, backticks and ANSI-C ``$'...'`` strings are honoured; ``;``, ``&&``, ``||``,
    ``|``, ``&``, newlines and subshell parens are segment breaks, ``|`` keeping the earlier
    segments as the next one's producer stages. Redirections are kept apart from the words.
    A heredoc's body always follows the NEXT newline, so the rest of its line
    (`cat <<EOF | xargs kill`) is parsed normally first; bodies are DATA except when fed to
    a shell, but the substitutions of an unquoted one are run.
    """
    text = _join_lines(command.replace("\r\n", "\n"))
    segs: list[_Seg] = []
    cur = _Seg()
    producer: list[_Seg] = []
    pending: list[tuple[str, bool, bool, _Seg]] = []
    in_array = False
    in_dquote = False
    redirect = ""  # the operator whose word comes next
    quoted = False  # the current word has a quoted part (so it exists even when empty)
    buf: list[str] = []

    def end_token() -> None:
        nonlocal buf, quoted, redirect
        if buf or quoted:
            word = "".join(buf)
            if redirect:
                cur.redirects.append((redirect, word))
                if redirect.endswith("<<<"):
                    cur.heredocs.append(word)
            else:
                cur.tokens.append(word)
            redirect = ""
        buf, quoted = [], False

    def end_segment(pipe: bool = False, *, fresh: bool = False, sep: str = "") -> None:
        # fresh=True at a command boundary (;, newline, &, ||, ), comment): the next
        # command is NOT fed by the pipeline that just ended (r3 MUST 2)
        nonlocal cur, producer, redirect
        end_token()
        redirect = ""
        seps = cur.seps + sep
        if cur.tokens or cur.heredocs or cur.subs or cur.redirects or cur.sets:
            segs.append(cur)
            seps = sep
        if pipe:
            # after a group or loop, any earlier command may be the one printing
            compound = not cur.tokens or cur.tokens[0] in _CLOSERS
            producer = list(segs) if compound else [*producer, cur]
        elif fresh:
            producer = []
        cur = _Seg(producer=list(producer), seps=seps, array=in_array)

    def expansion(at: int) -> int:
        """Take the whole $(...), ${...}, <(...) or backtick at `at`; -1 when unbalanced."""
        nonlocal quoted
        tick = text[at] == "`"
        closer = "`" if tick else ")" if text[at + 1] == "(" else "}"
        start = at + (1 if tick else 2)
        end = _match(text, start, closer)
        if end < 0:
            return -1
        inner = text[start:end]
        if closer == "}":
            found = _live_subs(inner)
            if found is None:
                return -1
            cur.subs += found
            if m := _DEFAULT_SET.fullmatch(inner):
                cur.sets.append((m.group(1), m.group(2)))
        elif text.startswith("$((", at) and _is_arith(text, at + 1):
            return arithmetic(inner, at, end + 1)
        elif _CASE_IN.search(inner):
            return -1  # a case pattern's own ) ends the match early
        else:
            cur.subs.append(inner.replace("\\`", "`") if tick else inner)
        buf.append(text[at : end + 1])
        cur.dynamic = True
        return end + 1

    def arithmetic(inner: str, at: int, end: int) -> int:
        """Take $((...)) or ((...)): not a command, but it can change variables."""
        found = _live_subs(inner)
        if found is None:
            return -1
        cur.subs += found
        cur.sets += [(name, _UNKNOWN) for name in _arith_sets(inner)]
        if text[at] == "$":
            buf.append(text[at:end])
            cur.dynamic = True
        return end

    def resolve_pending(pos: int) -> int:
        """Read every pending heredoc body from `pos`; -1 when unterminated."""
        nonlocal pending
        for term, dash, literal, seg in pending:
            body = _read_heredoc_body(text, pos, term, dash)
            found = [] if literal else _live_subs(body[0]) if body else None
            if body is None or found is None:
                return -1  # let the conservative path decide
            seg.heredocs.append(body[0])
            seg.subs += found
            pos = body[1]
        pending = []
        return pos

    i, n = 0, len(text)
    while i < n:
        c, nxt = text[i], text[i + 1 : i + 2]
        if c == "`" or (c == "$" and nxt and nxt in "({"):
            i = expansion(i)
            if i < 0:
                return None
            continue
        if c == "$" and (nxt.isalnum() or (nxt and nxt in "_@*#?!$-")):
            cur.dynamic = True
            buf.append(c)
            if nxt in "$#":  # $$ and $#: one word, never the start of the next expansion
                buf.append(nxt)
                i += 1
        elif in_dquote:
            if c == '"':
                in_dquote = False
            elif c == "\\" and nxt and nxt in '"\\$`':
                buf.append(nxt)
                i += 1
            else:
                buf.append(c)
        elif c == "\\" and nxt:
            buf.append(nxt)
            quoted = True
            i += 1
        elif c == "'" or (c == "$" and nxt == "'"):
            start = i + (2 if c == "$" else 1)
            end = _ansi_end(text, start) if c == "$" else text.find("'", start)
            if end < 0:
                return None
            body = text[start:end]
            if c == "$" and "\\" in body:  # \n and \x6b in $'...' are real characters
                try:
                    body = body.encode("latin-1", "backslashreplace").decode("unicode_escape")
                except UnicodeDecodeError:
                    return None
            buf.append(body)
            quoted = True
            i = end
        elif c == '"' or (c == "$" and nxt == '"'):
            in_dquote = quoted = True
            i += c == "$"
        elif c in "<>" and nxt == "(":
            i = expansion(i)
            if i < 0:
                return None
            continue
        elif c in "<>" or (c == "&" and nxt == ">"):
            m = _REDIRECT.match(text, i)
            op = m.group(0) if m else c
            fd = ""
            if buf and not quoted and "".join(buf).isdigit() and c != "&":
                fd, buf = "".join(buf), []  # 2>file: a descriptor, not a word
            end_token()
            i += len(op)
            if op == "<<":
                term, dash, literal, i = _heredoc_start(text, i)
                if not term:
                    return None  # no terminator word: let the conservative path decide
                pending.append((term, dash, literal, cur))
            else:
                redirect = fd + op
            continue
        elif c == "(" and nxt == "(" and not buf and _is_arith(text, i):
            i = arithmetic(text[i + 2 : _match(text, i + 1, ")")], i, _match(text, i + 1, ")") + 1)
            if i < 0:
                return None
            continue
        elif c == "(":
            in_array = bool(buf and _ARRAY.fullmatch("".join(buf)))
            if in_array:
                buf.append(_UNKNOWN)  # x=(1 2): $x is an element, not an empty string
            # a group inherits the pipe (`ps | (kill $p)` is fed), closing it does not
            end_segment(sep=c)
        elif c == ")":
            in_array = False
            end_segment(fresh=True, sep=c)
        elif c == "#" and not buf and not quoted:
            nl = text.find("\n", i)
            i = n if nl == -1 else nl
            continue
        elif c == "\n":
            end_token()
            # a newline right after | or ( continues the pipeline
            end_segment(fresh=bool(cur.tokens or cur.redirects or cur.subs), sep=c)
            i = resolve_pending(i + 1)
            if i < 0:
                return None
            continue
        elif c in ";&":
            end_segment(fresh=True, sep=c)
        elif c == "|":
            end_segment(nxt != "|", fresh=nxt == "|", sep="||" if nxt == "|" else c)
            i += bool(nxt) and nxt in "|&"
        elif c in " \t":
            end_token()
        else:
            if c in "*?[{" or (c == "~" and not buf):
                cur.dynamic = True
            buf.append(c)
        i += 1
    if in_dquote or pending:
        return None
    end_segment()
    return segs


# ── the hook the harness runs ─────────────────────────────────────────────────


def _fail_log(command: str, exc: BaseException, outcome: str = "failed open") -> None:
    """One best-effort line in CCT_DIR/killguard.log: a guard failure must not be silent."""
    cct_dir = os.environ.get("CCT_DIR")
    if not cct_dir:  # no HOME-derived default: cct always exports CCT_DIR to agents
        return
    try:
        os.makedirs(
            cct_dir, mode=0o700, exist_ok=True
        )  # this file is also loaded by path: no cct import
        with open(os.path.join(cct_dir, "killguard.log"), "a", encoding="utf-8") as fh:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
            fh.write(f"{stamp} | hook {outcome} | {type(exc).__name__}: {exc} | {command[:120]}\n")
    except Exception:  # noqa: BLE001, S110 — logging must never break the hook
        pass


# Set by the hook shim, which runs this module from a copy: (the checkoutguard copy, the module that
# wrote the shim). The second names the protected checkout; the copy's own folder is none.
CHECKOUT_FROM: tuple[str, str] | None = None


_GIT_WORD = re.compile(r"(?<![\w.-])git(?![\w-])")  # the word itself, not .git or git-lfs
_GIT_CRASHED = (
    "the checkout guard failed while checking this command, so nothing is known about where its "
    "git runs; for a deploy or a restore, run it from a script in the deploy path"
)
_NO_GUARD = (
    "cct killguard: a guard copy beside this hook is missing or changed, so no git or kill command "
    "runs (a $ or a backtick counts as git); restarting this session writes the copies again"
)


def _checkout_refusals(command: str, cwd: Any) -> list[str]:
    """The checkout guard's refusals (checkoutguard.py, next to this file).

    After a crash a command that names git is refused, reads too: nothing told them apart.
    """
    if not _names(_MAYBE_GIT, command):
        return []
    try:
        beside = os.path.join(os.path.dirname(os.path.abspath(__file__)), "checkoutguard.py")
        path, source = CHECKOUT_FROM or (beside, __file__)
        spec: Any = importlib.util.spec_from_file_location("cct_checkoutguard", path)
        guard = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        here = cwd if isinstance(cwd, str) and cwd else os.getcwd()
        shell = sys.modules[__name__]
        found: list[str] = guard.refusals(command, cwd=here, module_file=source, shell=shell)
    except Exception as e:  # noqa: BLE001 — never fatal: the guard must not brick Bash
        named = _names(_GIT_WORD, command)
        _fail_log(command, e, "crashed, git refused" if named else "failed open")
        return [_GIT_CRASHED] if named else []
    return found


def hook_main(stdin: Any) -> int:
    """PreToolUse hook: read the harness JSON on stdin, block with a reason or allow.

    Any error refuses a command that names a kill or git, judged on the raw input when the command
    could not be read from it; everything else runs. Errors go to ``CCT_DIR/killguard.log``. A
    command the kill guard allows is then checked for a git write in this checkout.
    """
    command = stdin.read()  # the raw input until the command is known
    readable, cwd = False, None
    try:
        body = json.loads(command)
        if body["tool_name"] != "Bash":
            return 0
        command = body["tool_input"]["command"] + ""  # not a string: a TypeError
        readable, cwd = True, body.get("cwd")
        refusals = guard_command(command)
    except Exception as e:  # noqa: BLE001 — never fatal: the guard must not brick Bash
        named = _names(_KILL_WORD, command)
        refusals = [_CRASHED] if named else []
        if not readable and _names(_GIT_WORD, command):
            refusals.append(_GIT_CRASHED)  # no command and no folder to judge its git by
        what = "crashed, kill refused" if named else "crashed, git refused"
        _fail_log(command, e, what if refusals else "failed open")
    rule = "killguard"
    if readable and not refusals:
        rule, refusals = "checkoutguard", _checkout_refusals(command, cwd)
    if not refusals:
        return 0
    reason = f"cct {rule}: " + "; ".join(dict.fromkeys(refusals))
    # the CURRENT PreToolUse schema: a top-level ``decision``/``reason`` pair is deprecated
    # for this event (Claude Code hooks reference) — the deny rides in ``hookSpecificOutput``
    # with ``permissionDecision``/``permissionDecisionReason``, read at exit 0.
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        )
    )
    return 0


# ── wiring the hook into the settings cct already writes ──────────────────────


def _source(name: str) -> bytes:
    """A guard module's source, the one beside this module."""
    # through the loader: in the single-file build the module is a member of a zip
    # (__file__ as is: a relative `python3 ./cct.pyz` keeps the loader's paths relative)
    path = os.path.join(os.path.dirname(__file__), name)
    return __spec__.loader.get_data(path)  # type: ignore[union-attr, no-any-return]


def _module_version() -> str:
    """A content hash of both guard modules: the shim and the settings entry are versioned by it."""
    data = _source("killguard.py") + _source("checkoutguard.py")
    return hashlib.sha256(data).hexdigest()[:8]


def hook_script_path(cfg: Config) -> str:
    """Where the generated hook shim lives (inside CCT_DIR, versioned by module content)."""
    return os.path.join(cfg.cct_dir, "hooks", f"killguard-{_module_version()}.py")


def _note(cfg: Config, text: str) -> None:
    """One best-effort line in the launching CCT_DIR's killguard.log."""
    try:
        with open(os.path.join(cfg.cct_dir, "killguard.log"), "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} | {text}\n")
    except OSError:
        pass


def _recorded_checkout(record: str, mine: str | None) -> str | None:
    """The checkout `record` names; None: nothing recorded and `mine` is none.

    Written once (from `mine`), and replaced only when its path is no checkout any more.
    """

    def kept() -> str | None:
        try:
            with open(record, encoding="utf-8", errors="replace") as fh:
                return fh.read().strip()
        except FileNotFoundError:
            return None

    def holds(root: str | None) -> bool:
        if root is None or not os.path.isabs(root):
            return False
        return os.path.lexists(os.path.join(root, ".git"))

    old = kept()
    if holds(old):
        return old
    if mine is None:
        return None
    if old is not None:  # also an empty or damaged file (a crash, a full disk): names nothing
        _replace(record, mine.encode())
        return mine
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(record), prefix=".kgimpl-")
    with os.fdopen(fd, "wb") as out:
        out.write(mine.encode())
    try:
        os.link(tmp, record)  # fails when another launch was first: its record stands
    except FileExistsError:
        return kept()
    finally:
        os.unlink(tmp)
    return mine


def _protected_module(cfg: Config, hooks: str) -> str:
    """The module path whose checkout the hook protects.

    The launching checkout does not decide it: a second checkout on the live CCT_DIR would leave
    the live one open. The live one is what the account's `~/.local/bin/cct` resolves to (home from
    the password database, never `HOME`); only when that is no checkout,
    `hooks/protected-checkout`.
    """
    from .checkoutguard import checkout_root
    from .secretprov import own_home

    mine = checkout_root(__file__)
    root = checkout_root(os.path.join(own_home(), ".local", "bin", "cct"))
    if root is None:
        record = os.path.join(hooks, "protected-checkout")
        root = _recorded_checkout(record, mine)
        if root is not None:
            text = (
                f"~/.local/bin/cct is in no checkout: protecting {root}, from {record};"
                " link ~/.local/bin/cct to the live checkout's bin/cct"
            )
            print(f"cct: WARN KILLGUARD: {text}", file=sys.stderr)
            _note(cfg, text)
    if root is None:
        return os.path.abspath(__file__)  # no checkout known: nothing to protect
    if root != mine:
        _note(cfg, f"launch from {mine or 'no checkout'}: the hook still protects {root}")
    return os.path.join(root, "cct", "killguard.py")


def write_hook_script(cfg: Config) -> str:
    """Write (refresh) the hook shim and the guard copies it loads; returns the shim's path.

    The copies (`hooks/kgimpl-<hash>.py` and `kgcheckout-<hash>.py`, owner-only) are the sources
    of this module and of checkoutguard.py, so a moved or deleted `cct.pyz` or checkout does not
    turn the kill guard off. When the shim cannot read its input, a copy is missing or does not
    match, or the guard does not load or run, the shim denies input that names git or a kill and
    allows the rest, so a broken guard never blocks other Bash work (VIBE-BUG #1353). It logs
    best-effort to ``CCT_DIR/killguard.log``, as ``hook_main`` does.
    """
    from . import privdirs

    path = hook_script_path(cfg)
    hooks = os.path.dirname(path)
    version = _module_version()
    copy = os.path.join(hooks, f"kgimpl-{version}.py")
    checkout = os.path.join(hooks, f"kgcheckout-{version}.py")
    privdirs.makedirs(hooks)
    _replace(copy, _source("killguard.py"))
    _replace(checkout, _source("checkoutguard.py"))
    digests = [hashlib.sha256(_source(n)).hexdigest() for n in ("killguard.py", "checkoutguard.py")]
    protected = _protected_module(cfg, hooks)
    body = (
        "# generated by cct: loads the killguard copy that lies beside this shim\n"
        "# On any error below only input that names git or a kill is denied: a broken guard must\n"
        "# not block other Bash work. (A HEALTHY run logs nothing.)\n"
        "import io, json, os, re, sys, time\n"
        "sys.dont_write_bytecode = True\n"
        "raw = 'kill'  # input that cannot be read counts as a kill\n"
        "rc = 0\n"
        "ready = False\n"
        "try:\n"
        "    raw = sys.stdin.buffer.read().decode('utf-8')\n"
        "    import hashlib, importlib.util\n"
        f"    for copy, want in (({copy!r}, {digests[0]!r}), ({checkout!r}, {digests[1]!r})):\n"
        "        with open(copy, 'rb') as fh:\n"
        "            if hashlib.sha256(fh.read()).hexdigest() != want:\n"
        "                raise ValueError('a guard copy is not the one written')\n"
        f"    spec = importlib.util.spec_from_file_location('cct_killguard', {copy!r})\n"
        "    mod = importlib.util.module_from_spec(spec)\n"
        "    sys.modules['cct_killguard'] = mod\n"
        "    spec.loader.exec_module(mod)\n"
        f"    mod.CHECKOUT_FROM = ({checkout!r}, {protected!r})\n"
        "    ready = True\n"
        "    rc = mod.hook_main(io.StringIO(raw))\n"
        "except BaseException:\n"
        "    try:\n"
        "        d = os.environ.get('CCT_DIR')\n"
        "        if d:\n"
        "            with open(os.path.join(d, 'killguard.log'), 'a', encoding='utf-8') as fh:\n"
        "                what = ' | shim failed | ' if ready else ' | shim has no guard | '\n"
        "                fh.write(time.strftime('%Y-%m-%dT%H:%M:%S') + what\n"
        "                         + type(sys.exc_info()[1]).__name__ + chr(10))\n"
        "    except OSError:\n"
        "        pass\n"
        "    try:\n"
        "        raw = json.loads(raw)['tool_input']['command'] + ''\n"
        "    except Exception:\n"
        "        pass  # judged as it came\n"
        "    text = raw.replace('\\r\\n', '\\n').replace('\\\\\\n', '')\n"
        "    spellings = (raw, text, re.sub(r'[\\\\\\'\"]', '', text),\n"
        "                 re.sub(r'\\\\[abefnrtv]', ' ', text))\n"
        f"    git = any(re.search({_MAYBE_GIT.pattern!r}, t) for t in spellings)\n"
        f"    kill = any(re.search({_KILL_FORM!r}, t, re.I) for t in spellings)\n"
        f"    for a, b in {_KILL_PAIRS!r}:\n"  # like _Words.search: linear on a long line
        "        for line in '\\n'.join(spellings).split('\\n'):\n"
        "            m = re.search(a, line, re.I)\n"
        "            kill = kill or m and re.compile(b, re.I).search(line, m.end())\n"
        "    if git or kill:\n"
        f"        why = {_SHIM_REFUSED!r} if ready else {_NO_GUARD!r}\n"
        "        print(json.dumps({'hookSpecificOutput': {\n"
        "            'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',\n"
        "            'permissionDecisionReason': why}}))\n"
        "sys.exit(rc)\n"
    )
    _replace(path, body.encode())
    return path


def _replace(target: str, data: bytes) -> None:
    """Write an owner-only file by rename: a hook starting now reads a whole one, never half."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".kgimpl-")  # 0600
    with os.fdopen(fd, "wb") as out:
        out.write(data)
    os.replace(tmp, target)


def hook_entry(command: str) -> str:
    """The deterministic JSON of our PreToolUse entry (stable formatting, for tests)."""
    entry = {"matcher": "Bash", "hooks": [{"type": "command", "command": command}]}
    return json.dumps(entry, separators=(", ", ": "))


def _skip_ws(text: str, i: int) -> int:
    while i < len(text) and text[i] in " \t\r\n":
        i += 1
    return i


def _object_spans(  # noqa: PLR0911 one return per malformed-shape
    text: str, start: int
) -> tuple[dict[str, tuple[int, int]], int] | None:
    """Top-level key spans of the JSON object opening at `start`; (spans, close_index)."""
    i = _skip_ws(text, start)
    if i >= len(text) or text[i] != "{":
        return None
    spans: dict[str, tuple[int, int]] = {}
    i = _skip_ws(text, i + 1)
    if i < len(text) and text[i] == "}":
        return spans, i
    decoder = json.JSONDecoder()
    while True:
        if i >= len(text) or text[i] != '"':
            return None
        try:
            key, end = decoder.raw_decode(text, i)
        except ValueError:
            return None
        i = _skip_ws(text, end)
        if i >= len(text) or text[i] != ":":
            return None
        i = _skip_ws(text, i + 1)
        try:
            _, vend = decoder.raw_decode(text, i)
        except ValueError:
            return None
        spans[key] = (i, vend)
        i = _skip_ws(text, vend)
        if i < len(text) and text[i] == ",":
            i = _skip_ws(text, i + 1)
            continue
        if i < len(text) and text[i] == "}":
            return spans, i
        return None


def _list_spans(text: str, start: int) -> tuple[list[tuple[int, int]], int] | None:
    i = _skip_ws(text, start)
    if i >= len(text) or text[i] != "[":
        return None
    items: list[tuple[int, int]] = []
    i = _skip_ws(text, i + 1)
    if i < len(text) and text[i] == "]":
        return items, i
    decoder = json.JSONDecoder()
    while True:
        try:
            _, end = decoder.raw_decode(text, i)
        except ValueError:
            return None
        items.append((i, end))
        i = _skip_ws(text, end)
        if i < len(text) and text[i] == ",":
            i = _skip_ws(text, i + 1)
            continue
        if i < len(text) and text[i] == "]":
            return items, i
        return None


def merge_hook(raw: bytes, command: str) -> bytes | None:  # noqa: PLR0911 one return per splice outcome
    """Splice our PreToolUse entry into the settings bytes, preserving every other byte.

    Returns the merged bytes (== raw when this very command is already wired), or None when
    the file is not a JSON object the entry could be merged into. An entry that differs in
    ANY part (the guard's version, but also the interpreter or the folder, which may be gone
    by now) is REPLACED in place, so the settings point at what the last launch really has.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    start = _skip_ws(text, 0)
    if start >= len(text):
        text, start = "{}", 0  # an empty settings file: start from an empty object
    obj = _object_spans(text, start)
    if obj is None:
        return None
    spans, close = obj
    entry = hook_entry(command)
    if _SHIM_RE.search(command) is None:
        return None  # not a killguard command: never splice something we cannot identify
    if "hooks" not in spans:
        frag = ("" if not spans else ", ") + f'"hooks": {{"PreToolUse": [{entry}]}}'
        return (text[:close] + frag + text[close:]).encode("utf-8")
    inner = _object_spans(text, spans["hooks"][0])
    if inner is None:
        return None  # hooks is not a JSON object: leave the user's file alone
    hspans, hclose = inner
    if "PreToolUse" not in hspans:
        frag = ("" if not hspans else ", ") + f'"PreToolUse": [{entry}]'
        return (text[:hclose] + frag + text[hclose:]).encode("utf-8")
    lst = _list_spans(text, hspans["PreToolUse"][0])
    if lst is None:
        return None  # PreToolUse is not an array: leave it alone
    items, lclose = lst
    for a, b in items:
        if _SHIM_RE.search(text[a:b]):
            if json.dumps(command) in text[a:b]:
                return raw  # already wired: byte-identical, nothing to write
            return (text[:a] + entry + text[b:]).encode("utf-8")  # stale: replace in place
    frag = ("" if not items else ", ") + entry
    return (text[:lclose] + frag + text[lclose:]).encode("utf-8")
