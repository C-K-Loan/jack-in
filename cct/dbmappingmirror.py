"""Project committed mapping receipts onto the owner's existing identity files."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import sys
from typing import TYPE_CHECKING, Any

from . import db, dbmappings, ids, journal, mapping
from .errors import CctError
from .jsonio import locked, move_aside, read_json, write_json_atomic

if TYPE_CHECKING:
    from .config import Config


def _state_path(cfg: Config) -> str:
    return os.path.join(cfg.db_dir, "mappings-local.json")


def _state(cfg: Config) -> dict[str, Any]:
    return read_json(_state_path(cfg)) or {"mirrors": {}, "staged": {}}


def _receipts_path(cfg: Config) -> str:
    return os.path.join(cfg.db_dir, "mappings-receipts.json")


def receipts(cfg: Config) -> dict[str, dict[str, Any]]:
    """Return the owner-local receipts that may be newer than the replica."""
    return dict(read_json(_receipts_path(cfg)) or {})


def _digest(doc: Any) -> str:
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


def _paths(cfg: Config, cid: str, name: str, archived: bool) -> tuple[str, str]:
    root = mapping.archive_config(cfg) if archived else cfg
    return ids.record_path(root, cid), mapping.path(root, name)


def _docs(record: dict[str, Any], mirror: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    # A journal sequence belongs to the local generation. It cannot detect a body edit.
    return (
        {k: v for k, v in record.items() if k != "journal_seq"},
        {k: v for k, v in mirror.items() if k != "journal_seq"},
    )


def _hash(doc: Any) -> str:
    if isinstance(doc, dict):
        doc = {k: v for k, v in doc.items() if k != "journal_seq"}
    return _digest(doc)


def _legacy(cfg: Config, rec: dict[str, Any], *, fallback: str) -> dict[str, Any]:
    return mapping._hydrate_parent(cfg, ids.to_legacy(rec), fallback)  # noqa: SLF001


def _journal_args(
    cfg: Config, receipt: dict[str, Any], rec: dict[str, Any], old: str, *, recovering: bool
) -> dict[str, Any]:
    cid, seq = rec["cct_uuid"], receipt["seq"]
    extra: dict[str, Any] = {"db_seq": seq}
    if recovering:
        for event in reversed(journal.read_events(cfg)):
            if (
                event.get("db_seq") == seq
                and event.get("cct_uuid") == cid
                and event.get("post_image") == rec
            ):
                extra["journal_seq"] = int(event["seq"])
                break
    if receipt["journal_op"] == "rename":
        extra.update(old_name=old or rec["former_name"], new_name=rec["name"])
    return extra


def _project(
    cfg: Config, state: dict[str, Any], receipt: dict[str, Any], *, force: bool, out: Any
) -> bool:
    rec = receipt["body"]
    cid, name, seq = rec["cct_uuid"], rec["name"], receipt["seq"]
    archived = mapping.is_archived(rec)
    rp, lp = _paths(cfg, cid, name, archived)
    prev = state["mirrors"].get(cid, {})
    old = _paths(cfg, cid, prev["name"], prev["archived"]) if prev else (rp, lp)
    raw = read_json(lp)
    fallback = str((raw or {}).get("parent") or "") if isinstance(raw, dict) else ""
    rec, legacy = _docs(rec, _legacy(cfg, rec, fallback=fallback))
    old_rp, old_lp = old
    have = {old_rp: prev.get("identity", ""), old_lp: prev.get("legacy", "")}
    want = {rp: _hash(rec), lp: _hash(legacy)}
    staged = state["staged"].get(cid, {})
    checked = set(have) | set(want) | set(staged.get("hashes", {}))
    retired = set()
    for p in checked:
        if not os.path.lexists(p):
            continue
        current = read_json(p)
        other_id = isinstance(current, dict) and current.get("cct_uuid") not in (None, cid)
        if p not in want and other_id:
            # A later rename/spawn already claimed a retired path.
            continue
        permitted = {have.get(p), want.get(p), *staged.get("hashes", {}).get(p, [])}
        if other_id or (not force and _hash(current) not in permitted):
            print(f"cct mappings: mirror edited at {p}; review before export", file=out)
            return False
        if p not in want:
            retired.add(p)
    # On a matching import, establish the baseline without restamping the identity journal.
    unchanged = all(os.path.isfile(p) and _hash(read_json(p)) == h for p, h in want.items())
    if not unchanged or retired:
        hashes = {
            p: sorted({*staged.get("hashes", {}).get(p, []), *(h for h in (want.get(p),) if h)})
            for p in checked
        }
        state["staged"][cid] = {"seq": seq, "hashes": hashes}
        write_json_atomic(_state_path(cfg), state)
        root = mapping.archive_config(cfg) if archived else cfg
        extra = _journal_args(
            cfg, receipt, rec, str(prev.get("name") or ""), recovering=staged.get("seq") == seq
        )
        for p in want:  # forced: the DB row wins, and the file it replaces is kept
            if ids.record_problem(p):
                print(f"cct mappings: unreadable mirror moved to {move_aside(p)}", file=out)
        op = journal.store_op(receipt["journal_op"])  # a newer primary may name an op we lack
        mapping._journal_write(root, rec, cid, op, **extra)  # noqa: SLF001
        write_json_atomic(lp, legacy)
        mapping._crash(cfg, "mirror")  # noqa: SLF001 — shared WAL crash seam
        for p in retired:
            if ids.record_problem(p):
                print(f"cct mappings: unreadable old mirror moved to {move_aside(p)}", file=out)
                continue
            with contextlib.suppress(FileNotFoundError):
                os.unlink(p)
        if retired:
            ids.rebuild_index(mapping.archive_config(cfg) if prev.get("archived") else cfg)
    state["mirrors"][cid] = {
        "name": name,
        "archived": archived,
        "identity": want[rp],
        "legacy": want[lp],
    }
    state["staged"].pop(cid, None)
    return True


def _accept(
    cfg: Config, ops: list[dict[str, Any]], results: list[dict[str, Any]], *, out: Any | None = None
) -> None:
    """Persist write-through post-images before the queue closes, independent of snapshot size."""
    out = sys.stderr if out is None else out
    wanted = {o["op_id"] for o in ops if o["store"] == dbmappings.STORE and o["op"] != "import"}
    rows = [
        json.loads(r["detail"])
        for r in results
        if r["op_id"] in wanted and r.get("first_outcome", r["outcome"]) != db.REFUSED
    ]
    rows = [
        row
        for receipt in rows
        for row in receipt.get("rows", [receipt])
        if row["host"] == cfg.host_label
    ]
    if not rows:
        return
    with locked(_state_path(cfg)):
        state = _state(cfg)
        _, current = dbmappings.read_rows(cfg, identities=[r["body"]["cct_uuid"] for r in rows])
        rows = [
            row
            for row in rows
            if row["seq"] >= current.get(row["body"]["cct_uuid"], {}).get("seq", 0)
        ]
        if rows and not db.is_primary(cfg):
            pending = receipts(cfg)
            pending.update({row["body"]["cct_uuid"]: row for row in rows})
            write_json_atomic(_receipts_path(cfg), pending)
        for row in rows:
            _project(cfg, state, row, force=False, out=out)
        if rows:
            write_json_atomic(_state_path(cfg), state)


def accept(
    cfg: Config, ops: list[dict[str, Any]], results: list[dict[str, Any]], *, out: Any = None
) -> None:
    """Projection I/O cannot turn a confirmed primary commit into a failed hop."""
    try:
        _accept(cfg, ops, results, out=out or sys.stderr)
    except (CctError, OSError, sqlite3.Error) as e:
        print(
            f"cct mappings: committed; mirror projection needs repair: {e}", file=out or sys.stderr
        )


def export(cfg: Config, *, force: bool = False, out: Any | None = None) -> bool:
    """Pull/export all rows for this owner, retaining receipts newer than this snapshot."""
    out = sys.stderr if out is None else out
    with locked(_state_path(cfg)):
        state = _state(cfg)
        seq, rows = dbmappings.read_rows(cfg)
        outcomes = [
            _project(cfg, state, row, force=force, out=out)
            for row in sorted(rows.values(), key=lambda r: r["seq"])
        ]
        pending = receipts(cfg)
        keep = {c: r for c, r in pending.items() if r["seq"] > seq}
        if keep != pending:
            write_json_atomic(_receipts_path(cfg), keep)
        write_json_atomic(_state_path(cfg), state)
        missing = state["mirrors"].keys() - rows.keys()
        if missing:
            print(
                f"cct mappings: {len(missing)} mirrored identities are absent from this snapshot; "
                "the files need review before rollback",
                file=out,
            )
        return not missing and all(outcomes)


def baseline(cfg: Config, rows: list[tuple[dict[str, Any], dict[str, Any]]]) -> None:
    """Record the exact local source bodies explicitly adopted by a successful import."""
    with locked(_state_path(cfg)):
        state = _state(cfg)
        for rec, legacy in rows:
            cid = rec["cct_uuid"]
            state["mirrors"].setdefault(
                cid,
                {
                    "name": rec["name"],
                    "archived": mapping.is_archived(rec),
                    "identity": _hash(rec),
                    "legacy": _hash(legacy),
                },
            )
        write_json_atomic(_state_path(cfg), state)
