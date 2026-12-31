"""Mapping files (C2): <MAP_DIR>/<name>.json, filename == tmux session name.

ALL writes are read-MERGE-write (F6): empty caller values never clobber recorded ones.
Byte shape per CMP-03: single-line json.dumps, field order tmux_name/cwd/uuid/engine/model/
resume_status/project/fleet/account/started_at, then additive fields. uuid is "" when
unknown, never null. Legacy branch mappings MUST parse; load() returns what is on disk.

#50-A identity v2: the canonical store is ids/<cct_uuid>.json (cct/ids.py); this module is
the dual-read/dual-write facade. Reads prefer the v2 record (D6.2) and fall back to the
legacy file; EVERY write updates the record AND maintains the legacy file as a MIRROR
(same shape plus an additive trailing ``cct_uuid``) under locked(), so external consumers
and a prod revert keep reading mirrors. An untouched legacy file gains its record lazily on
first write. CCT_IDV2=off short-circuits every v2 branch. The public API and the legacy
return shape are FROZEN.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

from . import privdirs
from .errors import EXIT_BLOCKED, EXIT_FAILED, CctError, NoMappingError, failed, usage
from .jsonio import locked, move_aside, read_existing, read_json, write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from typing import TextIO

    from .config import Config

__all__ = [
    "FIELD_ORDER",
    "all_names",
    "exists",
    "load",
    "load_listing",
    "path",
    "rename_mapping",
    "session_ident",
    "set_fields",
    "upsert",
    "uuid_owner",
]

# Truth-of-this-spawn fields: always overwritten by upsert.
# Sticky fields: kept from the prior mapping when the caller passes empty.
FIELD_ORDER = (
    "tmux_name",
    "cwd",
    "uuid",
    "engine",
    "model",
    "resume_status",
    "project",
    "fleet",
    "account",
    "started_at",
    "tags",
    # APPENDED LAST, never grouped beside `model` however related the two are. C52 pins the
    # first ten keys as a PREFIX, and the bus row taught this the hard way one unit ago: a field
    # inserted beside its semantic sibling broke an ordered tail assertion. Append is the
    # convention for these records because other builds read them.
    "effort",
)


def rolled_history(m: dict[str, Any]) -> dict[str, Any]:
    """``{"history": [...]}`` when this mapping HAS a roll lineage, else ``{}``.

    The C2 additive-keys rule, as ``former_name``: the key appears only where a roll was
    followed, so every never-rolled row stays byte-identical (CONTRACT-1 pin ii).
    """
    h = m.get("history")
    return {"history": h} if isinstance(h, list) and h else {}


def session_ident(m: dict[str, Any] | None, fallback_name: str = "") -> str:
    """The STABLE identity to key per-session files by: cct_uuid > uuid > the name.

    ONE resolver for every identity-keyed namespace (briefs, recovered drafts). The name is
    the LAST resort: a name-keyed file is a satellite the rename sweep has to know about.
    Blank or whitespace-only ids do not count; each candidate is stripped first.
    """
    d = m or {}
    for key in ("cct_uuid", "uuid"):
        v = str(d.get(key) or "").strip()
        if v:
            return v
    return fallback_name


def path(cfg: Config, name: str) -> str:
    """Absolute path of the mapping file for a session name."""
    return os.path.join(cfg.map_dir, name + ".json")


def _hydrate_parent(cfg: Config, m: dict[str, Any], fallback_name: str = "") -> dict[str, Any]:
    """Derive a branch view/mirror's legacy ``parent`` NAME from the parent id.

    Ruling 2026-07-27: the RECORD carries only parent_cct_uuid; the name is display output
    derived at render (so it follows a parent rename), filled only when absent.
    ``fallback_name`` keeps display continuity when the id resolves to nothing. Keeps the
    cct_uuid pointer LAST.
    """
    if m.get("is_branch") and not m.get("parent"):
        from . import ids as ids_mod

        pname = ids_mod.parent_name_of(cfg, str(m.get("parent_cct_uuid") or ""))
        pname = pname or fallback_name
        if pname:
            tail = m.pop("cct_uuid", None)
            m["parent"] = pname
            if tail is not None:
                m["cct_uuid"] = tail
    return m


def enrich_parent_id(cfg: Config, m: dict[str, Any]) -> dict[str, Any]:
    """Lazy-upgrade a legacy branch's parent NAME to parent_cct_uuid on its first write.

    Unresolvable (parent gone / kill-switch history) keeps lineage in the mirror name alone:
    degrade, never refuse.
    """
    if m.get("is_branch") and m.get("parent") and not m.get("parent_cct_uuid"):
        from . import ids as ids_mod

        try:
            prec = ids_mod.find_by_name(cfg, str(m["parent"]))
        except CctError:
            prec = None  # a newer-schema parent must not break THIS write
        if prec and prec.get("cct_uuid"):
            m["parent_cct_uuid"] = str(prec["cct_uuid"])
    return m


def load(cfg: Config, name: str, *, include_archived: bool = False) -> dict[str, Any] | None:
    """Mapping dict or None. Tolerates legacy/partial shapes.

    #50-A dual-read: a v2 record claiming this name wins (D6.2), else the legacy file. The
    shape is ALWAYS legacy (``uuid`` = the engine conversation id) plus the additive
    ``cct_uuid`` on a v2 hit; branch views get ``parent`` derived at render.
    """
    from . import dbmappings

    if dbmappings.enabled(cfg):
        return dbmappings.load(cfg, name, include_archived=include_archived)
    return file_load(cfg, name, include_archived=include_archived)


def file_load(cfg: Config, name: str, *, include_archived: bool = False) -> dict[str, Any] | None:
    """Read the old store, including when checking a file-only name during cutover."""
    from . import ids as ids_mod

    if ids_mod.enabled(cfg):
        rec = ids_mod.find_by_name(cfg, name)  # forward-refuses a newer record (operate path)
        if rec is not None:
            m = _hydrate_parent(cfg, ids_mod.to_legacy(rec))
            return m if include_archived or not is_archived(m) else None
    m = read_json(path(cfg, name))
    if not isinstance(m, dict):
        return None
    from . import schema

    schema.check(m, "mapping")  # VER-03 forward-refuse; baseline/missing never refuses
    return m if include_archived or not is_archived(m) else None


def load_for_status(cfg: Config, name: str) -> dict[str, Any] | None:
    """Allow telemetry to identify its local session from the mirror during a DB read failure."""
    from . import dbmappings

    if not dbmappings.enabled(cfg):
        return load(cfg, name)
    try:
        return dbmappings.load(cfg, name)
    except (CctError, OSError, sqlite3.Error):
        return file_load(cfg, name)


def load_listing(cfg: Config, name: str, *, out: TextIO | None = None) -> dict[str, Any] | None:
    """load() for a LIST / scan / diagnostic context: DEGRADE on a forward-refused mapping.

    A mapping written by a newer peer raises VER-03 from load(); a command that merely lists
    or scans emits a one-line skip and returns None (as a corrupt mapping, RSM-17, or a
    corrupt registry, FLT-06). Only an OPERATE-on-one path keeps load() and hard-refuses.
    """
    m = remembered(cfg, name)
    if m is not None:  # a missing or degraded ({}) entry takes the real load, skip line included
        return m
    try:
        return load(cfg, name)
    except CctError:
        print(
            f"cct: skipping '{name}' — written by a newer cct (unreadable until you upgrade)",
            file=out or sys.stderr,  # resolve at call time so a redirected stderr is honored
        )
        return None


def _load_archived_listing(cfg: Config, name: str) -> dict[str, Any]:
    """`load_archived` for a scan: `{}` for a damaged record or one written by a newer cct."""
    try:
        return load_archived(cfg, name) or {}
    except CctError:
        return {}


_ONCE = threading.local()  # .held = [cfg, listing or None] inside `listing_once`, per thread


@contextlib.contextmanager
def listing_once(cfg: Config) -> Iterator[None]:
    """One READ-ONLY roster build: `load_listing` answers from the batch read made inside it.

    `cct top` loads every mapping in one batch for its rows and then, for each LIVE row, the
    state classifier and the inbound check each loaded that row's mapping again (two SQLite
    opens per live agent in DB mode). Inside this context the active `load_all_listing(cfg)`
    result is remembered for THIS thread and THIS cfg object, and `load_listing(cfg, name)`
    returns the record it holds. A name the batch lacks, an empty (degraded) record, another
    cfg and everything after the context take the real load. Never wrap code that writes
    mappings: it would not see its own write through `load_listing`.
    """
    prev = getattr(_ONCE, "held", None)
    _ONCE.held = [cfg, None]
    try:
        yield
    finally:
        _ONCE.held = prev


def remembered(cfg: Config, name: str) -> dict[str, Any] | None:
    """The non-empty record `listing_once` holds for `name` right now, else None. Never loads."""
    held = getattr(_ONCE, "held", None)
    if held is not None and held[0] is cfg and held[1]:
        m: dict[str, Any] | None = held[1].get(name)
        if m:
            return m
    return None


def load_all_listing(cfg: Config, *, archived: bool = False) -> dict[str, dict[str, Any]]:
    """``name -> mapping`` for every active (or archived) mapping: the batch ``load_listing``.

    DB mode is ONE query (not one per name); file mode is the per-name scan it always was.
    A forward-refused or unreadable mapping degrades to ``{}`` (a skip line for the file store),
    as ``scan_mappings`` always kept it.
    """
    out = _load_all_listing(cfg, archived)
    held = getattr(_ONCE, "held", None)
    if held is not None and held[0] is cfg and not archived:
        held[1] = out
    return out


def _load_all_listing(cfg: Config, archived: bool) -> dict[str, dict[str, Any]]:
    from . import dbmappings

    if dbmappings.enabled(cfg):
        try:
            return dbmappings.load_all(cfg, archived=archived)
        except CctError:
            pass  # a refused record somewhere: fall back to the per-name degrade below
    if archived:
        names_ = archived_names(cfg)
        return {n: _load_archived_listing(cfg, n) for n in names_}
    from . import ids as ids_mod

    with ids_mod.one_read(cfg):  # the names index is parsed once for the batch, not once per name
        return {n: load_listing(cfg, n) or {} for n in all_names(cfg)}


def load_both_listing(cfg: Config) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """``(load_all_listing(cfg), load_all_listing(cfg, archived=True))``; DB mode reads ONCE.

    Any refusal from the one read falls back to the two separate calls, which degrade exactly
    as they always did; the file store has no shared read to offer and takes them directly.
    """
    from . import dbmappings

    if dbmappings.enabled(cfg):
        try:
            return dbmappings.load_both(cfg)
        except CctError:
            pass  # each half below retries and degrades on its own, as before
    return load_all_listing(cfg), load_all_listing(cfg, archived=True)


def exists(cfg: Config, name: str) -> bool:
    """True iff a mapping for `name` is present, INCLUDING a newer (forward-refused) one.

    So a newer artifact this cct cannot parse is never silently clobbered.
    """
    try:
        return load(cfg, name) is not None or name in archived_names(cfg)
    except CctError:
        return True  # present but newer -> it exists; do not treat the name as free


def all_names(cfg: Config, *, include_archived: bool = False) -> list[str]:
    """Sorted active names (legacy files + v2 records); raw names for store maintenance.

    A v2-only name (mirror deleted out-of-band) still lists, since dual-read resolves it.
    """
    from . import dbmappings

    if dbmappings.enabled(cfg):
        active = dbmappings.names(cfg)
        return (
            sorted(set(active) | set(dbmappings.names(cfg, archived=True)))
            if include_archived
            else active
        )
    try:
        names = {f[:-5] for f in os.listdir(cfg.map_dir) if f.endswith(".json")}
    except OSError:
        names = set()
    from . import ids as ids_mod

    if ids_mod.enabled(cfg):
        names |= ids_mod.record_names(cfg)
    if not include_archived and os.path.isdir(archive_config(cfg).map_dir):
        hidden = {
            str(rec.get("name")) for _, rec in ids_mod.iter_raw_records(cfg) if is_archived(rec)
        }
        names = {n for n in names if n not in hidden and not is_archived(read_json(path(cfg, n)))}
    return sorted(names)


def uuid_owner(cfg: Config, uuid: str, *, exclude: str | None = None) -> str | None:
    """Name of the mapping already holding this uuid, or None (SPN-15 guard).

    ONE TOLERANT PASS over the store (review B5). This used to call `load()` per name, and
    `load` FORWARD-REFUSES (VER-03) a record written by a newer cct -- so one such record
    anywhere raised out of every `upsert` that carried a uuid, and nothing could spawn or
    resume on that box. A uniqueness check reads raw records and never refuses: a newer
    record still OWNS its uuid. It also ran ~3 file reads per name inside the mapping lock
    (~600 at 200 sessions); the v2 store is now read once and the legacy mirrors once, with
    no index lookups, in deterministic (sorted) order so the answer never depends on the
    filesystem.
    """
    if not uuid:
        return None
    from . import dbmappings

    if dbmappings.enabled(cfg):
        return dbmappings.uuid_owner(cfg, uuid, exclude)
    from . import ids as ids_mod

    if ids_mod.enabled(cfg):
        for _cct_uuid, rec in ids_mod.iter_raw_records(cfg):
            n = str(rec.get("name") or "")
            if n and n != exclude and str(rec.get("engine_uuid") or "") == uuid:
                return n
    for n in archived_names(cfg):
        archived = load_archived(cfg, n)
        if archived and archived.get("uuid") == uuid:
            return f"{n} (archived; use cct unarchive {n})"
    for n in sorted(all_names(cfg)):
        if n == exclude:
            continue
        m = read_json(path(cfg, n))  # raw: a newer schema is a record too, never a refusal
        if isinstance(m, dict) and m.get("uuid") == uuid:
            return n
    return None


def refuse_shared_uuid(cfg: Config, name: str, uuid: str) -> None:
    """Refuse `uuid` when another mapping already owns it (SPN-15): the ONE owner check.

    Every file-mode writer of a mapping uuid (`upsert`, `set_fields`, so the codex/opencode id
    capture and the roll repoint too) calls this, as the DB primary checks every write verb.
    """
    owner = uuid_owner(cfg, uuid, exclude=name)
    if owner:
        raise failed(
            f"cct: uuid {uuid} is already mapped to '{owner}' — two names must "
            f"never share one conversation. Use `cct {owner}` or pick another uuid."
        )


# Keys compose_spawn builds itself; every OTHER key of the previous record is a rider
# (`history`, `codex_id_drift`, ...) and survives the spawn, as in DB mode (X6).
# A drop list: a field that names a server, pane or process must be added here.
_SPAWN_OWNED = frozenset(
    (
        *FIELD_ORDER,
        "is_branch",
        "parent",
        "topic",
        "parent_cct_uuid",
        "forked_from",
        "fork_rows",
        "mcp",
        "pty",
        "engine_cmd",
        "spawned_by",
        "former_name",
        "cct_uuid",
        "schema",
        "role",  # a new conversation over the name starts without the old role (test_rol_34)
        "tmux_socket",  # the server that proves the session: the spawn says which one (#1619)
    )
)


def _crash(cfg: Config, phase: str) -> None:
    """Test-only deterministic SIGKILL after a journal phase (CCT_TEST_JOURNAL_KILL_AFTER).

    Gated by CCT_TEST_MODE; lets the crash arms assert the WAL-recoverable state at each
    window (append|record|mirror + the rename-unlink window).
    """
    if cfg.test_hook("CCT_TEST_JOURNAL_KILL_AFTER") == phase:
        import os
        import signal

        os.kill(os.getpid(), signal.SIGKILL)


def _journal_write(
    cfg: Config,
    rec_v2: dict[str, Any],
    cct_uuid: str,
    op: str,
    *,
    journal_seq: int | None = None,
    **extra: Any,
) -> None:
    """WAL hook (FED-E): journal the post-image event THEN write the record.

    With CCT_JOURNAL on, append the event (the record as it will be written, minus
    journal_seq) immediately before ids.write_record, then write the record stamped with
    that seq. Recovery can reuse the sequence of a matching committed post-image.
    Refused ops never reach here (H1.3). LOCK ORDER, load-bearing: the journal
    lock is a LEAF taken inside the caller's ``locked(mf)``, and nothing holding it takes a
    mapping lock; a caller that reverses that re-creates the inversion and passes every
    gate. Only the RECORD is touched here; the caller writes the mirror with cct_uuid last.
    """
    from . import ids as ids_mod
    from . import journal

    if journal.enabled(cfg):
        seq = journal_seq
        if seq is None:
            seq = journal.append_event(cfg, op, cct_uuid, rec_v2, **extra)
        _crash(cfg, "append")  # WAL arm: journal has the event, record NOT yet written
        ids_mod.write_record(cfg, rec_v2, journal_seq=seq)
        _crash(cfg, "record")  # WAL arm: journal+record present, mirror NOT yet written
    else:
        ids_mod.write_record(cfg, rec_v2)


def _branch_fields(
    prev: dict[str, Any],
    *,
    is_branch: bool | None,
    parent: str,
    topic: str,
    parent_cct_uuid: str,
    forked_from: str,
    fork_rows: int,
) -> dict[str, Any]:
    """The branch half of a mapping: written on a fork, CARRIED on every later write.

    `parent` stays the NAME (frozen legacy shape, CMP-03); `parent_cct_uuid` (#50-B D4) is the
    additive rename-proof parent id. FULL-HISTORY FORK adds `forked_from` + `fork_rows`: which
    conversation's FILE this one was copied from and how many rows came across. Every one of them
    is CARRIED, NEVER MINTED (C2), so a --fork-session branch and a non-branch session both stay
    byte-identical to the pre-full-history shape.

    `forked_from` is deliberately NOT the `history` key: that one is the ROLL lineage
    (`rolled_history`), and one field holding two different relationships is the drift this record
    has avoided so far.
    """
    if is_branch is not None:
        out: dict[str, Any] = {"is_branch": bool(is_branch), "parent": parent, "topic": topic}
        if parent_cct_uuid:
            out["parent_cct_uuid"] = parent_cct_uuid
        if forked_from:
            out["forked_from"], out["fork_rows"] = forked_from, int(fork_rows)
        return out
    if not prev.get("is_branch"):
        return {}
    out = {
        "is_branch": prev["is_branch"],
        "parent": prev.get("parent", ""),
        "topic": prev.get("topic", ""),
    }
    if prev.get("parent_cct_uuid"):
        out["parent_cct_uuid"] = prev["parent_cct_uuid"]
    if prev.get("forked_from"):
        out["forked_from"], out["fork_rows"] = prev["forked_from"], prev.get("fork_rows", 0)
    return out


def compose_spawn(
    name: str,
    prev: dict[str, Any],
    *,
    cwd: str,
    uuid: str = "",
    engine: str = "",
    resume_status: str = "none",
    model: str = "",
    effort: str = "",
    project: str = "",
    fleet: str = "",
    account: str | None = None,
    tags: Iterable[str] | None = None,
    started_at: float | None = None,
    is_branch: bool | None = None,
    parent: str = "",
    topic: str = "",
    parent_cct_uuid: str = "",
    forked_from: str = "",
    fork_rows: int = 0,
    mcp: bool | None = None,
    pty: bool | None = None,
    engine_cmd: str = "",
    spawned_by: str = "",
) -> dict[str, Any]:
    """Apply the spawn fields and F6 stickiness to the current mapping."""

    def keep(new: str, key: str) -> str:
        return new or (prev.get(key) or "")

    m = {
        "tmux_name": name,
        "cwd": cwd,
        "uuid": uuid or (prev.get("uuid") or ""),
        "engine": keep(engine, "engine"),
        "model": keep(model, "model"),
        "resume_status": resume_status,
        "project": keep(project, "project"),
        "fleet": keep(fleet, "fleet"),
        "account": account if account is not None else keep("", "account"),
        "started_at": int(started_at if started_at is not None else time.time()),
        "tags": list(tags) if tags is not None else (prev.get("tags") or []),
        # STICKY like model (keep()): a resume that passes no --effort inherits the one the
        # session was spawned with, which is what makes RSM-01 replay possible at all.
        "effort": keep(effort, "effort"),
    }
    m.update(
        _branch_fields(
            prev,
            is_branch=is_branch,
            parent=parent,
            topic=topic,
            parent_cct_uuid=parent_cct_uuid,
            forked_from=forked_from,
            fork_rows=fork_rows,
        )
    )
    if prev.get("former_name"):
        # RNI-02: rename intent is IDENTITY; a restart/resume/switch must not erase it or
        # the impostor guard and the stale-title heal go blind. Carried, never minted (C2).
        m["former_name"] = prev["former_name"]
    if mcp if mcp is not None else prev.get("mcp"):
        # #101 Unit B: the --mcp opt-in rides the mapping (a rider past FIELD_ORDER, so the
        # v2 record carries it verbatim) and replays on every resume path.
        m["mcp"] = True
    if pty is not None or "pty" in prev:
        # Absence is legacy/default inheritance; False must survive every merge-write.
        m["pty"] = pty if pty is not None else bool(prev["pty"])
    if engine_cmd or prev.get("engine_cmd"):
        # M23 REVIVE: the launch command this agent was started with (a rider like mcp), so a
        # revive started by a SEND replays it instead of whatever the sender's env resolves.
        m["engine_cmd"] = engine_cmd or prev["engine_cmd"]
    if prev.get("role"):
        m["role"] = prev["role"]  # `cct role`; a fresh launch drops it again (roles.forget)
    if prev.get("uuid_aside"):
        m["uuid_aside"] = prev["uuid_aside"]  # opencode ids that were not this agent's: history
    if prev.get("spawned_by") or spawned_by:
        # SPAWNER: the cct_uuid of the agent that spawned this one (rename-proof). CARRIED on every
        # resume (which passes none); a fresh conversation under the name passes its own spawner.
        m["spawned_by"] = spawned_by or prev["spawned_by"]
    m.update({k: v for k, v in prev.items() if k not in _SPAWN_OWNED})
    return m


def upsert(
    cfg: Config,
    name: str,
    *,
    cwd: str,
    uuid: str = "",
    engine: str = "",
    resume_status: str = "none",
    model: str = "",
    effort: str = "",
    project: str = "",
    fleet: str = "",
    account: str | None = None,
    tags: Iterable[str] | None = None,
    started_at: float | None = None,
    is_branch: bool | None = None,
    parent: str = "",
    topic: str = "",
    parent_cct_uuid: str = "",
    forked_from: str = "",
    fork_rows: int = 0,
    journal_op: str = "spawn",
    mcp: bool | None = None,
    pty: bool | None = None,
    allow_archived: bool = False,
    engine_cmd: str = "",
    spawned_by: str = "",
) -> dict[str, Any]:
    """Merge-write the mapping (F6). Returns the written dict.

    Refuses a uuid already owned by another mapping (SPN-15). ACC-14: ``account`` None means
    "not specified" (keep the recorded value) and "" is an authoritative clear, which a
    switch back to the default MUST write through or the @acct pill stays stale. ``mcp`` has
    the same three states: None keeps what is recorded, True writes the opt-in, False clears
    it (the key is present only when set, so every pre-#101 mapping is byte-stable). ``pty``
    differs: False records an opt-out; None preserves either recorded boolean or absence.
    """
    from . import ids as ids_mod

    fields: dict[str, Any] = {
        "cwd": cwd,
        "uuid": uuid,
        "engine": engine,
        "resume_status": resume_status,
        "model": model,
        "effort": effort,
        "project": project,
        "fleet": fleet,
        "account": account,
        "tags": tags,
        "started_at": started_at,
        "is_branch": is_branch,
        "parent": parent,
        "topic": topic,
        "parent_cct_uuid": parent_cct_uuid,
        "forked_from": forked_from,
        "fork_rows": fork_rows,
        "mcp": mcp,
        "pty": pty,
        "engine_cmd": engine_cmd,
        "spawned_by": spawned_by,
    }
    from . import backupflag, dbmappings, headless
    from .tmuxctl import spawn_socket

    headless.refuse_moved_name(cfg, name)
    backupflag.remember_leaving(cfg, name, fields)
    if dbmappings.enabled(cfg):
        if not dbmappings.spawned_by_ok(cfg):
            fields["spawned_by"] = ""  # an older primary would refuse the unknown field
        fields["tags"] = list(tags) if tags is not None else None
        fields["started_at"] = int(started_at if started_at is not None else time.time())
        cur = load(cfg, name) or {}
        sock = spawn_socket(cfg, name, cur)
        # the server that proves the agent is stored WITH its spawn, or neither is: a spawn that
        # stops halfway must not leave the old server as the proof
        server = sock if sock != str(cur.get("tmux_socket") or "") else None
        m = dbmappings.upsert(
            cfg, name, fields, journal_op, allow_archived=allow_archived, server=server
        )
        if sock != str(m.get("tmux_socket") or ""):  # our replica was behind the primary's row
            m = dbmappings.set_fields(cfg, name, {"tmux_socket": sock}, journal_op)
        return m

    mf = path(cfg, name)
    with locked(mf):
        refuse_archived(cfg, name, force_new=allow_archived, new_identity=True)
        prev, rec = _read_for_write(cfg, name, mf)
        raw_parent = str(prev.get("parent") or "")  # mirror's last-known display name
        if rec is not None:
            prev = ids_mod.to_legacy(rec)  # F6 stickiness sources v2 truth (D6.2)

        refuse_shared_uuid(cfg, name, uuid)

        m = compose_spawn(name, prev, **fields)
        sock = spawn_socket(cfg, name, prev)
        if sock:  # the server that can prove this session (tmuxctl); absent = the default one
            m["tmux_socket"] = sock
        from . import schema

        if ids_mod.enabled(cfg):
            # v2 record first (lazy upgrade mints here — the ONE mint path),
            # then the legacy file becomes the maintained mirror (+ pointer).
            m = enrich_parent_id(cfg, m)  # legacy branch: parent name -> id (ruling)
            cid = str((rec or {}).get("cct_uuid") or "") or ids_mod.keep_id(cfg, prev)
            renamed_at = int((rec or {}).get("renamed_at") or 0)
            rec_v2 = ids_mod.from_legacy(name, m, cid, renamed_at=renamed_at)
            _journal_write(cfg, rec_v2, cid, journal_op)  # WAL: journal-then-write_record
            m["cct_uuid"] = cid  # additive pointer stays the LAST key (mirror contract)
            m = _hydrate_parent(cfg, m, raw_parent)  # mirror shows the parent's CURRENT name
        write_json_atomic(mf, schema.stamp(m, "mapping"))  # VER-02: no-op at baseline
        _crash(cfg, "mirror")  # WAL arm: journal+record+mirror all written -> consistent
        return m


def refused_alone(cfg: Config, e: CctError) -> bool:
    """Is `e`, raised by a field write, about that ONE agent (damaged, renamed, refused)?

    A caller that works through a list names that agent and goes on. False for a DB primary that
    does not answer: that is every agent's problem, so the caller lets it stop the run.
    """
    from . import dbmappings

    return not dbmappings.enabled(cfg) or isinstance(
        e, (NoMappingError, dbmappings.MappingRefusedError)
    )


def _refuse_ghost(cfg: Config, name: str, prev: dict[str, Any], *, ids_on: bool) -> None:
    """Refuse a field write to a name no identity holds (X7). Call under ``locked(mf)``.

    The name can be stale: read before a rename, a move or an archive finished. Two cases have no
    record under `name`: no mirror either, or a mirror a crashed rename left behind, whose record
    already lives under another name. An unreadable mirror never gets here (`_read_for_write`).
    """
    now = ""
    if os.path.exists(path(cfg, name)):
        cid = str(prev.get("cct_uuid") or "") if ids_on else ""
        if not cid:
            return
        from . import ids as ids_mod

        now = str((ids_mod.load_record(cfg, cid) or {}).get("name") or "")
        if now in ("", name):
            return
    raise NoMappingError(
        f"cct: no saved agent '{name}'"
        + (f" (it is '{now}' now)" if now else " (renamed or removed?)")
        + "; nothing was written",
        EXIT_FAILED,
    )


def _guard_uuid_write(cfg: Config, name: str, prev: dict[str, Any], kv: dict[str, Any]) -> None:
    """A field write that CHANGES the uuid runs the same owner check a spawn does."""
    new = str(kv.get("uuid") or "")
    if new and new != str(prev.get("uuid") or ""):
        refuse_shared_uuid(cfg, name, new)


def _read_for_write(
    cfg: Config, name: str, mf: str
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """(mirror, record) for a writer that holds the mapping lock; both may be empty / None.

    A state file that is there but cannot be read is never written over. Unreadable record, or
    unreadable mirror with no record behind it: refuse, nothing else knows this agent. An
    unreadable mirror WITH a record is only a stale copy: moved aside, and the caller's write
    makes a new one from the record. A mirror or record from a newer cct refuses too.
    """
    from . import ids as ids_mod
    from . import schema

    why = ""
    raw: Any = None
    try:
        raw = read_existing(mf, {})
    except (OSError, ValueError) as e:
        why = str(e)
    if not why and not isinstance(raw, dict):
        why = "not an object"
    mirror: dict[str, Any] = {} if why else raw
    schema.check(mirror, "mapping")
    rec = None
    if ids_mod.enabled(cfg):
        ids_mod.refuse_unreadable(cfg, name, mirror)
        rec = ids_mod.find_by_name(cfg, name)  # forward-refuses a newer record
    if why and rec is None:
        raise CctError(
            f"cct: the mapping of '{name}', {mf}, cannot be read ({why}) and no identity record"
            f" stands behind it; nothing was written. Restore the file, or move it aside to start"
            f" '{name}' as a new agent",
            EXIT_BLOCKED,
        )
    if why:
        print(f"cct: unreadable mapping of '{name}' moved to {move_aside(mf)}", file=sys.stderr)
    return mirror, rec


def set_fields(
    cfg: Config,
    name: str,
    *,
    journal_op: str = "repoint",
    create: bool = False,
    merge: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    **kv: Any,
) -> dict[str, Any]:
    """Merge specific fields into an existing mapping (monitor/rename use this).

    A name with no mapping is refused (NoMappingError) and nothing is written. `create=True`
    makes a new identity instead; only `cct register --headless`, which passes a whole record,
    means that. DB mode has no create path: the primary refuses an unknown name either way.

    #50-A: the merge base is the v2 record where one exists (D6.2), rewritten first, with
    the legacy file maintained as the mirror; a legacy-only mapping lazily gains its record
    here, keeping its exact on-disk shape in the mirror.

    `merge(prev)` computes fields FROM THE RECORD AS IT IS UNDER THE LOCK (RMW): a caller
    that reads the record, edits a list and passes the result as `kv` has a read-modify-write
    hole between its read and this lock -- `cct tag +a` and `cct tag +b` concurrent on one
    session lost one of them. The callable runs inside the lock on the hydrated record, and
    whatever it returns is merged after `kv`. A `merge` that declines (returns nothing, with no
    `kv`) writes and journals nothing.
    """
    from . import backupflag, dbmappings

    if kv.keys() & {"fleet", "cwd"}:
        backupflag.remember_leaving(cfg, name, kv)

    if dbmappings.enabled(cfg):
        if merge is not None:
            raise usage("cct mappings: field callbacks require a primary-side intent")
        return dbmappings.set_fields(cfg, name, kv, journal_op)

    mf = path(cfg, name)
    from . import ids as ids_mod
    from . import schema

    with locked(mf):
        refuse_archived(cfg, name)
        prev, rec = _read_for_write(cfg, name, mf)
        raw_parent = str(prev.get("parent") or "")  # mirror's last-known display name
        if rec is not None:
            prev = ids_mod.to_legacy(rec)
        elif not create:
            _refuse_ghost(cfg, name, prev, ids_on=ids_mod.enabled(cfg))
        if merge is not None:
            kv = {**kv, **merge(prev)}
            if not kv:
                return _hydrate_parent(cfg, prev, raw_parent)
        _guard_uuid_write(cfg, name, prev, kv)
        if ids_mod.enabled(cfg):
            pointer = {"cct_uuid": prev.get("cct_uuid")}
            prev.update(kv)
            if "tmux_name" in prev:
                # identity is the record's name: a field write cannot rename, and cct never
                # authors a self-drifted mirror
                prev["tmux_name"] = name
            prev = enrich_parent_id(cfg, prev)  # legacy branch: name -> id (ruling)
            cid = str((rec or {}).get("cct_uuid") or "") or ids_mod.keep_id(cfg, pointer)
            renamed_at = int((rec or {}).get("renamed_at") or 0)
            body = {k: v for k, v in prev.items() if k != "cct_uuid"}
            rec_v2 = ids_mod.from_legacy(name, body, cid, renamed_at=renamed_at)
            _journal_write(cfg, rec_v2, cid, journal_op)  # WAL: journal-then-write_record
            prev.pop("cct_uuid", None)
            prev["cct_uuid"] = cid  # pointer stays the LAST key (mirror contract)
            prev = _hydrate_parent(cfg, prev, raw_parent)  # mirror shows the CURRENT name
        else:
            prev.update(kv)
        write_json_atomic(mf, schema.stamp(prev, "mapping"))  # VER-02: no-op at baseline
        return prev


def create_paneless(cfg: Config, name: str, *, journal_op: str, **kv: Any) -> dict[str, Any]:
    """Create the pane-less identity `name` (`cct register --headless`), whole or not at all.

    A CREATE, never a field write: `set_fields` is for a name that exists (X7), and the DB
    primary refuses it for one that does not (X35). A retired identity of the same kind is set
    aside in the same step (kept under `<name>-archived-<time>`), so the name is never free in
    between (X36): one intent on the DB primary; with files the new identity is written FIRST, so
    a crash leaves both under the name and `finish_paneless` completes it. The caller holds the
    human gate.
    """
    from . import dbmappings

    if dbmappings.enabled(cfg):
        return dbmappings.register(cfg, name, kv, journal_op)
    from . import headless, schema
    from . import ids as ids_mod

    mf = path(cfg, name)
    with locked(mf):
        # an unfinished archive move or an unreadable file still holds the name
        if load(cfg, name, include_archived=True) is not None or os.path.lexists(mf):
            raise CctError(
                f"cct register --headless: '{name}' already has a saved mapping (maybe an "
                f"unfinished `cct archive`, or a damaged file) — nothing was changed",
                EXIT_BLOCKED,
            )
        held = name in archived_names(cfg)
        if held and not headless.is_headless(_readable_retired(cfg, name)):
            raise CctError(_archived_msg(cfg, name), EXIT_BLOCKED)
        m: dict[str, Any] = {"tmux_name": name, **kv}
        if ids_mod.enabled(cfg):
            cid = ids_mod.mint()
            _journal_write(cfg, ids_mod.from_legacy(name, m, cid), cid, journal_op)
            m["cct_uuid"] = cid  # pointer stays the LAST key (mirror contract)
        write_json_atomic(mf, schema.stamp(m, "mapping"))
        _crash(cfg, "mirror")
        if held:
            _set_archived_aside(cfg, name)
        return m


def finish_paneless(cfg: Config, name: str) -> bool:
    """Set aside the retired record a killed `create_paneless` left under an active `name`.

    Files only: the DB primary commits both halves in one step.
    """
    from . import dbmappings, headless

    if dbmappings.enabled(cfg):
        return False
    with locked(path(cfg, name)):
        if name not in archived_names(cfg) or not headless.is_headless(load_archived(cfg, name)):
            return False
        _set_archived_aside(cfg, name)
        return True


def rename_mapping(cfg: Config, old: str, new: str) -> dict[str, Any] | None:
    """Move the mapping identity OLD -> NEW on the store layer (rename.py's one call).

    v2: a one-field ``name`` write (+ ``renamed_at``) under the global names lock, plus the
    mirror move. Legacy / kill-switch: the same move, now LOCKED (closing the window that
    could leave two mappings holding one uuid, SPN-15). Returns the written legacy-shaped
    dict, or None when no mapping existed.
    """
    if old == new:
        return load(cfg, old)
    from . import dbmappings

    if dbmappings.enabled(cfg):
        return dbmappings.rename(cfg, old, new)
    return _file_rename_mapping(cfg, old, new)


def _file_rename_mapping(cfg: Config, old: str, new: str) -> dict[str, Any] | None:
    import time as time_mod

    from . import ids as ids_mod
    from . import schema

    old_mf, new_mf = path(cfg, old), path(cfg, new)
    with ids_mod.names_lock(cfg), locked(old_mf), locked(new_mf):
        # RE-CHECKED UNDER THE LOCKS (RMW), before anything is journaled or written:
        # rename_session's `exists(new)` refusal ran before any lock, so two renames to one
        # name, or a rename racing a spawn, could both pass it and the second write clobbered
        # the first -- two records, one name. A target that exists NOW is refused here, where
        # the answer is final, and the store is left exactly as it was.
        refuse_archived(cfg, old)
        mirror, rec = _read_for_write(cfg, old, old_mf)
        m: dict[str, Any] | None = mirror or None
        # A target that is THIS conversation already (a stale mirror carrying the same
        # cct_uuid: the journal's renamed-back arm) is not a collision; any other identity is.
        src_cid = str((m or {}).get("cct_uuid") or "")
        existing = read_json(new_mf)
        taken = os.path.lexists(new_mf) and not (  # an unreadable target is taken, not free
            isinstance(existing, dict)
            and src_cid
            and str(existing.get("cct_uuid") or "") == src_cid
        )
        ids_mod.refuse_unreadable(cfg, new, existing)
        if not taken and ids_mod.enabled(cfg):
            rec_new = ids_mod.find_by_name(cfg, new)
            taken = rec_new is not None and str(rec_new.get("cct_uuid") or "") != src_cid
        taken = taken or new in archived_names(cfg)
        if taken:
            raise failed(
                f"cct rename: a mapping for '{new}' appeared while renaming — refusing "
                f"(another rename or spawn claimed the name first)"
            )
        if m is not None:
            # RNI-02 rename INTENT: MON-08 reads it to tell a stale title from a real in-TUI
            # rename (the 2026-08-19 history-loss incident). Set before the pointer dance so
            # cct_uuid stays the LAST key.
            m["former_name"] = old
            if "cct_uuid" in m:
                m["cct_uuid"] = m.pop("cct_uuid")
        if ids_mod.enabled(cfg):
            if rec is None and m is not None:
                m = enrich_parent_id(cfg, m)  # legacy branch: name -> id (ruling)
                rec = ids_mod.from_legacy(old, m, ids_mod.keep_id(cfg, m))  # lazy upgrade on write
            if rec is not None:
                rec = dict(rec)
                rec["name"] = new
                rec["renamed_at"] = int(time_mod.time())
                rec["former_name"] = old  # RNI-02 intent, on the record too
                # WAL leaf-lock inside the 3-lock stack (names_lock->old_mf->new_mf): the
                # journal-flock is taken last + nothing holding it takes a mapping lock.
                _journal_write(
                    cfg, rec, str(rec.get("cct_uuid") or ""), "rename", old_name=old, new_name=new
                )
                if m is None:
                    m = ids_mod.to_legacy(rec)  # v2-only: heal the missing mirror now
                else:
                    m["tmux_name"] = new  # set BEFORE the pointer so cct_uuid stays last
                    m.pop("cct_uuid", None)
                    m["cct_uuid"] = str(rec.get("cct_uuid") or "")
        if m is not None:
            m["tmux_name"] = new
            if ids_mod.enabled(cfg):
                m = _hydrate_parent(cfg, m)  # v2-only heal keeps the derived name
            write_json_atomic(new_mf, schema.stamp(m, "mapping"))
            _crash(cfg, "unlink")  # rename-unlink window: new_mf written, old_mf NOT yet gone
            import contextlib

            with contextlib.suppress(OSError):
                os.unlink(old_mf)
        return m


def archive_config(cfg: Config) -> Config:
    """An isolated mapping namespace under the map directory; no transcript paths change."""
    from dataclasses import replace

    return replace(cfg, map_dir=os.path.join(cfg.map_dir, "archive"))


def archived_names(cfg: Config) -> list[str]:
    """All reserved archive names, including partially completed moves."""
    from . import dbmappings

    if dbmappings.enabled(cfg):
        return dbmappings.names(cfg, archived=True)
    from . import ids as ids_mod

    ac = archive_config(cfg)
    if not os.path.isdir(ac.map_dir):
        return []
    names = set(all_names(ac, include_archived=True)) | ids_mod.record_names(ac)
    names |= {str(r.get("name")) for _, r in ids_mod.iter_raw_records(cfg) if is_archived(r)}
    for n in all_names(cfg, include_archived=True):
        if is_archived(read_json(path(cfg, n))):
            names.add(n)
    return sorted(names)


def load_archived(cfg: Config, name: str) -> dict[str, Any] | None:
    """Read the archived mapping, including its audit metadata."""
    from . import dbmappings

    if dbmappings.enabled(cfg):
        return dbmappings.load(cfg, name, archived=True)
    from dataclasses import replace

    ac = archive_config(cfg)
    ac = replace(ac, env={**ac.env, "CCT_IDV2": "on"})
    saved = load(ac, name, include_archived=True)
    if saved is not None:
        return saved
    m = load(cfg, name, include_archived=True)
    return m if is_archived(m) else None


def is_archived(m: dict[str, Any] | None) -> bool:
    """Recognize the archived-state rider shared by both identity shapes."""
    audit = m.get("archive") if isinstance(m, dict) else None
    return isinstance(audit, dict) and audit.get("state") == "archived"


def _archived_msg(cfg: Config, name: str) -> str:
    """The archived-name refusal; names the host an archive-with-moved_to says it went to.

    A MOVED tombstone does not offer `cct unarchive`: the live copy on the other host claims the
    name, so unarchive is refused here, and the hint pointed at a dead end. The way back is a move
    FROM that host, which supersedes the tombstone (`refuse_archived(ident=...)`).
    """
    audit = (load_archived(cfg, name) or {}).get("archive")
    host = str(audit.get("moved_to") or "") if isinstance(audit, dict) else ""
    if host:
        return (
            f"cct: '{name}' was moved to {host} (archived here) — reach it with "
            f"`cct {host}:{name}`; to bring it back here run `cct move {name} <this host>` "
            f"on {host} (or `cct {name} --force-new-identity` for a second identity under the "
            f"same name, which can then never be archived again)"
        )
    return (
        f"cct: '{name}' is archived — use `cct unarchive {name}` to restore it "
        f"(or `cct {name} --force-new-identity` for a second identity under the same name, "
        f"which can then never be archived again)"
    )


def comes_back(cfg: Config, name: str, ident: str) -> bool:
    """Is the archive under `name` the MOVED-away tombstone of conversation `ident`?

    `ident` is the engine uuid a move hands the target spawn (`--id`). Matching the
    conversation, not the host name, is what makes this safe: the host the tombstone names is
    this machine's alias for the mover, which the mover cannot know.
    """
    ident = ident.strip().lower()
    saved = load_archived(cfg, name) or {}
    audit = saved.get("archive")
    return bool(
        ident
        and isinstance(audit, dict)
        and audit.get("moved_to")
        and str(saved.get("uuid") or "").strip().lower() == ident
    )


def _set_tombstone_aside(cfg: Config, name: str) -> None:
    """Keep the superseded tombstone under `<name>-moved-<UTC time>`; never delete it.

    DB mode reserves `(host, name)` AND `(host, engine_uuid)` for an archived record, so the
    returning conversation cannot be a second record: the tombstone itself is restored (same
    cct_uuid) and the archive audit moves into its `archive_history`, kept, not deleted.
    """
    from dataclasses import replace

    from . import dbmappings

    if dbmappings.enabled(cfg):
        archive_mapping(cfg, name, restore=True, check=lambda _m: None)
        return
    ac = replace(archive_config(cfg), env={**archive_config(cfg).env, "CCT_IDV2": "on"})
    aside = f"{name}-moved-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    rename_mapping(ac, name, aside)


def archived_aside_name(cfg: Config, name: str) -> str:
    """The free `<name>-archived-<UTC time>` an archived identity is set aside under."""
    base = f"{name}-archived-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    aside, n = base, 1
    while load(cfg, aside, include_archived=True) is not None:  # two within one second
        n += 1
        aside = f"{base}-{n}"
    return aside


def _set_archived_aside(cfg: Config, name: str) -> str:
    """Keep the archived identity under `<name>-archived-<UTC time>`; never delete it (D1/W12).

    `--force-new-identity` makes a NEW identity for the name. Leaving the old one archived under
    the same name is the dead end `cct archive` refuses forever (qa-bench-m19-d1, m20-d1): two
    identities, one name. Setting the old one aside keeps its transcript and history and frees the
    name, so the new identity can be archived later like any other.

    Its opencode store goes with it, FIRST: a move that fails leaves the name taken, so the new
    identity can never open the old one's chats.
    """
    from dataclasses import replace

    from . import dbmappings, opencodeid

    aside = archived_aside_name(cfg, name)
    moved = opencodeid.move_store(cfg, name, aside)
    try:
        if dbmappings.enabled(cfg):
            dbmappings.set_aside(cfg, name, aside)
        else:
            ac = replace(archive_config(cfg), env={**archive_config(cfg).env, "CCT_IDV2": "on"})
            rename_mapping(ac, name, aside)
    except BaseException:
        if moved:  # the identity kept its name, so its store does too
            opencodeid.move_store(cfg, aside, name)
        raise
    return aside


def _readable_retired(cfg: Config, name: str) -> dict[str, Any]:
    """The archived record holding `name`; an unreadable one refuses the name for EVERYONE.

    FAILS CLOSED (r4 finding 1): the state that would silently disarm the pane-less
    reservation is exactly when nobody may slip through, the human's re-register included.
    """
    retired = load_archived(cfg, name)
    if retired is None:  # archive-held but unreadable: nobody takes the name
        raise CctError(
            f"cct: '{name}' holds an unreadable retired record — the human must repair "
            f"or remove the archive entry before the name is reused",
            EXIT_BLOCKED,
        )
    return retired


def _refuse_retired_headless(cfg: Config, name: str) -> None:
    """The CALLS retired-name reservation, inside the ``--force-new-identity`` branch.

    A kind=call record's name is where a whole fleet's replies land, so while it is retired
    no spawn may take it. The human-gated re-register does not come through here: it takes the
    name back in one step (`create_paneless`).
    """
    from . import headless

    if headless.is_headless(_readable_retired(cfg, name)):
        raise CctError(
            f"cct: '{name}' is the retired name of a registered pane-less identity "
            f"(kind {headless.KIND}) — a fleet's replies land under it, so only the "
            f"human may take it back (cct register --headless); nothing may spawn on it",
            EXIT_BLOCKED,
        )


def refuse_archived(
    cfg: Config,
    name: str,
    *,
    force_new: bool = False,
    ident: str = "",
    check: bool = False,
    new_identity: bool = False,
) -> None:
    """An archived name may only be reused through an explicit fresh spawn.

    `ident` (the `--id` conversation of a spawn) lifts exactly one refusal: the name holds the
    tombstone of a MOVE of that same conversation, i.e. it is coming back to where it started.
    The incoming move supersedes the tombstone, which is kept aside, not deleted. `check` asks
    the question only (a move's preflight): the same answer, nothing renamed.

    `--new` alone does NOT reuse an archived name: it would leave two identities under one name
    and `cct archive` refuses to retire such a name ever after (qa-bench-m19-d1, m20-d1). Only the
    explicit `new_identity` (`--force-new-identity`) does, and it first sets the archived
    identity aside (`<name>-archived-<time>`, kept) so the name never holds two (D1).

    A RETIRED kind=call identity is the exception (CALLS r3 finding 1): its name is where a
    whole fleet's replies land, so in the archive -> re-register window — the documented way
    to change its fleet — NO spawn may take it (`--force-new-identity` included). Only the
    human-gated re-register does, in one step (`create_paneless`). The reservation FAILS
    CLOSED (r4 finding 1): an archive-held record that cannot be read or parsed refuses the
    name for EVERYONE — the state that would silently disarm the reservation is exactly when an
    agent must not slip through — and it
    answers the `--would-accept` preflight with the same refusal (r4 nit: a probe must never
    say "fresh" for a reserved name).
    """
    from . import dbmappings, headless

    headless.refuse_moved_name(cfg, name)
    if force_new and new_identity and _holds_archived(cfg, name, ident):
        _refuse_retired_headless(cfg, name)
        if not check:  # a preflight asks the question only: nothing is set aside
            _set_archived_aside(cfg, name)
        return

    if force_new and not new_identity and _holds_archived(cfg, name, ident):
        raise CctError(_archived_msg(cfg, name), EXIT_BLOCKED)  # `--new` alone does not lift it

    if not force_new and load(cfg, name) is None and comes_back(cfg, name, ident):
        if not check:
            _set_tombstone_aside(cfg, name)
        return
    if dbmappings.enabled(cfg):
        if force_new or load(cfg, name) is not None or load_archived(cfg, name) is None:
            return
        raise CctError(_archived_msg(cfg, name), EXIT_BLOCKED)
    if not os.path.isdir(archive_config(cfg).map_dir):
        return
    if is_archived(load(cfg, name, include_archived=True)):
        raise CctError(
            f"cct: '{name}' is archived with an unfinished move — finish `cct archive {name}` "
            f"or restore with `cct unarchive {name}` before reusing the name",
            EXIT_BLOCKED,
        )
    if force_new or load(cfg, name) is not None:
        return
    if name in archived_names(cfg) or is_archived(load(cfg, name, include_archived=True)):
        raise CctError(_archived_msg(cfg, name), EXIT_BLOCKED)


def _holds_archived(cfg: Config, name: str, ident: str) -> bool:
    """True when `name` has no active identity, an archived one, and is no move coming back."""
    from . import dbmappings

    if load(cfg, name) is not None or comes_back(cfg, name, ident):
        return False
    if dbmappings.enabled(cfg):
        return load_archived(cfg, name) is not None
    if not os.path.isdir(archive_config(cfg).map_dir):
        return False
    return name in archived_names(cfg) or is_archived(load(cfg, name, include_archived=True))


def _archive_name(name: str) -> None:
    """Accept one literal store filename component, never a path or a new spawn name."""
    if not name or name in (".", "..") or os.path.basename(name) != name or "\0" in name:
        raise usage(f"cct archive: {name!r} must be a stored name, not a path")


def archive_source(cfg: Config, name: str, *, restore: bool = False) -> dict[str, Any] | None:
    """Read and validate an archive move; the writer repeats this under its locks."""
    from . import ids as ids_mod

    _archive_name(name)
    ac = archive_config(cfg)
    active = load(cfg, name, include_archived=True)
    saved = load_archived(cfg, name)
    if active and saved and session_ident(active, name) != session_ident(saved, name):
        raise CctError(
            f"cct archive: '{name}' has both active and archived identities; refusing", EXIT_BLOCKED
        )
    from . import dbmappings

    if dbmappings.enabled(cfg):
        return saved if restore or active is None else active
    for store in (cfg, ac):
        records = [r for _, r in ids_mod.iter_raw_records(store) if r.get("name") == name]
        if len(records) > 1:
            raise CctError(
                f"cct archive: '{name}' has duplicate identity records; reconcile first",
                EXIT_BLOCKED,
            )
        mf = path(store, name)
        if os.path.exists(mf) and not isinstance(read_json(mf), dict):
            raise CctError(
                f"cct archive: unreadable mapping {mf!r}; refusing to overwrite it", EXIT_BLOCKED
            )
    return saved if restore or active is None else active


def archive_mapping(
    cfg: Config,
    name: str,
    *,
    restore: bool = False,
    why: str = "",
    moved_to: str = "",
    check: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    """Move BOTH store artifacts under the name locks, refusing while the name is being spawned.

    The spawn lock is taken NON-blocking (W9): an archive that slipped in between a spawn's
    mapping write and its `new-session` left a live engine under an archived name.
    """
    from . import spawnlock

    _archive_name(name)
    with spawnlock.spawn_lock(cfg, name, wait=0, verb="archive"):
        return _archive_mapping_locked(
            cfg, name, restore=restore, why=why, moved_to=moved_to, check=check
        )


def _archive_mapping_locked(
    cfg: Config,
    name: str,
    *,
    restore: bool = False,
    why: str = "",
    moved_to: str = "",
    check: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    """Move BOTH store artifacts under the name locks; never unlink or touch transcripts.

    The archived rider is written before either move, so interrupted retirement cannot
    auto-revive. Repeating archive/unarchive finishes a split move. A second archived
    conversation of the same name refuses rather than overwriting the first.
    """
    import getpass
    import socket

    from . import ids as ids_mod

    _archive_name(name)
    from . import dbmappings

    if dbmappings.enabled(cfg):
        m = archive_source(cfg, name, restore=restore)
        if m is None:
            raise failed(f"cct archive: no saved mapping '{name}'")
        check(m)
        return dbmappings.archive(cfg, name, m, restore=restore, why=why, moved_to=moved_to)
    ac = archive_config(cfg)
    src, dst = (ac, cfg) if restore else (cfg, ac)
    mf, af = path(cfg, name), path(ac, name)
    with ids_mod.names_lock(cfg), locked(mf), locked(af):
        m = archive_source(cfg, name, restore=restore)
        if m is None:
            raise failed(f"cct archive: no saved mapping '{name}'")
        check(m)
        ids_mod.refuse_unreadable(src, name, read_json(path(src, name)))
        audit = {
            "state": "active" if restore else "archived",
            "by": cfg.env.get("CCT_SEND_ORIGIN") or getpass.getuser(),
            "host": socket.gethostname(),
            "at": int(time.time()),
            "why": why or ("explicit unarchive" if restore else "explicit archive"),
            **({"moved_to": moved_to} if moved_to and not restore else {}),
        }
        # Keep every prior audit entry, including an interrupted operation's intent.
        history = list(m.get("archive_history") or [])
        if m.get("archive"):
            history.append(m["archive"])
        m.update(archive=audit, archive_history=history)
        rec = ids_mod.find_by_name(src, name) or ids_mod.find_by_name(dst, name)
        # Even with IDV2=off an already existing v2 artifact MUST move with its mirror.
        if rec is not None:
            rec = {**rec, "archive": audit, "archive_history": history}
            staged = {**rec, "archive": {**audit, "state": "archived"}}
            _journal_write(src, staged, str(rec["cct_uuid"]), "archive")
            m["cct_uuid"] = rec["cct_uuid"]
        staged_m = {**m, "archive": {**audit, "state": "archived"}}
        if "cct_uuid" in staged_m:
            staged_m["cct_uuid"] = staged_m.pop("cct_uuid")
        write_json_atomic(path(src, name), staged_m)
        if rec is not None:
            rp = ids_mod.record_path(src, str(rec["cct_uuid"]))
            target = ids_mod.record_path(dst, str(rec["cct_uuid"]))
            privdirs.makedirs(os.path.dirname(target))
            os.rename(rp, target)
        privdirs.makedirs(dst.map_dir)
        os.rename(path(src, name), path(dst, name))
        # Refresh caches only after the moves. Lookup always verifies cache hits.
        ids_mod.rebuild_index(src)
        ids_mod.rebuild_index(dst)
        if restore:
            if rec is not None:
                _journal_write(cfg, rec, str(rec["cct_uuid"]), "unarchive")
            if "cct_uuid" in m:
                m["cct_uuid"] = m.pop("cct_uuid")
            write_json_atomic(mf, m)
        return m
