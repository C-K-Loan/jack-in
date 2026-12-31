"""Retention for the DB ops log WITHOUT losing a row (Fable perf review, finding 5).

`ops` is the primary's idempotency + audit log and was never trimmed (122 MB of a 263 MB DB).
Under the no-deletes rule it is not deleted, it is MOVED: ops older than N days (default 14) go
into a gzip'd, seq-ordered JSONL file beside the DB, the file is listed in an append-only manifest
(sha256, row count, seq range), and only then are the live rows removed.

WHAT STAYS LIVE: a row is archived only if NO table still references it. Every `REFERENCES
ops(seq)` column (fleet_reports, transcripts, agent_status, bus, tasks ...) is discovered from the
schema, not listed here, so a store added later is protected automatically. The newest row is never
moved either, so `MAX(seq)` (the replicas' seq-regression guard) is unchanged. `AUTOINCREMENT`
never reuses a seq.

REPLICAS: they receive the whole primary file on `pull`, so they converge on the trimmed table with
no extra step.

REPLAY: the live `op_id` lookup is what makes a re-sent op a no-op. An archived op_id is no longer
there, so `db._apply_one` refuses an unknown op whose writer time predates
`meta.ops_archive_horizon_t` rather than executing it a second time.

CRASH ORDER: archive file (tmp, fsync, rename) -> manifest line (fsync) -> live DELETE. A crash
before the manifest line leaves an unlisted file that the next run overwrites; a crash after it
leaves rows both archived and live, which the next run removes first. Nothing is ever in neither.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import time
from typing import TYPE_CHECKING, Any

from . import db
from .errors import EXIT_OK, EXIT_TAMPER, failed
from .jsonio import locked

if TYPE_CHECKING:
    import sqlite3
    from typing import TextIO

    from .config import Config

__all__ = ["archive", "archive_dir", "verify"]

DEFAULT_DAYS = 14
HORIZON_KEY = "ops_archive_horizon_t"
_CHUNK = 500


def archive_dir(cfg: Config) -> str:
    """`<db_dir>/ops-archive`: next to the DB, 0700 like the DB dir."""
    return os.path.join(cfg.db_dir, "ops-archive")


def _manifest(cfg: Config) -> str:
    return os.path.join(archive_dir(cfg), "MANIFEST.jsonl")


def _parse_entry(line: str) -> dict[str, Any] | None:
    try:
        rec = json.loads(line)
        rec["file"], rec["sha256"], rec["count"], rec["first_seq"], rec["last_seq"]
    except (ValueError, KeyError, TypeError):
        return None
    return rec if isinstance(rec, dict) else None


def _read_manifest(cfg: Config) -> tuple[list[dict[str, Any]], list[str]]:
    """``(entries, problems)``; an unparsable line is a problem, never silently skipped."""
    entries: list[dict[str, Any]] = []
    problems: list[str] = []
    try:
        with open(_manifest(cfg), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return entries, problems
    for i, ln in enumerate(lines, 1):
        rec = _parse_entry(ln)
        if rec is None:
            problems.append(f"MANIFEST line {i}: unreadable")
        else:
            entries.append(rec)
    return entries, problems


def _referencing(con: sqlite3.Connection) -> list[tuple[str, str]]:
    """Every (table, column) with a foreign key to ops(seq), from the live schema."""
    out: list[tuple[str, str]] = []
    for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        fks = con.execute(f'PRAGMA foreign_key_list("{table}")').fetchall()
        out.extend((table, fk[3]) for fk in fks if fk[2] == "ops")
    return out


def _unreferenced(refs: list[tuple[str, str]]) -> str:
    """SQL predicate: no table points at this ops row (identifiers come from sqlite_master)."""
    return "".join(
        f' AND NOT EXISTS (SELECT 1 FROM "{t}" WHERE "{c}" = ops.seq)'  # noqa: S608 -- schema ids
        for t, c in refs
    )


def _archived_seqs(cfg: Config, entry: dict[str, Any]) -> list[int]:
    path = os.path.join(archive_dir(cfg), entry["file"])
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [int(json.loads(ln)["seq"]) for ln in fh]


def _delete(con: sqlite3.Connection, seqs: list[int], refs: list[tuple[str, str]]) -> int:
    """Remove `seqs` from the live table (re-checking that nothing references them)."""
    pred = _unreferenced(refs)
    n = 0
    con.execute("BEGIN IMMEDIATE")
    for i in range(0, len(seqs), _CHUNK):
        part = seqs[i : i + _CHUNK]
        marks = ",".join("?" * len(part))
        n += con.execute(
            f"DELETE FROM ops WHERE seq IN ({marks}){pred}",  # noqa: S608 -- schema identifiers + bound ints
            part,
        ).rowcount
    con.execute("COMMIT")
    return n


def _write_archive(cfg: Config, rows: list[sqlite3.Row]) -> dict[str, Any]:
    d = archive_dir(cfg)
    db._private_dir(d)  # noqa: SLF001 — the DB module's own 0700 helper
    first, last = int(rows[0]["seq"]), int(rows[-1]["seq"])
    name = f"ops-{first:012d}-{last:012d}.jsonl.gz"
    tmp = os.path.join(d, name + ".tmp")
    with open(tmp, "wb") as raw:
        # mtime=0: the same rows always give the same bytes (a re-run is byte-identical)
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
            for r in rows:
                gz.write((json.dumps(dict(r), sort_keys=True) + "\n").encode("utf-8"))
        raw.flush()
        os.fsync(raw.fileno())
    with open(tmp, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    os.replace(tmp, os.path.join(d, name))
    return {
        "file": name,
        "first_seq": first,
        "last_seq": last,
        "count": len(rows),
        "sha256": digest,
    }


def _append_manifest(cfg: Config, entry: dict[str, Any]) -> None:
    with open(_manifest(cfg), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def archive(
    cfg: Config, *, days: float = DEFAULT_DAYS, dry_run: bool = False, now: float | None = None
) -> dict[str, Any]:
    """Move unreferenced ops older than `days` into the archive; return what happened."""
    db._refuse_unless_primary(cfg, "ops-archive")  # noqa: SLF001
    path = db.primary_path(cfg)
    if not os.path.isfile(path):
        raise failed(f"cct db ops-archive: no primary at {path}")
    cutoff = (time.time() if now is None else now) - days * 86400
    db._private_dir(archive_dir(cfg))  # noqa: SLF001
    with locked(_manifest(cfg)):
        con = db._connect_rw(path)  # noqa: SLF001
        try:
            refs = _referencing(con)
            entries, _ = _read_manifest(cfg)
            finished = 0
            if entries:  # a crash between the manifest line and the DELETE: finish it first
                finished = _delete(con, _archived_seqs(cfg, entries[-1]), refs)
            sql = (
                "SELECT * FROM ops WHERE applied_at < ? AND seq < (SELECT MAX(seq) FROM ops)"  # noqa: S608 -- schema ids only
                + _unreferenced(refs)
                + " ORDER BY seq"
            )
            rows = con.execute(sql, (cutoff,)).fetchall()
            out: dict[str, Any] = {"candidates": len(rows), "finished": finished, "moved": 0}
            if rows and not dry_run:
                entry = _write_archive(cfg, rows)
                entry |= {"archived_at": int(time.time()), "cutoff_t": cutoff}
                _append_manifest(cfg, entry)
                out["moved"] = _delete(con, [int(r["seq"]) for r in rows], refs)
                con.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                    "SET value = MAX(CAST(value AS REAL), CAST(excluded.value AS REAL))",
                    (HORIZON_KEY, str(cutoff)),
                )
                out["file"] = entry["file"]
        finally:
            con.close()
    return out


def verify(cfg: Config, out: TextIO) -> int:
    """`cct db ops-archive verify`: 0 when every archive file matches its manifest line."""
    entries, problems = _read_manifest(cfg)
    seen: set[int] = set()
    rows = 0
    for e in entries:
        path = os.path.join(archive_dir(cfg), e["file"])
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            problems.append(f"{e['file']}: MISSING")
            continue
        if hashlib.sha256(data).hexdigest() != e["sha256"]:
            problems.append(f"{e['file']}: sha256 MISMATCH — the archive file was altered")
            continue
        try:
            seqs = _archived_seqs(cfg, e)
        except (OSError, EOFError, ValueError):  # BadGzipFile is an OSError; bad JSON a ValueError
            problems.append(f"{e['file']}: unreadable as a gzip JSONL file")
            continue
        rows += len(seqs)
        if len(seqs) != e["count"] or seqs != sorted(set(seqs)):
            problems.append(f"{e['file']}: row count or seq order does not match the manifest")
        if seqs and (seqs[0], seqs[-1]) != (e["first_seq"], e["last_seq"]):
            problems.append(f"{e['file']}: seq range does not match the manifest")
        dup = seen & set(seqs)
        if dup:
            problems.append(f"{e['file']}: seq {min(dup)} is also in an earlier file")
        seen |= set(seqs)
    print(
        f"ops archive: {'INTACT' if not problems else 'BROKEN'} "
        f"({len(entries)} file(s), {rows} row(s))",
        file=out,
    )
    for p in problems:
        print(f"  tamper: {p}", file=out)
    return EXIT_OK if not problems else EXIT_TAMPER
