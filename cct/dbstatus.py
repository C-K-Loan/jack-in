"""Queued class-B status snapshots, pending local overlays, and legacy mirrors."""

from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, TypeVar

from . import db, dbalerts, dbq, mapping
from .errors import CctError, usage
from .jsonio import locked, read_json, write_json_atomic

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable, Iterator

    from .config import Config

STORE = "agent_status"
_T = TypeVar("_T")
_COMPONENT = re.compile(r"[A-Za-z0-9._-]{1,200}")
STRINGS = {
    "session_name",
    "identifier",
    "state",
    "reason",
    "updated_at",
    "on",
    "task",
    "ref_type",
    "ref",
    "started_at",
    "title_cache",
    "title_cache_at",
}
REQUIRED = {"session_name", "identifier", "state", "reason", "updated_at"}
KNOWN = STRINGS | {"tasks"}
# WHOSE row is it? Its stable id, the same real engine session, or the bare name an agent was
# keyed by before it had an id. A shared session NAME proves nothing: names are reused, and
# matching on one handed a new agent the old one's status and deleted the old one's row.
_MINE = "(ident = :ident OR ident = :name OR (identifier = :identifier AND identifier != :name))"


def _mine(ident: str, identifier: str, name: str, row_ident: str, row_identifier: str) -> bool:
    """`_MINE` for records already in memory."""
    return row_ident in (ident, name) or (row_identifier == identifier and identifier != name)


def _component(value: Any) -> str:
    if not isinstance(value, str) or not _COMPONENT.fullmatch(value) or value in (".", ".."):
        raise usage("cct agent-status: invalid identifier/path component")
    return value


def check_record(body: Any) -> dict[str, Any]:
    """Validate known types, preserving extensions and the legacy state vocabulary."""
    if not isinstance(body, dict) or REQUIRED - body.keys():
        raise usage("cct agent-status import: expected the five-field status record")
    for key in STRINGS & body.keys():
        if not isinstance(body[key], str):
            raise usage(f"cct agent-status import: {key} must be a string")
    _component(body["identifier"])
    _component(body["session_name"])
    if "tasks" in body:
        if not isinstance(body["tasks"], list):
            raise usage("cct agent-status import: tasks must be an array")
        for row in body["tasks"]:
            if not isinstance(row, dict) or not isinstance(row.get("task"), str):
                raise usage("cct agent-status import: task history entries need task strings")
            for key in {
                "task",
                "ref_type",
                "ref",
                "started_at",
                "ended_at",
                "outcome",
            } & row.keys():
                if not isinstance(row[key], str):
                    raise usage(f"cct agent-status import: tasks.{key} must be a string")
    return body


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    body: dict[str, Any] = {}
    for key, value in pairs:
        if key in body:
            raise ValueError(f"duplicate JSON key: {key}")
        body[key] = value
    return body


def _decode(text: str) -> dict[str, Any]:
    body = json.loads(text, object_pairs_hook=_unique)
    json.dumps(body, allow_nan=False)  # SQLite rejects non-finite JSON; preview must too.
    return check_record(body)


# The key each `locked_record` of THIS thread is held on, by (db dir, name, identifier). While
# the lock is held, the read and the write inside it take the key from here: one status write
# loaded the same mapping five times (identity, lock, read, write's read, write) to work it out.
_HELD = threading.local()


def _held() -> dict[tuple[str, str, str], str]:
    held: dict[tuple[str, str, str], str] | None = getattr(_HELD, "keys", None)
    if held is None:
        held = _HELD.keys = {}
    return held


def _ident(cfg: Config, name: str, identifier: str, mapped: dict[str, Any] | None = None) -> str:
    """The stable key; `mapped` is the session's mapping when the caller has just loaded it."""
    locked_on = _held().get((cfg.db_dir, name, identifier))
    if locked_on is not None:
        return locked_on
    m = mapping.load_for_status(cfg, name) if mapped is None else mapped
    return _component(mapping.session_ident(m, identifier))


def marker_dir(cfg: Config) -> str:
    """Latest local ops survive queue compaction until the replica acknowledges them."""
    return os.path.join(cfg.db_dir, "agent-status-local")


def _marker_path(cfg: Config, ident: str) -> str:
    return os.path.join(marker_dir(cfg), _component(ident) + ".json")


@contextmanager
def locked_record(
    cfg: Config, name: str, identifier: str, *, mapped: dict[str, Any] | None = None
) -> Iterator[str]:
    """Stable-key lock first, legacy file lock second, across UUID rolls and mirror exports.

    `mapped` is the session's mapping when the caller has just loaded it. Inside the lock,
    `record` and `write` for the same name and identifier use the key the lock is held on.
    """
    ident = _ident(cfg, name, identifier, mapped)
    held, slot = _held(), (cfg.db_dir, name, identifier)
    with (
        locked(_marker_path(cfg, ident)),
        locked(os.path.join(cfg.status_dir, identifier + ".json")),
    ):
        held[slot] = ident
        try:
            yield ident
        finally:
            del held[slot]


@contextmanager
def keyed_by(
    cfg: Config, name: str, identifier: str, mapped: dict[str, Any] | None
) -> Iterator[None]:
    """READ a record whose mapping the caller already holds: `record` takes the key from it.

    A roster (`cct ls --json`, `cct who`) loads every mapping in one batch and then asked for
    each live row's status, and `record` loaded that row's mapping again only to work out the
    key (one SQLite open per live agent). No lock is taken: this is the read side of what
    `locked_record` does for a write. An empty `mapped` (a row the batch could not read) and a
    key already held leave everything to the real load. So do a status store that is not in
    the DB (the key is never asked for) and an id that is no valid key: the real load then
    raises inside `status.record`, which warns and reads the file, and the roster keeps all
    its rows.
    """
    held, slot = _held(), (cfg.db_dir, name, identifier or name)
    key = ""
    if mapped and slot not in held and db.enabled(cfg, "agent_status"):
        with contextlib.suppress(CctError):
            key = _component(mapping.session_ident(mapped, identifier or name))
    if not key:
        yield
        return
    held[slot] = key
    try:
        yield
    finally:
        del held[slot]


def _name(marker: dict[str, Any]) -> str:
    op = marker["op"]
    return str(op["args"]["session_name"] if op["op"] == "drop" else _body(op)["session_name"])


def _markers(cfg: Config) -> list[dict[str, Any]]:
    return [
        m
        for p in sorted(glob.glob(os.path.join(marker_dir(cfg), "*.json")))
        if isinstance(m := read_json(p), dict) and isinstance(m.get("op"), dict)
    ]


def _read_con(cfg: Config) -> sqlite3.Connection | None:
    con = db.open_local(cfg)
    if con is not None and int(con.execute("PRAGMA user_version").fetchone()[0]) < 5:
        con.close()
        return None
    return con


@contextmanager
def one_connection(cfg: Config) -> Iterator[None]:
    """A roster's `record` calls read through ONE connection, not one open per live row.

    `cct ls --json` and `cct who --json` ask for every live row's record in a loop, and each
    `record` opened the local DB again (about 0.7 ms a row). Inside this block the connection
    is kept between rows, and used for a row ONLY when a fresh open would give the same thing:
    the DB path still names the same file (device and inode, so a replica installed or a
    primary restored in between is opened afresh) at the same schema version. After any error
    in a row the next row opens afresh, as it always did. Nested blocks share the outer one.
    """
    if getattr(_HELD, "roster", None) is not None or not db.enabled(cfg, "agent_status"):
        yield
        return
    _HELD.roster = box = {"dir": cfg.db_dir}
    try:
        yield
    finally:
        _HELD.roster = None
        _drop(box)


def rows_on_one_connection(cfg: Config, rows: Iterable[_T]) -> Iterator[_T]:
    """`rows`, with `one_connection` held from the first row to the last: for a roster loop."""
    with one_connection(cfg):
        yield from rows


def _drop(box: dict[str, Any]) -> None:
    con = box.pop("con", None)
    if con is not None:
        con.close()


def _file_id(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _version(con: sqlite3.Connection) -> int:
    return int(con.execute("PRAGMA user_version").fetchone()[0])


def _kept(cfg: Config, box: dict[str, Any]) -> sqlite3.Connection | None:
    """The roster's connection if a fresh open would read the same file, else a fresh one."""
    import sqlite3

    path = db.primary_path(cfg) if db.is_primary(cfg) else db.replica_path(cfg)
    file = _file_id(path)
    con: sqlite3.Connection | None = box.get("con")
    if con is not None:
        same = False
        with contextlib.suppress(sqlite3.Error):
            same = file is not None and file == box["file"] and _version(con) == box["version"]
        if same:
            return con
        _drop(box)
    con = _read_con(cfg)
    if con is not None:
        # kept only when the path named one file before and after the open: that is the file
        # this connection reads; otherwise the next row finds no match and opens afresh
        box.update(con=con, version=_version(con), file=file if _file_id(path) == file else None)
    return con


@contextmanager
def _reading(cfg: Config) -> Iterator[sqlite3.Connection | None]:
    box = getattr(_HELD, "roster", None)
    if box is None or box["dir"] != cfg.db_dir:
        con = _read_con(cfg)
        try:
            yield con
        finally:
            if con is not None:
                con.close()
        return
    try:
        yield _kept(cfg, box)
    except BaseException:
        _drop(box)
        raise


def _local(cfg: Config, *idents: str) -> dict[str, Any] | None:
    for ident in dict.fromkeys(i for i in idents if i):
        m = read_json(_marker_path(cfg, ident))
        if isinstance(m, dict) and isinstance(m.get("op"), dict):
            return m
    return None


def _body(op: dict[str, Any]) -> dict[str, Any]:
    return {} if op["op"] == "drop" else json.loads(op["args"]["body"])


def record(cfg: Config, name: str, identifier: str) -> dict[str, Any] | None:
    """Replica plus latest local op; None means the legacy-file fallback is needed."""
    return _find(cfg, _ident(cfg, name, identifier or name), identifier, name)


def _find(cfg: Config, ident: str, identifier: str, name: str) -> dict[str, Any] | None:
    local = _local(cfg, ident, identifier, name)
    with _reading(cfg) as con:
        if local and not _outcome(con, local["op"]):
            return _body(local["op"])
        if con is None:
            return None
        row = con.execute(
            f"SELECT body, deleted FROM agent_status WHERE writer_host = :host AND {_MINE} "  # noqa: S608 — fixed clause
            "ORDER BY seq DESC LIMIT 1",
            {"host": cfg.host_label, "ident": ident, "identifier": identifier, "name": name},
        ).fetchone()
        return ({} if row["deleted"] else json.loads(row["body"])) if row else None


def records(cfg: Config) -> list[dict[str, Any]] | None:
    """Host-local records for inbox/nudge scans, with queued deletes and writes overlaid."""
    con = _read_con(cfg)
    try:
        markers = _markers(cfg)
        if con is None:
            if not markers:
                return None
            found = {
                r["identifier"]: r
                for p in glob.glob(os.path.join(cfg.status_dir, "*.json"))
                if isinstance(r := read_json(p), dict) and isinstance(r.get("identifier"), str)
            }
        else:
            found = {
                r["ident"]: json.loads(r["body"])
                for r in con.execute(
                    "SELECT ident, body FROM agent_status WHERE writer_host = ? AND deleted = 0",
                    (cfg.host_label,),
                )
            }
        for m in markers:
            op = m["op"]
            if _outcome(con, op):
                continue
            body = _body(op)
            mine = (op["args"]["ident"], m["identifier"], _name(m))
            found = {k: r for k, r in found.items() if not _mine(*mine, k, r["identifier"])}
            if body:  # a queued drop only removes
                found[op["args"]["ident"]] = body
        return list(found.values())
    finally:
        if con is not None:
            con.close()


def warn(error: Exception) -> None:
    """Report telemetry failure without failing the agent command."""
    print(
        f"cct agent-status: WARNING telemetry backend: {error}; command continues; "
        "local latest-op/mirror can be retried with cct db drain agent_status",
        file=sys.stderr,
    )


def _publish(cfg: Config, op: dict[str, Any], identifier: str) -> bool:
    marker = {"op": op, "identifier": identifier}
    # Each independent local sink is attempted even if another sink fails.
    try:
        write_json_atomic(_marker_path(cfg, op["args"]["ident"]), marker, indent=2)
    except OSError as e:
        warn(e)
    try:
        path = os.path.join(cfg.status_dir, identifier + ".json")
        if op["op"] == "drop":
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
        else:
            write_json_atomic(path, _body(op), indent=2)
    except OSError as e:
        warn(e)
    try:
        dbq.write_queued(cfg, [op])
    except (OSError, CctError) as e:
        warn(e)
        return False
    return True


def write(cfg: Config, identifier: str, rec: dict[str, Any]) -> None:
    """Called under the existing legacy-file lock; do not wait for the primary or read a network."""
    from . import status

    prev = status.record(cfg, rec["session_name"], identifier)
    for key, value in prev.items():
        if key not in KNOWN:
            rec.setdefault(key, value)  # extensions the composer does not know; never its own
    if turn := max(int(prev.get("turn") or 0), int(rec.get("turn") or 0)):
        rec["turn"] = turn  # `cct wait` compares turns, so no write may lower one
    ident = _ident(cfg, rec["session_name"], identifier)
    op = db.make_op(
        cfg,
        STORE,
        "set",
        {"ident": ident, "body": json.dumps(rec, indent=2)},
        writer=f"{rec['session_name']}@{cfg.host_label}",
    )
    _publish(cfg, op, identifier)


def _drop_op(cfg: Config, ident: str, identifier: str, name: str) -> dict[str, Any]:
    return db.make_op(
        cfg,
        STORE,
        "drop",
        {"ident": ident, "identifier": identifier, "session_name": name},
        writer=f"{name}@{cfg.host_label}",
    )


def rename(cfg: Config, old: str, new: str, uuid: str) -> None:
    """Move the renamed agent's row to its new name, AFTER its mapping moved.

    The row keeps its key when that is an id. A row keyed by the bare old name is re-keyed: set
    under the new key first, then tombstoned (body kept) under the old one, so the next agent
    called `old` starts empty.
    """
    from . import status

    with locked_record(cfg, new, uuid or new) as ident:
        rec = _find(cfg, old if ident == new else ident, uuid or old, old)
        name_keyed = _find(cfg, old, old, old)
        status.move_name_file(cfg, old, new)
        if rec and rec["session_name"] != new:
            rec["session_name"] = new
            if rec["identifier"] == old:
                rec["identifier"] = uuid or new
            op = db.make_op(
                cfg,
                STORE,
                "set",
                {"ident": ident, "body": json.dumps(rec, indent=2)},
                writer=f"{new}@{cfg.host_label}",
            )
            _publish(cfg, op, rec["identifier"])
        if name_keyed:
            _publish(cfg, _drop_op(cfg, old, old, old), old)


def drop(cfg: Config, name: str, identifier: str) -> None:
    """Queue a tombstone under the same lock as status/task writes."""
    with locked_record(cfg, name, identifier or name) as ident:
        _publish(cfg, _drop_op(cfg, ident, identifier or name, name), identifier or name)
    # Preserve today's removal of the name-keyed compatibility alias too.
    with contextlib.suppress(OSError):
        os.unlink(os.path.join(cfg.status_dir, name + ".json"))


def _stamp(value: str) -> datetime:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("status timestamps must include a timezone")
    return stamp.astimezone(timezone.utc)


def _import_obsolete(body: dict[str, Any], text: str) -> bool:
    latest = json.loads(text)
    if latest == body:
        return True
    try:
        return _stamp(body["updated_at"]) <= _stamp(latest["updated_at"])
    except ValueError as e:
        raise db.RefusedError(f"cannot order status import timestamps: {e}") from None


def apply_op(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    """One host owns a key. Snapshot application follows primary seq, never writer clocks."""
    args, host = op["args"], str(op.get("host") or "")
    try:
        ident = _component(args.get("ident"))
        if not host:
            raise usage("status writer host must be non-empty")
        if op["op"] in ("set", "import"):
            if set(args) != {"ident", "body"} or not isinstance(args["body"], str):
                raise usage("status set needs ident and JSON body")
            body = _decode(args["body"])
        else:
            if set(args) != {"ident", "identifier", "session_name"}:
                raise usage("status drop needs ident, identifier and session_name")
            body = check_record(
                {
                    "identifier": args["identifier"],
                    "session_name": args["session_name"],
                    "state": "",
                    "reason": "",
                    "updated_at": "",
                }
            )
    except (CctError, ValueError, TypeError) as e:
        raise db.RefusedError(str(e)) from None
    owner = con.execute("SELECT writer_host FROM agent_status WHERE ident = ?", (ident,)).fetchone()
    if owner and owner[0] != host:
        raise db.RefusedError(f"status {ident!r} belongs to writer host {owner[0]!r}, not {host!r}")
    aliases = con.execute(
        f"SELECT ident, body, deleted FROM agent_status WHERE writer_host = :host AND {_MINE} "  # noqa: S608 — fixed clause
        "ORDER BY seq",
        {
            "host": host,
            "ident": ident,
            "identifier": body["identifier"],
            "name": body["session_name"],
        },
    ).fetchall()
    if (
        op["op"] == "import"
        and aliases
        and (aliases[-1]["deleted"] or _import_obsolete(body, aliases[-1]["body"]))
    ):
        return db.NOOP
    deleted = int(op["op"] == "drop")
    if deleted and aliases:
        body = json.loads(aliases[-1]["body"])
    # Re-key only: this agent's own live row under a weaker key. Tombstones keep their body.
    con.executemany(
        "DELETE FROM agent_status WHERE ident = ?",
        [(r["ident"],) for r in aliases if r["ident"] != ident and not r["deleted"]],
    )
    seq = con.execute("SELECT seq FROM ops WHERE op_id = ?", (op["op_id"],)).fetchone()[0]
    text = args["body"] if not deleted else json.dumps(body, indent=2)
    con.execute(
        "INSERT INTO agent_status(ident, body, identifier, session_name, state, writer_host, "
        "writer_t, applied_at, seq, deleted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(ident) DO UPDATE SET body=excluded.body, identifier=excluded.identifier, "
        "session_name=excluded.session_name, state=excluded.state, writer_t=excluded.writer_t, "
        "applied_at=excluded.applied_at, seq=excluded.seq, deleted=excluded.deleted",
        (
            ident,
            text,
            body["identifier"],
            body["session_name"],
            body["state"],
            host,
            float(op.get("t") or 0),
            time.time(),
            seq,
            deleted,
        ),
    )
    return db.APPLIED


def _outcome(con: sqlite3.Connection | None, op: dict[str, Any]) -> str:
    if con is None:
        return ""
    r = con.execute("SELECT outcome FROM ops WHERE op_id = ?", (op["op_id"],)).fetchone()
    return str(r[0]) if r else ""


def _discard(cfg: Config, marker: dict[str, Any]) -> None:
    op = marker["op"]
    path = os.path.join(cfg.status_dir, marker["identifier"] + ".json")
    if read_json(path) == _body(op):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
    os.unlink(_marker_path(cfg, op["args"]["ident"]))


def settle(cfg: Config, results: list[dict[str, Any]]) -> None:
    """Stop overlaying a refused local value; dbq retains its refusal receipt and bus alert."""
    refused = {r["op_id"] for r in results if r["outcome"] == db.REFUSED}
    for marker in _markers(cfg):
        if marker["op"]["op_id"] in refused:
            with locked_record(cfg, _name(marker), marker["identifier"]):
                latest = read_json(_marker_path(cfg, marker["op"]["args"]["ident"]))
                if latest and latest["op"]["op_id"] in refused:
                    _discard(cfg, latest)


def recover(cfg: Config) -> None:
    """Re-journal a durable latest op lost from the queue; replay preserves its op_id."""
    con = _read_con(cfg)
    pending = {r["line"]["op_id"] for r in dbq.pending(cfg, STORE)}
    try:
        for marker in _markers(cfg):
            with locked_record(cfg, _name(marker), marker["identifier"]):
                latest = read_json(_marker_path(cfg, marker["op"]["args"]["ident"]))
                if not latest:
                    continue
                op = latest["op"]
                outcome = _outcome(con, op)
                if outcome == db.REFUSED:
                    _discard(cfg, latest)
                elif outcome:
                    os.unlink(_marker_path(cfg, op["args"]["ident"]))
                elif op["op_id"] not in pending:
                    dbq.write_queued(cfg, [op], wake=False)
                    pending.add(op["op_id"])
    finally:
        if con is not None:
            con.close()


def _export_row(
    cfg: Config,
    con: sqlite3.Connection,
    r: sqlite3.Row,
    mirrors: dict[str, Any],
    *,
    force: bool,
    out: Any,
) -> None:
    identifier = r["identifier"]
    key = f"agent-status/{identifier}.json"
    path = os.path.join(cfg.status_dir, identifier + ".json")
    with locked_record(cfg, r["session_name"], identifier) as ident:
        # Only a marker of THIS agent, or one that writes this same mirror file, speaks for it.
        near = (_local(cfg, i) for i in (r["ident"], ident, identifier, r["session_name"]))
        marker = next(
            (
                m
                for m in near
                if m
                and (
                    m["identifier"] == identifier
                    or _mine(
                        m["op"]["args"]["ident"], m["identifier"], _name(m), r["ident"], identifier
                    )
                )
            ),
            None,
        )
        if marker and not _outcome(con, marker["op"]):
            return
        doc = json.loads(r["body"])
        current = read_json(path)
        sha = hashlib.sha256(json.dumps(doc, indent=2).encode()).hexdigest()
        current_sha = None
        with contextlib.suppress(OSError), open(path, "rb") as fh:
            current_sha = hashlib.sha256(fh.read()).hexdigest()
        if not os.path.isfile(path):
            current_sha = None
        foreign = os.path.exists(path) and (current_sha is None or current_sha != mirrors.get(key))
        own = marker is not None and current == _body(marker["op"])
        if foreign and current != doc and not own and not force:
            write_json_atomic(
                path + ".db-export", {"deleted": True} if r["deleted"] else doc, indent=2
            )
            print(
                f"cct db: {path} mirror-diverged — NOT overwritten; "
                "cct agent-status import "
                "or cct db pull --force-mirror",
                file=out,
            )
            dbalerts.mirror(cfg, path, current_sha or "unreadable")
            return
        if foreign and current != doc and not own:
            db.keep_aside(path, out)
        if r["deleted"]:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
            mirrors.pop(key, None)
        else:
            if current_sha != sha:
                write_json_atomic(path, doc, indent=2)
            mirrors[key] = sha
        with contextlib.suppress(OSError):
            os.unlink(path + ".db-export")
        dbalerts.mirror(cfg, path, None)
        if marker:
            with contextlib.suppress(OSError):
                os.unlink(_marker_path(cfg, marker["op"]["args"]["ident"]))


def _retire(cfg: Config, con: sqlite3.Connection) -> None:
    for marker in _markers(cfg):
        with locked_record(cfg, _name(marker), marker["identifier"]):
            path = _marker_path(cfg, marker["op"]["args"]["ident"])
            latest = read_json(path)
            if latest:
                outcome = _outcome(con, latest["op"])
                if outcome == db.REFUSED:
                    _discard(cfg, latest)
                elif outcome:
                    os.unlink(path)


def export(
    cfg: Config, meta: dict[str, Any], *, force: bool = False, out: Any | None = None
) -> None:
    """Local-host mirrors only: never put another host's process namespace into these files."""
    out = sys.stderr if out is None else out
    con = _read_con(cfg)
    if con is None:
        return
    try:
        rows = con.execute(
            "SELECT * FROM agent_status WHERE writer_host = ? ORDER BY seq", (cfg.host_label,)
        ).fetchall()
        # One mirror file per identifier: the newest row speaks, never an old tombstone.
        rows = list({r["identifier"]: r for r in rows}.values())
        mirrors = meta.setdefault("mirrors", {})
        wanted = set()
        for r in rows:
            wanted.add(f"agent-status/{r['identifier']}.json")
            _export_row(cfg, con, r, mirrors, force=force, out=out)
        for key in list(mirrors):
            if key.startswith("agent-status/") and key not in wanted:
                path = os.path.join(cfg.status_dir, key.split("/", 1)[1])
                with locked(path):
                    if any(
                        m["identifier"] + ".json" == os.path.basename(path)
                        and not _outcome(con, m["op"])
                        for m in _markers(cfg)
                    ):
                        continue
                    current = read_json(path)
                    if (
                        current is not None
                        and hashlib.sha256(json.dumps(current, indent=2).encode()).hexdigest()
                        == mirrors[key]
                    ):
                        with contextlib.suppress(OSError):
                            os.unlink(path)
                    mirrors.pop(key, None)
        _retire(cfg, con)
    finally:
        con.close()


def import_files(cfg: Config, argv: list[str]) -> int:
    """Preview or queue whole legacy records without dropping opaque extension fields."""
    db.require_enabled(cfg, "agent-status import", STORE)
    opts = {a for a in argv if a.startswith("--")}
    paths = [a for a in argv if not a.startswith("--")]
    if opts - {"--dry-run", "--apply"} or len(paths) > 1 or opts == {"--dry-run", "--apply"}:
        raise usage("usage: cct agent-status import [<directory>|<file>] [--dry-run|--apply]")
    src = paths[0] if paths else cfg.status_dir
    paths = sorted(glob.glob(os.path.join(src, "*.json"))) if os.path.isdir(src) else [src]
    plan = []
    before: dict[str, dict[str, Any] | None] = {}
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            rec = _decode(text)
        except (OSError, ValueError) as e:
            raise usage(f"cct agent-status import: cannot read {path}: {e}") from None
        for key in sorted(rec.keys() - KNOWN):
            print(f"cct agent-status import: NOTE {path}: carried verbatim: {key}", file=sys.stderr)
        ident = _ident(cfg, rec["session_name"], rec["identifier"])
        if ident not in before:
            before[ident] = record(cfg, rec["session_name"], rec["identifier"])
        op = db.make_op(
            cfg, STORE, "import", {"ident": ident, "body": text}, writer=dbq.writer_label(cfg)
        )
        plan.append((rec["updated_at"], op, rec["identifier"], path))
    for _stamp, op, identifier, source in sorted(plan, key=lambda p: p[0]):
        if "--apply" in opts:
            target = os.path.join(cfg.status_dir, identifier + ".json")
            prior_ident = op["args"]["ident"]
            with locked_record(cfg, _body(op)["session_name"], identifier) as ident:
                if record(cfg, _body(op)["session_name"], identifier) != before[prior_ident]:
                    raise usage("cct agent-status import: status changed during preparation; retry")
                op["args"]["ident"] = ident
                if os.path.realpath(source) == os.path.realpath(target) and read_json(
                    source
                ) != _body(op):
                    raise usage("cct agent-status import: source changed during preparation; retry")
                if not _publish(cfg, op, identifier):
                    raise usage(
                        "cct agent-status import: queue write failed; "
                        "retry after fixing local storage"
                    )
                before[prior_ident] = before[ident] = _body(op)
        else:
            print(f"  set {op['args']['ident']}")
    print(
        f"cct agent-status import: {len(plan)} record(s) "
        + (
            "queued; cct db drain agent_status to confirm"
            if "--apply" in opts
            else "dry run; nothing written"
        ),
        file=sys.stderr,
    )
    return 0


def diverged(cfg: Config) -> list[str]:
    """Persistent hand-edit findings, including candidates left by a prior export."""
    if not db.enabled(cfg, STORE):
        return []
    return [
        "agent-status/" + os.path.basename(p).removesuffix(".db-export")
        for p in sorted(glob.glob(os.path.join(cfg.status_dir, "*.json.db-export")))
    ]
