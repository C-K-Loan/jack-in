"""Class-C bus mirror: local append first, durable queue second, no network on a send.

An event is (writer host, configured source path, byte offset, exact JSON line).
Its deterministic op_id lets live writes and backfill meet in ops, returning found.
Offsets preserve identical consecutive messages; bodies retain opaque extensions.
The local bus is never replaced by a replica export: external tails own byte cursors.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import sys
import tempfile
import uuid
from typing import TYPE_CHECKING, Any, NoReturn

from . import bus, db, dbq, schema
from .errors import CctError, usage
from .jsonio import append_jsonl_at

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterator
    from typing import IO

    from .config import Config

FIELDS = ("ts", "from", "to", "project", "priority", "kind", "text")
OPTIONAL = ("status", "target_state", "confirm", "provenance", "typed_ts", "receipt", "via")
USAGE = "cct bus import [<file>] [--dry-run|--apply] [--skip-invalid]"
CHUNK = 1 << 16


def event_id(host: str, source: str, offset: int, body: str) -> str:
    """Stable identity for one physical source event, independent of queue retries."""
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([host, source, offset, digest])).hex


def _invalid_constant(value: str) -> NoReturn:
    raise ValueError(f"non-JSON constant {value}")


def _body(body: Any) -> dict[str, Any]:
    try:
        rec = (
            json.loads(body.encode("utf-8"), parse_constant=_invalid_constant)
            if isinstance(body, str)
            else None
        )
    except ValueError:
        rec = None
    if not isinstance(rec, dict) or any(not isinstance(rec.get(k), str) for k in FIELDS):
        raise db.RefusedError("bus body must be a JSON object with all seven string fields")
    if any(k in rec and not isinstance(rec[k], str) for k in OPTIONAL):
        raise db.RefusedError("bus optional fields must be strings")
    try:
        for key in ("from", "to", "kind", "project"):
            rec[key].encode("utf-8")  # SQLite binds these lifted columns as UTF-8
        schema.check(rec, "bus")
    except UnicodeError:
        raise db.RefusedError("bus lifted fields must be valid UTF-8") from None
    except CctError as e:
        raise db.RefusedError(str(e)) from None
    return rec


def make_append(cfg: Config, offset: int, body: str) -> dict[str, Any]:
    """Build the same op_id for a live append and its subsequent backfill."""
    source = os.path.abspath(cfg.bus)
    op = db.make_op(
        cfg,
        "bus",
        "append",
        {"source": source, "offset": offset, "body": body},
        writer=dbq.writer_label(cfg),
    )
    op["op_id"] = event_id(cfg.host_label, source, offset, body)
    return op


def append(cfg: Config, rec: dict[str, Any]) -> None:
    """Preserve the hot append even if local queue I/O or its detached wake fails."""
    offset, body = append_jsonl_at(cfg.bus, rec)
    try:
        dbq.write_queued(cfg, [make_append(cfg, offset, body)])
    except (CctError, OSError) as e:
        print(
            f"cct bus: local record kept; DB queue failed: {e}. "
            "Recover with `cct bus import --apply` after fixing the queue.",
            file=sys.stderr,
        )


def apply_append(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    """Validate the contract and insert once, using the reserved audit sequence."""
    args = op["args"]
    rec = _body(args.get("body"))
    host, source, offset = op.get("host"), args.get("source"), args.get("offset")
    if (
        not isinstance(host, str)
        or not host
        or not isinstance(source, str)
        or not os.path.isabs(source)
        or type(offset) is not int
        or not 0 <= offset < 1 << 63
    ):
        raise db.RefusedError(
            "bus append requires a host, absolute source and nonnegative byte offset"
        )
    body = args["body"]
    if op["op_id"] != event_id(host, source, offset, body):
        raise db.RefusedError("bus op_id must match its source event; use the bus writer/importer")
    seq = con.execute("SELECT seq FROM ops WHERE op_id = ?", (op["op_id"],)).fetchone()[0]
    con.execute(
        "INSERT INTO bus(seq, body, host, source, offset, sender, recipient, kind, project) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (seq, body, host, source, offset, rec["from"], rec["to"], rec["kind"], rec["project"]),
    )
    db.compact_args(con, seq, {db.REF_KEY: "bus"})  # bus.body is the one copy
    return db.APPLIED


def tail(path: str) -> Iterator[tuple[int, str]]:
    """`tail_of` one file by path; a file that cannot be opened is an empty hot copy."""
    try:
        fh = open(path, "rb")  # noqa: SIM115 -- only open errors mean an empty hot copy
    except OSError:
        return
    with fh:
        yield from tail_of(fh)


def tail_of(fh: IO[bytes]) -> Iterator[tuple[int, str]]:
    """Exact physical JSON lines, newest first, with byte offsets; bounded tail reads."""
    pos, carry = fh.seek(0, os.SEEK_END), b""
    while pos:
        start = max(0, pos - CHUNK)
        fh.seek(start)
        parts = (fh.read(pos - start) + carry).split(b"\n")
        carry, offset = parts[0], start + len(parts[0]) + 1
        rows = []
        for part in parts[1:]:
            rows.append((offset, part))
            offset += len(part) + 1
        for at, raw in reversed(rows):
            if raw.strip():
                yield at, raw.decode("utf-8", "replace")
        pos = start
    if carry.strip():
        yield 0, carry.decode("utf-8", "replace")


def recent(cfg: Config, n: int, project: str | None = None) -> list[dict[str, Any]]:
    """Replica seq order plus this host's unacknowledged tail; never bootstrap or export."""
    if n <= 0:
        return []
    local: dict[str, dict[str, Any]] = {}
    with bus.open_generations(cfg) as files:  # X39: rotated before the cutover, not gone
        for offset, body in itertools.chain.from_iterable(tail_of(fh) for _p, fh in files[::-1]):
            try:
                rec = json.loads(body)
            except ValueError:
                continue
            if not isinstance(rec, dict) or (project and rec.get("project") != project):
                continue
            op_id = event_id(cfg.host_label, os.path.abspath(cfg.bus), offset, body)
            local[op_id] = dict(rec, bus_host=cfg.host_label)
            if len(local) == n:
                break
    path = db.primary_path(cfg) if db.is_primary(cfg) else db.replica_path(cfg)
    rows: dict[str, tuple[int, dict[str, Any]]] = {}
    if os.path.isfile(path):
        with contextlib.closing(db.open_read(cfg, bootstrap=False)) as con:
            where, args = ("WHERE b.project = ?", [project, n]) if project else ("", [n])
            for row in con.execute(
                "SELECT b.body, b.host, b.seq, o.op_id FROM bus b JOIN ops o USING(seq) "  # noqa: S608 -- where is a closed constant, values are bound
                f"{where} ORDER BY b.seq DESC LIMIT ?",
                args,
            ):
                rows[row["op_id"]] = (
                    row["seq"],
                    dict(json.loads(row["body"]), bus_host=row["host"], bus_seq=row["seq"]),
                )
            # A local old row outside the global LIMIT is still acknowledged, not a new event.
            for key, rec in local.items():
                found = con.execute("SELECT seq FROM ops WHERE op_id = ?", (key,)).fetchone()
                if found is not None:
                    rows[key] = (found[0], dict(rec, bus_seq=found[0]))
        note = db.stale_note(cfg)
        if note:
            print(note, file=sys.stderr)
    else:
        print(
            "cct bus: no local DB copy; showing this host only. `cct db pull` refreshes it",
            file=sys.stderr,
        )
    settled = [rec for _seq, rec in sorted(rows.values(), key=lambda x: x[0])]
    pending = [local[k] for k in reversed(local) if k not in rows]
    return (settled + pending)[-n:]


def _scan(
    cfg: Config,
    path: str,
    fh: IO[bytes],
    spool: IO[str] | None,
    *,
    skip_invalid: bool,
    sealed: bool,
) -> int:
    """Validate a bounded snapshot before any queue append; spool immutable checked ops.

    `sealed`: a rotated generation has no writer to wait for, so a torn last line is judged as a
    line (a record, or malformed) instead of refused for a retry that could never succeed.
    """
    total = 0
    size = os.fstat(fh.fileno()).st_size
    while fh.tell() < size:
        offset = fh.tell()
        raw = fh.readline(size - offset)
        if not raw.endswith(b"\n") and not sealed:
            raise usage(
                f"cct bus import: incomplete last line at byte {offset} of {path}; "
                "retry after its writer"
            )
        if not raw.strip():
            continue
        try:
            body = raw.removesuffix(b"\n").decode("utf-8")
            rec = _body(body)
        except (UnicodeError, db.RefusedError) as e:
            if skip_invalid:
                print(f"SKIP byte {offset} of {path}: {e}", file=sys.stderr)
                continue
            raise usage(
                f"cct bus import: byte {offset} of {path}: {e}; nothing queued. "
                "Review, then use --skip-invalid to omit malformed complete lines."
            ) from None
        extra = sorted(rec.keys() - set(FIELDS + OPTIONAL + ("schema",)))
        if extra:
            print(
                f"NOTE byte {offset} of {path}: carrying unknown keys verbatim: {', '.join(extra)}"
            )
        if spool is not None:
            spool.write(json.dumps(make_append(cfg, offset, body)) + "\n")
        total += 1
    return total


@contextlib.contextmanager
def _sources(cfg: Config, named: list[str]) -> Iterator[list[tuple[str, IO[bytes]]]]:
    """The files to import, open and oldest first: the one named, else every bus generation."""
    if not named:
        with bus.open_generations(cfg, strict=True) as files:  # all of it, or nothing queued
            if files:
                yield files
                return
    path = named[0] if named else cfg.bus
    try:
        fh = open(path, "rb")  # noqa: SIM115 -- only the open error is a usage refusal
    except OSError as e:
        raise usage(f"cct bus import: {path}: {e}; nothing queued") from None
    with fh:
        yield [(path, fh)]


def cmd_import(cfg: Config, argv: list[str]) -> int:
    """Preview by default; validate everything before queueing bounded batches.

    Without a file: every generation of the bus, oldest first, so the primary's seq order is the
    order the messages were logged in (X39). All generations keep the configured bus path as
    their source, like the events they were when written: a rotation renames the file but never
    moves a line, so (path, byte offset, line) stays the one id of an event and a re-run, or a
    host that turns the store off and on again, replays instead of duplicating.
    """
    db.require_enabled(cfg, "bus import", "bus")
    apply = "--apply" in argv
    rest = [a for a in argv if a not in ("--apply", "--dry-run", "--skip-invalid")]
    if len(rest) > 1 or any(a.startswith("-") for a in rest) or (apply and "--dry-run" in argv):
        raise usage(f"usage: {USAGE}")
    # Disk-backed: a 40 MB bus must not become a list of all its records in memory.
    with (
        tempfile.TemporaryFile(mode="w+t", encoding="utf-8")
        if apply
        else contextlib.nullcontext(None)
    ) as staged:
        with _sources(cfg, rest) as files:
            for path, fh in files:
                total = _scan(
                    cfg,
                    path,
                    fh,
                    staged,
                    skip_invalid="--skip-invalid" in argv,
                    sealed=not rest and path != cfg.bus,
                )
                print(
                    f"cct bus import: {total} record(s) from {path} — "
                    f"{'queue' if apply else 'dry run'}"
                )
        if staged is not None:
            staged.seek(0)
            batch = []
            for line in staged:
                batch.append(json.loads(line))
                if len(batch) == dbq.BATCH:
                    dbq.write_queued(cfg, batch)
                    batch = []
            if batch:
                dbq.write_queued(cfg, batch)
    return 0
