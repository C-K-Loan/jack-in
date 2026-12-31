"""`cct rename-fleet` carries the pieces a retag does not: tmux `@fleet`, the report card, the org.

`rename-fleet` retags registries and mappings. Three things stayed behind (cct-master 12-04):
a pane whose `@fleet` option still read the old name, the old fleet report card (an orphan under
the old fleet and manager), and the org membership. Each step is best effort and reported; none
deletes history (the old card moves to `<fleet_report_dir>/renamed/`). `CCT_RENAME_CARRY=off`
switches the whole carry off.

What the human set to PROTECT the fleet is not best effort (`plan` / `Plan.apply`, run before any
member is renamed, whatever that switch says): its box, runner, limits, egress, private and backup
rows go to the new name in one write and the new name joins the org, or the rename is refused. The
command sandbox's row follows in `sandbox.carry`, also before any member. The old name keeps its
rows, and its place in the org while anyone carries it (a pane-less member, an agent on another
host): nobody is unprotected at any point.
"""

from __future__ import annotations

import os
import pwd
import typing
from typing import TYPE_CHECKING, Any, NamedTuple

from . import (
    backupflag,
    db,
    dbq,
    dbsmall,
    fleetreport,
    isolation,
    orgs,
    privacy,
    privdirs,
    sandbox,
    settings,
)
from .errors import failed
from .jsonio import locked, read_json, write_json_atomic
from .tmuxctl import pane_target

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = ["Plan", "carry", "enabled", "plan", "protect"]


def enabled(cfg: Config) -> bool:
    """Is the carry on (it is, unless `CCT_RENAME_CARRY=off`)?"""
    return (cfg.env.get("CCT_RENAME_CARRY") or "").strip().lower() != "off"


def retag_panes(world: World, old: str, new: str) -> list[str]:
    """Every live session whose `@fleet` option reads `old` (set by hand or not) gets `new`."""
    done = []
    for name in world.tmux.list_session_names():
        r = world.tmux.run("show-options", "-qv", "-t", pane_target(name), "@fleet")
        if r.returncode == 0 and r.stdout.strip() == old:
            world.tmux.set_option(name, "@fleet", new)
            done.append(name)
    return done


def move_card(cfg: Config, old: str, new: str, renames: dict[str, str]) -> str:
    """Move `<old>.json` to `<new>.json` (fleet and manager retagged); a note of what happened."""
    if db.enabled(cfg, "fleet_reports"):
        return "report card: DB mode, the primary owns it (not moved)"
    src, dst = fleetreport.report_path(cfg, old), fleetreport.report_path(cfg, new)
    with locked(src):
        rep = read_json(src)
        if not isinstance(rep, dict):
            return "report card: none to move"
        if os.path.exists(dst):
            return f"report card: {new}.json already exists, {old}.json left in place"
        rep["fleet"] = new
        rep["manager"] = renames.get(str(rep.get("manager") or ""), rep.get("manager"))
        by = str(rep.pop("updated_by", "") or "")
        by = renames.get(by, by)
        if by and by != rep["manager"]:
            rep["updated_by"] = by
        write_json_atomic(dst, rep, indent=2)
        keep = os.path.join(cfg.fleet_report_dir, "renamed")
        privdirs.makedirs(keep)
        os.replace(src, os.path.join(keep, f"{old}.json"))
    return f"report card: {old}.json -> {new}.json (the old card kept in renamed/)"


def _org_ops(
    cfg: Config, org: str, old: str, new: str, *, add: bool, drop: bool
) -> list[dict[str, Any]]:
    who = dbq.writer_label(cfg)
    ops = []
    if drop:
        ops.append(db.make_op(cfg, "orgs", "remove-fleet", {"fleet": old}, writer=who))
    if add:
        ops.append(db.make_op(cfg, "orgs", "add-fleet", {"org": org, "fleet": new}, writer=who))
    return ops


def _write_org(cfg: Config, org: str, old: str, new: str, *, add: bool, drop: bool) -> None:
    """Add `new` where `old` is in the org registry, take `old` out, or both, in one write."""
    if db.enabled(cfg, "orgs"):
        ops = _org_ops(cfg, org, old, new, add=add, drop=drop)
        # raises when this host's replica does not show the write: it would still read `new` as in
        # no org, and start its agents without the org's box
        dbsmall.refresh(cfg, orgs.write_ops(cfg, "org rename-fleet", ops, atomic=True))
        return
    p = orgs.path(cfg)
    with locked(p):
        data: dict[str, Any] = orgs._read_registry(p)  # noqa: SLF001
        for row in data["orgs"]:
            fl = row.get("fleets") if isinstance(row, dict) else None
            if isinstance(fl, list) and old in fl:
                fl[fl.index(old)] = [*([] if drop else [old]), *([new] if add else [])]
                row["fleets"] = [f for x in fl for f in (x if isinstance(x, list) else [x])]
        write_json_atomic(p, data, indent=2)


def move_org(cfg: Config, old: str, new: str, *, added: bool = False) -> str:
    """Put `new` where `old` was in the org registry (`added`: it is there, only `old` goes)."""
    org = orgs._org_of_fleet(cfg, old)  # noqa: SLF001 — the one lookup that reads DB or file
    have = orgs._org_of_fleet(cfg, new)  # noqa: SLF001
    if not org:
        return f"org: {new} is in {have}" if have else "org: the old fleet was in no org"
    if have and (have != org or not added):
        return f"org: {new} already belongs to an org (left alone)"
    _write_org(cfg, org, old, new, add=not added, drop=True)
    return f"org: {old} -> {new} in {org}"


def _still_used(cfg: Config, old: str) -> str:
    """Why fleet `old` must stay in its org after the rename ('' when nobody carries it)."""
    from .rename import _fleet_members

    if db.enabled(cfg, "orgs") and not db.enabled(cfg, "mappings"):
        return "agents of other hosts may carry it (their mappings are not in the DB)"
    if db.enabled(cfg, "mappings") and not db.is_primary(cfg):
        db.pull(cfg)  # raises: then it is not known, and `old` stays
    names = {*_fleet_members(cfg, old)}
    # an archived agent comes back under the fleet it had
    names |= {n for n, r in backupflag._records(cfg) if r.get("fleet") == old}  # noqa: SLF001
    names |= _elsewhere(cfg, old)
    if names:
        return f"still carried by {', '.join(sorted(names))}"
    subs = orgs.subfleets(cfg, old)
    return f"it has sub-fleets ({', '.join(subs)})" if subs else ""


def _elsewhere(cfg: Config, fleet: str) -> set[str]:
    """`host:name` of every agent of `fleet` on another host that this host's DB knows."""
    rows = backupflag._other_hosts(cfg)  # noqa: SLF001
    return {f"{h}:{r.get('name') or '?'}" for h, r in rows if r.get("fleet") == fleet}


def _org_step(cfg: Config, old: str, new: str, *, joined: bool) -> str:
    """The org part of `carry`; `joined`: `Plan.apply` has put `new` beside `old` already."""
    if joined and (why := _still_used(cfg, old)):
        return f"org: {old} stays in its org beside {new}: {why}"
    return move_org(cfg, old, new, added=joined)


def carry(
    cfg: Config,
    world: World,
    old: str,
    new: str,
    renames: dict[str, str],
    out: typing.TextIO,
    *,
    joined: bool = False,
) -> None:
    """Run the three steps; a failing step is a WARN line, never a failed rename.

    `joined`: what `protect` answered. A protected fleet's old name leaves its org only here, when
    nobody carries it any more: what the org sets protects its members until then.
    """
    if not enabled(cfg) or old == new:
        return
    steps: tuple[tuple[str, typing.Callable[[], str]], ...] = (
        ("panes", lambda: f"tmux @fleet: {retag_panes(world, old, new) or 'no pane'} retagged"),
        ("card", lambda: move_card(cfg, old, new, renames)),
        ("org", lambda: _org_step(cfg, old, new, joined=joined)),
    )
    for label, step in steps:
        try:
            print(f"  {step()}", file=out)
        except Exception as e:  # noqa: BLE001, PERF203 — best effort, the retag itself already happened
            print(f"  WARN: {label} carry failed: {e}", file=out)


class Plan(NamedTuple):
    """The protection a rename has to take along, checked and ready to write."""

    org: str
    old: str
    new: str
    rows: list[dict[str, Any]]  # the settings rows the new name still lacks
    join: bool  # the new name still has to be put in the org
    joins: int  # agents already in the new fleet, which would come under these rows too

    def text(self) -> str:
        """What goes along, in one line."""
        keys = ", ".join(sorted(r["key"] for r in self.rows)) or "no setting left to write"
        return f"protection: {keys}" + (f"; in org {self.org}" if self.org else "")

    def apply(self, cfg: Config) -> None:
        """Audit and write. Raises, with no member renamed yet, when it cannot.

        The rows, then the new name in the org BESIDE the old one: an atomic write is one store's.
        Cut off anywhere, the members still have what they had and the same command finishes it.
        """
        why = []
        if self.joins and self.rows:
            why = [f"puts its settings on the {self.joins} agent(s) already in fleet {self.new}"]
        label = f"{self.org}/{self.old}" if self.org else self.old
        to = {"fleet": self.new, "keys": sorted(r["key"] for r in self.rows)}
        isolation.gate(cfg, label, "rename-fleet", to, why)
        if self.join and db.enabled(cfg, "orgs"):  # what the org step would refuse, refuse now
            ops = _org_ops(cfg, self.org, self.old, self.new, add=True, drop=False)
            orgs._refusal("org rename-fleet", db.preflight(cfg, ops))  # noqa: SLF001
        if self.rows:
            settings.set_rows(cfg, self.rows)
        privacy.mirror_carried(cfg, self.new)
        if self.join:
            _write_org(cfg, self.org, self.old, self.new, add=True, drop=False)


def _protects(key: str) -> bool:
    if key == backupflag.IDENT_KEY:  # whose transcripts: `backupflag.note_rename` moves it
        return False
    return bool(isolation.guarded_verb(key)) or key == sandbox.SETTING_KEY


def _of(rows: list[dict[str, Any]], kind: str, scope: str) -> dict[str, dict[str, Any]]:
    """{key: row} of the protecting rows of one scope (a cleared row is no row)."""
    return {
        r["key"]: r
        for r in rows
        if (r["scope_kind"], r["scope"]) == (kind, scope) and _protects(r["key"]) and r["value"]
    }


def _wanted(
    cfg: Config, org: str, old: str, new: str, renames: dict[str, str], own: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """The rows `own` as the new fleet needs them: {key: row}."""
    out = {}
    for key, row in own.items():
        agent = key.removeprefix(isolation.agent_key("")) if "@" in key else ""
        # an agent's row under both names: a member whose rename fails keeps the old one
        for k in {key, isolation.agent_key(renames.get(agent, agent)) if agent else key}:
            out[k] = {**row, "scope": new, "key": k}
    if isolation.cell_fleet(cfg, org, old) and not own[isolation.SETTING_KEY]["value"].get(
        "project"
    ):  # a box sees the folder named after its fleet unless told: keep it the same folder
        row = out[isolation.SETTING_KEY]
        row["value"] = {**row["value"], "project": old}
    return out


def _provisioned(cfg: Config, org: str, fleet: str) -> str:
    """The Linux user or folder of this fleet's OWN box on this host ('' = none)."""
    from . import names, runnerplan

    if not org:
        return ""
    if isolation.migrated(cfg, org, fleet):
        return isolation.cell_root(cfg, org, fleet)
    folder = names.slug(orgs.folder_of(cfg, org) or org)
    user = runnerplan.user_of(isolation.cell_slug(folder, fleet))
    try:
        return pwd.getpwnam(user).pw_name
    except KeyError:
        return ""


def plan(cfg: Config, old: str, new: str, renames: dict[str, str], joins: int = 0) -> Plan | None:
    """What protects fleet `old` and must follow it to `new`; None when nothing does.

    Refuses when it cannot follow: the new name has other settings of its own, would be in another
    org, or the fleet's box is set up on this host (a Linux user and folders named after it).
    """
    if old == new:
        return None
    orgs.registry_doc(cfg)  # unreadable: raise here, never take a fleet for one in no org
    rows = settings.rows(cfg)
    home, there = orgs.org_of_fleet(cfg, old) or "", orgs.org_of_fleet(cfg, new) or ""
    own, theirs = _of(rows, "fleet", old), _of(rows, "fleet", new)
    protected = bool(own)
    for fleet_rows in (own, theirs):  # this one protects, but `sandbox.carry` judges and copies it
        fleet_rows.pop(sandbox.SETTING_KEY, None)
    by_org = home and (_of(rows, "org", home) or isolation.enabled(cfg, home))
    if not protected and not by_org:
        return None

    def refuse(why: str) -> typing.NoReturn:
        raise failed(
            f"cct rename-fleet: refused, nothing was changed: {why}, so '{old}' would lose what"
            " protects it (`cct org isolation`, `cct org runner`, `cct org limits`)."
        )

    if box := _provisioned(cfg, home, old):
        refuse(
            f"its own box is set up on this host ({box}) under the old name, with its agents'"
            " conversations inside, and a rename does not move that"
        )
    if isolation.cell_fleet(cfg, home, old) and (box := _provisioned(cfg, home, new)):
        refuse(
            f"a box of an earlier fleet '{new}' is still on this host ({box}), and the agents would"
            " start in it, among its files and conversations"
        )
    want = _wanted(cfg, home, old, new, renames, own)
    differ = sorted(
        k
        for k in {*want, *theirs}
        if k in theirs and theirs[k]["value"] != want.get(k, {}).get("value")
    )
    if differ:
        refuse(f"fleet '{new}' already has other settings of its own ({', '.join(differ)})")
    missing = [r for k, r in sorted(want.items()) if k not in theirs]
    ends = there or (home if enabled(cfg) else "")
    if ends != home and (home or missing):  # no home and all there: a second try of the same rename
        refuse(f"'{new}' would be in {f'org {ends}' if ends else 'no org'}, not {home or 'none'}")
    return Plan(home or there, old, new, missing, bool(home) and not there, joins)


def protect(
    cfg: Config,
    old: str,
    new: str,
    renames: dict[str, str],
    joins: int,
    out: typing.TextIO,
    *,
    dry_run: bool = False,
) -> bool:
    """Take the fleet's protection to the new name BEFORE any member is renamed, or raise.

    True when there was any: `new` is then in the org beside `old`. `joins`: this host's agents
    already in `new`; those of other hosts are added here.
    """
    todo = plan(cfg, old, new, renames, joins + len(_elsewhere(cfg, new)))
    if todo is None:
        return False
    if not dry_run:
        todo.apply(cfg)
    print(f"  {'would carry ' if dry_run else ''}{todo.text()}", file=out)
    return bool(todo.org)
