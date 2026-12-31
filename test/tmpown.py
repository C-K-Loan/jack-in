"""Temp dirs of the test harness: remove what a test made itself, refuse an unsafe temp dir.

A bare ``tempfile.mkdtemp`` is never cleaned up by anybody; a host's /tmp held thousands of them.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import sys
import tempfile
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def tracking(
    under: str | tuple[str, ...], made: list[str], real: Callable[..., Any]
) -> Callable[..., str]:
    """``mkdtemp`` that notes in ``made`` the dirs asked for by a file under ``under``.

    Only the direct caller counts: product code's dirs, and the ones ``TemporaryDirectory``
    (which removes its own) makes, are not ours to touch.
    """

    def mkdtemp(*args: Any, **kwargs: Any) -> str:
        path: str = real(*args, **kwargs)
        if sys._getframe(1).f_code.co_filename.startswith(under):
            made.append(os.path.abspath(path))
        return path

    return mkdtemp


def remove(made: list[str]) -> None:
    for path in made:
        shutil.rmtree(path, ignore_errors=True)


@contextlib.contextmanager
def owned(under: str | tuple[str, ...]) -> Iterator[None]:
    """Inside the block, a test's ``mkdtemp`` dirs are removed at the end, also on failure."""
    made: list[str] = []
    real = tempfile.mkdtemp
    tempfile.mkdtemp = tracking(under, made, real)  # type: ignore[assignment]
    try:
        yield
    finally:
        tempfile.mkdtemp = real
        remove(made)


def unsafe_parent(path: str) -> str:
    """The first folder from ``path`` up that others can swap entries in, else "".

    The rule cct itself applies (plugins, user hooks): ours or root's, and not group or world
    writable unless sticky.
    """
    here = os.path.realpath(path)
    while True:
        st = os.stat(here)
        mode = stat.S_IMODE(st.st_mode)
        if st.st_uid not in (os.geteuid(), 0) or (mode & 0o022 and not mode & stat.S_ISVTX):
            return f"{here} (mode {mode:o}, uid {st.st_uid})"
        if here == os.path.dirname(here):
            return ""
        here = os.path.dirname(here)
