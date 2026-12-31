"""No agent without a fleet and an org (hard rule): the spawn guard and the audit.

`CCT_REQUIRE_FLEET` (default OFF; ships dark, flips to ON once proven) makes a FRESH spawn settle
its fleet before anything launches:

    explicit --fleet  >  the name's own history  >  the SPAWNER's fleet (established identity)
    >  derived from the cwd (~/Agent/<org>/<project>) + the org's fleets  >  REFUSE (+ hint)

and the fleet it settles on must belong to an org (`cct org add-fleet`): an unknown fleet is
refused with that hint. A RESUME never gains a requirement: an old fleetless agent still comes
back, and `cct ls --no-fleet` / `cct set-fleet` are how it gets fixed.

Derivation is deliberately modest: the org comes from the cwd's org folder; within that org the
fleet is the one whose name the agent's name equals or starts with (`demo-master` -> `demo`,
longest wins), else the org's ONLY fleet. Anything else is a refusal that lists the org's fleets,
because a guessed fleet is the exact mislabel this rule exists to end.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from . import mapping, names, orgs
from .errors import usage

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "audit",
    "bench_fleet",
    "derive_fleet",
    "enabled",
    "fleets_of_org",
    "org_of_cwd",
    "relabel",
    "settle",
]

_ON = frozenset({"1", "on", "true", "yes"})


def enabled(cfg: Config) -> bool:
    """CCT_REQUIRE_FLEET: off unless set to 1/on/true/yes."""
    return (cfg.env.get("CCT_REQUIRE_FLEET") or "").strip().lower() in _ON


def _rows(cfg: Config) -> list[dict[str, Any]]:
    try:
        doc, _facts = orgs.registry_doc(cfg)
    except Exception:  # noqa: BLE001 - an unreadable registry means "unknown", never a crash
        return []
    return [r for r in doc.get("orgs", []) if isinstance(r, dict) and isinstance(r.get("org"), str)]


def fleets_of_org(cfg: Config, org: str) -> list[str]:
    """The fleets registered under `org`, in registry order."""
    for r in _rows(cfg):
        if r["org"] == org:
            return [str(f) for f in (r.get("fleets") or [])]
    return []


def org_of_cwd(cfg: Config, cwd: str) -> str | None:
    """The org whose folder holds `cwd` (`<agent_root>/<folder>/...`), or None."""
    if not cwd:
        return None
    try:
        rel = os.path.relpath(os.path.realpath(cwd), os.path.realpath(cfg.agent_root))
    except ValueError:
        return None
    first = rel.split(os.sep)[0]
    if first in ("", ".", ".."):
        return None
    return orgs.resolve_org(cfg, first) if first in orgs.folders(cfg) else None


def derive_fleet(cfg: Config, name: str, cwd: str) -> tuple[str, str | None, list[str]]:
    """(fleet or "", the cwd's org or None, that org's fleets): fleet only when it is certain."""
    org = org_of_cwd(cfg, cwd)
    fleets = fleets_of_org(cfg, org) if org else []
    slug = names.slug(name)
    hits = [f for f in fleets if slug == f or slug.startswith(f + "-")]
    if hits:
        return max(hits, key=len), org, fleets
    if len(fleets) == 1:
        return fleets[0], org, fleets
    return "", org, fleets


def settle(cfg: Config, name: str, fleet: str, cwd: str) -> str:
    """The fleet a fresh spawn of `name` in `cwd` gets, or a usage refusal with the fix."""
    if fleet:
        org, note = orgs.after_pull(cfg, lambda: orgs.org_of_fleet(cfg, fleet))
        if org:
            return fleet
        _gap, fix = orgs.folder_gap(cfg, fleet=fleet)  # the ONE place that words this advice
        raise usage(
            f"cct: fleet '{fleet}' belongs to no org — register it first: "
            f"`{fix}` (CCT_REQUIRE_FLEET){note}"
        )
    _found, note = orgs.after_pull(cfg, lambda: derive_fleet(cfg, name, cwd)[0])
    derived, org, fleets = derive_fleet(cfg, name, cwd)
    if derived:
        return derived
    where = (
        f"org '{org}' has fleets: {', '.join(fleets) or '(none yet)'}"
        if org
        else f"{cwd or 'this cwd'} is not inside an org folder (see `cct org ls`)"
    )
    _gap, fix = orgs.folder_gap(cfg, fleet="<fleet>")  # the placeholder names no org: add-fleet
    raise usage(
        f"cct: '{name}' needs a fleet and an org — pass --fleet <fleet> ({where}); "
        f"a new fleet: `{fix}` (CCT_REQUIRE_FLEET){note}"
    )


def audit(cfg: Config) -> list[dict[str, str]]:
    """Every non-archived agent with no fleet, or a fleet no org owns.

    Covers this host's mappings and other hosts' agents (from the replica). Rows are
    `{name, host, fleet, reason, parent}` (parent = the branch parent when the mapping has one),
    sorted by name.
    """
    from . import remotels

    out: list[dict[str, str]] = []
    listing = mapping.load_all_listing(cfg)
    for n in sorted(listing):
        m = listing[n]
        if mapping.is_archived(m):
            continue
        out.append(
            _row(cfg, n, cfg.host_label, str(m.get("fleet") or ""), str(m.get("parent") or ""))
        )
    out.extend(_row(cfg, e["name"], e["host"], e["fleet"], "") for e in remotels.remote_agents(cfg))
    return sorted((r for r in out if r["reason"]), key=lambda r: (r["name"], r["host"]))


def _row(cfg: Config, name: str, host: str, fleet: str, parent: str) -> dict[str, str]:
    if not fleet:
        reason = "no fleet"
    elif not orgs.org_of_fleet(cfg, fleet):
        reason = f"fleet '{fleet}' has no org"
    else:
        reason = ""
    return {"name": name, "host": host, "fleet": fleet, "reason": reason, "parent": parent}


def relabel(cfg: Config, world: Any, name: str, fleet: str) -> str:
    """`cct set-fleet <name> <fleet>` on THIS host: set the mapping's fleet (DB or file) + the pill.

    The fleet must belong to an org (the same rule as a spawn). Works for live and dormant
    agents; returns a one-line result.
    """
    m = mapping.load(cfg, name)
    if not m:
        raise usage(f"cct set-fleet: no saved agent '{name}' on this host")
    from . import headless

    # CALLS r2 finding 1: the mapping's fleet field is what broadcast/who target, so moving
    # a kind=call identity deroutes a fleet's replies to it (and into a private fleet would
    # gag its own sends). Its fleet is fixed at registration; the human archives and
    # re-registers to change it.
    headless.refuse_verb(
        cfg,
        name,
        "set-fleet",
        "its fleet is fixed at registration — the human archives and re-registers it to change it",
    )
    fleet = names.slug(fleet)
    org = orgs.org_of_fleet(cfg, fleet)
    if not org:
        _gap, fix = orgs.folder_gap(cfg, fleet=fleet)
        raise usage(
            f"cct set-fleet: fleet '{fleet}' belongs to no org — register it first: `{fix}`"
        )
    old = str(m.get("fleet") or "")
    if old == fleet:
        return f"cct set-fleet: {name} is already in fleet '{fleet}' (org {org})"
    from . import membership

    membership.check_agent(cfg, "cct set-fleet", name, old, fleet)
    mapping.set_fields(cfg, name, fleet=fleet)
    if world.has_live(name):
        world.tmux.set_option(name, "@fleet", fleet)
        world.tmux.set_option(name, "@org", org)
    return f"cct set-fleet: {name}: fleet '{old or '-'}' -> '{fleet}' (org {org})"


def bench_fleet(cfg: Config, parent: str) -> str:
    """`--bench`: the ONE bench sub-fleet of `parent`, else a refusal (never a guess)."""
    if not parent:
        raise usage("cct: --bench needs the fleet to hang the bench job on: pass --fleet <parent>")
    _found, note = orgs.after_pull(cfg, lambda: orgs.bench_subfleets(cfg, parent))
    benches = orgs.bench_subfleets(cfg, parent)
    if len(benches) == 1:
        return benches[0]
    have = ", ".join(benches) or "none"
    _gap, add = orgs.folder_gap(cfg, fleet="<fleet>")  # the ONE place that words add-fleet
    raise usage(
        f"cct: --bench needs exactly one bench sub-fleet under '{parent}' (found: {have}); "
        f"create one: `{add} --parent {parent} --kind bench`, or pass --fleet <sub-fleet>{note}"
    )
