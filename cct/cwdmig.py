"""Stored-cwd migration (CWM): the bare-root cwds nothing else can repair, and who owns the rest.

WHAT THIS COMMAND IS NOT, first, because the overlap is the thing worth being clear about. A cwd
that reaches through one of the reorg's compat symlinks belongs to `cct relocate <old> <new>`
(#151), not here. That is a tree which MOVED, relocate does the half a record rewrite cannot --
30 of the 31 remaining old spellings still have their Claude project directory at the OLD
encoding and not one of the realpath targets has one, so a records-only rewrite would strand the
transcripts -- and it is already draining them: 397 rows became 46 in under an hour while
an infra manager ran relocate over 41 links. Those rows are REPORTED here, each with the exact
relocate command, and never written by this command. One job, one verb.

THE BARE ROOT is what nothing else can do, and it is why this unit is a DEPLOY PREREQUISITE.
There is no old->new pair to hand relocate: the tree never moved, the record was simply always
wrong, `cct relocate ~/Agent <anything>` refuses on sight (the old directory still exists) and
would sweep all 746 mappings by prefix if it did not. 343 of 746 mappings record `~/Agent`
itself (reviewer finding F1 on e42dc5d: 201 of them REFUSE under the lock, 3
touched in the last 7 days, one of them `cct-architect`). The root is chmod a-w and holds only
org folders, so it is not where any project's work belongs -- which is true whether or not THIS
host has run the chmod, so the class is not keyed on the permission (and the test sandbox, whose
root is writable, can therefore exercise it). For these the migration writes down THE ANSWER THE
DEPLOYED BINARY WOULD COMPUTE ANYWAY: `lifecycle._replacement_cwd` resolves the org folder from
the fleet at launch time and warns; this makes it durable, visible and reviewable instead of
recomputed silently on every revive.

WHAT IS DERIVED AND WHAT IS NOT. `at-root/fleet` and `at-root/project` are derivations through
`orgs.org_folder_for` -- the registry's own fleet-to-org membership, or exactly one org folder
holding a directory of that name. Nothing else is applied. `evidence/transcript` is the cwd the
CONVERSATION recorded in its own first record, and `evidence/mirror` the one a legacy mapping
mirror still remembers: real evidence, but evidence of where a session once ran rather than a
statement about where it belongs, so both are REPORTED for the decision list and never written.
`at-root/undecidable` is the remainder, which no measurement on this host can
place: those rows go to the owner with name, fleet and last-active, and are never guessed.

WHY THIS IS A STRING REWRITE AND NOTHING MORE, measured rather than assumed. The concern on the
brief was that `revive` must still find each conversation, and `transcripts.resume_cwd_for`'s
docstring says "claude --resume must run from that dir (monolith parity)" -- which would make a
rewrite break every session whose transcript dir encodes the OLD path (129 of the 131 resolvable
ones on this host). It does not hold for the claude this host runs: a probe conversation resumed
by uuid from an unrelated directory appended to its ORIGINAL transcript, in its original project
dir, under one sessionId, and no second project dir was created. `cct`'s own resume argv is
`claude --resume <uuid>`, with no path in it. So resume is uuid-addressed and launch-dir
independent, and the cwd is free to name the real directory.

IDEMPOTENT BY CONSTRUCTION: every class is defined by the stored string DIFFERING from the
target, so a second run plans nothing. JOURNALED through the paths that already journal --
`mapping.set_fields` (WAL) and a witness annotation per registry file, since registry rows are
not identity records and have no post-image. RECORDS ONLY: nothing here touches tmux, so a live
session keeps running in the directory it was launched in and picks the new one up on its next
respawn.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import TYPE_CHECKING, Any, NamedTuple

from . import journal, orgs, registry, transcripts
from . import mapping as mapping_mod
from .errors import EXIT_FAILED, CctError, NoMappingError, failed, usage
from .jsonio import read_json

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

__all__ = ["CLASSES", "PLAN_ORDER", "Change", "plan", "repoint", "run", "write_plan"]

ANNOTATION_OP = "cwd-realpath"

# How far into a transcript the first `cwd` record is looked for. `transcripts.scan_transcript`
# would answer the same question, but it consumes the WHOLE file to also track the newest title,
# and transcripts on this host reach 306 MB, where this question is O(1) in the file: the plan
# asks it of every row no derivation placed. MEASURED rather than guessed -- across the 147
# undecidable transcripts on this host the first `cwd` record sits anywhere from line 1 to line
# 81 (modal line 4), so a tight window silently under-reads: 8 would have missed 33 of them.
TRANSCRIPT_SCAN_LINES = 200

# The classes, in the order the plan reports them.
CLASSES = (
    "relocate-owned",  # reaches through a compat symlink: `cct relocate`'s job, not this one's
    "at-root/fleet",  # the cwd IS the root, and the fleet's org membership places it
    "at-root/project",  # ... or exactly one org folder holds a dir of that project's name
    "evidence/transcript",  # ... neither does, but the conversation recorded a cwd: EVIDENCE
    "evidence/mirror",  # the legacy mirror remembers somewhere else: EVIDENCE
    "at-root/undecidable",  # nothing on this host can place it: the owner's call
)
# Decision rows first in the plan file: they are what travels to the owner, and a reader who stops
# after one screen should have read those and not 400 mechanical realpath rewrites.
PLAN_ORDER = (
    "at-root/undecidable",
    "evidence/transcript",
    "evidence/mirror",
    "relocate-owned",
    "at-root/fleet",
    "at-root/project",
)
# Only these are written by --apply: the rows for which this command is the only tool AND the
# answer is DERIVED. Everything else is reported with the command that owns it.
APPLIED = frozenset({"at-root/fleet", "at-root/project"})
# The command that repairs each reported class, as the plan file prints it.
FIX = {
    "relocate-owned": "cct relocate {old} {new}",
    "evidence/transcript": "cct repoint {where} {new} --apply",
    "evidence/mirror": "cct repoint {where} {new} --apply",
}


class Change(NamedTuple):
    """One stored cwd this command has an opinion about."""

    store: str  # "mapping" | "registry"
    where: str  # the session name, or the registry file path
    who: str  # the agent key inside a registry file; "" for a mapping
    old: str
    new: str  # the proposed target; "" when nothing could be derived at all
    cls: str  # which of CLASSES it is in
    skip: str = ""  # "" = eligible; otherwise why it is being left alone
    fleet: str = ""  # the decision list needs these two
    last_active: float = 0.0  # mapping/registry file mtime, the figure F1 ages by


def _eligible(c: Change) -> bool:
    """True when --apply would write this row: a derived class with nothing blocking it."""
    return c.cls in APPLIED and not c.skip and bool(c.new)


def _mtime(p: str) -> float:
    """The file's mtime, or 0 when it cannot be stat'ed (a row is still worth reporting)."""
    try:
        return os.stat(p).st_mtime
    except OSError:
        return 0.0


def _day(ts: float) -> str:
    """`last-active` as a date, which is the granularity a decision list is read at."""
    if not ts:
        return "unknown"
    return time.strftime("%Y-%m-%d", time.localtime(ts))  # LOCAL, like heartbeat's human stamps


def _under_root(cfg: Config, cwd: Any) -> str:
    """The stored string, trailing slash off, if it is inside the agent root. Else ""."""
    if not isinstance(cwd, str) or not cwd.strip():
        return ""
    s = cwd.rstrip("/")
    root = cfg.agent_root.rstrip("/")
    if s != root and not s.startswith(root + "/"):
        return ""  # not ours: a cwd outside the agent root is not part of the reorg
    return s


def _is_root(cfg: Config, s: str) -> bool:
    """True when the stored string IS the agent root, however it is spelled."""
    return os.path.realpath(s) == os.path.realpath(cfg.agent_root)


def _withheld_dest(cfg: Config, real: str) -> str:
    """Why a NONEXISTENT relocate destination is withheld, or "" when it is still worth printing.

    `cct relocate <old> <new>` needs a `<new>` that can EXIST. Under the root lock `~/Agent`
    holds only org folders, so a destination whose first component is not one cannot be created
    by anybody the plan is written for: the root is chmod a-w and a new org needs the owner.
    The live case is `~/Agent/linux`, a compat symlink pointing at `~/Agent/infra/linux` for a
    tree that is now `~/Agent/ops/linux`. Printing that command invited a reader to paste
    it, fail, and then reach for `agent-root mkdir ~/Agent/infra`, which would put back exactly
    the top-level folder the lock exists to prevent (reviewer D5).

    A dangling link cannot name where its tree went, so the destination is a fact a human has
    and no measurement here does. The row is still reported, with the reason in `blocked=`.

    TWO THINGS THIS DOES NOT WITHHOLD, both so a FAILED LOOKUP cannot masquerade as a verdict.
    When the resolver names no org folders at all -- no registry, unreadable DB, a sandbox that
    never wrote one -- every destination would look non-org and the withholding would be a
    report about the lookup rather than about the path, so it degrades to the old caveat. And a
    destination OUTSIDE the agent root is not in the reorg's namespace, so the lock has no
    opinion about it.
    """
    root = os.path.realpath(cfg.agent_root.rstrip("/"))
    if not real.startswith(root + os.sep):
        return ""
    folders = orgs.folders(cfg)
    if not folders:
        return ""
    first = real[len(root) + 1 :].split(os.sep, 1)[0]
    if first in folders:
        return ""
    why = f"{first!r} is not an org folder: the destination is the human's to name"
    return f"points at {real}, and {why}"


def _symlink_verdict(cfg: Config, s: str) -> tuple[str, str]:
    """(realpath, skip-reason) for a path that reaches through a compat symlink.

    ("","") = not ours. ("", reason) = ours, with the DESTINATION WITHHELD: the row is reported
    and no `cct relocate` command is printed for it, because the one that could be printed
    cannot succeed. Both callers therefore test the pair, not just the path.
    """
    root = cfg.agent_root.rstrip("/")
    real = os.path.realpath(s)
    if real == s:
        return "", ""  # already canonical, which is also what makes a second run a no-op
    # THE ROOT'S OWN SPELLING IS NOT A COMPAT SYMLINK. If `agent_root` is itself reached through
    # a link (CCT_ROOT under a symlinked home, and every sandbox whose tmpdir is one), then
    # realpath changes EVERY child path and a plain inequality would call the whole store dirty
    # and rewrite it. Compare against the stored path with only the root re-spelled: if that is
    # the realpath, nothing project-level traverses anything and there is nothing to migrate.
    if real == os.path.realpath(root) + s[len(root) :]:
        return "", ""
    if not os.path.isdir(real):
        # The realpath does not exist, so the stored string is reaching a dangling symlink or a
        # deleted project. Rewriting it would trade a path that at least reads as something for
        # one that reads as nothing, and this command is not the place to decide a dead session.
        withheld = _withheld_dest(cfg, real)
        if withheld:
            return "", withheld
        return real, "the realpath does not exist"
    return real, ""


def _derive_org(cfg: Config, fleet: str, project: str) -> tuple[str, str]:
    """(target, class) for a cwd sitting at the root, or ("", "") if nothing places it.

    FLEET FIRST, because fleet-to-org membership is a RECORDED fact and a project name matching
    one directory is an inference from the tree. Within either, the project DIRECTORY is
    preferred when it exists: that is the narrower true answer, and it is what the deployed
    binary's own fallback would reach for.
    """
    for cls, kw in (("at-root/fleet", {"fleet": fleet}), ("at-root/project", {"project": project})):
        folder = orgs.org_folder_for(cfg, **kw)
        if not folder:
            continue
        if project:
            pdir = os.path.join(cfg.agent_root, folder, project)
            if os.path.isdir(pdir):
                return pdir, cls
        return os.path.join(cfg.agent_root, folder), cls
    return "", ""


def _transcript_cwd(cfg: Config, m: dict[str, Any]) -> str:
    """The cwd the CONVERSATION recorded for itself, canonicalised. "" when there is none.

    Evidence, not a derivation: it says where the session once ran, which is usually the answer
    but is not a statement about where the work belongs. Reported, never applied.
    """
    jf = transcripts.locate(cfg, m)
    if not jf:
        return ""
    found = ""
    try:
        with open(jf, encoding="utf-8", errors="replace") as fh:
            for _ in range(TRANSCRIPT_SCAN_LINES):
                line = fh.readline()
                if not line:
                    break
                if '"cwd"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                c = d.get("cwd") if isinstance(d, dict) else None
                if isinstance(c, str) and c.strip():
                    found = c.rstrip("/")
                    break
    except OSError:
        return ""
    if not found or not os.path.isdir(found) or _is_root(cfg, found):
        return ""
    return os.path.realpath(found)


def _mapping_changes(cfg: Config, name: str) -> list[Change]:
    """Every opinion this command has about ONE mapping's recorded cwd.

    At most one ACTIONABLE row (the record's own value) plus, when the legacy mirror remembers
    somewhere else, one EVIDENCE row -- never one hiding the other. An earlier cut returned the
    first row it found, so a record at the root with a derivable fleet dropped the mirror's
    memory of the project the session actually ran in, which is the better answer in the cases
    where it exists and is the whole reason the mirror is read at all.
    """
    m = mapping_mod.load_listing(cfg, name) or {}
    mf = mapping_mod.path(cfg, name)
    fleet = str(m.get("fleet") or "")
    project = str(m.get("project") or "")
    meta: dict[str, Any] = {"fleet": fleet, "last_active": _mtime(mf)}
    out = _record_change(cfg, name, m, fleet, project, meta)
    out.extend(_mirror_evidence(cfg, name, m, mf, meta, out))
    return out


def _record_change(
    cfg: Config, name: str, m: dict[str, Any], fleet: str, project: str, meta: dict[str, Any]
) -> list[Change]:
    """The row for the AUTHORITATIVE value: the only one `--apply` can ever act on."""
    s = _under_root(cfg, m.get("cwd"))
    if not s:
        return []
    if not _is_root(cfg, s):
        real, skip = _symlink_verdict(cfg, s)
        if not real and not skip:
            return []  # not ours; a withheld destination is "" WITH a reason, and is reported
        return [Change("mapping", name, "", s, real, "relocate-owned", skip=skip, **meta)]
    from . import headless

    paneless = ""
    if headless.is_headless(m):  # as `cct repoint` refuses it
        paneless = "a pane-less identity has no working directory by design"
    target, cls = _derive_org(cfg, fleet, project)
    if target:  # `old` is the string AS STORED: the write compares against it
        return [Change("mapping", name, "", str(m["cwd"]), target, cls, skip=paneless, **meta)]
    tcwd = _transcript_cwd(cfg, m)
    if tcwd:
        return [
            Change(
                "mapping",
                name,
                "",
                s,
                tcwd,
                "evidence/transcript",
                skip="evidence only: where the conversation ran, which is not a derivation",
                **meta,
            )
        ]
    return [
        Change(
            "mapping",
            name,
            "",
            s,
            "",
            "at-root/undecidable",
            skip="no fleet, project or transcript places this session",
            **meta,
        )
    ]


def _mirror_evidence(
    cfg: Config,
    name: str,
    m: dict[str, Any],
    mf: str,
    meta: dict[str, Any],
    primary: list[Change],
) -> list[Change]:
    """The legacy mirror's cwd when it disagrees with the record and names a real directory.

    The dual-read returns the v2 RECORD, so a mirror written before the record existed can hold
    a path nothing ever reads again -- measured: two sessions whose record carries the bare
    agent root while the mirror remembers the project they ran in. The record wins by contract,
    so this is never rewritten and never applied; it is reported because it is the only place
    that information still exists, and a decision row is better made with it than without.
    """
    raw = read_json(mf) or {}
    mirror = raw.get("cwd") if isinstance(raw, dict) else None
    if not isinstance(mirror, str) or mirror == m.get("cwd"):
        return []
    ms = _under_root(cfg, mirror)
    if not ms or _is_root(cfg, ms):
        return []
    real = os.path.realpath(ms)
    if not os.path.isdir(real) or any(c.new == real for c in primary):
        return []  # nothing there, or the record already points at the same place
    return [
        Change(
            "mapping",
            name,
            "",
            mirror,
            real,
            "evidence/mirror",
            skip=f"evidence only: the v2 record (authoritative) says {m.get('cwd')!r}",
            **meta,
        )
    ]


def _registry_changes(cfg: Config, reg: str) -> list[Change]:
    """Every opinion this command has about ONE registry file's `agents.*.cwd` rows.

    A registry row's project is the directory the FILE sits in, which is a measured fact rather
    than a recorded one, so it stands in for the mapping's `project` field here.
    """
    out: list[Change] = []
    d = registry.load_path(reg)
    project = os.path.basename(os.path.dirname(reg))
    mt = _mtime(reg)
    agents = (d or {}).get("agents", {})
    if not isinstance(agents, dict):
        why = "its `agents` is not an object: no row in this file was surveyed"
        return [
            Change("registry", reg, "", "", "", "at-root/undecidable", skip=why, last_active=mt)
        ]
    for key, row in sorted(registry.rows(d or {}, reg).items()):
        s = _under_root(cfg, row.get("cwd"))
        if not s:
            continue
        fleet = str(row.get("fleet") or "")
        meta: dict[str, Any] = {"fleet": fleet, "last_active": mt}
        if _is_root(cfg, s):
            target, cls = _derive_org(cfg, fleet, project)
            if target:
                out.append(Change("registry", reg, str(key), str(row["cwd"]), target, cls, **meta))
                continue
            out.append(
                Change(
                    "registry",
                    reg,
                    str(key),
                    s,
                    "",
                    "at-root/undecidable",
                    skip="no fleet or project places this row",
                    **meta,
                )
            )
            continue
        real, skip = _symlink_verdict(cfg, s)
        if real or skip:  # "" with a reason is a withheld destination, not a row to drop
            out.append(
                Change("registry", reg, str(key), s, real, "relocate-owned", skip=skip, **meta)
            )
    return out


def plan(cfg: Config) -> list[Change]:
    """Every stored cwd in the two stores that hold one, surveyed read-only.

    Mappings carry exactly one (`cwd`); registries carry one per agent row (`agents.*.cwd`).
    `~/.cct/*.json` is in the brief's scope and holds ZERO cwd fields on this host -- what it
    does hold is dash item ARTIFACT paths (`items.*.files[]`), which are file references rather
    than a session's working directory, so they are deliberately not in this plan. Rewriting
    them would be a different command with a different argument for existing.
    """
    out: list[Change] = []
    for name in mapping_mod.all_names(cfg):
        out.extend(_mapping_changes(cfg, name))
    for reg in registry.all_paths(cfg):
        out.extend(_registry_changes(cfg, reg))
    return out


def write_plan(cfg: Config, changes: list[Change], dest: str) -> str:
    """Write the classified plan, decision rows first, and return the path.

    Deliberately flat text: the rows that matter travel to the owner by being read, so one row per
    line, greppable, with the three fields the ruling asked for (name, fleet, last-active).
    """
    lines = [
        "# cct migrate-cwds plan",
        f"# generated {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "  # UTC, like the ledger
        f"on agent root {cfg.agent_root}",
        "#",
        "# HUMAN DECISION rows come first. Nothing below is applied except the classes marked",
        "# APPLIED, and nothing is ever guessed: a row with no derivation has an empty target.",
        "#",
        "# SCOPE, so a reader can tell a missing row from a clean one: stored cwds UNDER the",
        "# agent root. A session whose cwd points somewhere else is not surveyed here, so a",
        "# launch that refuses for its own reasons can appear in no row below -- 49 of the 190",
        "# refusals on this host, all /tmp probe and test sessions (reviewer C4, 2026-11-10).",
        "#",
    ]
    for cls in CLASSES:
        rows = [c for c in changes if c.cls == cls]
        mark = "APPLIED by --apply" if cls in APPLIED else "REPORT ONLY"
        lines.append(f"#   {cls:22s} {len(rows):5d}  ({mark})")
    for cls in PLAN_ORDER:
        rows = [c for c in changes if c.cls == cls]
        if not rows:
            continue
        lines.append("")
        lines.append(f"## {cls}  ({len(rows)} row(s))")
        # The relocate-owned rows are per DIRECTORY, not per row: relocate takes the whole
        # directory and every mapping under it, so one command stands for all of its rows and
        # printing it once per row would read as more work than there is.
        seen: set[str] = set()
        for c in sorted(rows, key=lambda c: (-c.last_active, c.where, c.who)):
            who = f"{c.where}" if c.store == "mapping" else f"{c.where}#{c.who}"
            lines.append(
                f"{c.store:8s} {who}\tfleet={c.fleet or '-'}\tlast-active={_day(c.last_active)}"
                f"\told={c.old}\tproposed={c.new or '-'}\tblocked={c.skip or '-'}"
            )
            fix = FIX.get(cls, "")
            if not fix or not c.new:
                continue
            cmd = fix.format(old=c.old, new=c.new, where=c.where)
            if cmd in seen:
                continue
            seen.add(cmd)
            # THE CAVEAT TRAVELS WITH THE COMMAND. `skip` was printed on the console and
            # dropped from the artifact that actually travels to the owner, so this file shipped
            # `cct relocate <old> <new>` for directories whose target does not exist yet
            # (relocate refuses those on sight) and `cct repoint ... --apply`, a WRITE, for
            # evidence rows, without the words that make them evidence (reviewer C3).
            if c.skip:
                lines.append(f"\t# NOT RUNNABLE AS IT STANDS: {c.skip}")
            lines.append(f"\t# fix with: {cmd}")
    body = "\n".join(lines) + "\n"
    d = os.path.dirname(os.path.abspath(dest))
    if not os.path.isdir(d):
        raise usage(f"cct migrate-cwds: --out directory does not exist: {d}")
    with open(dest, "w", encoding="utf-8") as fh:
        fh.write(body)
    return os.path.abspath(dest)


def _cas(old: str, new: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """A `set_fields(merge=...)` that writes `new` ONLY if the record still says `old`.

    COMPARE-AND-SET, because this command runs against a LIVE store: the plan is a snapshot,
    and between the survey and the write a session can legitimately move its own cwd (`cct
    switch`, `cct branch --cwd`, a respawn). Passing `cwd=` as a plain field would overwrite
    whatever is there by then -- a migration stomping a running session's own choice. `merge`
    runs inside the record lock on the hydrated record, which is the only place the comparison
    is not itself racing.
    """

    def merge(prev: dict[str, Any]) -> dict[str, Any]:
        if str(prev.get("cwd") or "") != old:
            return {}  # someone else moved it meanwhile: their value wins, not the snapshot's
        return {"cwd": new}

    return merge


def _repoint_mapping(cfg: Config, name: str, old: str, new: str) -> dict[str, Any]:
    from . import dbmappings

    if dbmappings.enabled(cfg):
        return dbmappings.repoint(cfg, name, old, new)
    return mapping_mod.set_fields(cfg, name, journal_op="repoint", merge=_cas(old, new))


def _apply_mappings(
    cfg: Config, changes: list[Change], *, out: Any | None = None
) -> tuple[int, int]:
    """Rewrite each mapping's cwd through the journaled field write. (written, raced).

    One that cannot be written is named on `out` and counted in neither.
    """
    n = raced = 0
    for c in changes:
        now = mapping_mod.load_listing(cfg, c.where) or {}
        if str(now.get("cwd") or "") != c.old:
            raced += 1  # re-read before the write, so the common case never writes at all
            continue
        # `repoint` is the existing STORE_OP for "this mapping now points somewhere else", and
        # the post-image carries which field moved, so no new journal vocabulary is minted
        # during a rollback-sensitive deploy: an older binary replaying this journal applies the
        # post-image as it always did, where an unknown op would be read as an annotation and
        # the cwd silently dropped.
        try:
            rec = _repoint_mapping(cfg, c.where, c.old, c.new)
        except CctError as e:
            if not mapping_mod.refused_alone(cfg, e):
                raise
            raced += isinstance(e, NoMappingError)  # renamed or removed since the re-read
            print(f"  FAILED {c.where}: {e}", file=out or sys.stderr)
            continue
        if rec.get("cwd") != c.new:  # the compare-and-set declined, in either store
            raced += 1
        else:
            n += 1
    return n, raced


def _apply_registries(cfg: Config, changes: list[Change]) -> int:
    """Rewrite registry rows one FILE at a time, each under its own lock, each witnessed.

    BY AGENT KEY, never by the cwd string. The string this migration replaces is almost always
    one single value -- the bare agent root -- so collapsing a file's changes into
    `{old: new}` let ONE eligible row authorise the rewrite of every at-root row in the file,
    including the rows this command had just printed as HOLD for the owner, and let two rows with
    different fleets both take whichever org was collapsed last (reviewer C1).
    """
    by_file: dict[str, dict[str, tuple[str, str]]] = {}
    for c in changes:
        by_file.setdefault(c.where, {})[c.who] = (c.old, c.new)
    n = 0
    for reg, rewrites in sorted(by_file.items()):
        done = registry.repoint_cwds(reg, rewrites)
        if not done:
            continue
        n += len(done)
        # Witness-only: a registry row is not an identity record, so there is no post-image to
        # journal and nothing for the determinism compare to replay. The annotation is still
        # worth writing -- it is the only record that this command touched this file.
        journal.append_annotation(
            cfg,
            ANNOTATION_OP,
            "",
            file=reg,
            rows=[{"agent": k, "old": o, "new": w} for k, o, w in done],
        )
    return n


def run(cfg: Config, *, apply: bool = False, plan_out: str = "", out: Any | None = None) -> int:
    """`cct migrate-cwds [--apply] [--out <file>]`. Dry run is the default."""
    out = sys.stdout if out is None else out
    changes = plan(cfg)
    todo = [c for c in changes if _eligible(c)]
    held = [c for c in changes if not _eligible(c)]
    for c in todo:
        where = c.where if c.store == "mapping" else os.path.relpath(c.where, cfg.agent_root)
        who = f" {c.who}" if c.who else ""
        print(f"  {c.cls:19s} {c.store:8s} {where}{who}", file=out)
        print(f"      {c.old}  ->  {c.new}", file=out)
    for c in held:
        print(f"  HOLD {c.cls:19s} {c.store} {c.where} {c.who}: {c.skip}", file=out)
    if plan_out:
        print(f"cct migrate-cwds: plan written to {write_plan(cfg, changes, plan_out)}", file=out)
    for cls in CLASSES:
        rows = [c for c in changes if c.cls == cls]
        if not rows:
            print(f"cct migrate-cwds: {cls:19s} 0", file=out)
            continue
        nm = sum(1 for c in rows if c.store == "mapping")
        tail = f"({nm} mapping, {len(rows) - nm} registry)"
        print(f"cct migrate-cwds: {cls:19s} {len(rows):4d}  {tail}", file=out)
    nmap = sum(1 for c in todo if c.store == "mapping")
    nreg = len(todo) - nmap
    if not apply:
        print(
            f"cct migrate-cwds: {nmap} mapping + {nreg} registry rewrite(s), "
            f"{len(held)} held — dry run (use --apply)",
            file=out,
        )
        return 0
    did_m, raced = _apply_mappings(cfg, [c for c in todo if c.store == "mapping"], out=out)
    bad = nmap - did_m - raced
    did_r = _apply_registries(cfg, [c for c in todo if c.store == "registry"])
    race = f", {raced} moved by their own session meanwhile (left alone)" if raced else ""
    print(
        f"cct migrate-cwds: {did_m} mapping + {did_r} registry row(s) repointed, "
        f"{len(held)} held{race}{f', {bad} FAILED (named above)' if bad else ''}",
        file=out,
    )
    return EXIT_FAILED if bad else 0


def repoint(
    cfg: Config, name: str, target: str, *, apply: bool = False, out: Any | None = None
) -> int:
    """`cct repoint <name> <dir> [--apply]`: one session's recorded cwd, by hand but supported.

    RECORDS ONLY, and that is the whole difference from `cct relocate`. Relocate is for a tree
    that MOVED: it takes a directory, moves the Claude project directories with it, and kills
    and resumes every live member so nothing writes to the old path mid-move. This verb changes
    ONE session's record and touches nothing else -- no filesystem, no tmux -- so it is safe on
    a live session, which keeps the directory it was launched in until its next respawn. Reach
    for relocate when the directory is somewhere else now; reach for this when the directory
    never moved and the record was wrong, which is every session whose cwd is the agent root
    and so has no old->new pair to give relocate.

    The registry ROW is repointed alongside the mapping so the fleet view stops showing a path
    nothing will launch in; the row is NOT moved between registry files, because which registry
    a session belongs to is a fleet-membership question and not this command's.
    """
    out = sys.stdout if out is None else out
    m = mapping_mod.load_listing(cfg, name)
    if m is None:
        raise usage(f"cct repoint: no session named {name!r}")
    from . import headless

    # CALLS r2 finding 1: a pane-less identity has no working directory BY DESIGN (its body
    # is no pane), so a recorded cwd is not its fact to change.
    headless.refuse_verb(
        cfg, name, "repoint", "a pane-less identity has no working directory by design"
    )
    if not os.path.isabs(target):
        raise usage(f"cct repoint: refusing a relative path {target!r} — pass an absolute one")
    t = os.path.realpath(target.rstrip("/"))
    if not os.path.isdir(t):
        raise usage(f"cct repoint: {t} is not a directory")
    if _is_root(cfg, t):
        raise usage(
            f"cct repoint: {t} is the agent root, which holds only org folders — "
            f"name the org folder or the project directory the work belongs in"
        )
    if not os.access(t, os.W_OK):
        raise failed(f"cct repoint: {t} is not writable — a session cannot work there")
    old = str(m.get("cwd") or "")
    if old == t:
        print(f"cct repoint: {name} already records {t} — nothing to do", file=out)
        return 0
    print(f"  mapping  {name}\n      {old or '(none)'}  ->  {t}", file=out)
    rows = [
        (reg, c.who) for reg in registry.all_paths(cfg) for c in _rows_matching(reg, name, m, old)
    ]
    for reg, who in rows:
        print(f"  registry {os.path.relpath(reg, cfg.agent_root)} {who}", file=out)
    if not apply:
        print("cct repoint: dry run (use --apply)", file=out)
        return 0
    rec = _repoint_mapping(cfg, name, old, t)
    if str(rec.get("cwd") or "") != t:
        # The CAS declined: the session moved itself between the read above and the lock. Saying
        # "now records t" here would be a claim about a value that is not in the store.
        raise failed(
            f"cct repoint: {name} moved to {str(rec.get('cwd') or '')!r} while this ran — "
            f"nothing was changed. Re-run to repoint from there."
        )
    written = 0
    for reg in sorted({r for r, _ in rows}):
        # The rows PRINTED above, by key, and nothing else: `_rows_matching` already selected
        # this session's rows, and keying the write on the shared cwd string threw that
        # selection away -- one console line, two rows written, the second another session's
        # (reviewer C1). 13 registry files on this host hold 2+ rows at the bare root.
        done = registry.repoint_cwds(reg, {who: (old, t) for r, who in rows if r == reg})
        written += len(done)
        if done:
            journal.append_annotation(
                cfg,
                ANNOTATION_OP,
                str(m.get("cct_uuid") or ""),
                file=reg,
                rows=[{"agent": k, "old": o, "new": w} for k, o, w in done],
            )
    print(
        f"cct repoint: {name} now records {t} ({written} registry row(s) too). "
        f"A running pane keeps its old cwd until it is respawned.",
        file=out,
    )
    return 0


def _rows_matching(reg: str, name: str, m: dict[str, Any], old: str) -> list[Change]:
    """The rows in ONE registry file that are THIS session and carry the cwd being replaced."""
    d = registry.load_path(reg) or {}
    uuid = str(m.get("uuid") or "")
    out: list[Change] = []
    for key, row in sorted(registry.rows(d, reg).items()):
        if str(row.get("name") or "") != name and (not uuid or str(key) != uuid):
            continue
        if str(row.get("cwd") or "") != old:
            continue
        out.append(Change("registry", reg, str(key), old, "", "relocate-owned"))
    return out
