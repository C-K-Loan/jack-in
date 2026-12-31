"""Incremental `cct db pull`: ship the CHANGED ROWS, not the whole database (Fable perf finding 3).

Every pull used to make the primary `VACUUM INTO` a 263 MB copy (a 263 MB disk write per pull).
Here the primary answers `cct db rows-since <seq>` from a read transaction: every row of a table
whose `seq` is newer than the replica's, and the WHOLE content of the small tables (no `seq`
column, or at most WHOLE_MAX rows), plus a per-table (count, digest) of what the table holds.

BYTE-IDENTICAL BY CONSTRUCTION: values travel as the SQLite values they are (ints, floats, text,
blobs as base64) and are inserted as such; no handler is replayed, so no clock, key order or
handler version can leak in. The replica copies its own file, applies the rows in ONE transaction,
and the copy is accepted only if every table's (count, digest) and the schema version equal the
primary's. Any difference — a deleted row, an ops archive run, a schema change, an old primary, a
malformed answer — returns "go full" and the caller takes the full snapshot, which stays the
ground truth. It is taken when a digest disagrees (or the schema moved), NOT on a timer: the
digests are the check, so a clean replica never re-downloads the whole file. An operator who wants
a periodic re-base sets CCT_DB_FULL_EVERY_S (seconds) / CCT_DB_FULL_CHAIN (pulls).
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import zlib
from typing import TYPE_CHECKING, Any

from . import db
from .errors import failed

if TYPE_CHECKING:
    from .config import Config

WHOLE_MAX = 2000  # a table this small (or without `seq`) travels whole: deletes/updates just work
ROWS_MAX = 20000  # more changed rows than this and a snapshot is cheaper: the primary says "full"
SSH_DOWN = 255  # ssh's own exit code: the link failed, the primary never answered
BODY_MAX = 64 << 20  # a stream bigger than this is not a rows-since answer
INC_MAX_CHAIN = 0  # >0: incremental installs in a row before one full snapshot re-bases (0 = never)
INC_FULL_EVERY_S = 0.0  # >0: ... or the replica's last full snapshot is this old (0 = never)
# Tables whose rows are only ever inserted or replaced by a NEWER op (never deleted, `seq` bumped on
# every change): they ship by seq even when small, so a pull sends the changed rows, not the table.
# (M23: `tasks` and `small_receipts` joined: one task add shipped both whole, ~213 KB. Neither has
# a DELETE anywhere: a task is closed, a receipt is an append.)
SEQ_TABLES = frozenset(
    {"fleet_report_history", "mappings", "fleet_reports", "tasks", "small_receipts"}
)
# Rows are upserted with a bumped `seq` but a row can also DISAPPEAR (a re-registered session's old
# ident is replaced). They ship by seq like SEQ_TABLES, plus the primary's key list when the
# replica's key digest differs, so deletes travel as a list of survivors, not as the whole table.
KEYED_TABLES = frozenset({"agent_status"})
HAVE_FLAG = "--have="
_FICLONE = 0x40049409


def _tables(con: sqlite3.Connection) -> list[str]:
    return [
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        )
    ]


def _cols(con: sqlite3.Connection, table: str) -> list[tuple[str, int]]:
    """[(column, pk position)] in table order."""
    return [(r[1], r[5]) for r in con.execute(f'PRAGMA table_info("{table}")')]


def _enc(v: Any) -> Any:
    return {"b": base64.b64encode(v).decode("ascii")} if isinstance(v, bytes) else v


def _dec(v: Any) -> Any:
    return base64.b64decode(v["b"]) if isinstance(v, dict) else v


DIGEST_V = 2  # 2: a by-seq table's digest also covers `seq` (and `op_id` for ops); 1: pk only
_DV = "_dv"  # the `--have` entry that asks the primary for digest version 2


def digest(con: sqlite3.Connection, table: str, *, whole: bool, v: int = 1) -> tuple[int, str]:
    """(row count, sha256) over the primary key (or every column when `whole`).

    Version 2 adds `seq` (and ops' `op_id`) to a by-seq table's key: a primary restored from a
    backup that regrows past the replica's seq holds the same keys but other ops, which the
    pk-only digest cannot tell apart.
    """
    cols = _cols(con, table)
    keys = [c for c, _ in cols] if whole else [c for c, p in sorted(cols, key=lambda x: x[1]) if p]
    if v >= 2 and not whole and table not in KEYED_TABLES:  # a key set stays a key set
        names = [c for c, _ in cols]
        keys += [c for c in ("seq",) if c in names and c not in keys]
        keys += ["op_id"] if table == "ops" else []
    sel = ", ".join(f'"{c}"' for c in keys) if keys else "rowid"
    h = hashlib.sha256()
    n = 0
    for row in con.execute(f'SELECT {sel} FROM "{table}" ORDER BY {sel}'):  # noqa: S608
        h.update(json.dumps([_enc(v) for v in row], separators=(",", ":")).encode("utf-8"))
        n += 1
    return n, h.hexdigest()


def _layout(con: sqlite3.Connection, whole_max: int) -> dict[str, dict[str, Any]]:
    """Per table: how it travels (`whole`: every row; else rows with seq > since)."""
    out: dict[str, dict[str, Any]] = {}
    for t in _tables(con):
        cols = [c for c, _ in _cols(con, t)]
        n = int(con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])  # noqa: S608
        out[t] = {
            "cols": cols,
            "whole": "seq" not in cols
            or (n <= whole_max and t not in SEQ_TABLES and t not in KEYED_TABLES),
        }
    return out


def rows_since(
    cfg: Config, since: int, have: dict[str, str] | None = None
) -> tuple[dict[str, Any], bytes]:
    """The primary's answer to `cct db rows-since <seq>`: (header, JSONL body).

    `have` = the replica's whole-table digests: a whole-shipped table whose digest the replica
    already holds is not sent again (the header marks it `same`; the install still verifies it).
    """
    db._refuse_unless_primary(cfg, "rows-since")  # noqa: SLF001
    p = db.primary_path(cfg)
    if not os.path.isfile(p):
        raise failed(f"cct db rows-since: no primary at {p} — run `cct db init` on this host")
    limit = int(cfg.env.get("CCT_DB_ROWS_MAX") or ROWS_MAX)
    whole_max = int(cfg.env.get("CCT_DB_ROWS_WHOLE_MAX") or WHOLE_MAX)
    con = db._connect_ro(p, immutable=False)  # noqa: SLF001
    try:
        con.execute("BEGIN")  # ONE read transaction: rows, counts and digests describe one state
        top = db._max_seq(con)  # noqa: SLF001
        head: dict[str, Any] = {
            "now": db._now(cfg),  # noqa: SLF001
            "user_version": db._user_version(con),  # noqa: SLF001
            "seq": top,
            "base": since,
            "mode": "full",
            "compact_epoch": db.epoch(con),
        }
        if (have or {}).get(_DV) == str(DIGEST_V):
            head["digest_v"] = DIGEST_V  # an old replica asked for nothing: it gets pk digests
        lines: list[bytes] = []
        if since <= top:
            lines = _collect(con, since, limit, whole_max, head, have or {})
        con.execute("COMMIT")
    finally:
        con.close()
    body = b"".join(lines)
    head["bytes"], head["sha256"] = len(body), hashlib.sha256(body).hexdigest()
    return head, body


def _collect(
    con: sqlite3.Connection,
    since: int,
    limit: int,
    whole_max: int,
    head: dict[str, Any],
    have: dict[str, str],
) -> list[bytes]:
    lines: list[bytes] = []
    tables: dict[str, Any] = {}
    shipped = 0
    for t, lay in _layout(con, whole_max).items():
        if t in KEYED_TABLES and t not in have:
            lay["whole"] = True  # a replica that sent no key digest cannot apply a key list
        count, dig = digest(con, t, whole=lay["whole"], v=head.get("digest_v", 1))
        if lay["whole"] and have.get(t) == dig:
            tables[t] = {**lay, "same": True, "count": count, "digest": dig}  # replica has it
            continue
        sel = f'SELECT * FROM "{t}"' + ("" if lay["whole"] else f" WHERE seq > {int(since)}")  # noqa: S608
        n = 0
        for row in con.execute(sel):
            lines.append(
                (json.dumps([t, [_enc(v) for v in row]], separators=(",", ":")) + "\n").encode()
            )
            n += 1
        shipped += n if not lay["whole"] else 0
        if shipped > limit:
            return []
        tables[t] = {**lay, "count": count, "digest": dig}
        if t in KEYED_TABLES and not lay["whole"] and have[t] != dig:
            pk = [c for c, p in sorted(_cols(con, t), key=lambda x: x[1]) if p]
            tables[t]["keys"] = [
                list(r)
                for r in con.execute(f'SELECT {", ".join(pk)} FROM "{t}"')  # noqa: S608
            ]
    seqrows = con.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name").fetchall()
    head.update(mode="rows", tables=tables, sequence={r[0]: r[1] for r in seqrows})
    return lines


def _clone(src: str, dst: str) -> None:
    """Copy the replica file: a reflink where the filesystem has them (no data written)."""
    with open(src, "rb") as s, open(dst, "wb") as d:
        try:
            fcntl.ioctl(d.fileno(), _FICLONE, s.fileno())
        except OSError:
            shutil.copyfileobj(s, d, 1 << 20)
        d.flush()
        os.fsync(d.fileno())


def eligible(cfg: Config) -> dict[str, Any] | None:
    """The replica's meta when an incremental pull may be attempted, else None."""
    if cfg.env.get("CCT_DB_PULL_INCREMENTAL", "1") == "0" or not os.path.isfile(
        db.replica_path(cfg)
    ):
        return None
    meta = db.replica_meta(cfg)
    seq = meta.get("seq")
    if not isinstance(seq, int) or seq <= 0 or meta.get("user_version") != db.SCHEMA_VERSION:
        return None
    chain = int(cfg.env.get("CCT_DB_FULL_CHAIN") or INC_MAX_CHAIN)
    if chain > 0 and int(meta.get("inc_chain") or 0) >= chain:
        return None
    every = float(cfg.env.get("CCT_DB_FULL_EVERY_S") or INC_FULL_EVERY_S)
    if every > 0 and db._now(cfg) - float(meta.get("full_at") or 0.0) > every:  # noqa: SLF001
        return None
    return meta


def _have_arg(cfg: Config) -> str:
    """`--have=<base64 json>`: this replica's whole-table digests, so unchanged tables stay home."""
    con = db._connect_ro(db.replica_path(cfg), immutable=True)  # noqa: SLF001
    try:
        have = {}
        for t, lay in _layout(con, int(cfg.env.get("CCT_DB_ROWS_WHOLE_MAX") or WHOLE_MAX)).items():
            if lay["whole"] or t in KEYED_TABLES:
                have[t] = digest(con, t, whole=lay["whole"], v=DIGEST_V)[1]
    except sqlite3.Error:
        return ""  # an unreadable replica ships everything, as before
    finally:
        con.close()
    have[_DV] = str(DIGEST_V)
    return HAVE_FLAG + base64.urlsafe_b64encode(json.dumps(have).encode()).decode()


def parse_have(value: str) -> dict[str, str]:
    """The inverse of `_have_arg` (the `--have=` token's value); anything malformed -> {}."""
    try:
        doc = json.loads(base64.urlsafe_b64decode(value.encode()))
    except ValueError:
        return {}
    ok = isinstance(doc, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in doc.items()
    )
    return doc if ok else {}


def _row_counts(rows: list[Any]) -> dict[str, int]:
    """Rows per table in a rows-since answer, the five biggest."""
    n: dict[str, int] = {}
    for t, _ in rows:
        n[t] = n.get(t, 0) + 1
    return dict(sorted(n.items(), key=lambda kv: -kv[1])[:5])


def _own_epoch(cfg: Config) -> str:
    con = db._connect_ro(db.replica_path(cfg), immutable=True)  # noqa: SLF001
    try:
        return db.epoch(con)
    finally:
        con.close()


def fetch(
    cfg: Config, host: str, dl: float, tmp: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Try the rows-since pull into `tmp`: (header, meta extras), or (None, None) = take full.

    A deadline (`CctError` from the hop) is NOT swallowed: a full pull would hit it too. Nor is
    an unreachable primary (ssh rc 255, no answer): the full pull it used to fall into failed on
    the same dead link and armed the full-pull backoff for a blip.
    """
    from . import remote

    meta = eligible(cfg)
    if meta is None:
        return None, None
    chunks: list[bytes] = []
    got = [0]

    def keep(chunk: bytes) -> None:
        got[0] += len(chunk)
        if got[0] <= BODY_MAX:
            chunks.append(chunk)

    args = ["db", "rows-since", str(int(meta["seq"]))]
    if have := _have_arg(cfg):
        args.append(have)  # one `--have=` token: an old primary's flag parser ignores it
    args.append("--gzip")  # an old primary ignores it and answers plain: both are accepted below
    rc, err = remote.run_io_stream(cfg, host, args, deadline=dl, sink=keep)
    if rc == SSH_DOWN and not got[0]:
        tail = (err.decode("utf-8", "replace").strip() or "ssh rc 255").splitlines()[-1]
        raise failed(
            f"cct db pull: the primary '{host}' served no snapshot ({tail}) — "
            f"keeping the current replica"
        )
    raw = b"".join(chunks)
    nl = raw.find(b"\n")
    if rc != 0 or nl < 0 or got[0] > BODY_MAX:
        return None, None
    try:
        head = json.loads(raw[:nl].decode("utf-8"))
        body = raw[nl + 1 :]
        if head.get("encoding") == "gzip":
            body = _gunzip_bounded(body)
        if (
            head.get("mode") != "rows"
            or head.get("base") != meta["seq"]
            or head.get("user_version") != db.SCHEMA_VERSION
            or head.get("compact_epoch", "") != _own_epoch(cfg)  # compacted: one full pull
            or head.get("bytes") != len(body)
            or head.get("sha256") != hashlib.sha256(body).hexdigest()
        ):
            return None, None
        rows = [json.loads(line) for line in body.decode("utf-8").splitlines() if line]
    except (ValueError, AttributeError, UnicodeDecodeError, zlib.error):
        return None, None
    if not apply_rows(cfg, tmp, rows, head):
        return None, None
    extra = {
        "full_at": meta.get("full_at") or db._now(cfg),  # noqa: SLF001
        "inc_chain": int(meta.get("inc_chain") or 0) + 1,
        # what this pull cost, so an unexpectedly big one is explained by the replica itself
        "last_pull": {"mode": "rows", "bytes": got[0], "rows": _row_counts(rows)},
    }
    return {"seq": head["seq"], "now": head["now"], "sha256": None}, extra


def _gunzip_bounded(body: bytes) -> bytes:
    """Inflate a gzip reply, refusing more than BODY_MAX (a bomb is not a rows-since answer)."""
    d = zlib.decompressobj(31)
    out = d.decompress(body, BODY_MAX + 1)
    if len(out) > BODY_MAX or not d.eof:
        raise ValueError("rows-since reply: oversized or truncated gzip body")
    return out


def apply_rows(cfg: Config, tmp: str, rows: list[Any], head: dict[str, Any]) -> bool:
    """Copy the replica to `tmp`, apply `rows` there, accept only if it now EQUALS the primary."""
    _clone(db.replica_path(cfg), tmp)
    con = db._connect_rw(tmp)  # noqa: SLF001 -- the one writable open; here on a private copy
    con.execute("PRAGMA foreign_keys = OFF")  # rows arrive in table order, not parents first
    try:
        return _apply(con, rows, head, tmp)
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        return False
    finally:
        con.close()


def _apply(con: sqlite3.Connection, rows: list[Any], head: dict[str, Any], tmp: str) -> bool:
    plan: dict[str, Any] = head["tables"]
    if sorted(plan) != _tables(con):
        return False  # a table appeared or vanished: the schema moved
    con.execute("BEGIN IMMEDIATE")
    for t, lay in plan.items():
        if lay["whole"] and not lay.get("same"):
            con.execute(f'DELETE FROM "{t}"')  # noqa: S608
        if [c for c, _ in _cols(con, t)] != lay["cols"]:
            con.execute("ROLLBACK")
            return False
        if "keys" in lay:
            pk = [c for c, p in sorted(_cols(con, t), key=lambda x: x[1]) if p]
            keep = {tuple(k) for k in lay["keys"]}
            for r in con.execute(f'SELECT {", ".join(pk)} FROM "{t}"').fetchall():  # noqa: S608
                if tuple(r) not in keep:
                    where = " AND ".join(f"{c} = ?" for c in pk)
                    con.execute(f'DELETE FROM "{t}" WHERE {where}', tuple(r))  # noqa: S608
    for t, values in rows:
        marks = ",".join("?" * len(plan[t]["cols"]))
        con.execute(
            f'INSERT OR REPLACE INTO "{t}" VALUES ({marks})',  # noqa: S608
            [_dec(v) for v in values],
        )
    ok = all(
        digest(con, t, whole=lay["whole"], v=head.get("digest_v", 1))
        == (lay["count"], lay["digest"])
        for t, lay in plan.items()
    )
    seq = dict(con.execute("SELECT name, seq FROM sqlite_sequence").fetchall())
    ok = ok and seq == head["sequence"] and db._max_seq(con) == head["seq"]  # noqa: SLF001
    if not ok:
        con.execute("ROLLBACK")
        return False
    con.execute("COMMIT")
    with contextlib.suppress(OSError), open(tmp, "rb") as fh:
        os.fsync(fh.fileno())
    return True
