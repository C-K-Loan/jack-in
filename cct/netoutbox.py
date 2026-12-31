"""Sender-side NETWORK outbox + receiver dedupe (cct-15): a cross-host send survives a dead link.

THE DEFECT: the #99 journal (`cct/outbox.py`) lives on the TARGET host. With the ssh link down the
target is unreachable, so a send was never journaled anywhere: measured (M9 bench), a 30 s link
drop lost 3 of 5 cross-host sends (rc 3 after 9 s, nothing queued), a 49 s drop lost all 5.

THE FIX, three parts:

  1. SENDER QUEUE. Before any network hop the message is appended (and fsynced) to
     `<outbox_dir>/net/<host>.jsonl` with a message id. Event rows, last op for an id wins:
         queue  the message, written BEFORE the hop
         retry  the replay of an EARLIER message got a retryable refusal (bounded, see MAX_TRIES)
         close  the hop returned a verdict (any rc): nothing left to deliver
     A row is PENDING iff queued and not closed. Only an UNREACHABLE host (ssh rc 255) leaves a
     row pending; every other verdict closes it, because the caller (or the receiver's own #99
     journal) owns it from there.

  2. REPLAY, in order per host, by whoever next touches that host: the next `cct send` to it
     (it drains the older rows FIRST, so order is kept), the `cct monitor` sweep (a host nobody
     messages again would otherwise wait forever), or `cct outbox --flush`. No daemon. One
     drainer per host at a time (flock on `<host>.lock`); the first row that cannot go ends the
     pass, so a later message never overtakes an earlier one.

  3. RECEIVER DEDUPE. The id crosses the hop as the env prefix `CCT_SEND_ID=<id>` (the frozen
     remote surface is untouched, as for CCT_SEND_FAST). The receiving `cct send` records the id
     once the payload was Entered (rc 0/5/8) in `<cct_dir>/send-seen.jsonl` and answers a repeat
     with the recorded rc WITHOUT typing. So a replay after an uncertain delivery (the link died
     after the remote typed but before the verdict came back) types exactly once. Refusals
     (rc 2/3/4/6) are NOT recorded: nothing was typed, a replay may legitimately try again.

rc 9 (`EXIT_QUEUED`) is what the original caller sees while the row is pending.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import glob
import json
import os
import re
import signal
import socket
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any

from . import errlog, outbox, privdirs
from .errors import EXIT_FAILED
from .jsonio import append_lines

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .config import Config

__all__ = [
    "FAIL_KEEP",
    "MAX_AGE",
    "SEEN_TTL",
    "busy",
    "claim",
    "closed_rc",
    "delivered_elsewhere",
    "drain",
    "failed",
    "kick",
    "mark_seen",
    "nap",
    "new_id",
    "pending",
    "pending_hosts",
    "queue",
    "retrier_alive",
    "retry_lock_path",
    "seen_rc",
    "typing_started",
    "valid_id",
]

RAN_OUT = -1  # a batch answer's rc for the row that was running when the hop's time was up

CLOSE_KEEP = 300.0  # a closed row's verdict stays readable this long (its caller may still ask)
MAX_AGE = 24 * 3600  # a row undelivered this long is FAILED loudly (sender told); never before
FAIL_KEEP = 7 * 86400  # how long a failed row stays visible in `cct outbox` (then: the archive)
# A refusal the remote will repeat forever: the target does not exist there. Everything else that
# is not a delivery (busy, blocked, login, contested, a blipping real target) is TRANSIENT.
LEASE_TTL = (
    30.0  # a caller's in-flight mark on its own row: a dead caller's row is replayed after it
)
LOCK_WAIT = 5.0  # s a pass waits for the drain lock before asking if its holder is STOPPED
VERDICT_WAIT = 10.0  # s the verdict write waits for a RUNNING write-lock holder
WLOCK_WAIT = 1.0  # s a journal rewriter (compaction, .done) waits for the write lock, then skips
OWN_GRACE = 0.5  # seconds a send waits for another drainer's lock before leaving its row queued
_UNKNOWN_TARGET = "has no mapping uuid"
_NO_AGENT = "cct send: no such agent "  # the same, as a voice front end is told (namehint)
SSH_REFUSED = "ssh-refused:"  # the detail prefix of an ssh failure that is NOT 'host unreachable'
CLAIM_WAIT = (
    30.0  # seconds a replay waits on another run of the SAME id before refusing (retryable)
)
SEEN_TTL = 30 * 86400  # how long a delivered id stays in the live seen file (then: its archive)
SEEN_COMPACT_BYTES = 256 * 1024  # past this size mark_seen compacts by tmp + rename
_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_DELIVERED = (0, 5, 8)  # rc values meaning the payload was Entered: record for dedupe


def new_id() -> str:
    """A fresh message id (32 hex chars)."""
    return uuid.uuid4().hex


def valid_id(sid: object) -> bool:
    """True iff `sid` is a well-formed message id (anything else is ignored, never trusted)."""
    return isinstance(sid, str) and bool(_ID_RE.fullmatch(sid))


def _dir(cfg: Config) -> str:
    return os.path.join(cfg.outbox_dir, "net")


def _file(cfg: Config, host: str) -> str:
    return os.path.join(_dir(cfg), re.sub(r"[^A-Za-z0-9._-]", "_", host) + ".jsonl")


@contextlib.contextmanager
def _wlock(cfg: Config, host: str, *, mode: str = "rewrite") -> Iterator[bool]:
    """The journal's write lock (a SEPARATE file: compaction replaces the data file); yields held.

    `mode="rewrite"` (compaction) gets it BOUNDED: after WLOCK_WAIT it yields False and SKIPS
    (harmless: compaction only tidies). `mode="verdict"` (the `.done` file) waits for a RUNNING
    holder up to VERDICT_WAIT (a skipped verdict is a wrong rc 9 for the caller, M24c) and skips
    at once only for a STOPPED one. Neither ever goes on without the lock: a stopped holder may
    be mid-rewrite.

    An APPEND (`mode="append"`) waits for it as before, however long a running holder takes, except
    that a holder proven STOPPED (state `T`, M24h) for WLOCK_WAIT would hang every new send to its
    timeout: then the append goes on WITHOUT the lock (yields False). `_append` and `_compact` keep
    that safe (inode re-check, tail copy).
    """
    privdirs.makedirs(_dir(cfg), 0o700)
    fd = os.open(_file(cfg, host) + ".w", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        start = time.monotonic()
        got = _try_flock(fd)
        while not got:
            waited = time.monotonic() - start
            known = _known_stopped(fd)  # proven stopped before (still T now): no wait again
            if mode == "append":
                stop = known or (waited >= WLOCK_WAIT and _holder_stopped(fd))
            elif mode == "verdict":
                stop = (
                    known
                    or waited >= VERDICT_WAIT
                    or (waited >= WLOCK_WAIT and _holder_stopped(fd))
                )
            else:
                stop = known or waited >= WLOCK_WAIT
            if stop:
                break
            time.sleep(0.005)
            got = _try_flock(fd)
        if got:
            _stamp_lock(fd)
        yield got
    finally:
        os.close(fd)


def _append(cfg: Config, host: str, rec: dict[str, Any]) -> None:
    """Append one row and fsync it: durable before the caller proceeds, under the write lock.

    Only when the lock's holder is STOPPED does it go on without it. A compaction resumed after
    that may have renamed the journal under the write, so the inode is re-checked and the write
    repeated (outside the lock, never recursively) unless the row is already in the live file (the
    compactor's tail copy carried it) or its id has been closed meanwhile. It raises if the
    journal keeps being replaced: a row is never dropped silently.
    """
    privdirs.makedirs(_dir(cfg), 0o700)
    # a per-row nonce: two byte-identical rows (a repeated release) stay distinguishable
    raw = json.dumps({**rec, "n": os.urandom(4).hex()}, ensure_ascii=True)
    line = (raw + "\n").encode("ascii")
    path = _file(cfg, host)
    for _ in range(4):
        with _wlock(cfg, host, mode="append"):
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line)
                os.fsync(fd)
                if _same_file(fd, path):
                    return
            finally:
                os.close(fd)
        if raw in _read_lines(path):
            return  # the compactor's tail copy carried it over: a re-write would reorder ops
        if rec.get("op") == "queue" and closed_rc(cfg, host, str(rec["id"])) is not None:
            return  # delivered and closed meanwhile: do not bring it back
    raise OSError(errno.EIO, f"outbox journal for '{host}' was replaced under a write 4 times")


def _read_lines(path: str) -> set[str]:
    try:
        with open(path, encoding="ascii", errors="replace") as fh:
            return {ln.rstrip("\n") for ln in fh}
    except OSError:
        return set()


def _same_file(fd: int, path: str) -> bool:
    try:
        have = os.stat(path)
    except OSError:
        return False
    want = os.fstat(fd)
    return (want.st_ino, want.st_dev) == (have.st_ino, have.st_dev)


def _read_path(p: str) -> list[dict[str, Any]]:
    try:
        with open(p, "rb") as fh:
            return _parse(fh.read())
    except OSError:
        return []


def _parse(data: bytes) -> list[dict[str, Any]]:
    return [row for _raw, row in _lines(data) if row is not None]


def _lines(data: bytes) -> list[tuple[bytes, dict[str, Any] | None]]:
    """(raw line, its row or None when it is not one), in file order; blank lines are nothing."""
    out: list[tuple[bytes, dict[str, Any] | None]] = []
    for raw in data.split(b"\n"):
        if raw.strip():
            try:
                row = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                row = None
            out.append((raw, row if isinstance(row, dict) else None))
    return out


def queue(cfg: Config, host: str, row: dict[str, Any], *, leased: bool = False) -> str:
    """Durably queue `row` (name, msg, high, origin, fast) for `host`; return its message id.

    `leased`: the caller is about to hop this row itself, so it is born LEASED (the lease rides
    the queue record): the background pass can never see it unleased and hop it first (M24g: the
    pass hopped 0.11-0.17 s in, the caller's separate lease row came 0.01-0.03 s too late).
    """
    msg_id = new_id()
    now = time.time()
    rec = {"op": "queue", "id": msg_id, "host": host, "ts": now, **row}
    if leased:
        rec["lease_until"] = now + LEASE_TTL
        rec["lease_pid"], rec["lease_start"] = _me()
        rec["lease_host"] = socket.gethostname()
    _append(cfg, host, rec)
    return msg_id


def _me() -> tuple[int, str]:
    """(pid, start ticks) of THIS process: who holds a lease, so a dead holder is recognisable."""
    pid = os.getpid()
    return pid, outbox._proc_start(pid)  # noqa: SLF001 — the one /proc reader


def release(cfg: Config, host: str, msg_id: str) -> None:
    """Hand a leased row back to the background pass (the caller did not deliver it)."""
    _lease(cfg, host, msg_id, 0)


def _lease(cfg: Config, host: str, msg_id: str, ttl: float = LEASE_TTL) -> None:
    """Mark `msg_id` IN FLIGHT in its caller's hands for `ttl` seconds (0 releases it).

    The background pass skips a leased row (and holds its target's later rows behind it): the
    caller is already hopping it, so a second hop would only be deduped by the receiver. A caller
    that dies leaves the lease to EXPIRE, then the row is replayed as before (exactly-once stays
    the receiver's claim, #454/#455).
    """
    pid, start = _me()
    rec = {"op": "lease", "id": msg_id, "until": time.time() + ttl if ttl else 0.0}
    _append(cfg, host, {**rec, "pid": pid, "start": start, "lhost": socket.gethostname()})


def _done_file(cfg: Config, host: str) -> str:
    return _file(cfg, host)[: -len(".jsonl")] + ".done"  # not `.jsonl`: `hosts()` ignores it


def _close(cfg: Config, host: str, msg_id: str, rc: int) -> None:
    now = time.time()
    # the verdict goes down FIRST: the moment the close row removes the id from `pending`, a
    # caller that waited for the host lock must already be able to read it (M24c: a false rc 9
    # 0.06 s after the receipt). A small side file, so the journal still compacts to nothing.
    with _wlock(cfg, host, mode="verdict") as got:
        if got:  # (not got: a stuck holder; the verdict is a convenience, the close row is truth)
            keep = [
                r
                for r in _read_path(_done_file(cfg, host))
                if now - float(r.get("ts") or 0) < CLOSE_KEEP
            ]
            keep.append({"id": msg_id, "rc": rc, "ts": now})
            tmp = f"{_done_file(cfg, host)}.tmp{os.getpid()}"
            with open(tmp, "w", encoding="ascii") as fh:
                fh.write("".join(json.dumps(r) + "\n" for r in keep))
            os.replace(tmp, _done_file(cfg, host))
    _append(cfg, host, {"op": "close", "id": msg_id, "rc": rc, "ts": now})


def _states(
    rows: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """(pending, failed) by id from the event rows; last op for an id wins."""
    live: dict[str, dict[str, Any]] = {}
    dead: dict[str, dict[str, Any]] = {}
    gone: set[str] = set()  # closed / failed: a re-written queue row must not bring it back
    for r in rows:
        op, rid = r.get("op"), str(r.get("id"))
        if op in ("close", "fail"):
            gone.add(rid)
        if op == "queue" and rid not in gone:
            live[rid] = {**r, "last_rc": None, "last_detail": ""}
        elif op == "lease" and rid in live:
            live[rid]["lease_until"] = float(r.get("until") or 0)
            live[rid]["lease_pid"], live[rid]["lease_start"] = r.get("pid"), r.get("start", "")
            live[rid]["lease_host"] = r.get("lhost", "")
        elif op == "note" and rid in live:
            live[rid].update(last_rc=r.get("rc"), last_detail=str(r.get("detail") or ""))
        elif op == "defer" and rid in live:
            live[rid]["deferred"] = float(r.get("ts") or 0)
        elif op == "close":
            live.pop(rid, None)
        elif op == "fail" and rid in live:
            dead[rid] = {
                **live.pop(rid),
                "reason": str(r.get("reason") or ""),
                "failed_ts": r.get("ts"),
            }
    return live, dead


def _pending_of(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return list(_states(rows)[0].values())


def closed_rc(cfg: Config, host: str, msg_id: str) -> int | None:
    """The verdict a pass recorded for `msg_id` (a row someone ELSE delivered), else None.

    A foreground send that waited for the host lock can find its row already delivered by the
    background pass: it must answer that verdict, not "queued, do NOT re-send" (M24b: 21 false
    rc 9 on a healthy link).
    """
    now = time.time()
    rc = None
    for r in _read_path(_done_file(cfg, host)):
        if str(r.get("id")) == msg_id and now - float(r.get("ts") or 0) < CLOSE_KEEP:
            rc = int(r["rc"])
    return rc


def delivered_elsewhere(cfg: Config, host: str, own: str) -> int | None:
    """`own`'s verdict if it is no longer queued (another pass closed it), else None."""
    if any(r["id"] == own for r in pending(cfg, host)):
        return None
    return closed_rc(cfg, host, own)


def pending(cfg: Config, host: str) -> list[dict[str, Any]]:
    """Queued-and-not-closed rows for `host`, in queue order (with last refusal, if any)."""
    return _pending_of(_read_path(_file(cfg, host)))


def failed(cfg: Config, host: str) -> list[dict[str, Any]]:
    """Rows that FAILED for good (sender told) in the last FAIL_KEEP seconds, with `reason`."""
    now = time.time()
    dead = _states(_read_path(_file(cfg, host)))[1]
    return [r for r in dead.values() if now - float(r.get("failed_ts") or 0) < FAIL_KEEP]


def hosts(cfg: Config) -> list[str]:
    """Hosts with a queue file (pending or recently failed rows): a directory scan."""
    try:
        files = sorted(f for f in os.listdir(_dir(cfg)) if f.endswith(".jsonl"))
    except OSError:
        return []
    found: list[str] = []
    for f in files:
        rows = _read_path(os.path.join(_dir(cfg), f))
        first = next((r for r in rows if r.get("op") == "queue"), None)
        if first:
            found.append(str(first["host"]))
    return found


def pending_hosts(cfg: Config) -> list[str]:
    """Hosts with at least one pending row (no network)."""
    return [h for h in hosts(cfg) if pending(cfg, h)]


def retry_lock_path(cfg: Config, host: str) -> str:
    """The flock file that makes the per-host retrier a singleton."""
    return _file(cfg, host) + ".retry.lock"


def _locked(path: str) -> bool:
    """True iff another process holds the flock on `path` (non-blocking probe, never keeps it)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


def retrier_alive(cfg: Config, host: str) -> bool:
    """True iff a retrier for `host` holds its singleton lock (so a new spawn would only lose)."""
    return _locked(retry_lock_path(cfg, host))


def busy(cfg: Config, host: str) -> bool:
    """True iff a delivery pass to `host` is running right now (it holds the drain lock)."""
    return _locked(_file(cfg, host) + ".lock")


def _kick_path(cfg: Config, host: str) -> str:
    return _file(cfg, host) + ".kick"


def kick(cfg: Config, host: str) -> None:
    """Tell a waiting retrier the host is reachable NOW: it resets its backoff and retries.

    Only meaningful while a retrier exists (no file is made otherwise).
    """
    if retrier_alive(cfg, host):
        with contextlib.suppress(OSError), open(_kick_path(cfg, host), "w") as fh:
            fh.write(f"{time.time()}\n")


def _kicked(cfg: Config, host: str) -> int:
    try:
        return os.stat(_kick_path(cfg, host)).st_mtime_ns
    except OSError:
        return 0


def nap(cfg: Config, host: str, seconds: float, sleep: Callable[[float], None]) -> bool:
    """Sleep `seconds` in 1 s slices; return True early if a kick arrived meanwhile."""
    seen = _kicked(cfg, host)
    left = seconds
    while left > 0:
        step = min(1.0, left)
        sleep(step)
        left -= step
        if _kicked(cfg, host) != seen:
            return True
    return False


def _scrap_stale_tmp(cfg: Config, path: str, own: str) -> None:
    """MOVE temp files a killed compaction left behind into `<outbox>/net-scrap` (never delete).

    Called under the write lock, so no other compaction is mid-write: every `<path>.tmp*` that
    is not `own` is a leftover. A pid-reused name is overwritten by `os.replace` anyway.
    """
    scrap = os.path.join(cfg.outbox_dir, "net-scrap")
    for stale in glob.glob(glob.escape(path) + ".tmp*"):
        if stale == own:
            continue
        privdirs.makedirs(scrap, 0o700)
        with contextlib.suppress(OSError):
            os.replace(stale, os.path.join(scrap, f"{os.path.basename(stale)}.{int(time.time())}"))


def _tail(fd: int, off: int) -> bytes:
    """Whole lines appended to the file open as `fd` after byte `off` (a torn last line waits)."""
    data = b""
    while chunk := os.pread(fd, 1 << 16, off + len(data)):
        data += chunk
    return data[: data.rfind(b"\n") + 1]


def archive_path(cfg: Config, host: str) -> str:
    """`<outbox>/net-archive/<host>.jsonl`: every row that left the queue file, append-only.

    It holds the full text of every message, private fleets' too. No code reads it today; a reader
    that shows it MUST ask the privacy check first (`privacy.blank` / `row_hidden`).
    """
    return os.path.join(cfg.outbox_dir, "net-archive", os.path.basename(_file(cfg, host)))


def _file_away(cfg: Config, path: str, gone: list[bytes]) -> bool:
    """Append `gone` to the archive `path`; False = not on disk there, so it must not be dropped."""
    if not gone:
        return True
    try:
        privdirs.makedirs(os.path.dirname(path), 0o700)
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))  # born private, whatever the umask
        append_lines(path, b"".join(raw + b"\n" for raw in gone))
    except OSError as e:
        why = f"{path}: {e}; the live file keeps its rows"
        errlog.note(cfg, "net-outbox", "rows not archived", why, throttle_s=3600)
        return False
    return True


def _split(
    lines: list[tuple[bytes, dict[str, Any] | None]],
) -> tuple[list[dict[str, Any]], list[bytes]]:
    """(rows the queue file keeps, raw lines that go to the archive).

    Kept: pending messages and the failures of the last FAIL_KEEP. All else is archived as it was
    written, delivered messages with their text too: nothing is left out. The rows of ONE id stay
    or go together: a queue row left here without its close or fail row would read as pending, and
    be sent again.
    """
    live, dead = _states([r for _raw, r in lines if r is not None])
    now = time.time()
    keep = set(live) | {
        k for k, r in dead.items() if now - float(r.get("failed_ts") or 0) < FAIL_KEEP
    }
    kept: list[dict[str, Any]] = []
    gone: list[bytes] = []
    for raw, row in lines:
        if row is not None and str(row.get("id")) in keep:
            kept.append(row)
        else:
            gone.append(raw)
    return kept, gone


def _compact(cfg: Config, host: str) -> None:
    """Rewrite the file to the rows still needed (pending + recent failures), ATOMICALLY.

    What leaves it is in `archive_path` first, on disk: a kill between the two leaves a row in
    both files, never in neither, and an archive that cannot be written means no rewrite.

    Written to a temp file, fsynced, then renamed over the journal under the REAL write lock (a
    stuck lock holder only postpones compaction: nothing is lost by skipping it). Appends take no
    lock, so rows can land on the old file while this runs: the ones after our read are copied
    into the temp file before the rename, and the ones that squeeze in after it are copied from
    the old file (still open here) into the new one after it. A kill at any point leaves the old
    or the new file whole, and an unlocked reader never sees it empty.
    """
    path = _file(cfg, host)
    with _wlock(cfg, host) as got:
        if not got:
            return
        try:
            src = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            data = _tail(src, 0)
            kept, gone = _split(_lines(data))
            tmp = f"{path}.tmp{os.getpid()}"
            _scrap_stale_tmp(cfg, path, tmp)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                body = "".join(json.dumps(r) + "\n" for r in kept).encode("ascii")
                late = _tail(src, len(data))  # appended while we worked: they stay
                os.write(fd, body + late)
                os.fsync(fd)
            finally:
                os.close(fd)
            if not _file_away(cfg, archive_path(cfg, host), gone):
                os.unlink(tmp)  # our own copy: the journal still has every row
                return
            os.replace(tmp, path)
            after = _tail(src, len(data) + len(late))  # landed on the old file after the copy
            if after:
                fd = os.open(path, os.O_WRONLY | os.O_APPEND, 0o600)
                try:
                    os.write(fd, after)
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            os.close(src)


def is_permanent(rc: int, detail: str) -> bool:
    """True iff a remote answer can never succeed on replay (usage error / target unknown there)."""
    from .errors import EXIT_USAGE

    return rc == EXIT_USAGE or (
        rc == EXIT_FAILED
        and (_UNKNOWN_TARGET in detail or _NO_AGENT in detail or detail.startswith(SSH_REFUSED))
    )


def _acquire(lock: int, own: bool) -> bool:
    """Take the drain flock; False means a send (`own`) gave up waiting.

    A send never waits behind another drainer's (possibly 3 s dead-link) hop: its row is
    durable and the active pass or retrier delivers it in order. Every other trigger waits.
    """
    start = time.monotonic()
    deadline = start + OWN_GRACE
    while not _try_flock(lock):
        if own and time.monotonic() >= deadline:
            return False
        if not own and (
            _known_stopped(lock)
            or (time.monotonic() - start >= LOCK_WAIT and _holder_stopped(lock))
        ):
            return True  # a SIGSTOPped holder never releases it (M24h): go on without the lock
        time.sleep(0.02 if own or time.monotonic() - start < 1 else 0.25)
    _stamp_lock(lock)
    return True


def _stamp_lock(lock: int) -> None:
    """Record the lock holder (pid, start ticks) in the lock file, for a waiter to inspect."""
    pid, start = _me()
    with contextlib.suppress(OSError):
        os.ftruncate(lock, 0)
        os.pwrite(lock, f"{pid} {start}".encode("ascii"), 0)


# stamps ("pid start-ticks") of lock holders THIS process proved STOPPED. A stuck holder can last
# minutes: every later wait on it (each write step of a pass, each pass of the retrier) would pay
# the full WLOCK_WAIT / LOCK_WAIT again. A stamp names one process incarnation (pid + start
# ticks), and `_known_stopped` re-reads its state each time, so a holder that was continued (or a
# new holder) is waited for as usual.
_STOPPED: set[str] = set()


def _stamp_of(lock: int) -> str:
    try:
        return os.pread(lock, 64, 0).decode("ascii")
    except (OSError, UnicodeDecodeError):
        return ""


def _known_stopped(lock: int) -> bool:
    """True iff the holder stamped in `lock` was already proven stopped AND still is."""
    return _stamp_of(lock) in _STOPPED and _holder_stopped(lock)


def _holder_stopped(lock: int) -> bool:
    """True iff the process stamped in the lock file is alive but STOPPED (SIGSTOP)."""
    stamp = _stamp_of(lock)
    try:
        pid, start = stamp.split()
        with open(f"/proc/{int(pid)}/stat", "rb") as fh:  # the comm is raw bytes
            fields = fh.read().decode("utf-8", "surrogateescape").rpartition(")")[2].split()
    except (OSError, ValueError, IndexError):
        return False
    stopped = fields[0] == "T" and fields[19] == start
    if stopped:
        if len(_STOPPED) > 64:
            _STOPPED.clear()
        _STOPPED.add(stamp)
    return stopped


def _enter(
    cfg: Config,
    host: str,
    lock: int,
    hop: Callable[[dict[str, Any]], tuple[int, str] | None],
    own: str,
    notify: Callable[[dict[str, Any], str], None] | None,
) -> tuple[dict[str, int], bool] | None:
    """Take the drain lock; None = held, else the caller's `own` row was answered without it.

    A send that finds ANOTHER pass (the retrier) holding the lock used to wait OWN_GRACE (0.5 s)
    and then hop itself anyway: 119 of 500 M24c sends paid ~300 ms for nothing. When no earlier
    row to its target is queued there is nothing to stay behind, so it hops at once (the receiver
    dedupes by id, so a retrier that hops the same row types once). Behind an earlier row it
    still waits the grace for the pass to deliver that row first (ordering).
    """
    if own and not _try_flock(lock) and _direct_ready(cfg, host, own):
        return _direct(cfg, host, hop, own, notify)
    if not _acquire(lock, bool(own)):
        return _direct(cfg, host, hop, own, notify)
    return None


def _direct_ready(cfg: Config, host: str, own: str) -> bool:
    """True iff `own` is queued with no earlier row to its target (a direct hop breaks no order)."""
    rows = pending(cfg, host)
    mine = next((r for r in rows if r["id"] == own), None)
    return mine is not None and not any(r["name"] == mine["name"] and r["id"] != own for r in rows)


def _try_flock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def drain(
    cfg: Config,
    host: str,
    hop: Callable[[dict[str, Any]], tuple[int, str] | None],
    *,
    own: str = "",
    notify: Callable[[dict[str, Any], str], None] | None = None,
    batch: Callable[[list[dict[str, Any]]], dict[str, tuple[int, str] | None] | None] | None = None,
    batch_max: int = 32,
    batch_bytes: int = 256 * 1024,
) -> tuple[dict[str, int], bool]:
    """Deliver `host`'s pending rows IN ORDER through `hop`; return ({id: rc} closed, unreachable).

    `batch(rows)` (every pass, but never for the caller's `own` row, whose output the caller must
    see: a foreground send batches its own target's EARLIER rows and hops itself last) answers a
    whole run of rows in ONE hop: {id: (rc, detail)}, None for a row the far side skipped (its
    target was blocked by an earlier refusal), a missing id for a row not run (connection died:
    the host is unreachable there), rc `RAN_OUT` for the row that was running when the hop's time
    was up (the pass ends; the next one starts behind it). It returns None when the host cannot be
    batched; the pass then goes on one hop per row, for good.

    `hop(row)` returns (rc, detail) the remote answered, or None when the host is UNREACHABLE (the
    pass ends, rows stay pending). It may raise CctError: for the `own` row (the caller's fresh
    send) that closes it and the caller re-raises; for an earlier row it counts as a transient
    refusal.

    THE RULE THAT PROTECTS A PROMISED MESSAGE: a queued row was promised delivery (rc 9), so only
    two things may end it without delivering, and both TELL THE SENDER (`notify`) and stay
    visible in `cct outbox`: a PERMANENT refusal (usage error / target unknown there) and AGE
    (MAX_AGE undelivered). Any other non-delivery (a blipping real target answers rc 3 too) is
    transient: the row stays, with its last refusal noted, and later rows to the SAME target wait
    behind it (per-target order) while rows to other targets on the host flow. The caller's own
    fresh row is the exception: it gets its rc directly, as an ordinary send, and is closed.
    """
    privdirs.makedirs(_dir(cfg), 0o700)
    done: dict[str, int] = {}
    blocked: set[str] = set()
    unreachable = False
    lock = os.open(_file(cfg, host) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        early = _enter(cfg, host, lock, hop, own, notify)
        if early is not None:
            return early
        changed = _expire(cfg, host, own, notify)
        rows = _in_turn(_foreground_plan(pending(cfg, host), own))
        blocked |= _leased_targets(rows, own)
        use = batch
        i = 0
        while i < len(rows):
            row = rows[i]
            rid = str(row["id"])
            if row["name"] in blocked:
                i += 1
                continue
            if use is not None:
                # the caller's own row is the LAST of its plan and never rides a batch: its
                # output must reach the caller. Its earlier rows (the backlog) do.
                tail = rows[i : len(rows) - 1] if own else rows[i:]
                chunk, used = _batch_chunk(tail, blocked, batch_max, batch_bytes)
                if len(chunk) > 1:
                    got = use(chunk)
                    if got is None:
                        use = None  # this host cannot be batched: one hop per row from here on
                        continue
                    end = _settle_chunk(cfg, host, chunk, got, blocked, done, notify)
                    if end:
                        unreachable = end == "down"
                        break
                    i += used
                    continue
            i += 1
            res = _hop_row(cfg, host, row, hop, rid == own)
            if res is None:
                unreachable = True
                break
            rc = _settle(cfg, host, row, res, rid == own, notify)
            if rc is None:
                blocked.add(str(row["name"]))
                continue
            done[rid] = rc
        if changed or done:
            _compact(cfg, host)
    finally:
        os.close(lock)
    return done, unreachable


def _batch_chunk(
    rows: list[dict[str, Any]], blocked: set[str], max_rows: int, max_bytes: int
) -> tuple[list[dict[str, Any]], int]:
    """(the next run of rows one batched hop may carry, how many of `rows` it consumed).

    Oldest first, blocked targets' rows left out (but counted as consumed: they are passed over).
    """
    chunk: list[dict[str, Any]] = []
    size = 0
    used = 0
    for r in rows:
        if r["name"] not in blocked:
            size += len(str(r["msg"]))
            if chunk and (len(chunk) >= max_rows or size > max_bytes):
                break
            chunk.append(r)
        used += 1
    return chunk, used


def _settle_chunk(
    cfg: Config,
    host: str,
    chunk: list[dict[str, Any]],
    got: dict[str, tuple[int, str] | None],
    blocked: set[str],
    done: dict[str, int],
    notify: Callable[[dict[str, Any], str], None] | None,
) -> str:
    """Apply one batched answer row by row, in order; 'down' / 'late' = the pass ends here."""
    slow: list[str] = []  # rows that took time and stay queued
    for row in chunk:
        rid = str(row["id"])
        if row["name"] in blocked:
            continue
        if rid not in got:
            return "down"  # the hop died before this row ran
        res = got[rid]
        if res is not None and res[0] == RAN_OUT:
            _settle(cfg, host, row, (EXIT_FAILED, res[1]), False, notify)
            now = time.time()
            for late in [*slow, rid]:
                _append(cfg, host, {"op": "defer", "id": late, "ts": now})
            return "late" if len(got) > 1 else "down"  # not one answer: maybe the link stalled
        rc = None if res is None else _settle(cfg, host, row, res, False, notify)
        if rc is None:
            blocked.add(str(row["name"]))
            slow.append(rid)
        else:
            done[rid] = rc
    return ""


def _in_turn(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`rows` with the targets that used up an earlier pass last, the longest waiting first.

    A few busy targets (up to 150 s each on the far side) would else spend every pass's time and
    the rows behind them would never run. Whole targets move, so per-target order stands.
    """
    turn: dict[str, float] = {}
    for r in rows:
        turn[r["name"]] = max(turn.get(r["name"], 0.0), r.get("deferred", 0.0))
    return sorted(rows, key=lambda r: turn[r["name"]])


def _leased_targets(rows: list[dict[str, Any]], own: str) -> set[str]:
    """Targets a BACKGROUND pass must leave alone: a row of theirs is in its caller's hands."""
    now = time.time()
    if own:
        return set()
    return {str(r["name"]) for r in rows if r.get("lease_until", 0.0) > now and _holder_alive(r)}


def _holder_alive(row: dict[str, Any]) -> bool:
    """False iff the process that leased `row` is gone (same host: the journal is local).

    A caller kill -9'd mid-hop held its target for the whole LEASE_TTL (30 s); the pass takes the
    row over at once instead. The TTL stays the fallback (no recorded pid, a recycled pid).
    """
    pid = row.get("lease_pid")
    if row.get("lease_host") not in ("", None, socket.gethostname()):
        return True  # another host's pid means nothing here: its lease runs to the TTL
    return pid is None or outbox.writer_alive(pid, row.get("lease_start", ""))


def _foreground_plan(rows: list[dict[str, Any]], own: str) -> list[dict[str, Any]]:
    """The rows a pass delivers NOW: everything for a background pass, only what `own` needs else.

    A foreground send waited for the WHOLE backlog (every earlier row, one ssh hop each, its own
    message last): 18-50 queued rows were 12-28 s for one call (M24 #1). Order is PER TARGET, so
    the call needs only the earlier rows for ITS target, then itself; the rest stays queued for
    the retrier. Other targets' rows lose nothing: they were never ordered behind this one.
    """
    mine = next((r for r in rows if r["id"] == own), None)
    if mine is None:
        # our row is already gone (another pass delivered it while we waited for the lock): a
        # foreground call must NOT go on to hop the host's whole backlog (M24c: 140 s)
        return [] if own else rows
    plan = [r for r in rows if r["name"] == mine["name"]]
    return plan[: plan.index(mine) + 1]


def _hop_row(
    cfg: Config,
    host: str,
    row: dict[str, Any],
    hop: Callable[[dict[str, Any]], tuple[int, str] | None],
    is_own: bool,
) -> tuple[int, str] | None:
    """One hop for one row: (rc, detail), or None when unreachable.

    For the caller's OWN row anything that ends the call without a verdict (an error, Ctrl-C,
    SIGTERM) CLOSES the row first, then re-raises: the caller saw a failure, and a row left
    pending would be delivered later behind the caller's back, after they re-sent (O8). For an
    earlier row a cct error is just a transient refusal.
    """
    from .errors import CctError

    try:
        with _term_as_exit() if is_own else contextlib.nullcontext():
            return hop(row)
    except CctError as e:
        if is_own and getattr(e, "deadline", False):
            # W3: the remote may still type this row. Closing it as refused would invite a
            # retype; it stays queued and the id dedupes the replay on the receiving side.
            raise
        if is_own:
            _close(cfg, host, str(row["id"]), e.exit_code)
            _compact(cfg, host)
            raise
        if getattr(e, "deadline", False):
            # not our row: the remote may or may not type it. Keep it queued (the id dedupes the
            # replay on the receiver); an rc 5 answer would make `_settle` close it as delivered.
            return (EXIT_FAILED, str(e))
        return (e.exit_code, str(e))
    except BaseException:
        if is_own:
            _close(cfg, host, str(row["id"]), 130)
            _compact(cfg, host)
        raise


@contextlib.contextmanager
def _term_as_exit() -> Iterator[None]:
    """Turn SIGTERM into SystemExit for the duration, so a killed send can close its row."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _raise(_sig: int, _frm: object) -> None:
        raise SystemExit(143)

    old = signal.signal(signal.SIGTERM, _raise)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, old)


def _direct(
    cfg: Config,
    host: str,
    hop: Callable[[dict[str, Any]], tuple[int, str] | None],
    own: str,
    notify: Callable[[dict[str, Any], str], None] | None,
) -> tuple[dict[str, int], bool]:
    """The caller's own row while ANOTHER pass holds the host lock (O9).

    A send to a different target must not lose its real verdict because an unrelated pass is
    mid-hop: when no earlier row to the SAME target is queued it makes its own single hop (the
    receiver dedupes by id, so even a doubled hop types once). Otherwise ordering wins: the row
    stays queued and the active pass or retrier delivers it behind the earlier one.
    """
    rows = pending(cfg, host)
    mine = next((r for r in rows if r["id"] == own), None)
    if mine is None or any(r["name"] == mine["name"] and r["id"] != own for r in rows):
        return {}, False
    _lease(cfg, host, own)
    res = _hop_row(cfg, host, mine, hop, True)
    if res is None:
        _lease(cfg, host, own, 0)  # unreachable: the row is the retrier's again at once
        return {}, True
    rc = _settle(cfg, host, mine, res, True, notify)
    _compact(cfg, host)
    return {own: int(rc or 0)}, False


def _fail(
    cfg: Config,
    host: str,
    row: dict[str, Any],
    reason: str,
    notify: Callable[[dict[str, Any], str], None] | None,
) -> None:
    _append(cfg, host, {"op": "fail", "id": row["id"], "reason": reason, "ts": time.time()})
    errlog.note(
        cfg,
        "net-outbox",
        "queued cross-host message failed",
        f"to {host}:{row.get('name')}: {reason}",
        id=str(row.get("id") or ""),
    )
    if notify:
        notify(row, reason)


def _expire(
    cfg: Config,
    host: str,
    own: str,
    notify: Callable[[dict[str, Any], str], None] | None,
) -> bool:
    """FAIL (and tell the sender about) every row older than MAX_AGE; True if any."""
    old = [
        r for r in pending(cfg, host) if r["id"] != own and time.time() - float(r["ts"]) > MAX_AGE
    ]
    for r in old:
        why = r["last_detail"] or "host unreachable"
        _fail(cfg, host, r, f"undelivered for over {MAX_AGE // 3600} h ({why})", notify)
    return bool(old)


def _settle(
    cfg: Config,
    host: str,
    row: dict[str, Any],
    res: tuple[int, str],
    is_own: bool,
    notify: Callable[[dict[str, Any], str], None] | None,
) -> int | None:
    """Apply the remote's answer to a row.

    Returns its rc if the row is now closed or failed, None if it stays queued (a transient
    refusal, noted).
    """
    rc, detail = res
    if rc in _DELIVERED or is_own:  # 0/5/8: the payload was Entered (8 = held by the gate)
        _close(cfg, host, str(row["id"]), rc)
    elif is_permanent(rc, detail):
        _fail(
            cfg, host, row, f"refused for good by {host} (rc {rc}): {detail.strip()[:200]}", notify
        )
    else:
        if (row["last_rc"], row["last_detail"]) != (rc, detail[:200]):
            _append(cfg, host, {"op": "note", "id": row["id"], "rc": rc, "detail": detail[:200]})
        return None
    return rc


# ── receiver side: exactly-once at the pane ─────────────────────────────────────────────────────
def _seen_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "send-seen.jsonl")


def _seen_rows(cfg: Config) -> list[dict[str, Any]]:
    return _read_path(_seen_path(cfg))


def seen_archive_path(cfg: Config) -> str:
    """Every id that left the seen file, append-only; `seen_rc` searches it too."""
    return os.path.join(cfg.cct_dir, "send-seen-archive.jsonl")


def _archived_rc(cfg: Config, sid: str) -> int | None:
    """`seen_rc` for an id that left the live file (a byte search: the archive only grows).

    An archive that cannot be read answers None with an errors row. A sender gives a message up
    at MAX_AGE, long before SEEN_TTL, so only a wrong clock can need an id from here at all.
    """
    import mmap

    needle = f'"{sid}"'.encode("ascii")
    try:
        with open(seen_archive_path(cfg), "rb") as fh:
            if not os.fstat(fh.fileno()).st_size:
                return None  # just created, nothing written yet (mmap refuses an empty file)
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                at = mm.find(needle)
                while at >= 0:
                    end = mm.find(b"\n", at)
                    end = len(mm) if end < 0 else end
                    for r in _parse(mm[mm.rfind(b"\n", 0, at) + 1 : end]):
                        if r.get("id") == sid and isinstance(r.get("rc"), int):
                            return int(r["rc"])
                    at = mm.find(needle, end)
    except FileNotFoundError:
        pass
    except OSError as e:
        errlog.note(cfg, "net-outbox", "seen archive unreadable", str(e), throttle_s=3600)
    return None


def _open_seen(cfg: Config, mode: int, *, create: bool) -> int | None:
    """An fd on the CURRENT seen file, holding flock `mode`, or None when it does not exist.

    Compaction replaces the file (tmp + rename), so a lock on the old inode would guard nothing:
    after locking, the path must still name the inode we hold, else open again (the same dance
    `claim` does for its marker).
    """
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND if create else os.O_RDONLY
    while True:
        try:
            fd = os.open(_seen_path(cfg), flags, 0o600)
        except OSError:
            return None
        fcntl.flock(fd, mode)
        try:
            if os.stat(_seen_path(cfg)).st_ino == os.fstat(fd).st_ino:
                return fd
        except OSError:
            pass
        os.close(fd)


def seen_rc(cfg: Config, sid: str) -> int | None:
    """The rc recorded for message id `sid`, or None if this host never delivered it."""
    # a SHARED flock, so a reader never catches a writer mid-append or mid-compaction
    # (M24b D9 id 188: an unlocked reader missed a recorded id and let a duplicate be typed)
    fd = _open_seen(cfg, fcntl.LOCK_SH, create=False)
    if fd is None:
        return _archived_rc(cfg, sid)
    try:
        rows = _seen_rows(cfg)
    finally:
        os.close(fd)
    for r in rows:
        if r.get("id") == sid and isinstance(r.get("rc"), int):
            return int(r["rc"])
    # AFTER the live file: an id is in the archive before it leaves that one, so never in neither
    return _archived_rc(cfg, sid)


def _lock_bounded(fd: int, sid: str) -> None:
    """flock(LOCK_EX) on `fd`, giving up after CLAIM_WAIT with a retryable, named refusal."""
    from .errors import CctError

    deadline = time.monotonic() + CLAIM_WAIT
    while not _try_flock(fd):
        if time.monotonic() >= deadline:
            os.close(fd)
            raise CctError(
                f"cct send: message {sid[:8]} is still being delivered by another run here "
                f"(waited {CLAIM_WAIT:.0f}s); nothing typed, retry",
                EXIT_FAILED,
            )
        time.sleep(0.05)


class _Stamp:
    """The running claim's "typing started" flag (and its on-disk marker, for a SIGKILL)."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.typing = False


_ACTIVE: contextvars.ContextVar[_Stamp | None] = contextvars.ContextVar("cct_claim", default=None)


def typing_started() -> None:
    """Stamp the running claim: the payload's FIRST keystroke is about to go out (no-op else).

    Called right before every path that types or writes the message (tmux paste, pty pen, engine
    socket). The stamp is also written to the claim marker, so a run killed after it reads as
    `died` (delivered, unconfirmed) and one killed before it leaves an empty marker (retryable).
    """
    st = _ACTIVE.get()
    if st is not None and not st.typing:
        st.typing = True
        os.write(st.fd, b"1")
        os.fsync(st.fd)


@contextlib.contextmanager
def claim(cfg: Config, sid: str) -> Iterator[tuple[str, int]]:
    """Serialise the replays of ONE message id on the receiver (O4): yields (state, rc).

    `new`  — this run owns the id: type, then `mark_seen`. A claim marker is on disk meanwhile.
    `seen` — already Entered here (rc recorded): answer it, type nothing.
    `died` — an earlier run claimed the id and never finished (killed after it may have typed,
             before `mark_seen`): answered rc 5 (delivered, unconfirmed) and NOT typed again.
    Two replays of the same id 5-60 s apart used to both pass the check and both type.
    """
    d = os.path.join(cfg.cct_dir, "send-claim")
    privdirs.makedirs(d, 0o700)
    path = os.path.join(d, sid)
    while True:  # the winner unlinks its file when done: a waiter that locked the old inode retries
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        _lock_bounded(fd, sid)
        try:
            same = os.stat(path).st_ino == os.fstat(fd).st_ino
        except OSError:
            same = False
        if same:
            break
        os.close(fd)
    stamp = _Stamp(fd)
    try:
        prior = seen_rc(cfg, sid)
        if prior is not None:
            yield ("seen", prior)
        elif os.fstat(fd).st_size:
            mark_seen(cfg, sid, 5)
            yield ("died", 5)
        else:
            # the marker stays EMPTY until `typing_started()`: a run that dies before the first
            # keystroke leaves nothing behind, so its replay is an ordinary retry (no silent loss)
            before = _ACTIVE.get()
            _ACTIVE.set(stamp)
            try:
                yield ("new", 0)
            finally:
                # not `reset(token)`: a claim finalised from another context (a generator closed
                # by GC, or from a thread) makes reset raise ValueError
                _ACTIVE.set(before)
        with contextlib.suppress(OSError):
            os.unlink(path)
    except Exception as e:
        # EXACT, no dup and no silent loss: a CctError carries its own verdict (rc 0/5/8 = Entered,
        # recorded; a refusal 2/3/4/6 = nothing typed, retryable). Any OTHER crash (a closed pipe
        # while printing the verdict: the sender was killed, M24b D2 ids 120/950) is delivered
        # (rc 5) iff `typing_started()` stamped it, i.e. the first keystroke was about to go out.
        from .errors import CctError

        rc = e.exit_code if isinstance(e, CctError) else 5 if stamp.typing else -1
        if rc in _DELIVERED:
            mark_seen(cfg, sid, rc)
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    finally:
        os.close(fd)


def mark_seen(cfg: Config, sid: str, rc: int) -> None:
    """Record `sid` as delivered (only rc 0/5/8: the payload was Entered).

    ONE appended, fsynced row under the lock (S5): the file was re-parsed and truncated+rewritten
    whole on every relayed send, and a crash between the truncate and the write erased the dedupe
    memory, so in-flight replays then typed twice. Old ids move to `seen_archive_path` only when
    the file passes SEEN_COMPACT_BYTES, by writing a new file beside it and renaming it over
    (never in place). When they cannot be archived they stay, and the row is appended as usual.
    """
    if rc not in _DELIVERED:
        return
    privdirs.makedirs(cfg.cct_dir)
    now = time.time()
    row = json.dumps({"id": sid, "rc": rc, "ts": now}) + "\n"
    fd = _open_seen(cfg, fcntl.LOCK_EX, create=True)
    if fd is None:  # pragma: no cover  # defensive-unreachable: the dir was just made and O_CREAT
        return
    try:
        keep: list[bytes] = []
        gone: list[bytes] = []
        big = os.fstat(fd).st_size >= SEEN_COMPACT_BYTES
        for raw, r in _lines(os.pread(fd, os.fstat(fd).st_size, 0)) if big else ():
            old = r is None or now - float(r.get("ts") or 0) >= SEEN_TTL
            (gone if old else keep).append(raw)
        if not big or not _file_away(cfg, seen_archive_path(cfg), gone):
            os.write(fd, row.encode("ascii"))  # O_APPEND: lands at the end whatever the offset
            os.fsync(fd)
            return
        tmp = _seen_path(cfg) + f".{os.getpid()}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(b"".join(raw + b"\n" for raw in keep) + row.encode("ascii"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, _seen_path(cfg))
    finally:
        os.close(fd)
