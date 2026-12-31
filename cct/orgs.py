"""Organization-to-fleet registry: the file ``~/.cct/orgs.json``, or the central DB (#122).

TWO MODES, ONE SWITCH (`CCT_DB`, DESIGN-DB.md §7). OFF (unset): the file IS the store and every
function below behaves byte-for-byte as before the DB existed — `add_fleet` auto-creates an org,
writes the file under its lock, logs the bus row. ON: the file is a MIRROR the DB exports; a
write becomes an OP shipped to the primary through the write queue (cct/dbq.py), a read opens
the local replica (never the network), and R6 applies: a fleet can only join an org that exists,
unless the caller says `--create-org` — the auto-create is how 'Acmeorg' and 'AcmeOrg' both
came to exist.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from typing import TYPE_CHECKING, Any, TypeVar

from . import bus, db, dbq, legacy, names
from .errors import CctError, failed, usage
from .jsonio import locked, read_json, write_json_atomic

_T = TypeVar("_T")

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config
    from .resolve import World

__all__ = [
    "add_fleet",
    "folder_gap",
    "folder_of",
    "folders",
    "org_dir",
    "org_folder_for",
    "path",
    "pill_org",
    "project_dir",
    "project_of_cwd",
    "refresh_org_pills",
    "registry_doc",
    "validate_membership",
    "write_ops",
]


def path(cfg: Config) -> str:
    """Return the org registry path under the configured CCT state directory."""
    return os.path.join(cfg.cct_dir, "orgs.json")


def _org_name(raw: str) -> str:
    """Validate display names with the shared slug/name rules while retaining capitalization."""
    names.validate_name(names.slug(raw), what="org name")
    return raw.strip()


def _read_registry(p: str) -> dict[str, Any]:
    missing = object()
    data = read_json(p, missing)
    if data is missing:
        if os.path.exists(p):
            raise failed(f"cct org: refusing unreadable or malformed {p}")
        return {"v": 1, "orgs": []}
    if not isinstance(data, dict) or data.get("v") != 1 or not isinstance(data.get("orgs"), list):
        raise failed(f"cct org: refusing malformed {p}")
    return data


def _membership(data: dict[str, Any], org: str, fleet: str, p: str) -> tuple[dict[str, Any], bool]:
    """Return the target entry and whether this fleet is a new membership."""
    orgs = data["orgs"]
    target = next(
        (
            r
            for r in orgs
            if isinstance(r, dict)
            and isinstance(r.get("org"), str)
            and r["org"].casefold() == org.casefold()
        ),
        None,
    )
    if target is None:
        target = {"org": org, "mission": "", "fleets": []}
        orgs.append(target)
    if not isinstance(target.get("fleets"), list):
        raise failed(f"cct org: refusing malformed fleets list for {org!r}")
    if fleet in target["fleets"]:
        return target, False
    for row in orgs:
        if not isinstance(row, dict) or not isinstance(row.get("fleets", []), list):
            raise failed(f"cct org: refusing malformed org entry in {p}")
        if row is not target and fleet in row.get("fleets", []):
            raise usage(
                f"cct org add-fleet: fleet {fleet!r} already belongs to org {row.get('org')!r}"
            )
    return target, True


# ── the ON-mode write path ──────────────────────────────────────────────────────────────
def _membership_ops(cfg: Config, org: str, fleet: str, *, create_org: bool) -> list[dict[str, Any]]:
    """The op(s) that put `fleet` in `org`: an `add` first when the caller asked to create it."""
    writer = dbq.writer_label(cfg)
    ops = []
    if create_org:
        ops.append(db.make_op(cfg, "orgs", "add", {"org": org, "mission": ""}, writer=writer))
    ops.append(db.make_op(cfg, "orgs", "add-fleet", {"org": org, "fleet": fleet}, writer=writer))
    return ops


def _refusal(verb: str, results: list[dict[str, Any]]) -> None:
    """Raise the first refusal in `results` as a usage error (rc 1, permanent).

    `found` + `first_outcome: refused` is one too: the answer to a second ask for a refused op.
    """
    for r in results:
        if db.REFUSED in (r.get("outcome"), r.get("first_outcome")):
            raise usage(f"cct {verb}: {r.get('detail') or 'refused by the primary'}")


def write_ops(
    cfg: Config, verb: str, ops: list[dict[str, Any]], *, queue: bool = False, atomic: bool = False
) -> list[dict[str, Any]]:
    """Ship `ops` (through the queue journal); a refusal is rc 1 naming the fix. [] when queued."""
    if queue:
        dbq.write_queued(cfg, ops)
        return []
    results = dbq.write_through(cfg, ops, atomic=atomic)
    _refusal(verb, results)
    return results


def validate_membership(cfg: Config, org: str, fleet: str, *, create_org: bool = False) -> None:
    """Refuse invalid membership before a caller writes its registration records.

    ON: an ADVISORY pre-flight against the local replica (DESIGN-DB §3.3) — the primary decides
    again against its current rows, but an unknown org or a fleet held by another org is refused
    HERE, before `cct register` has written a roster row the refusal would then have to undo.
    """
    org = _known_or_valid(cfg, org)
    fleet = names.validate_name(names.slug(fleet), what="fleet name")
    if db.enabled(cfg, "orgs"):
        _refusal(
            "org add-fleet",
            db.preflight(cfg, _membership_ops(cfg, org, fleet, create_org=create_org)),
        )
        return
    p = path(cfg)
    with locked(p):
        _membership(_read_registry(p), org, fleet, p)


def _parent_ops(cfg: Config, fleet: str, parent: str, kind: str) -> list[dict[str, Any]]:
    args = {"fleet": fleet, "parent": parent, "kind": kind}
    return [db.make_op(cfg, "orgs", "set-fleet-parent", args, writer=dbq.writer_label(cfg))]


def _check_parent(row: dict[str, Any], fleet: str, parent: str, kind: str) -> None:
    """The file-mode twin of the primary's `set-fleet-parent` rules (same org, ONE hop)."""
    if kind not in ("", "bench"):
        raise usage("cct org: --kind is 'bench' (or omit it)")
    if parent == fleet:
        raise usage(f"cct org: fleet {fleet!r} cannot be its own parent")
    if parent not in (row.get("fleets") or []):
        raise usage(f"cct org: parent {parent!r} must be a fleet of the same org ({row['org']!r})")
    links = row.get("fleet_parents") or {}
    if parent in links:
        raise usage(
            f"cct org: parent {parent!r} is itself a sub-fleet; sub-fleets are one hop deep"
        )
    if fleet in links.values():
        raise usage(f"cct org: fleet {fleet!r} already has sub-fleets; it cannot become one")


def _file_set_parent(row: dict[str, Any], fleet: str, parent: str, kind: str) -> bool:
    """Edit one org entry in place; True when something changed."""
    links = dict(row.get("fleet_parents") or {})
    kinds = dict(row.get("fleet_kinds") or {})
    if parent:
        _check_parent(row, fleet, parent, kind)
        links[fleet] = parent
        if kind:
            kinds[fleet] = kind
        else:
            kinds.pop(fleet, None)
    else:
        links.pop(fleet, None)
        kinds.pop(fleet, None)
    changed = links != (row.get("fleet_parents") or {}) or kinds != (row.get("fleet_kinds") or {})
    for key, val in (("fleet_parents", links), ("fleet_kinds", kinds)):
        if val:
            row[key] = val
        else:
            row.pop(key, None)
    return changed


def set_parent(cfg: Config, fleet: str, parent: str = "", kind: str = "") -> bool:
    """Make `fleet` a sub-fleet of `parent` (same org, one hop; kind '' or 'bench'); '' clears.

    ON: one `set-fleet-parent` op (the primary re-checks every rule). OFF: the org entry's
    `fleet_parents` / `fleet_kinds` in orgs.json. Returns whether anything changed.
    """
    fleet = names.validate_name(names.slug(fleet), what="fleet name")
    parent = names.validate_name(names.slug(parent), what="parent fleet") if parent else ""
    if db.enabled(cfg, "orgs"):
        results = write_ops(cfg, "org set-parent", _parent_ops(cfg, fleet, parent, kind))
        return bool(results[-1]["outcome"] == db.APPLIED)
    p = path(cfg)
    with locked(p):
        data = _read_registry(p)
        row = next(
            (r for r in data["orgs"] if isinstance(r, dict) and fleet in (r.get("fleets") or [])),
            None,
        )
        if row is None:
            raise usage(f"cct org set-parent: fleet {fleet!r} is in no org (`cct org add-fleet`)")
        changed = _file_set_parent(row, fleet, parent, kind)
        if changed:
            write_json_atomic(p, data, indent=2)
    return changed


def fleet_links(cfg: Config) -> tuple[dict[str, str], dict[str, str]]:
    """({sub: parent}, {sub: kind}) across every org of the registry (empty when none)."""
    links: dict[str, str] = {}
    kinds: dict[str, str] = {}
    try:
        doc, _facts = registry_doc(cfg)
    except Exception:  # noqa: BLE001 - an unreadable registry means "no sub-fleets known"
        return links, kinds
    for row in doc.get("orgs", []):
        if isinstance(row, dict):
            links.update({str(k): str(v) for k, v in (row.get("fleet_parents") or {}).items()})
            kinds.update({str(k): str(v) for k, v in (row.get("fleet_kinds") or {}).items()})
    return links, kinds


def subfleets(cfg: Config, parent: str) -> list[str]:
    """The sub-fleets of `parent`, sorted."""
    return sorted(s for s, par in fleet_links(cfg)[0].items() if par == parent)


def bench_subfleets(cfg: Config, parent: str) -> list[str]:
    """The sub-fleets of `parent` marked kind=bench, sorted."""
    kinds = fleet_links(cfg)[1]
    return [s for s in subfleets(cfg, parent) if kinds.get(s) == "bench"]


def add_fleet(
    cfg: Config,
    org: str,
    fleet: str,
    *,
    create_org: bool = False,
    parent: str = "",
    kind: str = "",
) -> bool:
    """Add fleet to org; return whether anything changed.

    OFF: creates an empty-mission org as needed and writes the file (the pre-DB behaviour,
    unchanged). ON: one `add-fleet` op to the primary (preceded by `add` when `create_org`);
    an org that does not exist is refused with the text naming `cct org add` (R6).
    """
    org = _known_or_valid(cfg, org)
    fleet = names.validate_name(names.slug(fleet), what="fleet name")
    if db.enabled(cfg, "orgs"):
        results = write_ops(
            cfg, "org add-fleet", _membership_ops(cfg, org, fleet, create_org=create_org)
        )
        changed = bool(results[-1]["outcome"] == db.APPLIED)
    else:
        p = path(cfg)
        with locked(p):
            data = _read_registry(p)
            target, changed = _membership(data, org, fleet, p)
            if not changed and not (parent or kind):
                return False
            if changed:
                target["fleets"].append(fleet)
            # Preserve all existing keys, especially the architect-owned top-level hidden block.
            write_json_atomic(p, data, indent=2)
    if changed:
        bus.log_message(cfg, "cct", fleet, "", "normal", "org", f"added fleet {fleet} to org {org}")
        from . import privacy  # a write, and `privacy` imports this module

        with contextlib.suppress(Exception):  # the next org verb writes the file
            privacy.refresh_mirror(cfg)
    if parent or kind:
        changed = set_parent(cfg, fleet, parent, kind) or changed
    return changed


def add_org_file(cfg: Config, org: str, mission: str = "") -> bool:
    """`cct org add` while the orgs store is OFF: create an empty org in orgs.json.

    Returns False (nothing written) when the org already exists, case-insensitively, like
    `add_fleet`. The ON path stays the primary-side `add` op in `dbcli` (it supports --queue).
    """
    org = _org_name(org)
    p = path(cfg)
    with locked(p):
        data = _read_registry(p)
        if any(
            isinstance(r, dict) and str(r.get("org", "")).casefold() == org.casefold()
            for r in data["orgs"]
        ):
            return False
        data["orgs"].append({"org": org, "mission": mission.strip(), "fleets": []})
        write_json_atomic(p, data, indent=2)  # keeps every other key, e.g. the hidden block
    bus.log_message(cfg, "cct", org, "", "normal", "org", f"added org {org}")
    return True


def registry_doc(cfg: Config) -> tuple[dict[str, Any], dict[str, Any]]:
    """The registry as a v1 document plus read facts (`role`, `seq`, `replica_age_s`).

    OFF: the file (facts say role `file`). ON: this host's replica or primary, network-free.
    """
    if not db.enabled(cfg, "orgs"):
        return _read_registry(path(cfg)), {"role": "file", "seq": None, "replica_age_s": None}
    con = db.open_read(cfg)
    try:
        return db.orgs_doc(con), db.read_facts(cfg, con)
    finally:
        con.close()


def resolve_org(cfg: Config, raw: str) -> str | None:
    """The registered org that `raw` names, or None.

    Accepts the exact display name, its folder (`demo-family`), or its slug, in any case, so
    `Demo&Family`, `demo&family` and `demo-family` all reach the one org. An ambiguous
    spelling (two orgs it could mean) resolves to None rather than guessing, and so does an
    unreadable registry: the caller then falls back to its own strict validation.
    """
    want = (raw or "").strip()
    if not want:
        return None
    try:
        doc, _facts = registry_doc(cfg)
    except Exception:  # noqa: BLE001 - an unreadable registry is "no match", not a crash
        return None
    rows = [r for r in doc.get("orgs", []) if isinstance(r, dict) and isinstance(r.get("org"), str)]
    exact = [r["org"] for r in rows if r["org"].casefold() == want.casefold()]
    if len(exact) == 1:
        return str(exact[0])
    slug = names.slug(want)
    loose = [
        r["org"]
        for r in rows
        if slug and slug in (names.slug(r["org"]), (folder_of(cfg, r["org"]) or "").casefold())
    ]
    return str(loose[0]) if len(loose) == 1 else None


def _known_or_valid(cfg: Config, raw: str) -> str:
    """A registered org's exact name, else the strict `_org_name` check (new orgs only)."""
    return resolve_org(cfg, raw) or _org_name(raw)


# ── the ROOT LOCK resolver: org -> directory, fleet/project -> where work may live ──────
# ~/Agent is chmod a-w and holds ONLY org folders (root lock), so every path decision
# that used to land on the bare root now has to name an org folder or REFUSE. The split below
# is deliberate: a NAME degrades to the pre-lock answer (an unreadable registry must not break
# a bus row), a PATH refuses loudly (a guessed cwd is how the engine got launched into a
# directory it cannot write).
_CacheKey = tuple[tuple[int, int], tuple[int, int]]
_DOC_CACHE: dict[str, tuple[_CacheKey, dict[str, Any]]] = {}


def _stat_key(path: str) -> tuple[int, int]:
    """(mtime_ns, size), or (0, 0) when there is no such file. A missing WAL is a valid key."""
    try:
        st = os.stat(path)
    except OSError:
        return (0, 0)
    return (st.st_mtime_ns, st.st_size)


def _doc_source(cfg: Config) -> str:
    """The LOCAL file whose (mtime, size) the resolver's cache is keyed on.

    Whichever file `registry_doc` actually read: orgs.json while the DB is dark, and in DB mode
    this host's replica or primary, so a `cct db pull` (atomic replace, new mtime) and a write
    on the primary both invalidate the cache that a stale orgs.json never would.
    """
    if not db.enabled(cfg, "orgs"):
        return path(cfg)
    return db.primary_path(cfg) if db.is_primary(cfg) else db.replica_path(cfg)


def _resolver_doc(cfg: Config) -> dict[str, Any]:
    """The org document the PATH decisions are made from, cached on its source's stat.

    THROUGH `registry_doc`, which is the file when the DB is dark and this host's replica or
    primary when it is on. The earlier version of this read orgs.json on purpose and said the
    DB could not carry a folder: true of the schema it was written against, and #153 is the
    change that made it false -- `orgs` has a `folder` column, `cct org set-folder` writes it
    and `db.orgs_doc` carries it. So orgs.json is now an EXPORT, and resolving a path from it
    answers from a mirror that `cct db pull` rewrites and that is only as fresh as the last
    export, while the directory a session is launched in is a decision the primary already
    holds. Measured on this host 2026-11-10: the replica carries all 11 folders and the file
    agrees today, which is what makes this change safe to make now rather than after it bites.

    Cached because `project_of_cwd` is on the bus/send hot path and this is a sqlite open in DB
    mode. Degrades to {} like every other read here: a registry this host cannot read bends a
    NAME back to its pre-lock answer, and the PATH callers below turn it into a refusal that
    names the fix rather than a guess.

    THE KEY INCLUDES THE WAL, and that is not a precaution, it is the measured failure. A
    primary commit lands in `<db>-wal` and reaches the database file only at a checkpoint,
    which cannot run while any reader connection is open -- which is the state a long-lived
    agent process is normally in. Keyed on the database file alone, `cct org set-folder` was
    invisible to such a process: it kept launching into the old folder with nothing wrong in
    the store to point at (reviewer D2, reproduced in cwm_33 before this line changed). Every
    commit appends to the WAL and every checkpoint resets it, so the pair moves whenever the
    document can have. The residue, stated rather than hidden: two commits inside one mtime
    tick that leave the WAL byte-identical in length would still hit. COULD NOT CONSTRUCT, and
    the reviewer corrected my reason for that (E-pass on d3dc691). I had written that it needs
    ns-identical timestamps; Linux inode timestamps come from a COARSE clock, so uniqueness is
    not what saves this. What saves it is that a WAL commit cannot complete inside one
    timestamp tick: 1600 commits across six configurations, a reader held open, explicit
    PASSIVE checkpoints pinning the WAL to two distinct sizes so mtime alone carried the key,
    down to synchronous=OFF -- every commit produced a distinct key. The distinction matters
    because the reason I gave would stop being true if a caller ever batched commits without
    fsync, and the real one would not.
    """
    src = _doc_source(cfg)
    key: _CacheKey | None = None
    try:
        st = os.stat(src)
    except OSError:
        pass  # nothing there to key on; DB mode bootstraps its replica on the read below
    else:
        key = ((st.st_mtime_ns, st.st_size), _stat_key(src + "-wal"))
        hit = _DOC_CACHE.get(src)
        if hit is not None and hit[0] == key:
            return hit[1]
    # THE FRESHNESS FACTS ARE DROPPED ON PURPOSE, and the purpose is worth stating because the
    # docstring above argues from freshness. `registry_doc` reports how old the replica it read
    # is, and a PATH decision cannot act on that: refusing a launch because a replica is twenty
    # minutes behind would be a worse answer than placing the session from a folder mapping that
    # changes a few times a year, and waiting for a pull is not available on the send hot path.
    # So this read is deliberately freshness-BLIND, and the cost of being wrong is bounded --
    # work lands in the org folder that was current at the last pull, which `cct relocate`
    # moves. The `cct org` CLI reads the same document WITH its facts and prints the stale note,
    # which is where an operator is told, rather than here, where nobody would see it.
    try:
        doc, _facts = registry_doc(cfg)
    except Exception:  # noqa: BLE001 - a malformed or unreachable registry must not raise here
        return {}
    if key is not None:
        _DOC_CACHE[src] = (key, doc)
    return doc


def _folder_map(cfg: Config) -> dict[str, str]:
    """Casefolded org name -> its directory under the agent root."""
    out: dict[str, str] = {}
    for row in _resolver_doc(cfg).get("orgs", []):
        if not isinstance(row, dict) or not isinstance(row.get("org"), str):
            continue
        folder = row.get("folder")
        if isinstance(folder, str) and folder.strip():
            out[row["org"].casefold()] = folder.strip()
    return out


def _is_org_dir(cfg: Config, folder: str) -> bool:
    """True when `<agent_root>/<folder>` is a real directory (never a compat symlink)."""
    p = os.path.join(cfg.agent_root, folder)
    return os.path.isdir(p) and not os.path.islink(p)


def folder_of(cfg: Config, org: str) -> str | None:
    """The org's directory name under the agent root, or None when it cannot be resolved.

    EXPLICIT FIRST, because the display name does NOT slug to the directory. Measured over the
    live registry: most orgs slug to their folder and some do not -- 'Alpha-Org' is `alpha`,
    'Beta-Org' is `beta`, 'Demo&Family' is `demo-family` (whose slug even keeps the
    ampersand) -- while 'My-Lab' really is `my-lab`. That is a mapping, not a rule, so no rule
    can stand in for it. slug(org) is accepted ONLY when it is already an org directory, so a
    missing entry can never invent a path.
    """
    want = (org or "").strip()
    if not want:
        return None
    explicit = _folder_map(cfg).get(want.casefold())
    if explicit:
        return explicit
    cand = names.slug(want)
    return cand if cand and _is_org_dir(cfg, cand) else None


def folders(cfg: Config) -> frozenset[str]:
    """Every org directory this host knows: the set `infer_project` discriminates on."""
    out = {f for f in _folder_map(cfg).values() if f}
    for row in _resolver_doc(cfg).get("orgs", []):
        if isinstance(row, dict) and isinstance(row.get("org"), str):
            f = folder_of(cfg, row["org"])
            if f:
                out.add(f)
    return frozenset(out)


_FLEET_MARKER = "cct-agents.json"


def topdir_refusal(cfg: Config, cwd: str) -> str:
    """The refusal text when `cwd` sits in a top-level `<agent_root>/<name>` that is no org.

    "" means allowed: a path outside the agent root, the root itself (its own lock logic
    decides), or a first component that is an org folder (registered, or holding a fleet
    roster file `cct-agents.json`, under its old name too). Symlinks resolve first, so a compat
    link that lands in an org folder is fine. `CCT_ALLOW_TOPDIR=1` lifts the refusal host-wide
    (the test sandbox sets it: its projects sit directly under the root).
    """
    if (cfg.env.get("CCT_ALLOW_TOPDIR") or "") == "1":
        return ""
    rel = os.path.relpath(os.path.realpath(cwd), os.path.realpath(cfg.agent_root))
    first = rel.split(os.sep)[0]
    if first in (".", "..") or rel.startswith(".." + os.sep):
        return ""
    orgs_here = folders(cfg)
    if first in orgs_here or any(
        os.path.isfile(os.path.join(cfg.agent_root, first, m))
        for m in (_FLEET_MARKER, *legacy.names("roster_files"))
    ):
        return ""
    root = cfg.agent_root
    if root == os.path.join(cfg.home, "Agent"):
        root = "~/Agent"
    # the host-wide switch is offered only where no org exists: on an org layout it would be
    # advice to switch the rule off
    switch = "" if orgs_here else " If your projects sit directly in it, set CCT_ALLOW_TOPDIR=1."
    return (
        f"cct: refusing cwd {cwd}: '{first}' is not an org folder, and {root} holds only "
        f"orgs. Use {root}/<org>/<project> (`cct org ls` lists the orgs), or pass "
        f"--allow-topdir if you really mean a top-level directory.{switch}"
    )


def project_of_cwd(cfg: Config, cwd: str) -> str:
    """`names.infer_project` with this host's org folders supplied: the only correct caller."""
    return names.infer_project(cwd, cfg.agent_root, folders(cfg))


def _org_of_fleet(cfg: Config, fleet: str) -> str | None:
    """The org that owns `fleet`, through `registry_doc` so DB mode reads `org_fleets`."""
    want = names.slug(fleet)
    try:
        doc, _facts = registry_doc(cfg)
    except Exception:  # noqa: BLE001 - an unreachable registry is "unknown", not a crash
        return None
    for row in doc.get("orgs", []):
        if not isinstance(row, dict):
            continue
        if want in (row.get("fleets") or []):
            return str(row.get("org") or "") or None
    return None


def pill_org(cfg: Config, fleet: str) -> str:
    """The org NAME shown in the tmux footer (`@org`) for `fleet`; '' when none/unknown."""
    return (org_of_fleet(cfg, fleet) or "") if fleet else ""


def refresh_org_pills(cfg: Config, world: World, fleet: str | None = None) -> int:
    """Re-set `@org` on every LIVE local session of `fleet` (every fleet when None).

    For `cct org add-fleet / move-fleet / remove-fleet`: the fleet's org changed under sessions
    that were already running, and their footer would keep the old one until a respawn. Local
    sessions only: a peer host refreshes its own when the change reaches it. Returns how many.
    """
    from . import mapping

    done = 0
    for name, m in mapping.load_all_listing(cfg).items():
        f = str(m.get("fleet") or "")
        if (fleet is not None and f != fleet) or not world.has_live(name):
            continue
        world.tmux.set_option(name, "@org", pill_org(cfg, f))
        done += 1
    return done


def org_of_fleet(cfg: Config, fleet: str) -> str | None:
    """The org that owns `fleet` (None when unknown or the registry is unreachable)."""
    return _org_of_fleet(cfg, fleet)


def after_pull(cfg: Config, find: Callable[[], _T]) -> tuple[_T, str]:
    """(`find()`, note) for a spawn about to refuse on an unknown fleet or org.

    A replica can lag the primary that already has it, so a falsy answer there gets ONE bounded
    `db.pull` (its own deadline and full-pull backoff) and a second look. The note is '' unless
    the pull failed; the caller appends it to its refusal.
    """
    got = find()
    if got or not db.enabled(cfg, "orgs") or db.is_primary(cfg):
        return got, ""
    try:
        db.pull(cfg)
    except (CctError, OSError, sqlite3.Error) as e:
        return got, (
            f" (This host's copy of the database may be behind, the pull failed: {e}. "
            "Run `cct db pull`, then retry.)"
        )
    return find(), ""


def _project_holders(cfg: Config, project: str) -> list[str]:
    """Every org folder that already holds a directory named `project`, sorted.

    ONE MEASUREMENT, TWO READERS, and the reason it lives here is reviewer G1 one level up.
    `org_folder_for` asks "is there exactly one"; `folder_gap` has to tell NONE from SEVERAL,
    because those are different operator questions. Two copies of this walk is how those two
    answers would drift into disagreeing, which is the mistake G1 found in the advice itself.
    """
    return [
        f for f in sorted(folders(cfg)) if os.path.isdir(os.path.join(cfg.agent_root, f, project))
    ]


def org_folder_for(cfg: Config, *, fleet: str = "", project: str = "") -> str | None:
    """The org DIRECTORY that should hold this fleet's or project's work, or None if unknown.

    FLEET FIRST, since that is the registry's own key. A PROJECT is not a registry concept, so
    it resolves the only way it can be MEASURED: exactly one org folder already holds a
    directory by that name. Two matches is an ambiguity, and guessing between two orgs is how
    work lands in the wrong one, so both 0 and 2+ answer None and the caller refuses.
    """
    if fleet:
        org = _org_of_fleet(cfg, fleet)
        if org:
            folder = folder_of(cfg, org)
            if folder:
                return folder
    if project:
        hits = _project_holders(cfg, project)
        if len(hits) == 1:
            return hits[0]
    return None


def folder_gap(cfg: Config, *, fleet: str = "", project: str = "") -> tuple[str, str]:
    """(what is missing, the ONE command that ends it) when no usable org folder came back.

    FOUR DIFFERENT FAILURES wear the same sentence and do not share a fix, and offering the
    wrong one costs a round trip to discover that it changed nothing (reviewer D1) -- or worse
    than nothing (reviewer E1).

    A fleet nobody has filed under an org needs the MEMBERSHIP recorded, which is `add-fleet`
    and was the only advice this refusal ever gave. A fleet whose org IS known and whose org has
    no folder does not: filing the membership again is a no-op, and the fix is
    `cct org set-folder`. That one is a COMMAND rather than a hand edit only since #153 -- before
    it there was no folder column, so the only way to answer was to edit ~/.cct/orgs.json, and
    now that file is an EXPORT whose hand edits the next `cct db pull` overwrites. And a folder
    that IS recorded but whose directory is not on this host needs the DIRECTORY, which under the
    root lock only `agent-root` can create.

    A PROJECT-ONLY session gets NO COMMAND, and that is the fourth case. `org_folder_for`
    resolves a fleet through MEMBERSHIP but a project only by MEASUREMENT -- exactly one org
    folder already holds a directory by that name -- and never consults membership for it. So
    `add-fleet` here was not merely inert: following it files a PROJECT NAME as a fleet
    membership in the central DB, which leaves a false row behind and still does not end the
    refusal (reviewer E1, driven; 10 of 180 live refusals on this host). What ends it is a
    directory under an org folder, and WHICH org is a human's choice that no measurement here
    can make, so this names the measurable fact and offers nothing -- the same shape as the
    case with nothing to name at all. Naming a command that cannot end the failure is the
    thing D1 was written to stop, and this was the one branch D1 did not restructure.

    Asked in the caller's own order: whether a folder resolves at all first, so the answer
    explains the refusal the caller actually hit and not a different one further up.
    """
    folder = org_folder_for(cfg, fleet=fleet, project=project)
    if folder:
        p = os.path.join(cfg.agent_root, folder)
        return f"org folder {p} does not exist", f'agent-root "<why>" mkdir {p}'
    org = _org_of_fleet(cfg, fleet) if fleet else None
    if org:
        return f"org {org!r} has no folder", f"cct org set-folder {org} <folder>"
    if not fleet and not project:
        return "nothing names an org folder for this session", ""
    if not fleet:
        # E1: membership is not what resolves a project, so no membership command can end this.
        # AND THE MEASUREMENT HAS TWO FAILURE SHAPES, which `org_folder_for` merges into one None
        # by its own docstring ("both 0 and 2+ answer None"). My E1 wording named only the absent
        # one, so it was FALSE whenever the name was AMBIGUOUS -- the live case, not a corner:
        # `docs` is a directory in 2 org folders and `archive` in 3. A pre-existing test caught
        # it. Neither shape has a command: nothing to pick, or a choice only a human can make.
        hits = _project_holders(cfg, project)
        if len(hits) > 1:
            return (
                f"more than one org folder holds a directory named {project!r} ({', '.join(hits)})",
                "",
            )
        return f"no org folder holds a directory named {project!r}", ""
    return f"no org folder is known for fleet {fleet!r}", f"cct org add-fleet <Org> {fleet}"


def _no_org(cfg: Config, what: str, fleet: str, project: str) -> str:
    """The refusal text, which always names the fix rather than the rule."""
    subject, fix = folder_gap(cfg, fleet=fleet, project=project)
    fix_text = f"Fix: `{fix}`, or pass" if fix else "Fix: pass"
    return (
        f"cct: {what} — {subject}. ~/Agent holds only org folders, so "
        f"there is nowhere to put it. {fix_text} --cwd with an absolute path."
    )


def org_dir(cfg: Config, *, fleet: str = "", project: str = "") -> str:
    """`<agent_root>/<org folder>`, or refuse. NEVER the bare root (it is chmod a-w)."""
    folder = org_folder_for(cfg, fleet=fleet, project=project)
    if not folder:
        raise usage(
            _no_org(
                cfg, "refusing to use the locked agent root as a working directory", fleet, project
            )
        )
    return os.path.join(cfg.agent_root, folder)


def project_dir(cfg: Config, project: str, *, fleet: str = "") -> str:
    """`<agent_root>/<org folder>/<project>`, or refuse. The one place new projects may land."""
    proj = names.slug(project)
    if not proj:
        raise usage("cct: refusing an empty project name")
    folder = org_folder_for(cfg, fleet=fleet, project=proj)
    if not folder:
        raise usage(_no_org(cfg, f"cannot place project {proj!r}", fleet, proj))
    return os.path.join(cfg.agent_root, folder, proj)
