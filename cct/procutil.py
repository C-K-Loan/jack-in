"""Small process and file helpers that several modules used to carry their own copy of (WO-E2).

Only helpers whose copies were byte-for-byte the same behaviour live here. Copies that differ on
purpose stay where they are: `throttle._pid_alive` (EPERM counts as alive), `runs._pid_alive` and
`outbox.writer_alive` (identity-checked), `throttle._try_lock` / `netoutbox._try_flock` (different
exceptions caught), and the `ptyholder` / `ptyentry` copies (lean import by design: the pane's
face must not import this tree).

Stdlib only, so importing it costs nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
from typing import Any

from . import privdirs

__all__ = [
    "pid_alive",
    "proc_start",
    "read_json_dict",
    "same_inode",
    "sha256_file",
    "system_run",
    "write_json_tmp",
]


# where a program that says WHO a process is may come from; $PATH is the caller's
SYSTEM_DIRS = (
    "/usr/bin",
    "/usr/local/bin",
    "/bin",
    "/opt/homebrew/bin",
    "/opt/local/bin",
    "/home/linuxbrew/.linuxbrew/bin",
    "/run/current-system/sw/bin",
)


def system_run(tool: str, *args: str, timeout: float = 10) -> subprocess.CompletedProcess[str]:
    """Run the system's own `tool` (`ps`, `tmux`), taking nothing from the environment.

    Whoever starts cct chooses its PATH, and a `ps` or `tmux` of theirs answers what they like.
    Raises like `subprocess.run`: OSError when no system folder has the tool, TimeoutExpired.
    """
    paths = [os.path.join(d, tool) for d in SYSTEM_DIRS]
    return subprocess.run(
        [next(filter(os.path.exists, paths), paths[0]), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        env={"PATH": os.defpath},
    )


def proc_start(pid: int) -> str:
    """Start ticks of `pid` from /proc (field 22), '' where /proc is absent or the pid is gone.

    (pid, start ticks) identifies a process for the life of the boot: a recycled pid has a
    different start. Field 22 is counted after the `)` that closes the (possibly spaced) comm.
    The comm is raw bytes (any process may set it), so it is never decoded strictly.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            data = fh.read().decode("utf-8", "surrogateescape")
        return data.rpartition(")")[2].split()[19]
    except (OSError, IndexError):
        return ""


def same_inode(fd: int, p: str) -> bool:
    """True iff the open file `fd` is still what `p` names (not unlinked or replaced)."""
    try:
        want, have = os.fstat(fd), os.stat(p)
    except FileNotFoundError:
        return False
    return (want.st_ino, want.st_dev) == (have.st_ino, have.st_dev)


def pid_alive(pid: int) -> bool:
    """kill(pid, 0): no pid (<= 0 or empty) is not alive, and neither is any OSError (EPERM too)."""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def read_json_dict(path: str) -> dict[str, Any] | None:
    """The JSON object at `path`, or None for a missing, unreadable or non-object file."""
    try:
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def write_json_tmp(path: str, rec: dict[str, Any]) -> None:
    """Write `rec` to `path` via a per-thread tmp file, fsync and rename (creates the folder)."""
    privdirs.makedirs(os.path.dirname(path))
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rec, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def sha256_file(path: str) -> str | None:
    """Hex sha256 of the file's bytes, or None when it cannot be read."""
    try:
        with open(path, "rb") as fh:
            h = hashlib.sha256()
            while block := fh.read(1 << 20):
                h.update(block)
            return h.hexdigest()
    except OSError:
        return None
