"""One append-only JSON-lines writer for stores under cct_dir that only grow.

0600, a link or a fifo in the file's place is refused (O_NOFOLLOW), one write under the file's
lock, a line cut off by a crash is closed first so it cannot swallow the next one.
`plugins/calls/clonefile.py` is standard library only (the dash loads it by path), so it keeps its
own copy for the clone files; new stores use this one.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import stat
import time
from typing import Any


def _open(path: str, flags: int) -> int:
    fd = os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, "not a plain file", path)
    return fd


def open_read(path: str) -> int:
    """A read-only descriptor of the plain file; FileNotFoundError when it is not there."""
    return _open(path, os.O_RDONLY)


def append(path: str, row: dict[str, Any]) -> None:
    """One more line, stamped with the time under the lock. The folder must be there."""
    fd = _open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND)
    with open(fd, "r+b", buffering=0) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        size = os.fstat(f.fileno()).st_size
        torn = size and os.pread(f.fileno(), 1, size - 1) != b"\n"
        data = (b"\n" if torn else b"") + json.dumps({**row, "ts": int(time.time())}).encode()
        data += b"\n"
        if f.write(data) != len(data):
            raise OSError(errno.ENOSPC, "only a part was written", path)
