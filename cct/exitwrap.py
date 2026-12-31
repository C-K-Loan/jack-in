"""The exit launcher: a pane's engine writes its own exit status where cct can read it back.

tmux 3.4 sometimes leaves `#{pane_dead_status}` empty (a race between the pty EOF and the
reaping), so a dead engine pane was recorded with `exit_code: None` and the real cause was lost
(P0 #1212, opencode dying 6 s after a first message). The pane command is therefore

    cct _exit-wrap --file <cct_dir>/exit/<name>.json -- <the whole old pane command>

The launcher runs the command as a CHILD (same argv, env, cwd, tty, stdin/out/err: nothing the
engine can see changes), waits, and writes `{"code", "signal", "start", "end", "pid"}` before
returning the child's own status (128+N for a signal death, like a shell). Readers (`panegone`)
take that file first and fall back to tmux's `pane_dead_status`.

The launcher opens the (empty) record at the start and keeps it open, so the record belongs to
this launch, not to a name: `cct rename` moves the file and the engine's death still lands in it,
and a new launch under the same name unlinks it (`clear`) without ever reading a stranger's exit.

Stdlib only and imported by `bin/cct` before anything else: it must start fast. A cell launch
wraps the host side (`sudo ... cct-enter ... podman exec`), so nothing is needed inside the cell:
the hop returns the engine's status. Best effort throughout: a state dir that cannot be written
never stops the engine or changes its exit status.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time

from . import privdirs

VERB = "_exit-wrap"
NOT_FOUND = 127  # the shell's "command not found"
NOT_RUNNABLE = 126  # the shell's "found but cannot execute"


def path(cct_dir: str, name: str) -> str:
    """Where `name`'s launcher writes its record."""
    return os.path.join(cct_dir, "exit", f"{name}.json")


def wrap_argv(entry: list[str], cct_dir: str, name: str, argv: list[str]) -> list[str]:
    """`argv` run under the launcher; `entry` is the stable `cct` entry (ptyhost.stable_entry)."""
    return [*entry, VERB, "--file", path(cct_dir, name), "--", *argv]


def clear(cct_dir: str, name: str) -> None:
    """Forget an earlier run's record: a new launch must never read the last launch's death."""
    with contextlib.suppress(OSError):
        os.unlink(path(cct_dir, name))


def renamed(cct_dir: str, old: str, new: str) -> None:
    """`old` is called `new` now: its open record goes with it, over one an earlier `new` left."""
    clear(cct_dir, new)
    with contextlib.suppress(OSError):
        os.rename(path(cct_dir, old), path(cct_dir, new))


def read(cct_dir: str, name: str) -> dict[str, object]:
    """The recorded exit of `name`'s last launch; {} when none (not wrapped, still running)."""
    try:
        with open(path(cct_dir, name), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _open(file: str) -> int:
    """The new, empty record at `file` (an empty one reads as "none"); -1 when it cannot be made."""
    try:
        privdirs.makedirs(os.path.dirname(file))
        with contextlib.suppress(FileNotFoundError):
            os.unlink(file)  # never write into a record an earlier launcher still holds
        return os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        return -1


def _write(fd: int, record: dict[str, object]) -> None:
    with contextlib.suppress(OSError):
        os.write(fd, json.dumps(record).encode())  # one small write: a reader sees all or none
        os.close(fd)


def main(argv: list[str]) -> int:
    """`_exit-wrap --file <path> -- <argv...>`: run argv, record how it ended, return its status."""
    if len(argv) < 4 or argv[0] != "--file" or argv[2] != "--":
        sys.stderr.write("cct: _exit-wrap --file <path> -- <argv...>\n")
        return 2
    file, cmd = argv[1], argv[3:]
    child: subprocess.Popen[bytes] | None = None
    early: list[int] = []

    def forward(sig: int, _frame: object) -> None:  # tmux's kill reaches the engine through us
        if child is None:
            early.append(sig)
        else:
            child.send_signal(sig)

    def ignore(_sig: int, _frame: object) -> None:
        """Ctrl-C: the tty sends it to the engine as well, and only the engine decides."""

    # handlers, not SIG_IGN (the engine would inherit that), and in place before it starts
    before = {s: signal.signal(s, forward) for s in (signal.SIGHUP, signal.SIGTERM)}
    before |= {s: signal.signal(s, ignore) for s in (signal.SIGINT, signal.SIGQUIT)}
    record = _open(file)
    start = time.time()
    try:
        child = subprocess.Popen(cmd)
        for sig in early:
            child.send_signal(sig)
        status = child.wait()
    except OSError as e:
        sys.stderr.write(f"cct: cannot run {cmd[0]}: {e.strerror}\n")
        code = NOT_FOUND if isinstance(e, FileNotFoundError) else NOT_RUNNABLE
        _write(record, {"code": code, "signal": None, "start": start, "end": time.time()})
        return code
    finally:
        for sig, old in before.items():
            signal.signal(sig, old)
    sig_no = -status if status < 0 else None
    _write(
        record,
        {
            "code": None if sig_no else status,
            "signal": sig_no,
            "start": start,
            "end": time.time(),
            "pid": child.pid,
        },
    )
    return 128 + sig_no if sig_no else status
