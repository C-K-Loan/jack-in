"""cct db — the central source-of-truth SQLite (#122); pilot store = the org registry (#121).

DESIGN-DB.md is the contract; this module is its §2-§4 and §6. ONE primary file lives on the
primary host (`CCT_DB_PRIMARY=local`) and is opened writable by exactly one function here
(`_connect_rw`, reached from `apply`, `init` and `restore`). Every other host holds a REPLICA: a
`VACUUM INTO` snapshot streamed over the RMT ssh transport, opened `mode=ro&immutable=1` and
replaced atomically by `pull`. Reads never touch the network; staleness is a number said out
loud, never a wait. Legacy readers (the dash) keep reading a MIRROR file, `~/.cct/orgs.json`,
which `pull` exports from the replica and guards against hand edits.

A write travels: a verb builds OPS (a closed per-store vocabulary, never SQL) -> `dbq` journals
them and ships them to `apply` (in-process on the primary, otherwise `ssh <primary> cct db apply
--stdin`) -> `apply` runs each op in a SAVEPOINT inside one BEGIN IMMEDIATE, validates it against
the primary's CURRENT rows, records it in `ops` (op_id UNIQUE: a replayed op is `found`, never
re-executed) and answers one JSON line per op plus a trailer.

Kill-switch: CCT_DB unset/off = every verb behaves exactly as before this module existed.
"""

from __future__ import annotations

import base64
import contextlib
import gzip
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import zlib
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from . import privdirs
from . import schema as schema_mod
from .config import DB_STORES
from .errors import EXIT_FAILED, CctError, failed, usage
from .jsonio import keep_copy, locked, read_json, write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .config import Config

__all__ = [
    "APPLIED",
    "FOUND",
    "NOOP",
    "REFUSED",
    "SCHEMA_VERSION",
    "STORES",
    "apply",
    "apply_lines",
    "enabled",
    "export_orgs",
    "import_ops",
    "import_unknown_keys",
    "init",
    "install_inline",
    "is_primary",
    "make_op",
    "open_read",
    "orgs_doc",
    "preflight",
    "primary_path",
    "pull",
    "replica_age",
    "replica_meta",
    "replica_path",
    "require_primary_configured",
    "restore_from_file",
    "restore_from_litestream",
    "snapshot_bytes",
    "snapshot_header",
    "stale_note",
    "status",
    "validate_op",
]

# PRAGMA user_version of the primary; replicas carry it along. 11 = no DDL: mappings may carry
# `spawned_by` (the spawner's cct_uuid); a primary older than this REFUSES the spawn op that has
# it, so writers send it only once the replica shows >= 11.
# 10 = `org_fleets.parent`/`kind` (sub-fleets): a fleet may have ONE parent fleet of its org
# (`fleet_parents` in the registry document); older code refuses the primary rather than drop
# the column.
# 9 = no DDL: ops of bus/transcripts may hold a `_ref` pointer (db.compact_args), which code older
# than this CANNOT apply safely (its transcripts upsert would overwrite the only copy of the
# record the pointer stands for), so `_forward_refuse` must stop it.
# Deploy order: replicas first, the primary host last.
SCHEMA_VERSION = 11
OP_FORMAT = 1  # the `dbq` field of an op line (schema.KNOWN["dbq"])
STORES = DB_STORES  # closed vocabulary (cct/config.py); activation is per-host CCT_DB_STORES
TEST_STORE = "_test"  # DB-24: a class-B (upsert) telemetry store, registered under test mode only
# The WAL file keeps its high-water size after a checkpoint (SQLite default: no limit), and
# Litestream, which owns checkpointing, truncates only at ~2 GB: a bench burst left a 301 MB WAL
# holding 81 live frames. Every writer connection caps what a restarted WAL keeps on disk; the
# limit applies at the writer's commit after a checkpoint reset, so nothing live is touched.
WAL_SIZE_LIMIT = 64 << 20
INLINE_SNAPSHOT_MAX = 1 << 20  # a primary under 1 MiB rides back inline in the apply trailer
INLINE_PROBE_FACTOR = 2  # a primary past this many caps: no snapshot is even built
BOOTSTRAP_DEADLINE = 3.0  # the ONE pull a read may wait for: a host with no replica at all
SKEW_NOTE_S = 30.0  # |local - primary clock| past this is said once per host per day
LITESTREAM_STALE_S = 120.0  # an old replica is a HARD finding only if the primary changed since
LITESTREAM_JOURNAL_S = 300.0  # a `level=ERROR` line in the unit journal this recent is a finding
MIRROR_WHAT = (
    "EXPORT of the cct DB org registry (`cct org ls --json` is the source). Hand edits are "
    "adopted with `cct org import <this file>`, never kept silently."
)

# ── outcomes an op can have ─────────────────────────────────────────────────────────────
APPLIED = "applied"
NOOP = "noop"
REFUSED = "refused"
FOUND = "found"  # the op_id was already in `ops`: nothing re-executed, the first answer returned

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ops (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  op_id      TEXT    NOT NULL UNIQUE,
  store      TEXT    NOT NULL,
  op         TEXT    NOT NULL,
  args       TEXT    NOT NULL,
  writer     TEXT    NOT NULL,
  host       TEXT    NOT NULL,
  writer_t   REAL    NOT NULL,
  applied_at REAL    NOT NULL,
  outcome    TEXT    NOT NULL CHECK (outcome IN ('applied','noop','refused')),
  detail     TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ops_store_seq ON ops(store, seq);
CREATE TABLE IF NOT EXISTS orgs (
  org      TEXT PRIMARY KEY,
  org_key  TEXT NOT NULL UNIQUE,
  mission  TEXT NOT NULL DEFAULT '',
  folder   TEXT,
  pos      INTEGER NOT NULL,
  CHECK (length(org) BETWEEN 1 AND 60 AND org NOT GLOB '*[:@/]*')
);
CREATE TABLE IF NOT EXISTS org_fleets (
  fleet  TEXT PRIMARY KEY,
  org    TEXT NOT NULL REFERENCES orgs(org) ON UPDATE CASCADE ON DELETE RESTRICT,
  pos    INTEGER NOT NULL,
  parent TEXT,
  kind   TEXT,
  CHECK (fleet GLOB '[a-z0-9]*' AND fleet NOT GLOB '*[^a-z0-9.-]*' AND length(fleet) <= 100)
);
CREATE INDEX IF NOT EXISTS org_fleets_org ON org_fleets(org, pos);
CREATE TABLE IF NOT EXISTS org_agent_prefixes (
  prefix TEXT PRIMARY KEY,
  org    TEXT NOT NULL REFERENCES orgs(org) ON UPDATE CASCADE ON DELETE RESTRICT,
  pos    INTEGER NOT NULL,
  CHECK (length(prefix) BETWEEN 1 AND 60)
);
CREATE TABLE IF NOT EXISTS hidden (
  kind    TEXT NOT NULL CHECK (kind IN ('fleet','agent_prefix')),
  pattern TEXT NOT NULL,
  pos     INTEGER NOT NULL,
  PRIMARY KEY (kind, pattern),
  CHECK (pattern NOT GLOB '*[*]*'
         OR (kind = 'fleet' AND pattern GLOB '*[*]' AND pattern NOT GLOB '*[*]?*'))
);
CREATE TABLE IF NOT EXISTS fleet_reports (
  fleet TEXT PRIMARY KEY NOT NULL CHECK (length(fleet) BETWEEN 1 AND 100
    AND fleet NOT GLOB '*[^A-Za-z0-9._-]*' AND fleet NOT IN ('.', '..')),
  body TEXT NOT NULL CHECK (json_valid(body) AND fleet IS json_extract(body, '$.fleet')),
  manager TEXT NOT NULL CHECK (manager IS json_extract(body, '$.manager')),
  host TEXT NOT NULL CHECK (host IS COALESCE(json_extract(body, '$.host'), '')),
  ts TEXT NOT NULL CHECK (ts IS json_extract(body, '$.ts')),
  seq INTEGER NOT NULL REFERENCES ops(seq)
);
CREATE TABLE IF NOT EXISTS fleet_report_history (
  seq INTEGER PRIMARY KEY REFERENCES ops(seq),
  body TEXT NOT NULL CHECK (json_valid(body)),
  fleet TEXT NOT NULL CHECK (fleet IS json_extract(body, '$.fleet')),
  manager TEXT NOT NULL CHECK (manager IS json_extract(body, '$.manager')),
  host TEXT NOT NULL CHECK (host IS COALESCE(json_extract(body, '$.host'), '')),
  ts TEXT NOT NULL CHECK (ts IS json_extract(body, '$.ts'))
);
CREATE INDEX IF NOT EXISTS fleet_report_history_fleet_seq ON fleet_report_history(fleet, seq);
CREATE TABLE IF NOT EXISTS transcripts (
  host TEXT NOT NULL CHECK (host IS json_extract(body, '$.host')),
  engine TEXT NOT NULL CHECK (engine IS json_extract(body, '$.engine')),
  local_path TEXT NOT NULL CHECK (local_path IS json_extract(body, '$.local_path')),
  engine_uuid TEXT NOT NULL CHECK (engine_uuid IS json_extract(body, '$.engine_uuid')),
  owner TEXT NOT NULL CHECK (owner IS json_extract(body, '$.owner')),
  body TEXT NOT NULL CHECK (json_valid(body)),
  seq INTEGER NOT NULL REFERENCES ops(seq),
  PRIMARY KEY (host, engine, local_path)
);
CREATE INDEX IF NOT EXISTS transcripts_uuid ON transcripts(engine_uuid);
CREATE INDEX IF NOT EXISTS transcripts_owner ON transcripts(owner);
CREATE TABLE IF NOT EXISTS agent_status (
  ident TEXT PRIMARY KEY NOT NULL,
  body TEXT NOT NULL CHECK (json_valid(body)),
  identifier TEXT NOT NULL CHECK (identifier IS json_extract(body, '$.identifier')),
  session_name TEXT NOT NULL CHECK (session_name IS json_extract(body, '$.session_name')),
  state TEXT NOT NULL CHECK (state IS json_extract(body, '$.state')),
  writer_host TEXT NOT NULL,
  writer_t REAL NOT NULL,
  applied_at REAL NOT NULL,
  seq INTEGER NOT NULL REFERENCES ops(seq),
  deleted INTEGER NOT NULL CHECK (deleted IN (0, 1))
);
CREATE INDEX IF NOT EXISTS agent_status_host ON agent_status(writer_host, session_name);
CREATE TABLE IF NOT EXISTS bus (
  seq INTEGER PRIMARY KEY REFERENCES ops(seq),
  body TEXT NOT NULL CHECK (json_valid(body) AND json_type(body) = 'object'),
  host TEXT NOT NULL,
  source TEXT NOT NULL,
  offset INTEGER NOT NULL CHECK (offset >= 0),
  sender TEXT NOT NULL CHECK (sender IS json_extract(body, '$.from')),
  recipient TEXT NOT NULL CHECK (recipient IS json_extract(body, '$.to')),
  kind TEXT NOT NULL CHECK (kind IS json_extract(body, '$.kind')),
  project TEXT NOT NULL CHECK (project IS json_extract(body, '$.project'))
);
CREATE INDEX IF NOT EXISTS bus_sender_seq ON bus(sender, seq);
CREATE INDEX IF NOT EXISTS bus_recipient_seq ON bus(recipient, seq);
CREATE INDEX IF NOT EXISTS bus_kind_seq ON bus(kind, seq);
CREATE INDEX IF NOT EXISTS bus_project_seq ON bus(project, seq);
CREATE INDEX IF NOT EXISTS bus_source_offset ON bus(host, source, offset);
CREATE TABLE IF NOT EXISTS mappings (
  cct_uuid TEXT PRIMARY KEY NOT NULL CHECK (cct_uuid IS json_extract(body, '$.cct_uuid')),
  name TEXT NOT NULL CHECK (name IS json_extract(body, '$.name')),
  host TEXT NOT NULL CHECK (length(host) > 0),
  fleet TEXT NOT NULL CHECK (fleet IS json_extract(body, '$.fleet')),
  engine TEXT NOT NULL CHECK (engine IS json_extract(body, '$.engine')),
  engine_uuid TEXT NOT NULL CHECK (engine_uuid IS json_extract(body, '$.engine_uuid')),
  archived INTEGER NOT NULL CHECK (archived IS
    CASE WHEN json_extract(body, '$.archive.state') = 'archived' THEN 1 ELSE 0 END),
  body TEXT NOT NULL CHECK (json_valid(body)),
  seq INTEGER NOT NULL REFERENCES ops(seq),
  journal_op TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS mappings_active_name ON mappings(name) WHERE archived = 0;
CREATE UNIQUE INDEX IF NOT EXISTS mappings_archived_name ON mappings(host, name) WHERE archived = 1;
CREATE UNIQUE INDEX IF NOT EXISTS mappings_engine_uuid ON mappings(host, engine_uuid)
  WHERE engine_uuid != '';
CREATE INDEX IF NOT EXISTS mappings_host ON mappings(host, name);
CREATE TABLE IF NOT EXISTS test_kv (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,
  writer_t   REAL NOT NULL,
  applied_at REAL NOT NULL
);
"""


# ── configuration ────────────────────────────────────────────────────────────────────────
def _uuid4_hex() -> str:
    """A fresh uuid4 as hex; `uuid` is imported on first use (it drags platform in)."""
    import uuid

    return uuid.uuid4().hex


def open_local(cfg: Config) -> sqlite3.Connection | None:
    """Open an existing local DB without bootstrap/network; None before the first pull."""
    path = primary_path(cfg) if is_primary(cfg) else replica_path(cfg)
    if not os.path.isfile(path):
        return None
    con = _connect_ro(path, immutable=not is_primary(cfg))
    try:
        _forward_refuse(int(con.execute("PRAGMA user_version").fetchone()[0]), path)
    except BaseException:
        con.close()
        raise
    return con


def enabled(cfg: Config, store: str | None = None) -> bool:
    """Kill-switch gate: CCT_DB=on turns the DB branches on; anything else (unset too) is OFF."""
    return cfg.db_enabled and (store is None or store in cfg.db_stores)


def is_primary(cfg: Config) -> bool:
    """True iff THIS host holds the primary (`CCT_DB_PRIMARY=local`)."""
    return cfg.db_primary == "local"


def require_primary_configured(cfg: Config) -> str:
    """The primary's ssh alias (or 'local'), or a refusal naming the profile line to add."""
    if not cfg.db_primary:
        raise usage(
            "cct db: CCT_DB=on but CCT_DB_PRIMARY is unset — add `CCT_DB_PRIMARY=<ssh alias of "
            "the primary host>` (or `CCT_DB_PRIMARY=local` ON the primary host) to the profile "
            "(~/.cct/config)"
        )
    return cfg.db_primary


def require_enabled(cfg: Config, verb: str, store: str | None = None) -> None:
    """A verb that only makes sense with the DB on names the switch when it is off."""
    if enabled(cfg) and store is not None and not enabled(cfg, store):
        raise usage(f"cct {verb}: store {store} is off — add it to CCT_DB_STORES first")
    if not enabled(cfg):
        raise usage(
            f"cct {verb}: CCT_DB is off on this host (the org registry is the file "
            f"~/.cct/orgs.json while the DB is dark) — set `CCT_DB=on` in the profile first"
        )


def primary_path(cfg: Config) -> str:
    """`<db_dir>/primary.sqlite` — exists ONLY on the primary host."""
    return os.path.join(cfg.db_dir, "primary.sqlite")


def replica_path(cfg: Config) -> str:
    """`<db_dir>/replica.sqlite` — the read-only snapshot a non-primary host serves reads from."""
    return os.path.join(cfg.db_dir, "replica.sqlite")


def _meta_path(cfg: Config) -> str:
    """The sidecar: `replica.meta.json` beside a replica, `primary.meta.json` beside a primary."""
    name = "primary.meta.json" if is_primary(cfg) else "replica.meta.json"
    return os.path.join(cfg.db_dir, name)


def replica_meta(cfg: Config) -> dict[str, Any]:
    """The sidecar (seq, pulled_at, skew, mirror hashes), {} when there is none."""
    m = read_json(_meta_path(cfg))
    return m if isinstance(m, dict) else {}


def _now(cfg: Config) -> float:
    """The clock, injectable under test mode (DB-30 skew; never a production knob)."""
    hook = cfg.test_hook("CCT_TEST_DB_NOW")
    return float(hook) if hook else time.time()


def _private_dir(path: str) -> None:
    """Create `path` 0700 (and chmod an existing one): the primary host's umask is 0002."""
    privdirs.makedirs(path)
    os.chmod(path, 0o700)


# ── opening ─────────────────────────────────────────────────────────────────────────────
def _connect_rw(path: str) -> sqlite3.Connection:
    """The ONE writable open in cct (DESIGN-DB §3.4): `apply`, `init` and `restore` reach it."""
    con = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout = 5000")
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA synchronous = FULL")
    con.execute(f"PRAGMA journal_size_limit = {int(WAL_SIZE_LIMIT)}")
    return con


def _connect_ro(path: str, *, immutable: bool) -> sqlite3.Connection:
    con = sqlite3.connect(
        f"file:{path}?mode=ro" + ("&immutable=1" if immutable else ""), uri=True, timeout=5.0
    )
    con.row_factory = sqlite3.Row
    return con


def backup_copy(src: str | sqlite3.Connection, dest: str) -> list[Any]:
    """A sqlite `.backup` of `src` (WAL-safe, not a file copy) to `dest`: its integrity_check.

    `src` is a path, or a connection the caller opened (closed here): `beneath.connect_ro`.
    """
    s = sqlite3.connect(f"file:{quote(src)}?mode=ro", uri=True) if isinstance(src, str) else src
    d = _connect_rw(dest)  # the one writable open
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    c = sqlite3.connect(f"file:{quote(dest)}?mode=ro", uri=True)
    try:
        return c.execute("PRAGMA integrity_check").fetchall()
    finally:
        c.close()


def _user_version(con: sqlite3.Connection) -> int:
    return int(con.execute("PRAGMA user_version").fetchone()[0])


def _max_seq(con: sqlite3.Connection) -> int:
    return int(con.execute("SELECT COALESCE(MAX(seq), 0) FROM ops").fetchone()[0])


def _forward_refuse(have: int, what: str) -> None:
    """VER-02 for a file that is not JSON: a newer schema is refused, never read or rewritten."""
    if have > SCHEMA_VERSION:
        raise failed(
            f"cct db: this {what} is schema {have}, but this cct understands only up to schema "
            f"{SCHEMA_VERSION}. Upgrade cct to read it — refusing to parse or rewrite a newer "
            f"format (a downgrade could corrupt it)."
        )


def open_read(cfg: Config, *, bootstrap: bool = True) -> sqlite3.Connection:
    """A read-only connection to what THIS host reads: the primary (ro) or the replica.

    On a non-primary host with no replica at all, ONE bootstrap pull (3 s deadline) is attempted
    first — the single stated exception to "reads never wait" (DESIGN-DB §4.2, R9). Every later
    read is network-free. The replica is `immutable=1`: its inode never changes after the atomic
    replace, so the open takes no lock and a pull can never wait on a reader.
    """
    if is_primary(cfg):
        p = primary_path(cfg)
        if not os.path.isfile(p):
            raise failed(f"cct db: no primary at {p} — run `cct db init` on this host first")
        con = _connect_ro(p, immutable=False)
        what = "primary"
    else:
        p = replica_path(cfg)
        if not os.path.isfile(p):
            if not bootstrap:
                raise failed("cct db: no local replica — `cct db pull` refreshes it")
            pull(cfg, deadline=BOOTSTRAP_DEADLINE, bootstrap=True)
        con = _connect_ro(p, immutable=True)
        what = "replica"
    _forward_refuse(_user_version(con), what)
    return con


def _at_rest(path: str) -> tuple[int, int, int] | None:
    """The identity of a DB file that holds every commit itself, else None.

    So nothing in a -wal (an earlier read-only open leaves an empty one) and no rollback journal.
    """
    try:
        st = os.stat(path)
        for side in ("-wal", "-journal"):
            with contextlib.suppress(FileNotFoundError):
                if os.stat(path + side).st_size:
                    return None
    except OSError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns


def read_quietly(cfg: Config, read: Callable[[sqlite3.Connection], Any]) -> Any:
    """`read(con)` that leaves nothing behind beside a primary nobody has open.

    The primary is in WAL mode, and even a `mode=ro` open of one creates `-shm` and `-wal`. With
    nothing in a `-wal` the file holds every commit, so it is read `immutable=1`: that creates none.
    `immutable` alone would be wrong on a live primary (it does not look at the `-wal`, so it could
    miss a commit), so the answer counts only when the file is still the same and still at rest
    afterwards; else it is read again the ordinary way. `read` may therefore run twice.
    """
    path = primary_path(cfg)
    if is_primary(cfg) and (before := _at_rest(path)):
        with (
            contextlib.suppress(sqlite3.Error),
            contextlib.closing(_connect_ro(path, immutable=True)) as con,
        ):
            _forward_refuse(_user_version(con), "primary")
            got = read(con)
            if _at_rest(path) == before:
                return got
    with contextlib.closing(open_read(cfg)) as con:
        return read(con)


def replica_age(cfg: Config) -> float | None:
    """Seconds since the replica was pulled (LOCAL clock both sides); None on the primary."""
    if is_primary(cfg):
        return None
    t = replica_meta(cfg).get("pulled_at")
    return max(0.0, _now(cfg) - float(t)) if isinstance(t, (int, float)) else None


def stale_note(cfg: Config) -> str:
    """The stderr line a read prints when the replica is older than CCT_DB_TTL, else ''."""
    age = replica_age(cfg)
    if age is None or age <= cfg.db_ttl:
        return ""
    return (
        f"cct db: note — this replica is {int(age // 60)}m{int(age % 60):02d}s old (primary "
        f"{cfg.db_primary}, seq {replica_meta(cfg).get('seq', '?')}); `cct db pull` refreshes it"
    )


def read_facts(cfg: Config, con: sqlite3.Connection) -> dict[str, Any]:
    """What a `--json` read carries beside its rows: where it read from, how old, which seq."""
    return {
        "role": "primary" if is_primary(cfg) else "replica",
        "seq": _max_seq(con),
        "replica_age_s": 0.0 if is_primary(cfg) else replica_age(cfg),
        "primary": cfg.db_primary,
    }


# ── init / migrate / restore (primary host only) ────────────────────────────────────────
def _refuse_unless_primary(cfg: Config, verb: str) -> None:
    if not is_primary(cfg):
        raise usage(
            f"cct db {verb}: this host is not the DB primary (CCT_DB_PRIMARY="
            f"{cfg.db_primary or 'unset'}) — it runs on the primary only; a verb forwards there"
        )


def _migrate(con: sqlite3.Connection, host: str, now: float) -> None:
    """Bring a writable connection to SCHEMA_VERSION (idempotent; forward-only)."""
    con.execute("BEGIN IMMEDIATE")
    try:
        _forward_refuse(_user_version(con), "primary")
        from . import dbsmall, dbtasks

        for stmt in (_DDL + dbsmall.DDL + dbtasks.DDL).split(";"):
            if stmt.strip():
                con.execute(stmt)
        if "folder" not in {row["name"] for row in con.execute("PRAGMA table_info(orgs)")}:
            con.execute("ALTER TABLE orgs ADD COLUMN folder TEXT")
        have = {row["name"] for row in con.execute("PRAGMA table_info(org_fleets)")}
        for col in ("parent", "kind"):
            if col not in have:
                con.execute(f"ALTER TABLE org_fleets ADD COLUMN {col} TEXT")
        con.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('created_at', ?), ('created_host', ?)",
            (repr(now), host),
        )
        con.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema', ?)", (str(SCHEMA_VERSION),)
        )
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


def init(cfg: Config, *, wipe: bool = False) -> str:
    """Create (or migrate) the primary on THIS host; `wipe` removes an existing one first."""
    _refuse_unless_primary(cfg, "init")
    p = primary_path(cfg)
    _private_dir(cfg.db_dir)
    if wipe:  # moved aside, never deleted (the WAL holds the commits since the last checkpoint)
        aside = f"{p}.pre-wipe.{time.strftime('%Y%m%d-%H%M%S', time.gmtime(_now(cfg)))}"
        with _litestream_paused(cfg, "init --wipe"):
            for suffix in ("", "-wal", "-shm"):
                with contextlib.suppress(FileNotFoundError):
                    os.replace(p + suffix, aside + suffix)
            return _init_primary(cfg, p)
    return _init_primary(cfg, p)


def _init_primary(cfg: Config, p: str) -> str:
    fresh = not os.path.exists(p)
    con = _connect_rw(p)
    try:
        if fresh:
            con.execute("PRAGMA journal_mode = WAL")  # persistent in the file; litestream needs it
        _migrate(con, cfg.host_label, _now(cfg))
    finally:
        con.close()
    os.chmod(p, 0o600)
    return p


LITESTREAM_UNIT = "cct-litestream.service"


def _systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, timeout=30, check=False
    )


LITESTREAM_CONFIRM_S = 20.0  # how long a restarted Litestream gets to write its first fresh file


@contextlib.contextmanager
def _litestream_paused(cfg: Config, what: str = "restore") -> Iterator[None]:
    """Stop the Litestream unit around a rewrite of the primary file, start it again after.

    EVERY path that replaces or rewrites primary.sqlite goes through this (restore, `init --wipe`,
    `compact --apply`, and `cct db paused -- <command>` for a repair script): a running Litestream
    keeps the OLD inode / page count, and a file that shrinks or is swapped under it kills the
    replica (2026-12-08 22:51Z: ~100 "read database page 67718: EOF", dead 7.7 h, nobody alerted).
    Only when the unit is active; a configured host (db_litestream_dir) whose unit is active and
    cannot be stopped refuses the change before anything is touched. After the restart it waits
    (LITESTREAM_CONFIRM_S) for a fresh file in the replica dir and says so, or warns.
    """
    active = False
    if cfg.db_litestream_dir:
        try:
            active = _systemctl("is-active", "--quiet", LITESTREAM_UNIT).returncode == 0
        except (OSError, subprocess.SubprocessError):
            active = False  # no systemctl here: nothing to pause
    if active:
        stopped = _systemctl("stop", LITESTREAM_UNIT)
        if stopped.returncode != 0:
            raise failed(
                f"cct db {what}: cannot stop {LITESTREAM_UNIT} "
                f"({(stopped.stderr or '').strip()[:120]}); nothing was changed"
            )
    try:
        yield
    finally:
        if active:
            _litestream_restart(cfg, what)


def _litestream_restart(cfg: Config, what: str) -> None:
    """Start the unit again and confirm it wrote a fresh snapshot/segment; never raises."""
    since = time.time()
    try:
        started = _systemctl("start", LITESTREAM_UNIT)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"cct db {what}: WARNING cannot start {LITESTREAM_UNIT}: {e}", file=sys.stderr)
        return
    if started.returncode != 0:
        print(
            f"cct db {what}: WARNING {LITESTREAM_UNIT} did not start again; run "
            f"`systemctl --user start {LITESTREAM_UNIT}`",
            file=sys.stderr,
        )
    elif _litestream_confirm(cfg, since):
        print(
            f"cct db {what}: {LITESTREAM_UNIT} restarted, fresh replica file seen", file=sys.stderr
        )
    else:
        print(
            f"cct db {what}: WARNING {LITESTREAM_UNIT} restarted but wrote no fresh file in "
            f"{LITESTREAM_CONFIRM_S:g}s; check `cct db status` and `journalctl --user -u "
            f"{LITESTREAM_UNIT}`",
            file=sys.stderr,
        )


def _litestream_confirm(cfg: Config, since: float) -> bool:
    """True once a file under the replica dir is newer than `since`; False after the wait."""
    deadline = time.monotonic() + LITESTREAM_CONFIRM_S
    since -= 0.05  # file times come from the kernel's coarse clock, a few ms behind time.time()
    while _litestream_newest(cfg) < since:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


def _install_primary(cfg: Config, src: str) -> str:
    """Verify `src` as a database, move the live primary aside, put `src` in its place (WAL)."""
    uv = _check_db_file(src, "restore")
    _forward_refuse(uv, "restore source")
    with _litestream_paused(cfg):
        return _swap_primary(cfg, src)


def _swap_primary(cfg: Config, src: str) -> str:
    p = primary_path(cfg)
    aside = ""
    if os.path.exists(p):
        aside = f"{p}.pre-restore.{time.strftime('%Y%m%d-%H%M%S', time.gmtime(_now(cfg)))}"
        os.replace(p, aside)
        # The WAL goes ASIDE WITH IT: commits since the last checkpoint live only there (Litestream
        # owns checkpointing, so that is up to WAL_SIZE_LIMIT of them), and a main file without
        # its WAL is an OLDER state. SQLite reads `<aside>-wal` as that file's own WAL.
        with contextlib.suppress(FileNotFoundError):
            os.replace(p + "-wal", aside + "-wal")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(p + "-shm")  # an index only: rebuilt from the WAL on the next open
    os.replace(src, p)
    os.chmod(p, 0o600)
    con = _connect_rw(p)
    try:
        con.execute("PRAGMA journal_mode = WAL")  # a VACUUM INTO copy is journal_mode=delete
    finally:
        con.close()
    return aside


def restore_from_file(cfg: Config, src: str) -> str:
    """`cct db restore --from-replica <file>`: a replica (or any snapshot) becomes the primary.

    Returns the path the previous primary was moved aside to ('' when there was none). The
    seq is whatever the file holds; replicas that held a higher one refuse their next pull
    (the seq-regression guard) until `--accept-rewind`, which is the point of the guard.
    """
    _refuse_unless_primary(cfg, "restore")
    if not os.path.isfile(src):
        raise usage(f"cct db restore: no such file {src}")
    _private_dir(cfg.db_dir)
    tmp = os.path.join(cfg.db_dir, f".restore.{os.getpid()}.sqlite")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    try:
        # The backup API, never the file's bytes: `<src>-wal` may hold the newest commits (the
        # aside of an earlier restore keeps its WAL), and a byte copy dropped them silently.
        try:
            backup_copy(src, tmp)
        except sqlite3.Error as e:
            raise failed(
                f"cct db restore: {src} is not a readable database ({e}) — the live primary "
                f"is untouched"
            ) from None
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        return _install_primary(cfg, tmp)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    finally:
        for side in ("-wal", "-shm"):  # what the integrity check's read-only open left behind
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp + side)


def restore_from_litestream(cfg: Config, *, timestamp: str = "", config: str = "") -> str:
    """`cct db restore --from-litestream [--timestamp <RFC3339>]`: `litestream restore` + install.

    The restore is written to a temp file first and verified like any snapshot, so a failed or
    truncated litestream run never touches the live primary.
    """
    _refuse_unless_primary(cfg, "restore")
    _private_dir(cfg.db_dir)
    tmp = os.path.join(cfg.db_dir, f".restore.{os.getpid()}.sqlite")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    argv = ["litestream", "restore", "-o", tmp]
    # The documented install puts the config at ~/.config/cct/litestream.yml; litestream itself
    # looks only at /etc/litestream.yml, so the verb failed "config file not found" as documented.
    default = os.path.join(cfg.home, ".config", "cct", "litestream.yml")
    config = config or (default if os.path.isfile(default) else "")
    if config:
        argv += ["-config", config]
    if timestamp:
        argv += ["-timestamp", timestamp]
    argv.append(primary_path(cfg))
    try:
        r = subprocess.run(argv, check=False, capture_output=True, text=True, env=cfg.child_env())
    except OSError as e:
        raise failed(f"cct db restore: cannot run litestream ({e}) — is it installed?") from None
    if r.returncode != 0 or not os.path.isfile(tmp):
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise failed(
            f"cct db restore: litestream restore failed (rc {r.returncode}): "
            f"{(r.stderr or r.stdout).strip()[-400:]}"
        )
    try:
        return _install_primary(cfg, tmp)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# ── the op model ─────────────────────────────────────────────────────────────────────────
def make_op(
    cfg: Config, store: str, op: str, args: dict[str, Any], *, writer: str
) -> dict[str, Any]:
    """One op line (DESIGN-DB §3.2). `op_id` is minted here and never changes."""
    from .version import CONTRACT

    return {
        "dbq": OP_FORMAT,
        "contract": CONTRACT,
        "op_id": _uuid4_hex(),
        "store": store,
        "op": op,
        "args": args,
        "writer": writer,
        "host": cfg.host_label,
        "t": _now(cfg),
    }


class RefusedError(Exception):
    """An op the primary's CURRENT state refuses; str() is the actionable text."""


def _org_key(name: str) -> str:
    return name.casefold()


def _org_row(con: sqlite3.Connection, org: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = con.execute(
        "SELECT * FROM orgs WHERE org_key = ?", (_org_key(org),)
    ).fetchone()
    return row


def _need_org(con: sqlite3.Connection, org: str) -> str:
    """The authored spelling of `org`, or a refusal naming `cct org add`."""
    row = _org_row(con, org)
    if row is None:
        raise RefusedError(
            f"no org {org!r} — create it first with `cct org add {org!r}` (an org is never "
            f"created as a side effect: that is how 'Web-App' and 'Web-App' both came to exist)"
        )
    return str(row["org"])


_POS_SQL = {
    "orgs": "SELECT COALESCE(MAX(pos) + 1, 0) FROM orgs",
    "org_fleets": "SELECT COALESCE(MAX(pos) + 1, 0) FROM org_fleets WHERE org = ?",
    "org_agent_prefixes": "SELECT COALESCE(MAX(pos) + 1, 0) FROM org_agent_prefixes WHERE org = ?",
    "hidden": "SELECT COALESCE(MAX(pos) + 1, 0) FROM hidden WHERE kind = ?",
}


def _next_pos(con: sqlite3.Connection, table: str, *params: str) -> int:
    return int(con.execute(_POS_SQL[table], params).fetchone()[0])


def _fleet_org(con: sqlite3.Connection, fleet: str) -> str | None:
    row = con.execute("SELECT org FROM org_fleets WHERE fleet = ?", (fleet,)).fetchone()
    return None if row is None else str(row["org"])


def _a(op: dict[str, Any], key: str) -> str:
    v = op["args"].get(key)
    if not isinstance(v, str) or not v.strip():
        raise RefusedError(f"op needs a non-empty string {key!r}")
    return v.strip()


def _op_org_add(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    org = _a(op, "org")
    have = _org_row(con, org)
    if have is not None:
        if have["org"] != org:
            raise RefusedError(
                f"org {have['org']!r} already exists (org names are case-insensitive)"
            )
        return NOOP
    con.execute(
        "INSERT INTO orgs(org, org_key, mission, pos) VALUES (?, ?, ?, ?)",
        (org, _org_key(org), str(op["args"].get("mission") or ""), _next_pos(con, "orgs")),
    )
    return APPLIED


def _op_org_rm(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    org = _need_org(con, _a(op, "org"))
    n = con.execute("SELECT COUNT(*) FROM org_fleets WHERE org = ?", (org,)).fetchone()[0]
    m = con.execute("SELECT COUNT(*) FROM org_agent_prefixes WHERE org = ?", (org,)).fetchone()[0]
    if n or m:
        raise RefusedError(
            f"org {org!r} still has {n} fleet(s) and {m} prefix(es) — move or remove them first"
        )
    con.execute("DELETE FROM orgs WHERE org = ?", (org,))
    return APPLIED


def _op_set_mission(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    org = _need_org(con, _a(op, "org"))
    mission = str(op["args"].get("mission") or "")
    cur = con.execute("SELECT mission FROM orgs WHERE org = ?", (org,)).fetchone()[0]
    if cur == mission:
        return NOOP
    con.execute("UPDATE orgs SET mission = ? WHERE org = ?", (mission, org))
    return APPLIED


def _folder(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.strip() != value
        or value in (".", "..")
        or "/" in value
        or "\\" in value
    ):
        raise RefusedError("folder must be a non-empty directory name, without a path or padding")
    return value


def _op_set_folder(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    org = _need_org(con, _a(op, "org"))
    folder = _folder(op["args"].get("folder"))
    if con.execute("SELECT folder FROM orgs WHERE org = ?", (org,)).fetchone()[0] == folder:
        return NOOP
    con.execute("UPDATE orgs SET folder = ? WHERE org = ?", (folder, org))
    return APPLIED


def _op_add_fleet(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    org = _need_org(con, _a(op, "org"))
    fleet = _a(op, "fleet")
    have = _fleet_org(con, fleet)
    if have == org:
        return NOOP
    if have is not None:
        raise RefusedError(
            f"fleet {fleet!r} is in org {have!r}; use `cct org move-fleet {fleet} {org}`"
        )
    con.execute(
        "INSERT INTO org_fleets(fleet, org, pos) VALUES (?, ?, ?)",
        (fleet, org, _next_pos(con, "org_fleets", org)),
    )
    return APPLIED


def _subs_of(con: sqlite3.Connection, fleet: str) -> list[str]:
    return [
        str(r["fleet"])
        for r in con.execute(
            "SELECT fleet FROM org_fleets WHERE parent = ? ORDER BY fleet", (fleet,)
        )
    ]


def _op_set_fleet_parent(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    """Make `fleet` a sub-fleet of `parent` (same org, ONE hop), or clear it with parent=''."""
    fleet = _a(op, "fleet")
    parent = op["args"].get("parent") or ""
    kind = op["args"].get("kind") or ""
    if not isinstance(parent, str) or not isinstance(kind, str) or kind not in ("", "bench"):
        raise RefusedError("parent must be a fleet name and kind '' or 'bench'")
    org = _fleet_org(con, fleet)
    if org is None:
        raise RefusedError(f"fleet {fleet!r} is in no org; `cct org add-fleet <org> {fleet}` first")
    row = con.execute("SELECT parent, kind FROM org_fleets WHERE fleet = ?", (fleet,)).fetchone()
    if not parent:
        if row["parent"] is None and row["kind"] is None:
            return NOOP
        con.execute("UPDATE org_fleets SET parent = NULL, kind = NULL WHERE fleet = ?", (fleet,))
        return APPLIED
    if parent == fleet:
        raise RefusedError(f"fleet {fleet!r} cannot be its own parent")
    if _fleet_org(con, parent) != org:
        raise RefusedError(f"parent {parent!r} must be a fleet of the same org ({org!r})")
    if con.execute("SELECT parent FROM org_fleets WHERE fleet = ?", (parent,)).fetchone()[0]:
        raise RefusedError(f"parent {parent!r} is itself a sub-fleet; sub-fleets are one hop deep")
    if _subs_of(con, fleet):
        raise RefusedError(
            f"fleet {fleet!r} already has sub-fleets ({', '.join(_subs_of(con, fleet))}); "
            f"it cannot become one (one hop only)"
        )
    if (row["parent"] or "") == parent and (row["kind"] or "") == kind:
        return NOOP
    con.execute(
        "UPDATE org_fleets SET parent = ?, kind = ? WHERE fleet = ?", (parent, kind or None, fleet)
    )
    return APPLIED


FLEET_GONE = "fleet_gone:"  # meta key + a fleet name: when that name was released, oldest first


def _op_remove_fleet(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    fleet = _a(op, "fleet")
    if _fleet_org(con, fleet) is None:
        return NOOP
    if _subs_of(con, fleet):
        raise RefusedError(
            f"fleet {fleet!r} is the parent of {', '.join(_subs_of(con, fleet))}; remove or "
            f"re-parent those first"
        )
    con.execute("DELETE FROM org_fleets WHERE fleet = ?", (fleet,))
    # a later fleet of this name is another one: `backupflag.Ids` tells their transcripts apart
    key = FLEET_GONE + fleet
    got = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    stamps = json.loads(got[0]) if got else []
    stamps.append(max(int(op.get("t") or 0), (stamps or [0])[-1] + 1))
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, json.dumps(stamps)))
    return APPLIED


def _op_move_fleet(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    """ONE op, one row: the fleet is never in zero or two orgs in any committed state."""
    org = _need_org(con, _a(op, "org"))
    fleet = _a(op, "fleet")
    have = _fleet_org(con, fleet)
    if have == org:
        return NOOP
    if have is not None and (
        _subs_of(con, fleet)
        or con.execute("SELECT parent FROM org_fleets WHERE fleet = ?", (fleet,)).fetchone()[0]
    ):
        raise RefusedError(
            f"fleet {fleet!r} is part of a parent/sub-fleet pair; `cct org set-parent {fleet} "
            f"--none` (and its sub-fleets) before moving it to another org"
        )
    pos = _next_pos(con, "org_fleets", org)
    if have is None:
        con.execute("INSERT INTO org_fleets(fleet, org, pos) VALUES (?, ?, ?)", (fleet, org, pos))
    else:
        con.execute("UPDATE org_fleets SET org = ?, pos = ? WHERE fleet = ?", (org, pos, fleet))
    return APPLIED


def _op_prefix_add(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    org = _need_org(con, _a(op, "org"))
    prefix = _a(op, "prefix")
    row = con.execute("SELECT org FROM org_agent_prefixes WHERE prefix = ?", (prefix,)).fetchone()
    if row is not None:
        if row["org"] == org:
            return NOOP
        raise RefusedError(f"prefix {prefix!r} already names org {row['org']!r}; remove it first")
    con.execute(
        "INSERT INTO org_agent_prefixes(prefix, org, pos) VALUES (?, ?, ?)",
        (prefix, org, _next_pos(con, "org_agent_prefixes", org)),
    )
    return APPLIED


def _op_prefix_rm(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    cur = con.execute("DELETE FROM org_agent_prefixes WHERE prefix = ?", (_a(op, "prefix"),))
    return APPLIED if cur.rowcount else NOOP


def _hidden_kind(op: dict[str, Any]) -> str:
    kind = _a(op, "kind")
    if kind not in ("fleet", "agent_prefix"):
        raise RefusedError("hidden kind must be 'fleet' or 'agent_prefix'")
    return kind


def _op_hide(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    kind, pattern = _hidden_kind(op), _a(op, "pattern")
    if con.execute(
        "SELECT 1 FROM hidden WHERE kind = ? AND pattern = ?", (kind, pattern)
    ).fetchone():
        return NOOP
    con.execute(
        "INSERT INTO hidden(kind, pattern, pos) VALUES (?, ?, ?)",
        (kind, pattern, _next_pos(con, "hidden", kind)),
    )
    return APPLIED


def _op_unhide(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    kind, pattern = _hidden_kind(op), _a(op, "pattern")
    cur = con.execute("DELETE FROM hidden WHERE kind = ? AND pattern = ?", (kind, pattern))
    return APPLIED if cur.rowcount else NOOP


def _op_test_set(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    """DB-24 class B: upsert, last applied wins; writer_t = the writer's clock, applied_at ours."""
    key = _a(op, "key")
    con.execute(
        "INSERT INTO test_kv(key, value, writer_t, applied_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, writer_t = excluded.writer_t, "
        "applied_at = excluded.applied_at",
        (key, str(op["args"].get("value") or ""), float(op.get("t") or 0.0), time.time()),
    )
    return APPLIED


def _op_report_set(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    from . import dbreports

    return dbreports.apply_set(con, op)


def _op_report_import(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    from . import dbreports

    return dbreports.apply_import(con, op)


def _op_transcript_set(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    from . import transcriptbackup

    return transcriptbackup.apply_set(con, op)


def _op_status(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    from . import dbstatus

    return dbstatus.apply_op(con, op)


def _op_bus_append(con: sqlite3.Connection, op: dict[str, Any]) -> str:
    from . import dbbus

    return dbbus.apply_append(con, op)


def _op_mapping(con: sqlite3.Connection, op: dict[str, Any]) -> tuple[str, str]:
    from . import dbmappings

    return dbmappings.apply_op(con, op)


_ApplyHandler = Callable[[sqlite3.Connection, dict[str, Any]], str | tuple[str, str]]
_ApplyVocab = dict[str, Mapping[str, _ApplyHandler]]


# THE CLOSED VOCABULARY (DESIGN-DB R10): a client cannot invent a mutation the primary does not
# validate, because the primary only knows these.
_APPLY: _ApplyVocab = {
    "transcripts": {"set": _op_transcript_set},
    "agent_status": {"set": _op_status, "import": _op_status, "drop": _op_status},
    "bus": {"append": _op_bus_append},
    "fleet_reports": {"set": _op_report_set, "import": _op_report_import},
    "mappings": dict.fromkeys(
        (
            "import",
            "spawn",
            "fields",
            "tags",
            "cwd",
            "rename",
            "archive",
            "unarchive",
            "repoint-group",
            "register",
        ),
        _op_mapping,
    ),
    "orgs": {
        "add": _op_org_add,
        "rm": _op_org_rm,
        "set-mission": _op_set_mission,
        "set-folder": _op_set_folder,
        "add-fleet": _op_add_fleet,
        "remove-fleet": _op_remove_fleet,
        "move-fleet": _op_move_fleet,
        "set-fleet-parent": _op_set_fleet_parent,
        "prefix-add": _op_prefix_add,
        "prefix-rm": _op_prefix_rm,
        "hide": _op_hide,
        "unhide": _op_unhide,
    },
}


def vocabulary(cfg: Config, *, judge: bool = True) -> _ApplyVocab:
    """The stores and ops THIS host applies; the `_test` store exists under CCT_TEST_MODE only."""
    from . import dbsmall

    # only the primary itself may import for another owner (the staged import), so the handler has
    # to know who the primary is: from its config, which stays right when the database moves
    primary = cfg.host_label if is_primary(cfg) else ""

    def import_mappings(con: sqlite3.Connection, op: dict[str, Any]) -> tuple[str, str]:
        from . import dbmappings

        return dbmappings.apply_op(con, op, primary=primary)

    vocab: _ApplyVocab = {
        **_APPLY,
        "mappings": {**_APPLY["mappings"], "import": import_mappings},
        **dbsmall.vocabulary(cfg, judge=judge),
    }
    if cfg.test_mode:
        vocab[TEST_STORE] = {"set": _op_test_set}
    return vocab


def validate_op(op: dict[str, Any], vocab: Mapping[str, Mapping[str, Any]]) -> None:
    """Shape + vocabulary + format checks every op passes BEFORE it touches a row."""
    from .version import CONTRACT

    schema_mod.check({"schema": op.get("dbq", OP_FORMAT)}, "dbq")
    if op.get("contract", CONTRACT) != CONTRACT:
        raise failed(
            f"cct db: op speaks integration contract {op.get('contract')}, this cct speaks "
            f"{CONTRACT} — refusing the operation (a cross-contract exchange can corrupt state; "
            f"this is a hard stop, not a warning). Upgrade the side on the older contract."
        )
    if not isinstance(op.get("op_id"), str) or len(op["op_id"]) != 32:
        raise failed("cct db: op without a 32-char op_id")
    store, name = op.get("store"), op.get("op")
    if store not in vocab or name not in vocab[str(store)]:
        raise failed(f"cct db: unknown op {store}.{name} — not in this cct's vocabulary")
    if not isinstance(op.get("args"), dict):
        raise failed(f"cct db: op {op['op_id']} has no args object")
    if not _is_time(op.get("t")):
        raise failed(f"cct db: op {op['op_id']} has a t that is not a number")


def _is_time(t: Any) -> bool:
    """A missing `t`, or a finite number (JSON lets NaN and Infinity through; the DDL does not)."""
    return t is None or (type(t) in (int, float) and abs(t) < 1e12)


def preflight(
    cfg: Config, ops: list[dict[str, Any]], *, bootstrap: bool = True
) -> list[dict[str, Any]]:
    """Run `ops` against an in-memory COPY of this host's replica; return the results.

    Advisory, never authoritative (the primary decides against its CURRENT rows; DESIGN-DB §3.3):
    it lets `cct register --org X` refuse an unknown org before any record is written, with the
    same text the primary would use. A host with nothing to read (no replica, primary down)
    returns [] and lets the primary answer.
    """
    try:
        src = open_read(cfg) if bootstrap else open_local(cfg)
    except CctError:
        if not bootstrap:
            raise
        return []
    mem = sqlite3.connect(":memory:", isolation_level=None)
    if src is not None:
        try:
            src.backup(mem)
        finally:
            src.close()
    mem.row_factory = sqlite3.Row
    mem.execute("PRAGMA foreign_keys = ON")
    _migrate(mem, cfg.host_label, _now(cfg))
    vocab = vocabulary(cfg)
    try:
        mem.execute("BEGIN")
        return [_apply_one(mem, op, vocab) for op in ops]
    finally:
        mem.close()


# ── apply (primary host only) ───────────────────────────────────────────────────────────
def _found(con: sqlite3.Connection, op_id: str) -> dict[str, Any] | None:
    row = con.execute("SELECT seq, outcome, detail FROM ops WHERE op_id = ?", (op_id,)).fetchone()
    if row is None:
        return None
    out: dict[str, Any] = {"op_id": op_id, "outcome": FOUND, "seq": row[0], "first_outcome": row[1]}
    if row[2]:
        out["detail"] = row[2]
    return out


def _storable(text: Any) -> str:
    """`text` as SQLite can hold it: a byte that was not UTF-8 is spelled out as its escape."""
    return str(text or "").encode("utf-8", "backslashreplace").decode("utf-8")


# What an op's own content raises in its verb: text that is not UTF-8, a missing or wrongly typed
# arg, a number too big. It would raise the same on every replay. sqlite3.OperationalError (locked,
# disk full) is the database's trouble, not the op's, and stays an error the writer retries.
_OP_ERRORS = (
    ValueError,
    TypeError,
    LookupError,
    AttributeError,
    OverflowError,
    sqlite3.InterfaceError,
    sqlite3.ProgrammingError,
    sqlite3.DataError,
)


def _record(con: sqlite3.Connection, op: dict[str, Any], outcome: str, detail: str) -> int:
    cur = con.execute(
        "INSERT INTO ops(op_id, store, op, args, writer, host, writer_t, applied_at, outcome, "
        "detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            op["op_id"],
            op["store"],
            op["op"],
            json.dumps(op["args"], sort_keys=True),
            _storable(op.get("writer")),
            _storable(op.get("host")),
            float(op.get("t") or 0.0),
            time.time(),
            outcome,
            detail,
        ),
    )
    return int(cur.lastrowid or 0)


EPOCH_KEY = (
    "compact_epoch"  # meta: stamped by `cct db compact`; a replica with another does a full pull
)


def epoch(con: sqlite3.Connection) -> str:
    """This database's compaction epoch ('' = never compacted)."""
    with contextlib.suppress(sqlite3.Error):
        row = con.execute("SELECT value FROM meta WHERE key = ?", (EPOCH_KEY,)).fetchone()
        if row is not None:
            return str(row[0])
    return ""


REF_KEY = "_ref"  # an ops.args that holds a pointer to the projection row instead of a copy


def compact_args(con: sqlite3.Connection, seq: int, args: dict[str, Any]) -> None:
    """Replace the stored args of op `seq` by a small pointer (called INSIDE the op's savepoint).

    ONE SOURCE OF TRUTH: bus and transcripts used to keep the same payload twice, in `ops.args`
    and in the projection row (30% of the file, 2026-11-21). The projection row now holds it and
    the op keeps a `_ref` marker; `op_args` turns the marker back into the original args. A
    refusal rolls the savepoint back, so a refused op keeps its full args.
    """
    con.execute("UPDATE ops SET args = ? WHERE seq = ?", (json.dumps(args, sort_keys=True), seq))


def _gz_rows(path: str) -> list[dict[str, Any]]:
    """One archive file's rows; a damaged file is `db ops-archive verify`'s to report, not ours."""
    try:
        with gzip.open(path, "rt") as fh:
            return [json.loads(ln) for ln in fh]
    except (OSError, EOFError, ValueError):
        return []


def _archived(cfg: Config | None) -> Iterator[dict[str, Any]]:
    """Every row of every ops-archive file, as written (empty without a cfg)."""
    if cfg is None:
        return
    from . import dbarchive

    entries, _ = dbarchive._read_manifest(cfg)  # noqa: SLF001 -- the archive's own reader
    for e in entries:
        yield from _gz_rows(os.path.join(dbarchive.archive_dir(cfg), e["file"]))


def _archived_transcript_args(cfg: Config | None) -> Iterator[dict[str, Any]]:
    return (json.loads(r["args"]) for r in _archived(cfg) if r.get("store") == "transcripts")


def _successor_prev(con: sqlite3.Connection, cfg: Config | None, seq: int) -> dict[str, Any] | None:
    """The `prev` record the op that replaced transcript op `seq` kept: live ops, then archives."""
    n = con.execute(
        "SELECT args FROM ops WHERE store = 'transcripts' AND json_extract(args, '$.prev_seq') = ?",
        (seq,),
    ).fetchone()
    if n is not None:
        return dict(json.loads(n[0])["prev"])
    hit = next((a for a in _archived_transcript_args(cfg) if a.get("prev_seq") == seq), None)
    return dict(hit["prev"]) if hit else None


def op_args(con: sqlite3.Connection, seq: int, cfg: Config | None = None) -> dict[str, Any]:
    """The args op `seq` was written with, whether stored in full or as a `_ref` pointer.

    With `cfg` it also follows ops into the ops-archive files (the op itself, or the successor
    that holds a superseded transcript version). A version found nowhere says LOST; without `cfg`
    the archives are not searched and the message says that instead.
    """
    row = con.execute("SELECT args FROM ops WHERE seq = ?", (seq,)).fetchone()
    raw = (
        row[0]
        if row is not None
        else next((r["args"] for r in _archived(cfg) if r.get("seq") == seq), None)
    )
    if raw is None:
        where = "live or archived" if cfg is not None else "live (archives not searched)"
        raise failed(f"cct db: no {where} op {seq}")
    args: dict[str, Any] = json.loads(raw)
    kind = args.get(REF_KEY)
    if kind == "bus":
        b = con.execute("SELECT body, source, offset FROM bus WHERE seq = ?", (seq,)).fetchone()
        if b is None:
            raise failed(f"cct db: LOST: bus op {seq} points at a bus row that is not there")
        return {"body": b[0], "offset": b[2], "source": b[1]}
    if kind == "transcripts":
        t = con.execute("SELECT body FROM transcripts WHERE seq = ?", (seq,)).fetchone()
        if t is not None:  # still the current record of its key
            return {"record": json.loads(t[0])}
        # superseded: the op that replaced it kept it as `prev` (append-only, nothing rewritten)
        prev = _successor_prev(con, cfg, seq)
        if prev is None:
            where = (
                "live or archived ops" if cfg is not None else "live ops (archives not searched)"
            )
            raise failed(
                f"cct db: LOST: transcript op {seq} has no row and no successor `prev` in {where}"
            )
        return {"record": prev}
    return args


def lost_versions(con: sqlite3.Connection, cfg: Config | None = None) -> list[int]:
    """Seqs of `_ref` transcript ops whose record exists nowhere: no row, no successor `prev`.

    That is what code older than schema 9 leaves behind when it overwrites a row whose replaced
    version lived only in a pointer. Linear; successors in the archive files count as found.
    """
    refs: set[int] = set()
    kept: set[int] = set()
    for seq, args in con.execute(
        "SELECT seq, args FROM ops WHERE store = 'transcripts' AND args LIKE '%\"_ref\"%'"
    ):
        refs.add(int(seq))
        p = json.loads(args).get("prev_seq")
        if isinstance(p, int):
            kept.add(p)
    kept |= {int(r[0]) for r in con.execute("SELECT seq FROM transcripts")}
    kept |= {p for a in _archived_transcript_args(cfg) if isinstance(p := a.get("prev_seq"), int)}
    return sorted(refs - kept)


def _apply_one(
    con: sqlite3.Connection, op: dict[str, Any], vocab: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """One op in its own SAVEPOINT: a refusal rolls back only itself and is still recorded."""
    found = _found(con, op["op_id"])
    if found is not None:
        return found
    # Retention: an op whose row was archived is no longer found above, so a REPLAY of it would
    # execute twice. Anything unknown that was written before the archive horizon is refused.
    horizon = con.execute("SELECT value FROM meta WHERE key = 'ops_archive_horizon_t'").fetchone()
    t = float(op.get("t") or 0.0)
    if horizon is not None and 0.0 < t < float(horizon[0]):
        detail = "older than the ops archive horizon: a replay of an archived op is not safe"
        refused_seq = _record(con, op, REFUSED, detail)
        return {"op_id": op["op_id"], "outcome": REFUSED, "seq": refused_seq, "detail": detail}
    seq = _record(con, op, APPLIED, "")
    con.execute("SAVEPOINT op")
    try:
        applied = vocab[op["store"]][op["op"]](con, op)
        outcome, detail = applied if isinstance(applied, tuple) else (applied, "")
    except RefusedError as e:
        con.execute("ROLLBACK TO op")
        outcome, detail = REFUSED, str(e)
    except sqlite3.IntegrityError as e:
        # the DDL belt caught what the validator did not: still a refusal, never a crash
        con.execute("ROLLBACK TO op")
        outcome, detail = REFUSED, f"constraint: {e}"
    except _OP_ERRORS as e:
        # refused, not raised: a crash here is retried for good and holds every row behind it
        con.execute("ROLLBACK TO op")
        outcome, detail = REFUSED, f"this op cannot be applied: {type(e).__name__}: {e}"
    detail = _storable(detail)
    con.execute("RELEASE op")
    con.execute("UPDATE ops SET outcome = ?, detail = ? WHERE seq = ?", (outcome, detail, seq))
    out: dict[str, Any] = {"op_id": op["op_id"], "outcome": outcome, "seq": seq}
    if detail:
        out["detail"] = detail
    return out


ATOMIC_REFUSED = "cct db apply --atomic: "  # opens the refusal of a whole batch (dbq reads it)


@contextlib.contextmanager
def _after_commit(what: str) -> Iterator[None]:
    """A step after COMMIT: the ops are recorded, so its failure is a line on stderr, never an rc.

    A crash here ended the process with rc 1 and the writer closed applied rows as refused. The
    line must not start like a refusal (`dbq._SAID_NO`).
    """
    try:
        yield
    except Exception as e:  # noqa: BLE001 -- whatever it is, the batch stands
        print(f"cct: committed, but {what} failed: {type(e).__name__}: {e}", file=sys.stderr)


def apply(
    cfg: Config,
    ops: list[dict[str, Any]],
    *,
    atomic: bool = False,
    snapshot: bool = False,
    judge: bool = True,
) -> list[dict[str, Any]]:
    """Apply `ops` to THIS host's primary; return one result per op plus the trailer (last).

    ONE `BEGIN IMMEDIATE` for the batch. `atomic`: any refusal rolls the whole batch back and
    nothing is recorded (import's rule: a half-imported registry is worse than the file). So a
    replay of the whole batch finds all of its op ids or none, and applies it once.
    Every error raised from here means "nothing applied": what follows COMMIT cannot raise.
    `snapshot`: the trailer carries the post-apply primary as base64 when it is under 1 MiB,
    so a through-write refreshes its own replica in the same hop (read-your-writes).
    """
    _refuse_unless_primary(cfg, "apply")
    vocab = vocabulary(cfg, judge=judge)
    for op in ops:
        validate_op(op, vocab)
        if op["store"] != TEST_STORE and op["store"] not in cfg.db_stores:
            raise usage(f"cct db apply: store {op['store']} is off — add it to CCT_DB_STORES")
    p = primary_path(cfg)
    if not os.path.isfile(p):
        raise failed(f"cct db apply: no primary at {p} — run `cct db init` on this host first")
    con = _connect_rw(p)
    try:
        # D3: the schema moves only when the operator moves it (`cct db init`); an ordinary write
        # on an older schema fails loudly and leaves the rows queued, it never migrates.
        have = _user_version(con)
        _forward_refuse(have, "primary")
        if have != SCHEMA_VERSION:
            from . import dbalerts

            dbalerts.schema_old(cfg, have, SCHEMA_VERSION, _now(cfg))
            raise failed(
                f"cct db apply: the primary is schema {have}, this cct expects {SCHEMA_VERSION}. "
                f"A write never migrates it: run `cct db init` on the primary host "
                f"({cfg.db_primary or 'this host'}), then the queued rows drain on their own."
            )
        con.execute("BEGIN IMMEDIATE")
        results = [_apply_one(con, op, vocab) for op in ops]
        refused = [r for r in results if REFUSED in (r["outcome"], r.get("first_outcome"))]
        if atomic and refused:
            con.execute("ROLLBACK")
            raise usage(
                ATOMIC_REFUSED
                + "; ".join(f"{r['op_id'][:8]}: {r.get('detail', '')}" for r in refused)
                + " — nothing applied"
            )
        trailer: dict[str, Any] = {
            "trailer": 1,
            "seq": _max_seq(con),
            "now": _now(cfg),
            "user_version": _user_version(con),
        }
        snapshot = snapshot and _may_fit_inline(con)
        con.execute("COMMIT")
    finally:
        con.close()
    if snapshot:
        with _after_commit("the inline snapshot"):
            body = snapshot_bytes(cfg)
            if len(body) <= INLINE_SNAPSHOT_MAX:
                trailer["snapshot_b64"] = base64.b64encode(body).decode("ascii")
    if enabled(cfg, "mappings"):
        from . import dbmappingmirror

        with _after_commit("the mapping mirror"):
            dbmappingmirror.accept(cfg, ops, results)
    if {op["store"] for op in ops} not in ({"bus"}, {"mappings"}):
        with _after_commit("the mirror export"):
            _export_primary_mirror(cfg)
    results.append(trailer)
    return results


def _may_fit_inline(con: sqlite3.Connection) -> bool:
    """Could a snapshot of this primary be small enough to ride back in an apply trailer?

    Asked BEFORE the snapshot is built. Every registry/telemetry hop from a replica host asks
    for one, and a primary far past the inline cap built it anyway and threw it away: measured
    on the fleet primary (263 MB) 1.2 s, 1.2 CPU-s, 263 MB written to disk and 273 MB of RSS
    per hop, about 1,900 hops a day. The page count is what `VACUUM INTO` starts from (0.4 ms
    to read here). It packs the pages tighter, hence the factor: under it the snapshot is
    built and measured exactly as before; over it none is built, the trailer carries none, and
    the replica refreshes at its next pull, as it already did for every primary over the cap.
    """
    pages, size = (
        int(con.execute(f"PRAGMA {name}").fetchone()[0]) for name in ("page_count", "page_size")
    )
    return pages * size <= INLINE_PROBE_FACTOR * INLINE_SNAPSHOT_MAX


def _export_primary_mirror(cfg: Config) -> None:
    """After an in-process apply, keep the primary host's own mirror current (never fatal)."""
    _sweep_pull_tmp(cfg.db_dir)  # a primary past the inline cap rarely snapshots and never pulls
    with contextlib.suppress(CctError, OSError):
        _export_under_lock(cfg)


def _export_under_lock(
    cfg: Config, *, force: bool = False, out: Any | None = None
) -> dict[str, Any]:
    """Export the primary's mirrors, ONE pass at a time from the meta read to the meta write.

    Two applies each rewrote the hash record from their own read of it: one hash was lost, and the
    mirror that carried it counted as a hand edit from then on, so it stayed at that old version.
    """
    with locked(_meta_path(cfg)):
        meta = replica_meta(cfg)
        try:
            export_mirrors(cfg, meta, force=force, out=out, mappings=False)
        finally:  # a later store that raises must not lose the hashes of files already written
            write_json_atomic(_meta_path(cfg), meta, indent=2)
    return meta


def parse_ops(text: str) -> list[dict[str, Any]]:
    """The ops of `cct db apply --stdin`, one JSON object per line."""
    ops: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            rec = None
        if not isinstance(rec, dict):
            raise usage("cct db apply: stdin must be one JSON object per line")
        ops.append(rec)
    return ops


def apply_lines(cfg: Config, text: str, *, atomic: bool, snapshot: bool, judge: bool = True) -> str:
    """The stdin/stdout face of `apply`: JSON lines in, JSON lines out (one per op + trailer)."""
    from . import isolation

    ops = parse_ops(text)
    isolation.check_raw_ops(cfg, ops)
    results = apply(cfg, ops, atomic=atomic, snapshot=snapshot, judge=judge)
    return "".join(json.dumps(r) + "\n" for r in results)


# ── snapshot / pull / replica ────────────────────────────────────────────────────────────
def snapshot_file(cfg: Config) -> str:
    """A consistent point-in-time copy of the primary (`VACUUM INTO`) as a FILE; caller unlinks."""
    _refuse_unless_primary(cfg, "snapshot")
    p = primary_path(cfg)
    if not os.path.isfile(p):
        raise failed(f"cct db snapshot: no primary at {p} — run `cct db init` on this host first")
    _sweep_pull_tmp(cfg.db_dir)  # a killed earlier snapshot would otherwise stay for good
    tmp = os.path.join(cfg.db_dir, f".snap.{os.getpid()}.sqlite")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    con = _connect_ro(p, immutable=False)
    try:
        con.execute("VACUUM INTO ?", (tmp,))
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    finally:
        con.close()
    return tmp


def snapshot_bytes(cfg: Config) -> bytes:
    """A consistent point-in-time copy of the primary (`VACUUM INTO`), as bytes."""
    tmp = snapshot_file(cfg)
    try:
        with open(tmp, "rb") as fh:
            return fh.read()
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _file_sha256(path: str) -> tuple[str, int]:
    """(sha256 hex, size) of a file, read in 1 MiB chunks."""
    h, n = hashlib.sha256(), 0
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
            n += len(chunk)
    return h.hexdigest(), n


def snapshot_header_file(cfg: Config, path: str) -> dict[str, Any]:
    """`snapshot_header` for a snapshot FILE (hashed in chunks, never held).

    seq and user_version are read from that file, never the live primary: a write that commits
    after `VACUUM INTO` would be in the header and not in the file, and the replica's next
    `rows-since <seq>` would skip its rows.
    """
    sha, n = _file_sha256(path)
    con = _connect_ro(path, immutable=True)
    try:
        seq, uv = _max_seq(con), _user_version(con)
    finally:
        con.close()
    return {"seq": seq, "now": _now(cfg), "user_version": uv, "sha256": sha, "bytes": n}


def snapshot_header(cfg: Config, body: bytes) -> dict[str, Any]:
    """The header line `cct db snapshot --stdout` prints before the bytes."""
    # the `.snap.*.sqlite` name lets `_sweep_pull_tmp` reap it if this process is killed
    with tempfile.NamedTemporaryFile(dir=cfg.db_dir, prefix=".snap.", suffix=".sqlite") as fh:
        fh.write(body)
        fh.flush()
        return snapshot_header_file(cfg, fh.name)


def _verify_snapshot(body: bytes, header: dict[str, Any]) -> None:
    _verify_snapshot_counts(len(body), hashlib.sha256(body).hexdigest(), header)


def _verify_snapshot_counts(size: int, sha: str, header: dict[str, Any]) -> None:
    if size != header.get("bytes"):
        raise failed(
            f"cct db pull: snapshot is {size} bytes, header says {header.get('bytes')} — "
            f"keeping the current replica"
        )
    if sha != header.get("sha256"):
        raise failed("cct db pull: snapshot sha256 mismatch — keeping the current replica")


def _check_db_file(path: str, verb: str) -> int:
    """`PRAGMA quick_check` on a candidate database file; returns its user_version."""
    keep = "keeping the current replica" if verb == "pull" else "the live primary is untouched"
    try:
        con = _connect_ro(path, immutable=True)
        try:
            ok = " / ".join(
                x.strip()
                for x in str(con.execute("PRAGMA quick_check").fetchone()[0]).splitlines()
                if x.strip()
            )
            uv = _user_version(con)
        finally:
            con.close()
    except sqlite3.Error as e:
        raise failed(f"cct db {verb}: the file is not a readable database ({e}) — {keep}") from None
    if ok != "ok":
        raise failed(f"cct db {verb}: the file fails quick_check ({ok}) — {keep}")
    return uv


def _guard_rewind(have_seq: int, new_seq: int, accept_rewind: bool) -> None:
    """The seq-regression guard: a primary offering LESS than the replica holds is refused."""
    if new_seq < have_seq and not accept_rewind:
        raise failed(
            f"cct db pull: seq went BACKWARDS (this replica holds {have_seq}, the primary "
            f"offers {new_seq}) — the primary was restored from an older copy, or "
            f"CCT_DB_PRIMARY points at the wrong host. `cct db restore --from-replica` on the "
            f"primary, or `cct db pull --accept-rewind` to take the older state knowingly"
        )


_STALE_TMP_S = 600.0
_STALE_TMP_NO_PID_S = 86400.0  # a `*.tmp` that names no writer: no real write takes a day
_TMP_PID_RE = re.compile(r"\.(\d{1,9})(?:\.\d+)?\.tmp$")  # `<path>.<pid>[.<thread>].tmp`
TMP_ARCHIVE = "tmp-archive"  # <db dir>/tmp-archive/<YYYY-MM-DD>/: killed writes, kept


def _sweep_pull_tmp(db_dir: str) -> int:
    """Clear leftovers of killed processes older than 10 min out of `db_dir`; return the count.

    `.pull.*` and `.snap.*` (whole snapshots, rebuilt by the next pull) are deleted. Every other
    `*.tmp` (a killed atomic write of a mirror, meta or alert file) is MOVED to
    `tmp-archive/<day>/`, unless the writer its name carries still runs (a name without a pid:
    only after a day).

    cct-23: a killed pull skips its own cleanup and each leftover is a whole snapshot (~250 MB),
    so the next pull reaps them. The age floor keeps a CONCURRENT pull's live temp safe.
    """
    n = 0
    now = time.time()
    with contextlib.suppress(OSError):
        for f in os.listdir(db_dir):
            p = os.path.join(db_dir, f)
            # `.pull.<pid>.sqlite` (an interrupted pull), `.snap.<pid>.sqlite` (a killed primary
            # snapshot, one more whole copy)
            snapshot = f.startswith((".pull.", ".snap.")) and f.endswith(".sqlite")
            if snapshot or f.endswith(".tmp"):
                with contextlib.suppress(OSError):
                    if now - os.path.getmtime(p) > _STALE_TMP_S:
                        if snapshot:
                            os.unlink(p)
                        elif _tmp_abandoned(f, now - os.path.getmtime(p)):
                            _archive_tmp(db_dir, f, now)
                        else:
                            continue
                        n += 1
    return n


def _tmp_abandoned(name: str, age: float) -> bool:
    """Is the writer of this `*.tmp` gone? A recycled pid only delays the move, never a write."""
    from .outbox import writer_alive  # lazy: outbox pulls transcripts/engines (import cost)

    m = _TMP_PID_RE.search(name)
    if m is None:
        return age > _STALE_TMP_NO_PID_S
    return not writer_alive(int(m[1]))


def _archive_tmp(db_dir: str, name: str, now: float) -> None:
    """Move one killed write's leftover to today's archive folder, never over an earlier one."""
    day = os.path.join(db_dir, TMP_ARCHIVE, time.strftime("%Y-%m-%d", time.gmtime(now)))
    privdirs.makedirs(day, 0o700)
    dest = os.path.join(day, name)
    if os.path.lexists(dest):
        dest += f".{time.time_ns()}"
    os.rename(os.path.join(db_dir, name), dest)


def install_replica(
    cfg: Config,
    body: bytes,
    header: dict[str, Any],
    *,
    accept_rewind: bool = False,
    force_mirror: bool = False,
    out: Any | None = None,
) -> dict[str, Any]:
    """Verify, then atomically replace the replica with `body`; export mirrors; return the meta.

    The seq-regression guard (DESIGN-DB §4.1 step 3): a primary that offers a LOWER seq than the
    replica holds was restored from an older copy or is the wrong host; refused unless told.
    """
    out = sys.stderr if out is None else out
    _verify_snapshot(body, header)
    _private_dir(cfg.db_dir)
    _sweep_pull_tmp(cfg.db_dir)
    tmp = os.path.join(cfg.db_dir, f".pull.{os.getpid()}.sqlite")
    with open(tmp, "wb") as fh:
        fh.write(body)
        fh.flush()
        os.fsync(fh.fileno())
    meta = _install_replica_tmp(
        cfg, tmp, header, accept_rewind=accept_rewind, force_mirror=force_mirror, out=out
    )
    _clear_full_backoff(cfg)
    return meta


def _install_replica_tmp(
    cfg: Config,
    tmp: str,
    header: dict[str, Any],
    *,
    accept_rewind: bool,
    force_mirror: bool,
    out: Any,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The tail of an install: `tmp` is a fully written, fsynced, ALREADY size+sha-verified file."""
    try:
        uv = _check_db_file(tmp, "pull")
        _forward_refuse(uv, "replica")
        # ONE install at a time, from the meta read to the meta write: two pulls could both pass
        # the rewind guard, and the older one then left its file under the newer one's seq.
        with locked(replica_path(cfg)):
            prev = replica_meta(cfg)
            have_seq = int(prev.get("seq") or 0)
            new_seq = int(header.get("seq") or 0)
            _guard_rewind(have_seq, new_seq, accept_rewind)
            os.chmod(tmp, 0o600)
            os.replace(tmp, replica_path(cfg))
            now = _now(cfg)
            skew = float(header.get("now") or now) - now  # the PRIMARY's offset from our clock
            meta: dict[str, Any] = {
                "seq": new_seq,
                "snapshot_now": header.get("now"),
                "pulled_at": now,
                "source_host": cfg.db_primary,
                "sha256": header.get("sha256"),
                "user_version": uv,
                "skew_s": round(skew, 3),
                "mirrors": dict(prev.get("mirrors") or {}),
                "mirrors_prev": dict(prev.get("mirrors_prev") or {}),
                **(extra or {}),
            }
            if "small_conflicts" in prev:
                meta["small_conflicts"] = dict(prev["small_conflicts"])
            if new_seq < have_seq:
                print(
                    "cct db pull: took an OLDER primary state knowingly "
                    f"(seq {have_seq} -> {new_seq})",
                    file=out,
                )
            _skew_note(cfg, skew, out)
            export_mirrors(cfg, meta, force=force_mirror, out=out)
            write_json_atomic(_meta_path(cfg), meta, indent=2)
            return meta
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _skew_note(cfg: Config, skew: float, out: Any) -> None:
    """Once per host per day: the primary's clock and ours disagree by more than 30 s."""
    if abs(skew) <= SKEW_NOTE_S:
        return
    marker = os.path.join(cfg.db_dir, "skew-note.json")
    today = time.strftime("%Y-%m-%d", time.gmtime(_now(cfg)))
    seen = read_json(marker)
    if isinstance(seen, dict) and seen.get("day") == today:
        return
    write_json_atomic(marker, {"day": today})
    print(
        f"cct db: note — the primary's clock is {skew:+.0f}s from this host's (nothing is "
        f"ordered by it; replica ages use the local clock)",
        file=out,
    )


def pull(
    cfg: Config,
    *,
    deadline: float | None = None,
    accept_rewind: bool = False,
    force_mirror: bool = False,
    bootstrap: bool = False,
    force_full: bool = False,
    out: Any | None = None,
) -> dict[str, Any]:
    """Bring this host's replica up to the primary: the changed rows, else a full snapshot.

    cct-db (c): the replica asks for the rows newer than its seq (`dbrows`), applies them to a copy
    of itself and installs that only if every table's count+digest equals the primary's; anything
    else falls back to the full streamed snapshot, which stays the ground truth.
    """
    out = sys.stderr if out is None else out
    if is_primary(cfg):
        if not force_mirror:
            raise usage("cct db pull: this host IS the primary; it has no replica to pull")
        # nothing to pull: the DB is here, and `--force-mirror` still means "the DB wins"
        require_enabled(cfg, "db pull")
        return _export_under_lock(cfg, force=True, out=out)
    require_enabled(cfg, "db pull")  # a pull EXPORTS the mirror, which under OFF is the live store
    host = require_primary_configured(cfg)
    dl = cfg.db_deadline if deadline is None else deadline
    _private_dir(cfg.db_dir)
    _sweep_pull_tmp(cfg.db_dir)
    tmp = os.path.join(cfg.db_dir, f".pull.{os.getpid()}.sqlite")
    try:
        header, extra = None, None
        if not bootstrap and not force_full:
            from . import dbrows

            header, extra = dbrows.fetch(cfg, host, dl, tmp)
        if header is None:
            if not (bootstrap or force_full):
                _full_backoff_check(cfg)
            header = _full_with_backoff(cfg, host, dl, tmp, bootstrap)
            extra = {
                "full_at": _now(cfg),
                "inc_chain": 0,
                "last_pull": {"mode": "full", "bytes": header.get("bytes")},
            }
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    meta = _install_replica_tmp(
        cfg,
        tmp,
        header,
        accept_rewind=accept_rewind,
        force_mirror=force_mirror,
        out=out,
        extra=extra,
    )
    _clear_full_backoff(cfg)
    return meta


FULL_BACKOFF_S = 600.0  # after a failed full pull: no new full for this long, doubling per failure
FULL_BACKOFF_MAX_S = 21600.0


def _backoff_path(cfg: Config) -> str:
    return os.path.join(cfg.db_dir, "full-backoff.json")


def _clear_full_backoff(cfg: Config) -> None:
    """Any successful refresh, incremental or full, ends the backoff: the primary answers again."""
    with contextlib.suppress(OSError):
        os.unlink(_backoff_path(cfg))


def _full_backoff_check(cfg: Config) -> None:
    """Refuse a full pull while the last failed one's backoff runs.

    A killed 278 MB pull is not retried on every trigger (the incremental already ran and found
    nothing it could use). Only a host that HAS a replica backs off; a first pull is never held.
    """
    if not os.path.isfile(replica_path(cfg)) or _partial(cfg):
        return  # no replica to protect / a partial download: the retry only fetches the rest
    rec = read_json(_backoff_path(cfg))
    until = float(rec.get("until") or 0.0) if isinstance(rec, dict) else 0.0
    if _now(cfg) < until:
        raise failed(
            f"cct db pull: the last full snapshot failed; backing off {until - _now(cfg):.0f}s "
            "more (keeping the current replica; `cct db pull --full` overrides)"
        )


def _full_with_backoff(
    cfg: Config, host: str, dl: float, tmp: str, bootstrap: bool
) -> dict[str, Any]:
    """The full snapshot; a failure sets an exponential backoff, a success clears it."""
    try:
        header = _fetch_snapshot(cfg, host, dl, tmp, bootstrap)
    except CctError:
        if not os.path.isfile(replica_path(cfg)):
            raise
        rec = read_json(_backoff_path(cfg))
        fails = int(rec.get("fails") or 0) + 1 if isinstance(rec, dict) else 1
        wait = min(FULL_BACKOFF_S * 2 ** (fails - 1), FULL_BACKOFF_MAX_S)
        write_json_atomic(_backoff_path(cfg), {"fails": fails, "until": _now(cfg) + wait})
        raise
    _clear_full_backoff(cfg)
    return header


SNAPSHOT_GZIP_LEVEL = 3  # live DB: 278 MB -> 69 MB in ~2 s (level 1: 56 MB on a copy, 6: 47 MB)
STAGE_TTL_S = 3600.0  # the primary keeps a staged compressed snapshot this long for a resume
PARTIAL_TTL_S = 1800.0  # the replica trusts a partial download this long (< the primary's TTL)
_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")


def _stage_paths(cfg: Config, token: str) -> tuple[str, str]:
    base = os.path.join(cfg.db_dir, f".snapstage-{token}")
    return base + ".gz", base + ".json"


def stage_snapshot(cfg: Config) -> tuple[str, dict[str, Any]]:
    """Primary: VACUUM INTO, compress to a staged file a killed pull can resume; (token, header).

    The header (seq/now/user_version/bytes/sha256 of the DB file, `wire_bytes` of the staged .gz)
    is stored beside it, so a resume serves the SAME snapshot, not a fresh one.
    """
    if (same := _reusable_stage(cfg)) is not None:
        return same
    path = snapshot_file(cfg)
    token = _uuid4_hex()
    gz, meta = _stage_paths(cfg, token)
    try:
        header = snapshot_header_file(cfg, path)
        snap = _connect_ro(path, immutable=True)
        try:
            header["compact_epoch"] = epoch(snap)  # a compaction changes content, not seq
        finally:
            snap.close()
        comp = zlib.compressobj(SNAPSHOT_GZIP_LEVEL, zlib.DEFLATED, 31)
        with open(path, "rb") as src, open(gz, "wb") as dst:
            while chunk := src.read(1 << 20):
                dst.write(comp.compress(chunk))
            dst.write(comp.flush())
        header["wire_bytes"] = os.path.getsize(gz)
        write_json_atomic(meta, header)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
    _sweep_stages(cfg, keep=token)
    return token, header


STAGE_REUSE_S = 120.0  # a staged snapshot this young AND still at the primary's seq is served again
STAGE_ARCHIVE = "stage-archive"


def _reusable_stage(cfg: Config) -> tuple[str, dict[str, Any]] | None:
    """Several replicas falling back at once share ONE staged snapshot (Fable review 4 #10).

    Only a snapshot of the primary's CURRENT state is reused (same max seq), so a replica never
    installs an older state than a fresh stage would have given it.
    """
    now = time.time()
    try:
        files = [
            f for f in os.listdir(cfg.db_dir) if f.startswith(".snapstage-") and f.endswith(".json")
        ]
    except OSError:
        return None
    best = None
    for f in files:
        token = f[len(".snapstage-") : -len(".json")]
        hit = staged(cfg, token)
        if hit is None:
            continue
        mtime = os.path.getmtime(hit[0])
        if now - mtime <= STAGE_REUSE_S and (best is None or mtime > best[0]):
            best = (mtime, token, hit[1])
    if best is None or not os.path.isfile(primary_path(cfg)):
        return None  # (no primary: the real stage says so, naming `cct db init`)
    con = _connect_ro(primary_path(cfg), immutable=False)
    try:
        top, eph = _max_seq(con), epoch(con)
    finally:
        con.close()
    same = best[2].get("seq") == top and best[2].get("compact_epoch", "") == eph
    return (best[1], best[2]) if same else None


def _sweep_stages(cfg: Config, keep: str) -> None:
    """Move staged snapshots older than STAGE_TTL_S into `stage-archive/` (never deleted)."""
    now = time.time()
    with contextlib.suppress(OSError):
        for f in os.listdir(cfg.db_dir):
            if f.startswith(".snapstage-") and keep not in f:
                p = os.path.join(cfg.db_dir, f)
                with contextlib.suppress(OSError):
                    if now - os.path.getmtime(p) > STAGE_TTL_S:
                        arch = os.path.join(cfg.db_dir, STAGE_ARCHIVE)
                        privdirs.makedirs(arch, 0o700)
                        os.replace(p, os.path.join(arch, f.removeprefix(".")))


def staged(cfg: Config, token: str) -> tuple[str, dict[str, Any]] | None:
    """The staged snapshot (gz path, header) for `token`, or None (unknown, expired, malformed)."""
    if not _TOKEN_RE.fullmatch(token):
        return None
    gz, meta = _stage_paths(cfg, token)
    header = read_json(meta)
    try:
        fresh = time.time() - os.path.getmtime(gz) <= STAGE_TTL_S
        size = os.path.getsize(gz)
    except OSError:
        return None
    if not fresh or not isinstance(header, dict) or header.get("wire_bytes") != size:
        return None
    return gz, header


def _partial_paths(cfg: Config) -> tuple[str, str]:
    return (
        os.path.join(cfg.db_dir, ".snapshot-partial.gz"),
        os.path.join(cfg.db_dir, ".snapshot-partial.json"),
    )


def _partial(cfg: Config) -> tuple[str, int] | None:
    """(token, bytes) of a usable partial download left by a killed full pull, else None."""
    gz, meta = _partial_paths(cfg)
    rec = read_json(meta)
    try:
        size = os.path.getsize(gz)
        fresh = time.time() - os.path.getmtime(gz) <= PARTIAL_TTL_S
    except OSError:
        return None
    if not fresh or size <= 0 or not isinstance(rec, dict) or not isinstance(rec.get("token"), str):
        return None
    return rec["token"], size


def _drop_partial(cfg: Config) -> None:
    for p in _partial_paths(cfg):
        with contextlib.suppress(OSError):
            os.unlink(p)


def _fetch_snapshot(cfg: Config, host: str, dl: float, tmp: str, bootstrap: bool) -> dict[str, Any]:
    """Stream `db snapshot --stdout` into `tmp`; size+sha verified, fsynced; return the header."""
    from . import remote

    resume = _partial(cfg)  # a killed earlier pull left compressed bytes: continue, don't restart
    args = ["db", "snapshot", "--stdout", "--gzip"]
    if resume:
        args += ["--resume", resume[0], "--offset", str(resume[1])]
    sink = _SnapshotSink(tmp, _partial_paths(cfg), resume)
    try:
        rc, errb = remote.run_io_stream(cfg, host, args, deadline=dl, sink=sink.feed)
    except CctError as e:
        if bootstrap:
            raise failed(
                f"cct db: no replica yet and the primary '{host}' did not answer within "
                f"{dl:g}s — `cct db pull` once it is reachable ({e})"
            ) from None
        raise
    finally:
        sink.close()
        if sink.corrupt:
            _drop_partial(cfg)
    if rc != 0:
        err = errb.decode("utf-8", "replace").strip().splitlines()
        tail = err[-1] if err else f"rc {rc}"
        fix = "`cct db pull` once it is reachable" if bootstrap else "keeping the current replica"
        raise failed(f"cct db pull: the primary '{host}' served no snapshot ({tail}) — {fix}")
    header = sink.header
    if not isinstance(header, dict):
        raise failed("cct db pull: unreadable snapshot header — keeping the current replica")
    try:
        _verify_snapshot_counts(sink.size, sink.sha.hexdigest(), header)
    except CctError:
        _drop_partial(cfg)  # it completed but is wrong: a resume would only repeat it
        raise
    sink.sync()
    _drop_partial(cfg)
    return header


class _SnapshotSink:
    """Receives `cct db snapshot --stdout --gzip` in chunks: the header line, then the body.

    The body goes straight to `tmp` and through a running sha256, so a pull holds one chunk, never
    the 263 MB snapshot (541 MB peak RSS before). A header with no newline inside 64 KiB is garbage.
    A gzip body is inflated on the fly AND its compressed bytes are appended to the partial file,
    so a killed pull can resume (`resume` = the partial's (token, bytes) the request asked to
    continue from): when the primary confirms the same token and offset, the saved bytes are
    replayed through the inflater first; otherwise the partial restarts from this stream.
    """

    def __init__(
        self,
        tmp: str,
        part: tuple[str, str] | None = None,
        resume: tuple[str, int] | None = None,
    ) -> None:
        """Open nothing yet: the file is created when the header line has arrived."""
        self.tmp = tmp
        self.part = part
        self.resume = resume
        self.fh: Any = None
        self.pfh: Any = None  # the partial's compressed bytes, appended as they arrive
        self.buf = b""
        self.header: Any = None
        self.sha = hashlib.sha256()
        self.size = 0
        self.dead = False  # the header never parsed: swallow the rest, report at the end
        self.corrupt = False  # a gzip stream that does not inflate: never resume from it
        self.dec: Any = None  # zlib stream when the primary compressed the body
        self.wire = 0  # bytes that crossed the network (body, compressed)

    def feed(self, chunk: bytes) -> None:
        """One chunk of the child's stdout."""
        if self.dead:
            return
        if self.fh is None:
            self.buf += chunk
            nl = self.buf.find(b"\n")
            if nl < 0:
                self.dead = len(self.buf) > 65536
                return
            try:
                self.header = json.loads(self.buf[:nl].decode("utf-8"))
            except ValueError:
                self.dead = True
                return
            chunk, self.buf = self.buf[nl + 1 :], b""
            self.fh = open(self.tmp, "wb")  # noqa: SIM115 — closed by close(), after the stream ends
            self._start_body()
            if self.dead:
                return
        self._body(chunk, persist=True)

    def _start_body(self) -> None:
        h = self.header
        if not (isinstance(h, dict) and h.get("encoding") == "gzip"):
            return
        self.dec = zlib.decompressobj(31)
        token = h.get("token")
        if self.part is None or not isinstance(token, str):
            return
        gz, meta = self.part
        again = self.resume is not None and self.resume == (token, h.get("offset"))
        if again:
            with open(gz, "rb") as fh:  # the bytes an earlier attempt already fetched
                while saved := fh.read(1 << 20):
                    self._body(saved, persist=False)
        else:
            write_json_atomic(meta, {"token": token})
        self.pfh = open(gz, "ab" if again else "wb")  # noqa: SIM115 — closed by close()

    def _body(self, chunk: bytes, *, persist: bool) -> None:
        self.wire += len(chunk)
        if persist and self.pfh is not None:
            self.pfh.write(chunk)
        if self.dec is not None:
            try:
                chunk = self.dec.decompress(chunk)
            except zlib.error:
                self.dead = self.corrupt = True  # the size/sha check refuses it
                return
        self.fh.write(chunk)
        self.sha.update(chunk)
        self.size += len(chunk)

    def sync(self) -> None:
        """Flush + fsync the body (after close(), by path)."""
        with open(self.tmp, "rb") as fh:
            os.fsync(fh.fileno())

    def close(self) -> None:
        """Close the output files (idempotent)."""
        for name in ("fh", "pfh"):
            fh = getattr(self, name)
            if fh is not None:
                fh.close()
                setattr(self, name, None)


def install_inline(cfg: Config, trailer: dict[str, Any], *, out: Any | None = None) -> bool:
    """Install the snapshot an apply trailer carried (read-your-writes); False if it had none."""
    out = sys.stderr if out is None else out
    b64 = trailer.get("snapshot_b64")
    if not isinstance(b64, str) or is_primary(cfg):
        return False
    body = base64.b64decode(b64)
    header = {
        "seq": trailer.get("seq"),
        "now": trailer.get("now"),
        "user_version": trailer.get("user_version"),
        "sha256": hashlib.sha256(body).hexdigest(),
        "bytes": len(body),
    }
    install_replica(cfg, body, header, out=out)
    return True


# ── the org registry as a document (the mirror shape) ───────────────────────────────────
def orgs_doc(con: sqlite3.Connection) -> dict[str, Any]:
    """The v1 orgs.json shape read out of a connection (key order = the contract's)."""
    doc: dict[str, Any] = {"v": 1, "_what": MIRROR_WHAT, "orgs": []}
    query = (
        "SELECT org, mission, folder FROM orgs ORDER BY pos, org"
        if _user_version(con) >= 2
        else "SELECT org, mission, NULL AS folder FROM orgs ORDER BY pos, org"
    )
    for row in con.execute(query):
        e: dict[str, Any] = {
            "org": row["org"],
            "mission": row["mission"],
            "fleets": [
                r["fleet"]
                for r in con.execute(
                    "SELECT fleet FROM org_fleets WHERE org = ? ORDER BY pos, fleet", (row["org"],)
                )
            ],
        }
        pre = [
            r["prefix"]
            for r in con.execute(
                "SELECT prefix FROM org_agent_prefixes WHERE org = ? ORDER BY pos, prefix",
                (row["org"],),
            )
        ]
        if pre:
            e["agent_prefixes"] = pre
        if row["folder"] is not None:
            e["folder"] = row["folder"]
        if _user_version(con) >= 10:
            subs = con.execute(
                "SELECT fleet, parent, kind FROM org_fleets WHERE org = ? AND parent IS NOT NULL "
                "ORDER BY pos, fleet",
                (row["org"],),
            ).fetchall()
            if subs:
                e["fleet_parents"] = {r["fleet"]: r["parent"] for r in subs}
                kinds = {r["fleet"]: r["kind"] for r in subs if r["kind"]}
                if kinds:
                    e["fleet_kinds"] = kinds
        doc["orgs"].append(e)
    doc["hidden"] = {
        "fleets": [
            r["pattern"]
            for r in con.execute(
                "SELECT pattern FROM hidden WHERE kind='fleet' ORDER BY pos, pattern"
            )
        ],
        "agent_prefixes": [
            r["pattern"]
            for r in con.execute(
                "SELECT pattern FROM hidden WHERE kind='agent_prefix' ORDER BY pos, pattern"
            )
        ],
    }
    return doc


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mirror_is_ours(meta: dict[str, Any], key: str, current: str | None) -> bool:
    """Is the mirror file's hash one cct itself wrote: the recorded one or the one before it?"""
    return current is not None and current in (
        (meta.get("mirrors") or {}).get(key),
        (meta.get("mirrors_prev") or {}).get(key),
    )


def keep_aside(path: str, out: Any) -> None:
    """Give a hand-edited mirror a second name before `--force-mirror` overwrites it."""
    if os.path.lexists(path):
        print(f"cct db: {path}: the old file is kept at {keep_copy(path, 'aside')}", file=out)


def mirror_stamp(
    cfg: Config, meta: dict[str, Any], key: str, new_sha: str, on_disk: str | None = None
) -> None:
    """Record `new_sha` for `key` in the meta file BEFORE the mirror file is replaced.

    The export used to write the file and the meta (hash record) afterwards, so a kill or an
    overlapping pull between the two left a file the record did not know: every later export took
    it for a hand edit and parked the DB's version in `.db-export` for good. Now the record leads:
    the new hash is `mirrors[key]` and the one it replaces stays in `mirrors_prev[key]`, so at any
    interruption the file on disk (old or new) is one of the two and is recognised as ours.
    """
    mirrors = meta.setdefault("mirrors", {})
    if mirrors.get(key) == new_sha:
        return
    # `on_disk` (ours) stays known across any number of writes that fail after their stamp
    meta.setdefault("mirrors_prev", {})[key] = on_disk or mirrors.get(key)
    mirrors[key] = new_sha
    write_json_atomic(_meta_path(cfg), meta, indent=2)


def mirror_path(cfg: Config) -> str:
    """Where the org registry's legacy readers look: `<cct_dir>/orgs.json` (cct/orgs.py)."""
    from . import orgs

    return orgs.path(cfg)


def _semantic(doc: Any) -> Any:
    """A document with its commentary removed: what a hand edit could have changed."""
    if not isinstance(doc, dict):
        return doc
    return {k: v for k, v in doc.items() if k != "_what"}


def export_mirrors(
    cfg: Config,
    meta: dict[str, Any],
    *,
    force: bool = False,
    out: Any | None = None,
    mappings: bool = True,
) -> None:
    """Export only enabled stores: disabling one never touches its legacy files."""
    out = sys.stderr if out is None else out
    from . import dbalerts, dbreports, dbsmall, dbstatus

    with dbalerts.mirror_pass(cfg):
        if enabled(cfg, "orgs"):
            export_orgs(cfg, meta, force=force, out=out)
        if enabled(cfg, "fleet_reports"):
            dbreports.export(cfg, meta, force=force, out=out)
        if enabled(cfg, "agent_status"):
            dbstatus.export(cfg, meta, force=force, out=out)
        dbsmall.export(cfg, meta, force=force, out=out)
    if mappings and enabled(cfg, "mappings"):
        from . import dbmappingmirror

        dbmappingmirror.export(cfg, force=force, out=out)


def export_orgs(
    cfg: Config, meta: dict[str, Any], *, force: bool = False, out: Any | None = None
) -> str:
    """Write the orgs mirror from THIS host's replica/primary; hand-edit guard (DESIGN-DB §4.3).

    Returns 'written' | 'unchanged' | 'diverged'. A mirror whose CONTENT is neither what we last
    wrote nor what we would write now was edited by hand: it is NOT overwritten — the export
    lands beside it as `orgs.json.db-export`, the bus and stderr say so, and `cct org import`
    adopts the edit (or `--force-mirror` discards it). A legacy file whose content already equals
    the DB's (the state right after the migration import) is adopted silently.
    """
    out = sys.stderr if out is None else out
    from . import dbalerts

    con = open_read(cfg)
    try:
        doc = orgs_doc(con)
    finally:
        con.close()
    text = json.dumps(doc, indent=2)
    path = mirror_path(cfg)
    new_sha = _sha(text)
    mirrors = meta.setdefault("mirrors", {})
    cur_sha: str | None = None
    cur_doc: Any = None
    try:
        with open(path, encoding="utf-8") as fh:
            cur_text = fh.read()
        cur_sha = _sha(cur_text)
        cur_doc = json.loads(cur_text)
    except (OSError, ValueError):
        cur_doc = None
    if cur_sha == new_sha:
        mirrors["orgs.json"] = new_sha
        dbalerts.mirror(cfg, path, None)
        return "unchanged"
    foreign = cur_sha is not None and not mirror_is_ours(meta, "orgs.json", cur_sha)
    if foreign and _semantic(cur_doc) != _semantic(doc) and not force:
        side = path + ".db-export"
        write_json_atomic(side, doc, indent=2)
        print(
            f"cct db: {path} was edited by hand since the last export — NOT overwritten. The "
            f"export is at {side}; adopt the edit with `cct org import {path}` or discard it "
            f"with `cct db pull --force-mirror`",
            file=out,
        )
        dbalerts.mirror(cfg, path, cur_sha)
        return "diverged"
    if foreign and _semantic(cur_doc) != _semantic(doc):
        keep_aside(path, out)
    mirror_stamp(cfg, meta, "orgs.json", new_sha, None if foreign else cur_sha)
    write_json_atomic(path, doc, indent=2)
    with contextlib.suppress(OSError):
        os.unlink(path + ".db-export")
    dbalerts.mirror(cfg, path, None)
    return "written"


def mirror_diverged(cfg: Config) -> bool:
    """True iff the mirror on disk is a hand edit: not the last export, and not what we'd export."""
    meta = replica_meta(cfg)
    try:
        with open(mirror_path(cfg), encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return False
    if mirror_is_ours(meta, "orgs.json", _sha(text)):
        return False
    try:
        cur = json.loads(text)
        con = open_read(cfg)
    except (ValueError, CctError):
        return True
    try:
        return bool(_semantic(cur) != _semantic(orgs_doc(con)))
    finally:
        con.close()


# ── import: the file as a diff ──────────────────────────────────────────────────────────
def _row_parents(row: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """One org entry's `fleet_parents` (+ `fleet_kinds`) as {sub: (parent, kind)}."""
    fk = row.get("fleet_kinds")
    kinds: dict[str, Any] = fk if isinstance(fk, dict) else {}
    fp = row.get("fleet_parents")
    return {
        sub: (par, str(kinds.get(sub) or ""))
        for sub, par in (fp.items() if isinstance(fp, dict) else ())
        if isinstance(sub, str) and isinstance(par, str) and sub and par
    }


def _doc_state(doc: Any) -> dict[str, Any]:
    """Normalise a v1 orgs document into lookups; malformed shapes are refused."""
    if not isinstance(doc, dict) or doc.get("v") != 1 or not isinstance(doc.get("orgs"), list):
        raise usage('cct org import: not a v1 orgs document ({"v": 1, "orgs": [...]})')
    orgs: list[tuple[str, str]] = []
    fleets: dict[str, str] = {}
    prefixes: dict[str, str] = {}
    folders: dict[str, str] = {}
    parents: dict[str, tuple[str, str]] = {}
    for row in doc["orgs"]:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("org"), str)
            or not row["org"].strip()
        ):
            raise usage("cct org import: malformed org entry (needs a non-empty 'org')")
        org = row["org"].strip()
        orgs.append((org, str(row.get("mission") or "")))
        if "folder" in row:
            try:
                folders[org] = _folder(row["folder"])
            except RefusedError as e:
                raise usage(f"cct org import: org {org!r}: {e}") from None
        for f in row.get("fleets") or []:
            if isinstance(f, str) and f:
                fleets.setdefault(f, org)  # the dash: a fleet belongs to the FIRST org naming it
        for p in row.get("agent_prefixes") or []:
            if isinstance(p, str) and p:
                prefixes.setdefault(p, org)
        parents.update(_row_parents(row))
    hidden: dict[str, Any] = doc["hidden"] if isinstance(doc.get("hidden"), dict) else {}
    hid: list[tuple[str, str]] = []
    for kind, key in (("fleet", "fleets"), ("agent_prefix", "agent_prefixes")):
        hid.extend((kind, pat) for pat in hidden.get(key) or [] if isinstance(pat, str) and pat)
    return {
        "orgs": orgs,
        "fleets": fleets,
        "prefixes": prefixes,
        "hidden": hid,
        "folders": folders,
        "parents": parents,
    }


def import_unknown_keys(doc: dict[str, Any]) -> list[str]:
    """List every unsupported input key before import can read, queue or write any DB state."""
    _doc_state(doc)
    unknown = [
        f"top-level key {key!r}" for key in sorted(doc.keys() - {"v", "orgs", "hidden", "_what"})
    ]
    for row in doc["orgs"]:
        unknown.extend(
            f"org {row['org']!r}: key {key!r}"
            for key in sorted(
                row.keys()
                - {
                    "org",
                    "mission",
                    "folder",
                    "fleets",
                    "agent_prefixes",
                    "fleet_parents",
                    "fleet_kinds",
                    "_what",
                }
            )
        )
    hidden = doc.get("hidden")
    if isinstance(hidden, dict):
        unknown.extend(
            f"hidden key {key!r}"
            for key in sorted(hidden.keys() - {"fleets", "agent_prefixes", "_what"})
        )
    return unknown


def overlay_map(doc: Any) -> dict[str, str]:
    """The dash's `dash-org-assign.json` (`{"v":1,"assign":{fleet: org|"@orgless"}}`) as a map."""
    if not isinstance(doc, dict) or doc.get("v") != 1 or not isinstance(doc.get("assign"), dict):
        raise usage(
            'cct org import --overlay: not a dash assignment file ({"v": 1, "assign": {...}})'
        )
    return {f: o for f, o in doc["assign"].items() if isinstance(f, str) and isinstance(o, str)}


class _Diff:
    """The ops that take the primary from `cur` to `want` (DESIGN-DB §7.1), collected in order."""

    def __init__(self, cfg: Config, writer: str) -> None:
        self.cfg, self.writer = cfg, writer
        self.ops: list[dict[str, Any]] = []
        self.warnings: list[str] = []

    def op(self, name: str, **args: Any) -> None:
        self.ops.append(make_op(self.cfg, "orgs", name, args, writer=self.writer))

    def merge(self, want: dict[str, Any], cur: dict[str, Any], *, replace: bool = False) -> None:
        """Adds, moves and re-missions: everything the file states that the primary lacks."""
        cur_orgs = {o.casefold(): (o, m) for o, m in cur["orgs"]}
        for org, mission in want["orgs"]:
            got = cur_orgs.get(org.casefold())
            if got is None:
                self.op("add", org=org, mission=mission)
            elif got[1] != mission:
                self.op("set-mission", org=got[0], mission=mission)
        self.folders(want, cur)
        links = self.unlink(want, cur, replace=replace)
        for fleet, org in want["fleets"].items():
            have_org = cur["fleets"].get(fleet)
            if have_org is None:
                self.op("add-fleet", org=org, fleet=fleet)
            elif have_org.casefold() != org.casefold():
                self.op("move-fleet", org=org, fleet=fleet)
        self.parents(want, {"parents": links})
        for prefix, org in want["prefixes"].items():
            have_org = cur["prefixes"].get(prefix)
            if have_org is None:
                self.op("prefix-add", org=org, prefix=prefix)
            elif have_org.casefold() != org.casefold():
                self.op("prefix-rm", prefix=prefix)
                self.op("prefix-add", org=org, prefix=prefix)
        for kind, pat in want["hidden"]:
            if (kind, pat) not in cur["hidden"]:
                self.op("hide", kind=kind, pattern=pat)

    def unlink(
        self, want: dict[str, Any], cur: dict[str, Any], *, replace: bool
    ) -> dict[str, tuple[str, str]]:
        """Clear the sub-fleet links that are in the file's way; return the links left standing.

        The primary refuses to move either end of a linked pair, and links are one hop deep, so a
        link goes first when an end changes org or role (`parents` sets it again if the file
        still states it). `--replace` also clears every link the file omits. A fleet the file
        does not mention keeps its link in a merge: the primary then refuses the move and says so.
        """

        def moves(fleet: str) -> bool:
            org = want["fleets"].get(fleet)
            have = cur["fleets"].get(fleet)
            return bool(org and have and org.casefold() != have.casefold())

        parents = {parent for parent, _kind in want["parents"].values()}
        left: dict[str, tuple[str, str]] = {}
        for fleet, link in cur["parents"].items():
            parent = link[0]
            blocks = (
                moves(fleet) or moves(parent) or fleet in parents or parent in want["parents"]
            ) and (replace or fleet in want["fleets"])
            omitted = replace and fleet in want["fleets"] and fleet not in want["parents"]
            if blocks or omitted:
                self.op("set-fleet-parent", fleet=fleet, parent="", kind="")
            else:
                left[fleet] = link
        return left

    def parents(self, want: dict[str, Any], cur: dict[str, Any]) -> None:
        """Sub-fleet links the file states that the primary lacks (after the fleets exist)."""
        for fleet, (parent, kind) in want["parents"].items():
            if cur["parents"].get(fleet) != (parent, kind):
                self.op("set-fleet-parent", fleet=fleet, parent=parent, kind=kind)

    def folders(self, want: dict[str, Any], cur: dict[str, Any]) -> None:
        """Apply explicit folder values; an omitted legacy field never clears a folder."""
        current = {org.casefold(): folder for org, folder in cur["folders"].items()}
        for org, folder in want["folders"].items():
            if current.get(org.casefold()) != folder:
                self.op("set-folder", org=org, folder=folder)

    def replace(self, want: dict[str, Any], cur: dict[str, Any]) -> None:
        """`--replace`: what the file omits goes (fleets, prefixes, hidden rows, then orgs)."""
        gone = [f for f in cur["fleets"] if f not in want["fleets"]]
        for fleet in sorted(gone, key=lambda f: f not in cur["parents"]):  # sub-fleets first
            self.op("remove-fleet", fleet=fleet)
        for prefix in cur["prefixes"]:
            if prefix not in want["prefixes"]:
                self.op("prefix-rm", prefix=prefix)
        for kind, pat in cur["hidden"]:
            if (kind, pat) not in want["hidden"]:
                self.op("unhide", kind=kind, pattern=pat)
        want_keys = {o.casefold() for o, _ in want["orgs"]}
        for org, _m in cur["orgs"]:
            if org.casefold() not in want_keys:
                self.op("rm", org=org)

    def overlay(self, assign: dict[str, str], known: set[str], after: dict[str, str]) -> None:
        """The dash's click-assignments AFTER the file: `@orgless` removes, a known org moves.

        `after` is fleet -> org as the file leaves it; an assignment the state already satisfies
        emits nothing, so re-importing the same file + overlay is "nothing to do" (DB-08).
        """
        for fleet, org in assign.items():
            have = after.get(fleet)
            if org == "@orgless":
                if have is not None:
                    self.op("remove-fleet", fleet=fleet)
            elif org.casefold() in known:
                if have is None or have.casefold() != org.casefold():
                    self.op("move-fleet", org=org, fleet=fleet)
            else:
                self.warnings.append(
                    f"overlay: {fleet!r} -> unknown org {org!r} (refused, as the dash does)"
                )

    def near_duplicates(self, fleets: set[str]) -> None:
        """Two fleet names one edit apart are probably one fleet misspelled; both kept, said."""
        names = sorted(fleets)
        for i, a in enumerate(names):
            self.warnings.extend(
                f"near-duplicate fleets {a!r} and {b!r} — a typo? both kept; decide with "
                f"`cct org remove-fleet` / `move-fleet`"
                for b in names[i + 1 :]
                if _edit1(a, b)
            )


def import_ops(
    cfg: Config,
    doc: dict[str, Any],
    *,
    overlay: dict[str, str] | None = None,
    replace: bool = False,
    allow_unknown_keys: bool = False,
    writer: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """The ops that make the primary equal `doc` (+ overlay), and the warnings a dry run lists.

    Default = merge-to-file-state (adds, moves, re-missions, never deletes what the file omits);
    `replace` also removes what the file does not mention. The overlay is applied AFTER the file
    with the dash's semantics: `@orgless` -> remove-fleet, a named org -> move-fleet into it.
    """
    unknown = import_unknown_keys(doc)
    if unknown and not allow_unknown_keys:
        raise usage(
            "cct org import: unsupported keys would be discarded: "
            + "; ".join(unknown)
            + ". Use --allow-unknown-keys to acknowledge this loss."
        )
    want = _doc_state(doc)
    con = open_read(cfg)
    try:
        cur = _doc_state(orgs_doc(con))
    finally:
        con.close()
    diff = _Diff(cfg, writer)
    diff.merge(want, cur, replace=replace)
    if replace:
        diff.replace(want, cur)
    known = {o.casefold() for o, _ in want["orgs"]} | {o.casefold() for o, _ in cur["orgs"]}
    after = {} if replace else dict(cur["fleets"])
    after.update(want["fleets"])
    diff.overlay(overlay or {}, known, after)
    diff.near_duplicates(set(want["fleets"]) | set(cur["fleets"]))
    return diff.ops, diff.warnings


def _edit1(a: str, b: str) -> bool:
    """True iff a and b differ by exactly one insertion, deletion or substitution."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i + (len(a) == len(b)) :] == b[i + 1 :]


# ── status ──────────────────────────────────────────────────────────────────────────────
def litestream_age(cfg: Config) -> float | None:
    """Seconds since the newest file under the Litestream replica dir changed; None = unknown."""
    if not cfg.db_litestream_dir:
        return None
    newest = _litestream_newest(cfg)
    return None if not newest else max(0.0, _now(cfg) - newest)


def _journalctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["journalctl", "--user", *args], capture_output=True, text=True, timeout=30, check=False
    )


def _litestream_journal_error() -> str:
    """The newest `level=ERROR` journal line of the unit within LITESTREAM_JOURNAL_S ("" = none)."""
    try:
        got = _journalctl(
            "-u",
            LITESTREAM_UNIT,
            "--since",
            f"-{int(LITESTREAM_JOURNAL_S)}s",
            "--no-pager",
            "-o",
            "cat",
        )
    except (OSError, subprocess.SubprocessError):
        return ""  # no journalctl here: no verdict from the journal
    errs = [ln for ln in (got.stdout or "").splitlines() if "level=ERROR" in ln]
    return errs[-1].strip()[:160] if errs else ""


def _unit_down() -> bool:
    """True only when systemd says the Litestream unit is not active (no systemctl: False)."""
    try:
        return _systemctl("is-active", "--quiet", LITESTREAM_UNIT).returncode != 0
    except (OSError, subprocess.SubprocessError):
        return False


def litestream_health(cfg: Config) -> tuple[float | None, str]:
    """(replica age, why it is unhealthy) — why "" means healthy; age None = not configured.

    An old newest file alone proves nothing: Litestream only writes when the primary changed, so an
    idle DB leaves the replica quiet for as long as it likes (#1155: 56 false alerts in 6 days).
    Unhealthy means ONE of: the primary changed more than LITESTREAM_STALE_S after the newest
    replica file (replication fell behind); the unit is down while the replica is that old; or the
    unit's journal has a `level=ERROR` line from the last LITESTREAM_JOURNAL_S.
    """
    age = litestream_age(cfg)
    if age is None:
        return None, ""
    err = _litestream_journal_error()
    if err:
        return (
            age,
            f"the unit logged an error in the last {LITESTREAM_JOURNAL_S // 60:g} min: {err}",
        )
    if age <= LITESTREAM_STALE_S:
        return age, ""
    if _unit_down():
        return age, f"{LITESTREAM_UNIT} is not active and the replica is {int(age)}s old"
    behind = _primary_mtime(cfg) - (_now(cfg) - age)
    if behind > LITESTREAM_STALE_S:
        return age, f"the primary changed {int(behind)}s after the newest replica file"
    return age, ""


def _primary_mtime(cfg: Config) -> float:
    """When a writer last touched the primary: its file, or a -wal that holds frames (0.0 = never).

    A reader (`cct db status`) creates an EMPTY -wal and rewrites its mtime; that is not activity.
    """
    newest = 0.0
    for suffix in ("", "-wal"):
        with contextlib.suppress(OSError):
            st = os.stat(primary_path(cfg) + suffix)
            if suffix == "" or st.st_size > 0:
                newest = max(newest, st.st_mtime)
    return newest


def _litestream_newest(cfg: Config) -> float:
    """The newest mtime under the replica dir (0.0 when there is no file)."""
    newest = 0.0
    for root, _dirs, files in os.walk(cfg.db_litestream_dir):
        for f in files:
            with contextlib.suppress(OSError):
                newest = max(newest, os.stat(os.path.join(root, f)).st_mtime)
    return newest


def status(cfg: Config) -> dict[str, Any]:
    """What `cct db status` reports: role, seq, age, pending/refused counts, HARD findings."""
    from . import dbalerts, dbq, dbreports, dbsmall, dbstatus

    out: dict[str, Any] = {
        "enabled": enabled(cfg),
        "stores": sorted(cfg.db_stores),
        "fleet_report_mirror_diverged": dbreports.diverged(cfg),
        "primary": cfg.db_primary,
        "role": "primary" if is_primary(cfg) else "replica",
        "db_dir": cfg.db_dir,
        "hard": [],
    }
    if enabled(cfg, "agent_status"):
        out["agent_status_mirror_diverged"] = dbstatus.diverged(cfg)
    if any(enabled(cfg, store) for store in dbsmall.STORES):
        out["small_mirror_diverged"] = dbsmall.diverged(cfg)
    if not is_primary(cfg) and os.path.isfile(primary_path(cfg)):
        out["hard"].append(
            f"a primary.sqlite exists on a NON-primary host ({primary_path(cfg)}) — two primaries "
            f"fork the truth; remove it or fix CCT_DB_PRIMARY"
        )
    p = primary_path(cfg) if is_primary(cfg) else replica_path(cfg)
    out["seq"] = None
    if os.path.isfile(p):
        con = _connect_ro(p, immutable=not is_primary(cfg))
        try:
            out["seq"] = _max_seq(con)
            out["user_version"] = _user_version(con)
            out["orgs"] = int(con.execute("SELECT COUNT(*) FROM orgs").fetchone()[0])
            out["org_fleets"] = int(con.execute("SELECT COUNT(*) FROM org_fleets").fetchone()[0])
        finally:
            con.close()
    if is_primary(cfg):
        age, why = litestream_health(cfg)
        out["litestream_age_s"] = age
        dbalerts.litestream(cfg, age, LITESTREAM_STALE_S, why)  # once per incident, then recovery
        if why:
            out["hard"].append(
                f"the Litestream replica at {cfg.db_litestream_dir} is unhealthy ({why}) — is "
                f"`cct-litestream.service` running?"
            )
    else:
        out["replica_age_s"] = replica_age(cfg)
        out["replica_meta"] = replica_meta(cfg)
        out["mirror_diverged"] = mirror_diverged(cfg) if os.path.isfile(p) else False
    out["pending"] = dbq.pending_count(cfg)
    out["refused"] = len(dbq.refused_rows(cfg))
    return out


def render_status(st: dict[str, Any]) -> str:
    """Human lines for `cct db status`."""
    seq = st.get("seq")
    lines = [
        f"db: {'on' if st['enabled'] else 'OFF'}  role={st['role']}  "
        f"primary={st['primary'] or '-'}",
        f"seq: {'no database yet' if seq is None else seq}  orgs={st.get('orgs', '-')} "
        f"fleets={st.get('org_fleets', '-')}",
    ]
    if st["role"] == "replica":
        age = st.get("replica_age_s")
        diverged = "  MIRROR DIVERGED (hand edit; `cct org import <file>` adopts it)"
        lines.append(
            f"replica age: {'never pulled' if age is None else f'{int(age)}s'}"
            + (diverged if st.get("mirror_diverged") else "")
        )
    else:
        la = st.get("litestream_age_s")
        lines.append(
            f"litestream: {'not configured' if la is None else f'{int(la)}s since last write'}"
        )
    lines.extend(
        f"MIRROR DIVERGED: {path}; cct fleet-report import <file> --apply adopts it"
        for path in st.get("fleet_report_mirror_diverged", [])
    )
    lines.extend(
        f"MIRROR DIVERGED: {path}; cct agent-status import <file> --apply adopts it"
        for path in st.get("agent_status_mirror_diverged", [])
    )
    lines.extend(
        f"MIRROR DIVERGED: {path}; cct db import <store> <file> --apply adopts it"
        for path in st.get("small_mirror_diverged", [])
    )
    lines.append(f"queue: {st['pending']} pending, {st['refused']} refused")
    lines.extend(f"HARD: {h}" for h in st["hard"])
    return "\n".join(lines)


def hard_exit(st: dict[str, Any]) -> int:
    """The exit code of `cct db status`: 3 when a HARD finding exists, else 0."""
    return EXIT_FAILED if st["hard"] else 0
