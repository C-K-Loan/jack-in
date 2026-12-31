"""Per-repo registry (C3): <AGENT_ROOT>/<repo>/<registry_file>, version 4.

Byte shape per CMP-04 fixture: indent=2, entry field order name/session_id/role/
fleet/engine/model/cwd/tmux/working_on/updated_at, key = uuid falling back to
name, session_id "" when unknown. flock on <file>.lock + tmp+os.replace.
"""

from __future__ import annotations

import glob
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import mapping as mapping_mod
from . import orgs, privdirs, transcripts
from .errors import CctError, failed
from .jsonio import locked, read_json, write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .config import Config

__all__ = [
    "all_agent_names",
    "all_paths",
    "ambiguous_fleets",
    "fleet_agents",
    "fleet_by_agent",
    "heal_from_mapping",
    "load",
    "load_path",
    "path",
    "project_tree_dir",
    "registry_index",
    "repo_dir",
    "repoint_cwds",
    "rosters_in_state_dir",
    "upsert",
]


def rosters_in_state_dir(cfg: Config) -> bool:
    """True when a NEW roster belongs under CCT_DIR, never in (or creating) a project tree.

    `CCT_START_IN=here` (what `cct init --root` writes) keeps cct's files out of the user's
    projects. With no CCT_ROOT and no `~/Agent`, writing beside the project would CREATE
    `~/Agent`, and every later agent would then start there.
    """
    if cfg.env.get("CCT_START_IN") == "here":
        return True
    return not cfg.env.get("CCT_ROOT") and not os.path.isdir(cfg.agent_root)


def repo_dir(cfg: Config, repo: str, fleet: str = "") -> str:
    """The directory holding a repo's registry: beside the project, else under CCT_DIR.

    A roster that already sits beside its project wins, so no existing fleet moves. One already
    under `<cct_dir>/registry/<repo>` stays found even if `~/Agent` appears later.
    """
    tree = project_tree_dir(cfg, repo, fleet)
    if os.path.isfile(os.path.join(tree, cfg.registry_file)):
        return tree
    own = os.path.join(cfg.cct_dir, "registry", repo)
    if rosters_in_state_dir(cfg) or os.path.isfile(os.path.join(own, cfg.registry_file)):
        return own
    return tree


def project_tree_dir(cfg: Config, repo: str, fleet: str = "") -> str:
    """Where the project sits in the agent tree: the legacy depth-1 path, else its org folder.

    THE DIRECTORY DECIDES WHEREVER IT CAN, because this location is resolved by callers that do
    not all hold the same inputs. `org_folder_for`'s project rule -- exactly one org folder
    already holds a directory of that name -- is a measurement ANY caller can make; the fleet is
    a hint only a creating caller carries. Resolving the fleet FIRST made the two disagree
    whenever a name is a fleet of one org and a directory in another: `upsert` (which passes a
    fleet) wrote the registry into the fleet's org, `load` and `fleet_agents` (which cannot)
    read from the directory's org and found nothing, and the write left a stray empty directory
    behind. Live on this host 2026-11-10: `work-vm`, fleet of `org-h`, a directory in `org-a`
    only (reviewer C2).

    `fleet` is therefore the hint for a location that does not exist YET: with no directory
    anywhere the fleet is the only thing that names an org. That is also F2's case, where the
    project rule answers None on purpose because the name is a directory in 0 or 2+ org folders
    and guessing between two orgs is how work lands in the wrong one.

    LEGACY FIRST, because the reorg left compat symlinks at the root and 60 registry files are
    still resolvable there (measured 2026-11-09). A repo that is NOT at depth 1 lives at
    `<root>/<org folder>/<repo>`, and when nothing places it the depth-1 path comes back
    unchanged so a READ path never raises -- the refusal belongs where a cwd is chosen, and in
    the write that would have to create a directory in the locked root, not here.

    SO THE LAST RUNG RETURNS THE STRING THE FIRST RUNG ALREADY REJECTED, and the return value
    cannot tell you which rung answered (reviewer D4). Rung 1 is a MEASUREMENT -- that directory
    exists -- and rung 4 is its negation wearing the same path, handed back because a resolver
    is the wrong place to raise. What makes that safe is that every caller re-asks in its
    own terms, which is a census and not a hope -- there are four, and each one tests or
    creates. `load`/`load_path` read the file through `read_json`, where a file that is not
    there is no rows, the right answer for a repo with no registry. `upsert` tests the directory
    again and refuses by name when creating it would mean writing into the chmod a-w root (the
    `refusing to create` path below). `lifecycle._ensure_repo_dir` creates it and turns the
    EACCES into a refusal naming the org to file it under. `fleet.py`'s `cct up` directory tests
    `isdir` and falls back to the root. A FIFTH caller that took this value for a directory that
    exists is what the ladder cannot protect against, so that is the thing to look for in
    review rather than to assume away.
    """
    legacy = os.path.join(cfg.agent_root, repo)
    if os.path.isdir(legacy):
        return legacy
    try:
        return orgs.project_dir(cfg, repo)  # what every caller can measure, fleet or no fleet
    except CctError:
        pass
    if fleet:
        try:
            return orgs.project_dir(cfg, repo, fleet=fleet)  # nothing on disk yet: the hint
        except CctError:
            pass
    return legacy


def path(cfg: Config, repo: str, fleet: str = "") -> str:
    """Absolute path of a repo's registry file.

    `fleet` is passed STRAIGHT THROUGH to `repo_dir`, and that is the point: one location must
    not be resolved twice from different inputs. `lifecycle._ensure_repo_dir` resolves it WITH
    the fleet and creates it, then the write came back here without one, so for a project name
    that is a directory in two org folders `org_folder_for` answered None (by design, since
    guessing between two orgs is how work lands in the wrong one), `repo_dir` degraded to the
    depth-1 path, and the write landed in the chmod a-w root as a raw EACCES AFTER the pane was
    already up (reviewer F2; live today `archive` is a directory in 3 org folders and `docs` in
    2). A caller that knows the fleet now resolves the same directory both times.

    A caller that does NOT know it resolves the same directory too, which is `repo_dir`'s
    doing rather than this function's: the hint is consulted only where the directory itself
    cannot answer, so threading it can no longer move a registry away from the fleetless
    readers (`load`, `fleet_agents`) that have to find it again (reviewer C2).
    """
    return os.path.join(repo_dir(cfg, repo, fleet), cfg.registry_file)


def all_paths(cfg: Config) -> list[str]:
    """Every repo registry file under the agent root, at BOTH depths, and under CCT_DIR.

    DEPTH 2 AS WELL SINCE THE ROOT LOCK: projects moved to `<root>/<org folder>/<project>` and
    the depth-1 glob could not see them. Measured on the live tree 2026-11-09: 60 registry files
    at depth 1 and 103 at depth 2 that every consumer of this list was silently missing, among
    them fleetreport's `_caller_role`, which answered '' for each of those agents and so dropped
    their role from a human-facing report.

    DEDUPLICATED BY REALPATH, because the reorg left compat symlinks behind and the same file is
    reachable at both depths; the depth-1 spelling wins, so nothing that was listed before the
    lock changes its name here.
    """
    found = glob.glob(os.path.join(cfg.agent_root, "*", cfg.registry_file)) + glob.glob(
        os.path.join(cfg.agent_root, "*", "*", cfg.registry_file)
    )
    found += glob.glob(os.path.join(cfg.cct_dir, "registry", "*", cfg.registry_file))
    out: dict[str, str] = {}
    for f in found:
        out.setdefault(os.path.realpath(f), f)
    return sorted(out.values())


def load(cfg: Config, repo: str) -> dict[str, Any] | None:
    """Registry dict for a repo, or None when absent/corrupt."""
    d = read_json(path(cfg, repo))
    return d if isinstance(d, dict) else None


_REPORTED: set[str] = set()


def rows(d: dict[str, Any], reg: str) -> dict[str, dict[str, Any]]:
    """The rows of one parsed registry file that ARE rows; anything else is skipped and said once.

    A registry is hand-editable, and one entry that is no object must not fail every fleet
    lookup on the host (FLT-06). The returned dicts are the document's own, so edits persist.
    """
    agents = d.get("agents", {})
    if not isinstance(agents, dict):
        _report(f'{reg}: "agents" is not an object')
        return {}
    good = {k: v for k, v in agents.items() if isinstance(v, dict)}
    for k in agents:
        if k not in good:
            _report(f"{reg}: entry {k!r} is not an object")
    return good


def _split_rows(d: dict[str, Any], reg: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """(the rows to use, the entries that are no row): upsert writes both back, nothing is lost."""
    raw = d["agents"] or {}
    if not isinstance(raw, dict):  # every row is in there: never write over it
        raise failed(f'cct: {reg}: "agents" is not an object; nothing written. Repair the file.')
    d["agents"] = raw
    good = rows(d, reg)
    return good, {k: v for k, v in raw.items() if k not in good}


def _report(what: str) -> None:
    if what not in _REPORTED:
        _REPORTED.add(what)
        print(f"cct: skipping a bad registry entry: {what}", file=sys.stderr)


def all_agent_names(cfg: Config) -> set[str]:
    """Names across every repo registry (typo-guard candidate set, RES-18).

    Reads `all_paths`, so the org-nested registries count too. It used to list the root one
    level deep, which after the lock saw org folders instead of projects and missed every agent
    recorded below them.
    """
    names: set[str] = set()
    for f in all_paths(cfg):
        d = read_json(f)
        if not isinstance(d, dict):
            continue
        for v in rows(d, f).values():
            if v.get("name"):
                names.add(v["name"])
    return names


# Every registry-row field `upsert` carries from the prior row of the same agent (also across a
# key change). DERIVED fields are rebuilt on every write. test_registry_upsert_carry fails when
# a field is added to the row and listed in neither tuple.
CARRIED = ("session_id", "role", "fleet", "engine", "model", "cwd", "working_on", "tags")
DERIVED = ("name", "tmux", "updated_at")
# The CARRIED fields that belong to one conversation: `upsert(fresh=True)` (a new conversation
# over the name) takes none of them from the prior row.
CONVERSATION = ("session_id", "working_on")


def upsert(
    cfg: Config,
    repo: str,
    name: str,
    *,
    fleet: str = "",
    engine: str = "",
    model: str = "",
    model_default: str = "",
    cwd: str = "",
    project: str = "",
    session_id: str = "",
    role: str = "",
    working_on: str | None = None,
    tags: Iterable[str] | None = None,
    fresh: bool = False,
) -> dict[str, Any]:
    """Pre-register/refresh one agent (monolith parity + atomic).

    F6/FLT-03: non-empty values win, empty ones fall back to the prior entry, so a bare
    re-register never loses fleet/engine/model. Stale duplicate rows (same name, old key)
    are dropped. `fresh` says the launch starts a NEW conversation: CONVERSATION fields of the
    old one are not carried.
    """
    reg = path(cfg, repo, fleet)
    d_reg = os.path.dirname(reg)
    # A WRITE REFUSES WHERE A READ DEGRADES. `repo_dir` hands back the depth-1 path when no org
    # can be named, so that a reader never raises. Writing there means CREATING a directory in
    # the locked root, which arrives as a bare EACCES out of makedirs with nothing in it to act
    # on, after the pane is already up. Keyed on the permission, like every other guard in this
    # unit, so an unlocked host and the test sandbox are untouched.
    parent = os.path.dirname(d_reg.rstrip("/"))
    locked_root = os.path.realpath(parent) == os.path.realpath(cfg.agent_root) and not os.access(
        cfg.agent_root, os.W_OK
    )
    if not os.path.isdir(d_reg) and locked_root:
        # REVIEWER G1: ONE SOURCE FOR THIS ADVICE, which is what the launch gate's comment
        # already claimed for the whole tree and what `cwm-28` pins there. This site built its
        # own two-branch sentence and hardcoded `add-fleet <Org> {fleet or repo}`: with no fleet
        # that interpolates a PROJECT name into a fleet-membership command, which the reviewer
        # drove end to end -- the command SUCCEEDS, files the project as a fleet, and the
        # identical call still refuses, so the advice returns the advice. `folder_gap` is the
        # one place that tells the two names apart; it answers all four gap shapes, not two.
        subject, fix = orgs.folder_gap(cfg, fleet=fleet, project=repo)
        fix_line = f" Fix: `{fix}`." if fix else ""
        raise failed(
            f"cct: refusing to create {d_reg} for {repo!r}'s registry — the agent root holds "
            f"only org folders and is write-locked, and {subject}.{fix_line}"
        )
    privdirs.makedirs(d_reg)
    with locked(reg):
        d = read_json(reg)
        if not isinstance(d, dict) or "agents" not in d:
            d = {"version": 4, "project": project or repo, "agents": {}}
        d.setdefault("version", 4)
        d["agents"], bad = _split_rows(d, reg)
        if project:
            d["project"] = project
        agents = d.setdefault("agents", {})
        key = session_id or name
        # ONE prior view of this agent: its row under the new key first, then any row of the
        # same agent still under its old key (name <-> session id). Every field in CARRIED is
        # taken from the first row that has a non-empty value, so a key change loses nothing.
        prev = dict(agents.get(key, {}))
        for k in list(agents):
            e = agents[k]
            if (session_id and e.get("session_id") == session_id) or e.get("name") == name:
                for f in CARRIED:
                    cur = prev.get(f)
                    if e.get(f) is not None and (cur is None or (cur == "" and e[f])):
                        prev[f] = e[f]
                if k != key:
                    del agents[k]
        if fresh:
            for f in CONVERSATION:
                prev.pop(f, None)
        prev_fleet = prev.get("fleet")
        prev_engine = prev.get("engine")
        prev_model = prev.get("model")
        prev_tags = prev.get("tags")
        entry = {
            "name": name,
            "session_id": session_id or prev.get("session_id", "") or "",
            "role": role or prev.get("role") or default_role(name),
            "fleet": fleet or prev_fleet or project or repo,
            "engine": engine or prev_engine or "claude",
            "model": model or prev_model or model_default,
            "cwd": cwd or prev.get("cwd", ""),
            "tmux": name,
            "working_on": working_on if working_on is not None else prev.get("working_on", ""),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        merged_tags = tags if tags is not None else prev_tags
        if merged_tags:
            entry["tags"] = list(merged_tags)  # additive (C2/C3 safe)
        agents[key] = entry
        d["agents"] = {**bad, **agents}  # an entry that is no row is skipped, never removed
        write_json_atomic(reg, d, indent=2)
        return entry


RegIndex = dict[str, list[tuple[str, str, dict[str, Any]]]]


def load_path(reg: str) -> dict[str, Any] | None:
    """One registry file BY PATH, or None. The by-repo `load` cannot answer for a path.

    `all_paths` enumerates both depths and the compat spellings, so a caller sweeping every
    registry on the host has a path in hand and no repo name to turn it back into.
    """
    d = read_json(reg)
    return d if isinstance(d, dict) else None


def repoint_cwds(reg: str, rewrites: dict[str, tuple[str, str]]) -> list[tuple[str, str, str]]:
    """Rewrite `agents.<key>.cwd` in ONE registry file, in place, under its own lock.

    The migration driver lives in cwdmig.py but the WRITE lives here, because this module owns
    the file's shape and its lock: a driver that opened the json itself would be the hand edit
    the ruling forbids, and it would race `upsert` on a registry whose fleet is live.

    KEYED ON THE AGENT KEY, one (old, new) pair per ROW, and that is the whole correctness of
    this function. Keyed on the cwd STRING instead, one eligible row authorised the rewrite of
    every row in the file carrying that string -- and the string this migration replaces is
    almost always one single value, the bare agent root. So `migrate-cwds --apply` wrote rows it
    had just printed as HOLD for the human's decision, two rows with different fleets both took the
    org of whichever was collapsed last, and `cct repoint` rewrote other sessions' rows while
    reporting one (reviewer C1; 13 live registry files hold 2 or more rows at the bare root, the
    largest 15). A caller selects rows; this function must not widen the selection.

    Returns one (agent key, old, new) triple per row changed, so the caller reports exactly what
    it did rather than what it intended. RE-READ UNDER THE LOCK: the plan was built outside it,
    so a row whose cwd changed meanwhile is simply not ours to rewrite any more and is left
    alone, and so is a key that is no longer there.
    """
    done: list[tuple[str, str, str]] = []
    with locked(reg):
        d = read_json(reg)
        if not isinstance(d, dict) or not isinstance(d.get("agents"), dict):
            return done
        for key, (old, new) in sorted(rewrites.items()):
            row = d["agents"].get(key)
            if not isinstance(row, dict):
                continue  # the row was deleted or is not a row: nothing of ours to rewrite
            if not new or str(row.get("cwd") or "") != old:
                continue  # compare-and-set: it moved meanwhile, so the snapshot does not win
            done.append((str(key), old, new))
            row["cwd"] = new
        if done:
            write_json_atomic(reg, d, indent=2)
    return done


def default_role(name: str) -> str:
    """The role a registry row gets when none is given: the last word of the name."""
    return name.rsplit("-", 1)[-1] if "-" in name else "agent"


def set_role(name: str, role: str, rows: list[tuple[str, str, dict[str, Any]]]) -> None:
    """Write `role` on the agent's registry entries `rows` (from `registry_index`), each locked.

    Re-read under the lock and matched by name, so an entry re-keyed or removed since is safe.
    """
    for reg in sorted({r[0] for r in rows}):
        with locked(reg):
            d = read_json(reg) or {}
            entries = [e for e in d.get("agents", {}).values() if isinstance(e, dict)]
            hits = [e for e in entries if e.get("name") == name]
            for e in hits:
                e["role"] = role
            if hits:
                write_json_atomic(reg, d, indent=2)


def registry_index(cfg: Config) -> RegIndex:
    """{agent name: [(registry path, entry key, entry)]} from ONE pass over every registry.

    `heal_from_mapping` globbed and parsed every repo registry (~340 on host-a) for EACH live
    session on EACH monitor pass -- O(sessions x repos), the same files re-read hundreds of
    times a minute (review B6). A pass builds this once and hands it to every heal; the heal
    then opens only the registries that actually name the session. Keyed by both `name` and
    `tmux` (the two spellings an entry may carry), corrupt registries skipped (FLT-06).
    """
    idx: RegIndex = {}
    for reg in sorted(all_paths(cfg)):
        d = read_json(reg)
        if not isinstance(d, dict):
            continue
        for k, e in rows(d, reg).items():
            for nm in {str(e.get("name") or ""), str(e.get("tmux") or "")}:
                if nm:
                    idx.setdefault(nm, []).append((reg, k, e))
    return idx


def heal_from_mapping(cfg: Config, name: str, *, index: RegIndex | None = None) -> list[str]:
    """RSM-16: the MAPPING is authoritative.

    A registry entry whose session_id contradicts the mapping, or points at a transcript
    that does not exist, is rewritten to the mapping uuid and re-keyed. A registry-only uuid
    with no mapping is left alone (adopt is its recovery path). Returns the healed repos.
    `index` (registry_index) is the per-pass view a sweep shares; without it the heal builds
    its own, so a single call costs what it always did and a sweep costs one pass.
    """
    m = mapping_mod.load(cfg, name)
    if not m:
        return []  # no mapping -> nothing authoritative
    true_uuid = m.get("uuid") or ""
    engine = str(m.get("engine") or "claude")
    healed = []
    seen: set[str] = set()
    for reg, k, ent in (index if index is not None else registry_index(cfg)).get(name, []):
        if reg in seen:
            continue  # one entry per registry, as the first-match loop before it
        seen.add(reg)
        reg_uuid = ent.get("session_id") or ""
        contradicts = reg_uuid != true_uuid
        # TRL: a phantom is a uuid with no transcript IN ITS ENGINE'S STORE. Asking only the
        # claude tree called every codex entry a phantom and rewrote it on every monitor pass,
        # and an engine with no store at all can never be judged -- so it is never rewritten.
        phantom = (
            bool(reg_uuid)
            and transcripts.has_store(engine)
            and engine != "opencode"  # a bare uuid cannot be looked up (privacy): never judged
            and not transcripts.locate(cfg, {"uuid": reg_uuid, "engine": engine})
        )
        if not (contradicts or phantom):
            continue
        with locked(reg):
            d = read_json(reg)
            if not isinstance(d, dict):
                continue
            agents = d.setdefault("agents", {})
            e = agents.pop(k, None) or ent
            e["session_id"] = true_uuid
            e["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            agents[true_uuid or name] = e  # re-key to authoritative uuid
            write_json_atomic(reg, d, indent=2)
        healed.append(reg)
    return healed


def _top_fleet_rows(cfg: Config) -> dict[str, tuple[str, set[str]]]:
    """{agent: (winning fleet, ALL fleets claimed at the winning timestamp)}.

    One pass over every repo registry. The winner is ranked by (updated_at, key), so the
    answer never depends on dict or filesystem order; the second element is what the TIED
    rows claim, and more than one distinct value means the roster contradicts itself.
    """
    best: dict[str, tuple[str, str, str]] = {}  # name -> (stamp, key, fleet)
    tied: dict[str, set[str]] = {}
    for reg in sorted(all_paths(cfg)):
        d = read_json(reg)
        if not isinstance(d, dict):
            continue  # corrupt registry: skipped, never fatal (FLT-06)
        for key, e in sorted(rows(d, reg).items()):
            nm, fl = str(e.get("name") or ""), str(e.get("fleet") or "")
            if not nm:
                continue
            cand = (str(e.get("updated_at") or ""), str(key), fl)
            cur = best.get(nm)
            if cur is None or cand[0] > cur[0]:
                best[nm], tied[nm] = cand, {fl}
            elif cand[0] == cur[0]:
                tied[nm].add(fl)
                if cand[:2] > cur[:2]:
                    best[nm] = cand
    return {nm: (b[2], tied[nm]) for nm, b in best.items()}


def fleet_by_agent(cfg: Config) -> dict[str, str]:
    """{agent name: fleet} across every repo registry: DERIVED roster metadata.

    FLEET-FIELD: the id RECORD is authoritative for membership; this view serves the
    reconcile heal (ids.reconcile_fleet) and display, and is NEVER a targeting source.
    Writers must consult ambiguous_fleets first.
    """
    return {nm: win for nm, (win, _claims) in _top_fleet_rows(cfg).items()}


def ambiguous_fleets(cfg: Config) -> dict[str, list[str]]:
    """{agent: sorted claimed fleets} where the WINNING rows disagree.

    A derived store has no authority to break its own tie (2 of 31 multi-row agents were in
    this state on 2026-08-02). Writers that would make the guess PERMANENT must refuse, the
    way RES-08 refuses a 2-match transcript resume.
    """
    return {
        nm: sorted(c for c in claims if c)
        for nm, (_win, claims) in _top_fleet_rows(cfg).items()
        if len({c for c in claims if c}) > 1
    }


def fleet_agents(cfg: Config, target: str) -> tuple[list[dict[str, Any]], bool]:
    """Agents for a repo UNIONed with every agent tagged with this fleet.

    Repo registry first, then all repos; dedup by session_id (FLT-05). Returns
    list of entry dicts. Corrupt registries are skipped (FLT-06).
    """
    agents: list[dict[str, Any]] = []
    repo_has = False
    repo_reg = path(cfg, target)
    if os.path.exists(repo_reg):
        d = read_json(repo_reg)
        if isinstance(d, dict):
            repo_has = True
            agents += rows(d, repo_reg).values()
    for reg in all_paths(cfg):
        d = read_json(reg)
        if not isinstance(d, dict):
            continue
        for e in rows(d, reg).values():
            if e.get("fleet") == target:
                agents.append(e)
    seen: set[str] = set()
    uniq: list[dict[str, Any]] = []
    for e in agents:
        key = e.get("session_id") or e.get("name") or ""
        if key in seen:
            continue
        seen.add(key)
        uniq.append(e)
    return uniq, repo_has
