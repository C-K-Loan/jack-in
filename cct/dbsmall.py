"""Schema-6 class-A stores: scoped settings and small legacy configuration documents.

All mutations are primary-side intents. Files are guarded mirrors, never a fallback after a
failed through-write. Task/project row operations live in dbtasks; the transport, receipts,
import surface and mirror guard are shared here.
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from typing import TYPE_CHECKING, Any

from . import db, dbalerts, dbconflicts, dbq
from .errors import CctError, failed, usage
from .jsonio import read_json, write_json_atomic
from .procutil import sha256_file as _sha_file

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

CONFIGS = {
    "fleet_repos": ("CCT_DASH_FLEET_REPOS", "fleet-repos.json"),
    "account_ownership": ("CCT_ACCT_MAP", "fleet-accounts.json"),
    "dash_org_assign": ("CCT_DASH_ORG_ASSIGN", "dash-org-assign.json"),
    "dash_favorites": ("CCT_DASH_FAVS", "dash-favs.json"),
    "dash_archive": ("CCT_DASH_NEEDS_ARCHIVE", "dash-needs-archive.json"),
}
_SCHEMA = 6
STORES = ("tasks", "projects", "settings", *CONFIGS)
SCOPE_KINDS = ("fleet", "org", "account", "global")
_FLEET = re.compile(r"[A-Za-z0-9._-]{1,100}")
_FAV = re.compile(r"[A-Za-z0-9._:-]{1,120}")

DDL = """
CREATE TABLE IF NOT EXISTS small_receipts (
  seq INTEGER PRIMARY KEY REFERENCES ops(seq),
  body TEXT NOT NULL CHECK (json_valid(body))
);
CREATE TABLE IF NOT EXISTS settings (
  scope_kind TEXT NOT NULL CHECK (scope_kind IN ('fleet','org','account','global')
    AND scope_kind IS json_extract(body, '$.scope_kind')),
  scope TEXT NOT NULL CHECK (scope IS json_extract(body, '$.scope')
    AND ((scope_kind = 'global' AND scope = '') OR (scope_kind <> 'global' AND length(scope) > 0))),
  key TEXT NOT NULL CHECK (length(key) BETWEEN 1 AND 200 AND key IS json_extract(body, '$.key')),
  body TEXT NOT NULL CHECK (json_valid(body) AND json_type(body, '$.value') IS NOT NULL),
  seq INTEGER NOT NULL REFERENCES ops(seq),
  PRIMARY KEY (scope_kind, scope, key)
);
CREATE TABLE IF NOT EXISTS settings_document (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  body TEXT NOT NULL CHECK (json_valid(body) AND json_type(body) = 'object'),
  seq INTEGER NOT NULL REFERENCES ops(seq)
);
""" + "\n".join(
    f"CREATE TABLE IF NOT EXISTS {store} (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
    "body TEXT NOT NULL CHECK (json_valid(body) AND json_type(body) = 'object'), "
    "seq INTEGER NOT NULL REFERENCES ops(seq));"
    for store in CONFIGS
)


def encode(value: Any) -> str:
    """Strict JSON; unknown keys/values remain intact, non-JSON NaN/Infinity do not."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as e:
        raise usage(f"cct db: invalid JSON value: {e}") from None


def object_body(body: str) -> dict[str, Any]:
    """Decode and validate one JSON object without discarding extensions."""
    try:
        value = json.loads(body)
    except (TypeError, ValueError):
        raise usage("cct db: body must be a JSON object") from None
    if not isinstance(value, dict):
        raise usage("cct db: body must be a JSON object")
    encode(value)
    return value


def open_store(cfg: Config) -> sqlite3.Connection:
    """Open a schema-6 read snapshot."""
    return _snapshot(db.open_read(cfg))


def _snapshot(con: sqlite3.Connection) -> sqlite3.Connection:
    if con.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA:
        con.close()
        raise usage("cct db: small stores need schema 6 — migrate primary and cct db pull")
    con.execute("BEGIN")  # one stable view for a document header and its rows
    return con


def settings_quietly(cfg: Config) -> list[dict[str, Any]]:
    """Every settings row, creating no file in the DB folder (`db.read_quietly`)."""
    got: list[dict[str, Any]] = db.read_quietly(
        cfg, lambda con: settings_doc(_snapshot(con))["settings"]
    )
    return got


def seq_for(con: sqlite3.Connection, op: dict[str, Any]) -> int:
    """Return the audit sequence reserved for this handler."""
    return int(con.execute("SELECT seq FROM ops WHERE op_id = ?", (op["op_id"],)).fetchone()[0])


def receipt(con: sqlite3.Connection, op: dict[str, Any], result: Any) -> None:
    """Save a write result in the same transaction as the mutation."""
    con.execute(
        "INSERT INTO small_receipts(seq, body) VALUES (?, ?)", (seq_for(con, op), encode(result))
    )


def write(cfg: Config, store: str, verb: str, args: dict[str, Any]) -> dict[str, Any]:
    """One through-write, then its exact committed result (not a later host's row)."""
    from . import orgs

    db.require_enabled(cfg, f"db {store}", store)
    op = db.make_op(cfg, store, verb, args, writer=dbq.writer_label(cfg))
    results = orgs.write_ops(cfg, f"{store} {verb}", [op])
    refresh(cfg, results)
    try:
        with contextlib.closing(open_store(cfg)) as con:
            row = con.execute(
                "SELECT body FROM small_receipts WHERE seq = ?", (results[0]["seq"],)
            ).fetchone()
    except (CctError, sqlite3.Error) as e:
        raise failed(f"cct db: applied on primary; local verification failed: {e}") from None
    if row is None:
        raise failed("cct db: applied on primary; pull the replica to verify the committed result")
    result: dict[str, Any] = json.loads(row["body"])
    return result


def refresh(cfg: Config, results: list[dict[str, Any]]) -> None:
    """Pull after a write only when its inline snapshot did not reach the sequence."""
    if results and not db.is_primary(cfg):
        seq = max(r["seq"] for r in results)
        if int(db.replica_meta(cfg).get("seq") or 0) < seq:
            try:
                db.pull(cfg)
            except CctError as e:
                raise failed(f"cct db: applied on primary; replica refresh failed: {e}") from None


def path(cfg: Config, store: str) -> str:
    """Resolve the same legacy mirror path used by its reader."""
    if store == "projects":
        return cfg.projects_file
    if store == "settings":
        key, filename = "CCT_SETTINGS_FILE", "settings.json"
    elif store == "account_ownership":
        return cfg.acct_map
    else:
        key, filename = CONFIGS[store]
    root = cfg.cct_dir if store == "settings" else os.path.join(cfg.home, ".cct")
    value = cfg.env.get(key) or os.path.join(root, filename)
    return os.path.expanduser(os.path.expandvars(value))


def config_doc(con: sqlite3.Connection, store: str) -> dict[str, Any]:
    """Read the current whole configuration document."""
    if store not in CONFIGS:
        raise usage(f"cct db: unknown config store {store!r}")
    row = con.execute(f"SELECT body FROM {store} WHERE singleton = 1").fetchone()  # noqa: S608 -- closed CONFIGS
    doc: dict[str, Any] = json.loads(row["body"]) if row else {}
    return doc


def read_config(cfg: Config, store: str) -> dict[str, Any]:
    """Read a configuration document from this host's DB view."""
    with contextlib.closing(open_store(cfg)) as con:
        return config_doc(con, store)


def string_field(value: Any, key: str, *, empty: bool = False) -> str:
    """Validate a known text field without coercing its type."""
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise usage(f"cct db: {key} must be a {'possibly empty ' if empty else 'non-empty '}string")
    return value


def check_setting(row: Any) -> dict[str, Any]:
    """Validate the scoped identity and arbitrary JSON value."""
    if not isinstance(row, dict) or row.get("scope_kind") not in SCOPE_KINDS or "value" not in row:
        raise usage("cct settings: row needs scope_kind, scope, key and value")
    scope = string_field(row.get("scope"), "scope", empty=row["scope_kind"] == "global")
    if row["scope_kind"] == "global" and scope:
        raise usage("cct settings: global scope must be empty")
    if len(string_field(row.get("key"), "key")) > 200:
        raise usage("cct settings: key is longer than 200 characters")
    encode(row)
    return row


def settings_doc(con: sqlite3.Connection) -> dict[str, Any]:
    """Reassemble the settings file with its original envelope extensions."""
    row = con.execute("SELECT body FROM settings_document WHERE singleton = 1").fetchone()
    head = json.loads(row["body"]) if row else {"v": 1}
    rows = con.execute("SELECT body FROM settings ORDER BY scope_kind, scope, key").fetchall()
    return {**head, "settings": [json.loads(r["body"]) for r in rows]}


def _setting_save(con: sqlite3.Connection, op: dict[str, Any], row: dict[str, Any]) -> None:
    con.execute(
        "INSERT INTO settings(scope_kind, scope, key, body, seq) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(scope_kind, scope, key) DO UPDATE SET body=excluded.body, seq=excluded.seq",
        (row["scope_kind"], row["scope"], row["key"], encode(row), seq_for(con, op)),
    )


def judged(rows: list[dict[str, Any]], registry: dict[str, Any]) -> dict[str, str]:
    """What a write of a cell key is judged by: every cell row, and which org has which fleet.

    Two digests: an org registry may live in a file while the settings are in the DB.
    """
    from . import isolation

    cells = [
        [r["scope_kind"], r["scope"], r["key"], r["value"]]
        for r in rows
        if isolation.guarded_verb(r["key"])
    ]
    places = [
        [
            str(r.get("org") or ""),
            str(r.get("folder") or ""),
            sorted(map(str, r.get("fleets") or ())),
        ]
        for r in registry.get("orgs") or ()
        if isinstance(r, dict)
    ]

    def sha(items: list[list[Any]]) -> str:
        text = json.dumps(sorted(items, key=lambda i: i[:3]), sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()

    return {"cells": sha(cells), "orgs": sha(places)}


def _refuse_misjudged(con: sqlite3.Connection, key: str, seen: Any) -> None:
    """Refuse a cell key whose writer judged it by other rows than the ones in this DB.

    `cct org set-isolation` and its like ask "does this loosen?" on the host that types them, which
    reads its own copy. An old copy, or one a caller points `CCT_DB_DIR` or `CCT_DIR` at, can say
    the box is off already; the write would then land here with nobody asked.
    """
    from . import isolation

    verb = isolation.guarded_verb(key)
    if not verb:
        return
    registry = db.orgs_doc(con)
    own = judged(settings_doc(con)["settings"], registry)
    if not registry["orgs"]:  # the registry is not kept in this DB: nothing to compare with
        own.pop("orgs")
    if not isinstance(seen, dict) or any(seen.get(k) != v for k, v in own.items()):
        raise usage(
            f"{key}: the host that sent this judged it by other settings or orgs than the primary"
            f" has. Nothing was changed. Run `cct db pull` there and `{verb}` again, without CCT_*"
            " settings in front; an older cct sends no judgement and must be updated"
        )


def _apply_setting(con: sqlite3.Connection, op: dict[str, Any], *, judge: bool = True) -> str:
    args = {k: v for k, v in op["args"].items() if k != "judged"}
    row = check_setting(args)
    if judge:
        _refuse_misjudged(con, row["key"], op["args"].get("judged"))
    prior = con.execute(
        "SELECT body FROM settings WHERE scope_kind=? AND scope=? AND key=?",
        (row["scope_kind"], row["scope"], row["key"]),
    ).fetchone()
    saved = {**(json.loads(prior["body"]) if prior else {}), **row}
    _setting_save(con, op, saved)
    receipt(con, op, saved)
    return db.APPLIED


def _fleet(value: Any) -> str:
    fleet = string_field(value, "fleet")
    if not _FLEET.fullmatch(fleet):
        raise usage("cct db: invalid fleet name")
    return fleet


def _check_favs(favs: Any) -> None:
    if (
        not isinstance(favs, list)
        or len(favs) > 500
        or not all(isinstance(f, str) and _FAV.fullmatch(f) for f in favs)
    ):
        raise usage("cct db: invalid favorites")


def _check_archive(archived: Any) -> None:
    if not isinstance(archived, dict):
        raise usage("cct db: archived must be an object")
    total = 0
    for fleet, rows in archived.items():
        _fleet(fleet)
        if not isinstance(rows, dict):
            raise usage("cct db: archive fleet must be an object")
        if len(rows) > 100:
            raise usage("cct db: too many archived items in one fleet")
        total += len(rows)
        for item, row in rows.items():
            string_field(item, "item")
            if not isinstance(row, dict) or type(row.get("ts")) not in (int, float):
                raise usage("cct db: archived item needs a numeric ts")
    if len(archived) > 200 or total > 400:
        raise usage("cct db: too many archived items")


def check_v1(doc: dict[str, Any], label: str) -> None:
    """Refuse a newer or malformed known envelope/record version."""
    v = doc.get("v", 1)
    if type(v) is not int or v != 1:
        raise usage(f"cct db: {label} v must be 1")


def check_config(store: str, doc: dict[str, Any]) -> None:
    """Check known overlay fields while retaining opaque fields."""
    if store in ("dash_org_assign", "dash_archive"):
        check_v1(doc, "overlay")
    if store == "dash_org_assign":
        assign = doc.get("assign", {})
        if not isinstance(assign, dict):
            raise usage("cct db: assign must be an object")
        if len(assign) > 500:
            raise usage("cct db: too many assignments")
        for fleet, org in assign.items():
            _fleet(fleet)
            string_field(org, "org")
    elif store == "dash_favorites":
        if doc.get("favs") is not None:
            _check_favs(doc["favs"])
        if doc.get("active", "all") not in ("all", "active", "inactive"):
            raise usage("cct db: invalid active mode")
        if "updated" in doc and type(doc["updated"]) is not int:
            raise usage("cct db: updated must be an integer")
    elif store == "dash_archive":
        _check_archive(doc.get("archived", {}))
    encode(doc)


def _map_patch(doc: dict[str, Any], args: dict[str, Any]) -> int:
    key = string_field(args.get("key"), "key")
    if args.get("action") == "remove":
        present = key in doc
        doc.pop(key, None)
        return int(present)
    if "value" not in args:
        raise usage("cct db edit: put needs value")
    doc[key] = args["value"]
    return 1


def _assign(doc: dict[str, Any], args: dict[str, Any]) -> int:
    fleet = _fleet(args.get("fleet"))
    org = string_field(args.get("org"), "org", empty=True)
    assign = doc.setdefault("assign", {})
    if org and org != args.get("base_org"):
        assign[fleet] = org
    else:
        assign.pop(fleet, None)
    doc.setdefault("v", 1)
    return 1


def _favorites(doc: dict[str, Any], args: dict[str, Any]) -> int:
    favs, active = args.get("favs"), args.get("active")
    if favs is None and active is None:
        raise usage("cct db: send favs and/or active")
    if favs is not None:
        _check_favs(favs)
        doc["favs"] = sorted(set(favs))
    if active is not None:
        doc["active"] = active
    doc.setdefault("active", "all")
    doc["updated"] = args.get("updated")
    return 1


def _archive(doc: dict[str, Any], args: dict[str, Any]) -> int:
    mode, items, stamp = args.get("mode"), args.get("items"), args.get("ts")
    if (
        mode not in ("archive", "unarchive")
        or not isinstance(items, list)
        or not 0 < len(items) <= 200
    ):
        raise usage("cct db: invalid archive request")
    archived = doc.setdefault("archived", {})
    changed = 0
    for item in items:
        if not isinstance(item, dict):
            raise usage("cct db: archive item must be an object")
        fleet = _fleet(item.get("fleet"))
        name = string_field(item.get("item"), "item")
        if mode == "archive":
            rows = archived.setdefault(fleet, {})
            rows[name] = {**rows.get(name, {}), "ts": stamp}
            changed += 1
        elif name in archived.get(fleet, {}):
            del archived[fleet][name]
            changed += 1
    doc["archived"] = {f: rows for f, rows in archived.items() if rows}
    doc.setdefault("v", 1)
    return changed


_EDITS = {
    "fleet_repos": {"put": _map_patch, "remove": _map_patch},
    "account_ownership": {"put": _map_patch, "remove": _map_patch},
    "dash_org_assign": {"assign": _assign},
    "dash_favorites": {"favorites": _favorites},
    "dash_archive": {"archive": _archive},
}


def _config_save(con: sqlite3.Connection, op: dict[str, Any], body: str) -> None:
    store = op["store"]
    con.execute(
        f"INSERT INTO {store}(singleton, body, seq) VALUES (1, ?, ?) "  # noqa: S608 -- closed CONFIGS
        "ON CONFLICT(singleton) DO UPDATE SET body=excluded.body, seq=excluded.seq",
        (body, seq_for(con, op)),
    )


def apply_config(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    """Apply a config import or primary-side edit."""
    store, args = op["store"], op["args"]
    if op["op"] == "import":
        body = args.get("body")
        doc = object_body(body)
        check_config(store, doc)
        _config_save(con, op, body)
        return db.APPLIED
    doc = config_doc(con, store)
    check_config(store, doc)
    action = string_field(args.get("action"), "action")
    mutate = _EDITS[store].get(action)
    if mutate is None:
        raise usage(f"cct db: unsupported {store} action {action!r}")
    changed = mutate(doc, args)
    check_config(store, doc)
    _config_save(con, op, encode(doc))
    receipt(con, op, {"document": doc, "changed": changed})
    return db.APPLIED


def check_settings(doc: dict[str, Any]) -> None:
    """Validate a full settings import before touching any row."""
    check_v1(doc, "settings document")
    rows = doc.get("settings")
    if not isinstance(rows, list):
        raise usage("cct settings import: settings must be an array")
    seen = set()
    for raw in rows:
        row = check_setting(raw)
        key = (row["scope_kind"], row["scope"], row["key"])
        if key in seen:
            raise usage("cct settings import: duplicate scoped key")
        seen.add(key)


def reconcile_conflicts(
    current: dict[str, Any], incoming: dict[str, Any], rows: str
) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Return every ambiguous replacement; no record has a trustworthy recovery clock."""
    conflicts = []
    for key, value in incoming.items():
        if (
            key not in (rows, "next")
            and key in current
            and not dbconflicts.same(current[key], value)
        ):
            conflicts.append((f"document field {key!r}", {key: value}, {key: current[key]}))
    if rows == "tasks":
        prior = {r["id"]: r for r in current[rows]}
        pending = {r["id"]: r for r in incoming[rows]}
    else:
        prior = {(r["scope_kind"], r["scope"], r["key"]): r for r in current[rows]}
        pending = {(r["scope_kind"], r["scope"], r["key"]): r for r in incoming[rows]}
    conflicts.extend(
        (f"{rows} record {key!r}", value, prior[key])
        for key, value in pending.items()
        if key in prior and not dbconflicts.same(prior[key], value)
    )
    return conflicts


def check_reconcile(current: dict[str, Any], incoming: dict[str, Any], rows: str) -> None:
    """Recheck all replacements inside the primary transaction, including stale previews."""
    conflicts = reconcile_conflicts(current, incoming, rows)
    if conflicts:
        raise usage(f"cct db reconcile: {conflicts[0][0]} differs; DB kept")


def apply_settings_import(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    """Upsert scoped records and retain their envelope extensions."""
    doc = object_body(op["args"].get("body"))
    check_settings(doc)
    _refuse_cell_keys(con, doc)
    if op["args"].get("reconcile"):
        check_reconcile(settings_doc(con), doc, "settings")
    for row in doc["settings"]:
        _setting_save(con, op, row)
    head = {k: v for k, v in {**settings_doc(con), **doc}.items() if k != "settings"}
    con.execute(
        "INSERT OR REPLACE INTO settings_document VALUES (1, ?, ?)",
        (encode(head), seq_for(con, op)),
    )
    return db.APPLIED


def vocabulary(cfg: Config, *, judge: bool = True) -> dict[str, dict[str, Callable[..., str]]]:
    """Build the closed schema-6 handler vocabulary."""
    from . import dbtasks

    def apply(con: sqlite3.Connection, op: dict[str, Any]) -> str:
        try:
            if op["store"] in CONFIGS:
                return apply_config(con, op)
            if op["store"] == "settings":
                if op["op"] == "set":
                    return _apply_setting(con, op, judge=judge)
                return apply_settings_import(con, op)
            return dbtasks.apply(cfg, con, op)
        except (CctError, TypeError, ValueError, KeyError) as e:
            raise db.RefusedError(str(e)) from None

    return {
        **{store: {"edit": apply, "import": apply} for store in CONFIGS},
        "settings": {"set": apply, "import": apply},
        "tasks": {"add": apply, "status": apply, "import": apply},
        "projects": {"register": apply, "import": apply},
    }


def mirror_documents(
    cfg: Config, con: sqlite3.Connection
) -> list[tuple[str, str, str, dict[str, Any]]]:
    """Read every enabled legacy document from one DB snapshot."""
    from . import dbtasks

    out: list[tuple[str, str, str, dict[str, Any]]] = []
    for store in STORES:
        if not db.enabled(cfg, store):
            continue
        if store == "tasks":
            out.extend(
                (
                    store,
                    project,
                    os.path.join(cfg.task_dir, project + ".json"),
                    dbtasks.task_document(con, project),
                )
                for project in dbtasks.task_projects(con)
            )
        elif store == "projects":
            out.append((store, "document", path(cfg, store), dbtasks.project_document(con)))
        elif store == "settings":
            out.append((store, "document", path(cfg, store), settings_doc(con)))
        # An enabled but not imported config must not replace the only retained file.
        elif con.execute(f"SELECT 1 FROM {store}").fetchone():  # noqa: S608 -- closed STORES
            out.append((store, "document", path(cfg, store), config_doc(con, store)))
    return out


def export(
    cfg: Config, meta: dict[str, Any], *, force: bool = False, out: Any | None = None
) -> None:
    """Write guarded mirrors and retain a candidate beside each hand edit."""
    out = sys.stderr if out is None else out
    if not any(db.enabled(cfg, s) for s in STORES):
        return
    with contextlib.closing(db.open_read(cfg)) as con:
        if con.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA:
            return
        con.execute("BEGIN")
        docs = mirror_documents(cfg, con)
    mirrors = meta.setdefault("mirrors", {})
    conflicts = meta.setdefault("small_conflicts", {})
    for store, key, filename, doc in docs:
        ident = f"small/{store}/{key}"
        current = _sha_file(filename)
        # An unreadable existing file is a hand edit too, not permission to replace it.
        edited = os.path.lexists(filename) and not db.mirror_is_ours(meta, ident, current)
        if edited and not force and (current is None or not _same_document(filename, doc)):
            write_json_atomic(filename + ".db-export", doc, indent=2)
            conflicts[ident] = filename
            print(
                f"cct db: {filename} mirror-diverged — NOT overwritten; "
                f"adopt with db import {store} <file> --apply, or db pull --force-mirror",
                file=out,
            )
            dbalerts.mirror(cfg, filename, current or "unreadable")
            continue
        if (
            store == "dash_favorites"
            and current is not None
            and _favorite_count(doc) < _favorite_count(read_json(filename))
        ):
            with contextlib.suppress(OSError):
                shutil.copyfile(filename, filename + ".prev")
        if edited and not _same_document(filename, doc):
            db.keep_aside(filename, out)
        new_sha = db._sha(json.dumps(doc, indent=2))  # noqa: SLF001
        db.mirror_stamp(cfg, meta, ident, new_sha, None if edited else current)
        write_json_atomic(filename, doc, indent=2)
        mirrors[ident] = _sha_file(filename)
        dbalerts.mirror(cfg, filename, None)
        conflicts.pop(ident, None)
        with contextlib.suppress(OSError):
            os.unlink(filename + ".db-export")


def _same_document(filename: str, doc: dict[str, Any]) -> bool:
    return json.dumps(read_json(filename), sort_keys=True) == json.dumps(doc, sort_keys=True)


def _favorite_count(doc: Any) -> int:
    favs = doc.get("favs") if isinstance(doc, dict) else None
    return len(favs) if isinstance(favs, list) else 0


def diverged(cfg: Config) -> list[str]:
    """Inspect local hashes/candidates only; status never opens or bootstraps a replica."""
    meta = db.replica_meta(cfg)
    found: set[str] = set()
    for store in STORES:
        if not db.enabled(cfg, store):
            continue
        prefix = f"small/{store}/"
        found.update(
            filename
            for key, filename in (meta.get("small_conflicts") or {}).items()
            if key.startswith(prefix)
        )
        for key in meta.get("mirrors") or {}:
            if not key.startswith(prefix):
                continue
            filename = (
                os.path.join(cfg.task_dir, key[len(prefix) :] + ".json")
                if store == "tasks"
                else path(cfg, store)
            )
            if os.path.lexists(filename) and not db.mirror_is_ours(meta, key, _sha_file(filename)):
                found.add(filename)
    return sorted(found)


_HEAD_FIELDS = {
    "tasks": {"v", "project", "next", "tasks"},
    "projects": {"v", "projects"},
    "settings": {"v", "settings"},
    "dash_org_assign": {"v", "assign"},
    "dash_favorites": {"favs", "active", "updated"},
    "dash_archive": {"v", "archived"},
}


def _refuse_conflicts(conflicts: list[str]) -> None:
    if conflicts:
        raise usage(f"cct db reconcile: {len(conflicts)} conflict(s); DB kept; nothing applied")


def _refuse_cell_keys(con: sqlite3.Connection, doc: dict[str, Any]) -> None:
    """An import may not add or change a cell key (`isolation*`, `net`): human-gated verbs.

    Asked by the importer, and again where the op is applied: it may come from an older host.
    """
    from . import isolation

    current = {(r["scope_kind"], r["scope"], r["key"]): r for r in settings_doc(con)["settings"]}
    for row in doc["settings"]:
        if (
            isolation.guarded_verb(row["key"])
            and current.get((row["scope_kind"], row["scope"], row["key"])) != row
        ):
            isolation.refuse_generic(row["key"])


def import_files(
    cfg: Config, store: str, source: str, *, apply: bool, reconcile: bool = False
) -> int:
    """Preview or atomically import validated legacy-shaped documents."""
    from . import dbtasks, orgs

    if store not in STORES:
        raise usage(f"cct db import: store must be one of {', '.join(STORES)}")
    if reconcile and store not in ("tasks", "settings"):
        raise usage("cct db import: --reconcile supports tasks and settings")
    db.require_enabled(cfg, f"db import {store}", store)
    source = source or (cfg.task_dir if store == "tasks" else path(cfg, store))
    files = sorted(glob.glob(os.path.join(source, "*.json"))) if os.path.isdir(source) else [source]
    ops = []
    conflicts = []
    for filename in files:
        try:
            with open(filename, encoding="utf-8") as fh:
                body = fh.read()
        except OSError as e:
            raise usage(f"cct db import: cannot read {filename}: {e}") from None
        doc = object_body(body)
        if store in ("tasks", "projects"):
            dbtasks.check_document(store, doc)
            if store == "tasks" and os.path.basename(filename) != doc["project"] + ".json":
                raise usage("cct db import: task filename must match document.project")
        elif store == "settings":
            check_settings(doc)
            with contextlib.closing(open_store(cfg)) as con:
                _refuse_cell_keys(con, doc)
        else:
            check_config(store, doc)
        for key in sorted(doc.keys() - _HEAD_FIELDS.get(store, set(doc))):
            print(f"cct db import: NOTE {filename}: carried verbatim: {key}", file=sys.stderr)
        if reconcile:
            with contextlib.closing(open_store(cfg)) as con:
                current = (
                    dbtasks.task_document(con, doc["project"])
                    if store == "tasks"
                    else settings_doc(con)
                )
                for label, mirror, prior in reconcile_conflicts(current, doc, store):
                    conflicts.append(label)
                    dbconflicts.report(f"{filename}: {label}", mirror, prior, sys.stdout)
        print(f"  import {store}: {filename} (all extension keys carried verbatim)")
        args = {"body": body, **({"reconcile": True} if reconcile else {})}
        ops.append(db.make_op(cfg, store, "import", args, writer=dbq.writer_label(cfg)))
    _refuse_conflicts(conflicts)
    if not apply:
        print(
            f"cct db import: dry run — {len(ops)} document(s), nothing written; use --apply",
            file=sys.stderr,
        )
        return 0
    refresh(cfg, orgs.write_ops(cfg, f"db import {store}", ops, atomic=True))
    print(f"cct db import: {len(ops)} document(s) applied", file=sys.stderr)
    return 0
