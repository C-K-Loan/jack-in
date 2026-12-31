"""`cct db compact`: the one-time single-copy compaction of the EXISTING bus/transcripts ops.

New ops already keep ONE copy of a bus/transcripts payload (the projection row) and a `_ref`
pointer in `ops.args` (db.compact_args, design: reviews/db-single-copy-design-20261121.md). This
rewrites the old ops into that same form, then VACUUMs. Nothing is deleted: every payload still
exists exactly once (bus: the bus row; transcripts: the current row, or the `prev` of the op that
replaced it), ops-archive files are untouched, and the whole thing is PROVEN lossless before it
commits: the fully resolved args of every op and every table row hash the same before and after.

Replicas: the ops rows of a by-seq table are not re-shipped (the pk digest cannot see an edit of
an old row), so the compaction stamps `meta.compact_epoch`; a replica whose own epoch differs does
one full pull (dbrows.fetch).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from typing import TYPE_CHECKING, Any

from . import db, dbrows
from .errors import failed, usage

if TYPE_CHECKING:
    import sqlite3

    from .config import Config

_TRANSCRIPT_REF = {db.REF_KEY: "transcripts"}


def _canon(doc: Any) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"))


def _key(rec: dict[str, Any]) -> tuple[str, str, str]:
    return (rec["host"], rec["engine"], rec["local_path"])


def resolved_hashes(con: sqlite3.Connection) -> dict[int, str]:
    """Hash, per op seq, of the FULLY RESOLVED args (pointers expanded), for every live op.

    Independent of `db.op_args` (which scans per op): one pass builds the lookups. A pointer whose
    record exists nowhere hashes as LOST (it stays LOST or the proof fails).
    """
    current = {int(s): b for s, b in con.execute("SELECT seq, body FROM transcripts")}
    prev: dict[int, Any] = {}
    for (raw,) in con.execute(
        "SELECT args FROM ops WHERE store = 'transcripts' AND args LIKE '%\"prev_seq\"%'"
    ):
        a = json.loads(raw)
        if isinstance(a.get("prev_seq"), int):
            prev[a["prev_seq"]] = a["prev"]
    out: dict[int, str] = {}
    for seq, args in con.execute("SELECT seq, args FROM ops ORDER BY seq").fetchall():
        a = json.loads(args)
        kind = a.get(db.REF_KEY)
        if kind == "bus":
            b = con.execute("SELECT body, source, offset FROM bus WHERE seq = ?", (seq,)).fetchone()
            a = None if b is None else {"body": b[0], "offset": b[2], "source": b[1]}
        elif kind == "transcripts":
            if seq in current:
                a = {"record": json.loads(current[seq])}
            else:
                a = {"record": prev[seq]} if seq in prev else None
        out[int(seq)] = hashlib.sha256(_canon("LOST" if a is None else a).encode()).hexdigest()
    return out


def _applied_transcripts(
    con: sqlite3.Connection, hashes_args: dict[int, Any]
) -> dict[tuple[str, str, str], list[tuple[int, dict[str, Any]]]]:
    """Applied transcripts ops per key, oldest first, each with its resolved record."""
    current = {int(s): b for s, b in con.execute("SELECT seq, body FROM transcripts")}
    prev: dict[int, Any] = {}
    rows = con.execute(
        "SELECT seq, args FROM ops WHERE store = 'transcripts' AND outcome = 'applied' ORDER BY seq"
    ).fetchall()
    for _s, raw in rows:
        a = json.loads(raw)
        if isinstance(a.get("prev_seq"), int):
            prev[a["prev_seq"]] = a["prev"]
    chains: dict[tuple[str, str, str], list[tuple[int, dict[str, Any]]]] = {}
    for seq, raw in rows:
        a = json.loads(raw)
        hashes_args[int(seq)] = a
        if a.get(db.REF_KEY):
            rec = json.loads(current[seq]) if seq in current else prev.get(seq)
        else:
            rec = a.get("record")
        if isinstance(rec, dict) and {"host", "engine", "local_path"} <= set(rec):
            chains.setdefault(_key(rec), []).append((int(seq), rec))
    return chains


def plan(con: sqlite3.Connection) -> tuple[dict[int, str], dict[str, int]]:
    """The new `ops.args` per op to rewrite, and the counts: {seq: json}, stats."""
    changes: dict[int, str] = {}
    old_len = new_len = 0
    stats = {"bus": 0, "transcripts": 0, "skipped_chains": 0}
    for seq, raw, body, source, offset in con.execute(
        "SELECT o.seq, o.args, b.body, b.source, b.offset FROM ops o JOIN bus b ON b.seq = o.seq "
        "WHERE o.store = 'bus' AND o.outcome = 'applied' AND o.args NOT LIKE '%\"_ref\"%'"
    ).fetchall():
        if json.loads(raw) == {"body": body, "offset": offset, "source": source}:
            new = json.dumps({db.REF_KEY: "bus"}, sort_keys=True)  # as db.compact_args writes it
            changes[int(seq)] = new
            old_len, new_len = old_len + len(raw), new_len + len(new)
            stats["bus"] += 1
    stored: dict[int, Any] = {}
    cur = {
        (h, e, p): int(s)
        for h, e, p, s in con.execute("SELECT host, engine, local_path, seq FROM transcripts")
    }
    for key, chain in _applied_transcripts(con, stored).items():
        if cur.get(key) != chain[-1][0]:
            stats["skipped_chains"] += 1  # the row is not this chain's last op: leave it alone
            continue
        row = json.loads(
            con.execute(
                "SELECT body FROM transcripts WHERE host = ? AND engine = ? AND local_path = ?",
                key,
            ).fetchone()[0]
        )
        if row != chain[-1][1]:
            stats["skipped_chains"] += 1
            continue
        for i, (seq, _rec) in enumerate(chain):
            old = stored[seq]
            if i == 0:
                new_args = dict(old) if old.get(db.REF_KEY) and "prev_seq" in old else None
                new_args = new_args or dict(_TRANSCRIPT_REF)
            else:
                new_args = {**_TRANSCRIPT_REF, "prev_seq": chain[i - 1][0], "prev": chain[i - 1][1]}
            if new_args == old:
                continue
            raw = json.dumps(old, sort_keys=True)
            new = json.dumps(new_args, sort_keys=True)
            changes[seq] = new
            old_len, new_len = old_len + len(raw), new_len + len(new)
            stats["transcripts"] += 1
    stats["args_bytes_before"], stats["args_bytes_after"] = old_len, new_len
    return changes, stats


_SKIP = ("ops", "meta")  # ops is proven separately; meta carries the epoch we stamp


def _proof_tables(con: sqlite3.Connection) -> list[str]:
    """Tables the proof covers.

    Not `_litestream_*` (litestream's own counter, bumped by its replicate process outside every
    lock of ours), not `ops`/`meta` (proven separately).
    """
    return [
        t
        for t in dbrows._tables(con)  # noqa: SLF001
        if t not in _SKIP and not t.startswith("_litestream")
    ]


def _row_hashes(con: sqlite3.Connection, t: str) -> set[bytes]:
    """A short hash of every row (every column), to tell 'gained rows' from 'lost or changed'."""
    return {
        hashlib.sha256(
            json.dumps([dbrows._enc(v) for v in r], separators=(",", ":")).encode()  # noqa: SLF001
        ).digest()[:16]
        for r in con.execute(f'SELECT * FROM "{t}"')  # noqa: S608
    }


def _ops_other(con: sqlite3.Connection, upto: int | None = None) -> tuple[int, str]:
    """Count and hash of every `ops` column except `args` (nothing but args may change)."""
    h = hashlib.sha256()
    n = 0
    for row in con.execute(
        "SELECT seq, op_id, store, op, writer, host, writer_t, applied_at, outcome, detail "
        "FROM ops WHERE seq <= ? ORDER BY seq",
        (upto if upto is not None else 1 << 62,),
    ):
        h.update(_canon(list(row)).encode())
        n += 1
    return n, h.hexdigest()


def snapshot_proof(con: sqlite3.Connection, upto: int | None = None) -> dict[str, Any]:
    """Everything that must be identical before and after (`upto`: only ops up to that seq)."""
    tables = _proof_tables(con)
    return {
        "top": db._max_seq(con),  # noqa: SLF001
        "resolved": {s: h for s, h in resolved_hashes(con).items() if upto is None or s <= upto},
        "tables": {t: dbrows.digest(con, t, whole=True) for t in tables},
        "rows": {t: _row_hashes(con, t) for t in tables},
        "ops_other": _ops_other(con, upto),
    }


def diff(before: dict[str, Any], after: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(differences, notes): EVERY differing table is reported, never just the first.

    A table that only GAINED rows (the primary took writes meanwhile; before is a subset of after)
    is a note, not a failure.
    """
    bad: list[str] = []
    notes: list[str] = []
    r0, r1 = before["resolved"], after["resolved"]
    wrong = [s for s in sorted(r0) if r1.get(s) != r0[s]]
    bad += [f"op {s}: resolved args differ" for s in wrong[:5]]
    if len(wrong) > 5:
        bad.append(f"... and {len(wrong) - 5} more ops differ")
    for t in sorted(before["tables"]):
        if before["tables"][t] == after["tables"].get(t):
            continue
        b, a = before["rows"][t], after["rows"].get(t, set())
        missing, gained = len(b - a), len(a - b)
        if missing:
            bad.append(f"table {t}: {missing} row(s) missing or changed, {gained} new")
        else:
            notes.append(f"table {t}: gained {gained} row(s) written during the run")
    if before["ops_other"] != after["ops_other"]:
        bad.append("an ops column other than args changed")
    return bad, notes


def _must_be_lossless(bad: list[str]) -> None:
    if bad:
        raise failed("cct db compact: NOT lossless, rolled back: " + "; ".join(bad))


def _backup(cfg: Config, src: str, root: str) -> str:
    """Step 0: a sqlite `.backup` (WAL-safe, not cp) that passes integrity_check, else abort."""
    need = os.path.getsize(src) * 2  # the file plus its WAL, with room
    base = os.path.join(root, f"pre-compact-{time.strftime('%Y%m%d', time.gmtime(db._now(cfg)))}")  # noqa: SLF001
    dest_dir, n = base, 1
    while os.path.exists(dest_dir):
        n += 1
        dest_dir = f"{base}-{n}"
    try:
        os.makedirs(dest_dir, mode=0o700)
        if shutil.disk_usage(dest_dir).free < need:
            raise failed(f"cct db compact: not enough free space in {dest_dir} for the backup")
        dest = os.path.join(dest_dir, "primary.sqlite")
        ok = db.backup_copy(src, dest)
    except OSError as e:
        raise failed(f"cct db compact: cannot write the backup under {root}: {e}") from None
    if ok != [("ok",)]:
        raise failed(f"cct db compact: the backup {dest} failed integrity_check: {ok[:3]}")
    return dest


def _after_vacuum_message(found: list[str], top0: int, top1: int, backup: str) -> str:
    """What the post-VACUUM proof found, and what restoring the backup would cost."""
    advice = (
        f"the primary took new writes during the run (seq {top0} -> {top1}) and restoring "
        f"{backup} would LOSE them: compare the listed tables against the backup read-only first "
        "(an in-place update of a row looks like a change)"
        if top1 > top0
        else f"no writes happened meanwhile: restoring {backup} loses nothing"
    )
    return (
        f"cct db compact: AFTER VACUUM the proof found differences: {'; '.join(found)} — {advice}"
    )


def _integrity(con: sqlite3.Connection) -> list[Any]:
    return con.execute("PRAGMA integrity_check").fetchall()


def _vacuum_and_prove(
    con: sqlite3.Connection, before: dict[str, Any]
) -> tuple[list[str], list[str], int]:
    """VACUUM, then the proof again on ONE read snapshot: (differences, notes, new top seq)."""
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.execute("VACUUM")
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    ok = _integrity(con)
    con.execute("BEGIN")  # the tables below describe ONE state even while writers go on
    after = snapshot_proof(con, upto=before["top"])
    con.execute("COMMIT")
    bad, notes = diff(before, after)
    if ok != [("ok",)]:
        bad.insert(0, "integrity_check failed after VACUUM")
    return bad, notes, int(after["top"])


def compact(cfg: Config, *, apply: bool = False, backup_root: str = "") -> dict[str, Any]:
    """Plan (always) and, with `apply`, rewrite + prove + commit + VACUUM. Primary only."""
    db._refuse_unless_primary(cfg, "compact")  # noqa: SLF001
    p = db.primary_path(cfg)
    if not os.path.isfile(p):
        raise failed(f"cct db compact: no primary at {p}")
    size = os.path.getsize(p)
    if not apply:
        ro = db._connect_ro(p, immutable=False)  # noqa: SLF001
        try:
            ro.execute("BEGIN")
            changes, stats = plan(ro)
            ro.execute("COMMIT")
        finally:
            ro.close()
        saved = stats["args_bytes_before"] - stats["args_bytes_after"]
        return {**stats, "ops": len(changes), "size": size, "projected_size": size - saved}
    if not backup_root:
        raise usage("cct db compact: --apply needs --backup-dir DIR (a full copy goes there first)")
    backup = _backup(cfg, p, backup_root)
    t0 = time.time()
    # the VACUUM shrinks the file under a running Litestream: pause it for the whole rewrite
    with db._litestream_paused(cfg, "compact"):  # noqa: SLF001
        con = db._connect_rw(p)  # noqa: SLF001
        try:
            db._migrate(con, cfg.host_label, db._now(cfg))  # noqa: SLF001
            con.row_factory = None
            con.execute("BEGIN IMMEDIATE")
            try:
                before = snapshot_proof(con)
                changes, stats = plan(con)
                con.executemany(
                    "UPDATE ops SET args = ? WHERE seq = ?", [(a, s) for s, a in changes.items()]
                )
                bad, _notes = diff(before, snapshot_proof(con))
                _must_be_lossless(bad)
                if changes:  # nothing rewritten, nothing for a replica to re-base on
                    con.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                        (db.EPOCH_KEY, str(db._now(cfg))),  # noqa: SLF001
                    )
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
            if lost := db.lost_versions(con, cfg):
                raise failed(f"cct db compact: doctor --refs reports lost versions {lost[:10]}")
            bad, notes, top = _vacuum_and_prove(con, before)
        finally:
            con.close()
    if bad:
        raise failed(_after_vacuum_message(bad + notes, before["top"], top, backup))
    return {
        **stats,
        "ops": len(changes),
        "size": size,
        "new_size": os.path.getsize(p),
        "backup": backup,
        "seconds": round(time.time() - t0, 1),
        "ops_checked": len(before["resolved"]),
        "notes": notes,
    }
