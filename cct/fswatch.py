"""Event-driven wait for a file to change (#99): inotify on Linux, a plain sleep elsewhere.

The send receipt used to learn that the target's transcript grew by sleeping one POLL tick and
re-reading it. `Watch` replaces the sleep with a block on the kernel's own notification, so the
receipt lands the moment the engine appends the user record instead of up to a tick later.
Stdlib only (ctypes into libc's inotify); where inotify is unavailable `wait` degrades to the
sleep it replaces, so a caller never has to care which one it got (`Watch.event` says).

The watch is on the file's DIRECTORY, filtered to the file's own name: the file may not exist
yet on a fresh session, and an atomic-replace writer swaps the inode.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import os
import select
import struct
import sys
import time
from typing import Any

__all__ = ["Watch"]

_IN_MODIFY, _IN_CLOSE_WRITE, _IN_CREATE, _IN_MOVED_TO = 0x2, 0x8, 0x100, 0x80
_MASK = _IN_MODIFY | _IN_CLOSE_WRITE | _IN_CREATE | _IN_MOVED_TO
_IN_NONBLOCK, _IN_CLOEXEC = 0o4000, 0o2000000
_HDR = struct.Struct("iIII")


def _libc() -> Any:
    """Libc with inotify, or None (not Linux, or no libc found)."""
    if not sys.platform.startswith("linux"):
        return None
    name = ctypes.util.find_library("c")
    try:
        lib = ctypes.CDLL(name, use_errno=True)
        lib.inotify_init1  # noqa: B018 — probes the symbol; AttributeError means no inotify
    except (OSError, TypeError, AttributeError):
        return None
    return lib


class Watch:
    """Wake when `path` is written, created or moved into place; `event` is False on fallback."""

    def __init__(self, path: str) -> None:
        """Start watching `path`'s directory (silently falls back to sleeping if it cannot)."""
        self.name = os.path.basename(path).encode()
        self.fd = -1
        lib = _libc()
        if lib is None:
            return
        fd = lib.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC)
        if fd < 0:
            return
        wd = lib.inotify_add_watch(fd, os.path.dirname(path).encode() or b".", _MASK)
        if wd < 0:  # the directory does not exist yet: nothing to watch, so do not pretend
            os.close(fd)
            return
        self.fd = fd

    @property
    def event(self) -> bool:
        """True when waits block on kernel events rather than sleeping."""
        return self.fd >= 0

    def wait(self, timeout: float) -> bool:
        """Block up to `timeout`s for the file to change. True = it did, False = timed out."""
        if self.fd < 0:
            time.sleep(timeout)
            return False
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                return False
            if self._mine(os.read(self.fd, 65536)):
                return True

    def _mine(self, buf: bytes) -> bool:
        """Does this batch name our file? A sibling's write must not wake us."""
        off = 0
        while off + _HDR.size <= len(buf):
            _wd, _mask, _cookie, ln = _HDR.unpack_from(buf, off)
            name = buf[off + _HDR.size : off + _HDR.size + ln].rstrip(b"\0")
            if name == self.name:
                return True
            off += _HDR.size + ln
        return False

    def close(self) -> None:
        """Release the inotify descriptor."""
        if self.fd >= 0:
            with contextlib.suppress(OSError):
                os.close(self.fd)
            self.fd = -1
