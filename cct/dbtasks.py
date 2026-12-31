"""Task/project class-A rows and primary-side allocation/merge intents (schema 6)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from typing import TYPE_CHECKING, Any

from . import db, dbsmall, names
from .errors import CctError, usage

if TYPE_CHECKING:
    from .config import Config

DDL = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY NOT NULL CHECK (id IS json_extract(body, '$.id')),
  project TEXT NOT NULL CHECK (project IS json_extract(body, '$.project')),
  num INTEGER NOT NULL CHECK (num > 0 AND num IS json_extract(body, '$.num')),
  body TEXT NOT NULL CHECK (json_valid(body)),
  org TEXT NOT NULL CHECK (org IS COALESCE(json_extract(body, '$.org'), '')),
  fleet TEXT NOT NULL CHECK (fleet IS COALESCE(json_extract(body, '$.fleet'), '')),
  seq INTEGER NOT NULL REFERENCES ops(seq),
  UNIQUE (project, num)
);
CREATE INDEX IF NOT EXISTS tasks_org_fleet ON tasks(org, fleet);
CREATE TABLE IF NOT EXISTS task_documents (
  project TEXT PRIMARY KEY NOT NULL CHECK (project IS json_extract(body, '$.project')),
  next INTEGER NOT NULL CHECK (next > 0 AND next IS json_extract(body, '$.next')),
  body TEXT NOT NULL CHECK (json_valid(body) AND json_type(body) = 'object'),
  seq INTEGER NOT NULL REFERENCES ops(seq)
);
CREATE TABLE IF NOT EXISTS projects (
  name TEXT PRIMARY KEY NOT NULL CHECK (name IS json_extract(body, '$.name')),
  body TEXT NOT NULL CHECK (json_valid(body)),
  org TEXT NOT NULL CHECK (org IS COALESCE(json_extract(body, '$.org'), '')),
  fleet TEXT NOT NULL CHECK (fleet IS COALESCE(json_extract(body, '$.fleet'), '')),
  seq INTEGER NOT NULL REFERENCES ops(seq)
);
CREATE INDEX IF NOT EXISTS projects_org_fleet ON projects(org, fleet);
CREATE TABLE IF NOT EXISTS projects_document (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  body TEXT NOT NULL CHECK (json_valid(body) AND json_type(body) = 'object'),
  seq INTEGER NOT NULL REFERENCES ops(seq)
);
"""
_TASK_TEXT = {
    "id",
    "project",
    "title",
    "description",
    "status",
    "priority",
    "assigned_to",
    "role_for",
    "ref",
    "created_by",
    "source",
    "created_at",
    "updated_at",
    "closed_at",
    "org",
    "fleet",
}
_PROJECT_TEXT = {
    "name",
    "fleet",
    "tier",
    "review_target",
    "path",
    "org",
    "display_name",
    "status",
    "source",
    "registered_by",
    "created_at",
    "updated_at",
}


def _private_stamp(args: dict[str, Any], prior: dict[str, Any]) -> dict[str, str]:
    """The writer's `privacy.stamp` carried in the op, joined with what the row already had."""
    from . import privacy

    out = {}
    for key in privacy.STAMP_KEYS:
        got = {*str(prior.get(key) or "").split(","), *str(args.get(key) or "").split(",")}
        if joined := ",".join(sorted(filter(None, got))):
            out[key] = joined
    return out


def _positive(value: Any, label: str) -> int:
    limit = 999_999 if label == "num" else 1_000_000
    if not isinstance(value, int) or isinstance(value, bool) or not 0 < value <= limit:
        raise usage(f"cct db: {label} must be a positive task number")
    return value


def _texts(row: dict[str, Any], fields: set[str]) -> None:
    for key in fields & row.keys():
        if not isinstance(row[key], str):
            raise usage(f"cct db: {key} must be a string")


def check_task(row: Any, project: str) -> dict[str, Any]:
    """Validate known task fields and retain every extension."""
    from . import tasks

    if not isinstance(row, dict):
        raise usage("cct db: task must be an object")
    _texts(row, _TASK_TEXT)
    num = _positive(row.get("num"), "num")
    if row.get("project") != project or row.get("id") != f"{project}-{num}":
        raise usage("cct db: task id/project/num disagree")
    dbsmall.check_v1(row, "task")
    if row.get("status") not in tasks.STATUSES or row.get("priority") not in tasks.PRIORITIES:
        raise usage("cct db: invalid task status/priority")
    if not row.get("title") or len(row["title"]) > tasks.TITLE_MAX:
        raise usage("cct db: task title must be non-empty and at most 200 characters")
    deps = row.get("depends_on", [])
    if not isinstance(deps, list) or not all(
        isinstance(n, int) and not isinstance(n, bool) for n in deps
    ):
        raise usage("cct db: depends_on must be an integer array")
    history = row.get("history", [])
    if not isinstance(history, list):
        raise usage("cct db: history must be an array")
    for entry in history:
        if not isinstance(entry, dict):
            raise usage("cct db: history row must be an object")
        _texts(entry, {"ts", "by", "status", "note"})
    dbsmall.encode(row)
    return row


def check_project(row: Any, name: str) -> dict[str, Any]:
    """Validate a project record against its external key."""
    from . import tasks

    if not isinstance(row, dict) or row.get("name") != name:
        raise usage("cct db: project key/name disagree")
    names.validate_name(name, what="project")
    dbsmall.check_v1(row, "project")
    _texts(row, _PROJECT_TEXT)
    if row.get("tier", "tier1_bare") not in tasks.TIERS:
        raise usage("cct db: invalid project tier")
    if row.get("status", "active") not in tasks._PROJECT_STATUSES:  # noqa: SLF001 -- file contract
        raise usage("cct db: invalid project status")
    if row.get("path") and not os.path.isabs(row["path"]):
        raise usage("cct db: project path must be absolute")
    dbsmall.encode(row)
    return row


def check_document(store: str, doc: dict[str, Any]) -> None:
    """Validate all rows of a legacy task or project document."""
    dbsmall.check_v1(doc, "document")
    if store == "tasks":
        project = names.validate_name(dbsmall.string_field(doc.get("project"), "project"))
        _positive(doc.get("next", 1), "next")
        if not isinstance(doc.get("tasks"), list):
            raise usage("cct db: tasks must be an array")
        seen = set()
        for raw in doc["tasks"]:
            row = check_task(raw, project)
            if row["num"] in seen:
                raise usage("cct db: duplicate task number in document")
            seen.add(row["num"])
    else:
        if not isinstance(doc.get("projects"), dict):
            raise usage("cct db: projects must be an object")
        for name, row in doc["projects"].items():
            check_project(row, name)


def task_projects(con: sqlite3.Connection) -> list[str]:
    """Return the task project keys in mirror order."""
    return [r[0] for r in con.execute("SELECT project FROM task_documents ORDER BY project")]


def task_document(con: sqlite3.Connection, project: str) -> dict[str, Any]:
    """Reassemble a project task file from its header and task rows."""
    row = con.execute("SELECT body FROM task_documents WHERE project=?", (project,)).fetchone()
    head = json.loads(row["body"]) if row else {"v": 1, "project": project, "next": 1}
    rows = con.execute("SELECT body FROM tasks WHERE project=? ORDER BY num", (project,)).fetchall()
    return {**head, "tasks": [json.loads(r["body"]) for r in rows]}


def project_document(con: sqlite3.Connection) -> dict[str, Any]:
    """Reassemble the project registry with its header extensions."""
    row = con.execute("SELECT body FROM projects_document WHERE singleton=1").fetchone()
    head = json.loads(row["body"]) if row else {"v": 1}
    rows = con.execute("SELECT name, body FROM projects ORDER BY name").fetchall()
    return {**head, "projects": {r["name"]: json.loads(r["body"]) for r in rows}}


def read_tasks(cfg: Config, project: str) -> dict[str, Any]:
    """Read a project's tasks from this host's DB view."""
    with contextlib.closing(dbsmall.open_store(cfg)) as con:
        return task_document(con, project)


def title(cfg: Config, project: str, num: int) -> str:
    """Best-effort display enrichment: never wait for a first pull."""
    try:
        con = db.open_local(cfg)
        if con is None:
            return ""
        with contextlib.closing(con):
            row = con.execute(
                "SELECT json_extract(body, '$.title') FROM tasks WHERE project=? AND num=?",
                (project, num),
            ).fetchone()
    except (CctError, OverflowError, sqlite3.Error):
        return ""
    return str(row[0] or "") if row else ""


def task_files(cfg: Config) -> list[str]:
    """Supply legacy filenames from DB keys for the task listing."""
    with contextlib.closing(dbsmall.open_store(cfg)) as con:
        return [p + ".json" for p in task_projects(con)]


def read_projects(cfg: Config) -> dict[str, Any]:
    """Read the project registry from this host's DB view."""
    with contextlib.closing(dbsmall.open_store(cfg)) as con:
        return project_document(con)


def _task_save(con: sqlite3.Connection, op: dict[str, Any], row: dict[str, Any]) -> None:
    con.execute(
        "INSERT INTO tasks(id, project, num, body, org, fleet, seq) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET body=excluded.body, org=excluded.org, "
        "fleet=excluded.fleet, seq=excluded.seq",
        (
            row["id"],
            row["project"],
            row["num"],
            dbsmall.encode(row),
            row.get("org", ""),
            row.get("fleet", ""),
            dbsmall.seq_for(con, op),
        ),
    )


def _head_save(con: sqlite3.Connection, op: dict[str, Any], doc: dict[str, Any]) -> None:
    head = {k: v for k, v in doc.items() if k != "tasks"}
    con.execute(
        "INSERT INTO task_documents(project, next, body, seq) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(project) DO UPDATE SET next=excluded.next, body=excluded.body, "
        "seq=excluded.seq",
        (head["project"], head["next"], dbsmall.encode(head), dbsmall.seq_for(con, op)),
    )


def _project_save(
    cfg: Config, con: sqlite3.Connection, op: dict[str, Any], row: dict[str, Any]
) -> None:
    check_project(row, row["name"])
    if row.get("org") and db.enabled(cfg, "orgs"):
        db._need_org(con, row["org"])  # noqa: SLF001 -- primary registry invariant
    con.execute(
        "INSERT INTO projects(name, body, org, fleet, seq) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(name) DO UPDATE SET body=excluded.body, org=excluded.org, "
        "fleet=excluded.fleet, seq=excluded.seq",
        (
            row["name"],
            dbsmall.encode(row),
            row.get("org", ""),
            row.get("fleet", ""),
            dbsmall.seq_for(con, op),
        ),
    )


def _add(con: sqlite3.Connection, op: dict[str, Any]) -> dict[str, Any]:
    args = op["args"]
    project = names.validate_name(dbsmall.string_field(args.get("project"), "project"))
    doc = task_document(con, project)
    num = max(doc["next"], max((r["num"] + 1 for r in doc["tasks"]), default=1))
    stamp, by = (
        dbsmall.string_field(args.get("ts"), "ts"),
        dbsmall.string_field(args.get("by"), "by", empty=True),
    )
    row = {
        "v": 1,
        "id": f"{project}-{num}",
        "project": project,
        "num": num,
        "title": dbsmall.string_field(args.get("title"), "title"),
        "description": args.get("description", ""),
        "status": "todo",
        "priority": args.get("priority", "medium"),
        "assigned_to": args.get("assigned_to", ""),
        "role_for": args.get("role_for", ""),
        "depends_on": args.get("depends_on", []),
        "ref": args.get("ref", ""),
        "created_by": by,
        "source": "cct",
        "created_at": stamp,
        "updated_at": stamp,
        "closed_at": "",
        "history": [{"ts": stamp, "by": by, "status": "todo", "note": ""}],
        **_private_stamp(args, {}),
    }
    check_task(row, project)
    _task_save(con, op, row)
    doc["next"] = num + 1
    _head_save(con, op, doc)
    return row


def _status(con: sqlite3.Connection, op: dict[str, Any]) -> dict[str, Any]:
    from . import tasks

    args = op["args"]
    project = names.validate_name(dbsmall.string_field(args.get("project"), "project"))
    num = _positive(args.get("num"), "num")
    found = con.execute(
        "SELECT body FROM tasks WHERE project=? AND num=?", (project, num)
    ).fetchone()
    if found is None:
        raise usage(f"cct task: no task {project}-{num}")
    row: dict[str, Any] = json.loads(found["body"])
    status = tasks._status_word(dbsmall.string_field(args.get("status"), "status"))  # noqa: SLF001 -- file aliases
    stamp = dbsmall.string_field(args.get("ts"), "ts")
    by = dbsmall.string_field(args.get("by"), "by", empty=True)
    note = dbsmall.string_field(args.get("note", ""), "note", empty=True)
    row.update(
        status=status, updated_at=stamp, closed_at=stamp if status in ("done", "archived") else ""
    )
    if args.get("assigned_to") is not None:
        row["assigned_to"] = args["assigned_to"]
    row.update(_private_stamp(args, row))
    row.setdefault("history", []).append({"ts": stamp, "by": by, "status": status, "note": note})
    check_task(row, project)
    _task_save(con, op, row)
    return row


def _register(cfg: Config, con: sqlite3.Connection, op: dict[str, Any]) -> dict[str, Any]:
    args = op["args"]
    name = names.validate_name(dbsmall.string_field(args.get("name"), "name"))
    _texts(args, _PROJECT_TEXT)
    found = con.execute("SELECT body FROM projects WHERE name=?", (name,)).fetchone()
    prior = json.loads(found["body"]) if found else {}
    stamp = dbsmall.string_field(args.get("ts"), "ts")
    root = dbsmall.string_field(args.get("root"), "root")
    row = {
        **prior,
        "v": 1,
        "name": name,
        **{
            key: args.get(key) or prior.get(key) or default
            for key, default in {
                "fleet": "",
                "tier": "tier1_bare",
                "review_target": "",
                "path": os.path.join(root, name),
                "org": "",
                "display_name": name,
                "registered_by": "",
            }.items()
        },
        "status": prior.get("status") or "active",
        "source": prior.get("source") or "cct",
        "created_at": prior.get("created_at") or stamp,
        "updated_at": stamp,
        **_private_stamp(args, prior),
    }
    _project_save(cfg, con, op, row)
    return row


def _import_tasks(con: sqlite3.Connection, op: dict[str, Any]) -> dict[str, Any]:
    incoming = dbsmall.object_body(op["args"].get("body"))
    check_document("tasks", incoming)
    current = task_document(con, incoming["project"])
    if op["args"].get("reconcile"):
        dbsmall.check_reconcile(current, incoming, "tasks")
    rows = {r["num"]: r for r in current["tasks"]}
    rows.update({r["num"]: r for r in incoming["tasks"]})
    doc = {**current, **incoming, "tasks": list(rows.values())}
    doc["next"] = max([current["next"], incoming.get("next", 1), *(n + 1 for n in rows)])
    for row in doc["tasks"]:
        _task_save(con, op, row)
    _head_save(con, op, doc)
    return doc


def _import_projects(cfg: Config, con: sqlite3.Connection, op: dict[str, Any]) -> dict[str, Any]:
    incoming = dbsmall.object_body(op["args"].get("body"))
    check_document("projects", incoming)
    current = project_document(con)
    for row in incoming["projects"].values():
        _project_save(cfg, con, op, row)
    head = {**current, **incoming}
    head.pop("projects")
    con.execute(
        "INSERT OR REPLACE INTO projects_document VALUES (1, ?, ?)",
        (dbsmall.encode(head), dbsmall.seq_for(con, op)),
    )
    return project_document(con)


def apply(cfg: Config, con: sqlite3.Connection, op: dict[str, Any]) -> str:
    """Dispatch a validated task or project intent within the apply savepoint."""
    if op["store"] == "tasks":
        if op["op"] == "add":
            result = _add(con, op)
        elif op["op"] == "status":
            result = _status(con, op)
        else:
            result = _import_tasks(con, op)
    else:
        result = (
            _register(cfg, con, op) if op["op"] == "register" else _import_projects(cfg, con, op)
        )
    if op["op"] != "import":
        dbsmall.receipt(con, op, result)
    return db.APPLIED
