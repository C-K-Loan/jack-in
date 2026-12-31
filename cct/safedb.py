"""Read an engine's sqlite store that someone else may have replaced or rewritten.

A boxed agent writes its cell's opencode.db. A fifo there (or as its -wal, -shm or -journal)
hangs whoever opens it, a link makes the host read a file of its choosing, and a plain db can
carry SQL of its own that runs for ever. So: refuse what is not a plain file, then do the
whole read in a CHILD process that is killed at a time limit, may use only so much memory and
refuses to answer more than `MAX_BYTES`. sqlite never opens the store in the caller, and
whatever goes wrong there reads as "could not look".
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import time
from typing import IO, TYPE_CHECKING, Any
from urllib.parse import quote

from . import beneath

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["LIMIT_S", "MAX_BYTES", "UnsafeStoreError", "read", "serve"]

LIMIT_S = 5.0
MAX_BYTES = 32 << 20  # of one answer, as the JSON the caller has to read and parse
_MAX_ERROR = 300  # characters of an error text: sqlite quotes names the box chose
_CHILD_MEMORY = 512 << 20  # the child's address space: one value may be 1 GB
_CHILD_ENV = ("PATH", "LANG")  # all it gets of the caller's environment: no CCT_*, no secrets
_TABLES = ("session", "message", "part")  # what the readers select from
_SIDE = ("-wal", "-shm", "-journal")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # a checkout or cct.pyz
# The child ends itself too, for a caller that died and cannot kill it: SIGALRM's default action,
# set here because an "ignore" is inherited. The memory limit never goes above an inherited hard
# one; where the platform refuses it (macOS), the time and answer limits still hold.
_BOOT = """
import contextlib, resource, signal, sys
root, seconds, memory = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
signal.signal(signal.SIGALRM, signal.SIG_DFL)
signal.alarm(seconds)
hard = resource.getrlimit(resource.RLIMIT_AS)[1]
memory = memory if hard == resource.RLIM_INFINITY else min(memory, hard)
with contextlib.suppress(ValueError, OSError):
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
sys.path.insert(0, root)
from cct import safedb
safedb.serve(sys.stdin, sys.stdout)
"""


class UnsafeStoreError(OSError):
    """The store is not a plain file or table, is behind a link, too big, or did not answer."""


def _check(db: str) -> None:
    """OSError unless `db` and whatever side files it has are plain files."""
    cell = beneath.cell_split(db)
    # the box writes everything below /state: a folder there may be a link too
    if cell and not beneath.real(cell[0], os.path.dirname(db)):
        raise UnsafeStoreError(f"a folder on the way is a link: {db!r}")
    if not stat.S_ISREG(os.lstat(db).st_mode):
        raise UnsafeStoreError(f"not a plain file: {db!r}")
    for suffix in _SIDE:
        try:
            mode = os.lstat(db + suffix).st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise UnsafeStoreError(f"not a plain file: {db + suffix!r}")


def _plain_tables(con: sqlite3.Connection) -> None:
    """Refuse a virtual table anywhere, and a view or generated column in place of a table we read.

    Reading one runs the box's own SQL. Virtual tables first, from the schema's text: listing
    the tables below connects every one of them, and connecting reads its shadow tables. The
    rest asks sqlite's PARSED schema, because that text is the box's to rewrite.
    """
    virtual = "SELECT 1 FROM sqlite_master WHERE lower(CAST(sql AS TEXT)) LIKE '%virtual%'"
    if con.execute(virtual).fetchall():
        raise UnsafeStoreError("not a plain table: the store has a virtual table")
    known = con.execute("PRAGMA table_list").fetchall()  # (schema, name, type, ...)
    if not known:  # sqlite < 3.37 has no such pragma, and then nothing here can be trusted
        raise UnsafeStoreError("not a plain table: this sqlite cannot tell")
    for name in _TABLES:
        kinds = [row[2] for row in known if row[1].lower() == name]
        # table_xinfo's last column marks a hidden or generated one
        if any(k != "table" for k in kinds) or (
            kinds and any(c[6] for c in con.execute(f"PRAGMA table_xinfo({name})"))
        ):
            raise UnsafeStoreError(f"not a plain table: {name}")


def _query(request: dict[str, Any]) -> list[list[list[Any]]]:
    """The rows of each of the request's queries, all from one read transaction.

    Every row is measured as it is read, so too big an answer stops there.
    """
    db, timeout, left = str(request["db"]), float(request["timeout"]), int(request["max_bytes"])
    cell = beneath.cell_split(db)
    if cell:  # also checks what sqlite really opened: a link swapped in after `_check`
        con = beneath.connect_ro(*cell, timeout=timeout)
    else:
        con = sqlite3.connect(f"file:{quote(db)}?mode=ro", uri=True, timeout=timeout)
    try:
        end = time.monotonic() + float(request["limit"])
        con.set_progress_handler(lambda: time.monotonic() > end, 10_000)
        if not con.in_transaction:  # the tables checked are the tables read
            con.execute("BEGIN")
        _plain_tables(con)
        answer: list[list[list[Any]]] = []
        for sql, args in request["queries"]:
            answer.append([])
            for row in con.execute(sql, args):
                left -= len(json.dumps(row, default=str))
                if left < 0:
                    raise UnsafeStoreError(f"over {request['max_bytes']} bytes to read: {db!r}")
                answer[-1].append(list(row))
        return answer
    finally:
        con.close()


def serve(source: IO[str], sink: IO[str]) -> None:
    """The child: one request on `source`, one answer on `sink`."""
    answer: dict[str, Any]
    try:
        answer = {"rows": _query(json.load(source))}
    except sqlite3.Error as e:
        answer = {"sqlite": str(e)[:_MAX_ERROR]}
    except OSError as e:
        answer = {"refused": str(e)[:_MAX_ERROR]}
    except MemoryError:
        answer = {"refused": "the store needs too much memory to read"}
    json.dump(answer, sink, default=str)  # a blob reads as its repr


def _argv(limit: float) -> list[str]:
    """The child's command line; it ends itself 5 s after the caller should have killed it."""
    seconds = str(math.ceil(limit) + 5)
    return [sys.executable, "-I", "-c", _BOOT, _ROOT, seconds, str(_CHILD_MEMORY)]


def read(
    db: str,
    queries: Sequence[tuple[str, Sequence[object]]],
    *,
    limit: float = LIMIT_S,
    timeout: float = 2.0,
) -> list[list[list[Any]]]:
    """The rows of each `(sql, args)` in `queries`, read-only, within `limit` seconds.

    OSError when the store is absent, refused, has more than `MAX_BYTES` to answer, or its reader
    had to be killed; sqlite3.Error when sqlite could not answer.
    """
    _check(db)
    request = {"db": db, "queries": queries, "limit": limit, "timeout": timeout}
    request["max_bytes"] = MAX_BYTES
    try:
        got = subprocess.run(
            _argv(limit),
            input=json.dumps(request).encode(),
            env={k: os.environ[k] for k in _CHILD_ENV if k in os.environ},
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=limit,
            check=True,
        )
        answer = json.loads(got.stdout)
    except subprocess.TimeoutExpired:  # `run` has killed and reaped exactly that child
        raise UnsafeStoreError(f"no answer in {limit:g}s: {db!r}") from None
    except (subprocess.CalledProcessError, ValueError):
        raise UnsafeStoreError(f"the reader process failed: {db!r}") from None
    if "rows" in answer:
        rows: list[list[list[Any]]] = answer["rows"]
        return rows
    if "sqlite" in answer:
        raise sqlite3.DatabaseError(answer["sqlite"])
    raise UnsafeStoreError(answer["refused"])
