"""State directories are private: what cct creates at or under a state root gets mode 0700.

The umask of a shared host (often 002) otherwise leaves `~/.cct` as 775 with 664 files. A
directory that already exists is NEVER changed (sandbox cells and service users may rely on
it; `cct doctor` warns instead), and nothing outside the registered roots is touched.
"""

from __future__ import annotations

import contextlib
import os

__all__ = ["add_root", "makedirs"]

_ROOTS: set[str] = set()


def add_root(path: str) -> None:
    """Register a state root (`Config` does, for CCT_DIR and every state dir)."""
    if path:
        _ROOTS.add(os.path.abspath(path))


def _is_state(path: str) -> bool:
    return any(path == root or path.startswith(root + os.sep) for root in _ROOTS)


def makedirs(path: str, mode: int = 0o777) -> None:
    """`os.makedirs(path, mode, exist_ok=True)`, creating each missing state directory 0700."""
    missing: list[str] = []
    cur = os.path.abspath(path) if path else ""
    while cur and _is_state(cur) and not os.path.lexists(cur):
        missing.append(cur)
        cur = os.path.dirname(cur)
    if missing:
        os.makedirs(os.path.dirname(missing[-1]), exist_ok=True)
        for d in reversed(missing):
            with contextlib.suppress(FileExistsError):  # another writer made it first
                os.mkdir(d, 0o700)
    os.makedirs(path, mode, exist_ok=True)
