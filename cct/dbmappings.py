"""Primary-side identity mutations and the owner-scoped mapping facade."""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING, Any

from . import db, ids, journal, mapping, schema
from .errors import EXIT_FAILED, EXIT_QUEUED, CctError, NoMappingError, failed

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Sequence

    from .config import Config

STORE = "mappings"
VERSION = 8
_TEXT = {
    "engine",
    "engine_uuid",
    "cwd",
    "model",
    "account",
    "fleet",
    "project",
    "resume_status",
    "effort",
    "topic",
    "parent_cct_uuid",
    "former_name",
    "forked_from",
    "spawned_by",
}
_SPAWN_TEXT = {
    "engine_cmd",
    "cwd",
    "uuid",
    "engine",
    "resume_status",
    "model",
    "effort",
    "project",
    "fleet",
    "parent",
    "topic",
    "parent_cct_uuid",
    "forked_from",
    "spawned_by",
}
_SPAWN_BOOLS = {"is_branch", "mcp", "pty"}
_REGISTER_FIELDS = {"cwd", "uuid", "engine", "project", "fleet", "working_on", "kind"}
_BRANCH_FIELDS = {"is_branch", "topic", "parent_cct_uuid", "forked_from", "fork_rows"}
_IDENTITY_FIELDS = {
    "schema",
    "name",
    "tmux_name",
    "cct_uuid",
    "renamed_at",
    "former_name",
    "journal_seq",
    "engine_uuid",
    "archive",
    "archive_history",
}


def enabled(cfg: Config) -> bool:
    """Check the per-store kill switch."""
    return db.enabled(cfg, STORE)


class MappingRefusedError(CctError):
    """A confirmed primary refusal of a mapping intent."""


def component(v: Any, key: str) -> str:
    """Validate a stored identity or name before it reaches a file path."""
    if not isinstance(v, str) or v in ("", ".", "..") or "/" in v or "\0" in v:
        raise db.RefusedError(f"{key} must be one nonempty filename component")
    return v


def _strings(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def valid_record(rec: Any) -> dict[str, Any]:
    """Validate the v2 body while preserving additive fields."""
    if not isinstance(rec, dict) or rec.get("schema") != schema.KNOWN["identity"]:
        raise db.RefusedError("record must be an identity v2 object")
    if component(rec.get("cct_uuid"), "cct_uuid") == "names.idx":
        raise db.RefusedError("cct_uuid conflicts with the identity name index")
    component(rec.get("name"), "name")
    _check_fields(rec)
    _check_archive(rec)
    try:
        json.dumps(rec, allow_nan=False)
    except ValueError as e:
        raise db.RefusedError(f"invalid JSON value in mapping body: {e}") from None
    return {k: v for k, v in rec.items() if k != "journal_seq"}


def _check_fields(rec: dict[str, Any]) -> None:
    for key in _TEXT:
        if key in rec and not isinstance(rec[key], str):
            raise db.RefusedError(f"{key} must be a string")
    missing = set(ids.V2_FIELD_ORDER) - rec.keys()
    if missing:
        raise db.RefusedError(f"record needs {', '.join(sorted(missing))}")
    if {"tmux_name", "uuid"} & rec.keys():
        raise db.RefusedError("identity body contains a legacy alias")
    for key in ("started_at", "renamed_at", "fork_rows"):
        if key in rec and type(rec[key]) is not int:
            raise db.RefusedError(f"{key} must be an integer")
    for key in ("mcp", "pty", "is_branch", "broken"):
        if key in rec and not isinstance(rec[key], bool):
            raise db.RefusedError(f"{key} must be a boolean")
    if not _strings(rec.get("tags", [])):
        raise db.RefusedError("tags must be a list of strings")


def _check_archive(rec: dict[str, Any]) -> None:
    audit = rec.get("archive")
    if "archive" in rec and (
        not isinstance(audit, dict) or audit.get("state") not in ("active", "archived")
    ):
        raise db.RefusedError("archive needs an active or archived state")
    history = rec.get("archive_history", [])
    if not isinstance(history, list) or not all(isinstance(x, dict) for x in history):
        raise db.RefusedError("archive_history must be a list of objects")


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "body": json.loads(row["body"]),
        "host": row["host"],
        "seq": row["seq"],
        "journal_op": row["journal_op"],
    }


def _row(con: sqlite3.Connection, cid: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = con.execute(
        "SELECT * FROM mappings WHERE cct_uuid = ?", (cid,)
    ).fetchone()
    return row


def _paneless(row: sqlite3.Row) -> bool:
    from . import headless

    return headless.is_headless(json.loads(row["body"]))


def _refuse_reserved(con: sqlite3.Connection, name: str) -> None:
    """A retired pane-less name is reserved on EVERY host (a client sees only its own rows)."""
    rows = con.execute(
        "SELECT host, body FROM mappings WHERE name = ? AND archived = 1", (name,)
    ).fetchall()
    host = next((r["host"] for r in rows if _paneless(r)), None)
    if host is not None:
        raise db.RefusedError(
            f"{name!r} is the retired name of a registered pane-less identity on {host}; only the "
            "human may take it back there (cct unarchive, or cct register --headless)"
        )


def _claims(
    con: sqlite3.Connection, rec: dict[str, Any], host: str, *, allow_reserved: bool
) -> None:
    from . import headless

    archived = mapping.is_archived(rec)
    if not archived and not headless.is_headless(rec):
        held = _row(con, rec["cct_uuid"])
        if held is None or held["archived"] or held["name"] != rec["name"]:
            _refuse_reserved(con, rec["name"])  # spawn, rename, unarchive, import: a new claim
    conflict = con.execute(
        "SELECT cct_uuid, host, name FROM mappings WHERE cct_uuid != ? AND name = ? "
        "AND ((archived = 0 AND ? = 0) OR (host = ? AND archived = 1 AND ? = 0))",
        (rec["cct_uuid"], rec["name"], archived, host, allow_reserved),
    ).fetchone()
    if conflict is not None:
        raise db.RefusedError(
            f"name {rec['name']!r} is claimed by {conflict['host']}/{conflict['cct_uuid']}; "
            f"requested by {host}/{rec['cct_uuid']}"
        )
    if rec["engine_uuid"]:
        conflict = con.execute(
            "SELECT name, cct_uuid FROM mappings WHERE host = ? AND engine_uuid = ? "
            "AND cct_uuid != ?",
            (host, rec["engine_uuid"], rec["cct_uuid"]),
        ).fetchone()
        if conflict is not None:
            raise db.RefusedError(
                f"conversation {rec['engine_uuid']} belongs to {host}:{conflict['name']} "
                f"({conflict['cct_uuid']}); requested by {host}:{rec['name']} ({rec['cct_uuid']})"
            )


def _spawn(prev: dict[str, Any], name: str, fields: Any, cid: str) -> dict[str, Any]:
    if not isinstance(fields, dict) or fields.keys() - (
        _SPAWN_TEXT | _SPAWN_BOOLS | {"started_at", "account", "tags", "fork_rows"}
    ):
        raise db.RefusedError("invalid spawn fields")
    for k, v in fields.items():
        if k in _SPAWN_TEXT and not isinstance(v, str):
            raise db.RefusedError(f"{k} must be a string")
        if k in _SPAWN_BOOLS and v is not None and not isinstance(v, bool):
            raise db.RefusedError(f"{k} must be a boolean or null")
    if type(fields.get("started_at")) is not int or type(fields.get("fork_rows", 0)) is not int:
        raise db.RefusedError("spawn needs integer started_at and fork_rows")
    if fields.get("account") is not None and not isinstance(fields["account"], str):
        raise db.RefusedError("account must be a string or null")
    if fields.get("tags") is not None and not _strings(fields["tags"]):
        raise db.RefusedError("tags must be a list of strings or null")
    if "cwd" not in fields:
        raise db.RefusedError("spawn needs cwd")
    legacy = mapping.compose_spawn(name, ids.to_legacy(prev) if prev else {}, **fields)
    rec = dict(prev)
    if fields.get("is_branch") is not None:
        for k in _BRANCH_FIELDS:
            rec.pop(k, None)
    if fields.get("mcp") is False:
        rec.pop("mcp", None)
    rec.update(ids.from_legacy(name, legacy, cid, renamed_at=prev.get("renamed_at", 0)))
    return rec


def _tag_ops(prev: dict[str, Any], ops: Any) -> tuple[list[str], list[str]]:
    from .tags import apply_ops, parse_ops

    if not _strings(ops):
        raise db.RefusedError("tags needs a list of signed operations")
    try:
        return apply_ops(prev.get("tags") or [], parse_ops(ops))
    except CctError as e:
        raise db.RefusedError(str(e)) from None


def _edit(
    prev: dict[str, Any], verb: str, args: dict[str, Any], op: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    rec = dict(prev)
    notes: list[str] = []
    if verb == "fields":
        fields = args.get("fields")
        if not isinstance(fields, dict) or fields.keys() & _IDENTITY_FIELDS:
            raise db.RefusedError("field writes cannot change identity or archive state")
        rec.update(
            {"engine_uuid" if k == "uuid" else k: v for k, v in fields.items() if k != "parent"}
        )
    elif verb == "tags":
        rec["tags"], notes = _tag_ops(prev, args.get("ops"))
    elif verb == "cwd":
        old, new = args.get("old"), args.get("new")
        if not isinstance(old, str) or not isinstance(new, str):
            raise db.RefusedError("cwd compare-and-set needs old and new strings")
        if rec.get("cwd") == old and (
            not args.get("strict") or rec["engine_uuid"] == args.get("engine_uuid")
        ):
            rec["cwd"] = new
        elif args.get("strict"):
            raise db.RefusedError(f"{rec['name']!r} changed cwd or conversation during relocate")
    elif verb == "rename":
        rec.update(
            name=component(args.get("new"), "new name"),
            renamed_at=int(op["t"]),
            former_name=rec["name"],
        )
    else:
        audit = {
            "state": "archived" if verb == "archive" else "active",
            "by": op["writer"],
            "host": op["host"],
            "at": int(op["t"]),
            "why": args.get("why") or f"explicit {verb}",
        }
        if verb == "archive" and args.get("moved_to"):
            audit["moved_to"] = str(args["moved_to"])
        history = list(rec.get("archive_history", []))
        if rec.get("archive"):
            history.append(rec["archive"])
        rec.update(archive=audit, archive_history=history)
    return rec, notes


def _commit(
    con: sqlite3.Connection,
    op: dict[str, Any],
    current: sqlite3.Row | None,
    rec: dict[str, Any],
    host: str,
    event: str,
    notes: list[str],
) -> tuple[str, dict[str, Any]]:
    if current is not None and json.loads(current["body"]) == rec:
        return db.NOOP, {**_decode(current), "notes": notes}
    seq = con.execute("SELECT seq FROM ops WHERE op_id = ?", (op["op_id"],)).fetchone()[0]
    con.execute(
        "INSERT INTO mappings "
        "(cct_uuid,name,host,fleet,engine,engine_uuid,archived,body,seq,journal_op) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(cct_uuid) DO UPDATE SET "
        "name=excluded.name,fleet=excluded.fleet,engine=excluded.engine,"
        "engine_uuid=excluded.engine_uuid,archived=excluded.archived,body=excluded.body,"
        "seq=excluded.seq,journal_op=excluded.journal_op",
        (
            rec["cct_uuid"],
            rec["name"],
            host,
            rec["fleet"],
            rec["engine"],
            rec["engine_uuid"],
            mapping.is_archived(rec),
            json.dumps(rec, allow_nan=False),
            seq,
            event,
        ),
    )
    return db.APPLIED, {"body": rec, "host": host, "seq": seq, "journal_op": event, "notes": notes}


def _import_one(
    con: sqlite3.Connection, op: dict[str, Any], host: str, body: Any
) -> tuple[str, dict[str, Any]]:
    rec = valid_record(body)
    current = _row(con, rec["cct_uuid"])
    if current is not None and current["host"] != host:
        raise db.RefusedError(
            f"identity {rec['cct_uuid']} belongs to {current['host']}:{current['name']}; "
            f"requested by {host}:{rec['name']}"
        )
    if current is not None and json.loads(current["body"]) != rec:
        raise db.RefusedError(
            f"{host}:{rec['name']} ({rec['cct_uuid']}) differs from the existing DB record"
        )
    _claims(con, rec, host, allow_reserved=not mapping.is_archived(rec))
    return _commit(con, op, current, rec, host, "genesis", [])


def _import_batch(con: sqlite3.Connection, op: dict[str, Any], primary: str) -> tuple[str, str]:
    args = op["args"]
    host = component(args.get("owner"), "owner host")
    asking = component(op.get("host"), "writer host")
    if asking not in (host, primary):
        raise db.RefusedError(
            f"import for {host} requested by {asking}: only the owner host, or the primary from "
            f"a staged directory, may import identities"
        )
    bodies = args.get("bodies")
    if not isinstance(bodies, list) or not bodies:
        raise db.RefusedError("import needs a nonempty list of v2 bodies")
    count = sum(_import_one(con, op, host, body)[0] == db.APPLIED for body in bodies)
    return (db.APPLIED if count else db.NOOP), json.dumps({"imported": count})


def _repoint_group(con: sqlite3.Connection, op: dict[str, Any]) -> tuple[str, str]:
    args = op["args"]
    members = args.get("members")
    if (
        not isinstance(members, list)
        or not members
        or not all(isinstance(m, dict) for m in members)
    ):
        raise db.RefusedError("group needs a nonempty list of mapping identities")
    receipts = []
    for member in members:
        item = {
            **op,
            "op": "cwd",
            "args": {**member, "old": args.get("old"), "new": args.get("new"), "strict": True},
        }
        _, receipt = _apply_one(con, item)
        receipts.append(receipt)
    return db.APPLIED, json.dumps({"rows": receipts})


def _register(con: sqlite3.Connection, op: dict[str, Any]) -> tuple[str, str]:
    """Create a pane-less identity; the retired one under its name goes aside in the same step."""
    from .headless import KIND

    args = op["args"]
    cid = component(args.get("cct_uuid"), "cct_uuid")
    name = component(args.get("name"), "name")
    host = component(op.get("host"), "writer host")
    fields = args.get("fields")
    if (
        not isinstance(fields, dict)
        or fields.keys() - _REGISTER_FIELDS
        or fields.get("kind") != KIND
        or not all(isinstance(v, str) for v in fields.values())
    ):
        raise db.RefusedError("invalid pane-less registration fields")
    if _row(con, cid) is not None:
        raise db.RefusedError(f"identity {cid} already exists")
    rows = []
    if args.get("retired") is not None:
        old = _row(con, component(args["retired"], "retired cct_uuid"))
        if (
            old is None
            or (old["name"], old["host"], bool(old["archived"])) != (name, host, True)
            or not _paneless(old)
        ):
            raise db.RefusedError(f"{name!r} is not the retired pane-less identity it was")
        rec, _ = _edit(json.loads(old["body"]), "rename", {"new": args.get("aside")}, op)
        rec = valid_record(rec)
        _claims(con, rec, host, allow_reserved=False)
        rows.append(_commit(con, op, old, rec, host, "rename", [])[1])
    rec = valid_record(ids.from_legacy(name, fields, cid))
    _claims(con, rec, host, allow_reserved=False)
    event = args.get("journal_op")
    if not isinstance(event, str) or event not in journal.STORE_OPS:
        event = "repoint"
    rows.append(_commit(con, op, None, rec, host, event, [])[1])
    return db.APPLIED, json.dumps({"rows": rows})


def apply_op(con: sqlite3.Connection, op: dict[str, Any], *, primary: str = "") -> tuple[str, str]:
    """Execute one closed intent inside the primary's savepoint.

    Every verb is refused unless `op["host"]` owns the identity; `primary` (this host's label
    when it is the primary) may also import for another owner. The host is what the op STATES:
    nothing proves it, so this stops mistakes and stale code. It is not a security border.
    """
    try:
        if op["op"] == "import":
            return _import_batch(con, op, primary)
        if op["op"] == "repoint-group":
            return _repoint_group(con, op)
        if op["op"] == "register":
            return _register(con, op)
        outcome, receipt = _apply_one(con, op)
        return outcome, json.dumps(receipt)
    except UnicodeError:
        raise db.RefusedError("mapping keys and lifted text must be valid UTF-8") from None


def _refuse_superseded(con: sqlite3.Connection, op: dict[str, Any], cid: str) -> None:
    """Refuse a REPLAYED spawn (or tmux server write) older than the agent's last spawn.

    A drain can fail while the next spawn lands, so the older one arrives last; applied, it would
    make the old tmux server the agent's identity proof again. Both times are the owner's clock.
    Only a replay is asked: a live spawn is the newest there is, also after a clock was set back.
    """
    fields = op["args"].get("fields")
    server = op["op"] == "fields" and isinstance(fields, dict) and "tmux_socket" in fields
    if op.get("replay") is not True or not (op["op"] == "spawn" or server):
        return
    newer = con.execute(
        "SELECT op_id FROM ops WHERE store = ? AND op = 'spawn' AND outcome != 'refused' "
        "AND op_id != ? AND writer_t > ? AND json_extract(args, '$.cct_uuid') = ? LIMIT 1",
        (STORE, op["op_id"], float(op.get("t") or 0.0), cid),
    ).fetchone()
    if newer is not None:
        raise db.RefusedError(
            f"superseded: {op['args']['name']!r} ({cid}) was spawned again (op {newer[0][:8]}) "
            f"after this {op['op']} was queued; the newer record stays"
        )


def _apply_one(con: sqlite3.Connection, op: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    verb, args = op["op"], op["args"]
    cid = component(args.get("cct_uuid"), "cct_uuid")
    name = component(args.get("name"), "name")
    host = component(op.get("host"), "writer host")
    _refuse_superseded(con, op, cid)
    current = _row(con, cid)
    prev = json.loads(current["body"]) if current is not None else {}
    if current is None:
        if verb != "spawn" or args.get("existing") is not False:
            raise db.RefusedError(f"{name!r} ({cid}) is no longer a current mapping")
    elif current["host"] != host:  # X12: whatever the verb
        raise db.RefusedError(
            f"identity {cid} belongs to {current['host']}:{current['name']}; "
            f"requested by {host}:{name}"
        )
    elif (
        current["name"] != name
        or (
            bool(current["archived"]) != (verb == "unarchive")
            and not (verb == "rename" and args.get("aside") is True and current["archived"])
        )
        or (
            verb == "spawn"
            and (args.get("existing") is not True or current["engine_uuid"] != args.get("uuid"))
        )
    ):
        raise db.RefusedError(f"{name!r} ({cid}) changed name, conversation or archive state")

    if verb == "rename" and args.get("aside") is True:
        _refuse_reserved(con, name)  # an older client's re-register: aside first, then a create
    notes: list[str] = []
    if verb == "spawn":
        rec = _spawn(prev, name, args.get("fields"), cid)
    else:
        rec, notes = _edit(prev, verb, args, op)
    rec = valid_record(rec)
    _claims(
        con,
        rec,
        host,
        allow_reserved=bool(verb == "spawn" and args.get("allow_archived") is True)
        or (current is not None and current["name"] == rec["name"] and verb != "archive"),
    )
    event = journal.store_op(args.get("journal_op", verb))
    return _commit(con, op, current, rec, host, event, notes)


def read_rows(
    cfg: Config, name: str | None = None, *, identities: list[str] | None = None
) -> tuple[int, dict[str, dict[str, Any]]]:
    """Read this owner's replica rows with newer committed local receipts overlaid."""
    from . import dbmappingmirror

    receipts = dbmappingmirror.receipts(cfg)
    con = db.open_local(cfg)
    if con is None:
        raise failed("cct mappings: no local DB; run cct db pull (or db migrate on the primary)")
    with contextlib.closing(con):
        if db._user_version(con) < VERSION:  # noqa: SLF001 — schema of this open inode
            raise failed(f"cct mappings: local DB needs schema {VERSION}; migrate or pull first")
        con.execute("BEGIN")
        seq = db._max_seq(con)  # noqa: SLF001 — watermark from the same transaction
        query = "SELECT * FROM mappings WHERE host = ?"
        params: tuple[str, ...] = (cfg.host_label,)
        if name is not None:
            query += " AND name = ?"
            params += (name,)
        if identities is not None:
            query += " AND cct_uuid IN (SELECT value FROM json_each(?))"
            params += (json.dumps(identities),)
        rows = {r["cct_uuid"]: _decode(r) for r in con.execute(query, params)}
    for cid, receipt in receipts.items():
        if receipt["seq"] > seq and (identities is None or cid in identities):
            rows.pop(cid, None)
            if name is None or receipt["body"]["name"] == name:
                rows[cid] = receipt
    return seq, rows


def _records(cfg: Config, name: str | None = None) -> list[dict[str, Any]]:
    return [r["body"] for r in read_rows(cfg, name)[1].values()]


def names(cfg: Config, *, archived: bool = False) -> list[str]:
    """List owner-scoped active or archived names."""
    return sorted(r["name"] for r in _records(cfg) if mapping.is_archived(r) == archived)


def _view(cfg: Config, rec: dict[str, Any]) -> dict[str, Any]:
    return mapping._hydrate_parent(cfg, ids.to_legacy(rec))  # noqa: SLF001 — same legacy view


def load(
    cfg: Config, name: str, *, archived: bool = False, include_archived: bool = False
) -> dict[str, Any] | None:
    """Return the legacy view of a mapping from this owner's replica."""
    rows = _records(cfg, name)
    for rec in rows:
        if mapping.is_archived(rec) == archived:
            return _view(cfg, rec)
    return _view(cfg, rows[0]) if include_archived and rows else None


def load_all(cfg: Config, *, archived: bool = False) -> dict[str, dict[str, Any]]:
    """``name -> legacy view`` for every active (or archived) mapping in ONE round trip.

    The batch twin of ``load``: a roster that called ``load`` per name paid one SQL open +
    receipts overlay per row (2,050 round trips, 1.0 s on host-a). First record wins per name,
    as ``load`` returns the first match.
    """
    out: dict[str, dict[str, Any]] = {}
    for rec in _records(cfg):
        if mapping.is_archived(rec) == archived and rec["name"] not in out:
            out[rec["name"]] = _view(cfg, rec)
    return dict(sorted(out.items()))


def load_both(cfg: Config) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """``(active, archived)``, each as ``load_all`` gives it, from ONE read of the table.

    A caller that needs both halves (the adoptable index of ``cct ls``) used to read the whole
    table twice; the two halves here also come from the same snapshot.
    """
    halves: tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]] = ({}, {})
    for rec in _records(cfg):
        out = halves[1 if mapping.is_archived(rec) else 0]
        if rec["name"] not in out:
            out[rec["name"]] = _view(cfg, rec)
    return dict(sorted(halves[0].items())), dict(sorted(halves[1].items()))


def uuid_owner(cfg: Config, uuid: str, exclude: str | None) -> str | None:
    """Find the local owner of a conversation, including archived reservations."""
    for rec in _records(cfg):
        name = rec["name"]
        if rec["engine_uuid"] == uuid:
            if mapping.is_archived(rec):
                return f"{name} (archived; use cct unarchive {name})"
            if name != exclude:
                return str(name)
    return None


def moving_fleet(cfg: Config, name: str, uuid: str) -> str:
    """The fleet ANOTHER host's record gives conversation `uuid` of agent `name`, else ''.

    What the target of a `cct move` can check itself. The active record decides (asked before the
    move); with none, the newest archived one, and only when it was archived as moved away.
    """
    if not enabled(cfg):
        return ""
    con = db.open_local(cfg)
    if con is None:
        return ""
    with contextlib.closing(con):
        row = con.execute(
            "SELECT fleet, archived, json_extract(body, '$.archive.moved_to') FROM mappings "
            "WHERE host != ? AND name = ? AND lower(engine_uuid) = ? "
            "ORDER BY archived, seq DESC LIMIT 1",
            (cfg.host_label, name, uuid.lower()),
        ).fetchone()
    return str(row[0]) if row and (not row[1] or row[2]) else ""


def fleet_roles(cfg: Config, fleet: str) -> dict[tuple[str, str], str]:
    """(name, host) -> stored role of every host's unarchived mapping in `fleet`."""
    out: dict[tuple[str, str], str] = {}
    for rec in _records(cfg):  # this host's, with its receipts
        m = ids.to_legacy(rec)
        if not mapping.is_archived(rec) and m.get("fleet") == fleet:
            out[(rec["name"], cfg.host_label)] = str(m.get("role") or "")
    con = db.open_local(cfg)
    if con is None:
        return out
    with contextlib.closing(con):
        rows = con.execute(
            "SELECT * FROM mappings WHERE host != ? AND fleet = ? AND archived = 0",
            (cfg.host_label, fleet),
        ).fetchall()
    for row in rows:
        rec = _decode(row)["body"]
        out[(rec["name"], row["host"])] = str(ids.to_legacy(rec).get("role") or "")
    return out


def _write(cfg: Config, verb: str, args: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    from . import dbq

    op = db.make_op(cfg, STORE, verb, args, writer=dbq.writer_label(cfg))
    receipt = send(cfg, op)
    return _view(cfg, receipt["body"]), list(receipt["notes"])


def send(cfg: Config, op: dict[str, Any], then: dict[str, Any] | None = None) -> dict[str, Any]:
    """Write one stable intent and decode its committed post-image receipt.

    With `then`, both commit in one transaction or neither does; the receipt is the second one's.
    """
    from . import dbq

    try:
        result = dbq.write_through(cfg, [op, then] if then else [op], atomic=bool(then))[-1]
    except CctError as e:
        if then and e.exit_code == 1:  # the primary refused the batch as a whole
            raise MappingRefusedError(f"cct mappings {op['op']}: {e}") from e
        if e.exit_code in (1, EXIT_QUEUED):  # QUEUED: lost answer, the row replays (W3)
            raise
        raise failed(
            f"cct mappings {op['op']}: primary receipt {op['op_id']} unconfirmed. "
            "Check the primary state with `cct db pull` before retrying."
        ) from e
    if result.get("first_outcome", result["outcome"]) == db.REFUSED:
        raise MappingRefusedError(f"cct mappings {op['op']}: {result['detail']}")
    receipt: dict[str, Any] = json.loads(result["detail"])
    return receipt


def repoint_op(
    cfg: Config, members: dict[str, dict[str, Any]], old: str, new: str
) -> dict[str, Any]:
    """One replayable group op gives relocate an atomic compare-and-set."""
    from . import dbq

    claims = [
        {"name": name, "cct_uuid": rec["cct_uuid"], "engine_uuid": rec.get("uuid", "")}
        for name, rec in members.items()
    ]
    return db.make_op(
        cfg,
        STORE,
        "repoint-group",
        {"members": claims, "old": old, "new": new},
        writer=dbq.writer_label(cfg),
    )


def _identity(cfg: Config, name: str, *, archived: bool = False) -> dict[str, Any]:
    m = load(cfg, name, archived=archived)
    if m is None:
        raise NoMappingError(
            f"cct mappings: no {'archived ' if archived else ''}mapping {name!r}", EXIT_FAILED
        )
    return {"name": name, "cct_uuid": m["cct_uuid"]}


def spawned_by_ok(cfg: Config) -> bool:
    """Does the PRIMARY accept `spawned_by`? Its schema (carried by our replica) is >= 11."""
    con = db.open_local(cfg)
    if con is None:
        return False
    with contextlib.closing(con):
        return bool(db._user_version(con) >= 11)  # noqa: SLF001 - schema of this open inode


def upsert(
    cfg: Config,
    name: str,
    fields: dict[str, Any],
    journal_op: str,
    *,
    allow_archived: bool,
    server: str | None = None,
) -> dict[str, Any]:
    """Write a spawn intent based on this name's expected identity.

    `server` (None: unchanged) is the agent's `tmux_socket`. It rides as a second op in the same
    transaction, not as a spawn field, because an older primary refuses a spawn field it does not
    know and takes any field write.
    """
    from . import dbq

    prev = load(cfg, name)
    if prev is None and mapping.file_load(cfg, name) is not None:
        raise failed(f"cct mappings: {name!r} exists only in files; import or reconcile first")
    fields = mapping.enrich_parent_id(cfg, fields)
    who = {"name": name, "cct_uuid": prev["cct_uuid"] if prev else ids.mint()}
    intents: list[tuple[str, dict[str, Any]]] = [
        (
            "spawn",
            {
                **who,
                "existing": prev is not None,
                "uuid": prev["uuid"] if prev else "",
                "fields": fields,
                "journal_op": journal_op,
                "allow_archived": allow_archived,
            },
        )
    ]
    if server is not None:
        intents.append(
            ("fields", {**who, "fields": {"tmux_socket": server}, "journal_op": journal_op})
        )
    writer = dbq.writer_label(cfg)
    ops = [db.make_op(cfg, STORE, verb, args, writer=writer) for verb, args in intents]
    receipt = send(cfg, ops[0]) if server is None else send(cfg, ops[0], ops[1])
    return _view(cfg, receipt["body"])


def register(cfg: Config, name: str, fields: dict[str, Any], journal_op: str) -> dict[str, Any]:
    """Create a pane-less identity, its retired predecessor set aside in the same intent."""
    from . import dbq

    if load(cfg, name) is not None or mapping.file_load(cfg, name) is not None:
        raise failed(f"cct mappings: {name!r} already has a mapping; nothing was changed")
    args = {"name": name, "cct_uuid": ids.mint(), "fields": fields, "journal_op": journal_op}
    old = load(cfg, name, archived=True)
    moved, aside = False, ""
    if old is not None:
        aside = mapping.archived_aside_name(cfg, name)
        args |= {"retired": old["cct_uuid"], "aside": aside}
        from . import opencodeid

        # the store belongs to the retired identity, not to the name (#1696): it goes aside too
        moved = opencodeid.move_store(cfg, name, aside)
    op = db.make_op(cfg, STORE, "register", args, writer=dbq.writer_label(cfg))
    try:
        return _view(cfg, send(cfg, op)["rows"][-1]["body"])
    except BaseException:
        if moved:  # nothing was registered: the retired identity keeps its name and its store
            from . import opencodeid

            opencodeid.move_store(cfg, aside, name)
        raise


def set_fields(cfg: Config, name: str, fields: dict[str, Any], journal_op: str) -> dict[str, Any]:
    """Merge fields into the current owner record."""
    return _write(
        cfg, "fields", {**_identity(cfg, name), "fields": fields, "journal_op": journal_op}
    )[0]


def tags(cfg: Config, name: str, ops: Sequence[str]) -> tuple[list[str], list[str]]:
    """Apply ordered tags on the primary and return the rendered tags and notes."""
    rec, notes = _write(
        cfg, "tags", {**_identity(cfg, name), "ops": list(ops), "journal_op": "tags"}
    )
    return list(rec["tags"]), notes


def repoint(cfg: Config, name: str, old: str, new: str) -> dict[str, Any]:
    """Compare and set cwd on the primary."""
    return _write(cfg, "cwd", {**_identity(cfg, name), "old": old, "new": new})[0]


def rename(cfg: Config, old: str, new: str) -> dict[str, Any] | None:
    """Claim a new name on the primary or finish a previously committed rename."""
    m = load(cfg, old)
    if m is None:
        # Finish the local half of a rename whose primary commit already landed.
        dest = load(cfg, new)
        return dest if dest and dest.get("former_name") == old else None
    return _write(cfg, "rename", {"name": old, "cct_uuid": m["cct_uuid"], "new": new})[0]


def set_aside(cfg: Config, name: str, aside: str) -> dict[str, Any] | None:
    """Rename the ARCHIVED identity under `name` to `aside` (kept, still archived; D1/W12)."""
    rec = load(cfg, name, archived=True)
    if rec is None:
        return None
    return _write(
        cfg, "rename", {"name": name, "cct_uuid": rec["cct_uuid"], "new": aside, "aside": True}
    )[0]


def archive(
    cfg: Config, name: str, rec: dict[str, Any], *, restore: bool, why: str, moved_to: str = ""
) -> dict[str, Any]:
    """Toggle the stored archive state for the selected identity."""
    verb = "unarchive" if restore else "archive"
    if mapping.is_archived(rec) != restore:
        return rec
    args = {"name": name, "cct_uuid": rec["cct_uuid"], "why": why}
    if moved_to:
        args["moved_to"] = moved_to
    return _write(cfg, verb, args)[0]
