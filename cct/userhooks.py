"""User hooks: a command on an agent state change, a quality gate before a task is ready.

Parity gap 10. Built ON the in-process hook bus (``cct/hooks.py``), not beside it: ``install``
subscribes one function to the core ``status`` event, exactly like a plugin does. Both hooks are
OFF by default (``CCT_HOOK_STATE`` / ``CCT_HOOK_READY`` unset): with nothing configured ``install``
subscribes nothing and ``ready_gate`` returns at once, so a stock cct behaves as before.

What a hook command is, and is not:

* It is split with ``shlex`` and run WITHOUT a shell (no ``;``/``$()`` surprises from a payload).
* The file is opened once, checked and run through that descriptor, so it sees its own path as
  ``/proc/self/fd/N``.
* Its first word is an ABSOLUTE path to an executable that only the operator (or root) can
  change: owned by them, not group- or world-writable, and in directories nobody else can write
  (``_checked``). Anything else is refused and not run. Later words are the operator's own
  arguments and are not checked.
* The state hook also gets four ARGUMENTS after the operator's own: agent name, fleet, old state,
  new state.
* No hook runs for an agent of a private fleet unless ``CCT_HOOK_PRIVATE_FLEETS`` names it; when
  any fleet is private, an agent with no readable mapping counts as private.
* It gets one JSON object on stdin and nothing else of cct: its environment is a short allowlist
  (PATH, HOME, LANG, USER, LOGNAME), so no ``CCT_*`` value, token or session env reaches it.
* It runs with the user's own rights, in the caller's working directory, in its own process group,
  and is killed (group SIGKILL) when ``CCT_HOOK_TIMEOUT`` seconds lapse.
* A failure (refused, missing, crash, timeout, non-zero exit) is written to ``cct errors`` ONCE
  and not again until the hook has succeeded or fails differently. Nothing is retried.
* Its output is never shown or stored, except the first ``_FEEDBACK_MAX`` chars of the READY gate's
  output when it vetoes.
* The state hook is FIRE-AND-FORGET: it is started detached and the status write returns at once,
  so a slow command never stalls an agent. A supervisor child enforces the timeout. Nothing is
  ever printed to the caller, whose output is an agent's pane.
* ``crashed`` is not a status an agent writes: ``panegone.record_exit`` (the one place a pane
  that died by itself is recorded) calls ``crashed`` here.
* The READY gate is synchronous (a gate by design). It blocks ONLY on exit code 2 (the Claude Code
  quality-gate convention); every other failure fails OPEN with a warning.

The payload carries state words, the agent/task id and the agent's own one-line reason or note.
It never carries a transcript, a pane, a message body or any secret.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import TYPE_CHECKING, Any

from . import errlog, hooks
from .errors import EXIT_BLOCKED, CctError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .config import Config

__all__ = ["crashed", "install", "ready_gate"]

# The states a state hook may fire for. `needs-input` is the dash's word for `waiting`.
STATES = ("idle", "blocked", "waiting", "done", "crashed", "working")
_ALIASES = {"needs-input": "waiting", "needs_input": "waiting"}
_DEFAULT_STATES = ",".join(STATES[:-1])  # working is opt-in: it fires at every turn start
_TIMEOUT_DEFAULT = 5.0
_TIMEOUT_MAX = 60.0
_ENV_ALLOW = ("PATH", "HOME", "LANG", "USER", "LOGNAME")
_FEEDBACK_MAX = 2000
_NAME_MAX = 200
_LINKS_MAX = 40
_PROC_FD = "/proc/self/fd"
VETO = 2  # the gate's "stop and tell the agent" exit code


def _warn(what: str, why: str) -> None:
    print(f"cct: WARNING — {what} hook {why}; ignored, the operation stands", file=sys.stderr)


def _timeout(cfg: Config) -> float:
    try:
        v = float(cfg.env.get("CCT_HOOK_TIMEOUT", ""))
    except ValueError:
        return _TIMEOUT_DEFAULT
    return min(max(v, 1.0), _TIMEOUT_MAX) if math.isfinite(v) else _TIMEOUT_DEFAULT


def _states(cfg: Config) -> set[str]:
    raw = cfg.env.get("CCT_HOOK_STATES") or _DEFAULT_STATES
    words = (_ALIASES.get(w.strip(), w.strip()) for w in raw.split(","))
    return {w for w in words if w in STATES}


class _RefusedError(ValueError):
    """The configured executable is one somebody else could change."""


def _others_can_write(st: os.stat_result) -> bool:
    """A directory someone else can swap entries in: not ours, or shared without the sticky bit."""
    shared = bool(st.st_mode & 0o022) and not st.st_mode & stat.S_ISVTX
    return st.st_uid not in (os.geteuid(), 0) or shared


def _resolve(path: str) -> str:
    """The real file behind ``path``, checking EVERY directory and link crossed on the way.

    Like ssh: a link in the middle of a chain can be turned by whoever can write its directory,
    so checking only the two ends is not enough. Raises _RefusedError (why) or OSError.
    """
    here, left, links = os.sep, path.split(os.sep), 0
    while left:
        part = left.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            here = os.path.dirname(here)
            continue
        if _others_can_write(os.stat(here)):
            raise _RefusedError(f"{path} is under {here}, which others can write")
        step = os.path.join(here, part)
        st = os.lstat(step)
        if not stat.S_ISLNK(st.st_mode):
            here = step
            continue
        links += 1
        if st.st_uid not in (os.geteuid(), 0) or links > _LINKS_MAX:
            raise _RefusedError(f"{path} goes through a link that is not yours, or loops")
        target = os.readlink(step)
        left = target.split(os.sep) + left
        here = os.sep if os.path.isabs(target) else here
    return here


@contextlib.contextmanager
def _checked(path: str) -> Iterator[tuple[int, str]]:
    """(open descriptor, what to exec) of an executable only the operator can change.

    The file is opened ONCE and it is that descriptor which is checked and then run, so nothing
    done to the path afterwards changes what runs. Raises _RefusedError with the reason.
    """
    if not os.path.isabs(path):
        raise _RefusedError(f"{path!r} is not an absolute path")
    try:
        real = _resolve(path)
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise _RefusedError(f"{path} cannot be checked ({e.strerror})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not st.st_mode & 0o111:
            raise _RefusedError(f"{path} is not an executable file")
        if st.st_uid not in (os.geteuid(), 0) or st.st_mode & 0o022:
            raise _RefusedError(
                f"{path} must be owned by you (or root) and not group- or world-writable"
            )
        # no /proc (macOS): the real path, whose every directory was just checked
        yield fd, f"/proc/self/fd/{fd}" if os.path.isdir(_PROC_FD) else real
    finally:
        os.close(fd)


def _marker(cct_dir: str, what: str) -> str:
    return os.path.join(cct_dir, f"hook-{what}.failed")


def _log_once(cct_dir: str, what: str, why: str) -> None:
    """One ``cct errors`` row per distinct failure, not one per state change. Never raises."""
    marker = _marker(cct_dir, what)
    with contextlib.suppress(OSError), open(marker, encoding="utf-8") as fh:
        if fh.read() == why:
            return
    with contextlib.suppress(OSError), open(marker, "w", encoding="utf-8") as fh:
        fh.write(why)
    errlog.record(cct_dir, "userhooks", f"{what}-hook-failed", why)


def _exec(
    command: str, data: bytes, limit: float, *, keep: bool, extra: list[str] | None = None
) -> tuple[int | None, str]:
    """(exit code, output) of one hook run; (None, why) when refused, not started or timed out.

    Output goes to a file (``keep``) or nowhere, never a pipe: a grandchild that holds a pipe
    open would otherwise keep us waiting past the timeout.
    """
    try:
        argv = shlex.split(command)
        env = {k: v for k, v in os.environ.items() if k in _ENV_ALLOW}
        with (
            _checked(argv[0] if argv else "") as (fd, executable),
            tempfile.TemporaryFile() as sink,
        ):
            proc = subprocess.Popen(
                argv + (extra or []),
                executable=executable,
                pass_fds=(fd,),  # a #! script is read by its interpreter from this descriptor
                stdin=subprocess.PIPE,
                stdout=sink if keep else subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
            try:
                proc.communicate(data, timeout=limit)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):  # our own child's group (started above)
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                return None, f"timed out after {limit:g}s"
            sink.seek(0)
            out = sink.read(_FEEDBACK_MAX * 4).decode("utf-8", "replace")
    except _RefusedError as e:
        return None, f"refused: {e}"
    except (OSError, ValueError) as e:
        return None, f"could not start ({e})"
    return proc.returncode, out[:_FEEDBACK_MAX].strip()


def _report(cct_dir: str, what: str, rc: int | None, out: str) -> str:
    """Log a run that did not end in exit 0 (None = not run); returns what went wrong."""
    why = out if rc is None else "" if rc == 0 else f"exited {rc}"
    if why:
        _log_once(cct_dir, what, why)
    else:
        with contextlib.suppress(OSError):
            os.unlink(_marker(cct_dir, what))
    return why


def _supervise(command: str, limit: float, cct_dir: str, extra: list[str]) -> None:
    """The detached half of a state hook: payload on stdin, run it, enforce the timeout.

    Entry point of the child ``_spawn`` starts, so the cct process that wrote the state never
    waits on the user's command. Its own stdout/stderr are /dev/null; failures go to the error log.
    """
    rc, out = _exec(command, sys.stdin.buffer.read(), limit, keep=False, extra=extra)
    _report(cct_dir, "state", rc, out)


_SUPERVISOR = (
    "import sys; sys.path[:1] = [sys.argv[1]]; from cct import userhooks; "
    "userhooks._supervise(sys.argv[2], float(sys.argv[3]), sys.argv[4], sys.argv[5:])"
)
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _spawn(
    command: str, payload: dict[str, Any], limit: float, cct_dir: str, extra: list[str]
) -> None:
    """Start the state hook DETACHED and return at once (a few ms), never raising.

    The payload is the child's stdin from an unlinked temp file, so there is no pipe to fill and no
    feeder thread that would die when the cct process exits. The supervisor child owns the timeout
    and the group kill.
    """
    env = {k: v for k, v in os.environ.items() if k in _ENV_ALLOW}
    try:
        # a file, not a pipe: writing before anyone reads can never block the monitor
        with tempfile.TemporaryFile() as feed:
            feed.write(json.dumps(payload).encode())
            feed.seek(0)
            subprocess.Popen(
                [sys.executable, "-c", _SUPERVISOR, _ROOT, command, repr(limit), cct_dir, *extra],
                stdin=feed,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
    except (OSError, ValueError) as e:  # ValueError: a NUL in an argument
        _log_once(cct_dir, "state", f"could not start ({e})")


def _mapping(cfg: Config, name: str) -> dict[str, Any] | None:
    """The agent's mapping, or None; the "newer cct" skip line must not land in a pane."""
    from . import mapping as mapping_mod

    return mapping_mod.load_listing(cfg, name, out=io.StringIO())


def _fleet(cfg: Config, name: str) -> str | None:
    """The agent's fleet; None when no hook may see this agent.

    With any private fleet on this host, an agent that cannot be placed (no mapping, or one that
    is corrupt or written by a newer cct) counts as private; while the list of private fleets is
    lost, so does every agent whose fleet CCT_HOOK_PRIVATE_FLEETS does not name.
    """
    from . import privacy

    try:
        private, everyone = privacy.private_fleets(cfg), privacy.undecided(cfg)
        m = _mapping(cfg, name)
        fleet = str((m or {}).get("fleet") or "")
        if (private or everyone) and name != "human":
            words = cfg.env.get("CCT_HOOK_PRIVATE_FLEETS", "").split(",")
            opted = {w.strip() for w in words} - {"", privacy.UNPLACED}  # by name only
            held = privacy.fleets_of(cfg, name)  # by every view, not the caller's mapping alone
            secret = held if everyone else held & (private | {privacy.UNPLACED})
            if m is None or secret - opted:
                return None
    except Exception as e:  # noqa: BLE001 -- not knowing whether it is private means no hook
        _log_once(cfg.cct_dir, "fleet", f"cannot tell the fleet ({type(e).__name__})")
        return None
    with contextlib.suppress(OSError):
        os.unlink(_marker(cfg.cct_dir, "fleet"))
    return fleet


def _state_changed(cfg: Config, name: str, old: str, new: str, **more: str) -> None:
    """The ONE place a state hook is started, for every old -> new change of every source."""
    command = cfg.env.get("CCT_HOOK_STATE", "").strip()
    if not command or old == new or new not in _states(cfg):
        return
    fleet = _fleet(cfg, name)
    if fleet is None:
        return
    # every value is capped: the old state comes from a file as it is, and argv has a size limit
    name, fleet = name[:_NAME_MAX], fleet[:_NAME_MAX]
    old = old if old in STATES else ""
    more = {k: v[:_FEEDBACK_MAX] for k, v in more.items()}
    _spawn(
        command,
        {
            "event": "state",
            "name": name,
            "fleet": fleet,
            "state": new,
            "prev_state": old,
            "needs_input": new == "waiting",
            "reason": "",
            "on": "",
            **more,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
        _timeout(cfg),
        cfg.cct_dir,
        [name, fleet, old, new],
    )


_installed: list[Config] = []  # the newest config the one subscriber works from


def _on_status(
    *,
    name: str = "",
    state: str = "",
    reason: str = "",
    on: str = "",
    prev_state: str | None = None,
    **_ctx: Any,
) -> None:
    # prev_state is None for a write that is not a state change (set-task): never fires.
    if prev_state is not None:
        _state_changed(_installed[-1], name, prev_state, state, reason=reason, on=on)


def crashed(cfg: Any, name: str) -> None:
    """An agent's process died by itself (``panegone.record_exit``). Never raises.

    ``cfg`` may be the pty holder's slim facts (cct_dir + env): the real Config is built then.
    """
    try:
        if not hasattr(cfg, "status_dir"):
            from .config import Config

            cfg = Config.from_env(cfg.env)
        if not cfg.env.get("CCT_HOOK_STATE", "").strip():
            return
        from . import status

        uuid = str((_mapping(cfg, name) or {}).get("uuid") or "")
        old = str(status.record(cfg, name, uuid).get("state") or "")
        _state_changed(cfg, name, old, "crashed")
    except Exception as e:  # noqa: BLE001 -- a hook must never break what saw the death
        errlog.note(cfg, "userhooks", "crashed-hook-failed", type(e).__name__, throttle_s=3600.0)


def install(cfg: Config) -> bool:
    """Subscribe the state hook to the core ``status`` event; True when one is set up.

    Once per process image: the MCP server calls this and so does the ``cli.main`` of every verb it
    forks, and two subscriptions would run the hook twice.
    """
    if not cfg.env.get("CCT_HOOK_STATE", "").strip():
        return False
    _installed[:] = [cfg]
    if _on_status not in hooks.subscribers("status"):
        hooks.subscribe("status", _on_status)
    return True


def ready_gate(cfg: Config, **ctx: Any) -> None:
    """Run the quality-gate command before a task moves to ready; raise only on a veto (exit 2).

    ``ctx`` is the task (id, project, by, note). Unset command: return. Any failure other than the
    veto warns and lets the move go ahead (fail open), so a broken gate script never wedges a dev.
    """
    command = cfg.env.get("CCT_HOOK_READY", "").strip()
    by = str(ctx.get("by") or "")  # "" = a human at a terminal, who has no fleet
    if not command or (by and _fleet(cfg, by) is None):
        return
    payload = {"event": "ready", **ctx, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    rc, out = _exec(command, json.dumps(payload).encode(), _timeout(cfg), keep=True)
    if rc == VETO:
        raise CctError(
            "cct: the ready gate (CCT_HOOK_READY) refused this task"
            + (f":\n{out}" if out else " (no feedback given)"),
            EXIT_BLOCKED,
        )
    if why := _report(cfg.cct_dir, "ready", rc, out):
        _warn("ready", why)
