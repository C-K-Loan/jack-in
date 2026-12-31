"""The container runner: an org's agents live in ONE long-lived rootless Podman container.

Series PR B1 (settings, flag, argv generation). The launch wiring and `cct-enter` v2 are B2.

  cct org set-runner <org> [--fleet F] scope|container|clear     (scoped setting `runner`)
  cct org runner [<org>] [--json]                                what each org says + the flag

The setting is per org or fleet (a resume must relaunch the same way and the mapping has no
field for a per-agent choice), so a sub-fleet can be the contained one. FLAG `CCT_RUNNER_CONTAINER`
=on, default OFF. NEVER FAIL-OPEN: an org that says `container` with the flag off, or an engine the
image does not carry, is REFUSED at launch (`refusal`), never started on the host.

The container: read-only root, every capability dropped, no-new-privileges, NO network namespace
(`--network=none`: all egress goes through the per-org broker, series PR C), `--userns=keep-id`
(no root in it), limits from the org's slice (`cct org limits`), the org folder bind-mounted at
the SAME absolute path, a private state dir as HOME, the provider key as a podman secret. Nothing
else of the host is visible: no ~/.cct, no ssh, no other org.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from typing import TYPE_CHECKING, Any

from . import cellbrowser, runnerplan, toolscatalog
from .errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_USAGE, CctError, usage

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .config import Config

# What a contained agent can plant in a folder the host also uses (Opus F05). This module closes
# what it can: `.git/hooks` is read-only inside the box (below), and cct's OWN git calls on org
# folders go through cct/gitsafe.py (nothing the repo's config or attributes name is run).
# RESIDUAL, by design and written down: `.claude/settings*.json` hooks, `.envrc`, Makefile and
# package scripts, `node_modules/.bin`, `.git/config` are files the agent legitimately edits;
# anything a HUMAN or a host agent then runs from there runs as the host user. Treat a contained
# org's folders as untrusted input until reviewed; the container protects the host from the agent
# while it runs, not the host's later use of what it wrote.
__all__ = [
    "TRANSMIT",
    "ContainerRunner",
    "command",
    "devices_marker",
    "devices_rows",
    "effective",
    "enter_argv",
    "launch_view",
    "refusal",
    "run_argv",
    "wanted",
]  # fmt: skip

SETTING_KEY = "runner"
KINDS = ("scope", "container")
IMAGE = "cct-org-agent"
# The devices plugin's grant (plugins/devices; the settings key the plugin's human-only
# verb writes). The runner reads it, resolves the by-id paths to live nodes and passes
# `--device=<node>:/dev/cct/dev<n>` — a STABLE in-box path, so a replug that renames the
# ttyACMx never reaches the cell tooling. The transmit filter mode rides along as env.
DEVICES_KEY = "devices"
TRANSMIT = ("filtered", "full")
# The cell profile is podman's OWN default profile (read from the host at build time) PLUS our
# extra rules. It used to be built from scratch with defaultAction ALLOW, which REPLACED podman's
# default: io_uring_setup, bpf and perf_event_open then reached the kernel (E2E-PROFILES P2).
# FAIL CLOSED: a missing or unparseable default, or one whose default action is permissive, is an
# error -- never a fallback to a profile that allows more.
DEFAULT_SECCOMP = "/usr/share/containers/seccomp.json"
# Red-team FINDING 1: `unshare --user --map-root-user` (and the raw clone/unshare syscalls with
# CLONE_NEWUSER) worked inside the box even with every capability dropped -- an unprivileged user
# namespace, root-mapped only within it, but still worth closing (several container-breakout CVEs
# chain through one). `clone3` takes its flags inside a struct seccomp cannot inspect, so it is
# blocked outright (glibc >= 2.34 falls back to clone()/fork() when clone3 is unavailable); `clone`
# and `unshare` are arg-masked for CLONE_NEWUSER (0x10000000) specifically, so a plain fork() is
# unaffected. On top of that, explicit denies for the kernel surface that is an LPE route once a
# cell has namespaced caps: io_uring, bpf, keyctl/add_key/request_key, userfaultfd.
_CLONE_NEWUSER = 0x10000000
_ENOSYS = 38  # glibc's clone3 probe (used for pthread_create too, not just namespaces) falls
# back to clone()/fork() ONLY on ENOSYS; the default errno (EPERM) reads as a hard failure and
# crashed node's own thread pool in testing (uv_thread_create -> clone3 -> EPERM -> abort).
_EPERM = 1
_DENY_EPERM = ("bpf", "keyctl", "add_key", "request_key", "userfaultfd")
_DENY_ENOSYS = ("io_uring_setup", "io_uring_enter", "io_uring_register")  # liburing falls back
_DENIED = frozenset(_DENY_EPERM + _DENY_ENOSYS + ("clone", "clone3", "unshare"))
_PERMISSIVE = ("SCMP_ACT_ALLOW", "SCMP_ACT_LOG", "SCMP_ACT_NOTIFY", "SCMP_ACT_TRACE")


def _newuser_rule(datum: int, action: str) -> dict[str, Any]:
    return {
        "names": ["clone", "unshare"],
        "action": action,
        "args": [
            {
                "index": 0,
                "value": _CLONE_NEWUSER,  # the MASK (crun: value=mask, valueTwo=datum)
                "valueTwo": datum,
                "op": "SCMP_CMP_MASKED_EQ",
            }
        ],
    }


# ORDER MATTERS (measured against crun/libseccomp on this host): our rules go BEFORE the default's.
# The arg-masked clone/unshare deny and its complement allow are disjoint (NEWUSER bit set / clear),
# and clone3 is ENOSYS, never EPERM; a plain thread pool's clone3 then falls back to clone() and
# works. Making clone3 EPERM, or dropping the complement allow, silently breaks every node-based
# sandbox org; the startup regression test is what actually catches that, not this comment.
EXTRA_RULES: list[dict[str, Any]] = [
    _newuser_rule(_CLONE_NEWUSER, "SCMP_ACT_ERRNO"),
    _newuser_rule(0, "SCMP_ACT_ALLOW"),
    {"names": ["clone3"], "action": "SCMP_ACT_ERRNO", "errnoRet": _ENOSYS},
    {"names": list(_DENY_ENOSYS), "action": "SCMP_ACT_ERRNO", "errnoRet": _ENOSYS},
    {"names": list(_DENY_EPERM), "action": "SCMP_ACT_ERRNO", "errnoRet": _EPERM},
]


def seccomp_profile(default_path: str = "") -> dict[str, Any]:
    """Podman's default profile (read now from `default_path`) plus `EXTRA_RULES`; fail CLOSED.

    The syscalls we deny or re-rule are stripped from the default's own entries first, so no
    default rule can contradict ours. Raises CctError if the default is missing, unparseable,
    shaped wrong, or permissive by default.
    """
    default_path = default_path or DEFAULT_SECCOMP

    def bad(why: str) -> CctError:
        return CctError(
            f"cct: cannot build the cell seccomp profile from {default_path}: {why}"
            " (refusing to start a cell with a looser profile)",
            EXIT_FAILED,
        )

    try:
        with open(default_path, encoding="utf-8") as fh:
            base = json.load(fh)
    except (OSError, ValueError) as exc:
        raise bad(str(exc)) from exc
    if not isinstance(base, dict) or not isinstance(base.get("syscalls"), list):
        raise bad("no `syscalls` list")
    if base.get("defaultAction") in (None, *_PERMISSIVE):
        raise bad(f"its default action is {base.get('defaultAction')!r}, not a deny")
    kept: list[Any] = []
    for entry in base["syscalls"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("names"), list):
            raise bad("a syscalls entry has no `names` list")
        names = [n for n in entry["names"] if n not in _DENIED]
        if names:
            kept.append({**entry, "names": names})
    return {**base, "syscalls": [*EXTRA_RULES, *kept]}


def seccomp_text() -> str:
    """The profile file's exact content (cct writes it; provisioning installs it root-owned)."""
    return json.dumps(seccomp_profile(), indent=2) + "\n"


def seccomp_profile_path(cfg: Config, org: str = "", fleet: str = "") -> str:
    """Write `seccomp_profile()` and return its path: the cell's own, else the shared one.

    A fleet cell provisioned at its cell root (`isolation.migrated`) gets
    `<cell root>/seccomp.json`,
    OUTSIDE /home, readable by its user through the cell root's walk-through ACL. Any other cell
    keeps the shared `<CCT_DIR>/seccomp-no-userns.json`. World-readable either way: the org user
    must be able to read it. Idempotent: only rewritten when the content on disk differs.
    """
    from . import isolation

    if isolation.migrated(cfg, org, fleet):
        path = os.path.join(isolation.cell_root(cfg, org, fleet), "seccomp.json")
    else:
        path = os.path.join(cfg.cct_dir, "seccomp-no-userns.json")
    content = seccomp_text()
    try:
        with open(path, encoding="utf-8") as fh:
            current = fh.read()
    except OSError:
        current = None
    if current != content:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    return path


# what the image carries (versions pinned in its Containerfile). NOT codex: its ChatGPT login is a
# rotating OAuth credential (the refresh token is rewritten on use), and cct never copies a
# rotating credential into a container (a refresh in the box would invalidate the host's login).
# A key-based codex path is the operator's decision; until then a codex launch in a container org
# is refused by name.
ENGINES = ("opencode", "claude")
# Credentials are podman secrets of the org user, added by `cct-enter --ensure` for the ones that
# exist (name -> how the container sees it). cct puts NONE on a command line; the table is
# mirrored by the root-owned script (runnerplan._ENTER_SCRIPT), which is what enforces it.
SECRETS = {
    "mistral_key": ("env", "MISTRAL_API_KEY"),  # opencode on a mistral/ model
    # ONLY a long-lived `claude setup-token` token (it does not rotate). Never the host account's
    # ~/.claude credentials or an access token copied out of them: those refresh and rotate.
    "claude_token": ("env", "CLAUDE_CODE_OAUTH_TOKEN"),
    # the sandbox torrent-queue proxy's header token (`cct-fetch add|status` in the box). Present
    # only in an org whose user was given it; the org's egress allowlist must also name the proxy.
    "torrent_token": ("env", "CCT_FETCH_TOKEN"),
    # where that proxy is (host:port; no default)
    "fetch_addr": ("env", "CCT_FETCH_ADDR"),
    # optional: the finished-downloads folder on that host, only printed by `cct-fetch status`
    "fetch_done_dir": ("env", "CCT_FETCH_DONE_DIR"),
    # the sandbox model key (OpenRouter): opencode's own provider reads this variable
    "openrouter_key": ("env", "OPENROUTER_API_KEY"),
    # (a local model needs no key)
}
STATE = "/state"
PROXY = "http://127.0.0.1:3128"
_SAFE = re.compile(r"^/[A-Za-z0-9._/-]+$")
_FWD = re.compile(r"^127\.0\.0\.1:[1-9][0-9]{0,4}$")


def flag_on(cfg: Config) -> bool:
    """`CCT_RUNNER_CONTAINER=on` (default off)."""
    return (cfg.env.get("CCT_RUNNER_CONTAINER") or "").strip().lower() == "on"


def _row_word(row: dict[str, Any]) -> str:
    """The runner one row names ('' = cleared). FAILS CLOSED: a damaged row reads `container`."""
    from . import settings

    if not _damaged_runner(row):
        return str(row["value"].get("kind", ""))  # '' = `set-runner clear`
    settings.note_damaged(row, "refuses every launch", "runner")
    return "container"


def _stored(cfg: Config, kind: str, scope: str) -> str:
    from . import settings

    row = settings.find(cfg, kind, scope, SETTING_KEY)
    return _row_word(row) if row else ""


def refuse_damaged(cfg: Config, org: str, fleet: str = "") -> None:
    """Refuse a launch while a `runner` or `sandbox` row that applies to it is damaged."""
    from . import sandbox, settings

    for kind, scope in (("org", org), ("fleet", fleet)):
        if not scope:
            continue
        for key, bad in ((SETTING_KEY, _damaged_runner), (sandbox.SETTING_KEY, sandbox.damaged)):
            row = settings.find(cfg, kind, scope, key)
            if row and bad(row):
                raise CctError(
                    f"cct: the {key} row of {kind} {scope} is damaged, so how this agent must be"
                    f" confined is unknown. Set it again with `cct org set-{key}`. Not starting"
                    " an agent that might run unconfined.",
                    EXIT_FAILED,
                )


def _damaged_runner(row: dict[str, Any]) -> bool:
    val = row.get("value")
    if not isinstance(val, dict):
        return True
    return val != {} and not (isinstance(val.get("kind"), str) and val["kind"] in KINDS)


def row_kind(cfg: Config, org: str, fleet: str = "") -> str:
    """What the runner rows alone say (isolation not counted): the fleet's word, else the org's."""
    return (
        (_stored(cfg, "fleet", fleet) if fleet else "")
        or (_stored(cfg, "org", org) if org else "")
        or "scope"
    )


def effective(cfg: Config, org: str, fleet: str = "") -> str:
    """`scope` (the default) or `container`: the fleet's word, else the org's.

    An isolated cell (`cct org set-isolation ... on`, cct/isolation.py) is always `container`:
    isolation on means the box, whatever the runner row says (never fail-open).
    """
    from . import isolation

    if org and isolation.enabled(cfg, org, fleet):
        return "container"
    return row_kind(cfg, org, fleet)


def _within(folder: str, path: str) -> bool:
    return path == folder or path.startswith(folder + os.sep)


def _orgs_of_cwd(cfg: Config, cwd: str) -> list[str]:
    """The orgs whose folder holds `cwd`: where it REALLY is first, then the path as written.

    A symlink (or `link/..`) elsewhere leads into an org folder without naming it. The path as
    written still counts: `<org>/<project>` may itself be a link to a cell's project folder, and
    a contained agent can turn a folder of its own into a link that leads out.
    """
    from . import limits, orgs

    if not cwd:
        return []
    real, said = os.path.realpath(cwd), os.path.abspath(cwd)
    really, written = [], []
    for org in sorted(limits._org_names(cfg)):  # noqa: SLF001
        folder = orgs.folder_of(cfg, org)
        if not folder:
            continue
        at = os.path.join(os.path.abspath(cfg.agent_root), folder)
        if _within(os.path.realpath(at), real):
            really.append(org)
        if _within(at, said):
            written.append(org)
    return list(dict.fromkeys([*really, *written]))


def _org_of_cwd(cfg: Config, cwd: str) -> str:
    """The org whose folder holds `cwd` (''= not under any org folder)."""
    return next(iter(_orgs_of_cwd(cfg, cwd)), "")


def _any_container(cfg: Config) -> bool:
    """True when ANY org or fleet is set to `container` (or the settings cannot be read)."""
    from . import settings

    try:
        rows = settings._rows(cfg)  # noqa: SLF001 -- the store's own reader
    except Exception:  # noqa: BLE001 -- unreadable settings: cannot rule out a container
        return True
    return any(
        r["scope_kind"] in ("org", "fleet")
        and (
            (r["key"] == SETTING_KEY and _row_word(r) == "container")
            or (
                (r["key"] == "isolation" or r["key"].startswith("isolation@"))
                and isinstance(r.get("value"), dict)
                and r["value"].get("state") == "on"
            )
        )
        for r in rows
    )


def launch_org(cfg: Config, fleet: str, cwd: str = "", *, strict: bool = True) -> str:
    """The org a launch belongs to, from its fleet, else the folder it runs in. FAILS CLOSED.

    An org that cannot be derived (fleet unknown or the registry unreachable, no cwd under an
    org folder) used to read as '' and so as `scope`: a contained org's agent then started on
    the host with the login user's rights. With `strict`, an unknown org is refused whenever any
    org or fleet has a `container` setting, since this launch might be that one.
    """
    from . import orgs

    if fleet and strict:
        # A NAMED fleet decides its org. A replica may not have it yet (nor its `container`
        # row), so pull before looking at anything else; the folder must not stand in for it.
        org, note = orgs.after_pull(cfg, lambda: orgs.org_of_fleet(cfg, fleet))
        if org:
            return org
        if note or _any_container(cfg):
            raise _unknown_org(fleet, cwd, note)
        return _org_of_cwd(cfg, cwd)  # nothing is contained: the folder can only add limits
    org = (orgs.org_of_fleet(cfg, fleet) if fleet else None) or _org_of_cwd(cfg, cwd)
    if org or not strict or not _any_container(cfg):
        return org or ""
    org, note = orgs.after_pull(cfg, lambda: _org_of_cwd(cfg, cwd))
    if org:
        return org
    raise _unknown_org(fleet, cwd, note)


def _unknown_org(fleet: str, cwd: str, note: str) -> CctError:
    return CctError(
        "cct: container runner: cannot tell which org this launch belongs to (fleet "
        f"{fleet or '(none)'}, directory {cwd or '(none)'}) and it might be one that runs in a "
        "container: refusing to start an agent that might run unconfined. Give a fleet that an "
        f"org owns, or run it inside its org folder without one.{note}",
        EXIT_FAILED,
    )


def _contained(cfg: Config, org: str, fleet: str) -> bool:
    return effective(cfg, org, fleet) == "container"


def _under(folder: str, cwd: str) -> bool:
    return bool(cwd) and os.path.realpath(cwd).startswith(os.path.realpath(folder) + os.sep)


def launch_view(
    cfg: Config,
    fleet: str,
    cwd: str = "",
    *,
    strict: bool = True,
    guards: Callable[[Config, str, str], bool] = _contained,
) -> tuple[Config, str]:
    """`(the configuration, the org)` this launch's protection is read from; use THAT config.

    The caller's environment can point `cfg` away from the host's registry, so every view of it
    (`hostcfg`) is asked, the host's own first, and the first one where `guards(view, org, fleet)`
    holds wins. None does: `cfg` itself. With `strict`, a registry or settings store that cannot
    be read refuses the launch. For sessions kept under another HOME the account's own view comes
    before that home's, whose looser setting could otherwise win; it counts when it names the
    launch's org, and must be readable for a launch in its org folders.
    Without a known fleet, every org the directory may belong to is asked (`_orgs_of_cwd`).
    """
    from . import hostcfg, orgs, settings

    try:
        account = hostcfg.account_view(cfg)
        views = [(v, True) for v in hostcfg.registries(cfg)]
    except CctError:  # a profile that cannot say where the registry is
        if strict:
            raise
        return cfg, launch_org(cfg, fleet, cwd, strict=False)
    for view, own in [*([(account, False)] if account else []), *views]:
        try:
            orgs.registry_doc(view)
            settings.rows(view)
        except Exception as e:
            if strict and (own or _under(view.agent_root, cwd)):
                raise CctError(
                    f"cct: cannot read this host's org registry and settings ({e}): refusing to"
                    " start an agent that might run unconfined. If this host has no cct database,"
                    " say `CCT_DB=off` in its profile (~/.cct/config).",
                    EXIT_FAILED,
                ) from e
            continue
        org = launch_org(view, fleet, cwd, strict=strict and own)
        known = bool(fleet) and orgs.org_of_fleet(view, fleet)
        for one in [org] if known else dict.fromkeys([org, *_orgs_of_cwd(view, cwd)]):
            if guards(view, one, fleet):
                return view, one
    return cfg, launch_org(cfg, fleet, cwd, strict=strict)


def wanted(cfg: Config, org: str, fleet: str = "") -> bool:
    """True when this launch must run in the org container (setting AND flag)."""
    return flag_on(cfg) and effective(cfg, org, fleet) == "container"


def _preflight(cfg: Config, org: str, fleet: str) -> None:
    """REFUSE a cell that lacks a plugin it asks for, or whose model address nobody approved."""
    from . import isolation, plugins, sandboxmodel

    eff = isolation.effective_sandbox(cfg, org, fleet)
    if eff["state"] != "on":
        return
    who = f"org {org}" + (f"/fleet {fleet}" if fleet else "")
    if eff["fetch"]:
        plugins.require(cfg, "fetch", f"the cell of {who} has fetch on: it")
    sandboxmodel.check_route(cfg, org, fleet)


def refusal(cfg: Config, engine: str, org: str, fleet: str = "") -> str:
    """Why this launch must NOT start (''= fine): the setting says container but it cannot."""
    refuse_damaged(cfg, org, fleet)
    if effective(cfg, org, fleet) != "container":
        return ""
    who = f"org {org or '(none)'}" + (f"/fleet {fleet}" if fleet else "")
    fix = f"`cct org set-runner {org} scope`"
    if not flag_on(cfg):
        return (
            f"the runner for {who} is `container` but CCT_RUNNER_CONTAINER is not on here."
            f" Turn it on, or {fix}. Not starting an agent that would run unconfined."
        )
    if engine not in ENGINES:
        return (
            f"the runner for {who} is `container` but the org image carries only"
            f" {', '.join(ENGINES)}, not '{engine}'. Use one of them (`--engine`), or {fix}."
        )
    _preflight(cfg, org, fleet)  # raises: preflight, before anything is stopped
    return ""


def _safe_path(p: str, what: str) -> str:
    if not _SAFE.fullmatch(p) or ".." in p.split("/"):
        raise CctError(f"cct: container runner: {what} {p!r} is not a plain absolute path", 2)
    return p


def _resolve_in(root: str, path: str) -> str:
    """`path` with every symlink resolved, spelled under `root`; '' when it leaves `root`.

    The ONE symlink rule of a cell (git hook overlays, `confine`, the cwd in the box): resolve
    once, use only the resolved path, and refuse what ends up outside the folder the box mounts.
    """
    base, real = os.path.realpath(root), os.path.realpath(path)
    if real != base and not real.startswith(base + os.sep):
        return ""
    return root + real[len(base) :]


def hook_overlays(orgdir: str) -> list[str]:
    """Existing `.git/hooks` dirs under the org folder (it, and one level of projects).

    Mounted read-only OVER the rw org folder, so the agent cannot plant a hook the next host
    `git commit` would run. Only what exists when the container is CREATED: a project made later
    is covered after the next recreate (the overlays are not part of cct-enter's signature, so
    adding a project never makes the existing container refuse).

    The folder is writable from inside the box, so a mount source is always the RESOLVED path: a
    project that is a symlink to another one gets that one's overlay, and one that leaves the
    folder gets none (a warning says so). The box can write such a target only when it is in the
    cell's own `$HOME/state`: treat that like the other files an agent can plant (cct/gitsafe.py).
    """
    projects = sorted(
        d for d in (os.listdir(orgdir) if os.path.isdir(orgdir) else []) if d[0] != "."
    )
    found = [
        os.path.join(orgdir, ".git", "hooks"),
        *(os.path.join(orgdir, d, ".git", "hooks") for d in projects),
    ]
    out: dict[str, None] = {}
    skipped = []
    for h in filter(os.path.isdir, found):
        real = _resolve_in(orgdir, h)
        if not real.endswith("/.git/hooks"):  # cct-enter's signature exempts only this name
            skipped.append(h)
        elif _SAFE.fullmatch(real):
            out[real] = None
    if skipped:
        more = f" and {len(skipped) - 3} more" if len(skipped) > 3 else ""
        print(
            f"cct: WARN: no read-only mount for {', '.join(map(repr, skipped[:3]))}{more}: a"
            f" symlink takes it out of {orgdir} or to a folder that is not a .git/hooks",
            file=sys.stderr,
        )
    return list(out)


# `root=on` (CELL-PROFILES-DESIGN 2.1): root INSIDE the cell's own rootless container. With no
# `--userns` flag podman's rootless default maps container uid 0 to the cell uid on the host and
# 1.. to its subuids (no mapping to a login user or root exists; `keep-id:uid=0,gid=0` fails on
# podman 4.9.3 with a gid_map error, proven live), the eight capabilities are all namespaced, and
# cct-enter v13 pins this exact string.
ROOT_CAPS = "CHOWN,DAC_OVERRIDE,FOWNER,FSETID,SETUID,SETGID,SETFCAP,KILL"


def devices_rows(cfg: Config) -> dict[str, dict[str, Any]]:
    """Every fleet's devices grant as `{fleet: {paths, transmit}}` ({} when none).

    The plugin's `ls` and `doctor hid-lockdown` read this; the runner's own path is
    `_devices_spec`, which is the strict one. A row without paths is no grant.
    """
    from . import settings

    out: dict[str, dict[str, Any]] = {}
    for r in settings._rows(cfg):  # noqa: SLF001 -- the store's own reader
        val = r.get("value")
        if (
            r.get("scope_kind") == "fleet"
            and r.get("key") == DEVICES_KEY
            and isinstance(val, dict)
            and val.get("paths")
        ):
            out[str(r["scope"])] = {
                "paths": [str(p) for p in val["paths"]],
                "transmit": val.get("transmit") or "filtered",
            }
    return out


def devices_marker(cfg: Config, org: str, fleet: str) -> tuple[list[str], str] | None:
    """The root-owned devices marker: `(by-id paths, transmit)` or None when absent.

    `<cell root>/devices` is provisioned by the human (the grant verb prints the sudo tee
    step) and is what cct-enter v17 enforces per `--device=` flag and per device-node
    `--volume` (plus its own live hid-lockdown helper run): root ownership is what a
    same-uid agent cannot forge. FAILS CLOSED: a marker line that is neither a comment, a
    `transmit=` line nor a /dev/ path is a refusal, never a silent skip.
    """
    from . import isolation

    path = os.path.join(isolation.cell_root(cfg, org, fleet), "devices")
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    paths: list[str] = []
    transmit = "filtered"
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("transmit="):
            v = s.partition("=")[2]
            if v not in TRANSMIT:
                raise CctError(
                    f"cct: {path}: transmit must be one of {', '.join(TRANSMIT)}, not {v!r}"
                    " — re-run the grant's provisioning step",
                    EXIT_BLOCKED,
                )
            transmit = v
            continue
        if not s.startswith("/") or ".." in s or " " in s:
            raise CctError(
                f"cct: {path}: {s!r} is neither an absolute device path nor a transmit= line"
                " — re-run the grant's provisioning step",
                EXIT_BLOCKED,
            )
        paths.append(s)
    return paths, transmit


def _lockdown(cfg: Config, paths: list[str]) -> None:
    """Re-run the devices plugin's hid-lockdown check NOW (r1-1: never a cached pass).

    The check lives in the plugin (`plugins/devices/lockdown.py`); the runner reaches it
    through the loader — so a host that grants devices must keep `devices` in CCT_PLUGINS,
    and a grant on a host without the plugin REFUSES every launch (fail closed). That refusal
    is made HERE: `plugins.load` only warns about an absent plugin and returns. Warnings
    print to stderr; a single FAIL refuses.
    """
    import sys

    from . import plugins

    plugins.load(cfg)  # idempotent; a broken plugin raises, an absent one is only warned about
    if "devices" not in plugins._loaded:  # noqa: SLF001 -- what LOADED, not what was asked for
        raise CctError(
            "cct: this cell has a devices grant but the devices plugin is not loaded (not in"
            " CCT_PLUGINS, or not installed) — hid-lockdown cannot be re-verified at spawn;"
            " refusing. Install it and add devices to CCT_PLUGINS, or clear the grant.",
            EXIT_BLOCKED,
        )
    lockdown = sys.modules.get("cct_plugin_devices.lockdown")
    if lockdown is None:
        raise CctError(
            "cct: the devices plugin loaded but its lockdown module is missing — refusing",
            EXIT_BLOCKED,
        )
    res = lockdown.check(paths)
    for w in res.warns:
        print(f"cct: devices WARN: {w}", file=sys.stderr)
    if not res.ok:
        raise CctError(
            "cct: hid-lockdown FAILED at spawn — refusing to start a cell with USB"
            " devices:\n  " + "\n  ".join(res.fails),
            EXIT_BLOCKED,
        )


def _devices_spec(cfg: Config, org: str, fleet: str) -> tuple[list[str], str] | None:
    """The cell's granted devices as (resolved nodes, transmit); None when there is no grant.

    FAILS CLOSED on everything (r1-1): a broken row, a missing or mismatched root-owned
    marker, a hid-lockdown check that fails NOW (re-run at EVERY spawn — a grant is never
    a cached pass), and a device that is not plugged in right now all refuse the launch.
    """
    from . import settings

    row = settings.stored(cfg, "fleet", fleet, DEVICES_KEY)
    if not isinstance(row, dict) or not row.get("paths"):
        return None
    paths = row.get("paths")
    transmit = row.get("transmit") or "filtered"
    if (
        not isinstance(paths, list)
        or not paths
        or not all(isinstance(p, str) and p for p in paths)
        or transmit not in TRANSMIT
    ):
        raise CctError(
            f"cct: cell {org}/{fleet} has a broken {DEVICES_KEY!r} settings row — re-run the"
            f" grant: `cct devices grant {org} --fleet {fleet} devices=...`",
            EXIT_BLOCKED,
        )
    marker = devices_marker(cfg, org, fleet)
    if marker is None:
        raise CctError(
            "cct: the root-owned devices marker is missing — run the grant's provisioning"
            " step (`cct devices grant` prints it; it needs sudo)",
            EXIT_BLOCKED,
        )
    if marker != (paths, transmit):
        raise CctError(
            f"cct: the root-owned devices marker does not match the devices grant of"
            f" {org}/{fleet} — re-run the grant and its marker step",
            EXIT_BLOCKED,
        )
    _lockdown(cfg, paths)
    nodes: list[str] = []
    for p in paths:
        real = os.path.realpath(p)
        try:
            st = os.stat(real)
        except OSError:
            st = None
        if st is None or not stat.S_ISCHR(st.st_mode):
            raise CctError(
                f"cct: granted device {p} is not present as a device node right now — plug"
                f" it in and run `cct devices reattach {org} --fleet {fleet}` (human)",
                EXIT_BLOCKED,
            )
        nodes.append(real)
    return nodes, transmit


def run_argv(
    user: str,
    orgdir: str,
    userhome: str,
    limits: dict[str, Any],
    image: str = IMAGE,
    sockdir: str = "",
    seccomp: str = "",
    model_fwd: str = "",
    root: bool = False,
    tools: Sequence[str] = (),
    devices: Sequence[str] = (),
    transmit: str = "",
) -> list[str]:
    """The hardened `podman run` that creates the org container (named like its user).

    Pure: nothing is executed. `limits` is `limits.effective(...)` (bytes, counts). `seccomp`,
    when given, is a path to a profile (sandbox orgs: `seccomp_profile_path`) -- never a
    constant string built here, so a bad path fails loudly at `_safe_path` rather than silently.
    `model_fwd` (`127.0.0.1:<port>`, cells) makes the in-box forwarder listen on that
    loopback port and CONNECT it through the broker, so a model SDK that speaks plain http to it
    reaches the host's path filter (the broker's allowlist still decides; Fable review MUST-FIX 5).
    `root` (profile `root=on`) swaps the read-only root and the plain keep-id for a writable layer
    and root inside the cell's own user namespace (podman's rootless default userns,
    `ROOT_CAPS`); everything else stays: no network, no-new-privileges, the seccomp profile, the
    same mounts. It never adds a host socket or another container. `tools` (names from the
    catalog) only becomes a label, so a change recreates the container.
    `devices` (the DEVICES-PLUGIN grant) are RESOLVED device nodes — never the by-id symlink,
    which podman does not follow — each mapped to a STABLE in-box path `/dev/cct/dev<n>`, so a
    replug that renames the ttyACMx never reaches the cell tooling. `transmit` rides along as
    `CCT_DEVICES_TRANSMIT` env for the in-box cct-flipper's transmit filter; both change the
    container signature, so a grant change forces a recreate (the reattach flow).
    """
    _safe_path(orgdir, "org folder")
    _safe_path(userhome, "state home")
    from . import isolation

    if not set(tools) <= {*isolation.CATALOG, toolscatalog.BROWSER, toolscatalog.DESKTOP}:
        raise CctError(f"cct: tools must be catalog names ({', '.join(isolation.CATALOG)})", 2)
    argv = [
        "podman",
        "run",
        "--detach",
        "--init",
        f"--name={user}",
        *([] if root else ["--read-only"]),
        "--cap-drop=all",
        *([f"--cap-add={ROOT_CAPS}"] if root else []),
        "--security-opt=no-new-privileges",
        *([f"--security-opt=seccomp={_safe_path(seccomp, 'seccomp profile')}"] if seccomp else []),
        "--network=none",
        *([] if root else ["--userns=keep-id"]),
        *(["--label=cct.profile=root"] if root else []),
        *([f"--label=cct.tools={toolscatalog.tools_hash(list(tools))}"] if tools else []),
        "--tmpfs=/tmp:rw,nosuid,nodev,size=512m",
        f"--volume={orgdir}:{orgdir}:rw,nosuid,nodev",
        *(f"--volume={h}:{h}:ro" for h in hook_overlays(orgdir)),
        f"--volume={userhome}/state:{STATE}:rw,nosuid,nodev",
        # the broker's socket directory, OUTSIDE the org folder and READ-ONLY: the agent can
        # connect to the socket but never delete it or swap its directory (Opus F11)
        f"--volume={_safe_path(sockdir, 'socket dir')}:{sockdir}:ro",
        f"--env=HOME={STATE}",
        # the only way out: the forwarder in the image pipes 127.0.0.1:3128 to the broker socket
        f"--env=CCT_EGRESS_SOCK={sockdir}/proxy.sock",
        f"--env=HTTPS_PROXY={PROXY}",
        f"--env=HTTP_PROXY={PROXY}",
        "--env=NO_PROXY=127.0.0.1,localhost",
    ]
    if root:  # curl and pip read the lowercase names only
        argv += [
            f"--env=https_proxy={PROXY}",
            f"--env=http_proxy={PROXY}",
            "--env=no_proxy=127.0.0.1,localhost",
        ]
    if model_fwd:
        if not _FWD.fullmatch(model_fwd):
            raise CctError(
                f"cct: the model route {model_fwd!r} is not 127.0.0.1:<port>", EXIT_FAILED
            )
        argv.append(f"--env=CCT_MODEL_FWD={model_fwd}")
    if transmit:
        if transmit not in TRANSMIT:
            raise CctError(f"cct: transmit must be one of {', '.join(TRANSMIT)}", EXIT_USAGE)
        argv.append(f"--env=CCT_DEVICES_TRANSMIT={transmit}")
    for i, node in enumerate(devices):
        _safe_path(node, "device node")
        argv.append(f"--device={node}:/dev/cct/dev{i}")
    if "mem_max" in limits:
        mem = int(limits["mem_max"])
        argv += [f"--memory={mem}", f"--memory-swap={mem}"]
    if "pids" in limits:
        argv.append(f"--pids-limit={int(limits['pids'])}")
    if "cpu_quota" in limits:
        argv.append(f"--cpus={int(limits['cpu_quota']) / 100:g}")
    return [*argv, image]


HOP_CWD = "/"  # every `sudo -u <cell user>` hop starts here: the cell user can always enter it


def enter_argv(user: str, name: str, cwd: str, argv: list[str]) -> list[str]:
    """The pane command: hop to the org user and `podman exec` `argv` in the container.

    The binary is the container's own (`opencode`), never the host's path. One sudoers line
    allows exactly this hop (`runnerplan.ENTER`).
    """
    _safe_path(cwd, "cwd")
    inner = [os.path.basename(argv[0]), *argv[1:]]
    # `env -C /`: sudo keeps the CALLER's cwd and the cell user cannot enter /home (#1184), so the
    # hop starts from `/` and never from wherever the human or the tmux pane happened to be.
    hop = ["sudo", "-n", "-u", user, runnerplan.ENTER, name, cwd, "--", *inner]
    return ["env", "-C", HOP_CWD, *hop]


def _org_dirs(cfg: Config, org: str, fleet: str = "") -> tuple[str, str, str]:
    """(Linux user, the folder the cell mounts, the user's home) for `org` or its `fleet` cell.

    A fleet cell has its own user (and so its own container, podman secrets and home) and mounts
    ONLY its own project folder (`isolation.project_dir`), never the org folder. A whole-org
    cell (`fleet` empty) mounts the org folder.
    """
    from . import isolation, names, orgs

    folder = orgs.folder_of(cfg, org) or names.slug(org)
    user = runnerplan.user_of(isolation.cell_name(cfg, org, fleet))
    mount = isolation.project_dir(cfg, org, fleet) or os.path.join(cfg.agent_root, folder)
    return user, mount, runnerplan.home_of(user)


def _exec(cfg: Config, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
    """Run a hop command. Test mode reaches only a fake named by CCT_TEST_CONTAINER_HOP."""
    if cfg.test_mode:
        fake = cfg.test_hook("CCT_TEST_CONTAINER_HOP")
        if not fake:
            raise CctError("cct: container runner: no container host under test mode", 2)
        cmd = [fake, *cmd]
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env=cfg.child_env(),
            cwd=HOP_CWD,  # not the caller's cwd: the cell user cannot chdir there
            **kw,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


class ContainerRunner:
    """The seam's container implementation: an org's agents are `podman exec`ed into one box."""

    def __init__(self, cfg: Config) -> None:
        """Remember the config."""
        self.cfg = cfg

    def prepare(self, org: str, fleet: str) -> None:
        """Make sure the org container is running (create it once). REFUSES when it cannot.

        The container is the org's and is created ONCE, so its cpu/mem/pids limits are the ones in
        force at that launch: the fleet's own setting (`cct org set-limits <org> --fleet F`) over
        the org's over the defaults. A limit changed later applies when the container is recreated.
        """
        from . import egressbroker, isolation, limits, sandboxmodel

        _preflight(self.cfg, org, fleet)
        cell = isolation.cell_fleet(self.cfg, org, fleet)  # "" = the org's own cell
        user, orgdir, home = _org_dirs(self.cfg, org, cell)
        model_fwd = ""
        egressbroker.ensure(self.cfg, org, cell)  # the container's only way out must answer first
        sockdir = egressbroker.sock_dir(self.cfg, org, cell)
        hardened = sandboxmodel.cell_applies(self.cfg, org, fleet) or bool(cell)
        seccomp = seccomp_profile_path(self.cfg, org, cell) if hardened else ""
        prof = isolation.effective_sandbox(self.cfg, org, fleet)  # the cell's own profile
        dev_nodes: list[str] = []
        transmit = ""
        if cell:  # only a fleet cell of its own can hold a devices grant
            spec = _devices_spec(self.cfg, org, cell)
            if spec is not None:
                dev_nodes, transmit = spec
        run = run_argv(
            user,
            orgdir,
            home,
            limits.effective(self.cfg, org, fleet),
            sockdir=sockdir,
            seccomp=seccomp,
            model_fwd=model_fwd,
            root=bool(cell and prof["root"]),
            tools=isolation.image_tools(prof) if cell else (),
            devices=dev_nodes,
            transmit=transmit,
        )
        r = _exec(self.cfg, ["sudo", "-n", "-u", user, runnerplan.ENTER, "--ensure", "--", *run])
        if r.returncode != 0:
            raise CctError(
                f"cct: the container for org {org} could not be started (rc {r.returncode}):"
                f" {(r.stderr or '').strip()[:300] or 'no output'}. Is the host provisioned?"
                f" `cct org provision-runner {org}`; or `cct org set-runner {org} scope`.",
                EXIT_FAILED,
            )

    def keep_history(self, org: str, fleet: str) -> None:
        """Switch claude's own transcript cleanup off in the cell's `~/.claude` (`historykeep`).

        Runs INSIDE the running container, before the engine starts: the cell's home belongs to
        the contained agent, so a link it planted there resolves in its box, never on the host.
        A refusal is a loud warning and the launch goes on: the agent did nothing wrong, and the
        engine does not start deleting more than it did before.
        """
        import pkgutil

        from . import historykeep, isolation

        user = _org_dirs(self.cfg, org, isolation.cell_fleet(self.cfg, org, fleet))[0]
        source = pkgutil.get_data("cct", "historykeep.py") or b""  # also out of a zipapp
        code = source.decode() + "\nraise SystemExit(main(sys.argv[1:]))\n"
        cmd = enter_argv(user, "keep-history", STATE, ["python3", "-I", "-c", code, "~/.claude"])
        # the hop is `podman exec -it`: give it no stdin, or it would eat the caller's keys
        r = _exec(self.cfg, cmd, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            why = f"{r.stdout or ''}{r.stderr or ''}".strip()[-300:] or "no output"
            print(
                f"cct: WARNING: could not set {historykeep.KEY} in the cell of org {org}"
                f" (rc {r.returncode}): {why}. Claude Code may delete its transcripts that were"
                " idle for 30 days.",
                file=sys.stderr,
            )

    def confine(self, org: str, fleet: str, cwd: str) -> None:
        """REFUSE a launch whose `cwd` is outside the fleet cell's project folder.

        Only the project folder is mounted, so a cwd elsewhere could not work in the box anyway;
        say so before anything starts. A whole-org cell has no project scope and is not checked.
        """
        from . import isolation

        project = isolation.project_dir(self.cfg, org, isolation.cell_fleet(self.cfg, org, fleet))
        if not project:
            return
        if not _resolve_in(project, cwd or "/nonexistent"):
            real = os.path.realpath(cwd)
            via = f" (a symlink to {real!r})" if cwd and real != os.path.normpath(cwd) else ""
            raise CctError(
                f"cct: fleet cell {org}/{fleet} may only work inside its project folder {project};"
                f" cwd {cwd or '(none)'!r}{via} is outside it. Re-spawn with --cwd {project} (or a"
                f" folder under it), or widen the cell: `cct org set-isolation {org} --fleet"
                f" {fleet} project=<folder>` (human only).",
                EXIT_BLOCKED,
            )

    def wrap(self, argv: list[str], ident: str, org: str, fleet: str, cwd: str = "") -> list[str]:
        """`argv` as an exec into the cell's container (a sandbox org's opencode gets its model)."""
        from . import isolation, sandboxmodel

        cell = isolation.cell_fleet(self.cfg, org, fleet)
        user, orgdir, _home = _org_dirs(self.cfg, org, cell)
        argv = sandboxmodel.apply(self.cfg, argv, org, fleet)
        argv = cellbrowser.guard(self.cfg, org, fleet, argv)
        return enter_argv(user, ident, _in_box(orgdir, cwd), argv)


def _in_box(mount: str, cwd: str) -> str:
    """`cwd` as the box sees it: the mounted folder is there at its REAL path, and no link to it.

    However the cwd was spelled (the human-facing symlink `<agent root>/<org>/<project>`, a link
    in somebody's home, one inside the project), the box gets the resolved path. A cwd outside
    the mount is returned as given: `confine` has refused it for a fleet cell.
    """
    return (_resolve_in(mount, cwd) if os.path.isabs(cwd) else "") or cwd


def summary(cfg: Config, org: str) -> str:
    """`container, net allowlist api.mistral.ai:443` / `scope`: one line for show and runner."""
    from . import egressbroker

    kind = effective(cfg, org)
    if kind != "container":
        return kind
    net = egressbroker.effective(cfg, org)
    return f"container, net {net['mode']}" + (f" {','.join(net['allow'])}" if net["allow"] else "")


def profiles(cfg: Config) -> list[dict[str, Any]]:
    """Every (org, fleet) that launches in the org container, for the dashboard's Profiles tab.

    One row per org whose own setting is `container` (fleet ""), plus one per fleet that is
    `container` on its own (a sandbox fleet inside a `scope` org). Read-only: settings, limits
    and egress as stored; nothing is probed, so a row says what a launch WOULD do.
    """
    from . import egressbroker, limits, orgs, settings

    rows = []
    wanted_by: list[tuple[str, str]] = [(o, "") for o in sorted(limits._org_names(cfg))]  # noqa: SLF001
    wanted_by.extend(
        dict.fromkeys(  # a fleet with a runner row AND an isolation row is one profile
            (orgs.org_of_fleet(cfg, r["scope"]) or "", r["scope"])
            for r in settings._rows(cfg)  # noqa: SLF001 -- the store's own reader
            if r["scope_kind"] == "fleet" and r["key"] in (SETTING_KEY, "isolation")
        )
    )
    for org, fleet in wanted_by:
        if not org or effective(cfg, org, fleet) != "container":
            continue
        from . import isolation

        cell = isolation.cell_fleet(cfg, org, fleet)
        user, orgdir, home = _org_dirs(cfg, org, cell)
        lim = limits.effective(cfg, org, fleet)
        rows.append(
            {
                "org": org,
                "fleet": fleet,
                "runner": "container",
                "enabled": flag_on(cfg),
                "user": user,
                "image": IMAGE,
                "engines": list(ENGINES),
                "secrets": sorted(SECRETS),
                "state": f"{home}/state",
                "folder": orgdir,
                "net": egressbroker.effective(cfg, org, cell),
                "cell": isolation.cell_name(cfg, org, cell),
                "limits": {k: lim[k] for k in ("mem_max", "cpu_quota", "pids") if k in lim},
            }
        )
    return rows


def _fmt(kind: str) -> str:
    return (
        kind if kind != "scope" else "scope (default: the host, cgroup-bounded when CCT_CGROUP=on)"
    )


def _opens(cfg: Config, org: str, fleet: str, new: str) -> list[str]:
    """What writing runner `new` ('' = clear) at this level opens: a launch leaving the box."""
    from . import isolation

    if fleet:
        views = [(o, fleet) for o in isolation.scope_orgs(cfg, org, fleet, "set-runner")]
    else:
        below = isolation.fleet_rows(cfg, isolation.load(cfg), org)
        views = [(org, ""), *((org, f) for f in below)]
    for o, f in views:
        if effective(cfg, o, f) != "container" or isolation.enabled(cfg, o, f):
            continue  # not contained now, or isolation keeps it contained whatever the row says
        own = new if fleet else (_stored(cfg, "fleet", f) if f else "")
        if (own or (_stored(cfg, "org", o) if fleet else new) or "scope") != "container":
            who = f"{o}/{f}" if f else o
            return [f"takes {who} out of the container (its agents start on the host)"]
    return []


def command(cfg: Config, sub: str, rest: list[str], fleet: str, as_json: bool) -> int:
    """`cct org set-runner <org> [--fleet F] scope|container|clear`, `cct org runner [<org>]`."""
    from . import isolation, limits, orgs, settings

    if sub == "set-runner":
        if len(rest) != 2 or rest[1] not in (*KINDS, "clear"):
            raise usage("cct org set-runner: <org> [--fleet <fleet>] scope|container|clear")
        org = orgs.resolve_org(cfg, rest[0])
        if org is None:
            raise usage(f"cct org set-runner: no such org {rest[0]!r} (cct org ls)")
        kind, scope = ("fleet", fleet) if fleet else ("org", org)
        new: dict[str, Any] = {} if rest[1] == "clear" else {"kind": rest[1]}
        label = f"{org}/{fleet}" if fleet else org
        opens = _opens(cfg, org, fleet, new.get("kind", ""))
        isolation.gate(cfg, label, "set-runner", new or "clear", opens)
        settings.set_value(cfg, kind, scope, SETTING_KEY, new)
        print(f"cct org: {kind} {scope} runner: {_fmt(new.get('kind', 'scope'))}")
        if rest[1] == "container" and not flag_on(cfg):
            print(
                "warning: CCT_RUNNER_CONTAINER is off here; spawns will be REFUSED until it is on",
                file=sys.stderr,
            )
        return 0
    want = orgs.resolve_org(cfg, rest[0]) if rest else None
    if rest and want is None:
        raise usage(f"cct org runner: no such org {rest[0]!r} (cct org ls)")
    names = [want] if want else sorted(limits._org_names(cfg))  # noqa: SLF001
    from . import egressbroker

    rows = [
        {
            "org": o,
            "runner": effective(cfg, o),
            **({"net": egressbroker.effective(cfg, o)} if effective(cfg, o) == "container" else {}),
        }
        for o in names
    ]
    if as_json:
        print(json.dumps({"flag": flag_on(cfg), "orgs": rows, "profiles": profiles(cfg)}))
        return 0
    print(f"CCT_RUNNER_CONTAINER: {'on' if flag_on(cfg) else 'off'}")
    for o in names:
        line = summary(cfg, o) if effective(cfg, o) == "container" else _fmt("scope")
        print(f"{o:<20} {line}")
    return 0


def cell_view(cfg: Config, fleet: str, cwd: str) -> tuple[str, str] | None:
    """For a container-cell launch: `(the cell's /state on this host, the cwd as the box sees it)`.

    The agent's engine writes its own store under the cell's `$HOME/state`; the host user can
    read it there. None when this launch does not run in a container.
    """
    from . import isolation

    cfg, org = launch_view(cfg, fleet, cwd, strict=False)
    if not org or not wanted(cfg, org, fleet):
        return None
    cell = isolation.cell_fleet(cfg, org, fleet)
    _user, orgdir, home = _org_dirs(cfg, org, cell)
    return f"{home}/state", _in_box(orgdir, cwd)
