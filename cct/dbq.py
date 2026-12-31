"""cct dbq — the DB WRITE QUEUE (#122, DESIGN-DB §5): a journaled hop from a verb to the primary.

The outbox (#99) proved the shape: a verb that writes to something it does not own journals the
request on disk BEFORE acting, so a sender that dies mid-hop leaves a row somebody can finish,
and a request that was answered leaves no row at all. Here the "something" is the primary
SQLite on another host, and the request is an OP (cct/db.py) carrying its own `op_id`, which
is what makes every replay safe: the primary answers `found` for an op it already recorded,
and re-executes nothing.

STORE: one append-only JSONL per DB STORE, `<db_queue_dir>/<store>.jsonl`, EVENT rows keyed by
op_id; the LAST op for an id is its state:

    open   written (fsync'd) before any ssh argv exists: the full op line, the writer's pid +
           /proc start ticks, and the MODE (`through`: the caller waits for the primary's answer;
           `queue`: the caller returns at once and a detached drainer ships it)
    sent   written before the hop — from here on the primary MAY hold the op
    close  the primary answered (`applied` | `noop` | `found` | `refused`), or a through-mode
           caller gave up (`closed-unreachable`: it got rc 3 and owns the retry)

Only the primary's own words close a row `refused`, and only a hop that never started closes it
`closed-unreachable`. Any other failed hop (a crash, a dropped link) proves nothing: the writer
asks again with the same op ids, and without an answer the rows stay `sent` for the drainer.

An `--atomic` write journals its BATCH id and size on every row. The drainer re-sends such a batch
whole, alone and atomically, or not at all: fewer rows than its size mean it was never wholly
journaled (so never sent) or was already answered.

A row is IN FLIGHT iff its last op is not `close`. PENDING = in flight AND nobody alive will
finish it: every `queue`-mode row (its writer exited on purpose), and a `through`-mode row whose
writer is dead. A through-mode row with a live writer is that writer's own hop and is left alone.

DRAIN points: the detached `cct _dbq-drain` the queue-mode writer spawns, the monitor sweep,
`cct db drain [<store>]`, and any through-write (it drains the store's pending rows BEFORE its
own op, so order within a store is file order). One drainer per host at a time (`.drain.lock`,
non-blocking: a second drainer exits 0 at once). A row that moves a fleet, sets an org's folder or
writes a guarded setting ships only by `cct db drain --guarded` (`_hold_guarded`): anyone can write
these files. Batches of 256 ops per hop; `sent` is written
for the whole batch before the hop and `close` per op after it. A refused replayed op is a
TOMBSTONE in `refused.jsonl` plus a bus row (kind `db`, status `refused`) addressed to the
writer: the writer is gone, so the record is the only way it ever hears.

A drain that fails does not stop the write behind it, so a row can be replayed after a newer write
has landed. A replayed op is therefore shipped with `replay: true`, and the primary refuses a
replayed spawn that is older than the agent's last one (dbmappings, "superseded").
"""

from __future__ import annotations

import contextlib
import fcntl
import getpass
import itertools
import json
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import db, privdirs
from . import schema as schema_mod
from .errors import EXIT_FAILED, EXIT_QUEUED, CctError, failed, usage
from .procutil import proc_start as _proc_start
from .procutil import same_inode as _same_inode

if TYPE_CHECKING:
    from typing import IO

    from .config import Config

__all__ = [
    "BATCH",
    "CLOSED_UNREACHABLE",
    "MODE_QUEUE",
    "MODE_THROUGH",
    "drain",
    "inflight",
    "path",
    "pending",
    "pending_count",
    "prune_refused",
    "refused_archive_dir",
    "refused_rows",
    "write_queued",
    "write_through",
    "writer_label",
]

OP_OPEN = "open"
OP_SENT = "sent"
OP_CLOSE = "close"
OP_ORPHAN = "orphan"  # W3: a lost-answer row whose writer is alive but gone in a moment
MODE_THROUGH = "through"
MODE_QUEUE = "queue"
CLOSED_UNREACHABLE = "closed-unreachable"
BATCH = 256  # ops per hop
KIND_DB = "db"  # the bus kind of every queue verdict row
TOLD_ARGS_MAX = 2000  # chars of a refused op's args in the bus row; the tombstone keeps them all
REFUSED_TTL_S = 86400.0  # `status --prune-refused` archives tombstones older than this


def path(cfg: Config, store: str) -> str:
    """The journal file for `store` (never created as a side effect of asking)."""
    return os.path.join(cfg.db_queue_dir, f"{store}.jsonl")


def refused_path(cfg: Config) -> str:
    """The tombstones of replayed ops the primary refused."""
    return os.path.join(cfg.db_queue_dir, "refused.jsonl")


def _lock_path(cfg: Config) -> str:
    return os.path.join(cfg.db_queue_dir, ".drain.lock")


def writer_label(cfg: Config) -> str:
    """`<ident>@<host>`: who asked for the write, for the `ops` table and the refusal bus row."""
    from .lifecycle import self_origin

    try:
        who = self_origin(cfg) or getpass.getuser()
    except (OSError, KeyError):  # pragma: no cover  # defensive-unreachable: no passwd entry
        who = "unknown"
    return f"{who}@{cfg.host_label}"


def _append(cfg: Config, store: str, rec: dict[str, Any], *, sync: bool) -> None:
    """Append one row under the file's flock, re-opening if a compaction replaced the inode."""
    privdirs.makedirs(cfg.db_queue_dir)
    p = path(cfg, store)
    line = json.dumps(schema_mod.stamp(rec, "dbq")) + "\n"
    while True:
        with open(p, "a", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            if not _same_inode(fh.fileno(), p):
                continue
            fh.write(line)
            fh.flush()
            if sync:
                os.fsync(fh.fileno())
            return


def _open(cfg: Config, op: dict[str, Any], mode: str, batch: dict[str, Any] | None = None) -> None:
    """Journal an op BEFORE anything leaves this host; fsync'd: its loss recreates the defect.

    `batch` (`{"batch": id, "batch_n": size}`) ties the rows of one atomic write together.
    """
    _append(
        cfg,
        op["store"],
        {
            "op": OP_OPEN,
            "id": op["op_id"],
            "t": time.time(),
            "mode": mode,
            "pid": os.getpid(),
            "pid_start": _proc_start(os.getpid()),
            "line": op,
            **(batch or {}),
        },
        sync=True,
    )


def _sent(cfg: Config, store: str, op_ids: list[str]) -> None:
    for op_id in op_ids:
        _append(cfg, store, {"op": OP_SENT, "id": op_id, "t": time.time()}, sync=False)


def _orphan(cfg: Config, ops: list[dict[str, Any]]) -> None:
    """Hand lost-answer rows to the drainer while their writer is still alive, and wake it."""
    from .lifecycle import _spawn_detached, helper_argv

    for op in ops:
        _append(cfg, op["store"], {"op": OP_ORPHAN, "id": op["op_id"], "t": time.time()}, sync=True)
    _spawn_detached([*helper_argv(), "_dbq-drain", "--cct-dir", cfg.cct_dir], cfg.child_env())


def _close(cfg: Config, store: str, op_id: str, outcome: str, seq: int | None = None) -> None:
    row: dict[str, Any] = {"op": OP_CLOSE, "id": op_id, "t": time.time(), "outcome": outcome}
    if seq is not None:
        row["seq"] = seq
    _append(cfg, store, row, sync=False)


def _rows(cfg: Config, store: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        with open(path(cfg, store), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue  # a torn line is skipped, never fatal
                if isinstance(rec, dict):
                    schema_mod.check(rec, "dbq")  # FORWARD-REFUSE a newer journal (VER-02)
                    out.append(rec)
    except OSError:
        return []
    return out


def inflight(cfg: Config, store: str) -> list[dict[str, Any]]:
    """The in-flight ops of `store`, in OPEN order, each with its current `state`."""
    rows: dict[str, dict[str, Any]] = {}
    for rec in _rows(cfg, store):
        op, op_id = rec.get("op"), str(rec.get("id") or "")
        if op == OP_OPEN and op_id and isinstance(rec.get("line"), dict):
            rows[op_id] = dict(rec, state=OP_OPEN)
        elif op == OP_SENT and op_id in rows:
            rows[op_id]["state"] = OP_SENT
            rows[op_id]["sent_t"] = rec.get("t")
        elif op == OP_ORPHAN and op_id in rows:
            rows[op_id]["orphan"] = True
        elif op == OP_CLOSE and op_id in rows:
            del rows[op_id]
    return list(rows.values())


def pending(
    cfg: Config, store: str, *, exclude: frozenset[str] = frozenset()
) -> list[dict[str, Any]]:
    """In-flight rows nobody alive will finish: queue-mode rows + through-mode rows of the dead."""
    from .outbox import writer_alive  # lazy: outbox pulls transcripts/engines (import cost)

    return [
        r
        for r in inflight(cfg, store)
        if r["id"] not in exclude
        and (
            r.get("mode") == MODE_QUEUE
            or r.get("orphan")
            or not writer_alive(r.get("pid"), str(r.get("pid_start") or ""))
        )
    ]


def stores(cfg: Config) -> list[str]:
    """The stores with a journal file on disk, sorted."""
    try:
        return sorted(
            f[: -len(".jsonl")]
            for f in os.listdir(cfg.db_queue_dir)
            if f.endswith(".jsonl") and f != "refused.jsonl"
        )
    except OSError:
        return []


def pending_count(cfg: Config) -> int:
    """How many ops are waiting for a drainer, across every store."""
    return sum(len(pending(cfg, s)) for s in stores(cfg))


def _compact(cfg: Config, store: str) -> None:
    """Rewrite the file to its in-flight rows; unlink it when nothing is in flight.

    Under the file's flock with the inode check appenders rely on: the rewrite REPLACES the
    inode, so a concurrent `_append` waiting on the lock re-opens the new file and its row is
    never lost into the old one.
    """
    p = path(cfg, store)
    try:
        fh = open(p, "a", encoding="utf-8")  # noqa: SIM115 -- held across the rewrite
    except OSError:
        return
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        if not _same_inode(fh.fileno(), p):
            return  # someone else compacted meanwhile; their result stands
        live = {r["id"] for r in inflight(cfg, store)}
        if not live:
            with contextlib.suppress(OSError):
                os.unlink(p)
            return
        keep = [r for r in _rows(cfg, store) if str(r.get("id") or "") in live]
        tmp = f"{p}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as out:
            out.writelines(json.dumps(r) + "\n" for r in keep)
            out.flush()
            os.fsync(out.fileno())  # data on disk BEFORE the rename: a power loss must not leave an
            # empty journal where the in-flight rows it protects used to be
        os.replace(tmp, p)
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


# ── tombstones ──────────────────────────────────────────────────────────────────────────
def refused_rows(cfg: Config) -> list[dict[str, Any]]:
    """The tombstones in refused.jsonl (torn lines skipped)."""
    out: list[dict[str, Any]] = []
    try:
        with open(refused_path(cfg), encoding="utf-8") as fh:
            for line in fh:
                with contextlib.suppress(ValueError):
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        out.append(rec)
    except OSError:
        return []
    return out


def _tombstone(cfg: Config, op: dict[str, Any], result: dict[str, Any], out: Any) -> None:
    """A replayed op the primary refused: the writer is gone, so the record must speak for it.

    Once per op id: a second call for the same id writes nothing and sends no bus row.
    """
    from . import dbalerts
    from .bus import log_message

    detail = str(result.get("detail") or "")
    rec = {
        "t": time.time(),
        "id": op["op_id"],
        "store": op["store"],
        "op": op["op"],
        "args": op["args"],
        "writer": op.get("writer", ""),
        "seq": result.get("seq"),
        "detail": detail,
    }
    writer = str(op.get("writer") or "").split("@")[0]
    if not writer or writer.lower() == "human":
        writer = dbalerts.target(cfg)
    args = json.dumps(op["args"], sort_keys=True)
    if len(args) > TOLD_ARGS_MAX:
        kept = f"{refused_path(cfg)}, after a prune in {refused_archive_dir(cfg)}"
        args = f"{args[:TOLD_ARGS_MAX]}... (all of it: {kept})"
    text = f"{op['store']}.{op['op']} {args} refused: {detail}"
    privdirs.makedirs(cfg.db_queue_dir)
    with _open_refused(cfg, "ab") as fh:
        if any(r.get("id") == rec["id"] for r in refused_rows(cfg)):
            return  # told already (a crash after the write re-sent the op): once per op id
        if writer:  # the bus row first and the marker last: a crash between them tells twice
            log_message(cfg, "cct", writer, "", "normal", KIND_DB, text, status="refused")
        # at-least-once beats never; the marker makes it once. The close flushes, then unlocks: a
        # prune never sees the file without this line and replaces it.
        fh.write(json.dumps(rec).encode("utf-8") + b"\n")
    print(f"cct db: queued op REFUSED by the primary for {writer}: {text}", file=out)


def _open_refused(cfg: Config, mode: str) -> IO[bytes]:
    """refused.jsonl, open and flocked, and still the file at its path (the `_append` discipline).

    A prune REPLACES the file: whoever waited on the old one would write to, or rewrite from, a
    file without a name.
    """
    while True:
        fh = open(refused_path(cfg), mode)  # noqa: SIM115 -- the caller holds it
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        if _same_inode(fh.fileno(), refused_path(cfg)):
            return fh
        fh.close()


def refused_archive_dir(cfg: Config) -> str:
    """Where pruned tombstones go, one file per prune. Readers of live tombstones never look."""
    return os.path.join(cfg.db_queue_dir, "refused-archive")


def _set_aside(cfg: Config, raw: bytes) -> None:
    """Keep these lines in a NEW archive file named by the UTC time, on disk before we return."""
    d = refused_archive_dir(cfg)
    privdirs.makedirs(d, 0o700)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    n = 0
    while True:
        n += 1
        name = f"refused.{stamp}.jsonl" if n == 1 else f"refused.{stamp}-{n}.jsonl"
        with contextlib.suppress(FileExistsError), open(os.path.join(d, name), "xb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
            return


def _tombstone_of(raw: bytes) -> dict[str, Any] | None:
    try:
        rec = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def prune_refused(cfg: Config, *, max_age: float = REFUSED_TTL_S) -> int:
    """Move tombstones older than `max_age` seconds to the archive; return how many went.

    They are DB history: never deleted. Under the file's flock, and archived before the live file
    shrinks, so a crash in between leaves them in both places, never in none. Unreadable lines
    move along, byte for byte.
    """
    try:
        fh = _open_refused(cfg, "rb")
    except FileNotFoundError:
        return 0
    with fh:
        cutoff = time.time() - max_age
        keep: list[bytes] = []
        aside: list[bytes] = []
        moved = 0
        for raw in fh:
            r = _tombstone_of(raw)
            live = r is not None and float(r.get("t") or 0.0) >= cutoff
            (keep if live else aside).append(raw)
            moved += r is not None and not live
        if not moved:
            return 0
        _set_aside(cfg, b"".join(aside))
        p = refused_path(cfg)
        if not keep:
            os.unlink(p)
            return moved
        tmp = f"{p}.{os.getpid()}.tmp"
        with open(tmp, "wb") as out:
            out.writelines(keep)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, p)
        return moved


# ── the hop ─────────────────────────────────────────────────────────────────────────────
# How the last stderr line of `cct db apply` starts when it refused BEFORE its COMMIT. A traceback
# ends in `SomeError: ...` and a killed process in anything: neither says what was applied.
_SAID_NO = ("cct db apply", "cct db: ", "cct: this ")
# What ssh says when no command ran on the other side.
_NEVER_RAN = (
    "ssh: connect to host ",
    "ssh: Could not resolve hostname ",
    "Permission denied (",
    "Host key verification failed",
)


def _hop_refused(host: str, r: Any) -> CctError:
    """The error a non-zero `cct db apply` hop maps to: a refusal, unreachable, or UNCONFIRMED."""
    err = r.stderr.decode("utf-8", "replace").strip()
    tail = err.splitlines()[-1] if err else ""
    said_no = r.returncode in (1, EXIT_FAILED) and tail.startswith(_SAID_NO)
    if r.returncode == 1 and said_no:
        return usage(tail)  # the primary's own usage refusal (an --atomic batch, bad input)
    if r.returncode == EXIT_FAILED and "contract" in tail:
        return failed(tail)  # the primary's hard stop (VER-05), verbatim
    never_ran = r.returncode in (126, 127) or (
        r.returncode == 255 and any(s in tail for s in _NEVER_RAN)
    )
    if not (said_no or never_ran):
        lost = failed(
            f"cct db: the hop to the primary '{host}' ended with rc {r.returncode}"
            f"{': ' + tail if tail else ''} — UNCONFIRMED: it may have committed before that"
        )
        lost.lost_answer = True  # type: ignore[attr-defined]  # read by _close_failed_hop
        lost.ask_again = True  # type: ignore[attr-defined]  # the hop is over: ask now, not later
        return lost
    return failed(
        f"cct db: the primary '{host}' is unreachable or refused the hop (rc {r.returncode}"
        f"{': ' + tail if tail else ''}) — nothing was applied; the op is journaled and "
        f"`cct db drain` retries it, or `--queue` next time to not wait"
    )


def _hop_results(host: str, stdout: bytes, n: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse the apply answer: exactly `n` result lines plus one trailer, or the hop is unproven."""
    results: list[dict[str, Any]] = []
    trailer: dict[str, Any] | None = None
    for line in stdout.decode("utf-8", "replace").splitlines():
        try:
            rec = json.loads(line) if line.strip() else None
        except ValueError:
            rec = None
        if not isinstance(rec, dict):
            continue
        if rec.get("trailer") == 1:
            trailer = rec
        else:
            results.append(rec)
    if trailer is None or len(results) != n:
        err = failed(
            f"cct db: the primary '{host}' answered {len(results)} of {n} ops with "
            f"{'no' if trailer is None else 'a'} trailer — treating the hop as UNCONFIRMED; the "
            f"ops are journaled and a drain re-sends them (the primary answers `found` for any "
            f"it already holds)"
        )
        err.lost_answer = True  # type: ignore[attr-defined]  # read by _close_failed_hop
        raise err
    return results, trailer


def _ship(
    cfg: Config, ops: list[dict[str, Any]], *, atomic: bool, out: Any, judge: bool = True
) -> list[dict[str, Any]]:
    """Apply `ops` on the primary (in-process here, else `ssh <primary> cct db apply --stdin`).

    Returns one result per op. Registry/telemetry hops ask for an inline snapshot to refresh
    the local replica. Bus-only batches already have their hot copy and do not ask the primary to
    build a full snapshot on every send; the normal pull points refresh cross-host history.
    Raises rc 3 when the primary is unreachable or
    silent past CCT_DB_DEADLINE, rc 1 for an `--atomic` refusal, rc 3 for a contract hard stop.
    """
    from . import remote

    vocab = db.vocabulary(cfg)
    for op in ops:
        db.validate_op(op, vocab)
    if db.is_primary(cfg):
        return db.apply(cfg, ops, atomic=atomic, snapshot=False, judge=judge)[:-1]
    host = db.require_primary_configured(cfg)
    want_snapshot = {op["store"] for op in ops} not in ({"bus"}, {"mappings"})
    argv = ["db", "apply", "--stdin"] + (["--atomic"] if atomic else [])
    if want_snapshot:
        argv.append("--snapshot")
    payload = "".join(json.dumps(op) + "\n" for op in ops).encode("utf-8")
    r = remote.run_io(cfg, host, argv, input=payload, deadline=cfg.db_deadline)
    if r.returncode != 0:
        raise _hop_refused(host, r)
    results, trailer = _hop_results(host, r.stdout, len(ops))
    if any(op["store"] == "mappings" for op in ops):
        from . import dbmappingmirror

        dbmappingmirror.accept(cfg, ops, results, out=out)
    if want_snapshot:
        with contextlib.suppress(CctError):
            db.install_inline(cfg, trailer, out=out)  # read-your-writes: the trailer's snapshot
    return results


def _settle(
    cfg: Config, ops: list[dict[str, Any]], results: list[dict[str, Any]], *, replay: bool, out: Any
) -> None:
    """Close every row with the primary's verdict; tombstone a refused REPLAYED op."""
    by_id = {op["op_id"]: op for op in ops}
    for res in results:
        op = by_id.get(str(res.get("op_id")))
        if op is None:
            continue
        outcome = str(res.get("outcome") or "")
        seq = res.get("seq") if isinstance(res.get("seq"), int) else None
        # A replay whose first answer was lost comes back `found`: the primary's record of it is
        # `first_outcome`, and a refusal there still needs its tombstone (the writer is gone).
        refused = outcome == db.REFUSED or (
            outcome == db.FOUND and res.get("first_outcome") == db.REFUSED
        )
        if replay and refused:
            # BEFORE the close: a crash between the two leaves the row `sent`, the next drain
            # re-sends it, and the (idempotent) tombstone tells the writer exactly once.
            _tombstone(cfg, op, res, out)
        _close(cfg, op["store"], op["op_id"], outcome, seq)
    for store in {op["store"] for op in ops}:
        _compact(cfg, store)


def _close_failed_hop(cfg: Config, ops: list[dict[str, Any]], e: CctError) -> None:
    """Settle the journal rows after a through-write's hop failed; raises rc 9 for a lost answer."""
    if getattr(e, "lost_answer", False):
        # W3 / D2: the answer was LOST (deadline, dropped hop, short answer): the primary may
        # have committed. The rows stay `sent`, so a drain replays the SAME op ids and the
        # primary answers `found`; a retry that minted new ids would double the write. The
        # writer is alive but is about to exit: mark the rows an orphan so `pending` hands them to
        # a drainer now, and wake one.
        _orphan(cfg, ops)
        flag = " --guarded" if any(_guarded(op) for op in ops) else ""  # nothing else ships those
        raise CctError(
            f"cct db: the primary's answer was lost — the write is QUEUED (journaled as sent) "
            f"and will not apply twice; `cct db drain{flag}` settles it. Do NOT repeat it. ({e})",
            EXIT_QUEUED,
        ) from e
    if e.exit_code == 1:  # the primary refused the batch as a whole: nothing applied
        for op in ops:
            _close(cfg, op["store"], op["op_id"], db.REFUSED)
    else:
        for op in ops:
            _close(cfg, op["store"], op["op_id"], CLOSED_UNREACHABLE)
    for store in {op["store"] for op in ops}:
        _compact(cfg, store)


def _ship_or_ask(
    cfg: Config, ops: list[dict[str, Any]], *, atomic: bool, out: Any
) -> list[dict[str, Any]]:
    """`_ship`; when the hop ended without saying what happened, ask once with the same op ids.

    The primary answers `found` for what it holds and applies the rest. A second failure does not
    settle the first one, so the first error is the one raised. The exception is the refusal of an
    atomic batch: a primary that had committed it would have found it.
    """
    try:
        return _ship(cfg, ops, atomic=atomic, out=out)
    except CctError as e:
        mappings = all(op["store"] == "mappings" for op in ops)
        if e.exit_code == 1 or not (mappings or getattr(e, "ask_again", False)):
            raise
        first = e
    try:
        # A transport error can follow COMMIT. Ask for the same receipt once.
        return _ship(cfg, ops, atomic=atomic, out=out)
    except CctError as e:
        if getattr(first, "lost_answer", False) and not str(e).startswith(db.ATOMIC_REFUSED):
            raise first from e
        raise


def write_through(
    cfg: Config,
    ops: list[dict[str, Any]],
    *,
    atomic: bool = False,
    out: Any | None = None,
) -> list[dict[str, Any]]:
    """THROUGH mode: journal, drain the store's pending rows, hop, close; return the results.

    rc semantics are the caller's to map (DESIGN-DB §8): `applied|noop|found` -> 0, any
    `refused` -> 1 (the detail names the fix), an unreachable primary -> rc 3 raised here
    AFTER the rows are closed `closed-unreachable` (the caller got its rc and owns the retry).
    W3/D2: a LOST answer (the primary may have committed) leaves the rows `sent` and raises rc 9,
    "queued": the drain replays the same op ids, so nothing applies twice.
    An `atomic` write is one store's: the journal is per store, and a batch is replayed whole.
    """
    import uuid  # lazy: `import cct.cli` stays without it (test_import_cost)

    out = sys.stderr if out is None else out
    if not ops:
        return []
    batch = {"batch": uuid.uuid4().hex, "batch_n": len(ops)} if atomic else None
    if batch and len({op["store"] for op in ops}) > 1:
        raise usage("cct db: an atomic batch must stay within one store")
    for op in ops:
        _open(cfg, op, MODE_THROUGH, batch)
    own = frozenset(op["op_id"] for op in ops)
    for store in sorted({op["store"] for op in ops}):
        with contextlib.suppress(CctError):
            # pending rows first: order within a store
            drain(cfg, store, out=out, exclude=own, wait=cfg.db_deadline or 10.0)
    for store in {op["store"] for op in ops}:
        _sent(cfg, store, [op["op_id"] for op in ops if op["store"] == store])
    try:
        results = _ship_or_ask(cfg, ops, atomic=atomic, out=out)
    except CctError as e:
        _close_failed_hop(cfg, ops, e)
        raise
    _settle(cfg, ops, results, replay=False, out=out)
    return results


def write_queued(cfg: Config, ops: list[dict[str, Any]], *, wake: bool = True) -> None:
    """QUEUE mode: journal and return; a detached `cct _dbq-drain` ships the rows."""
    from .lifecycle import _spawn_detached, helper_argv

    for op in ops:
        _open(cfg, op, MODE_QUEUE)
    if wake:
        _spawn_detached([*helper_argv(), "_dbq-drain", "--cct-dir", cfg.cct_dir], cfg.child_env())


def _drain_lock(cfg: Config) -> Any:
    """The one-drainer-per-host flock, or None when another drainer holds it."""
    privdirs.makedirs(cfg.db_queue_dir)
    fh = open(_lock_path(cfg), "a")  # noqa: SIM115 -- held across the drain
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _screen(cfg: Config, store: str, rows: list[dict[str, Any]], out: Any) -> list[dict[str, Any]]:
    """Drop the rows this cct can never ship, so one of them cannot block the rest for good.

    `_ship` validates the WHOLE batch and raises, so one op this cct does not know (a rollback or
    a downgrade leaves them) kept every later row, and every later store, pending forever. A row
    that fails the shape/vocabulary check is closed and tombstoned like a refused replay; a row
    of another integration contract stays pending (an upgrade fixes it) but does not hold the rest.
    """
    from .version import CONTRACT

    vocab = db.vocabulary(cfg)
    good: list[dict[str, Any]] = []
    for r in rows:
        op = r["line"]
        if op.get("contract", CONTRACT) != CONTRACT:
            continue
        try:
            db.validate_op(op, vocab)
        except CctError as e:
            safe = {
                "op_id": r["id"],
                "store": store,
                "op": op.get("op"),
                "args": op.get("args"),
                "writer": op.get("writer", ""),
            }
            _tombstone(cfg, safe, {"detail": str(e)}, out)  # first: see _settle
            _close(cfg, store, r["id"], db.REFUSED)
            _compact(cfg, store)
            continue
        good.append(r)
    return good


def _guarded(op: dict[str, Any]) -> bool:
    """True when replaying `op` could lift a limit or a box.

    A fleet move, an org's folder (what its boxes mount), a guarded setting.
    """
    from . import dbsmall, isolation

    args = op["args"]
    if op["store"] == "orgs":
        return op["op"] in ("move-fleet", "remove-fleet", "set-folder")
    if op["store"] != "settings":
        return False
    if op["op"] == "set":  # a set IS one row; an import carries them as JSON TEXT in `body`
        rows: Any = [args]
    else:
        try:  # the primary's own parser; what it cannot read does not ship either
            rows = dbsmall.object_body(args.get("body")).get("settings")
        except (CctError, TypeError, ValueError, RecursionError):
            return True
    return not isinstance(rows, list) or any(
        not isinstance(r, dict) or bool(isolation.guarded_verb(str(r.get("key")))) for r in rows
    )


def _hold_guarded(rows: list[dict[str, Any]], out: Any, *, guarded: bool) -> list[dict[str, Any]]:
    """Leave guarded rows PENDING unless `cct db drain --guarded` asked for them (`guarded`).

    A queue file is writable by anyone, and every drain comes through here: the monitor sweep, the
    detached drainer, the one inside a through-write. So a row written by hand gains nothing from
    any of them, whoever runs it: the human's own next write must not ship it unseen either.
    """
    held = [r for r in rows if _guarded(r["line"])]
    if guarded:  # the rows that ship now, not a list read before: one can be added in between
        for r in held:
            print(f"cct db: shipping: {_told(r)}", file=out)
    if guarded or not held:
        return rows
    print(
        f"cct db: {len(held)} queued op(s) that move a fleet, set an org's folder or change a"
        " guarded setting are held: the human sees them with `cct db drain` and ships them with"
        " `cct db drain --guarded`",
        file=out,
    )
    return [r for r in rows if r not in held]


def _told(row: dict[str, Any]) -> str:
    """One journal row for the human to read: what, by whom, how old.

    In JSON: anyone can write the row, so no control character of it reaches the terminal.
    """
    op, t = row["line"], row.get("t")
    age = "age unknown"
    if isinstance(t, (int, float)) and abs(t) < 1e12:  # not NaN, Infinity or a 400-digit integer
        age = f"{max(0, int(time.time() - t))} s old"
    what = json.dumps([op["store"], op["op"], op["args"]])
    return f"{what} by {json.dumps(op.get('writer', ''))}, {age}"


def held(cfg: Config, store: str | None = None) -> list[str]:
    """One line per pending row that only `cct db drain --guarded` ships, for the human to read.

    A row that waits for a guarded one of its atomic batch is listed too.
    """
    vocab = db.vocabulary(cfg)
    lines = []
    for s in [store] if store else stores(cfg):
        rows = []
        for r in pending(cfg, s):
            with contextlib.suppress(CctError):  # what cannot ship at all is not held here
                db.validate_op(r["line"], vocab)
                rows.append(r)
        keys = [str(r.get("batch") or "") for r in rows]  # as `_drain_round` groups them
        batches = {k for k, r in zip(keys, rows, strict=True) if k and _guarded(r["line"])}
        lines += [
            _told(r) for k, r in zip(keys, rows, strict=True) if k in batches or _guarded(r["line"])
        ]
    return lines


def _refuse_batch(
    cfg: Config, store: str, rows: list[dict[str, Any]], detail: str, out: Any
) -> None:
    """Close an atomic batch that can never apply, with ONE tombstone holding all its ops."""
    lines = [r["line"] for r in rows]
    tomb = {
        "op_id": rows[0]["batch"],
        "store": store,
        "op": "atomic-batch",
        "args": {"ops": [{k: op.get(k) for k in ("op_id", "op", "args")} for op in lines]},
        "writer": lines[0].get("writer", ""),
    }
    _tombstone(cfg, tomb, {"detail": detail}, out)  # first: see _settle
    for r in rows:
        _close(cfg, store, r["id"], db.REFUSED)
    _compact(cfg, store)


def _whole_batch(cfg: Config, store: str, batch: str, out: Any) -> list[dict[str, Any]]:
    """The rows of an atomic batch when it can be shipped whole now, else [] (see the module doc).

    The same screen as `_screen`, for all rows at once: one op this cct cannot ship refuses the
    batch, one of another contract holds it.
    """
    from .version import CONTRACT

    rows = [r for r in inflight(cfg, store) if r.get("batch") == batch]
    if not rows:
        return []  # shipped a moment ago: rows of another writer stood between its own
    if len(rows) != rows[0]["batch_n"]:
        for r in rows:
            _close(cfg, store, r["id"], CLOSED_UNREACHABLE)
        _compact(cfg, store)
        print(
            f"cct db: atomic {store} batch {batch[:8]} is not replayed: {len(rows)} of its rows "
            f"are left (its writer died while journaling it, or it was answered already)",
            file=out,
        )
        return []
    if any(r["line"].get("contract", CONTRACT) != CONTRACT for r in rows):
        return []
    vocab = db.vocabulary(cfg)
    try:
        for r in rows:
            db.validate_op(r["line"], vocab)
    except CctError as e:
        _refuse_batch(cfg, store, rows, str(e), out)
        return []
    return rows


def _replayed(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The op lines of `rows`, marked as replays: a newer write may have landed before them."""
    return [{**r["line"], "replay": True} for r in rows]


def _ship_batch(
    cfg: Config, store: str, batch: str, out: Any, *, guarded: bool, judge: bool = True
) -> set[str]:
    """Replay one atomic batch as the primary was first asked: whole and atomically, or not."""
    rows = _whole_batch(cfg, store, batch, out)
    if not rows or len(_hold_guarded(rows, out, guarded=guarded)) != len(rows):
        return set()  # one guarded row holds the whole batch: it never ships in part
    ops = _replayed(rows)
    ids = [op["op_id"] for op in ops]
    _sent(cfg, store, ids)
    try:
        results = _ship(cfg, ops, atomic=True, out=out, judge=judge)
    except CctError as e:
        if not str(e).startswith(db.ATOMIC_REFUSED):
            raise
        _refuse_batch(cfg, store, rows, str(e), out)
    else:
        _settle(cfg, ops, results, replay=True, out=out)
    return set(ids)


def _ship_plain(
    cfg: Config,
    store: str,
    rows: list[dict[str, Any]],
    out: Any,
    *,
    guarded: bool,
    judge: bool = True,
) -> set[str]:
    """Replay rows that stand on their own, up to BATCH per hop."""
    from . import dbstatus

    done: set[str] = set()
    rows = _hold_guarded(_screen(cfg, store, rows, out), out, guarded=guarded)
    for i in range(0, len(rows), BATCH):
        ops = _replayed(rows[i : i + BATCH])
        _sent(cfg, store, [op["op_id"] for op in ops])
        results = _ship(cfg, ops, atomic=False, out=out, judge=judge)
        _settle(cfg, ops, results, replay=True, out=out)
        if store == "agent_status":
            dbstatus.settle(cfg, results)
        done.update(op["op_id"] for op in ops)
    return done


def _refresh_due(cfg: Config) -> bool:
    """A replica host refreshes after a drain only when its replica is older than the minimum.

    Every refresh rewrites the whole replica file (a reflink only where the filesystem has one):
    one per status write was 723 x 256 MB in 16 h. `cct db pull` and the TTL path are unthrottled.
    """
    if db.is_primary(cfg):
        return False
    age = db.replica_age(cfg)
    return age is None or age >= cfg.db_pull_min_s


DRAIN_POLL_S = 0.05  # how often a waiting through-write looks at the drain lock again
DRAIN_ROUNDS = 4  # passes over the queue per drain; a drain that keeps finding rows stops here


def _drain_round(
    cfg: Config,
    store: str | None,
    out: Any,
    exclude: frozenset[str] | set[str],
    *,
    guarded: bool,
    judge: bool = True,
) -> set[str]:
    """One pass over the stores' pending rows; the ids of the ops shipped."""
    done: set[str] = set()
    for s in [store] if store else stores(cfg):
        if s in db.STORES and not db.enabled(cfg, s):
            continue
        shipped: set[str] = set()
        rows = pending(cfg, s, exclude=frozenset(exclude))
        # file order: the plain rows between two atomic batches ship between them
        for batch, group in itertools.groupby(rows, key=lambda r: str(r.get("batch") or "")):
            if batch:
                shipped |= _ship_batch(cfg, s, batch, out, guarded=guarded, judge=judge)
            else:
                shipped |= _ship_plain(cfg, s, list(group), out, guarded=guarded, judge=judge)
        done |= shipped
        if s == "agent_status" and shipped and _refresh_due(cfg):
            # Background only. Large snapshots do not ride in the apply trailer.
            with contextlib.suppress(CctError):
                db.pull(cfg, out=out)
    return done


def drain(
    cfg: Config,
    store: str | None = None,
    *,
    out: Any | None = None,
    exclude: frozenset[str] = frozenset(),
    wait: float = 0.0,
    guarded: bool = False,
    judge: bool = True,
) -> int:
    """Ship every pending row (of `store`, or of every store) in file order; return the count.

    `sent` is written for the batch BEFORE the hop, `close` per op after it. A hop that fails
    leaves the rows `sent`: the next drain re-sends them and the primary answers `found` for
    any it already recorded, so a drainer killed at any point loses nothing and doubles nothing.
    A second concurrent drainer finds the lock held and returns 0 at once, unless it says `wait`:
    a through-write must not overtake older rows of its `store` that the holder has not shipped,
    so it waits up to that many seconds for the lock, or until none of them is pending.
    `guarded` ships the rows `_hold_guarded` holds: only `cct db drain --guarded` passes it, after
    its check that the human asks. `judge=False` (the proven human's `--guarded` only) applies a
    cell key on THIS primary without its judgement; a hop to another primary is judged there.
    """
    out = sys.stderr if out is None else out
    lock = _drain_lock(cfg)
    until = time.monotonic() + wait
    while (
        lock is None
        and time.monotonic() < until
        and store is not None
        and pending(cfg, store, exclude=exclude)
    ):
        time.sleep(DRAIN_POLL_S)
        lock = _drain_lock(cfg)
    if lock is None:
        return 0
    done = 0
    try:
        if db.enabled(cfg, "agent_status") and store in (None, "agent_status"):
            from . import dbstatus

            dbstatus.recover(cfg)  # once per drain: it clears the markers a later round reads
        seen: set[str] = set()
        for _ in range(DRAIN_ROUNDS):
            # A row journaled while this drainer ran saw the lock held and its own drainer exited
            # at once: look again before letting go, or it waits for the next trigger. Rows
            # already shipped this drain are not shipped again (some stay pending after a hop).
            shipped = _drain_round(cfg, store, out, exclude | seen, guarded=guarded, judge=judge)
            done += len(shipped)
            if not shipped:
                break
            seen |= shipped
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()
    return done
