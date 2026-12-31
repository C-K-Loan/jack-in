"""Leaving a protected scope, or joining a private fleet, is the human's: the one check.

Privacy (`cct org set-private`), the box (`set-isolation`, `set-runner`), a container's egress
(`set-net`), the vendor command sandbox (`set-sandbox`) and resource limits (`set-limits`) are
settings ROWS, looked up through `agent -> fleet -> org`. Those rows are human-only to loosen, so a
change of the lookup itself
(another fleet for an agent, another org or folder for a fleet, another name for a fleet or agent)
that ends the protection is judged the same way: here, through `isolation.gate`, with its audit
row. Moving an agent INTO a private fleet is judged too: a member may read that fleet's text. Moving
into a box stays free, and so does every move on a host where nothing is protected (no row is even
resolved then). While the list of private fleets is lost, each fleet counts as private, so an agent
moves into none.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from . import (
    containerrunner,
    egressbroker,
    isolation,
    limits,
    names,
    orgs,
    privacy,
    sandbox,
    settings,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .config import Config

__all__ = [
    "check_add_fleet",
    "check_agent",
    "check_ops",
    "check_rename_fleet",
    "leaves",
    "protected",
]

Place = tuple[str, str, str]  # (org or "", fleet or "", agent or "")


def _anything_protected(cfg: Config) -> bool:
    return bool(
        privacy.private_fleets(cfg)
        or privacy.undecided(cfg)  # the list is lost: any fleet may be a private one
        or (cfg.env.get("CCT_SANDBOX_ORGS") or "").strip()
        or containerrunner._any_container(cfg)  # noqa: SLF001 -- the one "is any box set" scan
        or sandbox.any_on(cfg)
        or any(map(_limits_row, settings.rows(cfg)))  # unreadable settings RAISE: not "no row"
    )


def _limits_row(row: dict[str, Any]) -> bool:
    """A limits row of an org or a fleet that says anything, a damaged one included."""
    return (
        row["scope_kind"] in ("org", "fleet")
        and row["key"] == limits.SETTING_KEY
        and row.get("value") != {}
    )


def _has_limits_row(cfg: Config, org: str, fleet: str) -> bool:
    at = (("org", org), ("fleet", fleet))
    return any(
        _limits_row(row) and (row["scope_kind"], row["scope"]) in at for row in settings.rows(cfg)
    )


def _org(cfg: Config, fleet: str) -> str:
    """The fleet's org ('' = in none). An unreadable registry RAISES: unknown is not "no org"."""
    if not fleet:
        return ""
    orgs.registry_doc(cfg)
    return orgs.org_of_fleet(cfg, fleet) or ""


def _boxed(cfg: Config, store: isolation.Store, at: Place) -> bool:
    return (
        isolation.resolve(cfg, store, *at)["state"] == "on"
        or containerrunner.effective(cfg, at[0], at[1]) == "container"
    )


def _cwd_org(cfg: Config, name: str) -> str:
    """The org a launch of `name` takes from its folder when its fleet is in none."""
    from . import mapping

    m = (mapping.load(cfg, name) if name else None) or {}
    return containerrunner._org_of_cwd(cfg, str(m.get("cwd") or ""))  # noqa: SLF001


def _orgs_of(cfg: Config, old: Place, new: Place) -> tuple[str, str]:
    """The orgs whose rows hold at `old` and at `new`.

    An agent whose fleet is in no org gets the rows of the org folder it runs in, so that org is
    what it leaves. Leaving an org for none never counts on the folder: the next launch may run
    anywhere.
    """
    here = "" if old[0] else _cwd_org(cfg, old[2])
    return old[0] or here, new[0] or here


def _held(own: dict[str, Any], org_level: dict[str, Any]) -> dict[str, float]:
    """What holds an agent: its fleet's slice is a CHILD of the org's, so both caps apply."""
    return {k: min(own.get(k, math.inf), org_level.get(k, math.inf)) for k in limits.KEYS}


def _raised_limits(
    cfg: Config, old: Place, new: Place, carried: dict[str, Any] | None = None
) -> list[str]:
    """The resource limits that are higher, or gone, at `new` (an absent limit is unbounded).

    Judged only where `old` has a row of its own: leaving the defaults for a roomier row is free.
    `carried` = the fleet's limits row a rename writes under `new`.
    """
    was, to = _orgs_of(cfg, old, new)
    if ((was, old[1]) == (to, new[1]) and not carried) or not _has_limits_row(cfg, was, old[1]):
        return []
    damaged = limits._damaged  # noqa: SLF001 -- the one test of a row `set-limits` never writes
    if (was != to and damaged(cfg, "org", was)) or (
        old[1] != new[1] and not carried and damaged(cfg, "fleet", old[1])
    ):
        return ["leaves a damaged limits row"]
    total = limits.mem_total()
    before = limits.effective(cfg, was, old[1], total)
    after = limits.effective(cfg, to, new[1], total)
    if carried and not limits._damaged_value(carried):  # noqa: SLF001
        after |= limits._resolve(carried, total)  # noqa: SLF001
    before_held = _held(before, limits.effective(cfg, was, "", total))
    after_held = _held(after, limits.effective(cfg, to, "", total))
    up = [
        k
        for k in limits.KEYS  # the setting (a container takes it) and the slices
        if after.get(k, math.inf) > before.get(k, math.inf) or after_held[k] > before_held[k]
    ]
    return [f"raises its resource limits ({', '.join(up)})"] if up else []


def _unsandboxes(
    cfg: Config, old: Place, new: Place, row: dict[str, Any] | None = None
) -> list[str]:
    """What going from `old` to `new` lets a sandboxed agent's COMMANDS do that they could not.

    `row` = the fleet row a rename carries to `new`. Which orgs count: `_orgs_of`.
    """
    was, to = _orgs_of(cfg, old, new)
    before = sandbox.effective(cfg, was, old[1])
    after = {**sandbox.effective(cfg, to, new[1]), **(row or {})}
    out = sandbox.loosens(before, after)
    folder = orgs.folder_of(cfg, to) if to != was else None
    if folder and before.get("mode") == after.get("mode") == "on":
        out.append(f"lets its sandboxed commands write the folder of org {to}")
    return out


def leaves(
    cfg: Config,
    store: isolation.Store,
    old: Place,
    new: Place,
    row: dict[str, Any] | None = None,
    limit_row: dict[str, Any] | None = None,
) -> list[str]:
    """Why going from `old` to `new` is the human's to decide (empty = it is free)."""
    out = []
    if old[1] != new[1] and privacy.is_private_fleet(cfg, new[1]):
        out.append(f"puts it in the private fleet {new[1]} (it could read that fleet's text)")
    stays = privacy.is_private_fleet(cfg, new[1]) or (  # a name not in the registry yet, too
        bool(new[0]) and isolation.resolve(cfg, store, *new)["state"] == "on"
    )
    if privacy.is_private_fleet(cfg, old[1]) and not stays:
        out.append(f"takes it out of the private fleet {old[1]} (its text becomes readable)")
    was, now = isolation.resolve(cfg, store, *old), isolation.resolve(cfg, store, *new)
    if was["state"] == "on":
        if now["cell"] != was["cell"]:
            out.append(f"takes it out of the cell {was['cell']}")
        else:
            out += isolation.loosens(was, now)
    elif containerrunner.effective(cfg, *old[:2]) == "container":
        if containerrunner.effective(cfg, *new[:2]) != "container":
            out.append("takes it out of the container (it would start on the host)")
        else:
            net = [egressbroker.effective(cfg, *at[:2]) for at in (old, new)]
            out += isolation.net_loosens(*net) if net[0] != net[1] else []
    out += _unsandboxes(cfg, old, new, row)
    return out + _raised_limits(cfg, old, new, limit_row)


def protected(cfg: Config, name: str, fleet: str) -> bool:
    """Is agent `name`, in `fleet`, in a private fleet, cell, container, sandbox or limits row?"""
    if not fleet or not _anything_protected(cfg):
        return False
    at = (_org(cfg, fleet), fleet, name)
    return (
        privacy.is_private_fleet(cfg, fleet)
        or sandbox.enabled(cfg, at[0], fleet)
        or _boxed(cfg, isolation.load(cfg), at)
        or _has_limits_row(cfg, at[0], fleet)
    )


def _gate(cfg: Config, cmd: str, label: str, to: Any, found: Iterable[str]) -> None:
    reasons = list(dict.fromkeys(found))
    if reasons:
        isolation.gate(cfg, label, cmd.removeprefix("cct "), to, reasons, cmd=cmd)


def check_agent(cfg: Config, cmd: str, name: str, old: str, new: str, new_name: str = "") -> None:
    """Refuse an agent moving `name` from fleet `old` ('' = none) to `new`, or to `new_name`."""
    if (old == new and not new_name) or not _anything_protected(cfg):
        return
    was = (_org(cfg, old), old, name)
    now = (_org(cfg, new), new, new_name or name)
    label = "/".join(p for p in was if p)
    found = leaves(cfg, isolation.load(cfg), was, now)
    _gate(cfg, cmd, label, {"fleet": new, "agent": now[2]}, found)


def check_key(cfg: Config, name: str, fleet: str, owner: str, caller: str) -> None:
    """Refuse an agent of `fleet` the opencode key of the private fleet `owner`.

    The key pays for and opens that fleet's provider account, so whoever may spawn into the fleet
    may use it: its own agents (`caller`, the proven caller's fleet) and the human.
    """
    if caller == owner or not privacy.is_private_fleet(cfg, owner):
        return
    where = f"put a key for its own fleet in {fleet}.key" if fleet else "give it a fleet"
    isolation.gate(
        cfg, "/".join(p for p in (_org(cfg, fleet), fleet, name) if p), f"{name} --engine opencode",
        {"key_of": owner},
        [f"gives it the opencode key of the private fleet {owner} ({where} instead)"],
        cmd=f"cct {name} --engine opencode",
    )  # fmt: skip


def _agents(store: isolation.Store, fleet: str) -> list[str]:
    """'' (the fleet itself) and every agent of `fleet` with an isolation row of its own."""
    prefix = isolation.agent_key("")
    rows = (key for kind, scope, key in store if kind == "fleet" and scope == fleet)
    return ["", *sorted(key[len(prefix) :] for key in rows if key.startswith(prefix))]


def _members(cfg: Config, fleet: str) -> list[str]:
    from . import mapping

    return [n for n, m in mapping.load_all_listing(cfg).items() if m.get("fleet") == fleet]


def check_rename_fleet(
    cfg: Config, old: str, new: str, renames: dict[str, str], carry: bool
) -> None:
    """`cct rename-fleet` of a protected fleet is the human's: judged as if its rows stayed behind.

    They do go along (`fleetcarry.protect`, after this check), but an agent gets no say in it. Only
    the rows of the command sandbox (`sandbox.carry`) and of the limits are judged as carried: for
    the members, and for whoever is in fleet `new` already. `renames` maps every member to its new
    name; `carry` = the new fleet inherits the old one's org.
    """
    if old == new or not _anything_protected(cfg):
        return
    org = _org(cfg, old)
    to = _org(cfg, new) or (org if carry else "")
    store, row = isolation.load(cfg), sandbox.carried(cfg, old, new)
    limit_row = _carried_limits(cfg, old, new)
    found = [
        why
        for a, b in {"": "", **renames}.items()
        for why in leaves(cfg, store, (org, old, a), (to, new, b), row, limit_row)
    ]
    found += _unsandboxes(cfg, (to, new, ""), (to, new, ""), row)
    found += _raised_limits(cfg, (to, new, ""), (to, new, ""), limit_row)
    label = f"{org}/{old}" if org else old
    _gate(cfg, "cct rename-fleet", label, {"fleet": new}, found)


def _carried_limits(cfg: Config, old: str, new: str) -> dict[str, Any]:
    """`old`'s limits row as `fleetcarry` writes it to `new`: only when `new` has none."""
    rows = {
        row["scope"]: row["value"]
        for row in settings.rows(cfg)
        if row["scope_kind"] == "fleet" and _limits_row(row)
    }
    return {} if new in rows else rows.get(old) or {}


def check_add_fleet(cfg: Config, cmd: str, org: str, fleet: str) -> None:
    """A fleet joining `org` through `orgs.add_fleet` (the verb, `register --org`)."""
    check_ops(cfg, cmd, [{"op": "add-fleet", "args": {"org": org, "fleet": names.slug(fleet)}}])


def _privacy_move(cfg: Config, store: isolation.Store, fleet: str, org: str, to: str) -> list[str]:
    """Does moving an EXISTING fleet from `org` to `to` make it private, or open its text?"""
    if not org and not _members(cfg, fleet):
        return []  # a new fleet hides nobody
    on = bool(to) and isolation.resolve(cfg, store, to, fleet)["state"] == "on"
    was = privacy.is_private_fleet(cfg, fleet)
    if on and not was:
        return privacy.move_reasons(frozenset({fleet}), frozenset())
    boxed = bool(org) and isolation.resolve(cfg, store, org, fleet)["state"] == "on"
    stays = fleet in privacy.stored_private(cfg)
    return (
        privacy.move_reasons(frozenset(), frozenset({fleet}))
        if boxed and not on and not stays
        else []
    )


def check_ops(cfg: Config, cmd: str, ops: list[dict[str, Any]]) -> None:
    """The org-registry ops of one write, judged by where each fleet ENDS UP."""
    if not _anything_protected(cfg):
        return
    orgs.registry_doc(cfg)  # unreadable: refuse here, never judge a fleet as "in no org"
    store = isolation.load(cfg)
    ends: dict[str, str] = {}
    for op in ops:
        a = op["args"]
        if op["op"] in ("move-fleet", "add-fleet"):
            ends[str(a["fleet"])] = orgs.resolve_org(cfg, str(a["org"])) or str(a["org"])
        elif op["op"] == "remove-fleet":
            ends[str(a["fleet"])] = ""
        elif op["op"] == "set-folder":
            _check_folder(cfg, cmd, store, str(a["org"]), str(a["folder"]))
    for fleet, to in ends.items():
        org = _org(cfg, fleet)
        if org == to:
            continue
        moved = _privacy_move(cfg, store, fleet, org, to)
        if org:
            found = [
                why
                for a in _agents(store, fleet)
                for why in leaves(cfg, store, (org, fleet, a), (to, fleet, a))
            ]
        else:  # a fleet in no org has no box to leave, only a command sandbox and limits
            found = [
                why
                for a in ["", *_members(cfg, fleet)]
                for judge in (_unsandboxes, _raised_limits)
                for why in judge(cfg, (org, fleet, a), (to, fleet, a))
            ]
        _gate(cfg, cmd, f"{org}/{fleet}" if org else fleet, {"org": to}, moved + found)


def _check_folder(cfg: Config, cmd: str, store: isolation.Store, raw: str, folder: str) -> None:
    """An org's folder is what its boxes mount, part of every cell's name, and puts agents in it."""
    org = orgs.resolve_org(cfg, raw)
    if org is None or orgs.folder_of(cfg, org) == folder:
        return
    doc, _facts = orgs.registry_doc(cfg)
    rows = (r for r in doc["orgs"] if isinstance(r, dict))
    fleets = next(r.get("fleets") or [] for r in rows if r.get("org") == org)
    places = [(org, "", ""), *((org, f, a) for f in fleets for a in _agents(store, f))]
    why = []
    if any(_boxed(cfg, store, at) or sandbox.enabled(cfg, *at[:2]) for at in places):
        why.append("changes the folder its boxes can reach")
    if _has_limits_row(cfg, org, ""):
        why.append("takes its resource limits off the agents that are in it by their folder")
    if why:
        isolation.gate(cfg, org, cmd.removeprefix("cct "), {"folder": folder}, why, cmd=cmd)
