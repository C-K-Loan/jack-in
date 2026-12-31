"""Preview and backfill existing active and archived v2 mapping pairs."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import db, dbconflicts, dbmappingmirror, dbmappings, dbq, ids, mapping, schema
from .errors import usage
from .jsonio import read_json

if TYPE_CHECKING:
    from .config import Config

_IMPORT = "cct db import-mappings"


def _source_pair(
    cfg: Config, path: Path, *, archived: bool, out: Any
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    raw = read_json(str(path))
    try:
        record = dbmappings.valid_record(raw)
    except db.RefusedError as e:
        raise usage(f"{_IMPORT}: {path}: {e}") from None
    cid, name = record["cct_uuid"], record["name"]
    if cid != path.stem or mapping.is_archived(record) != archived:
        raise usage(f"{_IMPORT}: {path}: filename or archive directory disagrees with record")
    legacy_path = mapping.path(cfg, name)
    legacy = read_json(legacy_path)
    if not isinstance(legacy, dict):
        raise usage(f"{_IMPORT}: {legacy_path}: missing or unreadable mirror; reconcile the pair")
    schema.check(legacy, "mapping")
    if legacy.get("cct_uuid") != cid:
        raise usage(f"{_IMPORT}: {legacy_path}: legacy cct_uuid disagrees with {path.name}")
    view = ids.to_legacy(record)
    riders = {
        k: v
        for k, v in legacy.items()
        if k not in ids.V2_FIELD_ORDER
        and k not in record
        and k not in {"tmux_name", "uuid", "parent", "journal_seq"}
        and (k not in view or view[k] != v)
    }
    record.update(riders)
    try:
        record = dbmappings.valid_record(record)
    except db.RefusedError as e:
        raise usage(f"{_IMPORT}: {legacy_path}: {e}") from None
    drift = sorted(
        k
        for k in set(view) | set(legacy)
        if k not in {"parent", "journal_seq", "schema"}
        and k not in riders
        and view.get(k) != legacy.get(k)
    )
    if drift:
        print(f"  NOTE {name}: project v2 fields into the mirror: {', '.join(drift)}", file=out)
    if riders:
        print(
            f"  NOTE {name}: carried legacy fields verbatim: {', '.join(sorted(riders))}", file=out
        )
    return record, raw, legacy


def _pairs(cfg: Config, *, out: Any) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
    found = []
    seen: set[str] = set()
    for archived, root in ((False, cfg), (True, mapping.archive_config(cfg))):
        source = Path(ids.ids_dir(root))
        legacy = set(Path(root.map_dir).glob("*.json"))
        for p in sorted(source.glob("*.json")):
            if p.name == "names.idx.json":
                continue
            rec, raw, mirror = _source_pair(root, p, archived=archived, out=out)
            cid = rec["cct_uuid"]
            if cid in seen:
                raise usage(f"{_IMPORT}: duplicate cct_uuid {cid} in {p}")
            seen.add(cid)
            legacy.discard(Path(mapping.path(root, rec["name"])))
            found.append((rec, raw, mirror))
        if legacy:
            raise usage(f"{_IMPORT}: mapping has no v2 pair: {min(legacy)}; reconcile first")
    return found


def _report_conflicts(
    cfg: Config,
    owner: str,
    pairs: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
    preview: list[dict[str, Any]],
    out: Any,
) -> None:
    with contextlib.ExitStack() as stack:
        con = db.open_local(cfg)
        if con is not None:
            stack.callback(con.close)
        for (rec, _raw, mirror), result in zip(pairs, preview):
            rows = []
            if con is not None and int(con.execute("PRAGMA user_version").fetchone()[0]) >= 8:
                rows = con.execute(
                    "SELECT host, body FROM mappings WHERE cct_uuid = ? OR name = ? "
                    "OR (host = ? AND engine_uuid = ? AND engine_uuid != '')",
                    (rec["cct_uuid"], rec["name"], owner, rec["engine_uuid"]),
                ).fetchall()
            if result["outcome"] == db.REFUSED and not rows:
                dbconflicts.report(f"{owner}:{rec['name']} ({rec['cct_uuid']})", rec, {}, out)
            for row in rows:
                prior = json.loads(row["body"])
                if result["outcome"] != db.REFUSED and prior["cct_uuid"] != rec["cct_uuid"]:
                    continue  # an archived name reservation is not drift in this new identity
                if result["outcome"] == db.REFUSED and owner != row["host"]:
                    dbconflicts.report(
                        f"ownership {rec['cct_uuid']}",
                        {"owner": owner},
                        {"owner": row["host"]},
                        out,
                    )
                view = ids.to_legacy(prior)
                left = {
                    k: v for k, v in mirror.items() if k not in {"journal_seq", "schema", "parent"}
                }
                right = {
                    k: v for k, v in view.items() if k not in {"journal_seq", "schema", "parent"}
                }
                if not dbconflicts.same(left, right):
                    label = (
                        f"{owner}:{rec['name']} ({rec['cct_uuid']}) vs "
                        f"{row['host']}:{prior['name']} ({prior['cct_uuid']})"
                    )
                    dbconflicts.report(
                        label,
                        left,
                        right,
                        out,
                        verdict="REFUSED" if result["outcome"] == db.REFUSED else "MIRROR DRIFT",
                    )
                if result["outcome"] == db.REFUSED and not dbconflicts.same(rec, prior):
                    dbconflicts.report(f"v2 {rec['cct_uuid']}", rec, prior, out)


def run(
    cfg: Config, directory: str = "", owner: str = "", *, apply: bool = False, out: Any = None
) -> int:
    """Import from a local owner directory or a staged copy on the primary."""
    out = out or sys.stdout
    owner = owner or cfg.host_label
    if owner != cfg.host_label and (not directory or not db.is_primary(cfg)):
        raise usage(f"{_IMPORT}: another owner requires a staged directory on the primary")
    try:
        dbmappings.component(owner, "owner host")
    except db.RefusedError as e:
        raise usage(f"{_IMPORT}: {e}") from None
    source = replace(cfg, map_dir=directory) if directory else cfg
    if not os.path.isdir(source.map_dir):
        raise usage(f"{_IMPORT}: no mapping directory at {source.map_dir}")
    pairs = _pairs(source, out=out)
    op = db.make_op(
        cfg,
        dbmappings.STORE,
        "import",
        {"bodies": [rec for rec, _, _ in pairs], "owner": owner},
        writer=dbq.writer_label(cfg),
    )
    # Per-record preview exposes every refusal (the committed batch remains atomic).
    singles = [
        dict(op, op_id=str(uuid.uuid4()), args={"bodies": [rec], "owner": owner})
        for rec, _, _ in pairs
    ]
    preview = db.preflight(cfg, singles, bootstrap=False) if pairs else []
    refusals = [r["detail"] for r in preview if r["outcome"] == db.REFUSED]
    _report_conflicts(cfg, owner, pairs, preview, out)
    if refusals:
        raise usage(f"{_IMPORT}: " + "; ".join(refusals))
    archived = sum(mapping.is_archived(rec) for rec, _, _ in pairs)
    mode = "dry run; no changes" if not apply else "apply"
    print(
        f"{_IMPORT}: {owner}: {len(pairs) - archived} active, {archived} archived ({mode})",
        file=out,
    )
    if apply:
        db.require_enabled(cfg, "db import-mappings", dbmappings.STORE)
        if pairs and any(r["outcome"] != db.NOOP for r in preview):
            receipt = dbmappings.send(cfg, op)
            print(f"{_IMPORT}: committed {receipt['imported']} new record(s)", file=out)
        if owner == cfg.host_label and os.path.realpath(source.map_dir) == os.path.realpath(
            cfg.map_dir
        ):
            dbmappingmirror.baseline(cfg, [(raw, mirror) for _, raw, mirror in pairs])
    return 0
