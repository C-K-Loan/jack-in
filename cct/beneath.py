"""Open files inside a tree a boxed agent can write, without ever following a link it planted.

A cell's `/state` is a folder on the host. The boxed agent cannot read past its box, but it can
leave a symlink there; a host reader that follows it reads any file of the host user. Every open
here starts at an `anchor` the box cannot replace (the state dir itself) and walks down one
component at a time with O_NOFOLLOW, so a link is refused wherever it sits and whenever it is
swapped in: there is no "check, then open by name" for it to win.
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import stat
import time
from typing import IO, TYPE_CHECKING
from urllib.parse import quote

if TYPE_CHECKING:
    from collections.abc import Iterator

# O_PATH (Linux) needs only search permission on the folders above the file
_DIR = os.O_DIRECTORY | os.O_CLOEXEC | getattr(os, "O_PATH", os.O_RDONLY)
_CELL = re.compile(r"(.*/cct-org-[^/]+/state)/(.+)", re.DOTALL)
_SQLITE_FILES = ("", "-wal", "-shm", "-journal")
TRIES = 5


class EscapeError(OSError):
    """The path is a link, passes through one, or is not the plain file it must be."""


def cell_split(path: str) -> tuple[str, str] | None:
    """`(state dir, path below it)` for a path in a cell's `/state` on this host, else None."""
    m = _CELL.fullmatch(path)
    return (m.group(1), m.group(2)) if m else None


def real(anchor: str, path: str) -> bool:
    """True when nothing below `anchor` on the way to `path` is a link (a check, not a guard)."""
    rel = os.path.relpath(path, anchor)
    return os.path.realpath(path) == os.path.normpath(os.path.join(os.path.realpath(anchor), rel))


def _open_dir(anchor: str, parts: list[str]) -> int:
    fd = os.open(anchor, _DIR)
    for part in parts:
        try:
            below = os.open(part, _DIR | os.O_NOFOLLOW, dir_fd=fd)
        finally:
            os.close(fd)
        fd = below
    return fd


def _split(rel: str) -> tuple[list[str], str]:
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise EscapeError(f"not a plain path below its root: {rel!r}")
    return parts[:-1], parts[-1]


def lstat(anchor: str, rel: str) -> os.stat_result:
    """The regular file at `rel` below `anchor`; EscapeError for a link or anything else."""
    parents, name = _split(rel)
    fd = _open_dir(anchor, parents)
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    finally:
        os.close(fd)
    if not stat.S_ISREG(st.st_mode):
        raise EscapeError(f"a link or special file, not followed: {rel!r}")
    return st


def open_file(anchor: str, rel: str, seen: tuple[int, int]) -> IO[bytes]:
    """Open `rel` below `anchor` for reading; it must still be the file `seen` (dev, inode)."""
    parents, name = _split(rel)
    dirfd = _open_dir(anchor, parents)
    try:
        # O_NONBLOCK: a fifo swapped in must not hang the reader
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(name, flags, dir_fd=dirfd)
    finally:
        os.close(dirfd)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != seen:
        os.close(fd)
        raise EscapeError(f"replaced since it was listed: {rel!r}")
    return os.fdopen(fd, "rb")


def _open_files() -> dict[int, tuple[int, int]]:
    """{fd: (dev, inode)} of every regular file this process has open."""
    out = {}
    for name in os.listdir("/dev/fd"):
        try:
            st = os.fstat(int(name))
        except OSError:  # the listing's own fd
            continue
        if stat.S_ISREG(st.st_mode):
            out[int(name)] = (st.st_dev, st.st_ino)
    return out


def connect_ro(
    anchor: str, rel: str, timeout: float = 5.0, *, immutable: bool = False
) -> sqlite3.Connection:
    """`_connect_checked`, tried again when another thread of this process got in its way.

    A second thread can open a file at the same instant, or hold the same db (sqlite then reuses
    a descriptor): both look like an escape. Every try is checked in full, so trying again never
    accepts a link.
    """
    for _ in range(TRIES - 1):
        with contextlib.suppress(EscapeError):
            return _connect_checked(anchor, rel, timeout, immutable)
        time.sleep(0.01)
    return _connect_checked(anchor, rel, timeout, immutable)


def _connect_checked(anchor: str, rel: str, timeout: float, immutable: bool) -> sqlite3.Connection:
    """A read-only connection to the sqlite db `rel` below `anchor`, inside a read transaction.

    sqlite opens by name and follows links (the db; its -wal in older versions), so what it
    REALLY opened is compared afterwards: each of its files must be one that is reachable below
    `anchor` without a link. The files are only stat'ed here: opening and closing the db a second
    time would drop sqlite's own POSIX locks on it. A side file that is no plain file is refused
    BEFORE sqlite sees it: opening a fifo blocks for ever, with the caller's locks held.
    """
    lstat(anchor, rel)
    for suffix in _SQLITE_FILES[1:]:
        with contextlib.suppress(FileNotFoundError):  # most dbs have no side file most of the time
            lstat(anchor, rel + suffix)
    before = _open_files()
    con = sqlite3.connect(  # the URI inline: test_db_14 reads `mode=ro` in the call itself
        f"file:{quote(os.path.join(anchor, rel))}?mode=ro" + "&immutable=1" * immutable,
        uri=True,
        timeout=timeout,
    )
    try:
        con.execute("BEGIN")
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()  # opens the -wal and -shm too
        _check_opened(anchor, rel, before)
    except BaseException:
        con.close()
        raise
    return con


def _closed_wal(anchor: str, rel: str) -> tuple[int, ...] | None:
    """What identifies the content of a WAL db nobody has open; None: any other db.

    The last connection to close a WAL db moves everything into the db and removes its side
    files, so without them the db file alone is complete.
    """
    st = lstat(anchor, rel)  # before the side files: a writer that comes and goes changes it
    for side in _SQLITE_FILES[1:]:
        with contextlib.suppress(FileNotFoundError):
            lstat(anchor, rel + side)
            return None
    with open_file(anchor, rel, (st.st_dev, st.st_ino)) as fh:
        if fh.read(20)[18:] != b"\x02\x02":  # the header's write and read version: WAL
            return None
    return _content(st)


def _content(st: os.stat_result) -> tuple[int, ...]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@contextlib.contextmanager
def snapshot_source(anchor: str, rel: str) -> Iterator[sqlite3.Connection]:
    """A connection to copy the db `rel` below `anchor` from, which writes nothing beside it.

    Even a mode=ro open of a WAL db creates its -wal and -shm when they are missing: it fails
    where the reader may not write ("attempt to write a readonly database"), and elsewhere leaves
    files of the host user in the cell. A closed db is read as immutable instead: no side files
    and no locks, so OSError when the db file changed before the caller was done with it.
    Only for a process with no other connection to the db: reading its header here would drop
    that connection's POSIX locks.
    """
    closed = _closed_wal(anchor, rel)
    with contextlib.closing(connect_ro(anchor, rel, immutable=closed is not None)) as con:
        yield con
    if closed is not None and _content(lstat(anchor, rel)) != closed:
        raise OSError(f"it was written to while it was copied: {rel!r}")


def _check_opened(anchor: str, rel: str, before: dict[int, tuple[int, int]]) -> None:
    """Refuse unless every file opened since `before` is the db or its side files at `rel`."""
    opened = {i for fd, i in _open_files().items() if before.get(fd) != i}
    main, *rest = (_ident(anchor, rel + suffix) for suffix in _SQLITE_FILES)
    if main not in opened or opened - {main, *rest}:
        raise EscapeError(f"sqlite opened a file outside the state dir: {rel!r}")


def _ident(anchor: str, rel: str) -> tuple[int, int] | None:
    try:
        st = lstat(anchor, rel)
    except OSError:
        return None
    return st.st_dev, st.st_ino
