"""`cct calls adopt`: make the pane-less identity a call's fleet tools speak as.

The dash runs it on the human's Call press, with its one-time proof on stdin, and a person at a
terminal may run it. A paned agent that holds the name is renamed out of the way first (nothing is
deleted), then the name is registered as `cct register --headless` registers it. Its project and
fleet come from the two profile keys only, never from the agent moved aside; both must be set and
the fleet must be in an org. Everything that can be checked is checked before the rename, and the
agent gets its name back if the registration fails. A second run does nothing. A name whose
pane-less identity the person archived is theirs to bring back: a press never registers it again.

The call agent had another name before (`call_names` in cct/legacy-names.json). A press that finds
such a name registered as a pane-less identity moves it to CCT_CALL_NAME, and into the fleet of
CCT_PLUGIN_CALLS_FLEET, with
its inbox and history, and deletes nothing. It is the human's act like the registration: a run
from an agent, a tool or a timer is refused and changes nothing. A stop half way is finished by
the next press.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from cct import (
    config,
    dashproof,
    display,
    headless,
    isolation,
    modelswitch,
    names,
    orgs,
    privacy,
    registry,
    rename,
)
from cct import mapping as mapping_mod
from cct.errors import EXIT_BLOCKED, CctError, usage
from cct.resolve import World

if TYPE_CHECKING:
    from cct.config import Config

PROJECT_KEY = "CCT_PLUGIN_CALLS_PROJECT"
FLEET_KEY = "CCT_PLUGIN_CALLS_FLEET"
USAGE = "usage: cct calls adopt [--of <master>] [--dash-proof]"


def _audit(cfg: Config, name: str, who: str, verdict: str, to: dict[str, str]) -> None:
    isolation._audit(  # noqa: SLF001 -- the one shared audit file
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": f"headless/{name}",
            "verb": "calls-adopt",
            "to": to,
            **isolation.who_fields(who),
            "verdict": verdict,
        },
    )


def _free_standin(cfg: Config, world: World, held: str) -> str:
    taken = registry.all_agent_names(cfg)
    standin = f"{held}-standin"
    n, name = 1, standin
    while (
        name in taken
        or mapping_mod.exists(cfg, name)
        or mapping_mod.load_archived(cfg, name) is not None
        or world.has_live(name)
    ):
        n += 1
        name = f"{standin}-{n}"
    return name


def _identity(cfg: Config) -> tuple[str, str]:
    """(project, fleet) as the profile file says them; refused unless both are usable."""
    values = [config.profile_setting(cfg, key) for key in (PROJECT_KEY, FLEET_KEY)]
    missing = [key for key, value in zip((PROJECT_KEY, FLEET_KEY), values) if not value]
    if missing:
        raise CctError(
            f"cct calls: nothing changed; set {' and '.join(missing)} in ~/.cct/config for the"
            f" fleet tools",
            EXIT_BLOCKED,
        )
    project, fleet = values
    names.validate_name(project, what=PROJECT_KEY)
    _in_an_org(cfg, fleet)
    return project, fleet


def _in_an_org(cfg: Config, fleet: str) -> None:
    if orgs.org_of_fleet(cfg, fleet) is None:
        raise CctError(
            f"cct calls: nothing changed; {FLEET_KEY}: fleet '{fleet}' is in no org (cct org ls)",
            EXIT_BLOCKED,
        )


def _pending(cfg: Config, name: str) -> str:
    """The old name that still has to be moved: registered, or its roster row is left over."""
    for old in headless.old_call_names(name):
        if headless.is_headless_name(cfg, old) or (
            headless.is_headless_name(cfg, name)
            and not mapping_mod.exists(cfg, old)
            and old in registry.all_agent_names(cfg)
        ):
            return old
    return ""


def _move(cfg: Config, world: World, old: str, name: str, who: str) -> None:
    """Move the old name's identity to `name`, in the fleet the profile file says."""
    fleet = config.profile_setting(cfg, FLEET_KEY)
    if not fleet:
        raise CctError(
            f"cct calls: nothing changed; set {FLEET_KEY} in ~/.cct/config for the fleet tools",
            EXIT_BLOCKED,
        )
    _in_an_org(cfg, fleet)
    if mapping_mod.exists(cfg, old):  # not a move that stopped half way
        privacy.refuse(cfg, old, "calls adopt")
        if (
            mapping_mod.exists(cfg, name)
            or mapping_mod.load_archived(cfg, name) is not None
            or name in registry.all_agent_names(cfg)
            or world.has_live(name)
        ):
            raise CctError(
                f"cct calls: nothing changed; {name} is taken, so {old} cannot move to it",
                EXIT_BLOCKED,
            )
    to = {"moved_from": old, "fleet": fleet}
    verdict = "failed"
    try:
        rename.move_paneless(cfg, old, name, fleet=fleet)
        verdict = "ok"
    finally:
        _audit(cfg, name, who, verdict, to)
    print(f"cct calls: {old} is now {name}, in fleet {fleet}")  # the call bar says this once


def _register(cfg: Config, world: World, name: str, to: dict[str, str], who: str) -> None:
    """Register the name; on failure the agent moved aside gets it back."""
    try:
        headless.register(
            cfg, name, desc="calls", project=to["project"], fleet=to["fleet"], who=who
        )
    except Exception as e:
        standin = to.get("moved_to")
        if standin and not headless.is_headless_name(cfg, name):
            try:
                rename.rename_session(cfg, world, standin, name, send_tui=False)
            except Exception as back:
                raise CctError(
                    f"cct calls: not registered ({e}); the stand-in is now {standin} and {name} is"
                    f" free until the next press",
                    EXIT_BLOCKED,
                ) from back
        raise


def command(cfg: Config, argv: list[str]) -> int:
    """`cct calls adopt [--of <master>] [--dash-proof]`."""
    proof, rest = modelswitch.take_dash_proof(argv)
    if len(rest) == 2 and rest[0] == "--of":
        from . import clones

        return clones.adopt(cfg, rest[1], proof)
    if rest:
        raise usage(USAGE)
    name = display.call_name(cfg)
    moving = _pending(cfg, name)
    if headless.is_headless_name(cfg, name) and not moving:
        if proof:
            dashproof.verify_and_consume(cfg, proof)  # spent here, not left for its lifetime
        return 0
    who = isolation.not_human_typed(cfg, proof)
    if who:
        _audit(cfg, name, who, "refused", {})
        if moving:
            raise CctError(
                f"cct calls: only the human may move {moving} to {name}, and this run is not proven"
                f" to be the human's. It happens on the human's next Call press",
                EXIT_BLOCKED,
            )
        raise CctError(
            f"cct calls: only the human may register {name}, and this run is not proven to be the"
            f' human\'s. Run it once at your terminal: cct register "calls" --name {name}'
            f" --headless --project <repo>",
            EXIT_BLOCKED,
        )
    if moving:
        _move(cfg, World(cfg), moving, name, who)
        return 0
    both = (name, *headless.old_call_names(name))
    if gone := [n for n in both if headless.is_headless(mapping_mod.load_archived(cfg, n))]:
        raise CctError(
            f"cct calls: {gone[0]} was archived: use cct unarchive or cct register --headless"
            f" at the terminal",
            EXIT_BLOCKED,
        )
    held = mapping_mod.load(cfg, name)
    world = World(cfg)
    if held is not None:
        if world.has_live(name):
            raise CctError(f"cct calls: {name} is running: stop the stand-in first", EXIT_BLOCKED)
        privacy.refuse(cfg, name, "calls adopt")
    project, fleet = _identity(cfg)
    to = {"project": project, "fleet": fleet}
    verdict = "failed"
    try:
        if held is not None:
            to["moved_to"] = _free_standin(cfg, world, name)
            rename.rename_session(cfg, world, name, to["moved_to"], send_tui=False)
        _register(cfg, world, name, to, who)
        verdict = "ok"
    finally:
        _audit(cfg, name, who, verdict, to)
    print(f"cct calls: registered in fleet {fleet}")  # the call bar says this once
    return 0
