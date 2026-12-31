"""Spawn role profiles: the context docs a NEW agent is told to read first (`cct <name> --role r`).

A profile is a named list of doc paths. A fresh spawn gets one kickoff line ahead of its brief:
`Read these first (your role: master): <paths>`. Paths, never contents: the files change and the
agent reads the current copy. A path missing on this host is warned about and skipped; a profile
never fails a spawn. The profiles live in `DEFAULTS` below and, when it exists, in
`<cct_dir>/roles.json` (`{"master": ["~/Agent/..."]}`), which replaces a profile of the same name
and may add new ones: adding a doc to a profile is a one-line edit, no code change.

The bundled task recipes (`RECIPES`, e.g. `--role fix-a-bug`) are profiles too: the `dev` docs
(a site's own when roles.json sets them) plus the recipe file. `research` is built the same way.
`CCT_RESEARCH_GUIDE_CMD` names a site's research guide command; a `research` kickoff tells the
agent to run it (cct never runs it). Unset: no such line.

With no `--role`, the name picks the profile (`name_role`): `master` for a manager name, `research`
for a research or scout name, else `dev`.

`CCT_ROLE_PROFILES=off` is the kill switch: no injection and no role recorded (the old behaviour).
Throwaway spawns (`--bench`, `--test`, `--ttl`, a test-looking name) default to `empty`.

`cct role <name> <role>` changes the role of an agent that already runs, without a restart
(`change`). The new role is the mapping field `role`, which only that verb writes and every resume
and rename carries: a manager role gives the agent's cct MCP server the full tool set (the server
reads the field on every request) and the right to write its fleet's report. A change that ADDS
either needs the human; any other change is free. The `role-*` tag is a label for `cct ls` and the
dash, never a permission: any agent may tag.
"""

from __future__ import annotations

import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import jsonio, names
from .errors import EXIT_BLOCKED, EXIT_OK, EXIT_QUEUED, EXIT_UNCONFIRMED, CctError, failed, usage

if TYPE_CHECKING:
    from typing import TextIO

    from .config import Config
    from .resolve import SpawnArgs, World

__all__ = [
    "DEFAULT_ROLE",
    "EMPTY_ROLE",
    "RECIPES",
    "apply",
    "change",
    "enabled",
    "kickoff",
    "mcp_profile",
    "name_role",
    "profiles",
    "prompt_extra",
    "show",
    "validate",
]

DEFAULT_ROLE = "dev"
RESEARCH_ROLE = "research"
EMPTY_ROLE = "empty"
# The neutral doc ships beside the package (`etc/roles/cct-agent.md`); a single-file build has no
# such file, and then the profile is simply empty. A site's own docs go in `<cct_dir>/roles.json`.
_SHIPPED = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "etc", "roles", "cct-agent.md"
)
_DEV = [_SHIPPED] if os.path.exists(_SHIPPED) else []
# Starter recipes: one short task doc each, shipped beside the cheat sheet (same single-file rule:
# no file, no profile).
RECIPES = ("fix-a-bug", "review-a-pr", "write-tests-for-a-file", "refactor-safely")
# Every profile that is the `dev` docs plus one shipped doc: the recipes and `research`.
_TASK_DOCS = {
    n: p
    for n in (*RECIPES, RESEARCH_ROLE)
    if os.path.exists(p := os.path.join(os.path.dirname(_SHIPPED), f"{n}.md"))
}
DEFAULTS: dict[str, list[str]] = {
    "dev": _DEV,
    "master": list(_DEV),
    "empty": [],
    **{n: [*_DEV, p] for n, p in _TASK_DOCS.items()},
}


def enabled(cfg: Config) -> bool:
    """False under `CCT_ROLE_PROFILES=off`."""
    return (cfg.env.get("CCT_ROLE_PROFILES") or "").strip().lower() != "off"


def profiles(cfg: Config) -> dict[str, list[str]]:
    """The shipped profiles, overlaid by `<cct_dir>/roles.json` (a bad or absent file adds none)."""
    out = {k: list(v) for k, v in DEFAULTS.items()}
    user = jsonio.read_json(os.path.join(cfg.cct_dir, "roles.json"))
    if isinstance(user, dict):
        for name, docs in user.items():
            if isinstance(docs, list):
                out[str(name)] = [str(d) for d in docs]
    for name, doc in _TASK_DOCS.items():
        if not (isinstance(user, dict) and isinstance(user.get(name), list)):
            out[name] = [*out["dev"], doc]  # a site's dev docs apply to these too
    return out


def _path(cfg: Config, doc: str) -> str:
    return os.path.join(cfg.home, doc[2:]) if doc.startswith("~/") else doc


def validate(cfg: Config, role: str) -> None:
    """Refuse an unknown `--role` before anything is spawned (the message names the set)."""
    known = profiles(cfg)
    if role and role not in known:
        raise usage(f"cct: --role '{role}' is not one of: {', '.join(sorted(known))}")


def kickoff(cfg: Config, role: str) -> str:
    """The kickoff text for `role` ('' when there is nothing to say); warns on a missing path."""
    paths: list[str] = []
    for doc in profiles(cfg).get(role, []):
        path = _path(cfg, doc)
        if os.path.exists(path):
            paths.append(path)
        else:
            print(f"cct: WARN — role '{role}': {path} is missing here; skipped", file=sys.stderr)
    line = f"Read these first (your role: {role}): " + ", ".join(paths) if paths else ""
    cmd = (cfg.env.get("CCT_RESEARCH_GUIDE_CMD") or "").strip()
    if role == RESEARCH_ROLE and cmd:
        guide = f"Research guide command (run it first and follow it; if it fails, say so): {cmd}"
        line = f"{line}\n{guide}" if line else guide
    return line


PROMPT_EXTRA_MAX = 1024


def prompt_extra(cfg: Config) -> str:
    """The site pointer from `CCT_PROMPT_EXTRA_FILE` (<= 1 KB of text); '' when unset or unreadable.

    Config-driven so an OSS install carries nothing of it: no key, no file or a read error all mean
    no text, silently (a pointer is a courtesy, never a reason to fail or warn on a spawn).
    """
    raw = (cfg.env.get("CCT_PROMPT_EXTRA_FILE") or "").strip()
    if not raw:
        return ""
    try:
        with open(_path(cfg, raw), "rb") as fh:
            data = fh.read(PROMPT_EXTRA_MAX)
    except OSError:
        return ""
    return data.decode("utf-8", errors="ignore").strip()


def tag_of(role: str) -> str:
    """The mapping tag that records an agent's spawn role (`cct ls --role` reads it)."""
    return f"role-{role}"


def name_role(name: str) -> str:
    """The profile a fresh agent called `name` gets with no `--role`. A manager name wins."""
    from .fleetreport import MANAGER_ROLES

    low = name.lower()
    words = low.split("-")
    if len(words) > 1 and words[-1] in MANAGER_ROLES:
        return "master"
    if low in ("researcher", "scout") or (words[0] == "research" and len(words) > 1):
        return RESEARCH_ROLE
    if len(words) > 1 and words[-1] in (RESEARCH_ROLE, "scout"):
        return RESEARCH_ROLE
    return DEFAULT_ROLE


def apply(
    cfg: Config, sa: SpawnArgs, *, throwaway: bool, cell: bool = False, name: str = ""
) -> None:
    """A FRESH spawn: put the kickoff line ahead of the brief; an EXPLICIT role is also tagged.

    The default (by name, or empty for throwaways) is not recorded: a tag on every agent would be
    noise in `cct tag` and `cct ls`, and `--role dev` is what `cct ls --role dev` is for.

    A sandbox-model CELL agent (`cell`) is tagged like any other but gets NO kickoff line and no
    site pointer: every doc in a profile is a host path (and tells the agent to run host cct), and
    the cell sees only its project, so the brief the spawner wrote is all it gets.
    """
    if not enabled(cfg):
        return
    role = sa.role or (EMPTY_ROLE if throwaway else name_role(name))
    if sa.role:
        sa.tags = [*sa.tags, tag_of(role)]
    if cell:
        return
    line = kickoff(cfg, role)
    extra = "" if throwaway else prompt_extra(cfg)
    line = f"{line}\n\n{extra}" if line and extra else line or extra
    if line:
        sa.brief = f"{line}\n\n{sa.brief}" if sa.brief else line


def show(cfg: Config, out: TextIO) -> int:
    """`cct roles`: every profile with its docs (and whether each exists on this host)."""
    print(
        f"role profiles ({'on' if enabled(cfg) else 'OFF: CCT_ROLE_PROFILES=off'}); default "
        f"'{DEFAULT_ROLE}' ('master' / '{RESEARCH_ROLE}' by name), "
        f"'{EMPTY_ROLE}' for --bench/--test/--ttl spawns",
        file=out,
    )
    for name, docs in sorted(profiles(cfg).items()):
        print(f"{name}:" + ("" if docs else " (no docs)"), file=out)
        for doc in docs:
            path = _path(cfg, doc)
            print(f"  {'ok     ' if os.path.exists(path) else 'MISSING'} {doc}", file=out)
    return 0


def is_manager(role: str) -> bool:
    """Whether `role` is one of the manager roles (the ones that may write a fleet's report)."""
    from .fleetreport import MANAGER_ROLES

    return role in MANAGER_ROLES


def mcp_profile(cfg: Config, m: dict[str, Any] | None) -> str:
    """The MCP tool profile the agent with mapping `m` gets: full for a manager, else the host's.

    Only the mapping field counts (`cct role` wrote it, through the human gate): a `-manager` name
    or a `role-master` tag is something an agent can give itself.
    """
    return "full" if is_manager(str((m or {}).get("role") or "")) else cfg.mcp_profile


def _known(cfg: Config) -> list[str]:
    """Every role `cct role` accepts: the spawn profiles, the standard words, the manager roles."""
    from .fleetreport import MANAGER_ROLES

    return sorted({*profiles(cfg), *names.VALID_ROLES, *MANAGER_ROLES})


def _widens(recorded: str, new: str) -> list[str]:
    """What becoming `new` adds for an agent whose STORED role is `recorded` (empty = nothing).

    Only the stored role is asked. The host's tool profile is the caller's own environment and the
    registry role follows the agent's name, so an agent could set either to skip the human; the
    stored role also outlives both.
    """
    if not is_manager(new) or is_manager(recorded):
        return []
    return [
        "gives it the full cct MCP tool set (spawn, kill, broadcast, ...)",
        "lets it write its fleet's report",
    ]


def _gate(cfg: Config, name: str, recorded: str, new: str) -> None:
    """Audit the change; refuse it (EXIT_BLOCKED) when it widens and the caller is no human."""
    from . import isolation

    reasons = _widens(recorded, new)
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    refused = bool(reasons and who)
    evidence = isolation._evidence_used(who)  # noqa: SLF001
    isolation._audit(  # noqa: SLF001 -- the one audit file of the human-gated verbs
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": f"agent {name}",
            "verb": "role",
            "from": recorded,
            "to": new,
            **isolation.who_fields(who),
            "verdict": "refused" if refused else "ok",
            "loosens": reasons,
            "evidence": evidence,
        },
    )
    if refused:
        raise CctError(
            f"cct role: refused: making '{name}' a {new} {' and '.join(reasons)}, and only the "
            f"human may do that ({who}). A change that adds nothing is free.",
            EXIT_BLOCKED,
        )
    if reasons:
        isolation.warn_unproven(f"role {new} for agent {name}")


def _tell(cfg: Config, world: World, name: str, m: dict[str, Any], new: str) -> None:
    """Send the running agent its new role and that role's docs; a failed send only warns."""
    from . import containerrunner, messaging, sandboxmodel

    fleet = str(m.get("fleet") or "")
    host, org = containerrunner.launch_view(cfg, fleet, str(m.get("cwd") or ""), strict=False)
    cell = bool(org) and sandboxmodel.cell_applies(host, org, fleet)
    # a cell cannot read a host path, and CCT_ROLE_PROFILES=off means no role docs at all
    docs = kickoff(cfg, new) if enabled(cfg) and not cell else ""
    text = f"Your cct role is now: {new}. Your conversation goes on, nothing was restarted."
    if m.get("mcp") and mcp_profile(cfg, m) == "full":
        text += " Your full cct tool set appears after your next cct tool call."
    try:
        rc = messaging.send(cfg, world, name, f"{text} {docs}".rstrip())
    except CctError as e:
        print(f"cct role: '{name}' was not told: {e}", file=sys.stderr)
        return
    if rc not in (EXIT_OK, EXIT_UNCONFIRMED, EXIT_QUEUED):
        print(f"cct role: '{name}' was not told (send rc {rc})", file=sys.stderr)


def forget(cfg: Config, world: World, name: str, m: dict[str, Any]) -> dict[str, Any]:
    """Drop the role `cct role` set: a NEW conversation takes over the name. Returns the mapping.

    The human made the old conversation a manager, not whatever brief comes next under its name.
    The registry row goes back to the role the name implies.
    """
    from . import mapping as mapping_mod
    from . import registry, tags

    old = str(m["role"])
    print(f"cct: '{name}' starts a new conversation; its role '{old}' is dropped", file=sys.stderr)
    if tag_of(old) in m["tags"]:
        tags.tag(cfg, world, name, [f"-{tag_of(old)}"], out=sys.stderr)
    default = registry.default_role(name)
    registry.set_role(name, default, registry.registry_index(cfg).get(name, []))
    return mapping_mod.set_fields(cfg, name, journal_op="role", role="")


def change(
    cfg: Config, world: World, name: str, new: str = "", *, tell: bool = True, out: TextIO
) -> int:
    """`cct role <name> [<role>]`: show, or change, an agent's role without a restart.

    The mapping field goes first: it is what the MCP server and the report check read. The tag and
    the registry row follow it for `cct ls`, `cct who` and the dash.
    """
    from . import headless, lifecycle, registry, tags
    from . import mapping as mapping_mod

    if ":" in name:
        raise usage("cct role: run it on the agent's own host (no host:name form)")
    name = names.slug(name)
    m = mapping_mod.load(cfg, name)
    if not m:
        raise failed(f"cct role: no mapping for '{name}' (is it a cct session?)")
    rows = registry.registry_index(cfg).get(name, [])
    recorded = str(m.get("role") or "")
    current = recorded or next((str(e.get("role") or "") for _reg, _key, e in rows), "")
    if not new:
        print(f"{current or '(none)'}  mcp={mcp_profile(cfg, m)}", file=out)
        return EXIT_OK
    known = _known(cfg)
    if new not in known:
        raise usage(f"cct role: '{new}' is not one of: {', '.join(known)}")
    if new == recorded:
        print(f"cct role: '{name}' is already {new}", file=out)
        return EXIT_OK
    headless.refuse_rewrite(cfg, world, name, m, "role")
    _gate(cfg, name, recorded, new)
    m = mapping_mod.set_fields(cfg, name, journal_op="role", role=new)
    old = [t for t in m.get("tags") or [] if t in {tag_of(r) for r in known} - {tag_of(new)}]
    tags.tag(cfg, world, name, [*(f"-{t}" for t in old), f"+{tag_of(new)}"], out=sys.stderr)
    registry.set_role(name, new, rows)
    print(f"cct role: {name}: {current or '(none)'} -> {new}  mcp={mcp_profile(cfg, m)}", file=out)
    if tell and world.has_live(name) and lifecycle.self_session_name(cfg, world) != name:
        _tell(cfg, world, name, m, new)
    return EXIT_OK
