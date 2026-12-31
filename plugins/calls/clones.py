"""A voice clone's identity: `cct calls adopt --of <master>`, the human's Call press on a master.

The clone is a pane-less identity `<master>-voice` in its master's fleet and project, with no role.
It is bound to the master's session id, not to the name: `identity.jsonl` in its folder
(`<CCT_DIR>/calls-clones/<clone>/`) holds one row per binding, the last one holds, and no row is
ever changed. `check` compares it at every use.

Who may have a clone: a stored role of master, manager, lead or co-manager, or the tag
`role-researcher`. A private, unknown or unfit name gets one same answer.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from cct import headless, isolation, names, orgs, privacy, registry, roles
from cct import mapping as mapping_mod
from cct.errors import EXIT_BLOCKED, CctError
from cct.resolve import World

from . import summary

if TYPE_CHECKING:
    from cct.config import Config

ROLES = ("master", "manager", "lead", "co-manager")
TAG = roles.tag_of("researcher")
NOBODY = "cct calls: no agent of that name here can be called"
CHANGED = "cct calls: the master changed since the last call: press again"


def master_of(cfg: Config, name: str) -> tuple[str, str, str]:
    """(fleet, project, session id) of a master that can be called; else the one refusal."""
    try:
        fleet, ident = summary._master(cfg, name)  # noqa: SLF001 -- the one test of who has a clone
    except CctError:
        raise CctError(NOBODY, EXIT_BLOCKED) from None
    m = mapping_mod.load_listing(cfg, name) or {}
    project = str(m.get("project") or "")
    fits = m.get("role") in ROLES or TAG in (m.get("tags") or [])
    if not fits or not project or orgs.org_of_fleet(cfg, fleet) is None:
        raise CctError(NOBODY, EXIT_BLOCKED)
    return fleet, project, ident


def _file(cfg: Config, clone: str) -> str:
    master = clone.removesuffix(summary.SUFFIX)
    return summary.path(cfg, master).removesuffix("summary.jsonl") + "identity.jsonl"


def binding(cfg: Config, clone: str) -> dict[str, Any] | None:
    """The binding that holds: the last sound row, or None."""
    held = None
    for line in summary.lines(_file(cfg, clone)):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict) and row.get("master") and isinstance(row.get("fleet"), str):
            held = row
    return held


def _bound(cfg: Config, clone: str) -> dict[str, Any] | None:
    """The binding of a registered clone; None when the name is no clone."""
    if not clone.endswith(summary.SUFFIX) or not headless.is_headless_name(cfg, clone):
        return None
    return binding(cfg, clone)


def check(cfg: Config, clone: str) -> str:
    """The master a call on `clone` is for; refused when anything no longer holds."""
    held = _bound(cfg, clone)
    if held is None or privacy.is_private(cfg, clone):
        raise CctError(NOBODY, EXIT_BLOCKED)
    master = clone.removesuffix(summary.SUFFIX)
    fleet, _project, ident = master_of(cfg, master)
    if (ident, fleet) != (held["master"], held["fleet"]):
        raise CctError(CHANGED, EXIT_BLOCKED)
    return master


def _bind(cfg: Config, clone: str, fleet: str, ident: str, who: str) -> None:
    row = {"ts": int(time.time()), "fleet": fleet, "master": ident, **isolation.who_fields(who)}
    summary._append(_file(cfg, clone), row)  # noqa: SLF001 -- the one writer of this folder


def _audit(cfg: Config, clone: str, who: str, verdict: str, to: dict[str, str]) -> None:
    isolation._audit(  # noqa: SLF001 -- the one shared audit file
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": f"headless/{clone}",
            "verb": "calls-adopt",
            "to": to,
            **isolation.who_fields(who),
            "verdict": verdict,
        },
    )


def _taken(clone: str) -> CctError:
    return CctError(f"cct calls: nothing changed; the name {clone} is taken", EXIT_BLOCKED)


def adopt(cfg: Config, master: str, proof: str | None) -> int:
    """Register the clone of `master`, or find it as it was; the human only.

    A master that has a new session since the last time is bound anew, and this press is refused
    once, so the human hears of it.
    """
    names.validate_name(master, what="master name")
    clone = master + summary.SUFFIX
    names.validate_name(clone, what="clone name")
    who = isolation.not_human_typed(cfg, proof)
    if who:
        _audit(cfg, clone, who, "refused", {})
        raise CctError(
            "cct calls: only the human's Call press may make a voice clone", EXIT_BLOCKED
        )
    fleet, project, ident = master_of(cfg, master)
    to = {"clone_of": master, "project": project, "fleet": fleet}
    archived = mapping_mod.load_archived(cfg, clone)
    if headless.is_headless(archived):
        raise CctError(
            f"cct calls: {clone} was archived: use cct unarchive at the terminal", EXIT_BLOCKED
        )
    if mapping_mod.load(cfg, clone) is not None:
        held = _bound(cfg, clone)
        if held is None or privacy.is_private(cfg, clone):
            raise _taken(clone)
        if held["master"] != ident or held["fleet"] != fleet:
            _bind(cfg, clone, fleet, ident, who)
            _audit(cfg, clone, who, "rebound", to)
        if held["master"] != ident:
            raise CctError(CHANGED, EXIT_BLOCKED)
        return 0
    if archived is not None or clone in registry.all_agent_names(cfg) or World(cfg).has_live(clone):
        raise _taken(clone)
    verdict = "failed"
    try:
        _bind(cfg, clone, fleet, ident, who)  # before the name: a clone always has its binding
        headless.register(
            cfg, clone, desc=f"voice clone of {master}", project=project, fleet=fleet, who=who
        )
        verdict = "ok"
    finally:
        _audit(cfg, clone, who, verdict, to)
    print(f"cct calls: {clone} is registered, in fleet {fleet}")
    return 0
