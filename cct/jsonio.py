r"""Locked, atomic JSON file IO (feature 49; the bus bytes of 18 and 52). Not imported outside cct/.

locked(path): exclusive flock on path + ".lock" (parent dir created), held across the caller's
body and released on exit; the data file itself is not opened.
read_json(path, default=None): the parsed JSON, or default on OSError or ValueError (missing,
unreadable, a directory, corrupt JSON, bad UTF-8). Any other exception propagates.
write_json_atomic(path, obj, indent=None): parent dir created; writes a per-writer
path + ".<pid>.<tid>.tmp", fsyncs it, os.replace onto path, so a failed write leaves the old file
(and unlinks its own tmp). Bytes FROZEN as json.dumps(obj,
indent=indent): ensure_ascii, insertion order, no trailing newline; indent=None is one line with
", " and ": " separators, indent=2 (registry, rename, status, accounts) ends items with "," plus
a newline and keeps ": ".
append_jsonl(path, rec): opens "a", takes an exclusive flock on the file itself, writes
json.dumps(rec) + "\n" (one-line shape above), and never rewrites (bus C1: readers hold byte
offsets). The write is buffered: a line within the buffer reaches the file at close, AFTER the
unlock (DEFECTS D8).
append_jsonl_seq(path, rec, fields_from_prev=None) -> (seq, prev_line_bytes): same flock and line
shape, flushed inside the lock; a torn last line first gets a lone "\n"; seq = 1 + the last int
seq among the parseable lines of the final 64 KiB (a longer last line restarts it at 1: DEFECTS
D7), written as the first key, rec's own "seq" dropped; fields_from_prev(previous physical line)
merges after rec (new keys last, a same-named key overwritten in place).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import threading
import time
from contextlib import contextmanager

from . import privdirs

TYPE_CHECKING = False  # not typing's: the pty holder loads this module and must not load typing
if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from typing import Any

__all__ = [
    "append_jsonl",
    "append_jsonl_seq",
    "append_lines",
    "locked",
    "read_json",
    "write_json_atomic",
]


@contextmanager
def locked(path: str) -> Iterator[None]:
    """Exclusive flock on <path>.lock (created if missing), held across the with-body."""
    lock_path = path + ".lock"
    privdirs.makedirs(os.path.dirname(lock_path) or ".")
    # SIM115 suppressed: the handle must outlive this call (held across the
    # yield); a plain `with` would release the lock before the caller's block runs.
    fh = open(lock_path, "a")  # noqa: SIM115
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


def read_json(path: str, default: Any = None) -> Any:
    """Load JSON from path, or return default on any read/parse error."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def read_existing(path: str, default: Any = None) -> Any:
    """`read_json` for a writer: `default` ONLY when the file is missing.

    A file that is there but cannot be read or parsed raises (OSError / ValueError): a writer
    that took `default` for it would replace what it could not read.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def write_json_atomic(path: str, obj: Any, *, indent: int | None = None) -> None:
    """Write a per-writer tmp beside path, fsync, os.replace onto path (X-06); bytes as above.

    THE TMP NAME IS PER WRITER (pid + thread), not the fixed `path + ".tmp"` it used to be.
    Several callers write the same file from concurrent processes with no lock of their own
    (`cluster.write_slice` on a fan-out, the rename.py registry loops, `acct_map`), and two
    writers sharing ONE tmp name is not a race that loses an update, it is one that CRASHES:
    writer A opens and truncates the tmp, writer B opens and truncates the same tmp, A's
    os.replace moves it away, and B's os.replace then raises FileNotFoundError out of
    whatever command was running — a `cct send` routed through `cluster.route` died this way
    in review. A unique name makes each writer's replace act on its own bytes; the last
    replace wins, which is the ordinary lost-update semantics the unlocked callers already
    accept. A failed write unlinks its own tmp so a refusal mid-write leaves no debris.
    """
    d = os.path.dirname(path) or "."
    privdirs.makedirs(d)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    body = json.dumps(obj, indent=indent)
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def keep_copy(path: str, tag: str = "corrupt") -> str:
    """Give the file a second name, `<path>.<tag>-<UTC time>`, and return it; `path` stays.

    For a file whose absence means something to its readers: keep a copy, then write the new one
    over `path`. A kill or a full disk in between leaves the old file where it was. Never replaces
    an earlier copy (a hard link refuses a name that is taken).
    """
    while True:
        aside = _aside_name(path, tag)
        with contextlib.suppress(FileExistsError):
            os.link(path, aside)
            return aside


def _aside_name(path: str, tag: str) -> str:
    base = f"{path}.{tag}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    aside, n = base, 1
    while os.path.lexists(aside):  # two within one second
        n += 1
        aside = f"{base}-{n}"
    return aside


def move_aside(path: str, tag: str = "corrupt") -> str:
    """Rename a state file to `<path>.<tag>-<UTC time>` and return the new name.

    The one way a writer gets past a file it cannot read: the bytes are kept, never overwritten
    and never deleted, and an earlier aside copy is never replaced. Call it under the file's lock.
    """
    aside = _aside_name(path, tag)
    os.rename(path, aside)
    return aside


def append_jsonl(path: str, rec: dict[str, Any]) -> None:
    """Append ONE json line under a flock on the file; it lands at close, after unlock (D8)."""
    privdirs.makedirs(os.path.dirname(path) or ".")
    with open(path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.write(json.dumps(rec) + "\n")
        fcntl.flock(fh, fcntl.LOCK_UN)


def append_jsonl_at(path: str, rec: dict[str, Any]) -> tuple[int, str]:
    """The bus's unchanged line bytes plus their in-lock byte offset, for DB replay IDs.

    Flush before releasing the lock so another writer cannot allocate the same offset.
    The legacy writer above retains its exact behavior while the DB store is off.
    """
    privdirs.makedirs(os.path.dirname(path) or ".")
    body = json.dumps(rec)
    with open(path, "ab") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.write(body.encode("utf-8") + b"\n")
        fh.flush()
        # O_APPEND chooses the actual offset at write time, even if an older
        # writer flushes after releasing its flock (D8). json.dumps is ASCII.
        offset = fh.tell() - len(body) - 1
    return offset, body


def append_lines(path: str, raw: bytes) -> None:
    """Append whole raw lines to a KEPT archive, on disk (fsync) before this returns.

    For a store about to drop rows: file them here first, then drop them. An OSError means the
    rows are not filed and the caller must leave them where they are. A crash between the two
    steps leaves the rows in both places: a duplicate, never a loss. A torn last line (a crash
    mid-append) is ended first, so it never swallows the next row. No lines is no write.
    """
    if not raw.strip():
        return
    privdirs.makedirs(os.path.dirname(path) or ".")
    with open(path, "ab+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        size = fh.seek(0, os.SEEK_END)
        fh.seek(max(0, size - 1))
        torn = fh.read(1) not in (b"", b"\n")
        fh.write(b"\n" * torn + raw + b"\n" * (not raw.endswith(b"\n")))
        fh.flush()
        os.fsync(fh.fileno())


def _tail(fh: Any) -> tuple[int, bytes]:
    """(last parseable int seq, last physical line) in the final 64 KiB; (0, b"") when empty."""
    fh.seek(0, os.SEEK_END)
    size = fh.tell()
    if size == 0:
        return 0, b""
    window = min(size, 65536)
    fh.seek(size - window)
    phys = [p for p in fh.read(window).split(b"\n") if p != b""]
    last_phys = phys[-1] if phys else b""
    for chunk in reversed(phys):
        try:
            obj = json.loads(chunk)
        except ValueError:
            continue  # torn/corrupt complete line -> skip (never allocates its seq)
        seq = obj.get("seq")
        if isinstance(seq, int):
            return seq, last_phys
    return 0, last_phys


def append_jsonl_seq(
    path: str,
    rec: dict[str, Any],
    *,
    fields_from_prev: Callable[[bytes], dict[str, Any]] | None = None,
    seq_floor: int = 0,
) -> tuple[int, bytes]:
    """Append ONE json line with an in-lock monotonic ``seq``; return (seq, prev_line_bytes).

    ``fields_from_prev`` exists because the previous line's bytes are known only inside the
    lock, before serialization: a caller that must embed a field derived from them (the FED-F
    hash chain) passes a function instead. None (the default) is never called, so a caller
    without it writes the same bytes as before the seam.

    ``seq_floor`` is the highest seq already issued OUTSIDE this file (a rotated journal's
    sealed segments): the next seq is ``max(file tail, seq_floor) + 1``, so a fresh segment
    continues the numbering instead of restarting it. 0 (the default) changes nothing.

    THE FILE WE LOCKED MUST STILL BE THE FILE AT `path`: a rotation renames the active segment
    while holding this same flock, so a writer that opened the old inode and was waiting on the
    lock would otherwise append into the SEALED segment and break its digest. After taking the
    lock the inode is compared with the path's; a mismatch releases and retries on the new file.
    """
    privdirs.makedirs(os.path.dirname(path) or ".")
    while True:
        with open(path, "ab+") as fh:  # binary: byte-offset tail-scan + torn-tail inspection
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                try:
                    stale = os.fstat(fh.fileno()).st_ino != os.stat(path).st_ino
                except OSError:
                    stale = True  # the path vanished under us (renamed away): retry creates it
                if stale:
                    continue
                fh.seek(0, os.SEEK_END)
                if fh.tell():
                    fh.seek(fh.tell() - 1)
                    if fh.read(1) != b"\n":
                        fh.write(b"\n")  # torn-tail repair (prefix untouched — X-07b-safe)
                        fh.flush()
                last_seq, prev_bytes = _tail(fh)
                seq = max(last_seq, seq_floor) + 1
                line = {"seq": seq}
                line.update({k: v for k, v in rec.items() if k != "seq"})
                if fields_from_prev is not None:
                    line.update(fields_from_prev(prev_bytes))  # F's chain, computed IN-LOCK
                fh.seek(0, os.SEEK_END)
                fh.write(json.dumps(line).encode("utf-8") + b"\n")
                fh.flush()
                return seq, prev_bytes
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
