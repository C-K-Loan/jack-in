"""The one writer of a voice clone's files, and the reader for the rows the dash serves.

Every file of a clone's folder is JSON lines that only grow. `cct` (summary.py, clones.py) and the
dash (notes, call lines) both write through `append`, so the private-fleet purge, which takes the
same lock, loses no line and leaves no file behind.

Standard library only, and nothing from cct: dash.py loads this file by its path.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import stat
import time
from typing import Any


class GoneError(OSError):
    """The file kept being removed while we waited for its lock."""


class ShortError(OSError):
    """Only a part of the line was written."""


def _open(path: str, flags: int) -> int:
    """A plain file of the clone. A link or a fifo in its place is refused, never followed."""
    fd = os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, "not a plain file", path)
    return fd


def append(path: str, row: dict[str, Any], stamp: bool = False) -> None:
    """One more line, under the file's lock. The folder must be there.

    A line that was cut off (a full disk, a crash) is closed first, so that it cannot swallow
    this one. The file may have been removed while we waited for the lock (the private-fleet
    purge): then it is opened again, or the line would go into a file that is gone. `stamp` takes
    the time under the lock: the purge wants the times of a file in order.
    """
    for _ in range(3):
        fd = _open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND)
        with open(fd, "r+b", buffering=0) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            mine = os.fstat(f.fileno())
            try:
                there = os.stat(path)
            except FileNotFoundError:
                continue
            if (mine.st_dev, mine.st_ino) != (there.st_dev, there.st_ino):
                continue
            torn = mine.st_size and os.pread(f.fileno(), 1, mine.st_size - 1) != b"\n"
            line = {**row, "ts": int(time.time())} if stamp else row
            data = (b"\n" if torn else b"") + json.dumps(line).encode() + b"\n"
            if f.write(data) != len(data):
                raise ShortError(errno.ENOSPC, "only a part was written", path)
            return
    raise GoneError(errno.ENOENT, "the file keeps being removed", path)


def rows(path: str, limit: int) -> list[dict[str, Any]]:
    """The rows of the last `limit` bytes; unreadable ones are skipped, no file has none."""
    try:
        with open(_open(path, os.O_RDONLY), "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - limit))
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in data.split("\n"):  # not splitlines: a text may hold U+2028
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            out.append(row)
    return out
