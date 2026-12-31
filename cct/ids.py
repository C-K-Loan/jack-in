"""Identity v2 store (#50-A / plan D1): uuid-primary records under <MAP_DIR>/ids/.

The canonical record is ids/<cct_uuid>.json, artifact class "identity", schema 2 (schema.check
forward-refuse / schema.stamp). ``cct_uuid`` is minted at the record's first write and NEVER
changes; ``name`` and ``engine_uuid`` are plain fields, and engine_uuid is RE-POINTABLE (fork,
engine swap, fresh restart). Empty engine_uuid is a first-class state (codex/agy/opencode),
distinct from broken. Code never relies on cct_uuid == engine_uuid.

Legacy ``<name>.json`` mappings stay a MAINTAINED MIRROR for the whole #50 window; mapping.py
owns the dual-read/dual-write and the mirror bytes, this module never writes a mirror.
names.idx.json (inside ids/, so legacy ``*.json`` globs never see it) is a CACHE ONLY: every
hit is re-verified against its record, a miss falls back to a directory scan. Kill-switch
CCT_IDV2=off forces the legacy-only path everywhere (the mirror IS the store).
"""

from __future__ import annotations

import os
import uuid as uuid_mod
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from . import schema
from .errors import EXIT_BLOCKED, CctError, failed
from .jsonio import locked, read_existing, read_json, write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .config import Config

__all__ = [
    "V2_FIELD_ORDER",
    "enabled",
    "find_by_name",
    "from_legacy",
    "ids_dir",
    "iter_raw_records",
    "keep_id",
    "load_record",
    "migrate",
    "mint",
    "names_lock",
    "one_read",
    "rebuild_index",
    "record_names",
    "record_path",
    "record_problem",
    "refuse_unreadable",
    "to_legacy",
    "unreadable_records",
    "winner",
    "write_record",
]

# Canonical v2 field order (plan D1); unknown legacy fields ("riders") follow verbatim.
V2_FIELD_ORDER = (
    "schema",
    "cct_uuid",
    "name",
    "engine",
    "engine_uuid",
    "cwd",
    "model",
    "account",
    "fleet",
    "project",
    "tags",
    "resume_status",
    "started_at",
    "renamed_at",
)

# legacy mapping key -> v2 record key (all other legacy keys ride along as-is)
_LEGACY_TO_V2 = {"tmux_name": "name", "uuid": "engine_uuid"}
_IDX_BASENAME = "names.idx.json"
_NAMES_LOCK_BASENAME = "names"  # jsonio.locked() appends ".lock"


def enabled(cfg: Config) -> bool:
    """Kill-switch gate: CCT_IDV2=off -> legacy-only paths; anything else (unset too) is ON."""
    return (cfg.env.get("CCT_IDV2") or "").strip().lower() != "off"


def ids_dir(cfg: Config) -> str:
    """The v2 record directory — a SUBDIR of map_dir so legacy globs stay clean."""
    return os.path.join(cfg.map_dir, "ids")


def record_path(cfg: Config, cct_uuid: str) -> str:
    """Absolute path of the canonical record for one cct_uuid."""
    return os.path.join(ids_dir(cfg), cct_uuid + ".json")


def _idx_path(cfg: Config) -> str:
    return os.path.join(ids_dir(cfg), _IDX_BASENAME)


@contextmanager
def names_lock(cfg: Config) -> Iterator[None]:
    """Global name-claim lock for CROSS-NAME operations (rename old->new).

    Same-name writers serialize on locked(<name>.json) in mapping.py; this lock keeps two
    renames' two-name critical sections from interleaving (a lock-order deadlock seed).
    """
    with locked(os.path.join(ids_dir(cfg), _NAMES_LOCK_BASENAME)):
        yield


def mint() -> str:
    """Mint a fresh cct_uuid: the ONE mint path (architect ruling 2026-07-27).

    claude's pre-minted --session-id is NOT reused (a claude agent carries two ids from birth);
    migrate() is the single sanctioned exception and passes its derived id in explicitly.
    """
    return str(uuid_mod.uuid4())


def parent_name_of(cfg: Config, parent_cct_uuid: str) -> str:
    """DISPLAY-ONLY lookup: the parent record's CURRENT name, or "".

    Identity by id, display by name (ruling 2026-07-27): the record carries only
    parent_cct_uuid, so a parent rename can never dangle the link. Raw read: a missing or
    newer-schema parent degrades to "", never a refusal.
    """
    if not parent_cct_uuid:
        return ""
    rec = read_json(record_path(cfg, parent_cct_uuid))
    return str(rec.get("name") or "") if isinstance(rec, dict) else ""


def load_record(cfg: Config, cct_uuid: str) -> dict[str, Any] | None:
    """One record by id, or None. Forward-refuses a newer-than-known schema."""
    rec = read_json(record_path(cfg, cct_uuid))
    if not isinstance(rec, dict):
        return None
    schema.check(rec, "identity")
    return rec


def iter_raw_records(cfg: Config) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield (cct_uuid, raw record) for every parseable record, with NO schema gate.

    Scan contexts must SEE a newer-schema record (to count or report it) without the
    forward-refuse that operate paths raise. The index file is skipped by name; corrupt
    files are skipped here (RSM-17 class), reported by `unreadable_records` and never written
    over (`refuse_unreadable`).
    """
    try:
        entries = sorted(os.listdir(ids_dir(cfg)))
    except OSError:
        return
    for fn in entries:
        if not fn.endswith(".json") or fn == _IDX_BASENAME:
            continue
        rec = read_json(os.path.join(ids_dir(cfg), fn))
        if isinstance(rec, dict):
            yield fn[:-5], rec


def damaged(cfg: Config) -> list[str]:
    """The cct_uuids of record files that hold no record (`iter_raw_records` skips them)."""
    try:
        stems = {f[:-5] for f in os.listdir(ids_dir(cfg)) if f.endswith(".json")}
    except OSError:
        return []
    stems.discard(_IDX_BASENAME[:-5])
    return sorted(stems - {cid for cid, _rec in iter_raw_records(cfg)})


def record_problem(path: str) -> str:
    """Why the record file at `path` cannot be used; '' when it can, or when there is none."""
    try:
        rec = read_existing(path, {})
    except (OSError, ValueError) as e:
        return str(e)
    return "" if isinstance(rec, dict) else "not an object"


def unreadable_records(cfg: Config) -> list[tuple[str, str]]:
    """(cct_uuid, why) for every record file that is there but cannot be read. Read-only."""
    try:
        entries = sorted(os.listdir(ids_dir(cfg)))
    except OSError:
        return []
    ids = [fn[:-5] for fn in entries if fn.endswith(".json") and fn != _IDX_BASENAME]
    return [(cid, why) for cid in ids if (why := record_problem(record_path(cfg, cid)))]


def refuse_unreadable(cfg: Config, name: str, mirror: Any) -> None:
    """Refuse a write to `name` when its record file is there but cannot be read.

    The lookup by name skips such a file, so the write would take the agent for a new one and
    mint a SECOND identity for it. The mirror's pointer and the names index still say which file
    is this agent's.
    """
    idx = read_json(_idx_path(cfg))
    for src, key in ((mirror, "cct_uuid"), (idx, name)):
        cid = src.get(key) if isinstance(src, dict) else None
        if not isinstance(cid, str) or not cid:
            continue
        if why := record_problem(record_path(cfg, cid)):
            raise CctError(
                f"cct: the identity record of '{name}', {record_path(cfg, cid)}, cannot be read"
                f" ({why}); nothing was written and no new identity was made. `cct journal"
                f" reconcile --apply` moves it aside and restores it",
                EXIT_BLOCKED,
            )


def keep_id(cfg: Config, mirror: dict[str, Any]) -> str:
    """The cct_uuid for a name that has no record: its mirror's pointer, else a fresh one.

    A pointer whose record file is GONE is still this agent's identity (it never changes). One
    whose record exists belongs to another name by now (a rename ghost), so it is not reused.
    """
    cid = str(mirror.get("cct_uuid") or "")
    return cid if cid and not os.path.exists(record_path(cfg, cid)) else mint()


def winner(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Pick the surviving record among duplicates of one name (plan D6.1).

    Newest ``renamed_at`` wins; ties fall to newest ``started_at``, then the
    lexically greatest cct_uuid so the answer is deterministic on any store.
    """

    def key(r: dict[str, Any]) -> tuple[float, float, str]:
        def num(v: Any) -> float:
            try:
                return float(v or 0)
            except (TypeError, ValueError):
                return 0.0

        return (num(r.get("renamed_at")), num(r.get("started_at")), str(r.get("cct_uuid") or ""))

    return max(records, key=key)


class _Lookup:
    """`find_by_name` state for one store: the index and the record scan, each read at most once."""

    _UNREAD: Any = object()

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._idx: Any = self._UNREAD
        self._by_name: dict[str, list[dict[str, Any]]] | None = None

    def _hits(self, name: str) -> list[dict[str, Any]]:
        if self._by_name is None:
            self._by_name = {}
            for cid, rec in iter_raw_records(self.cfg):
                nm = rec.get("name")
                if isinstance(nm, str):
                    hit = {**rec, "cct_uuid": str(rec.get("cct_uuid") or cid)}
                    self._by_name.setdefault(nm, []).append(hit)
        return self._by_name.get(name, [])

    def find(self, name: str) -> dict[str, Any] | None:
        cfg = self.cfg
        if self._idx is self._UNREAD:
            self._idx = read_json(_idx_path(cfg))
        idx = self._idx
        if isinstance(idx, dict):
            cid = idx.get(name)
            if isinstance(cid, str) and cid:
                rec = read_json(record_path(cfg, cid))
                if isinstance(rec, dict) and rec.get("name") == name:
                    schema.check(rec, "identity")
                    return {**rec, "cct_uuid": str(rec.get("cct_uuid") or cid)}
        hits = self._hits(name)
        if not hits:
            return None
        rec = winner(hits)
        schema.check(rec, "identity")
        return rec


_BATCH: ContextVar[_Lookup | None] = ContextVar("cct_ids_batch", default=None)


@contextmanager
def one_read(cfg: Config) -> Iterator[None]:
    """Inside this block `find_by_name(cfg, ...)` reads the index and scans the records ONCE.

    For a READ-ONLY batch over many names (a listing): per name the lookup parsed the whole
    names index again (and, for a name the index does not carry, read every record again), so a
    listing of N names cost N index parses or N*N record reads. The answers are the ones the
    single lookups give on an unchanged store; never wrap a write, which must see its own result.
    """
    token = _BATCH.set(_Lookup(cfg))
    try:
        yield
    finally:
        _BATCH.reset(token)


def find_by_name(cfg: Config, name: str) -> dict[str, Any] | None:
    """The record whose ``name`` field is `name`, or None: lookup, never synthesis.

    Fast path: the names index, RE-VERIFIED against the record it points at (a stale or
    poisoned entry falls through). Slow path: a directory scan, duplicates resolved by
    winner(). A READ NEVER MUTATES: the index is maintained by write_record()/rebuild_index()
    only, so a stale index costs one scan per lookup, never a wrong answer. A winning record
    newer than this binary raises; listing callers degrade via mapping.load_listing.
    """
    batch = _BATCH.get()
    if batch is None or ids_dir(batch.cfg) != ids_dir(cfg):  # another store (the archive): no reuse
        batch = _Lookup(cfg)
    return batch.find(name)


def record_names(cfg: Config) -> set[str]:
    """Every name claimed by a v2 record (duplicates collapse)."""
    return {str(rec.get("name")) for _cid, rec in iter_raw_records(cfg) if rec.get("name")}


def rebuild_index(cfg: Config) -> dict[str, str]:
    """Recompute name -> cct_uuid from the records and persist it (CACHE ONLY, best-effort)."""
    by_name: dict[str, list[dict[str, Any]]] = {}
    for cid, rec in iter_raw_records(cfg):
        nm = rec.get("name")
        if nm:
            by_name.setdefault(str(nm), []).append({**rec, "cct_uuid": rec.get("cct_uuid") or cid})
    idx = {nm: str(winner(rs)["cct_uuid"]) for nm, rs in sorted(by_name.items())}
    ip = _idx_path(cfg)
    with locked(ip):
        write_json_atomic(ip, idx)
    return idx


def write_record(
    cfg: Config, rec: dict[str, Any], *, journal_seq: int | None = None
) -> dict[str, Any]:
    """Persist one canonical record (locked per-record, atomic) + refresh the index.

    Enforces the canonical field order, stamps schema 2, keeps the index entry for rec.name
    pointing here. FED-E: ``journal_seq`` (the WAL event journaled just before this write)
    rides as the LAST key when present, from the kwarg or from ``rec`` (replay), so replay is
    byte-identical; it is the H4 truncation/tamper discriminator.
    """
    cid = str(rec.get("cct_uuid") or "")
    if not cid:
        raise failed("cct: identity record must carry a cct_uuid (internal error)")
    ordered: dict[str, Any] = {"schema": schema.KNOWN["identity"]}
    for k in V2_FIELD_ORDER[1:]:
        ordered[k] = rec.get(k, _V2_DEFAULTS.get(k, ""))
    # riders follow the canon; journal_seq is added LAST so its position is deterministic
    ordered.update({k: v for k, v in rec.items() if k not in V2_FIELD_ORDER and k != "journal_seq"})
    js = journal_seq if journal_seq is not None else rec.get("journal_seq")
    if js is not None:
        ordered["journal_seq"] = js
    rp = record_path(cfg, cid)
    with locked(rp):
        if why := record_problem(rp):  # the last line: no caller writes over what it cannot read
            raise CctError(f"cct: identity record {rp} cannot be read ({why})", EXIT_BLOCKED)
        write_json_atomic(rp, schema.stamp(ordered, "identity"))
    # index maintenance under its OWN lock: writers of different records share this file,
    # and a colliding .tmp is a crash (SPN-11 class)
    ip = _idx_path(cfg)
    with locked(ip):
        idx = read_json(ip)
        idx = dict(idx) if isinstance(idx, dict) else {}
        nm = str(ordered.get("name") or "")
        stale = [k for k, v in idx.items() if v == cid and k != nm]
        if nm:
            idx[nm] = cid
        for k in stale:
            del idx[k]
        write_json_atomic(ip, idx)
    return ordered


_V2_DEFAULTS: dict[str, Any] = {"tags": [], "started_at": 0, "renamed_at": 0}


def from_legacy(
    name: str, m: dict[str, Any], cct_uuid: str, *, renamed_at: int = 0
) -> dict[str, Any]:
    """Compose a v2 record from a legacy-shaped mapping dict.

    tmux_name -> name, uuid -> engine_uuid; every other legacy key rides along verbatim
    (loss-free lazy upgrade). The mapping's own ``cct_uuid`` pointer and ``schema`` stamp are
    not riders: the record owns both.
    """
    rec: dict[str, Any] = {
        "schema": schema.KNOWN["identity"],
        "cct_uuid": cct_uuid,
        "name": name,
        "engine": m.get("engine") or "",
        "engine_uuid": m.get("uuid") or "",
        "cwd": m.get("cwd") or "",
        "model": m.get("model") or "",
        "account": m.get("account") or "",
        "fleet": m.get("fleet") or "",
        "project": m.get("project") or "",
        "tags": list(m.get("tags") or []),
        "resume_status": m.get("resume_status") or "none",
        "started_at": m.get("started_at") or 0,
        "renamed_at": renamed_at,
    }
    for k, v in m.items():
        # `parent` (a NAME) never rides onto the record: identity by id (parent_cct_uuid),
        # display by name, derived at render (ruling 2026-07-27)
        if k not in _LEGACY_TO_V2 and k not in rec and k not in ("cct_uuid", "schema", "parent"):
            rec[k] = v
    return rec


def to_legacy(rec: dict[str, Any]) -> dict[str, Any]:
    """Project a v2 record into the legacy mapping shape callers expect.

    Legacy FIELD_ORDER prefix, riders next, additive ``cct_uuid`` pointer LAST: the exact
    mirror shape, so a dual-read hit and a mirror read are interchangeable. No ``schema`` key.
    """
    from .mapping import FIELD_ORDER

    m: dict[str, Any] = {}
    for k in FIELD_ORDER:
        v2k = _LEGACY_TO_V2.get(k, k)
        m[k] = rec.get(v2k, _V2_DEFAULTS.get(v2k, ""))
    m.update({k: v for k, v in rec.items() if k not in V2_FIELD_ORDER and k != "cct_uuid"})
    m["cct_uuid"] = str(rec.get("cct_uuid") or "")
    return m


def migrate(  # noqa: PLR0915 — a file migration with one cutover guard
    cfg: Config,
    live_names: set[str],
    *,
    apply: bool = False,
    out: Any = None,
) -> int:
    """Sweep legacy mappings into v2 records: idempotent, DRY-RUN by default.

    Additive-only: legacy files are NEVER deleted or moved; --apply creates the missing record and
    merge-adds the ``cct_uuid`` pointer to the mirror (locked, atomic). An EXISTING engine uuid is
    reused as cct_uuid where present (re-runs are byte-identical), minted only where empty or
    already taken. Each mapping is migrated under its own lock, and the pointer is written FIRST: a
    kill at any later point leaves a mirror that names its id, so the next run finishes the same
    identity instead of minting a second one. A mapping that is not live and has no findable
    transcript carries ``broken: true`` (plan D6.5), a migration marker; rendering stays
    structural.
    """
    from . import dbmappings

    if dbmappings.enabled(cfg) and apply:
        raise failed("cct migrate-ids: reconcile file identities before enabling DB mappings")

    import sys

    from . import mapping as mapping_mod
    from . import transcripts

    out = out or sys.stdout
    taken = record_names(cfg)
    have_ids = {cid for cid, _rec in iter_raw_records(cfg)}
    created = skipped = flagged = unread = 0

    def migrate_one(name: str) -> None:
        nonlocal created, skipped, flagged, unread
        mf = mapping_mod.path(cfg, name)
        raw = read_json(mf)
        rec_now = find_by_name(cfg, name) if apply and name not in taken else None
        if name in taken or rec_now is not None:  # a live session's write may have come first
            skipped += 1
            if apply and rec_now is None:
                _heal_pointer(cfg, name, mf, raw)
            return
        if why := _unmigratable(cfg, name, raw):
            unread += 1
            print(f"  skip {name}: {why}", file=out)
            return
        eng_uuid = str(raw.get("uuid") or "").strip()
        cid, tag = _migration_id(raw, eng_uuid, have_ids)
        broken = name not in live_names and not (
            eng_uuid and transcripts.find_transcript(cfg, eng_uuid)
        )
        created += 1
        flagged += int(broken)
        label = f"ids/{cid}.json" if (tag != "minted" or apply) else "ids/<new-uuid>.json"
        print(
            f"  {'create' if apply else 'would create'} {label} ({tag})"
            + (" broken" if broken else ""),
            file=out,
        )
        have_ids.add(cid)
        if not apply:
            return
        if raw.get("cct_uuid") != cid:
            raw.pop("cct_uuid", None)  # the pointer stays the LAST key (mirror contract)
            raw["cct_uuid"] = cid
            write_json_atomic(mf, raw)
        rec = from_legacy(name, raw, cid)
        if broken:
            rec["broken"] = True
        from . import journal

        if journal.enabled(cfg):  # WAL: each migrated record is a `genesis` event
            _seq = journal.append_event(cfg, "genesis", cid, rec)
            write_record(cfg, rec, journal_seq=_seq)
        else:
            write_record(cfg, rec)

    for name in mapping_mod.all_names(cfg):
        if apply:
            with locked(mapping_mod.path(cfg, name)):
                migrate_one(name)
        else:
            migrate_one(name)
    healed = reconcile_fleet(cfg, apply=apply, out=out)
    mode = "applied" if apply else "dry-run (use --apply to commit)"
    print(
        f"cct migrate-ids: {created} record(s) {'created' if apply else 'to create'}, "
        f"{skipped} already migrated, {unread} NOT migrated (see the skip lines), "
        f"{flagged} flagged broken, "
        f"{healed} fleet field(s) {'healed' if apply else 'to heal'} — {mode}",
        file=out,
    )
    return 0


def _unmigratable(cfg: Config, name: str, raw: Any) -> str:
    """Why this legacy mapping cannot be migrated now ('' when it can)."""
    if not isinstance(raw, dict):
        return "unreadable/corrupt mapping"
    if schema.schema_of(raw) > schema.KNOWN["mapping"]:
        return "mapping newer than this cct"
    try:
        for cid in (raw.get("cct_uuid"), str(raw.get("uuid") or "").strip()):
            refuse_unreadable(cfg, name, {"cct_uuid": cid})
    except CctError as e:
        return str(e)
    return ""


def _migration_id(raw: dict[str, Any], eng_uuid: str, have_ids: set[str]) -> tuple[str, str]:
    """(cct_uuid, how it was chosen) for one legacy mapping; `have_ids` = ids already in use."""
    pointer = str(raw.get("cct_uuid") or "")
    for cid, tag in ((pointer, "kept"), (eng_uuid, "derived")):
        if cid and cid not in have_ids:
            return cid, "derived" if cid == eng_uuid else tag
    return mint(), "minted"


def _heal_pointer(cfg: Config, name: str, mf: str, raw: Any) -> None:
    """Add the pointer a killed migration never wrote to a mirror that has a record."""
    if (
        not isinstance(raw, dict)
        or raw.get("cct_uuid")
        or schema.schema_of(raw) > schema.KNOWN["mapping"]
    ):
        return
    rec = find_by_name(cfg, name) or {}
    write_json_atomic(mf, {**raw, "cct_uuid": str(rec.get("cct_uuid") or "")})


def reconcile_fleet(cfg: Config, *, apply: bool = False, out: Any = None) -> int:
    """FLEET-FIELD heal: copy the registry's fleet into an EMPTY record fleet (D-ruling A).

    Agents that registered before register-writes-record have a fleet in the roster and none
    in the record, so targeting finds an empty set. Only ever FILLS an empty field, so re-runs
    are no-ops and the authoritative side is never clobbered. A migrate step, not read-only.
    """
    import sys as _sys

    from . import mapping as mapping_mod
    from . import membership, registry

    out = out or _sys.stdout
    healed = 0
    # AMBIGUITY REFUSAL: contradicting roster rows (two repos, two fleets, same second) are
    # never guessed at, since healing would make the guess permanent (RES-08 house law)
    ambiguous = registry.ambiguous_fleets(cfg)
    for name, claims in sorted(ambiguous.items()):
        print(
            f"  skip {name}: AMBIGUOUS roster — {' vs '.join(claims)} claimed in the same "
            f"instant; refusing to guess (resolve with `cct register --fleet <name>`)",
            file=out,
        )
    for name, fleet in sorted(registry.fleet_by_agent(cfg).items()):
        if not fleet or name in ambiguous:
            continue
        m = mapping_mod.load_listing(cfg, name)
        if m is None or (m.get("fleet") or ""):
            continue  # no mapping, or the record already decides — never clobber
        if apply:  # any agent can write a roster row, so the heal is a move like every other
            try:
                membership.check_agent(cfg, "cct migrate-ids", name, "", fleet)
            except CctError as e:
                print(f"  skip {name}: {e}", file=out)
                continue
            try:
                mapping_mod.set_fields(cfg, name, fleet=fleet)
            except CctError as e:  # damaged, or renamed since the read above
                if not mapping_mod.refused_alone(cfg, e):
                    raise
                print(f"  NOT healed {name}: {e}", file=out)
                continue
        healed += 1
        print(
            f"  {'heal' if apply else 'would heal'} {name}: record fleet <- '{fleet}' (registry)",
            file=out,
        )
    return healed
