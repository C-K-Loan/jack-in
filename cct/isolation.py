"""Isolation setting at two levels: org and fleet (the resolver and the verb).

  cct org set-isolation <org> [--fleet F] [on|off|clear] [model=<mode>]
                              [fetch=on|off] [allow=host:port,host:port] [project=<folder>]
  cct org set-isolation <org> --fleet F --agent A clear        drop an old agent row
  cct org isolation [<org>] [--fleet F [--agent A]] [--json]   what a launch there gets, and why

One setting, key `isolation`, stored like the limits (a scoped settings row, so it replicates):
`{state: on|off, model: openrouter|local, fetch: bool, allow: [host:port, ...]}`.
Every field is optional. `key=` (empty) drops that field; `clear` drops the row.

RESOLUTION: the most specific level wins, each field on its own: fleet > org > default
(a level that says nothing inherits). A fleet may inherit its org's `on` and still override
only `model`. `allow` is not merged: the most specific non-empty list replaces the rest.
Defaults when no level says: state off; model and fetch from the legacy global keys
(`CCT_SANDBOX_MODEL`, `CCT_SANDBOX_FETCH`). `CCT_SANDBOX_ORGS` stays the org-level `on` for an
org with no `state` of its own (legacy fallback; org level only).

NO AGENT LEVEL: a launch, its model, its egress broker and its provisioning know only the org and
the fleet, so a row for one agent would be reported and never applied. It cannot be made safe
either: it is keyed by the session's name, which `cct rename` and `cct branch` change. Writing one
is refused for every caller (give the agent its own fleet). Rows stored by an older cct (key
`isolation@<agent>` in the fleet's scope) resolve to nothing; they are shown as NOT applied and
`clear` removes them.

HUMAN-ONLY LOOSENING: a write that LOOSENS the effective cell is refused unless the caller is
provably the human (not an agent pane or engine: the same measured check `cct model` and `cct
answer` use). Loosening is: `off`/`clear` turning a scope that resolves `on` into `off`, fetch
going off -> on, any host added to `allow=`, or any `model=` change on a box that is on (the key
and the route go with the model). An agent can only tighten: `on`, `fetch=off`, fewer `allow=`
hosts. A fleet write is judged under the fleet's OWN org (naming another one is refused), and
under every org for a fleet the registry does not know; fleet rows below an org-level write
are judged too, and so is the CELL each of them ends up in: a write that moves a fleet from
its own cell to the whole-org one is a loosening even when it is an `on`.
`cct org set-net` on a cell is human-only too (cct/egressbroker.py).
EVERY such write, allowed or refused, appends a row to `~/.cct/isolation-audit.jsonl` (`by` =
human|agent|unverified, `proof` = root|legacy|legacy-unverified, `verdict` = ok|refused).
"Provably the human" means a root-issued proof for the exact command (cct/humanproof.py: threat
model, `sudo -k cct-human-proof`); until root installs it the legacy heuristic runs and a same-uid
agent can defeat it: what it lets through is recorded as `by: unverified, proof:
legacy-unverified`, and every loosening prints a warning.

PROJECT SCOPE: a FLEET cell sees ONE folder, `<org folder>/<project>` (`project=`, default the
fleet's name): it is the only thing the cell's user is ACL'd for and the only mount (`project_dir`).
The folder lives OUTSIDE /home, at `/srv/cct-cells/<slug>/project`, with the socket directory and
seccomp profile beside it; `<org folder>/<project>` is a symlink to it (`cell_paths`), and nothing
under /home is ever ACL'd for the cell user.
A whole-org cell (legacy `CCT_SANDBOX_ORGS`, or org-level `on`) keeps the org folder. Changing
`project=` is human-only (it widens what the cell reaches).

CELL: the isolation unit, `<org>` or `<org>/<fleet>`, owned by the broadest level whose `on`
is not cancelled by an `off` below it. Fleets that inherit the `on` share the cell. This module only
NAMES the cell; the runner, the broker and provisioning consume it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import sys
import time
from typing import TYPE_CHECKING, Any, NamedTuple

from . import cellbrowser, privdirs, toolscatalog
from .errors import EXIT_BLOCKED, CctError, usage

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

__all__ = [
    "CELLS_ROOT",
    "CellPaths",
    "cell_fleet",
    "cell_name",
    "cell_paths",
    "cell_root",
    "cell_slug",
    "effective_sandbox",
    "enabled",
    "lines",
    "load",
    "migrated",
    "project_dir",
    "resolve",
    "size_text",
]

SETTING_KEY = "isolation"
UNPROVEN = "legacy-unverified"  # an approval the legacy check let through: not a proven human
STATES = ("on", "off")
MODELS = ("openrouter", "local")
# Permission-profile knobs (CELL-PROFILES design S1): `root` (root inside the cell's own rootless
# container), `tools` (names from CATALOG, never free text) and the egress limits. They belong to
# the CELL (one container, one image, one broker).
CATALOG = tuple(toolscatalog.TOOLS)
LIMIT_DEFAULTS = {
    "rate": 60,  # new connections per minute
    "hostrate": 20,  # new connections per minute per destination domain
    "conns": 16,  # concurrent tunnels
    "down": 2 << 30,  # bytes received per UTC day
    "up": 200 << 20,  # bytes sent per UTC day
}
CELL_WIDE = ("root", "tools", *cellbrowser.FIELDS, *LIMIT_DEFAULTS)
FIELDS = ("state", "model", "fetch", "allow", "project", *CELL_WIDE)
_COUNT = re.compile(r"[1-9][0-9]{0,6}")
_SIZE = re.compile(r"([1-9][0-9]{0,12})([KMG]?)")
_UNIT = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30}
_PROJECT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")  # ONE folder name: no slash, never . or ..
_HOSTPORT = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*:[0-9]{1,5}")
Store = dict[tuple[str, str, str], dict[str, Any]]


SLUG_MAX = 24  # `cct-org-` + slug must stay inside the 32 characters of a Linux user name


def cell_slug(folder: str, fleet: str = "") -> str:
    """The name a cell carries on disk (user, container, broker socket dir, log).

    An org cell is the folder, unchanged. A fleet cell is `<folder>--<fleet>`: org names never
    hold a double hyphen, so it cannot collide with an org. A fleet name that is not already
    lowercase `[a-z0-9-]`, or a result past SLUG_MAX, gets a short hash so two fleets never share
    a cell.
    """
    if not fleet:
        return folder
    plain = re.sub(r"[^a-z0-9]+", "-", fleet.lower()).strip("-") or "f"
    full = f"{folder}--{plain}"
    if plain == fleet and len(full) <= SLUG_MAX:
        return full
    tag = hashlib.sha1(f"{folder}/{fleet}".encode()).hexdigest()[:6]  # noqa: S324 -- a name, not security
    return f"{full[: SLUG_MAX - 7].rstrip('-')}-{tag}"


def cell_name(cfg: Config, org: str, fleet: str = "") -> str:
    """The ONE cell slug for an org (and fleet).

    The SLUGGED org folder, as the Linux user, the provisioned root and cct-enter all spell it;
    every path, unit and log name goes through here.
    """
    from . import names, orgs

    return cell_slug(names.slug(orgs.folder_of(cfg, org) or names.slug(org)), fleet)


def cell_fleet(cfg: Config, org: str, fleet: str) -> str:
    """`fleet` when this launch belongs to that fleet's own cell, else `""` (the org's cell)."""
    if not fleet:
        return ""
    cell = effective_sandbox(cfg, org, fleet)["cell"]
    return fleet if cell.endswith(f"/{fleet}") else ""


# Where a fleet cell lives on the host: OUTSIDE /home, so the cell user's ACL never touches the
# login home (Fable review 2026-12-16, MUST-FIX 2). A constant, not a setting: the root-owned
# cct-enter hop script bakes the same path, and an env override of a security root would only
# weaken it. Tests point it at a temp dir.
CELLS_ROOT = "/srv/cct-cells"


class CellPaths(NamedTuple):
    """The host paths of one fleet cell: `<CELLS_ROOT>/<slug>/{project,sock,seccomp.json}`."""

    root: str
    project: str
    sock: str
    seccomp: str
    link: str  # the human-facing `<agent root>/<org folder>/<project>`: a symlink to `project`


def _project_name(cfg: Config, org: str, fleet: str) -> str:
    name = effective_sandbox(cfg, org, fleet)["project"] or fleet
    if not _PROJECT.fullmatch(name):
        raise CctError(
            f"cct: fleet cell {org}/{fleet}: {name!r} is not a plain folder name; set one with "
            f"`cct org set-isolation {org} --fleet {fleet} project=<folder>`",
            EXIT_BLOCKED,
        )
    return name


def cell_root(cfg: Config, org: str, fleet: str) -> str:
    """The cell's own root `<CELLS_ROOT>/<slug>` (`fleet` must be set)."""
    return os.path.join(CELLS_ROOT, cell_name(cfg, org, fleet))


def cell_paths(cfg: Config, org: str, fleet: str) -> CellPaths:
    """Where a FLEET cell's project, socket and seccomp profile belong (`fleet` must be set)."""
    from . import names, orgs

    root = cell_root(cfg, org, fleet)
    link = os.path.join(
        cfg.agent_root, orgs.folder_of(cfg, org) or names.slug(org), _project_name(cfg, org, fleet)
    )
    return CellPaths(
        root,
        os.path.join(root, "project"),
        os.path.join(root, "sock"),
        os.path.join(root, "seccomp.json"),
        link,
    )


def migrated(cfg: Config, org: str, fleet: str) -> bool:
    """True when this FLEET cell has been provisioned at its `<CELLS_ROOT>/<slug>` root.

    Until then it keeps the old layout (project, socket and profile under /home) so an existing
    cell works until it is re-provisioned. A real directory at the root is the whole test: only
    root creates entries in CELLS_ROOT. A whole-org cell (`fleet` empty) is never migrated.
    """
    if not fleet:
        return False
    root = cell_root(cfg, org, fleet)
    return os.path.isdir(root) and not os.path.islink(root)


def project_dir(cfg: Config, org: str, fleet: str) -> str:
    """The ONE folder a FLEET cell may see ('' = org cell): the directory the box mounts.

    `project` is the cell's isolation field (`cct org set-isolation <org> --fleet F project=<dir>`),
    default the fleet's name. A cell mounts and is ACL'd for this folder ONLY, never the org
    folder: a mixed org's other projects (secrets, health, mail) stay out of reach. The name is a
    single plain component. `<agent root>/<org folder>/<project>` is either a real folder (a cell
    not yet moved) or a symlink to EXACTLY `<CELLS_ROOT>/<slug>/project` (`cell_paths`); that
    target is resolved and returned, so the mount never goes through a link. Any other symlink
    could point back at the org root or anywhere else and is refused. WHOLE-ORG cells (`fleet`
    empty: legacy sandbox orgs) keep the org folder, as before.
    """
    if not fleet:
        return ""
    paths = cell_paths(cfg, org, fleet)
    if not os.path.islink(paths.link):
        return paths.link
    real = os.path.realpath(paths.link)
    want = os.path.join(os.path.realpath(CELLS_ROOT), os.path.basename(paths.root), "project")
    if real != want or not os.path.isdir(real):
        raise CctError(
            f"cct: fleet cell project folder {paths.link} is a symlink that does not resolve to "
            f"exactly {paths.project}; refusing",
            EXIT_BLOCKED,
        )
    return real


def agent_key(agent: str) -> str:
    """The settings key an old agent row lives under (in its fleet's scope); never applied."""
    return f"{SETTING_KEY}@{agent}"


def agent_rows(store: Store, fleet: str) -> dict[str, dict[str, Any]]:
    """The agent rows an older cct stored for `fleet`, `{agent: row}`: nothing applies them."""
    prefix = agent_key("")
    return {
        key[len(prefix) :]: row
        for (kind, scope, key), row in sorted(store.items())
        if kind == "fleet" and scope == fleet and key.startswith(prefix) and row
    }


def load(cfg: Config, rows: list[dict[str, Any]] | None = None) -> Store:
    """Every isolation row once: `{(kind, scope, key): value}` (one read for a whole listing).

    `rows`: settings rows the caller has read already.
    """
    from . import settings

    out: Store = {}
    for row in settings.rows(cfg) if rows is None else rows:
        key = str(row.get("key", ""))
        val = row.get("value")
        if (key == SETTING_KEY or key.startswith(SETTING_KEY + "@")) and isinstance(val, dict):
            out[(row["scope_kind"], row["scope"], key)] = {
                k: v for k, v in val.items() if k in FIELDS
            }
    return out


def _state_damaged(value: object) -> bool:
    return not isinstance(value, dict) or value.get("state") not in (None, "on", "off")


def private_scopes(
    cfg: Config, rows: list[dict[str, Any]], doc: Callable[[], dict[str, Any]]
) -> tuple[frozenset[str], frozenset[str], bool]:
    """(isolated fleets, folders of isolated orgs, the records cannot say): `privacy`'s source.

    USER: an isolated fleet is private. A fleet counts when its own row says `on`, or says nothing
    and its org's row (or the legacy sandbox list) does; a damaged row counts as `on`. `rows` are
    the settings rows the caller read already; `doc` reads the org registry, asked at most once and
    only where some setting could isolate anybody. Must not call `privacy` (it is asking).
    """
    from . import names, sandboxmodel

    said = {
        (str(r.get("scope_kind")), str(r.get("scope"))): r.get("value")
        for r in rows
        if r.get("key") == SETTING_KEY
    }
    if not said and not cfg.env.get("CCT_SANDBOX_ORGS"):
        return frozenset(), frozenset(), False
    own = {
        s: "on" if _state_damaged(v) else v.get("state")  # type: ignore[union-attr]
        for (kind, s), v in said.items()
        if kind == "fleet"
    }
    fleets = {f for f, state in own.items() if state == "on"}
    folders: set[str] = set()
    orgs_listed = [r for r in doc().get("orgs", []) if isinstance(r, dict) and r.get("org")]
    for row in orgs_listed:
        org = str(row["org"])
        folder = str(row.get("folder") or "").strip() or names.slug(org)
        value = said.get(("org", org), {})
        state = "on" if _state_damaged(value) else value.get("state")  # type: ignore[union-attr]
        if state is None and (sandboxmodel.applies(cfg, org) or sandboxmodel.applies(cfg, folder)):
            state = "on"
        if state == "on":
            folders.add(folder)
            fleets |= {str(f) for f in row.get("fleets") or [] if own.get(str(f)) != "off"}
    # an org says `on` and no registry names its fleets: nobody can say who is isolated
    lost = not orgs_listed and any(
        kind == "org" and (_state_damaged(v) or v.get("state") == "on")  # type: ignore[union-attr]
        for (kind, _), v in said.items()
    )
    return frozenset(fleets), frozenset(folders), lost


def _legacy_on(cfg: Config, org: str) -> bool:
    from . import names, orgs, sandboxmodel

    return sandboxmodel.applies(cfg, org) or sandboxmodel.applies(
        cfg, orgs.folder_of(cfg, org) or names.slug(org)
    )


def resolve(
    cfg: Config, store: Store, org: str, fleet: str = "", agent: str = ""
) -> dict[str, Any]:
    """The effective setting for an agent of `org`/`fleet`; see the module doc.

    Returns `{state, model, fetch, allow, project, root, tools, <limits>, cell, from}`: `from` maps
    each field to the level that set it (`fleet|org|legacy|default`); `cell` is `""` unless the
    state resolves `on`. `agent` never changes the answer: an agent gets what its fleet gets, as at
    launch, whatever an old agent row says.
    """
    from . import names, orgs, sandboxmodel

    del agent  # callers may name one; the launch cannot tell them apart
    org_row = dict(store.get(("org", org, SETTING_KEY), {}))
    if "state" not in org_row and org and _legacy_on(cfg, org):
        org_row["state"] = "on"
        legacy = True
    else:
        legacy = False
    folder = orgs.folder_of(cfg, org) or names.slug(org)
    levels: list[tuple[str, str, dict[str, Any]]] = [("org", folder, org_row)]
    if fleet:
        levels.append(("fleet", f"{folder}/{fleet}", store.get(("fleet", fleet, SETTING_KEY), {})))
    got: dict[str, Any] = {
        "state": "off",
        "model": sandboxmodel.mode(cfg),
        "fetch": sandboxmodel.fetch_on(cfg),
        "allow": [],
        "project": "",
        "root": False,
        "tools": [],
        **cellbrowser.DEFAULTS,
        **LIMIT_DEFAULTS,
    }
    src = dict.fromkeys(FIELDS, "default")
    for name, _cell, row in levels:  # broad to narrow: a narrower level overwrites
        for f in FIELDS:
            # an explicit empty `tools` (`tools=-`) is a value: it beats the org's tools
            if row.get(f) is not None and (row[f] != [] or f == "tools"):
                got[f] = row[f]
                src[f] = "legacy" if name == "org" and legacy and f == "state" else name
    cell = ""
    for _name, key, row in levels:
        if row.get("state") == "on" and not cell:
            cell = key
        elif row.get("state") == "off":
            cell = ""
    return {**got, "cell": cell, "from": src}


def effective_sandbox(cfg: Config, org: str, fleet: str = "", agent: str = "") -> dict[str, Any]:
    """The one function every consumer calls (reads the settings store once)."""
    return resolve(cfg, load(cfg), org, fleet, agent)


def enabled(cfg: Config, org: str, fleet: str = "", agent: str = "") -> bool:
    """True when isolation resolves `on` for this org/fleet/agent."""
    return bool(effective_sandbox(cfg, org, fleet, agent)["state"] == "on")


def _size(n: int) -> str:
    """`2147483648` -> `2G` (the form `down=`/`up=` are written in)."""
    for unit in ("G", "M", "K"):
        if n % _UNIT[unit] == 0:
            return f"{n // _UNIT[unit]}{unit}"
    return str(n)


def size_text(n: int) -> str:
    """`12582912` -> `12M`: a byte count rounded DOWN to the largest unit it fills (for status)."""
    for unit in ("G", "M", "K"):
        if n >= _UNIT[unit]:
            return f"{n // _UNIT[unit]}{unit}"
    return str(n)


def _fmt_limit(k: str, n: int) -> str:
    return _size(n) if k in ("down", "up") else str(n)


def _fmt_profile(st: dict[str, Any]) -> list[str]:
    """The profile knobs a row (or an effective view) sets, as `key=value` words."""
    parts = [f"root={'on' if st['root'] else 'off'}"] if "root" in st else []
    parts += [f"tools={','.join(st['tools'])}"] if st.get("tools") else []
    parts += [f"{k}={st[k]}" for k in cellbrowser.FIELDS if k in st]
    return parts + [f"{k}={_fmt_limit(k, st[k])}" for k in LIMIT_DEFAULTS if k in st]


def _fmt_row(st: dict[str, Any]) -> str:
    if not st:
        return "unset"
    parts = [str(st["state"])] if st.get("state") else []
    parts += [f"model={st['model']}"] if st.get("model") else []
    parts += [f"fetch={'on' if st['fetch'] else 'off'}"] if "fetch" in st else []
    parts += [f"allow={','.join(st['allow'])}"] if st.get("allow") else []
    parts += [f"project={st['project']}"] if st.get("project") else []
    parts += ["tools=-"] if st.get("tools") == [] else []  # a stored explicit "no tools"
    return " ".join(parts + _fmt_profile(st))


def image_stamp_path(cfg: Config, org: str, fleet: str = "") -> str:
    """Where provisioning records the tools its last build baked (`<cct dir>/egress/<cell>.image`).

    Written by the operator's provisioning script (never mounted into a cell), so an agent cannot
    forge it; `cct org isolation` compares it with the `tools=` setting.
    """
    return os.path.join(cfg.cct_dir, "egress", f"{cell_name(cfg, org, fleet)}.image")


def image_stamp(cfg: Config, org: str, fleet: str) -> str | None:
    """The text of the cell's build stamp; None when nothing was built or it is unreadable."""
    try:
        with open(image_stamp_path(cfg, org, fleet), encoding="utf-8") as fh:
            return fh.read()
    except (OSError, ValueError):
        return None


def image_tools(eff: dict[str, Any]) -> list[str]:
    """The catalog rows the image of a cell needs: its `tools=`, and the browser's hidden rows."""
    hidden = {"off": (), "headless": (toolscatalog.BROWSER,)}
    both = (toolscatalog.BROWSER, toolscatalog.DESKTOP)
    return [*eff["tools"], *hidden.get(eff["browser"], both)]


def image_state(cfg: Config, org: str, fleet: str, tools: list[str]) -> str:
    """`''` / `ok` / `stale` for the cell's image against its `image_tools` (see toolscatalog)."""
    return toolscatalog.image_state(tools, image_stamp(cfg, org, fleet))


def _fmt_eff(eff: dict[str, Any]) -> str:
    """One line: the box, then only what differs from the quiet defaults.

    Quiet = root off, no tools, default limits, egress none.
    """
    box = f"on, cell {eff['cell']}" if eff["state"] == "on" else "off"
    mode = eff.get("net", {}).get("mode", "none")
    profile = {
        **({"root": True} if eff["root"] else {}),
        **({"tools": eff["tools"]} if eff["tools"] else {}),
        **{k: eff[k] for k, quiet in cellbrowser.DEFAULTS.items() if eff[k] != quiet},
        **{k: eff[k] for k in LIMIT_DEFAULTS if eff[k] != LIMIT_DEFAULTS[k]},
    }
    return (
        f"{box}; model={eff['model']} fetch={'on' if eff['fetch'] else 'off'}"
        + (f" allow={','.join(eff['allow'])}" if eff["allow"] else "")
        + (f" project={eff['project']}" if eff["project"] else "")
        + "".join(f" {w}" for w in _fmt_profile(profile))
        + {"ok": " (image ok)", "stale": " (image stale: rebuild)"}.get(eff.get("image", ""), "")
        + (f" ({eff['browser_age']})" if eff.get("browser_age") else "")
        + (f" net={mode}" if mode != "none" else "")
    )


def foreign_files(folder: str) -> int:
    """How many entries under `folder` carry a setuid/setgid bit or belong to no host user.

    A `root=on` cell can chown project files to one of its subuids or plant setuid bits; this is
    `find <project> -perm /6000 -o -nouser` (status only: it never changes anything).
    """
    import pwd

    def known(uid: int) -> bool:
        try:
            pwd.getpwuid(uid)
        except KeyError:
            return False
        return True

    names = [folder]
    for here, dirs, files in os.walk(folder):  # symlinks are listed, never followed
        names += [os.path.join(here, x) for x in dirs + files]
    n = 0
    for name in names:
        try:
            st = os.lstat(name)
        except OSError:  # gone since the walk listed it (the cell is building or deleting files)
            continue
        n += bool(st.st_mode & 0o6000) or not known(st.st_uid)
    return n


def _count_foreign(cfg: Config, rows: list[dict[str, Any]], fleet: str) -> None:
    """Add `foreign_files` to each row whose cell runs `root=on` and whose project exists."""
    for r in rows:
        folder = project_dir(cfg, r["org"], fleet) if r["root"] and r["cell"] and fleet else ""
        if os.path.isdir(folder):
            r["foreign_files"] = foreign_files(folder)


def lines(cfg: Config, org: str, fleets: list[str], store: Store | None = None) -> list[str]:
    """`isolation:` lines for `cct org show/ls`: nothing for an org with nothing set.

    An old agent row is listed as not applied, so nobody takes it for a box.
    """
    store = load(cfg) if store is None else store
    out: list[str] = []
    org_eff = resolve(cfg, store, org)
    if store.get(("org", org, SETTING_KEY)) or org_eff["from"]["state"] == "legacy":
        out.append(f"isolation: {_fmt_eff(org_eff)}")
    out.extend(
        f"isolation fleet {f}: {_fmt_eff(resolve(cfg, store, org, f))}"
        for f in fleets
        if store.get(("fleet", f, SETTING_KEY))
    )
    out.extend(
        f"isolation fleet {f} agent {a}: {_not_applied(row)}"
        for f in fleets
        for a, row in agent_rows(store, f).items()
    )
    return out


def _not_applied(row: dict[str, Any]) -> str:
    return f"stored `{_fmt_row(row)}` is NOT applied (the agent gets its fleet's setting)"


def _not_human(cfg: Config) -> str:
    """Why the caller is NOT provably the human ('' when it is); the seam tests replace.

    CCT_ROUTED is dropped first: it selects the relay rule, which needs no terminal, and any
    caller can set it. So a relayed verb that asks here (`set-fleet host:name`) is refused on
    the far host when it loosens: the human runs it there.
    """
    if "CCT_ROUTED" in cfg.env:
        env = {k: v for k, v in cfg.env.items() if k != "CCT_ROUTED"}
        cfg = dataclasses.replace(cfg, env=env)
    return not_human_typed(cfg)


def not_human_typed(cfg: Config, dash_proof: str | None = None) -> str:
    """The one shared human check, as `cct model` / `cct answer` ask it (relay rule, dash token).

    Strict mode (root installed the humanproof marker): only a root-issued proof for this exact
    argv counts. Before that: the legacy FAIL-CLOSED gate (``modelswitch._human_gate``) — the
    ambient tmux server only, never the caller-configured socket, and a server that does not
    answer never proves a human. The returned string carries the PROOF the verdict used (see
    ``_proof_used``): ``legacy-bare`` for a legacy-allowed human, ``legacy`` for a refusal.
    """
    from . import humanproof, modelswitch

    if humanproof.strict():
        return humanproof.check(cfg)
    # the seam keeps its 2-argument shape: existing patches keep working when no token was given
    more = () if dash_proof is None else (dash_proof,)
    return modelswitch._not_human(cfg, None, *more)  # noqa: SLF001 -- the one shared check


def _proof_used(who: str) -> str:
    """The proof kind the human check ACTUALLY used for this verdict (for the audit row).

    ``_not_human`` returns a string carrying it; a seam patched with a plain string has no
    evidence to name, and the row then records the gate MODE exactly as before — so an agent's
    forged pass can no longer be laundered as a real proof it never had.
    """
    return getattr(who, "proof", "") or _proof_kind()


def _evidence_used(who: str) -> dict[str, Any] | None:
    """The MEASURED evidence the human check's verdict rests on (for the audit row), or None.

    The verdict's name (bare / agent-pane / unknown / ...), the ancestry chain it walked and,
    for a pane refusal, the tmux server's pid/socket and the session it found. ``None`` for a
    strict-mode verdict (the root proof is the evidence) and for a seam patched with a plain
    string, so those rows keep their old shape.
    """
    return getattr(who, "evidence", None)


def _proof_kind() -> str:
    from . import humanproof

    return "root" if humanproof.strict() else "legacy"


def who_fields(who: str) -> dict[str, str]:
    """The `by` and `proof` of an audit row: only the strict root proof names a human."""
    from . import humanproof

    if who:
        return {"by": "agent", "proof": _proof_used(who)}
    if humanproof.strict():
        return {"by": "human", "proof": _proof_used(who)}
    return {"by": "unverified", "proof": UNPROVEN}


def warn_unproven(what: str) -> None:
    """One line on stderr for every loosening that goes through without the strict proof."""
    from . import humanproof

    if not humanproof.strict():
        print(
            f"cct: warning: the strict human proof is not installed here, so this is NOT proven to"
            f" be the human ({UNPROVEN}): {what}",
            file=sys.stderr,
        )


def scope_orgs(cfg: Config, org: str, fleet: str, verb: str) -> list[str]:
    """The orgs a write at this scope can take effect under; a fleet of another org is refused.

    A fleet's row applies under the org the fleet really is in, whatever org the command names, so
    judging it under a named one would let a loosening pass as a no-op.
    """
    if not fleet:
        return [org]
    from . import limits, orgs

    home = orgs.org_of_fleet(cfg, fleet)
    if home and home != org:
        raise usage(f"cct org {verb}: fleet {fleet!r} is not in org {org} (cct org show)")
    if home:
        return [org]
    return list(dict.fromkeys([org, *sorted(limits._org_names(cfg))]))  # noqa: SLF001


def fleet_rows(cfg: Config, store: Store, org: str) -> list[str]:
    """The fleets with an isolation row that can launch under `org` (its own, or unknown ones)."""
    from . import orgs

    fleets = sorted({scope for kind, scope, _key in store if kind == "fleet"})
    return [f for f in fleets if orgs.org_of_fleet(cfg, f) in (org, None)]


def _views(cfg: Config, store: Store, org: str, fleet: str) -> list[tuple[str, str]]:
    """Every (org, fleet) whose effective setting a write at this level can change."""
    if fleet:
        return [(o, fleet) for o in scope_orgs(cfg, org, fleet, "set-isolation")]
    return [(org, ""), *((org, f) for f in fleet_rows(cfg, store, org))]


def _audit(cfg: Config, row: dict[str, Any]) -> None:
    from .jsonio import append_jsonl

    path = os.path.join(cfg.cct_dir, "isolation-audit.jsonl")
    privdirs.makedirs(cfg.cct_dir)
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    append_jsonl(path, row)


def loosens(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """What a change from effective `before` to effective `after` loosens (empty = tightening)."""
    out = []
    if before["state"] == "on" and after["state"] != "on":
        out.append("switches isolation off (removes the box)")
    if before["state"] == "on" and after["model"] != before["model"]:
        out.append(f"changes the model {before['model']} -> {after['model']} of a box that is on")
    if after["fetch"] and not before["fetch"]:
        out.append(
            "turns fetch on (the download queue, and rate-limited read access to the public web "
            "through the queue proxy)"
        )
    if after["project"] != before["project"]:
        out.append("changes the project folder the cell can reach")
    added = sorted(set(after["allow"]) - set(before["allow"]))
    if added:
        out.append("adds " + ",".join(added) + " to the allowlist")
    if after["root"] and not before["root"]:
        out.append("turns root on")
    out += [f"adds tool {t}" for t in after["tools"] if t not in before["tools"]]
    out += cellbrowser.loosens(before, after)
    out += [
        f"raises {k} {_fmt_limit(k, before[k])}->{_fmt_limit(k, after[k])}"
        for k in LIMIT_DEFAULTS
        if after[k] > before[k]
    ]
    return out


def _cell_moves(
    cfg: Config, view: tuple[str, str], before: dict[str, Any], after: dict[str, Any]
) -> list[str]:
    """What a fleet gains when a write makes it resolve to another cell (empty = nothing).

    The org's cell mounts the whole org folder, so moving there from a fleet's own cell always
    counts; the other way counts when the fleet's egress row lets out more than the org's. A fleet
    in a box only through its `container` runner row sits in the org's cell.
    """
    from . import containerrunner, egressbroker, names, orgs

    org, fleet = view
    boxed = containerrunner.row_kind(cfg, org, fleet) == "container"
    rest = (orgs.folder_of(cfg, org) or names.slug(org)) if boxed else ""
    old, new = before["cell"] or rest, after["cell"] or rest
    if not old or not new or old == new:
        return []  # on the host before (any box is tighter) or after (`loosens` says so), or same
    if "/" not in new:
        return [f"moves fleet {fleet} from its own cell {old} to the whole-org cell {new}"]
    nets = egressbroker.effective(cfg, org), egressbroker.effective(cfg, org, fleet)
    return [f"moves fleet {fleet} to cell {new}, which {why}" for why in net_loosens(*nets)]


def write_loosens(cfg: Config, store: Store, after: Store, org: str, fleet: str = "") -> list[str]:
    """What a set-isolation write (`store` -> `after`) at this level loosens, for every view."""
    out: list[str] = []
    for view in _views(cfg, store, org, fleet):
        old, new = resolve(cfg, store, *view), resolve(cfg, after, *view)
        out += [*loosens(old, new), *_cell_moves(cfg, view, old, new)]
    return list(dict.fromkeys(out))


NET_RANK = {"none": 0, "allowlist": 1, "web-vpn": 2, "full": 3}


def net_loosens(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """What a `net` row change from `old` to `new` ({mode, allow}) widens (empty = tightening)."""
    out = []
    if NET_RANK[new["mode"]] > NET_RANK[old["mode"]]:
        out.append(f"widens egress {old['mode']} -> {new['mode']}")
    added = sorted(set(new["allow"]) - set(old["allow"]))
    if added:  # also under `none`: the row keeps the list for whatever mode comes next
        out.append("adds " + ",".join(added) + " to the egress allowlist")
    # web-vpn ranks above allowlist but does not use the list: going back puts it in force
    opens = out or (old["mode"], new["mode"]) == ("web-vpn", "allowlist")
    carried = sorted(set(new["allow"]) & set(old["allow"]))
    if carried and opens and new["mode"] not in ("none", old["mode"]):
        out.append(f"puts the stored hosts {','.join(carried)} in force under {new['mode']}")
    ports = sorted(set(new.get("ports", [])) - set(old.get("ports", [])))
    if ports:  # only a web-vpn row has ports
        out.append("adds port " + ",".join(map(str, ports)))
    if new["mode"] == "web-vpn" and not out:  # even unchanged: web-vpn is always the human's
        out.append("sets egress to web-vpn")
    return out


# Cell keys have their own gated verbs (`runner`, `limits`, `sandbox` too: all can open a launch).
_VERBS = {
    "net": "cct org set-net",
    SETTING_KEY: "cct org set-isolation",
    "runner": "cct org set-runner",
    "limits": "cct org set-limits",
    "sandbox": "cct org set-sandbox",  # the vendor per-command sandbox (cct/sandbox.py)
    "private": "cct org set-private",
    "backup": "cct org set-backup",
    "fleet_id": "cct rename-fleet",  # whose transcripts a purge lists (cct/backupflag.py)
    "devices": "cct devices grant",  # the devices plugin's USB grant (plugins/devices)
}


def guarded_verb(key: str) -> str:
    """The human-gated verb that owns settings key `key` ('' when the key is a free one)."""
    if key.startswith(SETTING_KEY + "@"):
        key = SETTING_KEY
    return _VERBS.get(key, "")


def refuse_generic(key: str) -> None:
    """Refuse a generic settings write of a cell key: those go through the human-only gate."""
    verb = guarded_verb(key)
    if verb:
        raise CctError(
            f"cct settings: {key!r} is a sandbox cell key; use `{verb}` (the human-only,"
            " audited verb), not the generic settings writer",
            EXIT_BLOCKED,
        )


def gate(
    cfg: Config,
    label: str,
    verb: str,
    to: Any,
    reasons: list[str],
    hint: str = "An agent can only tighten.",
    *,
    cmd: str = "",
) -> None:
    """Audit one cell write; refuse it (EXIT_BLOCKED) when it loosens and the caller is no human.

    `cmd` is the command as typed, for a verb that is not `cct org <verb>`.
    """
    who = _not_human(cfg)
    refused = bool(reasons and who)
    _audit(
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": label,
            "verb": verb,
            "to": to,
            **who_fields(who),
            "verdict": "refused" if refused else "ok",
            **({"loosens": reasons} if reasons else {}),
            **({"evidence": ev} if (ev := _evidence_used(who)) else {}),
        },
    )
    if refused:
        raise CctError(
            f"{cmd or f'cct org {verb}'}: refused: this {'; '.join(reasons)} for {label} and only"
            f" the human may do that ({who}). {hint}",
            EXIT_BLOCKED,
        )
    if reasons:
        warn_unproven(f"{verb} {'; '.join(reasons)} for {label}")


def _hop(cfg: Config) -> str:
    """How this process got here: "relay" (a real ssh hop), "self" (one that may be ours), "".

    Read from the kernel's connection table and this process's own ancestors (the relay rule:
    root's sshd above it, no tmux server), never from SSH_CONNECTION and the like: anyone can set
    those. An agent on this host that runs `ssh localhost cct db apply` is not a hop.
    """
    from . import modelswitch, provenance

    # the table FIRST: a hop's connection is older than this process, so one that is still our
    # ancestor afterwards had its row in the table; the other way round it could be closed between
    ours = provenance.ssh_from_here()
    routed = dataclasses.replace(cfg, env={**cfg.env, "CCT_ROUTED": "1"})
    if modelswitch._human_gate(routed, None)[0]:  # noqa: SLF001 -- the one shared check
        return ""
    return "self" if ours else "relay"


def check_raw_ops(cfg: Config, ops: list[dict[str, Any]]) -> None:
    """`cct db apply --stdin`: a raw `set` op on a gated key is the human's; nothing is applied.

    A replica's own gated verbs arrive here too, over ssh, judged where they were typed (the
    evidence for it stays there: a hop has no terminal). Those pass, with an audit row that says
    so. A speed bump, not proof: docs/ISOLATION.md names the ways round it.
    """
    rows = [
        op["args"]
        for op in ops
        if (op.get("store"), op.get("op")) == ("settings", "set")
        and isinstance(op.get("args"), dict)
        and guarded_verb(str(op["args"].get("key")))
    ]
    if not rows:
        return
    label = ", ".join(dict.fromkeys(f"{r.get('scope_kind')} {r.get('scope')}" for r in rows))
    why = [f"writes {r['key']!r} past `{guarded_verb(str(r['key']))}`" for r in rows]
    to = [{k: r.get(k) for k in ("scope_kind", "scope", "key", "value")} for r in rows]
    if (hop := _hop(cfg)) != "relay":
        if hop:
            why.append(
                "came over ssh while an ssh from this host to itself is open, so it cannot count as"
                " a replica's (close that one and retry)"
            )
        gate(cfg, label, "db apply", to, list(dict.fromkeys(why)), cmd="cct db apply")
        return
    _audit(
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": label,
            "verb": "db apply",
            "to": to,
            "by": "relay",
            "proof": "judged on the sending host",
            "verdict": "ok",
        },
    )


def _profile_value(k: str, v: str) -> Any:
    """A non-empty `root=`, `tools=` or limit value, checked and typed."""
    if k == "root":
        if v not in STATES:
            raise usage("cct org set-isolation: root must be on or off")
        return v == "on"
    if k == "tools":
        names = list(dict.fromkeys(x.strip() for x in v.split(",") if x.strip()))
        if not names or not set(names) <= set(CATALOG):
            raise usage(f"cct org set-isolation: tools= takes names from: {', '.join(CATALOG)}")
        return names
    if k in cellbrowser.FIELDS:
        return cellbrowser.parse(k, v)
    if k in ("rate", "hostrate", "conns"):
        if not _COUNT.fullmatch(v):
            raise usage(f"cct org set-isolation: {k}= is a whole number of 1 or more")
        return int(v)
    m = _SIZE.fullmatch(v)  # down= / up=: the only limits left
    if not m:
        raise usage(f"cct org set-isolation: {k}= is a size such as 500M or 2G")
    return int(m[1]) * _UNIT[m[2]]


def _field_value(k: str, v: str) -> Any:
    """One `key=value` of set-isolation, checked and typed (None: empty drops the field)."""
    if not v:
        return None
    if k == "tools" and v == "-":  # explicit NO tools (an empty `tools=` drops the field: inherit)
        return []
    if k in CELL_WIDE:
        return _profile_value(k, v)
    if k == "model" and v not in MODELS:
        raise usage(f"cct org set-isolation: model must be one of {', '.join(MODELS)}")
    if k == "fetch" and v not in STATES:
        raise usage("cct org set-isolation: fetch must be on or off")
    if k == "project" and not _PROJECT.fullmatch(v):
        raise usage("cct org set-isolation: project= is ONE folder name under the org folder")
    if k == "allow":
        hosts = [x.strip() for x in v.split(",") if x.strip()]
        try:
            hosts = toolscatalog.expand_allow(hosts)  # `@pkg-mirrors` -> its hosts, at write time
        except ValueError as e:
            raise usage(f"cct org set-isolation: allow=: {e}") from None
        if not hosts or not all(_HOSTPORT.fullmatch(h) for h in hosts):
            raise usage("cct org set-isolation: allow= is host:port,host:port")
        return hosts
    return (v == "on") if k == "fetch" else v


def _parse(args: list[str]) -> tuple[str, dict[str, Any]]:
    """`[on|off|clear] [k=v ...]` -> (state word or '', field updates; None drops a field)."""
    word = ""
    upd: dict[str, Any] = {}
    for a in args:
        if a in (*STATES, "clear"):
            if word:
                raise usage("cct org set-isolation: one of on|off|clear, once")
            word = a
            continue
        k, sep, v = a.partition("=")
        if not sep or k not in FIELDS[1:]:  # every field but `state`, which is the on|off word
            raise usage(
                f"cct org set-isolation: {a!r} is not on|off|clear or one of "
                + "|".join(f"{f}=" for f in FIELDS[1:])
            )
        upd[k] = _field_value(k, v)
    if not word and not upd:
        raise usage(
            "cct org set-isolation: <org> [--fleet <fleet>] [on|off|clear] [model=<mode>] "
            "[fetch=on|off] [allow=host:port|@pkg-mirrors|@git-mirrors,...] [project=<folder>] "
            "[root=on|off] "
            "[tools=<catalog names>|-] [browser=off|headless|desktop] [browser_profile=fresh|keep] "
            "[browser_key=none|own-capped] [rate=N hostrate=N conns=N down=<size> up=<size>]"
        )
    if word == "clear" and upd:
        raise usage("cct org set-isolation: clear takes no key=value")
    return word, upd


def _refuse_agent_row(
    cfg: Config, org: str, fleet: str, agent: str, word: str, upd: dict[str, Any]
) -> None:
    """Refuse (audited, every caller) a row for one agent: no launch would apply it."""
    who = _not_human(cfg)
    _audit(
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": f"{org}/{fleet}/{agent}",
            "verb": "set-isolation",
            "to": {**({"state": word} if word else {}), **upd},
            **who_fields(who),
            "verdict": "refused",
            **({"evidence": ev} if (ev := _evidence_used(who)) else {}),
            "why": "a launch does not apply agent rows",
        },
    )
    raise usage(
        "cct org set-isolation: refused: a launch applies only org and fleet settings, so one for"
        f" agent {agent} alone would do nothing. Put it in its own fleet (`cct set-fleet {agent}"
        f" <new>`) and set that: `cct org set-isolation {org} --fleet <new> ...`"
    )


def _report_orgs(cfg: Config, want: str | None, fleet: str) -> list[str]:
    """The orgs `cct org isolation` reports.

    The one named; else every org, but `--fleet F` alone means F's owner (resolving F against
    every org printed other orgs' rows as F's).
    """
    from . import limits, orgs

    if want:
        return [want]
    if not fleet:
        return sorted(limits._org_names(cfg))  # noqa: SLF001
    owner = orgs.org_of_fleet(cfg, fleet)
    if not owner:
        raise usage(f"cct org isolation: --fleet {fleet} needs an org (no org owns that fleet)")
    return [owner]


def _show(cfg: Config, rest: list[str], fleet: str, as_json: bool, agent: str) -> int:
    """`cct org isolation [<org>] [--fleet F [--agent A]]`: what a launch there gets."""
    from . import egressbroker, orgs

    want = orgs.resolve_org(cfg, rest[0]) if rest else None
    if rest and want is None:
        raise usage(f"cct org isolation: no such org {rest[0]!r} (cct org ls)")
    store = load(cfg)
    names = _report_orgs(cfg, want, fleet)
    rows = [
        {
            "org": o,
            **eff,
            "image": image_state(cfg, o, fleet, image_tools(eff)),
            "browser_age": cellbrowser.age_text(eff, image_stamp(cfg, o, fleet)),
            "net": egressbroker.effective(cfg, o, fleet),
        }
        for o in names
        for eff in [resolve(cfg, store, o, fleet, agent)]
    ]
    _count_foreign(cfg, rows, fleet)
    old_row = agent_rows(store, fleet).get(agent)
    if old_row:
        for r in rows:
            r["agent_row_not_applied"] = old_row
    if as_json:
        print(json.dumps({"orgs": rows}))
        return 0
    for r in rows:
        n = r.get("foreign_files")
        note = f"  [{n} setuid/setgid/nouser files in the project]" if n else ""
        print(f"{r['org']:<20} {_fmt_eff(r)}{note}")
    if old_row:
        print(f"agent {agent}: {_not_applied(old_row)}")
    return 0


def command(
    cfg: Config, sub: str, rest: list[str], fleet: str, as_json: bool, agent: str = ""
) -> int:
    """`cct org set-isolation <org> ...` and `cct org isolation [<org>]`."""
    from . import orgs, settings

    if agent and not fleet:
        raise usage(f"cct org {sub}: --agent needs --fleet (an agent lives in a fleet)")
    if sub == "set-isolation":
        if not rest:
            _parse([])
        org = orgs.resolve_org(cfg, rest[0])
        if org is None:
            raise usage(f"cct org set-isolation: no such org {rest[0]!r} (cct org ls)")
        word, upd = _parse(rest[1:])
        if agent and word != "clear":  # `clear` stays: it removes a row an older cct stored
            _refuse_agent_row(cfg, org, fleet, agent, word, upd)
        kind, scope = ("fleet", fleet) if fleet else ("org", org)
        key = agent_key(agent) if agent else SETTING_KEY
        store = load(cfg)
        if word == "clear":
            new: dict[str, Any] = {}
        else:
            new = {**store.get((kind, scope, key), {}), **upd}
            new = {k: v for k, v in new.items() if v is not None}
            if word:
                new["state"] = word
        after = {**store, (kind, scope, key): new}
        label = f"{org}/{fleet}/{agent}".rstrip("/") if fleet else org
        cellbrowser.check_write(cfg, _views(cfg, store, org, fleet), store, after, label, new)
        from . import privacy

        hides, opens = privacy.isolation_moves(cfg, (kind, scope, key), new)
        reasons = write_loosens(cfg, store, after, org, fleet) + privacy.move_reasons(hides, opens)
        gate(cfg, label, "set-isolation", new or "clear", reasons)
        settings.set_value(cfg, kind, scope, key, new)
        privacy.refresh_mirror(cfg)
        who_at = f"{kind} {scope}" + (f" agent {agent}" if agent else "")
        print(f"cct org: {who_at} isolation: {_fmt_row(new)}")
        for line in cellbrowser.notes(resolve(cfg, after, org, fleet)):
            print(f"NOTE: {line}")
        for line in privacy.backup_notes(cfg, hides):
            print(line)
        return 0
    return _show(cfg, rest, fleet, as_json, agent)


# Named profiles are recipes, not a resolution layer: the lines go through the usual human gate.
PRESETS: dict[str, tuple[str, ...]] = {
    # explicit values for EVERY cell-wide knob: `tools=-` is "no tools" (an empty `tools=` would
    # only drop the field, and the fleet would inherit the org's), the limits are the defaults
    "locked": (
        "set-isolation {t} root=off tools=- rate=60 hostrate=20 conns=16 down=2G up=200M",
        "set-net {o} none",
    ),
    "builder": (
        "set-isolation {t} root=on",
        "set-net {o} allowlist allow=@pkg-mirrors",
    ),
    "web-vpn": ("set-isolation {t} root=on", "set-net {o} web-vpn"),
    "browser": (
        "set-isolation {t} on model=local fetch=off root=off tools=- browser=headless"
        " browser_profile=fresh browser_key=none rate=60 hostrate=20 conns=16 down=2G up=200M",
        "set-net {o} web-vpn",
        "set-limits {o} mem=6G",
        "# optional, the human's own decision (the VPN exit is shared): heavy pages open more",
        "# connections than the caps above allow, and then load only partly:",
        "# set-isolation {t} rate=240 hostrate=60",
        "# brief: " + cellbrowser.BRIEF,
    ),
}


def cell_profile(rest: list[str], fleet: str) -> int:
    """`cct org cell-profile show [<name> [<org>]] [--fleet F]`: print a preset, run nothing."""
    if not rest or rest[0] != "show":
        raise usage(
            "cct org cell-profile: show [locked|builder|web-vpn|browser] [<org>] [--fleet <fleet>]"
        )
    if len(rest) < 2:
        print("cell profiles: " + ", ".join(PRESETS))
        return 0
    if rest[1] not in PRESETS:
        raise usage(f"cct org cell-profile: {rest[1]!r} is not one of {', '.join(PRESETS)}")
    org = rest[2] if len(rest) > 2 else "<org>"
    suffix = f" --fleet {fleet}" if fleet else ""
    for raw in PRESETS[rest[1]]:
        mark, line = ("# ", raw[2:]) if raw.startswith("# set-") else ("", raw)
        if line.startswith("#"):
            print(line)
            continue
        verb, _, tail = line.format(t=org, o=org).partition(" ")
        head, _, more = tail.partition(" ")
        print(f"{mark}cct org {verb} {head}{suffix}" + (f" {more}" if more else ""))
    return 0
