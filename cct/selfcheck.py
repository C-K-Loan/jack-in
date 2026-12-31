"""`cct selfcheck`: does cct work on this host, with no model and no account?

It runs the `doctor` checks, then starts the fake engine as an agent, sends it one message and
stops it. All of that happens in a throwaway home, state folder and tmux server, so nothing of
the user's is read or changed by the round trip. GREEN means: no required check failed, the send
was CONFIRMED (not only delivered) and nothing was left behind. It proves tmux and cct, not the
user's real engine or login.

One exception: where the account's profile says CCT_CGROUP=on, this sets the usual limits on cct's
own systemd slices, like any start there. They stay, and so may ~/.cct/cache/cgroup-probe.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import TYPE_CHECKING

from . import fakeengine, initcmd, privdirs, secretprov
from .errors import usage
from .transcripts import fake_home
from .version import entry_argv

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from typing import TextIO

    from .config import Config

__all__ = ["selfcheck"]

_NAME = "selfcheck-agent"
# What the throwaway run takes over from the caller. Everything else (CCT_*, TMUX, the engines'
# own variables) stays out, so the run cannot reach the real setup.
_KEEP = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "USER", "LOGNAME")
# The way to the user's service manager. It stays out too, except where the account's own profile
# says CCT_CGROUP=on: there every agent starts under limits that manager sets, the fake one too.
_BUS = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
_STEP_TIMEOUT = 120.0


def _limits_on() -> bool:
    """Does the ACCOUNT's profile say CCT_CGROUP=on? The caller's CCT_PROFILE has no say."""
    try:
        own = secretprov.own_env()
    except secretprov.SecretError:  # a uid without an account row (a container): no profile
        return False
    return own.get("CCT_CGROUP", "").strip().lower() == "on"


def _sandbox_env(cfg: Config, box: str) -> dict[str, str]:
    """The whole environment of the round trip: every place cct writes points inside `box`."""
    keep = (*_KEEP, *_BUS) if _limits_on() else _KEEP
    env = {k: cfg.env[k] for k in keep if cfg.env.get(k)}
    user_home = os.path.join(box, "home")
    state = os.path.join(box, "state")
    engine = [*entry_argv(), fakeengine.VERB, "--home", fake_home(state)]
    env.update(
        HOME=user_home,
        CCT_DIR=state,
        CCT_PROFILE=os.path.join(box, "profile"),
        CCT_CLAUDE_DIR=os.path.join(user_home, ".claude"),
        CCT_ROOT=os.path.join(box, "no-root"),
        CCT_TMUX_SOCKET="cct-selfcheck",
        TMUX_TMPDIR=box,  # the socket lives in the box: no name can collide with a real one
        CCT_ENGINE_CMD_DUMMY=shlex.join(engine),
    )
    if cfg.tmux_bin != "tmux":
        env["CCT_TMUX_BIN"] = cfg.tmux_bin
    return env


def _run(argv: list[str], env: dict[str, str], cwd: str) -> tuple[int, str]:
    """(rc, what it said) of one command of the round trip; rc 124 when it hangs."""
    try:
        got = subprocess.run(
            argv,
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_STEP_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, f"no answer after {_STEP_TIMEOUT:.0f} s"
    except OSError as e:
        return 127, str(e)
    return got.returncode, got.stdout + got.stderr


@contextlib.contextmanager
def _signals_exit() -> Iterator[Callable[[], None]]:
    """SIGTERM and SIGHUP raise SystemExit, so `finally` blocks run; the old handlers return after.

    Yields a function that ignores both, for the cleanup itself: a second signal must not cut it
    short. A signal that was already ignored (`nohup`) stays ignored.
    """
    caught = [s for s in (signal.SIGTERM, signal.SIGHUP) if signal.getsignal(s) != signal.SIG_IGN]

    def ignore() -> None:
        for s in caught:
            signal.signal(s, signal.SIG_IGN)

    def stop(signum: int, _frame: object) -> None:
        ignore()
        raise SystemExit(128 + signum)

    old = {s: signal.getsignal(s) for s in caught}
    try:
        for s in caught:
            signal.signal(s, stop)
        yield ignore
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


def _round_trip(cfg: Config, out: TextIO) -> bool:
    """Spawn, send, stop, in a throwaway folder that is removed afterwards. True when all passed."""
    with _signals_exit() as ignore_signals:
        box = tempfile.mkdtemp(prefix="cct-check-", dir="/tmp")  # socket paths are length-limited
        env = _sandbox_env(cfg, box)
        ok = True
        try:
            work = os.path.join(box, "work")
            privdirs.makedirs(env["HOME"])
            privdirs.makedirs(work)
            cct = entry_argv()
            steps = (
                (
                    "spawn",
                    [*cct, _NAME, "--new", "--detach", "--engine", "dummy"],
                    "fake agent started",
                ),
                (
                    "send",
                    [*cct, "send", "--from", "selfcheck", _NAME, "ping"],
                    "message confirmed",
                ),
                ("kill", [*cct, "kill", _NAME], "fake agent stopped"),
            )
            for label, argv, done in steps:
                rc, said = _run(argv, env, work)
                if rc != 0:  # rc 5 (delivered, unconfirmed) is a failure here too
                    print(f"  FAIL {label:<11} rc {rc}: {said.strip()[-600:]}", file=out)
                    ok = False
                    break
                print(f"  ok   {label:<11} {done}", file=out)
        finally:
            ignore_signals()
            # the box's own tmux server (it dies with any agent a failed step left), then the box
            _run([cfg.tmux_bin, "-L", env["CCT_TMUX_SOCKET"], "kill-server"], env, box)
            shutil.rmtree(box, ignore_errors=True)
    left = os.path.exists(box)
    print(
        f"  {'FAIL' if left else 'ok  '} {'cleanup':<11} "
        + (f"could not remove {box}" if left else "nothing left behind"),
        file=out,
    )
    return ok and not left


def selfcheck(cfg: Config, argv: list[str], out: TextIO | None = None) -> int:
    """`cct selfcheck`: rc 0 and a GREEN line, or rc 1 and a RED line naming what failed."""
    out = sys.stdout if out is None else out
    if argv:
        raise usage("cct: usage: cct selfcheck")
    print("cct selfcheck:", file=out)
    if not initcmd._print(initcmd.checks(cfg), out):  # noqa: SLF001 doctor's own lines
        print("RED: a required check failed (the FAIL lines above).", file=out)
        return 1
    if not _round_trip(cfg, out):
        print("RED: the fake agent round trip failed (the FAIL line above).", file=out)
        return 1
    print(
        "GREEN: cct can start, message and stop an agent here."
        " Your real engine and login were not tested.",
        file=out,
    )
    return 0
