"""Phase 2 fleet reports: contract records, primary-side merges, history and guarded mirrors."""

from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import os
import sys
from typing import TYPE_CHECKING, Any

from . import db, dbalerts, dbq, fleetreport, legacy
from .errors import CctError, failed, usage
from .jsonio import read_json, write_json_atomic
from .procutil import sha256_file as _sha_file

if TYPE_CHECKING:
    import sqlite3

    from .config import Config

STORE = "fleet_reports"
_FIELDS = {
    "roadmap": {
        "item",
        "state",
        "note",
        "eta",
        "why",
        "task",
        "since",
        "checked",
        "answer_type",
        "agent",
    },
    "lanes": {"lane", "agents", "doing", "since"},
    "needs_human": {
        "item",
        "why",
        "since",
        "checked",
        "blocks",
        "task",
        "answer_type",
        "agent",
        "recommendation",
    },
}
_HEAD = {"v", "fleet", "manager", "host", "ts", "cooking", "updated_by", *_FIELDS}
_PATCH = {
    "cooking",
    "roadmap",
    "roadmap_done",
    "roadmap_drop",
    "roadmap_extra",
    "lanes",
    "lane_done",
    "lane_extra",
    "needs",
    "needs_done",
    "needs_extra",
    "needs_check",
    "roadmap_check",
    "fresh",
    "updated_by",
    "asker",
}


def _check_rows(rep: dict[str, Any]) -> list[str]:
    """Check section and field types and list unsupported nested keys."""
    unknown: list[str] = []
    for section, fields in _FIELDS.items():
        rows = rep.get(section, [])
        if not isinstance(rows, list):
            raise usage(f"cct fleet-report import: {section} must be an array")
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                raise usage(f"cct fleet-report import: {section}[{i}] must be an object")
            unknown.extend(f"{section}[{i}].{k}" for k in row.keys() - fields)
            for k, value in row.items():
                if k == "agents":
                    if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
                        raise usage("cct fleet-report import: agents must be an array of strings")
                elif not isinstance(value, str):
                    raise usage(f"cct fleet-report import: {section}[{i}].{k} must be a string")
    return unknown


def check_record(rep: Any) -> None:
    """Carry top-level extensions; refuse malformed known fields and unsupported row keys."""
    if not isinstance(rep, dict):
        raise usage("cct fleet-report import: report must be an object")
    rep = legacy.read_report(dict(rep))  # a copy: the stored text stays verbatim
    unknown = _check_rows(rep)
    if unknown:
        raise usage(
            "cct fleet-report import: unsupported keys (refusing data loss): "
            + ", ".join(sorted(unknown))
        )
    for key in ("fleet", "manager", "host", "ts", "cooking"):
        if key in rep and not isinstance(rep[key], str):
            raise usage(f"cct fleet-report import: {key} must be a string")
    problems = fleetreport.validate(rep)
    if not isinstance(rep.get("v"), int) or isinstance(rep.get("v"), bool):
        problems.append("v must be integer 1")
    if rep.get("fleet") in (".", ".."):
        problems.append("fleet cannot be . or ..")
    if problems:
        raise usage("cct fleet-report import: refused — " + "; ".join(problems))


def _save(con: sqlite3.Connection, op: dict[str, Any], body: str) -> str:
    # _apply_one reserves the audit row BEFORE invoking the handler. Both data rows and the
    # audit outcome commit together; the handler's SAVEPOINT rolls back data on refusal.
    seq = con.execute("SELECT seq FROM ops WHERE op_id = ?", (op["op_id"],)).fetchone()[0]
    rep = json.loads(body)
    fields = (rep["fleet"], body, rep["manager"], rep.get("host", ""), rep["ts"], seq)
    con.execute(
        "INSERT INTO fleet_reports(fleet, body, manager, host, ts, seq) VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(fleet) DO UPDATE SET body = excluded.body, manager = excluded.manager, "
        "host = excluded.host, ts = excluded.ts, seq = excluded.seq",
        fields,
    )
    con.execute(
        "INSERT INTO fleet_report_history(fleet, body, manager, host, ts, seq) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        fields,
    )
    return db.APPLIED


def apply_import(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    """Keep imported JSON text verbatim; an exact re-import is a noop, not new history."""
    args = op["args"]
    try:
        if set(args) != {"fleet", "body"} or not isinstance(args["body"], str):
            raise usage("fleet report import needs fleet and body")
        rep = json.loads(args["body"])
        check_record(rep)
        if rep["fleet"] != args["fleet"]:
            raise usage("fleet report filename/key must match body.fleet")
    except (CctError, ValueError) as e:
        raise db.RefusedError(str(e)) from None
    row = con.execute("SELECT body FROM fleet_reports WHERE fleet = ?", (args["fleet"],)).fetchone()
    if row and json.loads(row["body"]) == rep:
        return db.NOOP
    return _save(con, op, args["body"])


def apply_set(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    """Merge intent against the CURRENT primary row, never a client snapshot."""
    args = op["args"]
    try:
        if set(args) != {"fleet", "manager", "host", "ts", "patch"}:
            raise usage("fleet report set needs fleet, manager, host, ts and patch")
        patch = args["patch"]
        if not isinstance(patch, dict) or patch.keys() - _PATCH:
            raise usage("unsupported fleet report patch")
        # Validate metadata before binding a possibly malformed fleet key to SQLite.
        check_record({"v": 1, **{k: args[k] for k in ("fleet", "manager", "host", "ts")}})
        row = con.execute(
            "SELECT body FROM fleet_reports WHERE fleet = ?", (args["fleet"],)
        ).fetchone()
        rep, _warnings = fleetreport.compose(
            legacy.read_report(json.loads(row["body"])) if row else {},
            args["fleet"],
            args["manager"],
            args["host"],
            args["ts"],
            **patch,
        )
        check_record(rep)
    except (CctError, TypeError, ValueError, KeyError, AttributeError) as e:
        raise db.RefusedError(f"invalid fleet report: {e}") from None
    return _save(con, op, json.dumps(rep, indent=2))


def show(cfg: Config, fleet: str) -> dict[str, Any] | None:
    """Read the local replica (the primary is read-only); never consult a hand-edited mirror."""
    con = db.open_read(cfg)
    try:
        if con.execute("PRAGMA user_version").fetchone()[0] < 3:
            raise usage("cct fleet-report: schema 3 required — migrate primary and cct db pull")
        row = con.execute("SELECT body FROM fleet_reports WHERE fleet = ?", (fleet,)).fetchone()
    finally:
        con.close()
    note = db.stale_note(cfg)
    if note:
        print(note, file=sys.stderr)
    return legacy.read_report(json.loads(row["body"])) if row else None


def set_report(
    cfg: Config, fleet: str, manager: str, host: str, ts: str, patch: dict[str, Any]
) -> tuple[str, dict[str, Any], list[str]]:
    """Ship one semantic set op through the journal; only report success after apply."""
    from . import orgs

    args = {"fleet": fleet, "manager": manager, "host": host, "ts": ts, "patch": patch}
    op = db.make_op(cfg, STORE, "set", args, writer=dbq.writer_label(cfg))
    orgs.write_ops(cfg, "fleet-report set", [op])
    try:
        rep = _applied_report(cfg, op["op_id"])
    except CctError as e:
        raise failed(
            f"cct fleet-report: applied on primary; local verification failed: {e}"
        ) from None
    if rep is None and not db.is_primary(cfg):
        # Once history exceeds the inline snapshot limit, refresh after this write.
        # This is the write path's extra hop; ordinary reads never perform it.
        try:
            db.pull(cfg)
        except CctError as e:
            raise failed(
                f"cct fleet-report: applied on primary; replica refresh failed: {e}"
            ) from None
        rep = _applied_report(cfg, op["op_id"])
    if rep is None:
        raise failed("cct fleet-report: applied; local replica needs `cct db pull` to verify")
    return fleetreport.report_path(cfg, fleet), rep, []


def _applied_report(cfg: Config, op_id: str) -> dict[str, Any] | None:
    """Read the exact committed version even if another host updated the current row."""
    con = db.open_read(cfg)
    try:
        if con.execute("PRAGMA user_version").fetchone()[0] < 3:
            return None
        row = con.execute(
            "SELECT h.body FROM fleet_report_history h JOIN ops o ON o.seq = h.seq "
            "WHERE o.op_id = ?",
            (op_id,),
        ).fetchone()
        return legacy.read_report(json.loads(row["body"])) if row else None
    finally:
        con.close()


def import_files(cfg: Config, argv: list[str]) -> int:
    """Default to preview; --apply imports every checked file as one atomic batch."""
    from . import orgs

    db.require_enabled(cfg, "fleet-report import", STORE)
    opts = {a for a in argv if a.startswith("--")}
    paths = [a for a in argv if not a.startswith("--")]
    if opts - {"--dry-run", "--apply"} or len(paths) > 1 or opts == {"--dry-run", "--apply"}:
        raise usage("usage: cct fleet-report import [<directory>|<file>] [--dry-run|--apply]")
    source = paths[0] if paths else cfg.fleet_report_dir
    files = sorted(glob.glob(os.path.join(source, "*.json"))) if os.path.isdir(source) else [source]
    ops = []
    for path in files:
        try:
            with open(path, encoding="utf-8") as fh:
                body = fh.read()
            rep = json.loads(body)
        except (OSError, ValueError) as e:
            raise usage(f"cct fleet-report import: cannot read {path}: {e}") from None
        check_record(rep)
        fleet = os.path.basename(path)[:-5]
        if not path.endswith(".json") or rep["fleet"] != fleet:
            raise usage(f"cct fleet-report import: filename must match body.fleet: {path}")
        for key in sorted(rep.keys() - _HEAD):
            print(f"cct fleet-report import: NOTE {path}: carried verbatim: {key}", file=sys.stderr)
        ops.append(
            db.make_op(
                cfg, STORE, "import", {"fleet": fleet, "body": body}, writer=dbq.writer_label(cfg)
            )
        )
    if "--apply" not in opts:
        for op in ops:
            print(f"  import {op['args']['fleet']}")
        print(
            f"cct fleet-report import: dry run — {len(ops)} report(s), "
            "nothing written; use --apply",
            file=sys.stderr,
        )
        return 0
    fleetreport.refuse_import(cfg, [op["args"]["fleet"] for op in ops])
    results = orgs.write_ops(cfg, "fleet-report import", ops, atomic=True)
    _refresh_import_mirror(cfg, results)
    print(
        f"cct fleet-report import: {sum(r['outcome'] == db.APPLIED for r in results)} applied",
        file=sys.stderr,
    )
    return 0


def _refresh_import_mirror(cfg: Config, results: list[dict[str, Any]]) -> None:
    """Let a script read its just-imported mirror when the DB exceeds the inline limit."""
    if not results or db.is_primary(cfg):
        return
    seq = max(r["seq"] for r in results)
    if int(db.replica_meta(cfg).get("seq") or 0) >= seq:
        return
    try:
        db.pull(cfg)
    except CctError as e:
        raise failed(
            f"cct fleet-report import: applied on primary; mirror refresh failed: {e}"
        ) from None


def export(
    cfg: Config, meta: dict[str, Any], *, force: bool = False, out: Any | None = None
) -> None:
    """Export legacy-shaped report files with the orgs hand-edit guard, one hash per card."""
    out = sys.stderr if out is None else out
    con = db.open_read(cfg)
    try:
        if con.execute("PRAGMA user_version").fetchone()[0] < 3:
            return
        rows = con.execute("SELECT fleet, body FROM fleet_reports ORDER BY fleet").fetchall()
    finally:
        con.close()
    mirrors = meta.setdefault("mirrors", {})
    for row in rows:
        path = fleetreport.report_path(cfg, row["fleet"])
        key = f"fleet-reports/{row['fleet']}.json"
        rep = json.loads(row["body"])
        sha = hashlib.sha256(json.dumps(rep, indent=2).encode()).hexdigest()
        current = _sha_file(path)
        if current == sha:
            mirrors[key] = sha
            dbalerts.mirror(cfg, path, None)
            continue
        ours = db.mirror_is_ours(meta, key, current)
        edited = current is not None and not ours and read_json(path) != rep
        if edited and not force:
            write_json_atomic(path + ".db-export", rep, indent=2)
            print(
                f"cct db: {path} mirror-diverged — NOT overwritten; adopt with "
                f"`cct fleet-report import {path} --apply` or `cct db pull --force-mirror`",
                file=out,
            )
            dbalerts.mirror(cfg, path, current)
            continue
        if edited:
            db.keep_aside(path, out)
        db.mirror_stamp(cfg, meta, key, sha, current if ours else None)
        write_json_atomic(path, rep, indent=2)
        dbalerts.mirror(cfg, path, None)
        with contextlib.suppress(OSError):
            os.unlink(path + ".db-export")


def diverged(cfg: Config) -> list[str]:
    """Persistent status findings, including edits made while the store was switched off."""
    meta = db.replica_meta(cfg)
    return [
        key
        for key in (meta.get("mirrors") or {})
        if key.startswith("fleet-reports/")
        and (cur := _sha_file(os.path.join(cfg.fleet_report_dir, key.split("/", 1)[1]))) is not None
        and not db.mirror_is_ours(meta, key, cur)
    ]
