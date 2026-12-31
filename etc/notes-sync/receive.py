# ruff: noqa: INP001 -- not a package: sent as program text
"""The far end of notes-sync: fed to `python3 -I -` over ssh, stdlib only.

Writes its own fixed names into one folder under the ssh user's home. For a changed file the new
bytes go to a temp file, the old ones are COPIED to `.history/`, then the temp file is renamed over
the old one, so a crash at any point leaves a whole file in place. Nothing is deleted. It prints
only `copied|failed <name> ...`, and LAST-SYNC in the folder says when a run was last good.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import signal
import stat
import sys  # noqa: F401 -- the sender appends `sys.exit(main(...))`
import time
from pathlib import Path

NAMES = ("NOTES.md", "HANDOFF.md", "CLAUDE.md")
CAP = 1 << 20
LIMIT = 40  # seconds: we outlive an ssh the sender stopped, and must not keep the lock
STATE = re.compile(r"send|missing|changed while read|refused: [A-Za-z0-9 -]{1,60}")
PART = re.compile(r"(?!\.\.?$)[A-Za-z0-9_.-]+")
TAG = re.compile(r"[A-Za-z0-9-]{1,32}")


def landed(name: str, tag: str) -> str:
    """The name on this side: a CLAUDE.md here would be read as the reader's own instructions."""
    return f"CLAUDE.from-{tag}.md" if name == "CLAUDE.md" else name


def open_folder(name: str, parent: int | None = None) -> int:
    """An fd of the folder, never through a link, and only one of our own."""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    if os.fstat(fd).st_uid != os.getuid():
        os.close(fd)
        msg = "the folder belongs to another user"
        raise OSError(msg)
    return fd


def make_folder(name: str, parent: int) -> int:
    """`open_folder`, creating it first when missing."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(name, 0o700, dir_fd=parent)
    return open_folder(name, parent)


def plain(fd: int) -> os.stat_result:
    """Refuse anything but our own regular file with one name."""
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1 or st.st_uid != os.getuid():
        os.close(fd)
        msg = "not our own plain file"
        raise OSError(msg)
    return st


def current(folder: int, name: str) -> bytes | None:
    """What `name` holds now, None when it does not exist."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except FileNotFoundError:
        return None
    plain(fd)
    with os.fdopen(fd, "rb") as f:
        return f.read()


def write(folder: int, name: str, data: bytes, flags: int) -> None:
    """Write `data` to `name` and fsync it. `flags`: O_EXCL for a file that must be new."""
    flags |= os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK  # a FIFO: an error at once
    fd = os.open(name, flags, 0o600, dir_fd=folder)
    plain(fd)
    with os.fdopen(fd, "wb") as f:
        f.truncate(0)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def replace(folder: int, name: str, data: bytes) -> None:
    """Put `data` at `name` by rename. One temp name per file: the run holds the folder's lock."""
    write(folder, f".{name}.tmp", data, 0)
    os.replace(f".{name}.tmp", name, src_dir_fd=folder, dst_dir_fd=folder)
    os.fsync(folder)


def store(folder: int, name: str, data: bytes) -> str | None:
    """Put `data` at `name`; None when it already holds exactly that, else what to log."""
    old = current(folder, name)
    if old == data:
        return None
    write(folder, f".{name}.tmp", data, 0)
    said = hashlib.sha256(data).hexdigest()[:12]
    if old is not None:
        history = make_folder(".history", folder)
        try:
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            write(history, f"{name}.{stamp}.{secrets.token_hex(8)}", old, os.O_EXCL)
            os.fsync(history)
        finally:
            os.close(history)
        said += " history"
    os.replace(f".{name}.tmp", name, src_dir_fd=folder, dst_dir_fd=folder)
    os.fsync(folder)
    return said


def checked(entry: dict[str, str]) -> bytes:
    """The bytes of one sent file, judged again here."""
    data = base64.b64decode(entry["data"], validate=True)
    data.decode("utf-8")
    if len(data) > CAP or hashlib.sha256(data).hexdigest() != entry["sha256"]:
        msg = "size or sum"
        raise ValueError(msg)
    return data


def history_bytes(folder: int) -> int:
    """How much the kept copies take."""
    try:
        history = open_folder(".history", folder)
    except FileNotFoundError:
        return 0
    try:
        return sum(
            os.stat(n, dir_fd=history, follow_symlinks=False).st_size for n in os.listdir(history)
        )
    finally:
        os.close(history)


def status(folder: int, tag: str, states: dict[str, str]) -> bytes:
    """LAST-SYNC: the time, each name's sum here and state there, the history's size."""
    lines = [time.strftime("last good run %Y-%m-%dT%H:%M:%SZ", time.gmtime())]
    for name in NAMES:
        try:
            data = current(folder, landed(name, tag))
            here = "none" if data is None else hashlib.sha256(data).hexdigest()
        except OSError:
            here = "unreadable"
        state = states.get(name, "")
        there = "sent" if state == "send" else state if STATE.fullmatch(state) else "unknown"
        lines.append(f"{landed(name, tag)}: here sha256 {here}, source {there}")
    lines.append(f".history: {history_bytes(folder)} bytes")
    return ("\n".join(lines) + "\n").encode("ascii")


def run(folder: int, tag: str, files: dict, states: dict[str, str]) -> int:
    """Store what was sent, then say so in LAST-SYNC when everything went well."""
    rc = 0
    for name in NAMES:
        if name not in files:
            continue
        try:
            if said := store(folder, landed(name, tag), checked(files[name])):
                print(f"copied {name} {said}")
        except (OSError, ValueError, KeyError):
            print(f"failed {name}")
            rc = 1
    if not rc:
        replace(folder, "LAST-SYNC", status(folder, tag, states))
    return rc


def main(payload: str) -> int:
    """`receive`, ended by SIGALRM's default action after LIMIT: every file is whole at any time."""
    signal.alarm(LIMIT)
    try:
        return receive(payload)
    finally:
        signal.alarm(0)


def receive(payload: str) -> int:
    """Open the folder (its parent must exist), lock it and `run`."""
    got = json.loads(payload)
    parts, tag = got["dest"].split("/"), got["tag"]
    try:
        if len(parts) < 2 or not all(map(PART.fullmatch, parts)) or not TAG.fullmatch(tag):
            msg = "bad folder or tag"
            raise OSError(msg)  # noqa: TRY301
        parent = open_folder(str(Path.home().joinpath(*parts[:-1])))
        try:
            folder = make_folder(parts[-1], parent)
        finally:
            os.close(parent)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX)
            return run(folder, tag, got["files"], got["state"])
        finally:
            os.close(folder)
    except OSError:
        print("failed folder")
        return 1
