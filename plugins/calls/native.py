"""The tools that make the call session a native cct agent: `route_to`, `cct` and `shell`.

They run as the dash's user, like the commands of any agent in a pane, and with the name of the
call master. toolsock.py decides who may ask, when and how often, and keeps the log; this file
says what runs. `cct` and `route_to` are argument lists, never a shell. `shell` is one.

It is not the human: AI_AGENT marks the environment, so cct's human-only verbs refuse it as they
refuse every agent, and no terminal is attached.

Standard library only, and nothing from cct: dash.py loads this file by its path.
"""

from __future__ import annotations

import contextlib
import os
import re
import selectors
import shlex
import signal
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

TEXT_MAX = 16 * 1024  # characters of one command or message
NAME_MAX = 100
OUT_MAX = 64 * 1024  # bytes of output that go back; the end is kept
ACT_S = 200  # a send has its own limit of 150 s and must not be cut off while it types
QUICK_S = 60
QUICK = {"ls", "who", "peek", "draft", "inbox", "agent-status", "set-task", "fleet-report"}
QUICK |= {"task", "project", "calls"}
SHELL_S, SHELL_MAX_S = 120, 600
KILL_S = 1.0  # between "please stop" and the kill
TICK_S = 0.1
READ_MAX = 1024 * 1024  # bytes: more than a pipe holds, so one read empties it
REPEATED = "these words went to it in the last 10 minutes, not sent again"
ROUTED_S = 600.0  # the same words to the same agent count as a repeat this long
# What `cct send` says with its exit code.
SENT: dict[int | None, str] = {
    0: "delivered",
    5: "delivered, not confirmed: do not send it again",
    8: "held at the agent until its owner accepts it: do not send it again",
    9: "queued until the other computer answers: do not send it again",
}
# The codes that say for certain: nothing was typed and nothing is queued. They are 2 blocked,
# 4 needs a login, 11 unreadable profile (cct/errors.py), and our own 127, cct could not start.
# After every other one, a new one too, the words may have arrived, or the human would order the
# same thing twice. So it is after 1: a usage error, but also what Python ends with when cct dies,
# and that can be after Enter. orders.py uses the same table.
NOT_SENT = frozenset({2, 4, 11, 127})
NOT_CONFIRMED = "not confirmed: look before you send it again"
# A speed bump, not a wall: it stops a command that names a place where credentials lie.
_SECRET = re.compile(
    r"[a-z0-9]-secret|credentials?\.(?:json|db|toml|ya?ml)|\.git-credentials|\.aws/credentials"
    r"|\bauth\.json|\.netrc|\.pgpass|\.ssh/id_|\.gnupg|keyrings?/|/proc/[^/\s]+/environ"
    r"|(?:^|[\s/'\"=])\.env\b|\.npmrc|\.docker/config\.json|\.kube/config|\.pem\b"
    r"|\bgh/hosts\.ya?ml|\bgh\s+auth\s+token|--show-token|\bgh\s+auth\s+status\b[^;|&\n]*\s-\w*t\b",
    re.IGNORECASE,
)
SECRET = "refused: it names a credential store or file, and credentials are never read on a call"  # noqa: S105 -- the refusal's text
# Of the dash's environment: its own settings, its tmux client, who sent what, and the service's.
# TMUX_TMPDIR stays: it says where the tmux server is.
_DROP = re.compile(
    r"TMUX(?:_PANE)?$|CCT_(?:DASH|SEND|VIA$|VOICE|HEADLESS_(?:AS|TOKEN)$|ROUTED$)|INVOCATION_ID$|JOURNAL_STREAM$"
    r"|NOTIFY_SOCKET$|LISTEN_|SYSTEMD_|MANAGERPID"
)


def _word(value: object) -> bool:
    """Whether a program can get it as an argument: no NUL, and no half character."""
    return isinstance(value, str) and not re.search("[\0\ud800-\udfff]", value)


def _text(value: Any, limit: int) -> bool:
    return _word(value) and bool(value.strip()) and len(value) <= limit


def _route_problem(args: dict[str, Any]) -> str | None:
    if set(args) != {"agent", "text"}:
        return "route_to takes 'agent' and 'text'"
    if _text(args["agent"], NAME_MAX) and _text(args["text"], TEXT_MAX):
        return None
    return "'agent' and 'text' must be texts, not empty and not too long"


def _cct_problem(args: dict[str, Any]) -> str | None:
    words = args.get("args")
    if set(args) != {"args"} or not isinstance(words, list) or not words:
        return "cct takes 'args', a list of texts"
    if not all(map(_word, words)) or not words[0].strip():
        return "'args' must be a list of texts that starts with a verb"
    return "'args' is too long" if sum(map(len, words)) > TEXT_MAX else None


def _shell_problem(args: dict[str, Any]) -> str | None:
    if "command" not in args or set(args) - {"command", "timeout_s"}:
        return "shell takes 'command' and 'timeout_s'"
    if not _text(args["command"], TEXT_MAX):
        return "'command' must be a text, not empty and not too long"
    seconds = args.get("timeout_s", SHELL_S)
    if type(seconds) is not int or not 1 <= seconds <= SHELL_MAX_S:  # a bool is an int too
        return f"'timeout_s' must be a whole number from 1 to {SHELL_MAX_S}"
    return None


_PROBLEMS = {"route_to": _route_problem, "cct": _cct_problem, "shell": _shell_problem}


def problem(tool: str, args: Any) -> str | None:
    """Why the arguments do not fit the tool, or None."""
    return _PROBLEMS[tool](args) if isinstance(args, dict) else "the arguments must be an object"


def plan(tool: str, args: dict[str, Any]) -> tuple[list[str], int]:
    """What runs, and for how many seconds at most."""
    if tool == "route_to":
        return ["cct", "send", "--", args["agent"].strip(), args["text"]], ACT_S
    if tool == "cct":
        return ["cct", *args["args"]], QUICK_S if args["args"][0] in QUICK else ACT_S
    return ["bash", "-lc", args["command"]], args.get("timeout_s", SHELL_S)


def shown(tool: str, args: dict[str, Any]) -> str:
    """The command as the log keeps it."""
    return args["command"] if tool == "shell" else shlex.join(plan(tool, args)[0])


def refusal(tool: str, command: str) -> str | None:
    """Why this command does not run, or None. A routed message is words, not a command."""
    return SECRET if tool != "route_to" and _SECRET.search(command) else None


def environment(caller: str) -> dict[str, str]:
    """The dash's environment as the agent `caller` of its user would have it, marked as such."""
    env = {k: v for k, v in os.environ.items() if not _DROP.match(k)}
    return {**env, "CCT_SEND_ORIGIN": caller, "AI_AGENT": "cct-call"}


def _stop(proc: subprocess.Popen[bytes]) -> None:
    """End the command and all it started that is still in its process group."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(KILL_S)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)  # also what the command left in its group
    proc.wait()


def execute(
    argv: list[str], seconds: float, cwd: str, over: Callable[[], bool], env: dict[str, str]
) -> tuple[int | None, bytes, int, str]:
    """Run it -> (exit code or None, the end of its output, bytes in all, why it was stopped).

    Something it left in the background does not hold the answer back.
    """
    if over():  # it may have ended while the caller was checked: then nothing starts
        return None, b"", 0, "not started: the call is over"
    proc = subprocess.Popen(  # the tool's purpose; toolsock.py decides who may ask
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    assert proc.stdout  # noqa: S101 -- for the type checker
    out, total, why, stop = b"", 0, "", time.monotonic() + seconds
    with proc.stdout, selectors.DefaultSelector() as ready:
        ready.register(proc.stdout, selectors.EVENT_READ)
        while True:
            ended = proc.poll() is not None  # before the read, which then has its last words
            more = b""
            if ready.get_map():
                if ready.select(0 if ended else TICK_S):
                    more = os.read(proc.stdout.fileno(), READ_MAX)
                    if not more:
                        ready.unregister(proc.stdout)
            elif not ended:
                time.sleep(TICK_S)
            out, total = (out + more)[-OUT_MAX:], total + len(more)
            if ended:
                return proc.returncode, out, total, ""
            if over():
                why = "stopped: the call is over"
            elif time.monotonic() >= stop:
                why = f"stopped after {seconds:g} seconds"
            if why:
                _stop(proc)
                return None, out, total, why


# (caller, its id, agent, words) -> when they went out. For the whole dash: a send may outlive its
# call, and the next call of the same caller must not send the same words beside it.
_ROUTED: dict[tuple[str, str, str, str], float] = {}
_ROUTED_LOCK = threading.Lock()


class Native:
    """The commands of one call."""

    names = tuple(_PROBLEMS)
    problem = staticmethod(problem)
    shown = staticmethod(shown)
    refusal = staticmethod(refusal)

    def __init__(
        self, cwd: str, caller: str, ident: str = "", *, extra: dict[str, str] | None = None
    ) -> None:
        """Commands run as the agent `caller`, in `cwd` or, when that is not there, at home.

        `ident` is the id of a voice clone's master: another clone may have the name later.
        `extra` is added to the commands' environment (a smoke call's CCT_CALL_TEST).
        """
        self.caller, self.ident, self.extra = caller, ident, dict(extra or {})
        self.cwd = cwd if os.path.isdir(cwd) else os.path.expanduser("~")

    def _repeat(self, key: tuple[str, str]) -> bool:
        """Whether the agent already got these words. If not, it counts as sent from now on."""
        now, mine = time.monotonic(), (self.caller, self.ident, *key)
        with _ROUTED_LOCK:
            for old in [k for k, then in _ROUTED.items() if now - then >= ROUTED_S]:
                del _ROUTED[old]
            if mine in _ROUTED:
                return True
            _ROUTED[mine] = now
        return False

    def run(
        self,
        tool: str,
        args: dict[str, Any],
        over: Callable[[], bool],
        before: Callable[[], object] = bool,
        stop: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Run a tool -> (the answer, what the log keeps of it: no output).

        `over` says that nothing may start any more, `stop` that what runs must end; without one
        `over` says both. `before` is called when it runs: not for words that the agent has.
        """
        argv, seconds = plan(tool, args)
        key = (argv[3], argv[4]) if tool == "route_to" else None
        if key and self._repeat(key):
            return {"to": key[0], "result": REPEATED}, {}
        before()
        if args.get("args") == ["calls", "off"]:
            over = bool  # it ends the call, and must not be stopped by that
        if stop and not over():
            over = stop
        begun = time.monotonic()
        try:
            code, out, total, why = execute(
                argv, seconds, self.cwd, over, {**environment(self.caller), **self.extra}
            )
        except OSError as e:
            code, out, total, why = 127, b"", 0, f"cannot be started: {e.strerror}"
        row = {"rc": code, "secs": round(time.monotonic() - begun, 1), "bytes": total}
        answer: dict[str, Any] = {"exit_code": code, "output": out.decode(errors="replace")}
        if total > len(out):
            answer["truncated"] = f"only the last {len(out)} of {total} bytes are here"
        if why:
            answer["error"] = why
        if key:
            answer["to"] = key[0]
            fails = code in NOT_SENT
            answer["result"] = SENT.get(code, "not delivered" if fails else NOT_CONFIRMED)
            if fails:
                with _ROUTED_LOCK:  # it may be tried again
                    _ROUTED.pop((self.caller, self.ident, *key), None)
        return answer, row
