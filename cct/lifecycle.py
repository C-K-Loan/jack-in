"""create_session — F1 baked in: uuid up front, mapping written before launch.

The uuid is generated UP FRONT and the mapping is written with it BEFORE the
engine launches (SPN-01..03), so orphans are structurally dead. The /rename is
cosmetic now (deferred to a detached titler that gives up gracefully —
SPN-07/09); resume never depends on it.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import glob
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from time import time as wall_clock  # tests swap `time` for a poll clock with no date
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar, cast

from . import (
    callerenv,
    codexid,
    codexstart,
    engineargs,
    engines,
    fleetreq,
    hooks,
    inbox,
    ipc,
    killguard,
    mapping,
    modelpill,
    namehint,
    names,
    opencodeid,
    orgs,
    privdirs,
    ptyholder,
    registry,
    spawnlock,
)
from .bus import log_message
from .display import VOICE_TOKEN_ENV, VOICE_VIA_ENV
from .errors import (
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_NEEDS_LOGIN,
    EXIT_UNCONFIRMED,
    EXIT_USAGE,
    AlreadyUpError,
    CctError,
    failed,
    usage,
)
from .jsonio import read_json
from .procutil import system_run
from .tmuxctl import PANE_FORMAT, await_typed, live_elsewhere, shell_command
from .version import entry_argv, entry_path

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Mapping
    from typing import TextIO

    from .config import Config
    from .engines import Engine
    from .resolve import Resolution, SpawnArgs, World
    from .runner import Runner

_T = TypeVar("_T")

__all__ = [
    "DEFAULT_ACCOUNTS",
    "SELF_BARE",
    "SELF_RESOLVED",
    "SELF_UNKNOWN",
    "brief_path",
    "brief_path_for",
    "brief_write_ident",
    "cct_bin",
    "confirm_launch",
    "create_session",
    "create_session_steps",
    "kill",
    "kill_exec",
    "pending_brief",
    "prepare_session",
    "relaunch",
    "rename_when_ready",
    "restart",
    "restore",
    "run_steps",
    "self_session_id",
    "self_session_name",
    "switch",
    "switch_fleet",
    "wall_clock",
    "yolo_forever",
    "yolo_state_corrupt",
    "yolo_state_path",
]

DEFAULT_ACCOUNTS = ("", "a", "default", "main")


DEFAULT_MODEL = "sonnet"
MANAGER_MODEL = "opus"  # Owner, 2026-12-07: managers and masters default to Opus


def spawn_model(
    cfg: Config, engine: str, mode: str, flag: str, prev: dict[str, Any], name: str = ""
) -> str:
    """The model a launch passes.

    The flag, else a resume's recorded one, else (fresh claude) a manager/master (`*-manager`,
    `*-master`) gets CCT_DEFAULT_MANAGER_MODEL or opus, anything else CCT_DEFAULT_MODEL or
    sonnet. Never empty for a fresh claude spawn: an empty value makes claude read
    ~/.claude/settings.json, which any interactive /model rewrites. A resume keeps what the
    agent recorded, so no existing agent changes model.
    """
    model = flag or (prev.get("model", "") if mode == "resume" else "")
    if not model and engine == "claude" and mode == "fresh":
        manager = name.endswith(("-manager", "-master"))
        key, fallback = (
            ("CCT_DEFAULT_MANAGER_MODEL", MANAGER_MODEL)
            if manager
            else ("CCT_DEFAULT_MODEL", DEFAULT_MODEL)
        )
        model = (cfg.env.get(key) or "").strip() or fallback
    return model


def cct_bin() -> str:
    """Absolute path to the bundled `bin/cct` launcher."""
    return entry_path()


def helper_argv() -> list[str]:
    """The argv prefix detached helper children (dbq drainer, heartbeat, async send...) run cct by.

    Follow-up to the pane fix (#1100): a helper that bakes `<python> <install>/bin/cct` dies when
    the install dir moves while it is in flight. The stable `~/.local/bin/cct` link is re-pointed
    on a move and is its own interpreter launcher (python is resolved from it at spawn time, not
    from a baked path). Without the link: this tree's interpreter and launcher, as before.
    """
    link = os.path.join(os.path.expanduser("~"), ".local", "bin", "cct")
    if os.access(link, os.X_OK):
        return [link]
    return [sys.executable, cct_bin()]


def yolo_state_path(cfg: Config) -> str:
    """Path to the yolo-forever state file under CCT_DIR."""
    return os.path.join(cfg.cct_dir, "yolo")


def yolo_forever(cfg: Config) -> bool:
    """SPN-13b fail-safe: only the exact 'forever' token enables yolo.

    A missing OR corrupt/garbled state file reads as OFF (never accidentally
    yolo-on from garbage). doctor flags a corrupt file via yolo_state_corrupt.
    """
    try:
        with open(yolo_state_path(cfg)) as fh:
            return fh.read().strip() == "forever"
    except OSError:
        return False


def yolo_state_corrupt(cfg: Config) -> bool:
    """True if the yolo state file exists but holds neither 'forever' nor a clean OFF.

    An empty file is clean OFF; anything else is corrupt — doctor reports it
    (SPN-13b).
    """
    try:
        with open(yolo_state_path(cfg)) as fh:
            v = fh.read().strip()
    except OSError:
        return False
    return v not in ("", "forever", "off")


def brief_path(cfg: Config, name: str) -> str:
    """LEGACY name-keyed brief path, read-only going forward (see brief_path_for).

    Briefs written by an older binary are still on disk and must still deliver; the rename
    satellite sweep still moves this path for exactly those leftovers.
    """
    return os.path.join(cfg.cct_dir, "briefs", name + ".txt")


def brief_write_ident(cfg: Config, m: dict[str, Any] | None, name: str) -> str:
    """The key a NEW brief is WRITTEN under: identity, unless CCT_BRIEF_UUID=off.

    WRITE side only: the switch stops cct creating identity-keyed briefs, it never makes
    cct blind to the ones already created (pending_brief reads both keys regardless).
    """
    if (cfg.env.get("CCT_BRIEF_UUID") or "").strip().lower() == "off":
        return name  # rollback: new briefs go back to the legacy name-keyed path
    return mapping.session_ident(m, name)


def brief_path_for(cfg: Config, ident: str) -> str:
    """Path to the pending --brief file, keyed by STABLE IDENTITY (cct_uuid > uuid).

    A name-keyed brief is a satellite a rename has to chase and can strand or race
    (the brief-unlink race); keyed by identity there is nothing to move.
    """
    return os.path.join(cfg.cct_dir, "briefs", ident + ".txt")


def pending_brief(cfg: Config, m: dict[str, Any] | None, name: str) -> str | None:
    """Path of a pending brief for this session: identity-keyed FIRST, legacy second.

    DUAL-READ, SWITCHED WRITE: the reader always looks at BOTH keys, so an upgrade still
    delivers what an older binary left under the name and a rollback still delivers what
    this binary left under the id. None when nothing is pending; when both exist (a rename
    across the upgrade) the CURRENT one wins.
    """
    for p in (brief_path_for(cfg, mapping.session_ident(m, name)), brief_path(cfg, name)):
        if os.path.isfile(p):
            return p
    return None


def _spawner_fleet(cfg: Config, world: World) -> str:
    """SPN: the fleet of the agent spawning this session, or "" when there is not one.

    WHY THIS RUNG EXISTS: an agent spawning a helper had to repeat `--fleet <its own fleet>` on
    every call or the child landed in "(no fleet)" and fell off the dashboard's fleet view. The
    spawner already knows its own fleet, so making the tool call carry it was pure ceremony.

    IDENTITY MUST BE ESTABLISHED, NOT CLAIMED, and that single condition is the whole security
    argument. `provenance.ESTABLISHED` is the ancestry-derived rung -- the only one the caller
    does not control. Accepting ENV_ASSERTED / BRIDGED / CLAIMED would let any caller choose its
    child's fleet by exporting one variable, which is the forged-TMUX_PANE shape: a claim
    laundered into a stored attribute. So the gate is on PROVENANCE, not on engine name.

    THAT IS ALSO HOW THE CODEX EXCLUSION FALLS OUT, by property rather than by special case: a
    codex spawner cannot prove identity by tmux ancestry today, so it never reaches ESTABLISHED
    and never inherits -- exactly the ruling's "codex spawners get no inheritance until bridged",
    with nothing to remember to remove when the bridging unit lands.

    A HUMAN AT A PLAIN SHELL also resolves to no established agent, so a hand-typed spawn is
    unchanged.

    `--project` DELIBERATELY DOES NOT GET THIS RUNG (the ruling asked for an in-unit decision).
    The child's own cwd already answers the project question, and more precisely: a helper
    spawned with `--cwd` into a different repo would INHERIT the wrong project while
    `orgs.project_of_cwd(cfg, res.cwd)` gets it right. Fleet has no such derivation -- nothing
    infers a fleet from a path -- which is precisely why fleet needs a rung and project does
    not. A rung placed after cwd inference would also be dead, since inference always answers.
    """
    name = _spawner_name(cfg, world)
    return str((world.mapping(name) or {}).get("fleet") or "") if name else ""


# SPAWN SPEED: while ONE spawn runs (`create_session`), who the spawner is cannot change, yet the
# fleet rung and the spawned_by stamp each re-derived it: two `list-panes` forks and two ancestry
# walks per spawn. Inside a spawn scope the answer is kept; outside one (every direct caller)
# nothing is remembered, so no test or command sees a stale identity.
_SPAWNER_MEMO: dict[tuple[int, int], str] | None = None


@contextlib.contextmanager
def _spawner_scope() -> Iterator[None]:
    """Remember `_spawner_name` answers for the duration of one spawn, and only that."""
    global _SPAWNER_MEMO  # noqa: PLW0603 — a per-spawn scope, restored in `finally`
    outer, _SPAWNER_MEMO = _SPAWNER_MEMO, {}
    try:
        yield
    finally:
        _SPAWNER_MEMO = outer


def _spawner_name(cfg: Config, world: World) -> str:
    """The ESTABLISHED spawning agent's name ('' for a human, a claim, or anything unproven)."""
    memo = _SPAWNER_MEMO
    if memo is None:
        return _derive_spawner(cfg, world)
    key = (id(cfg), id(world))
    if key not in memo:
        memo[key] = _derive_spawner(cfg, world)
    return memo[key]


def _derive_spawner(cfg: Config, world: World) -> str:
    """`_spawner_name`, derived afresh: the ladder's answer, kept only when ESTABLISHED."""
    from . import messaging, provenance

    try:
        spawner, prov = messaging.resolved_sender_prov(cfg, world)
    except CctError:
        return ""  # an unusable origin claim is not a spawner; never fail a spawn over it
    return spawner if prov == provenance.ESTABLISHED and spawner else ""


def _proven_fleet(cfg: Config) -> str:
    """The fleet a launch is JUDGED from: the proven caller's, '' when nobody is proven.

    By the host's own records (`privacy.proven_fleet`): the caller's could name any fleet.
    """
    from . import privacy

    return privacy.proven_fleet(cfg)


def judge_newcomer(cfg: Config, world: World, cmd: str, name: str, fleet: str) -> None:
    """Refuse a new member `name` of `fleet` that only the human may decide.

    It comes from the proven caller's fleet. The ladder (`_spawner_fleet`) picks the default fleet
    and may know an agent the strict proof does not (one started before the proof was tightened).
    It is judged as well, which only adds refusals: such an agent opens no private fleet, and it
    cannot start a helper outside its own protected one either.
    """
    from . import membership

    proven = _proven_fleet(cfg)
    for was in dict.fromkeys((proven, _spawner_fleet(cfg, world) or proven)):
        membership.check_agent(cfg, cmd, name, was, fleet)


def _key_comes_from_the_container(cfg: Config, model: str, fleet: str) -> bool:
    """A contained `mistral/` launch, or any launch of a SANDBOX org, takes its key from a secret.

    That is the org's podman secret, not a host file.

    The org container sees none of cct's host dirs (no ~/.cct, so no key file and no per-session
    auth.json): the provider key arrives as MISTRAL_API_KEY from the secret `cct-org-ghost`'s
    user created. Requiring the host key file as well would only force a copy of the key onto
    the host that the container design exists to avoid. A sandbox org's opencode likewise reads
    OPENROUTER_API_KEY from its own secret (cct/sandboxmodel.py), so a spawn there needs no fleet
    key file either.
    """
    from . import containerrunner, sandboxmodel
    from .fleet import mistral_model

    host, org = containerrunner.launch_view(cfg, fleet, strict=False)
    if not containerrunner.wanted(host, org, fleet):
        return False
    return mistral_model(cfg, model) or sandboxmodel.cell_applies(host, org, fleet)


def _keyless_zen(model: str) -> bool:
    """A free model of opencode's own `opencode/` (zen) provider: opencode asks no key for it.

    Measured on 1.19.6: `opencode models` in an empty home lists exactly these.
    """
    return model.startswith("opencode/") and (
        model.endswith("-free") or model == "opencode/big-pickle"
    )


def _opencode_key(
    cfg: Config, name: str, model: str, fleet: str, project: str
) -> tuple[str, str, str]:
    """(provider, key file, fleet) for an opencode spawn.

    `mistral/...` models use the provider's own key (shared, or per fleet) and need no OpenRouter
    key; everything else is the unchanged per-fleet OpenRouter key (FLT-11). A free zen model
    needs none: with no fleet key for it, provider and key file come back "".
    """
    from .fleet import mistral_model, resolve_fleet_key, resolve_mistral_key

    if mistral_model(cfg, model):
        return "mistral", resolve_mistral_key(cfg, name, fleet=fleet or project), fleet
    try:
        fleet_used, key_file = resolve_fleet_key(cfg, name, project=project, fleet=fleet)
    except CctError:
        if not _keyless_zen(model):
            raise
        return "", "", fleet
    return "openrouter", key_file, fleet or fleet_used


def _key_owner(provider: str, key_file: str) -> str:
    """The fleet a host key file belongs to: its name says so ('' = the shared provider key)."""
    base = os.path.basename(key_file).removesuffix(".key")
    if provider == "mistral" and base == "mistral":
        return ""
    return names.slug(base.removesuffix(".mistral"))  # `--project f.mistral` finds that file too


def _key_aside(cfg: Config, name: str, key_file: str) -> str:
    """Take a refused key out of the agent's own store; what to add to the refusal ('' = nothing).

    An earlier launch wrote it there. The file is moved, never deleted, and only when it holds this
    very key: a refused request must not cost an agent the login it may use.
    """
    root = os.path.join(cfg.cct_dir, "opencode-xdg")
    auth = os.path.join(root, name, "opencode", "auth.json")
    doc = read_json(auth)
    with open(key_file, encoding="utf-8") as fh:
        key = fh.read().strip()
    held = doc.values() if isinstance(doc, dict) else ()
    if not any(isinstance(v, dict) and v.get("key") == key for v in held):
        return ""
    now = time.time_ns()  # to the nanosecond: a second refusal never overwrites the first file
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(now // 10**9)) + f"{now % 10**9:09d}Z"
    aside = os.path.join(root, f"{name}-refused-{stamp}")
    try:
        os.chmod(auth, 0o600)
        os.rename(auth, aside)
    except OSError as e:
        return f" Its folder still holds that key and it could not be moved ({e}): move {auth}."
    return f" Its folder still held that key from an earlier launch; that file is now {aside}."


def _spawner_uuid(cfg: Config, world: World) -> str:
    """The established spawner's cct_uuid (rename-proof), or ''."""
    name = _spawner_name(cfg, world)
    return str((world.mapping(name) or {}).get("cct_uuid") or "") if name else ""


def _recorded_account(cfg: Config, fleet: str, account: str, acct_label: str) -> str:
    """The account to WRITE into the mapping.

    That is `acct_label`, except a deliberate choice of the default account inside a fleet
    mapped to ANOTHER one, which is recorded as 'default'.

    The default account's label is "" (ACC-14), and "" on a resume falls through to the fleet's
    account: `cct switch x a` then `cct restart x` came back on the fleet's account b (Mac,
    11-21). 'default' resolves to the default account everywhere (DEFAULT_ACCOUNTS) but is
    not empty, so the resume rung keeps it.
    """
    if acct_label or account not in DEFAULT_ACCOUNTS:
        return acct_label
    return "default" if _fleet_account(cfg, fleet) not in DEFAULT_ACCOUNTS else ""


def _fleet_account(cfg: Config, fleet: str) -> str:
    if not fleet:
        return ""
    from . import db, dbsmall

    d = (
        dbsmall.read_config(cfg, "account_ownership")
        if db.enabled(cfg, "account_ownership")
        else read_json(cfg.acct_map, {})
    )
    return (d or {}).get(fleet, "") or ""


def _pretrust_cwd(cfg: Config, engine: Engine, env_prefix: dict[str, str], cwd: str) -> str:
    """Pre-trust `cwd` for this engine+account, and say so only when something was WRITTEN.

    SILENT ON `already` AND `unsupported`, which are the steady state: a line on every spawn is
    noise nobody reads, and the point of the idempotent no-write path is that the common case
    costs nothing. LOUD on `flipped`, because that overrode a recorded false -- the architect ruled
    it allowed on spawner intent (claude's false is measured-ambiguous initial state, not a
    refusal), and "allowed" is not "invisible".
    """
    from . import trust

    disposition = trust.pretrust(cfg, engine, env_prefix, cwd)
    if trust.seed_notices(cfg, engine, env_prefix) == "seeded":  # #81
        print(f"cct: pre-seeded {engine.name} startup-notice flags", file=sys.stderr)
    if disposition in ("added", "flipped"):
        print(
            f"cct: pre-trusted {trust.trust_key(cwd)} for {engine.name}"
            + (" (was explicitly untrusted)" if disposition == "flipped" else ""),
            file=sys.stderr,
        )
    return disposition


def _account_env(cfg: Config, engine: Engine, account: str) -> tuple[dict[str, str], str]:
    """Engine-generic account env (ACC v1.1).

    The DEFAULT account prepends NOTHING — byte-identical to no-account (ACC-04/ACC-10).
    Non-default: the engine driver's config-home env var -> <base>-<account>, creds validated.
    Key-based engines refuse with a fleet-key hint (ACC-07). Returns (env_prefix, acct_label).
    """
    from .accounts import canonical

    account = canonical(account)  # ACC-11: validated == path string == recorded label
    if not account:
        return {}, ""
    if not engine.supports_account or not engine.config_home_env:
        raise usage(
            f"cct: '{engine.name}' is a key-based engine — --account does not "
            f"apply. Use per-fleet keys ({cfg.key_dir}/<fleet>.key) instead."
        )
    # Sibling of the engine's config home (NOT $HOME-hardcoded, X-07 bug class):
    # <base>-<account> where base is the driver's config-home CFG attr.
    acct_dir = engine.account_dir(cfg, account)
    if not os.path.isfile(os.path.join(acct_dir, engine.creds_file)):
        raise usage(
            f"cct: account '{account}' not set up for {engine.name}: no "
            f"{acct_dir}/{engine.creds_file}.\n"
            f"       Run:  cct account add {account} --engine {engine.name}"
        )
    return {engine.config_home_env: acct_dir}, account


def _resolved_token_account(cfg: Config, account: str) -> str:
    """The account whose token file this launch may use: the RESOLVED one, always.

    CFG-08: a DEFAULT-family synonym resolves to cfg.account_default, the same value the
    account ladder feeds to _account_env, so token and config-home resolve to ONE account.
    """
    from .accounts import canonical

    # ACC-11: validated == path string
    what = "token account name"
    return canonical(account, what) or canonical(cfg.account_default or "", what) or "a"


def _other_account_tokens(cfg: Config, acct: str) -> list[str]:
    """Token files present for OTHER accounts (never usable — diagnostics only)."""
    try:
        names_on_disk = sorted(os.listdir(cfg.token_dir))
    except OSError:
        return []
    return [f[: -len(".token")] for f in names_on_disk if f.endswith(".token") and f[:-6] != acct]


def _auth_env(cfg: Config, engine: Engine, account: str) -> dict[str, str]:
    """#40 token injection: read the RESOLVED account's token FRESH, at THIS launch.

    The single resolver for every claude (re)launch (spawn, restart, switch, revive,
    relaunch, branch), never cached (`cct restart` once reused stale creds). Returns
    {engine.token_env: token} for the CHILD env only; transports are `new-session -e` and
    session-scoped `set-environment`, never the command string, tmux -g, JSON or logs.
    FIELD FINDING 1: the token rides ALONGSIDE its own config home, never instead of it (a
    credential, not a selector); CFG-08 makes that hold for the default account too.
    ARCHITECT RULING: cct never injects ANOTHER account's token. No token for the resolved
    account: with its own file/keychain creds, fall back and warn ONCE (FIELD FINDING 2);
    with no creds while another account's token sits on disk, FAIL LOUD naming the
    resolved account, since the alternative is a session that 401s or runs as the wrong
    identity.
    """
    if not engine.token_env:
        return {}
    from .accounts import canonical

    account = canonical(account)
    acct = _resolved_token_account(cfg, account)
    try:
        with open(os.path.join(cfg.token_dir, acct + ".token"), encoding="utf-8") as fh:
            tok = fh.read().strip()
    except OSError:
        tok = ""
    if tok:
        return {engine.token_env: tok}
    # ── no token for the RESOLVED account ────────────────────────────────────
    base = (
        engine.account_base(cfg)
        if account in DEFAULT_ACCOUNTS
        else engine.account_dir(cfg, account)
    )
    has_creds = bool(engine.creds_file) and os.path.isfile(os.path.join(base, engine.creds_file))
    others = _other_account_tokens(cfg, acct)
    if not has_creds and others:
        raise failed(
            f"cct: account '{acct}' has no token ({cfg.token_dir}/{acct}.token) and no "
            f"{engine.creds_file} in {base} — refusing to launch.\n"
            f"       Token file(s) exist for OTHER account(s): {', '.join(others)}. "
            f"A token is an account-scoped CREDENTIAL, not a selector: cct will "
            f"never run '{acct}' on another account's token.\n"
            f"       Fix: install {cfg.token_dir}/{acct}.token (tokens are PER-HOST, "
            f"never synced by cct), or spawn with -a <account> for one that is set up."
        )
    _warn_once(
        cfg,
        f"token-missing-{acct}",
        f"cct: WARN — no token for account '{acct}' ({cfg.token_dir}/{acct}.token); "
        f"falling back to {engine.name}'s own file/keychain auth. Tokens are PER-HOST "
        f"(cct never syncs them) — install one there if this host should use it.",
    )
    return {}


def _warn_once(cfg: Config, key: str, message: str) -> None:
    """Print a warning at most once per process AND once per hour per host state dir.

    FIELD FINDING 2: the missing-token notice must be visible but must not
    become noise on a fleet that legitimately runs on file/keychain auth.
    """
    if key in _WARNED:
        return
    _WARNED.add(key)
    stamp = os.path.join(cfg.cct_dir, "warn", key)
    try:
        if os.path.exists(stamp) and (time.time() - os.path.getmtime(stamp)) < 3600:
            return
        privdirs.makedirs(os.path.dirname(stamp))
        with open(stamp, "w") as fh:
            fh.write(str(int(time.time())))
    except OSError:
        pass  # a warn-stamp we cannot write must never block a spawn
    print(message, file=sys.stderr)


_WARNED: set[str] = set()


# ... and an outside session's proof (cct/headless.py): an agent holding it would speak as that
_VOICE_ENV = (VOICE_TOKEN_ENV, VOICE_VIA_ENV, "CCT_HEADLESS_AS", "CCT_HEADLESS_TOKEN")


def _immunity_unset(
    engine: Engine, env_prefix: dict[str, str], auth_env: dict[str, str]
) -> tuple[str, ...]:
    """#40 TMUX-GLOBAL IMMUNITY: the identity vars to STRIP from the child env.

    Both the token env and the config home are either SET by cct or removed outright, so a
    stale or planted `tmux setenv -g` can neither authenticate nor re-identify a session.
    `CCT_SEND_ID` (a relayed send's dedupe id) is stripped for the same reason: a copy in the
    server's global env made every agent's own sends read "already delivered" (rc 5, not typed).
    So is the voice front end's credential: an agent holding it would speak as the human.
    """
    ids = tuple(
        var
        for var in (engine.token_env, engine.config_home_env, "CCT_SEND_ID", *_VOICE_ENV)
        if var and var not in auth_env and var not in env_prefix
    )
    return ids + _SSH_ENV_UNSET


# A pane inherits SSH_CONNECTION / SSH_CLIENT / SSH_TTY from whatever ssh session started the tmux
# server, and claude reads exactly those three (MEASURED in claude 2.1.337: `oo()` gates its image
# paste) to decide "this is a remote shell" and refuse a pasted screenshot ("no image over SSH").
# The pane is not the ssh session -- its human is attached through tmux -- and the clipboard shim
# (cct/clip.py) answers a paste for a remote viewer itself, so claude must be allowed to try.
# Nothing in cct reads these from a pane (provenance walks the process tree; clip.py reads the
# VIEWING client's environment).
_SSH_ENV_UNSET = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")


def _outbox() -> Any:
    """The `outbox` module, imported on first use (it drags netoutbox/transcripts/sendledger in)."""
    from . import outbox

    return outbox


def _with_clip_shim(cfg: Config, env_prefix: dict[str, str]) -> dict[str, str]:
    """#83 NATIVE PASTE: `env_prefix` plus a PATH with the clipboard shim FIRST.

    claude's own Ctrl+V then reads the attached workstation's clipboard when the human is on a
    remote host (cct/clip.py). It rides the COMMAND STRING, not `new-session -e`: MEASURED on
    tmux 3.2a and 3.4, `-e PATH=...` lands in the session environment but the pane process gets
    the invoking CLIENT's PATH instead (`-e FOO=...` does arrive). PATH is not a secret, so the
    visible command string is fine. A zipapp build has no libexec: then nothing changes.
    """
    from . import clip  # lazy: clip pulls remote -> netoutbox -> outbox, paid by a spawn only

    if not os.path.isdir(clip.shim_dir()):
        return env_prefix
    with contextlib.suppress(OSError):  # best effort: also reaches panes already running
        clip.install_user_shims(cfg)
    return {**env_prefix, "PATH": clip.shim_path(cfg.env.get("PATH", os.defpath))}


def _scope_view(cfg: Config, fleet: str, cwd: str) -> tuple[Config, str]:
    """`(configuration, org)` a launch's cgroup scope is read from: the host's, not the env's."""
    from . import containerrunner

    return containerrunner.launch_view(
        cfg, fleet, cwd, guards=lambda view, _org, _fleet: view.cgroup_enabled
    )


def _scope_runner(cfg: Config, fleet: str, cwd: str) -> tuple[Runner, str]:
    """`(the runner, the org)` of a launch's cgroup scope; a damaged host limits row refuses."""
    from . import limits, runner

    host, org = _scope_view(cfg, fleet, cwd)
    limits.refuse_damaged(host, org, fleet)
    return runner.get_runner(host), org


def _in_scope(cfg: Config, name: str, argv: list[str], fleet: str, cwd: str) -> list[str]:
    """RESOURCE ISOLATION: the agent + all its children in one scope, where the host says so."""
    isolate, org = _scope_runner(cfg, fleet, cwd)
    isolate.prepare(org, fleet)
    return isolate.wrap(argv, name, org, fleet)


def _launch_pane(
    cfg: Config,
    world: World,
    name: str,
    cwd: str,
    argv: list[str],
    eng: Engine,
    env_prefix: dict[str, str],
    auth_env: dict[str, str],
    fleet: str,
    acct_label: str,
    pty_ident: str = "",
    *,
    no_accept_inbound: bool = False,
    model: str = "",
) -> None:
    """THE ONE LAUNCH (#19): the tmux session for an engine, with everything a launch must carry.

    `branch()` used to build its own, and missed four things this path had grown: the #40
    immunity `unset` (a fork could inherit a stale tmux-global token), `CCT_SEND_ORIGIN`
    (descendants of a fork mis-attributed), the @fleet/@acct pills and mouse (the fork's row
    read bare), and the window-size unpin. Pre-trust and the auth-env resolution stay with the
    callers, BEFORE their mapping write, because `_auth_env` can refuse and must leave no orphan.
    The container refusal is asked HERE too: whatever calls this, nothing starts on the host for a
    cell whose runner cannot be honoured. Callers that stop or write something ask it first.
    """
    cmd, contained = _pane_command(
        cfg,
        name,
        cwd,
        argv,
        eng,
        env_prefix,
        auth_env,
        fleet,
        pty_ident,
        no_accept_inbound=no_accept_inbound,
    )
    from . import orgs, panegone

    env_pass = {k: cfg.process_env[k] for k in cfg.forward_env if k in cfg.process_env}
    env_pass.update(auth_env)  # #40: fresh token, child env only (resolved by the caller)
    if not contained:  # a box has no desktop to reach; elsewhere claude needs a display to paste
        from . import clip

        for k, v in clip.pane_display(cfg.env).items():
            env_pass.setdefault(k, v)  # an operator's forwarded value wins
    # SND-ORIGIN: carry this session's IDENTITY forward in the environment. A detached helper
    # (watcher, retry loop) is REPARENTED, the pane walk exhausts, and the sender ladder used to
    # call that a bare human CLI (22 bus rows read so). `name` already passed
    # names.validate_name (RES-23), so the ladder's origin validation can only agree; every
    # descendant inherits the session it came from.
    env_pass["CCT_SEND_ORIGIN"] = name
    launched_at = time.time()
    world.tmux.new_session_detached(name, cwd, cmd, env_pass=env_pass)
    panegone.started(cfg, name, launched_at)  # its last `cct kill` no longer explains a death
    # ONE write, not two (measured on tmux 3.2a): `new-session -e` populates the SESSION
    # environment too (show-environment -t sees it) and a respawn-pane child inherits it, so a
    # second session-scoped set_session_env had no observable effect.
    if cfg.test_hook("CCT_TEST_SPAWN_KILL_AFTER") == "tmux":  # X-04 hook (SND-20 pattern)
        os.kill(os.getpid(), signal.SIGKILL)
    # SPN-10: unpin window size for every engine so attaching clients reflow.
    # TMX-01: scrollwheel scrolls the pane (the owner's ~/.tmux.conf expects mouse on; this is ONE
    # session-creating path — fresh spawn, resume/restart/switch/restore AND branch route here).
    # HERDR-SPEED: all four in ONE tmux call (was one fork+exec each, on the path to ready).
    opts = [("window-size", "latest"), ("mouse", "on")]
    if fleet:
        opts.append(("@fleet", fleet))
        opts.append(("@org", orgs.pill_org(cfg, fleet)))
    if acct_label:
        opts.append(("@acct", acct_label))
    opts.append(("@model", modelpill.short(eng.name, model)))  # the footer's Model segment
    if contained:
        # A cell's pane IS `sudo ... podman exec -it <engine>`: when the engine exits, the pane
        # and so the whole session vanish, and the attached client prints a bare "[exited]" with
        # the exit status, the last screen and stderr gone (P0: opencode, 6 s after a first
        # message). Keep the dead pane: `#{pane_dead_status}` and its last screen are the cause,
        # and `cct <name>` / `cct restart` bury it (bury_dead_pane) and resume the conversation.
        opts.append(("remain-on-exit", "on"))
    world.tmux.set_options(name, opts)


def _launch_org(cfg: Config, fleet: str, cwd: str) -> tuple[Config, str]:
    """`(the host's configuration, the org)` of this launch.

    Refused while a `limits` row that applies to it is damaged there.
    """
    from . import containerrunner, limits

    host, org = containerrunner.launch_view(cfg, fleet, cwd)
    limits.refuse_damaged(host, org, fleet)
    return host, org


def _pane_command(
    cfg: Config,
    name: str,
    cwd: str,
    argv: list[str],
    eng: Engine,
    env_prefix: dict[str, str],
    auth_env: dict[str, str],
    fleet: str,
    pty_ident: str = "",
    *,
    no_accept_inbound: bool = False,
    session: str = "",
    reattach: bool = True,
) -> tuple[str, bool]:
    """THE ONE PANE COMMAND: `argv` inside every limit its org asks for, and "is it contained".

    A new session (`_launch_pane`) and an in-place `cct switch` both run what this returns. Switch
    used to build its own, a bare engine command: a sandboxed or cgrouped agent left its limits by
    changing account. It refuses before anything is started or replaced. `session` is the live
    session whose pane is replaced; `reattach=False` never hands a kept engine to the new pane.
    """
    from . import (
        cellbrowser,
        containerrunner,
        inbound,  # lazy (HERDR-SPEED): inbound -> clip + ptyhost, a launch-only cost
        sandbox,
    )

    _container_gate(cfg, eng.name, fleet, False, cwd)  # refuses; `contained` below picks the runner
    _launch_org(cfg, fleet, cwd)  # every launch passes here, before anything is created
    # every protection is read from the HOST's configuration (`host`), never from what the caller's
    # environment points `cfg` at
    # opt-in per-command vendor sandbox (default OFF: `argv` comes back untouched); an org that
    # says ON on a host that cannot honour it REFUSES here, before anything is created
    host, org = containerrunner.launch_view(cfg, fleet, cwd, guards=sandbox.enabled)
    argv = sandbox.apply(host, eng.name, argv, org, fleet, len(eng.command(cfg)))
    host, org = containerrunner.launch_view(cfg, fleet, cwd)
    inbound.prepare_launch(
        cfg, eng.name, cwd, argv, env_prefix, session=session, opt_out=no_accept_inbound
    )
    contained = containerrunner.wanted(host, org, fleet)
    argv = codexstart.effort_profile(cfg, argv, env_prefix, contained=contained)
    if pty_ident and not contained:
        # #112 PR-2: the engine runs under cct's PTY supervisor. The pane command is the FACE's
        # (ptyhost.wrap_argv: the one shape the holder also respawns with), keyed by the session's
        # stable ident, with a fresh launch token: the holder of an earlier launch refuses it
        # (`superseded`) and shuts its engine down instead of lending it to the new launch.
        from . import ptyhost

        orphan = ptyholder.orphan_record(cfg, pty_ident) if reattach else None
        if orphan:
            # THE shared check (recover, autorevive, `cct <name>`, `cct restart`, a send's wake):
            # a kept engine of this ident is given a pane, never a second `--resume` writer.
            argv = ptyhost.wrap_reattach(pty_ident, str(orphan["launch"]))
        else:
            argv = ptyhost.wrap_argv(pty_ident, ptyhost.mint_token(), argv)
    # #40 TMUX-GLOBAL IMMUNITY: every identity var this engine understands is either SET by us
    # or explicitly REMOVED from the child env — never inherited from the server's global env.
    if contained:  # CONTAINER RUNNER: the agent is `podman exec`ed into the org's container
        box = containerrunner.ContainerRunner(host)
        cellbrowser.check_launch(host, org, fleet, eng.name)  # refuses a browser it may not have
        box.confine(org, fleet, cwd)  # a fleet cell works inside its project folder only
        box.prepare(org, fleet)  # refuses when the container cannot be started: never unconfined
        if eng.expires_history:
            box.keep_history(org, fleet)  # before the engine's first start in this home
        argv = box.wrap(argv, name, org, fleet, cwd)
    else:
        argv = _in_scope(cfg, name, argv, fleet, cwd)
    if contained or not pty_ident:
        # P1: the engine's exit status is written where cct can read it (tmux 3.4 sometimes
        # leaves pane_dead_status empty). A pty face is left out: its holder records the death.
        # THIS tree's own bin/cct, not the ~/.local/bin link: a plain pane is never respawned from
        # its stored command, and the link may point at an install that predates the verb.
        from . import exitwrap, ptyhost

        exitwrap.clear(cfg.cct_dir, name)
        argv = exitwrap.wrap_argv(entry_argv(), cfg.cct_dir, name, argv)
    cmd = shell_command(
        argv, _with_clip_shim(cfg, env_prefix), unset=_immunity_unset(eng, env_prefix, auth_env)
    )
    return cmd, contained


def _container_gate(cfg: Config, engine: str, fleet: str, pty: bool, cwd: str = "") -> bool:
    """`pty` for this launch; REFUSES one whose container or cgroup limits cannot be honoured.

    Never fail-open: the org's agents run in its container or not at all. A contained agent has
    no pty-host (the holder cannot follow it into the container), hence the False.
    """
    from . import containerrunner

    host, org = _launch_org(cfg, fleet, cwd)  # preflight: before anything is stopped
    why = containerrunner.refusal(host, engine, org, fleet)
    if why:
        raise failed(f"cct: {why}")
    contained = containerrunner.wanted(host, org, fleet)
    if not contained:  # refuses a launch without the limits the host asks for
        isolate, scope_org = _scope_runner(cfg, fleet, cwd)
        isolate.prepare(scope_org, fleet)
    return pty and not contained


def launch_preflight(cfg: Config, eng: Engine, fleet: str, cwd: str, *, start: bool = True) -> None:
    """Ask everything `_pane_command` can refuse, for a caller that writes before it launches.

    It starts the cell's container when there is one, as the launch would a moment later
    (`start=False`, a dry run, does not).
    """
    from . import containerrunner, sandbox

    _container_gate(cfg, eng.name, fleet, False, cwd)
    command = eng.command(cfg)
    host, org = containerrunner.launch_view(cfg, fleet, cwd, guards=sandbox.enabled)
    sandbox.apply(host, eng.name, command, org, fleet, len(command))
    host, org = containerrunner.launch_view(cfg, fleet, cwd)
    if containerrunner.wanted(host, org, fleet):
        box = containerrunner.ContainerRunner(host)
        box.confine(org, fleet, cwd)
        if start:
            box.prepare(org, fleet)


def with_engine_cmd(cfg: Config, engine: str, cmd: str) -> Config:
    """`cfg` launching `engine` with the recorded command `cmd` ('' = as this env resolves it)."""
    if not cmd:
        return cfg
    return dataclasses.replace(cfg, env={**cfg.env, "CCT_ENGINE_CMD_" + engine.upper(): cmd})


def replay_engine_cmd(cfg: Config, m: dict[str, Any], verb: str, name: str) -> Config:
    """`cfg` that starts the command `name` was started with, never the caller's (M23 REVIVE).

    The caller's env decided the binary: an agent behind an engine wrapper (a sandbox tier) came
    back, or was forked, outside of it. A recorded command that is gone refuses, as a send does.
    """
    cmd = str(m.get("engine_cmd") or "")
    try:
        words = shlex.split(cmd)
    except ValueError:  # an unclosed quote
        words = []
    if cmd and not (words and shutil.which(words[0])):
        raise failed(
            f"cct {verb}: the recorded engine command of '{name}' ({cmd}) cannot be run: "
            f"refusing to start a different binary. `cct restart {name}` records a new one."
        )
    return with_engine_cmd(cfg, str(m.get("engine") or "claude"), cmd)


def _host_views(cfg: Config) -> list[Config]:
    """The HOST's own configurations: what the caller's environment can neither pick nor empty."""
    from . import hostcfg

    hostcfg.refuse_loose_records(cfg)
    account = hostcfg.account_view(cfg)
    return [*hostcfg.registries(cfg)[:-1], *([account] if account else [])]  # its last is `cfg`


def _host_records(cfg: Config, name: str) -> list[dict[str, Any]]:
    """What the HOST's own stores record about `name`, archived too; an unreadable one refuses.

    The caller's CCT_MAP_DIR (or CCT_DB=off, with an old JSON copy) picks the record `cfg` reads,
    and with it the fleet every isolation question is asked about.
    """
    from . import dbmappings

    found = []
    for view in _host_views(cfg):
        try:
            rec = mapping.load(view, name, include_archived=True)
            if rec is None and not dbmappings.enabled(view):
                with contextlib.suppress(FileNotFoundError):
                    os.stat(mapping.path(view, name))
                    raise ValueError("not a mapping")  # noqa: TRY301 — a damaged file reads as None
        except Exception as e:
            raise failed(
                f"cct switch: cannot read this host's own record of '{name}' ({e}), so what "
                f"confines it is unknown. Nothing was changed."
            ) from e
        if rec is not None:
            found.append(rec)
    return found


def _refuse_contained_switch(
    cfg: Config, world: World, name: str, m: dict[str, Any], account: str
) -> None:
    """The container gate for `switch`, and no in-place respawn of a cell: it runs on the host."""
    from . import containerrunner, inbound

    fleet, cwd = str(m.get("fleet") or ""), str(m.get("cwd") or "")
    _container_gate(cfg, str(m.get("engine") or "claude"), fleet, False, cwd)
    # the HOST's configuration AND the host's record of the agent, never only what the caller's
    # environment points `cfg` at: one of them that says "cell" is enough
    cell = False
    for rec in [m, *_host_records(cfg, name)]:
        fleet, cwd = str(rec.get("fleet") or ""), str(rec.get("cwd") or "")
        host, org = containerrunner.launch_view(cfg, fleet, cwd)
        cell = cell or containerrunner.effective(host, org, fleet) == "container"
    # whatever the records say: the live pane itself is the hop into a box
    pane = inbound._split(world.tmux.display(name, "#{pane_start_command}"))  # noqa: SLF001 — the one reader of a pane command
    cell = cell or any(os.path.basename(word) == "cct-enter" for word in pane)
    if cell and world.tmux.has_session(name):
        raise failed(
            f"cct switch: '{name}' belongs to a container cell and an in-place switch would start "
            f"its engine on the host. Run `cct kill {name}`, then `cct switch {name} {account}`: "
            f"that launches it in the container."
        )


def _live_engine(
    cfg: Config, name: str, m: dict[str, Any], pane: list[str]
) -> tuple[list[str], list[int], bool]:
    """`(its command words, its pids, are they known)` of the engine behind `name`'s live pane.

    A supervised engine is found through its holder's record. It is sought in every host view's
    folder: the caller's CCT_PTY_DIR must not hide it. The pane names the pen, before any mapping
    does. A bare `--reattach` face carries no engine command, so without a HOST's record nothing is
    known: the caller's folder may add a limit to the answer, never vouch that there is none. Under
    another HOME that home's folder is the caller's too: then only the account's own vouches, and
    for a uid without an account row, whose only home is the caller's HOME, nothing does.
    """
    from . import hostcfg, ptyhost

    hosts, account = _host_views(cfg), hostcfg.account_view(cfg)
    ident, bare = mapping.session_ident(m, name) if m.get("pty") else "", False
    if "pty-host" in pane:
        try:
            face = ptyhost.parse_face_args(pane[pane.index("pty-host") + 1 :])
            ident, bare = face.ident, face.reattach
        except CctError:  # a face of a shape this cct does not know
            bare = True

    def words(view: Config) -> list[str]:
        argv = (ptyhost.read_record(view, ident) or {}).get("engine_argv") if ident else None
        return [str(word) for word in argv] if isinstance(argv, list) else []

    own = hosts if hostcfg.account_home() else []
    told = [word for v in ([account] if account else own) for word in words(v)]
    more = [word for v in [*hosts, cfg] for word in words(v)]
    pids = [pid for v in [*hosts, cfg] if ident and (pid := ptyhost.engine_pid(v, ident))]
    return [*pane, *more], pids, bool(pane) and (bool(told) or not bare)


def _refuse_lost_limits(
    cfg: Config,
    world: World,
    name: str,
    m: dict[str, Any],
    eng: Engine,
    cwd: str,
    account: str,
    *,
    drop: bool,
    dry_run: bool,
) -> None:
    """Refuse an in-place switch whose new engine would run without a limit the live one has.

    A launch follows the settings of today: the sandbox may have been turned off since, and with no
    CCT_CGROUP in this shell the cgroup runner wraps nothing (with it, a host that cannot set the
    limits is refused by the gate, `drop` or not). That is right for a start, never for an account
    change. What the live engine has is read from its own
    command, and for a supervised one from its process: its pane may be a later, bare face.
    A pane whose command tmux cannot report may hold any limit, so it is refused too, as is a bare
    face whose holder's record cannot be read. The setting of today is the HOST's record's, and the
    caller's: the new engine is started from that one, and must not be looser.
    `drop` (`--drop-limits`) goes on without them: the human's call only, and it leaves a row.
    """
    from . import containerrunner, inbound, runner, sandbox

    pane = inbound._split(world.tmux.display(name, "#{pane_start_command}"))  # noqa: SLF001 — the one reader of a pane command
    fleet = str(m.get("fleet") or "")

    def boxed(flt: str, where: str) -> tuple[dict[str, Any], str]:
        host, org = containerrunner.launch_view(cfg, flt, where, guards=sandbox.enabled)
        return sandbox.effective(host, org, flt), org

    now, org = boxed(fleet, cwd)
    recorded = [
        boxed(str(rec.get("fleet") or ""), str(rec.get("cwd") or ""))[0]
        for rec in _host_records(cfg, name)
    ]
    # a profile is known by the folder it lies in, and a sandbox that is off now names no view:
    # look in the host's folders too, or a caller's CCT_DIR hides the profile the live engine has
    views = [*_host_views(cfg), cfg]
    was, pids, known = _live_engine(cfg, name, m, pane)
    lost = []
    if (
        any(sandbox.applied(v, eng.name, was) for v in views)
        and any(st.get("mode") != "on" for st in [now, *recorded])
        and not any(sandbox.applied(v, eng.name, eng.command(cfg)) for v in views)
    ):
        lost.append(f"its sandbox (off now for org {org or '(none)'}: `cct org set-sandbox`)")
    elif why := next(filter(None, (sandbox.looser(st, now) for st in recorded)), ""):
        lost.append(f"its org's sandbox (the mapping read here names another setting: {why})")
    scoped = runner.scope_argv(was) or any(runner.in_scope(pid) for pid in pids)
    if scoped and isinstance(runner.get_runner(_scope_view(cfg, fleet, cwd)[0]), runner.NullRunner):
        lost.append("its cgroup limits (CCT_CGROUP is off here)")
    if not known:
        what = "whatever sandbox or cgroup limits it has"
        why = f"cannot tell what runs in the pane of '{name}'; refusing: it could lose {what}"
    elif lost:
        what = " and ".join(lost)
        why = f"'{name}' would lose {what}"
    else:
        return
    if not drop:
        again = "Put it back and retry" if known else "Retry"
        if pane and not known:
            again = (
                "This host's folder has no readable pty record of it. If the records are kept "
                "elsewhere, put CCT_PTY_DIR in ~/.cct/config as a full path (one set in a unit, a "
                f"shell or CCT_PROFILE does not count); or run `cct restart {name}` first"
            )
        raise failed(
            f"cct switch: {why}. Nothing was changed. {again}; "
            f"the human can switch anyway: `cct switch {name} {account} --drop-limits`."
        )
    from . import isolation

    who = isolation._not_human(cfg)  # noqa: SLF001 — the one shared human check
    if not dry_run:
        isolation._audit(  # noqa: SLF001 — the one shared audit file: every attempt leaves a row
            cfg,
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "scope": f"{org}/{fleet}",
                "verb": "switch-drop-limits",
                "to": {"name": name, "account": account, "lost": lost if known else ["unknown"]},
                **isolation.who_fields(who),
                "verdict": "refused" if who else "ok",
            },
        )
    if who:
        raise CctError(
            f"cct switch: --drop-limits is the human's call ({who}): {why}. Nothing was changed.",
            EXIT_BLOCKED,
        )
    print(f"cct switch: --drop-limits: '{name}' goes on WITHOUT {what}", file=sys.stderr)


def _ensure_repo_dir(cfg: Config, repo: str, fleet: str, *, pull: bool = True) -> str:
    """Create and return the directory SPN-14 registers, under its org folder.

    `<root>/<repo>` is kept when it ALREADY exists, so the compat symlinks the reorg left behind
    keep working and nothing that worked yesterday moves. A new repo goes to
    `<root>/<org folder>/<repo>`: the bare root is chmod a-w, so the old path raised EACCES.
    `registry.repo_dir` is the one definition of that location, which is what keeps the registry
    file beside the project instead of in the locked root.
    """
    target = registry.repo_dir(cfg, repo, fleet)
    try:
        privdirs.makedirs(target)  # 0700 when the roster lives under CCT_DIR
    except OSError as e:
        # a replica may only lack the fleet's org: one pull, then the lookup and the create again
        folder, note = None, ""
        if pull:
            folder, note = orgs.after_pull(
                cfg, lambda: orgs.org_folder_for(cfg, fleet=fleet, project=repo)
            )
        if folder and registry.repo_dir(cfg, repo, fleet) != target:
            return _ensure_repo_dir(cfg, repo, fleet)
        # REVIEWER G1: the second site the single-source rule did not reach (see the launch
        # gate's corrected comment below). `folder_gap` decides the advice, so a project-only
        # failure stops being told to file its project as a fleet. `--cwd` stays offered
        # unconditionally because it WORKS whichever name failed, which is why this site was
        # the less harmful of the two.
        subject, fix = orgs.folder_gap(cfg, fleet=fleet, project=repo)
        fix_line = f"    {fix}\n" if fix else ""
        raise failed(
            f"cct: cannot create the project directory {target} for {repo!r} "
            f"({e.strerror}). The agent root holds only org folders now, so a new project "
            f"needs an org: {subject}.\n"
            f"  Fix, any one of:\n"
            f"{fix_line}"
            f"    re-spawn with --cwd <dir>{note}"
        ) from e
    return target


def _try_repo_dir(cfg: Config, repo: str, fleet: str) -> bool:
    """`_ensure_repo_dir` for a spawn that brought its own --cwd: a failure never refuses it.

    False (and a note) when the directory cannot be made; the repo registry lives in it, so the
    caller then skips pre-registration.
    """
    try:
        _ensure_repo_dir(cfg, repo, fleet, pull=False)  # nothing is refused: no pull
    except CctError:
        print(
            f"cct: note — no project directory for {repo!r}; using --cwd, not pre-registered",
            file=sys.stderr,
        )
        return False
    return True


def _is_locked_root(cfg: Config, cwd: str) -> bool:
    """True when `cwd` IS the agent root and the root cannot be written.

    The permission decides, not a policy constant: on a host without the lock, and in the test
    sandbox, this is False and every caller keeps its pre-lock behaviour byte for byte.
    """
    return os.path.realpath(cwd) == os.path.realpath(cfg.agent_root) and not os.access(
        cfg.agent_root, os.W_OK
    )


def _replacement_cwd(
    cfg: Config, unusable: str, fleet: str, project: str, *, name: str = ""
) -> str:
    """A cwd for a session that cannot use the one it was given: the ORG FOLDER, not the root.

    TWO WAYS IN, one answer. The recorded cwd is GONE, or it is the agent root itself, which now
    holds only org folders and is chmod a-w, so launching there hands the engine a directory it
    cannot write a thing into. The session's fleet names its org, and that IS a real directory
    the work belongs in.

    With no org to name, a WRITABLE root is still accepted -- a host without the lock, and the
    test sandbox, behave exactly as before -- and a locked one REFUSES rather than launching
    into a dead end.

    WHY A REFUSAL IS THE RIGHT TRANSITIONAL ANSWER for the mappings no derivation places --
    `migrate-cwds`' `at-root/undecidable` class, 179 of 749 when this was written and 165 six
    days later, since a fleet gaining an org moves rows out of it (CWM, requirement (c)). The
    worry is a dormant session the owner still needs: refusing its revive sounds like losing it.
    It is not, and that is measured -- `claude --resume` is uuid-addressed, launch-dir independent,
    so the conversation is not in the cwd and nothing about it decays while the record is wrong.
    What a silent third fallback WOULD cost is real: it would launch a session into a directory
    nothing chose, write that directory into the record on the next respawn, and so manufacture
    exactly the bad data this migration exists to remove -- and it would do it to the rows the owner
    has not yet ruled on. So the refusal stands and carries its own fix: `name` is threaded in
    from all three launch paths for no other reason than to print the command that ends it.
    """
    # "recorded cwd '<x>' is gone" is the PRE-LOCK wording and test_cov_life pins it. I had
    # generalised it to "cwd ... is gone" when this function grew its second way in, which broke
    # a pin on an invariant the unit never set out to change -- so the new case gets new words
    # instead: an existing-but-unwritable directory is not "gone", and it did not have to be
    # recorded anywhere (`cct branch --cwd` reaches here too).
    if not unusable:
        where = "no recorded cwd"
    elif os.path.exists(unusable):
        where = f"cwd '{unusable}' is write-locked"
    else:
        where = f"recorded cwd '{unusable}' is gone"
    try:
        p = orgs.org_dir(cfg, fleet=fleet, project=project)
    except CctError:
        p = ""
    if p and os.path.isdir(p):
        print(f"cct: note — {where}; using {p}", file=sys.stderr)
        return p
    if os.access(cfg.agent_root, os.W_OK):
        print(f"cct: note — {where}; using {cfg.agent_root}", file=sys.stderr)
        return cfg.agent_root
    # THE TEXT 190 SESSIONS WILL READ, so it says each thing once and offers only what can be
    # acted on (reviewer C5). `where` already names the path for the at-root case -- 141 of
    # those 190 -- and the sentence repeated it; and `cct org add-fleet <Org> <fleet>` has no
    # fleet to fill in on the only path that reaches here with none, which is every one of the
    # undecidable rows. It stays for a NAMED fleet, where it is the one command that ends this.
    said_root = bool(unusable) and os.path.realpath(unusable) == os.path.realpath(cfg.agent_root)
    also_locked = "" if said_root else f"{cfg.agent_root} is write-locked, and "
    # REVIEWER D1/G1: THE REFUSAL NAMES THE COMMAND THAT ENDS *THIS* FAILURE. `add-fleet` fixes a
    # fleet no org owns; an org that owns the fleet but has no folder needs `cct org set-folder`; a
    # folder whose directory is missing needs the directory. `orgs.folder_gap` tells them apart and
    # all four refusal sites read it (a census,
    # `test_qa.py::test_no_refusal_site_builds_its_own_org_folder_advice`, keeps that true; cwm-28
    # is its mutation).
    subject, fix = orgs.folder_gap(cfg, fleet=fleet, project=project)
    fix_line = f"    {fix}        # then retry, the org folder answers\n" if fix else ""
    # cct-7: `cct repoint` rewrites an EXISTING record. With no name, or a name that has no
    # record yet (a fresh spawn), it would answer "no such session", so the hint is dropped there
    # and only the fixes that can work are offered.
    has_record = bool(name) and mapping.exists(cfg, name)
    repoint_line = (
        f"    cct repoint {name} <dir> --apply   # record where this work belongs\n"
        if has_record
        else ""
    )
    tail = (
        "  The conversation is addressed by uuid, so nothing is lost by repointing first."
        if has_record
        else "  No session record exists for this spawn yet, so there is nothing to repoint."
    )
    raise failed(
        f"cct: {where}, {also_locked}{subject} — refusing to launch into a directory nothing "
        f"can write.\n"
        f"  Fix, any one of:\n"
        f"{repoint_line}"
        f"{fix_line}"
        f"    re-spawn with --cwd <dir>\n"
        f"{tail}"
    )


def _refuse_gone_cwd(cwd: str) -> None:
    """#151's refusal: a cwd that is not there means the TREE MOVED, and relocate owns that.

    Lifted out of `create_session` so the restart paths can ask it BEFORE they kill anything
    (#154) without a second copy of the words. It stays the FIRST of the two cwd questions: a
    gone directory and the locked root have different repairs -- `cct relocate <old> <new>`
    moves the transcripts with the tree, `cct repoint` rewrites a record that was never right
    -- and asking in this order is what stops either one answering for the other.
    """
    if not os.path.isdir(cwd):
        raise usage(
            f"cct: recorded cwd '{cwd}' is gone; "
            "repair it with `cct relocate <old> <new>` or resume with an explicit "
            "`--cwd <dir>`."
        )


def _usable_cwd(cfg: Config, cwd: str, fleet: str, project: str, *, name: str = "") -> str:
    """The cwd a session is actually launched in. EVERY fallback goes through here.

    Seven `or cfg.agent_root` fallbacks in resolve.py and this module hand out the bare root
    when a record or mapping carries no cwd of its own, every one of them as a `Resolution.cwd`
    that arrives here. The root IS a directory, so a missing-dir test alone walks past all of
    them and the engine starts in a chmod a-w directory. All three launch paths ask this
    function instead: `create_session`, the in-place respawn of `cct switch`, and `cct branch`
    -- the two latter never go through create_session at all.

    Keyed on the permission inside `_is_locked_root`, so an unlocked host and the test sandbox
    get the identical answer they did before the lock.
    """
    if cwd and os.path.isdir(cwd) and not _is_locked_root(cfg, cwd):
        return cwd
    return _replacement_cwd(cfg, cwd, fleet, project, name=name)


def create_session(
    cfg: Config,
    world: World,
    res: Resolution,
    sa: SpawnArgs,
    *,
    force_title: bool = False,
) -> dict[str, Any]:
    """Prepare then launch, writing the mapping before the pane (F1)."""
    return run_steps(create_session_steps(cfg, world, res, sa, force_title=force_title))


def run_steps(steps: Generator[float, None, _T]) -> _T:
    """Drive one stepped launch to its end, sleeping each pause it asks for."""
    while True:
        try:
            pause = next(steps)
        except StopIteration as done:
            return cast("_T", done.value)
        time.sleep(pause)


def create_session_steps(
    cfg: Config,
    world: World,
    res: Resolution,
    sa: SpawnArgs,
    *,
    force_title: bool = False,
) -> Generator[float, None, dict[str, Any]]:
    """`create_session` as a generator: each yield is the pause before the next confirm poll.

    The first step launches; the name's spawn lock is held until the confirm settles. A caller
    may interleave several of DIFFERENT names on one thread (`cct recover`).
    """
    with spawnlock.spawn_lock(cfg, res.name):  # W9: one spawn of a name at a time
        if world.has_live(res.name):  # a rival won while we waited: not twice, mapping untouched
            raise AlreadyUpError(
                f"cct: '{res.name}' came up while this spawn waited for its turn (another spawn "
                f"or wake got there first); not started twice, its mapping was not touched",
                EXIT_BLOCKED,
            )
        since = wall_clock()  # a failure message quotes only what this launch recorded
        with _spawner_scope():
            m = prepare_session(cfg, world, res, sa, force_title=force_title)()
        yield from _confirm_steps(cfg, world, res.name, m, since)
        return m


# The post-launch confirm window: a launch whose pane dies INSIDE it is FAILED, never
# "revived" (P0, 12-21, host-A: `cct recover` reported engine=vibe agents revived whose pane —
# and so their whole tmux session — died ~1 s after launch, because nothing looked). Short and
# bounded on purpose: it only has to outlast the launch-refusal class (an engine that exits
# at argv parse, ~1 s measured), not a big transcript's load time. The suite zeroes it via
# CCT_TEST_REVIVE_CONFIRM_S (and the engine bound below) so the gate wall time does not grow.
_CONFIRM_WINDOW_S = 2.5
_CONFIRM_POLL_S = 0.25
# The window ends early once a pty launch's engine runs and has drawn its own input box this many
# polls in a row, the same engine pid each time: argv parse, where the refusal class dies, is long
# past (`_engine_drawn`).
_CONFIRM_DRAWN_POLLS = 2
# A pty launch is additionally held to its ENGINE, on its OWN longer bound: the holder writes
# the engine record only at face-attach (two cct pythons deep in the chain), so a LOADED host
# — exactly the mass-revive case this exists for — can legitimately take longer than the
# session window to get there (review r1 SHOULD 2). The same bound as the face's own holder
# wait; 0 skips the engine phase (the suite's flat-gate setting, unit-pinned instead).
_ENGINE_CONFIRM_S = 10.0
_ENGINE_POLL_S = 0.1


def _launch_reason(cfg: Config, name: str, m: dict[str, Any], since: float) -> str:
    """What the dead launch said (panegone.launch_reason), for the end of its failure message."""
    from . import panegone  # lazy (HERDR-SPEED): a failed launch only

    log = os.path.join(cfg.pty_dir, f"{mapping.session_ident(m, name)}.holder.log")
    return panegone.launch_reason(cfg, name, log, since)


def _confirm_steps(
    cfg: Config, world: World, name: str, m: dict[str, Any], since: float = 0.0
) -> Generator[float, None, None]:
    """THE shared revive check: when this returns, a tmux session for `name` is LIVE.

    `tmux new-session -d` answers the moment the session exists, so a launch that only looks
    at its rc says "revived" for a pane that dies a breath later (the engine refused the argv,
    the pane exited, and with it the session vanished). Every create_session caller — recover,
    restore, a `cct <name>` wake, a send's revive, adopt — reports through this, so the verb's
    answer is the pane's truth, not tmux's. This proves LIVE, not READY: a session that
    starts and then parks on a dialog stays the titler/drain machinery's problem, because
    readiness is unprovable inside a bounded wait (big transcripts load for tens of seconds).
    `world.has_live` is the World contract (the rival check four lines up in create_session
    uses it too; the in-process fakes implement it, not `.tmux`).

    A pty launch is also held to its ENGINE: the face can outlive a refused engine by a
    moment, and a "live" session over a dead engine is the same lie. The engine record is
    POLLED through its own bound (not sampled once at the window's close), so a slow
    face→holder→engine chain on a loaded host is waited for, not false-failed. The mapping is
    already on disk either way, so the failure names the retry that works.
    """
    # seconds: how long a revive keeps checking its new pane before it calls itself a success
    window = float(
        cfg.test_hook("CCT_TEST_REVIVE_CONFIRM_S") or _CONFIRM_WINDOW_S  # revive confirm window, s
    )
    # codex with no session id refuses a plain retry ("cannot resume safely"): name what works
    retry = (
        f"cct {name} --new" if m.get("engine") == "codex" and not m.get("uuid") else f"cct {name}"
    )
    deadline = time.monotonic() + max(window, 0.0)
    drawn, pid = 0, None
    while _launched_alive(world, name, m):
        if time.monotonic() >= deadline:
            break
        was, pid = pid, _engine_drawn(cfg, world, name, m)
        drawn = 0 if pid is None else drawn + 1 if pid == was else 1
        if drawn >= _CONFIRM_DRAWN_POLLS:
            break
        yield _CONFIRM_POLL_S
    if not _launched_alive(world, name, m):
        gone = "its pane is dead" if world.has_live(name) else "no live tmux session"
        raise failed(
            f"cct: '{name}' did NOT come up — its pane died at launch ({gone} "
            f"after {window:g}s). The engine refused the launch or exited at once; the mapping "
            f"is on disk, so `{retry}` retries safely once the cause is fixed."
            f"{_launch_reason(cfg, name, m, since)}"
        )
    if not m.get("pty"):
        return
    from . import ptyhost  # lazy (HERDR-SPEED): a launch-only cost, same import as _launch_pane

    bound = float(
        cfg.test_hook("CCT_TEST_REVIVE_ENGINE_CONFIRM_S")  # pty engine confirm bound, s
        or _ENGINE_CONFIRM_S
    )
    if bound <= 0.0:  # the suite's flat-gate setting: the unit pins cover the phase instead
        return
    ident = mapping.session_ident(m, name)
    engine_deadline = time.monotonic() + bound
    while ptyhost.engine_pid(cfg, ident) is None:
        if not world.has_live(name):
            raise failed(
                f"cct: '{name}' did NOT come up — its pane died at launch (no live tmux "
                f"session while waiting for its engine). The engine refused the launch or "
                f"exited at once; the mapping is on disk, so `{retry}` retries safely "
                f"once the cause is fixed."
                f"{_launch_reason(cfg, name, m, since)}"
            )
        if time.monotonic() >= engine_deadline:
            raise failed(
                f"cct: '{name}' did NOT come up — its pty-hosted engine is not running "
                f"(no live engine after {bound:g}s). The engine refused the launch or "
                f"exited at once; the mapping is on disk, so `{retry}` retries safely "
                f"once the cause is fixed."
                f"{_launch_reason(cfg, name, m, since)}"
            )
        yield _ENGINE_POLL_S


def _engine_drawn(cfg: Config, world: World, name: str, m: dict[str, Any]) -> int | None:
    """The engine pid of a pty launch whose own input box is at the bottom of the pane, else None.

    Pty only: its holder records a later death itself (`panegone.record_exit`), so an early "up"
    hides nothing; a plain pane or a cell that dies may never have been seen by the sweep. Only
    claude's and codex's frames prove a drawn box (a bare marker is not enough: a usage error
    prints `>` too). Anything else, a dialog or an unreadable pane: the window runs in full. The
    rows are judged here and dropped.
    """
    engine = m.get("engine")
    if not m.get("pty") or engine not in ("claude", "codex"):
        return None  # by name: `live_composer` reads an unknown engine as claude
    from . import prompts, ptyhost  # lazy (HERDR-SPEED): a launch-only cost

    try:
        pane = world.tmux.capture_pane(name)
    except (AttributeError, OSError, CctError):  # an in-process fake, or tmux refused
        return None
    rows = prompts.tail_rows(pane, prompts.COMPOSER_ROWS)
    at = engines.live_composer(engine, rows)
    # under the box both engines print only indented status rows: a line at column 0 there is
    # something said after it (a shell error below an old box)
    if at is None or any(not (r[:1].isspace() or r.startswith("─")) for r in rows[at + 1 :]):
        return None
    return ptyhost.engine_pid(cfg, mapping.session_ident(m, name))


def _launched_alive(world: World, name: str, m: dict[str, Any]) -> bool:
    """A session whose pane still runs: a cell keeps a DEAD pane (`remain-on-exit`).

    A pty face is not asked: its holder respawns it, and its engine is checked on its own.
    A World with no `pane_dead` (an in-process fake) has no panes to keep.
    """
    if not world.has_live(name):
        return False
    dead = getattr(world, "pane_dead", None)
    return bool(m.get("pty")) or dead is None or not dead(name)


def confirm_launch(
    cfg: Config, world: World, name: str, m: dict[str, Any], since: float = 0.0
) -> None:
    """`_confirm_steps` run to its end: for the launches that do not go through create_session."""
    run_steps(_confirm_steps(cfg, world, name, m, since))


def _launch_confirmed(
    cfg: Config,
    world: World,
    name: str,
    m: dict[str, Any],
    launch: Callable[[], dict[str, Any]],
    verb: str,
) -> None:
    """A relaunch of a stopped agent, reported by what its pane did (B1).

    The failure also goes on the bus: a self-restart runs detached, where nobody reads stderr.
    """
    since = wall_clock()
    launched: dict[str, Any] = {}
    try:
        launched = launch()
        confirm_launch(cfg, world, name, launched, since)
    except CctError as e:
        # a launch that raised may or may not have stopped the old pane first: look
        down = bool(launched) or not _launched_alive(world, name, m)
        msg = f"cct {verb}: '{name}' {'was stopped and ' if down else ''}NOT restarted — {e}"
        if down:
            msg += f"\n'{name}' is DOWN: `cct {name}` brings it back once the cause is fixed."
        log_message(
            cfg,
            "cct",
            name,
            m.get("project") or orgs.project_of_cwd(cfg, m.get("cwd", "")),
            "high",
            "restart-failed",
            msg,
        )
        raise CctError(msg, e.exit_code) from None


class _PreparedSession(NamedTuple):
    """Checked launch inputs; no mapping or running host has changed yet."""

    prev: dict[str, Any]
    cwd: str
    eng: Engine
    model: str
    effort: str
    fleet: str
    account: str
    mcp: bool
    pty: bool
    session_uuid: str
    resume_status: str
    argv: list[str]
    env_prefix: dict[str, str]
    acct_label: str
    auth_env: dict[str, str]
    engine_args: dict[str, Any] | None  # None = leave the stored record alone


def launch_command(cfg: Config, eng: engines.Engine) -> str:
    """The launch command to record for an agent.

    The override string, else the binary as this env resolves it (absolute), shlex-joined;
    "" when there is nothing to record.
    """
    argv = eng.command(cfg)
    if not argv[0]:
        return ""
    return shlex.join([shutil.which(argv[0]) or argv[0], *argv[1:]])


def _apply_role(
    cfg: Config, name: str, sa: SpawnArgs, res: Resolution, fleet: str = "", cwd: str = ""
) -> None:
    """A FRESH spawn gets its role profile (`--role`, else by name; empty for throwaway spawns).

    A sandbox-model CELL agent gets none of it (`cell=True`): the profile docs are host paths
    (`~/Agent/...`, the fleet-report schema) and the cell can neither read nor use them.
    """
    if res.mode != "fresh":
        return
    from . import containerrunner, roles, sandboxmodel
    from . import ttl as ttl_mod

    timed = ttl_mod.effective(cfg, name, sa.ttl, sa.test, fresh=True) is not None
    host, org = containerrunner.launch_view(cfg, fleet, cwd, strict=False)
    cell = bool(org) and sandboxmodel.cell_applies(host, org, fleet)
    roles.apply(cfg, sa, throwaway=sa.bench or timed, cell=cell, name=name)


def _opencode_revive_id(
    cfg: Config, eng: engines.Engine, res: Resolution, fleet: str, cwd: str, recorded: str
) -> str:
    """The `ses_` id a revive reattaches to, '' for a fresh start (RSM-15); `recorded` otherwise.

    opencode mints its id on the first message, so the mapping has none until cct reads it from
    the engine's store (opencodeid): a revive picks it up here and records it through the
    mapping write that follows.
    """
    if res.mode != "resume" or eng.name != "opencode":
        return recorded
    found = opencodeid.find(cfg, res.name, fleet, cwd, recorded)
    if not found and opencodeid.foreign(cfg, res.name, fleet, cwd, recorded):
        return ""  # this launch cannot open it: never `--session` an id from another store
    # nothing readable: hand back what was recorded, so the fresh-fallback names the dropped id
    return found or recorded


def _log_resume_fallback(cfg: Config, name: str, res: Resolution, msg: str) -> None:
    """The high-priority bus row both resume-to-fresh fallbacks write."""
    log_message(cfg, "cct", name, orgs.project_of_cwd(cfg, res.cwd), "high", "resume_fallback", msg)


def _never_started(cfg: Config, name: str, res: Resolution, eng: engines.Engine) -> bool:
    """True (and said so) when a RESUME names a uuid that has no transcript: it never started.

    `claude --resume <uuid>` finds no conversation and the pane exits at once, and every later
    send then said "died mid-send" (2026-12-08: two spawns killed with their tmux server were
    resumed onto a transcript-less uuid). The caller starts it FRESH instead, pinned to the same
    uuid with --session-id (the #50-B.1 recovery `resolve` already does for a seconds-old record).
    """
    if res.mode != "resume" or not res.uuid or not eng.supports_session_id or eng.name == "codex":
        return False  # (codex ids come from its own rollout files, not from us)
    from . import transcripts  # lazy: only a resume needs the transcript store

    if not transcripts.has_store(eng.name) or transcripts.locate(
        cfg, {"uuid": res.uuid, "engine": eng.name}
    ):
        return False
    print(
        f"cct: '{name}' never started (no transcript for uuid {res.uuid}); "
        f"starting it FRESH instead of resuming",
        file=sys.stderr,
    )
    _log_resume_fallback(
        cfg,
        name,
        res,
        f"never-started: no transcript for uuid={res.uuid}; started fresh in {res.cwd}",
    )
    return True


def _new_pinned_id(eng: engines.Engine) -> str:
    """A new conversation id for a fresh launch of an engine that pins one at spawn, else ''."""
    if not eng.pin_session_id:
        return ""
    import uuid as uuid_mod  # lazy: uuid drags platform in (HERDR-SPEED)

    return str(uuid_mod.uuid4())


def _resolve_fleet(
    cfg: Config, world: World, res: Resolution, sa: SpawnArgs, prev: dict[str, Any], cwd: str
) -> str:
    """The fleet a launch belongs to (and, on a fresh spawn, the role profile it gets)."""
    name = res.name
    # SPN fleet inheritance (owner ruling 2026-10-23). Frozen precedence, and this line is all
    # three rungs in order: the FLAG, then the NAME's own respawn history, then the SPAWNER's
    # fleet, then none. Scoped to a FRESH spawn per the ruling's wording: a resume that never
    # had a fleet does not acquire one now, which keeps the rollback "unset the rung" exact.
    fleet = sa.fleet or prev.get("fleet", "")
    if not fleet and res.mode == "fresh":
        fleet = _spawner_fleet(cfg, world)
    if sa.bench:  # a test/bench job: the spawner's fleet's ONE bench sub-fleet, never a guess
        fleet = fleetreq.bench_fleet(cfg, sa.fleet or _spawner_fleet(cfg, world) or fleet)
    _apply_role(cfg, name, sa, res, fleet, cwd)  # kickoff line + role tag, before brief/mapping
    if res.mode == "fresh" and fleetreq.enabled(cfg):
        fleet = fleetreq.settle(cfg, name, fleet, cwd)  # Owner: never an agent without fleet + org
    _judge_fleet(cfg, world, res, sa, prev, fleet)  # LAST: settle may derive one from the cwd
    return fleet


def _judge_fleet(
    cfg: Config,
    world: World,
    res: Resolution,
    sa: SpawnArgs,
    prev: dict[str, Any],
    fleet: str,
) -> None:
    """Refuse a launch into `fleet` that only the human may decide (`membership.check_agent`).

    A record speaks for its own conversation only: resuming that is a move from the record's fleet.
    Anything else (no readable record, a fresh start, another conversation under `--id`) is a
    newcomer (`judge_newcomer`): a private fleet's own agents spawn into it, anyone else needs the
    human.
    """
    from . import membership

    name, cmd = res.name, f"cct {res.name} --fleet"
    if prev:  # the record's agent may not leave its fleet either
        membership.check_agent(cfg, cmd, name, str(prev.get("fleet") or ""), fleet)
        if res.mode == "resume" and _same_conversation(sa.id_uuid, prev):
            return
    elif _moves_in(cfg, name, sa, fleet):
        return
    judge_newcomer(cfg, world, cmd, name, fleet)


def _same_conversation(ident: str, prev: dict[str, Any]) -> bool:
    """Is `ident` (`--id`, '' = none asked for) a conversation the record `prev` holds?"""
    if not ident:
        return True
    history = [h.get("uuid") for h in prev.get("history") or [] if isinstance(h, dict)]
    return ident.lower() in {str(u).lower() for u in (prev.get("uuid"), *history) if u}


def _moves_in(cfg: Config, name: str, sa: SpawnArgs, fleet: str) -> bool:
    """Is this the target side of a `cct move` of a private fleet's agent?

    The hop carries no proof of who asked, so the central DB answers: another host's record of the
    SAME conversation, under this name and in this fleet. The host's own configuration names that
    DB, never the caller's. A brief is never part of a move.
    """
    from . import dbmappings, privacy

    if not sa.id_uuid or sa.brief or not privacy.is_private_fleet(cfg, fleet):
        return False
    # (a replica that does not have the record yet gets one pull)
    return fleet in [
        orgs.after_pull(v, functools.partial(dbmappings.moving_fleet, v, name, sa.id_uuid))[0]
        for v in privacy.host_views(cfg)
    ]


def _refuse_bound_running(
    cfg: Config,
    world: World,
    res: Resolution,
    sa: SpawnArgs,
    prev: dict[str, Any],
    engine: str,
    cwd: str,
) -> None:
    """A resume that binds a conversation this name's record does not hold: adopt's guard."""
    if res.mode != "resume" or not res.uuid:
        return
    own = bool(prev.get("uuid")) and (not sa.id_uuid or _same_conversation(res.uuid, prev))
    if own and not prev.get("claim"):
        return  # the name's own conversation: its revive and restart are as before
    from . import adopt, adoptself  # local: adopt imports create_session from here

    verb = f"cct: '{res.name}'"
    if own:  # `adopt --self` claimed it and no resume has proven it yet: a first bind still
        adoptself.refuse_claimant_running(cfg, world, prev, quit_it=sa.quit_it, verb=verb)
    adopt.guard_bind(cfg, world, engine, res.uuid, cwd, quit_it=sa.quit_it, verb=verb)


def judge_preflight(cfg: Config, world: World, res: Resolution, sa: SpawnArgs) -> None:
    """`--would-accept`: refuse what the launch itself would refuse over its fleet; start nothing.

    `cct move` stops and archives the source on a yes, so the answer must be the real one.
    """
    prev = world.mapping(res.name) or {}
    cwd = sa.cwd or res.cwd
    fleet = _resolve_fleet(cfg, world, res, sa, prev, cwd)
    engine = sa.engine or (prev.get("engine") if res.mode == "resume" else "") or "claude"
    _refuse_bound_running(cfg, world, res, sa, prev, engine, cwd)
    if (sa.engine or prev.get("engine")) != "opencode":
        return
    model = spawn_model(cfg, "opencode", res.mode, sa.model, prev, res.name)
    if not _key_comes_from_the_container(cfg, model, fleet):
        project = sa.project or res.explicit_project
        provider, key_file, used = _opencode_key(cfg, res.name, model, fleet, project)
        _judge_key(cfg, world, res, sa, prev, fleet, used, _key_owner(provider, key_file))


def _judge_key(
    cfg: Config,
    world: World,
    res: Resolution,
    sa: SpawnArgs,
    prev: dict[str, Any],
    judged: str,
    fleet: str,
    owner: str,
) -> None:
    """Judge what finding the opencode key decided after `judged` had passed.

    A spawn without a fleet takes the `fleet` its key file is named after; --project or the name
    may also have picked the key of another fleet (`owner`).
    """
    from . import membership

    if fleet != judged:
        _judge_fleet(cfg, world, res, sa, prev, fleet)
    if owner and owner != fleet:  # '' = the shared key, or a model that needs none
        membership.check_key(cfg, res.name, fleet, owner, _proven_fleet(cfg))


def _resolve_account(
    cfg: Config, res: Resolution, sa: SpawnArgs, prev: dict[str, Any], fleet: str
) -> str:
    """The account a launch runs under: flag, resumed record, fleet, profile default.

    A resumed record of "" means the DEFAULT account ran it (every other one records its label), so
    the fleet map does not apply: `cct account set-fleet` promises that existing members stay.
    """
    if res.mode == "resume" and "account" in prev and not sa.account:
        return prev["account"] or "default"
    return (
        sa.account
        or _fleet_account(cfg, fleet)
        or cfg.account_default  # CFG-08: profile default account — last rung before hardcoded
        or ""
    )


def _resolve_mcp(
    cfg: Config, res: Resolution, sa: SpawnArgs, prev: dict[str, Any], eng: Engine
) -> tuple[bool, str]:
    """Whether this launch carries cct's MCP tools, and the config path it passes."""
    from . import mcp as mcp_mod  # local: mcp imports cct_bin from here

    # #101 Unit B, RSM-01 shape: the FLAG wins, else a resume replays the mapping's opt-in. A
    # fresh spawn without --mcp over an old mapping clears it. The config file is cct's own
    # (<cct_dir>/mcp/cct.json, written here, never a human's ~/.claude.json).
    # cct-5: a FRESH claude/codex/opencode spawn gets the tools by default (CCT_MCP_DEFAULT=off opts
    # out); a resume replays only what the mapping recorded, so old sessions never change.
    mcp = sa.mcp or (
        bool(prev.get("mcp"))
        if res.mode == "resume"
        else cfg.mcp_default and eng.name in mcp_mod.DEFAULT_ENGINES
    )
    mcp_config = mcp_mod.launch_config(cfg, eng) if mcp else ""
    if eng.name == "codex" and not mcp_config:
        mcp = False  # warned above: the mapping records what the launch really carries
    return mcp, mcp_config


def _resolve_pty(
    cfg: Config,
    res: Resolution,
    sa: SpawnArgs,
    prev: dict[str, Any],
    eng: Engine,
    fleet: str,
    cwd: str,
) -> bool:
    """Whether this launch runs under the pty host."""
    # Explicit flags win, then a recorded boolean on resume, then the host default.
    # An absent legacy rider inherits; an explicit False remains an opt-out.
    pty = (
        sa.pty
        if sa.pty is not None
        else bool(prev.get("pty", cfg.pty_default))
        if res.mode == "resume"
        else cfg.pty_default
    )

    return _container_gate(cfg, eng.name, fleet, pty, cwd)


def _launch_argv(
    cfg: Config,
    name: str,
    res: Resolution,
    eng: Engine,
    fleet: str,
    cwd: str,
    *,
    model: str,
    yolo: bool,
    effort: str,
    mcp_config: str,
) -> tuple[list[str], str, str]:
    """The engine argv, the session uuid it pins, and the resume status to record."""
    never_started = _never_started(cfg, name, res, eng)
    session_uuid = res.uuid  # a never-started agent keeps its uuid: --session-id pins it (#50-B.1)
    resume_status = "fresh-fallback" if never_started else "none"
    session_uuid = _opencode_revive_id(cfg, eng, res, fleet, cwd, session_uuid)
    if res.mode == "resume" and not never_started:
        argv = eng.resume_argv(
            cfg,
            model=model,
            session_id=session_uuid,
            yolo=yolo,
            effort=effort,
            mcp_config=mcp_config,
        )
        if argv is None:
            # RSM-15 fresh-fallback: engine cannot reliably resume.
            print(
                f"cct: WARN — engine '{eng.name}' cannot reliably resume; starting "
                f"FRESH in same cwd (uuid={session_uuid or res.uuid} dropped)",
                file=sys.stderr,
            )
            _log_resume_fallback(
                cfg,
                name,
                res,
                f"engine={eng.name} resume_cmd empty; dropped uuid={session_uuid or res.uuid}; "
                f"started fresh in {res.cwd}",
            )
            session_uuid = ""
            resume_status = "fresh-fallback"
            # PIN-ID: the fresh conversation gets a NEW pinned id (never the dropped one:
            # that id may still name a session the engine refuses to reopen), so the
            # mapping is not left id-less and the next revive can resume precisely.
            session_uuid = _new_pinned_id(eng)
            argv = eng.launch_argv(
                cfg,
                model=model,
                session_id=session_uuid,
                yolo=yolo,
                effort=effort,
                mcp_config=mcp_config,
            )
        else:
            resume_status = "resumed"
            if eng.name == "codex" and not session_uuid:
                # CODEX-ID ruling (b): only via the explicit --last override. Recorded durably,
                # not just printed: "resumed by the newest conversation on the box" is what an
                # operator needs months later when the history looks wrong.
                resume_status = "last-override"
    else:
        if (eng.supports_session_id or eng.pin_session_id) and not session_uuid:
            # F1: uuid known at t0; a PRE-SET res.uuid on a fresh spawn is the #50-B.1
            # complete-the-spawn path (same engine uuid a mid-spawn crash left behind).
            import uuid as uuid_mod  # lazy: uuid drags platform in (HERDR-SPEED)

            session_uuid = str(uuid_mod.uuid4())
        argv = eng.launch_argv(
            cfg,
            model=model,
            session_id=session_uuid,
            yolo=yolo,
            effort=effort,
            mcp_config=mcp_config,
        )
    return argv, session_uuid, resume_status


def _opencode_isolation(
    cfg: Config,
    name: str,
    res: Resolution,
    sa: SpawnArgs,
    eng: Engine,
    model: str,
    fleet: str,
    env_prefix: dict[str, str],
    settled: Callable[[str, str, str], None] | None = None,
) -> tuple[dict[str, str], str]:
    """The per-session auth env opencode needs and the fleet its key resolved to (others: as is).

    `settled` gets that fleet, the provider and the key file ('' = no key) before anything is
    written: a launch it refuses leaves no key behind and changes nothing.
    """
    # FLT-12: opencode per-session XDG isolation. Resolve the fleet key, write a
    # per-session auth.json under an isolated XDG_DATA_HOME so two opencode devs
    # on different keys never read each other's auth (config stays SHARED).
    own = eng.name == "opencode" and not _key_comes_from_the_container(cfg, model, fleet)
    provider = key_file = ""  # no key of this host
    if own:
        provider, key_file, fleet = _opencode_key(
            cfg, name, model, fleet, sa.project or res.explicit_project
        )
    if settled:
        settled(fleet, provider, key_file)
    if own:
        # per-session XDG_DATA_HOME under CCT_DIR: isolates each auth.json, so two opencode devs on
        # different keys never read each other's auth. The path derives from `cfg.cct_dir`, not
        # HOME, so the isolation does not depend on the test harness sandboxing HOME.
        xdg_dir = os.path.join(cfg.cct_dir, "opencode-xdg", name)
        privdirs.makedirs(os.path.join(xdg_dir, "opencode"))
        os.chmod(xdg_dir, 0o700)
        creds: dict[str, Any] = {}  # a keyless model: empty, never the user's own auth.json
        if key_file:
            with open(key_file) as fh:
                creds[provider] = {"type": "api", "key": fh.read().strip()}
        import json as _json

        auth = os.path.join(xdg_dir, "opencode", "auth.json")
        # CREATED 0600, NOT CHMOD'ED TO IT AFTERWARDS. `open(auth, "w")` creates the file with
        # the umask default (0644 on most boxes) and the API key is written into it BEFORE the
        # chmod below runs, so for that window any same-host user could read the key. O_CREAT
        # with an explicit mode closes the window; the chmod stays because O_CREAT's mode does
        # not touch a file that already exists (a restart reuses the path).
        fd = os.open(auth, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            _json.dump(creds, fh)
        os.chmod(auth, 0o600)
        env_prefix = dict(env_prefix)
        env_prefix["XDG_DATA_HOME"] = xdg_dir
    return env_prefix, fleet


def _await_engine_left_behind(cfg: Config, name: str, prev: dict[str, Any], uuid: str) -> None:
    """Before `name` moves to ANOTHER conversation: its previous engine is gone, or refuse.

    Right after a tmux crash the holder has not said "orphaned" yet, so `refuse_second_writer`
    lets the move through; the launch then found the engine kept and reattached it, with the
    mapping already naming the new conversation. Asked BEFORE the mapping is written: a refusal
    leaves the record on the conversation that engine writes.
    """
    from . import transcripts

    old = str(prev.get("uuid") or "").strip()
    if not (prev.get("pty") and uuid and old):
        return
    if transcripts.terminal_uuid(cfg, old)[0] == transcripts.terminal_uuid(cfg, uuid)[0]:
        return  # its own conversation: a kept engine is simply given a pane
    if not _wait_pty_engine_gone(cfg, mapping.session_ident(prev, name)):
        raise failed(
            f"cct: '{name}' has no pane but its engine still runs, on conversation {old[:8]}, not "
            f"{uuid[:8]}. Nothing changed. `cct {name}` opens it; or `cct kill {name}` stops it, "
            f"then retry."
        )


def _other_conversation(res: Resolution, sa: SpawnArgs, prev: dict[str, Any]) -> bool:
    """Whether this launch puts a conversation under the name other than the one recorded."""
    return res.mode == "fresh" or bool(sa.id_uuid and sa.id_uuid != prev.get("uuid"))


def prepare_session(  # noqa: PLR0915 — one preflight, every refusal before the launch
    cfg: Config,
    world: World,
    res: Resolution,
    sa: SpawnArgs,
    *,
    force_title: bool = False,
    before_pane: Callable[[], None] | None = None,
    committed: dict[str, Any] | None = None,
) -> Callable[[], dict[str, Any]]:
    """Resolve and validate a launch before replacing a running host.

    Returns the actual launch continuation, shared by create_session and restart paths.
    Preparation may provision account/trust files, but never changes the session mapping or
    touches its running host. The continuation retains the checked cwd, engine and argv.
    """
    from . import mcp as mcp_mod  # local: mcp imports cct_bin from here
    from . import privacy
    from .resolve import _fresh_cwd, refuse_second_writer

    name = res.name
    mapping.refuse_archived(
        cfg,
        name,
        force_new=sa.force_new,
        ident=sa.id_uuid,
        check=sa.would_accept,
        new_identity=sa.force_new_identity,
    )
    refuse_second_writer(world, name, res)  # before a restart's kill: nothing is touched yet
    prev = world.mapping(name) or {}
    if home := live_elsewhere(cfg, name, prev):
        # the launch would take the agent's engine and pty over, and so end the real one
        raise failed(
            f"cct: '{name}' is (or may be) running on another tmux server, {home}; a second start "
            f"from here would end it. Open it there: tmux -S {home} attach -t '={name}'"
        )
    _await_engine_left_behind(cfg, name, prev, res.uuid)
    cwd = _fresh_cwd(cfg, world, sa, "") if sa.cwd else res.cwd
    _refuse_gone_cwd(cwd)

    # RSM-01 replay: on resume, mapping values win unless flags override.
    engine_name = sa.engine or (prev.get("engine") if res.mode == "resume" else "") or "claude"
    if sa.engine_cmd:
        # M23 REVIVE: a send-triggered revive replays the command the agent was started with,
        # never the sender's env (the sender's CCT_ENGINE_CMD_* / PATH decided the binary).
        cfg = with_engine_cmd(cfg, engine_name, sa.engine_cmd)
    eng = engines.get(cfg, engine_name)
    model = spawn_model(cfg, eng.name, res.mode, sa.model, prev, name)
    # RSM-01 replay, same shape as model one line up: the FLAG wins, else the mapping's
    # value on a resume. That inheritance IS the point -- a resumed codex session silently
    # reverting to the configured default effort is the defect this unit fixes, and it is the
    # same defect `model` had on that very path.
    effort = sa.effort or (prev.get("effort", "") if res.mode == "resume" else "")
    fleet = _resolve_fleet(cfg, world, res, sa, prev, cwd)
    account = _resolve_account(cfg, res, sa, prev, fleet)
    yolo = sa.yolo or yolo_forever(cfg)
    mcp, mcp_config = _resolve_mcp(cfg, res, sa, prev, eng)
    pty = _resolve_pty(cfg, res, sa, prev, eng, fleet, cwd)
    if pty:  # said HERE, in the caller's terminal: inside the pane it dies unread
        ident = prev.get("cct_uuid") or prev.get("uuid") or "0" * 36  # a new one is a uuid
        ptyholder.check_socket_room(cfg, str(ident))

    argv, session_uuid, resume_status = _launch_argv(
        cfg,
        name,
        res,
        eng,
        fleet,
        cwd,
        model=model,
        yolo=yolo,
        effort=effort,
        mcp_config=mcp_config,
    )

    env_prefix, acct_label = _account_env(cfg, eng, account)
    if res.mode == "resume":
        from .accounts import refuse_split

        refuse_split(cfg, eng, name, prev, account, res.uuid)
    if mcp and eng.name == "opencode":  # opencode has no flag: its config rides OPENCODE_CONFIG
        env_prefix = {**env_prefix, "OPENCODE_CONFIG": mcp_mod.ensure_opencode_config(cfg)}

    judged = fleet

    def settled(fleet: str, provider: str, key_file: str) -> None:
        owner = _key_owner(provider, key_file)
        try:
            _judge_key(cfg, world, res, sa, prev, judged, fleet, owner)
        except CctError as e:
            # a new name: whatever lies under it is not this caller's to move. A fleet that is only
            # private as a guess (the list is lost): the refusal is enough, the login file stays
            if not prev or owner not in privacy.private_fleets(cfg):
                raise
            raise CctError(f"{e}{_key_aside(cfg, name, key_file)}", e.exit_code) from None
        if eng.name == "opencode" and res.mode == "fresh" and not prev and not sa.would_accept:
            opencodeid.leftover_aside(cfg, name)  # a new identity starts with an empty store

    env_prefix, fleet = _opencode_isolation(
        cfg, name, res, sa, eng, model, fleet, env_prefix, settled
    )

    # A moved cwd needs relocate (including its transcripts); the locked root needs repoint
    # or its fleet's org folder. In-place account switching asks _resume_res for both.
    # Use the explicit --cwd result above, not the unoverridden Resolution.cwd.
    cwd = _usable_cwd(cfg, cwd, fleet, sa.project or res.explicit_project, name=res.name)

    _refuse_bound_running(cfg, world, res, sa, prev, eng.name, cwd)

    # SPAWN-TRUST site 1 of 2, and it covers more paths than it looks: `restart` calls
    # this preparation, as do auto-resume on the send path and `cct restore`, so every fresh
    # spawn AND every revive is pre-trusted here. Placed AFTER cwd validation deliberately --
    # pre-trusting `res.cwd` would ignore an explicit --cwd override on resume.
    _pretrust_cwd(cfg, eng, env_prefix, cwd)

    # #40 TMUX-GLOBAL IMMUNITY: every identity var this engine understands is either SET by us or
    # explicitly REMOVED from the child env, never inherited from the tmux server's global
    # environment. RESOLVED BEFORE THE MAPPING IS WRITTEN: `_auth_env` can REFUSE the launch, and
    # running it after `mapping.upsert` left an orphan dormant mapping (uuid with no transcript)
    # and overwrote started_at/resume_status of a RESUME that never moved. A refusal now leaves the
    # store as it found it.
    auth_env = _auth_env(cfg, eng, account)

    # the stored engine flag holds for the conversation it was set on: a resume replays it, a
    # spawn takes the human's --engine-arg
    granted = None
    stored = {} if _other_conversation(res, sa, prev) else engineargs.record(prev)
    if sa.engine_arg:
        if res.mode != "fresh":
            raise usage(f"cct: --engine-arg is for a new agent; for '{name}' use `cct engine-args`")
        granted = stored = engineargs.grant(
            cfg,
            sa.engine_arg,
            name=name,
            engine=eng.name,
            fleet=fleet,
            cwd=cwd,
            account=account,
        )
    argv += engineargs.launch(
        cfg, stored, name=name, engine=eng.name, fleet=fleet, cwd=cwd, account=account
    )

    prepared = _PreparedSession(
        prev=prev,
        cwd=cwd,
        eng=eng,
        model=model,
        effort=effort,
        fleet=fleet,
        account=account,
        mcp=mcp,
        pty=pty,
        session_uuid=session_uuid,
        resume_status=resume_status,
        argv=argv,
        env_prefix=env_prefix,
        acct_label=acct_label,
        auth_env=auth_env,
        engine_args=granted,
    )
    return functools.partial(
        _launch_prepared,
        cfg,
        world,
        res,
        sa,
        prepared,
        force_title=force_title,
        before_pane=before_pane,
        committed=committed,
    )


def _unparented(cfg: Config, name: str, m: dict[str, Any], *, new: bool) -> dict[str, Any]:
    """Record `m` of a launch; a human's `--new` (`new`) is nobody's child any more."""
    return mapping.set_fields(cfg, name, spawned_by="") if new and m.get("spawned_by") else m


def _launch_prepared(
    cfg: Config,
    world: World,
    res: Resolution,
    sa: SpawnArgs,
    prepared: _PreparedSession,
    *,
    force_title: bool,
    before_pane: Callable[[], None] | None,
    committed: dict[str, Any] | None,
) -> dict[str, Any]:
    """Commit and start the exact launch already checked while the old host was alive."""
    name = res.name
    (
        prev,
        cwd,
        eng,
        model,
        effort,
        fleet,
        account,
        mcp,
        pty,
        session_uuid,
        resume_status,
        argv,
        env_prefix,
        acct_label,
        auth_env,
        engine_args,
    ) = prepared
    cfg.ensure_dirs()
    renewed = res.mode == "fresh" and not (session_uuid and session_uuid == prev.get("uuid"))
    spawner = _spawner_uuid(cfg, world) if renewed else ""
    # SPN-14's DIRECTORY IS CREATED BEFORE THE MAPPING AND THE LAUNCH: at the bare root
    # `os.makedirs` raises EACCES, and a refusal has to land while there is nothing to undo.
    register = res.mode == "fresh" and bool(sa.fleet or sa.project)
    if register:
        # The SAME two inputs `registry.upsert` resolves the location from below (`repo`, and
        # `fleet or repo`): passing a bare `fleet` here made the directory and the registry
        # resolve from different hints for a `--project` with no `--fleet` (reviewer C2).
        repo = sa.project or sa.fleet
        if not sa.cwd:
            _ensure_repo_dir(cfg, repo, fleet or repo)
        else:
            register = _try_repo_dir(cfg, repo, fleet or repo)
    journal_op = "adopt" if sa.adopted else "spawn"
    m = (
        committed
        if committed is not None
        else mapping.upsert(
            cfg,
            name,
            cwd=cwd,
            uuid=session_uuid,
            engine=eng.name,
            resume_status=resume_status,
            model=model,
            effort=effort,
            project=sa.project or res.explicit_project,
            fleet=fleet,
            # ACC-14: authoritative clobber (not F6-keep) — a switch back to the
            # DEFAULT account resolves acct_label="" and MUST clear the stale label.
            account=_recorded_account(cfg, fleet, account, acct_label),
            tags=sa.tags or None,
            started_at=int(time.time()),
            mcp=mcp,
            pty=pty,
            # a conversation coming back to the host it moved from: in DB mode its old tombstone
            # still reserves (host, name), so the claim guard needs the same lift as `--new`
            allow_archived=sa.force_new or mapping.comes_back(cfg, name, sa.id_uuid),
            engine_cmd=launch_command(cfg, eng),
            spawned_by=spawner,
            # a new conversation under a fork's old name was forked from nothing
            is_branch=False if renewed and prev.get("is_branch") else None,
            journal_op=journal_op,
        )
    )
    old = str(prev.get("uuid") or "")
    replaced = eng.name == "opencode" and res.mode == "resume" and old != session_uuid
    if replaced and opencodeid.valid(old):  # by the store lookup: kept aside, never lost
        m = opencodeid.record(cfg, name, m, old, session_uuid)
    m = _unparented(cfg, name, m, new=renewed and not spawner)
    if res.mode == "fresh" and m.get("role"):
        from . import roles

        m = roles.forget(cfg, world, name, m)  # before the pane: its MCP server never sees it
    m = engineargs.recorded(
        cfg, name, m, new=_other_conversation(res, sa, prev), granted=engine_args
    )
    if before_pane is not None:
        before_pane()
    if cfg.test_hook("CCT_TEST_SPAWN_KILL_AFTER") == "mapping":  # X-04 hook (SND-20 pattern)
        os.kill(os.getpid(), signal.SIGKILL)

    # CFG-07: loud notice on EVERY launch (incl. resume) when the engine binary
    # is overridden — living config, re-read here, never recorded in the mapping.
    ov = eng.override(cfg)
    if ov:
        print(f"cct: engine cmd overridden: {eng.name} → {ov}", file=sys.stderr)

    print(
        f"cct: creating '{name}' (engine={eng.name}"
        + (f", model={model}" if model else "")
        + (f", fleet={fleet}" if fleet else "")
        + (f", account={account}" if acct_label else "")
        + (", pty" if pty else "")
        + f") in {cwd}"
        + (f" (resume {session_uuid})" if resume_status == "resumed" else ""),
        file=sys.stderr,
    )
    pty_ident = mapping.session_ident(m, name) if pty else ""
    wait_ident = mapping.session_ident(m, name) if prev.get("pty") else pty_ident
    kept = ptyholder.orphan_record(cfg, wait_ident) if wait_ident else None
    if kept and pty:
        wait_ident = ""  # a kept engine is given a pane by `_launch_pane`, not waited out
    elif kept:
        # this launch will NOT reattach (--no-pty, or a contained agent): the kept engine still
        # holds the conversation, so it is stopped first, never left as a second writer
        _stop_orphan(cfg, name, wait_ident, kept)
    if wait_ident and res.mode == "resume" and not _wait_pty_engine_gone(cfg, wait_ident):
        # the previous launch's engine may still be going down (an abnormal end: the holder
        # unlinks its socket first and its record LAST, after the engine is dead); a resume of
        # the SAME transcript must not race it. restart already waited in _kill_and_wait; this
        # is `cct <name>` right after a kill the holder is still carrying out.
        print(
            f"cct: WARN — the previous pty-host engine of '{name}' is still exiting; "
            f"resuming anyway",
            file=sys.stderr,
        )
    launch = _new_brief_launch(cfg, m, name)

    _launch_pane(
        cfg,
        world,
        name,
        cwd,
        argv,
        eng,
        env_prefix,
        auth_env,
        fleet,
        acct_label,
        pty_ident,
        no_accept_inbound=sa.no_accept_inbound,
        model=model,
    )

    # Deferred cosmetics: /rename (+ optional --brief) once the TUI is ready.
    # Resumed claude sessions restore their title from the transcript — skip.
    sa.brief = _signed_brief(cfg, world, sa.brief, resumed=resume_status == "resumed")
    _write_brief(cfg, sa, m, name, launch)
    codexstart.clear_verdict(cfg, name)
    # a kept engine given a new pane is an ALREADY RUNNING agent: no start dialog is ever touched
    _spawn_titler(
        cfg,
        name,
        force_title,
        resume_status,
        eng,
        sa,
        new_engine=not (kept and pty),
        launch=launch,
    )
    # after the brief is parked and its titler runs: a registry error must not lose the brief
    if register:
        _preregister(cfg, res, sa, eng, model, cwd, fleet, session_uuid)
    # PLG-01: the one spawn-completion choke point every launch funnels through
    # (fresh, resume, restart, relaunch). Best-effort, no-op without subscribers.
    hooks.emit(
        "spawn",
        name=name,
        engine=eng.name,
        model=model,
        fleet=fleet,
        cwd=cwd,
        mode=res.mode,
        uuid=session_uuid,
        pty=pty,
    )
    return m


def _preregister(
    cfg: Config,
    res: Resolution,
    sa: SpawnArgs,
    eng: Engine,
    model: str,
    cwd: str,
    fleet: str,
    session_uuid: str,
) -> None:
    """SPN-14 pre-registration: a fresh spawn with --fleet/--project lands in the registry."""
    name = res.name
    if res.mode == "fresh" and (sa.fleet or sa.project):
        repo = sa.project or sa.fleet
        registry.upsert(
            cfg,
            repo,
            name,
            fleet=fleet or repo,
            engine=eng.name,
            model=model,
            cwd=cwd,
            project=repo,
            session_id=session_uuid,
            fresh=True,
        )
        print(f"cct: pre-registered '{name}' into fleet '{fleet or repo}'", file=sys.stderr)


def _signed_brief(cfg: Config, world: World, brief: str, *, resumed: bool) -> str:
    """A brief for a RESUMED conversation, stamped with the session that wrote it.

    A new agent's first brief is its kickoff. In a conversation that already exists an unstamped
    line reads as the person's, so one written from inside a session says so; a slash command
    stays a command.
    """
    from . import provenance
    from .messaging import _stamped

    real = provenance.tree_name(cfg, world) if brief and resumed else ""
    if not real or re.fullmatch(r"/[a-z][\w:-]*( .*)?", brief):
        return brief
    return _stamped(brief, real, attribute=True)


def _write_brief(
    cfg: Config, sa: SpawnArgs, m: dict[str, Any], name: str, launch: str = ""
) -> None:
    """Park the --brief for the titler to type once the TUI is ready."""
    if sa.brief:
        write_brief_file(cfg, m, name, sa.brief, launch)


def write_brief_file(
    cfg: Config, m: dict[str, Any] | None, name: str, text: str, launch: str
) -> None:
    """Write the pending brief, and beside it the launch whose titler may deliver it."""
    # keyed by IDENTITY, not by name: the mapping is already written above, so the
    # stable id exists by now and a later rename cannot strand this file.
    bp = brief_path_for(cfg, brief_write_ident(cfg, m, name))
    privdirs.makedirs(os.path.dirname(bp))
    if launch:
        with open(bp + _LAUNCH_SUFFIX, "w", encoding="utf-8") as fh:
            fh.write(launch)
    with open(bp, "w", encoding="utf-8") as fh:
        fh.write(text)


_LAUNCH_SUFFIX = ".launch"


def _claims_brief(bp: str, launch: str) -> bool:
    """May the titler of `launch` touch this brief?

    A titler with no launch (a deferred rename, an older binary) matches any brief, and a brief
    with no launch matches any titler.
    """
    if not launch:
        return True
    try:
        with open(bp + _LAUNCH_SUFFIX, encoding="utf-8") as fh:
            return fh.read() == launch
    except FileNotFoundError:
        return True


def _forget_launch(bp: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(bp + _LAUNCH_SUFFIX)


def _launch_record(cfg: Config, m: dict[str, Any] | None, name: str) -> str:
    return os.path.join(cfg.cct_dir, "launches", mapping.session_ident(m, name))


def _new_brief_launch(cfg: Config, m: dict[str, Any] | None, name: str) -> str:
    """A new launch id for `name`, recorded; a brief still pending from before is parked.

    A pending brief belongs to ONE launch: what an earlier one never delivered is parked before
    this launch has a pane, so it can never be typed into this conversation.
    """
    launch = os.urandom(16).hex()  # (no uuid import: HERDR-SPEED)
    park_stale_briefs(cfg, m, name)
    record_launch(cfg, m, name, launch)
    return launch


def record_launch(cfg: Config, m: dict[str, Any] | None, name: str, launch: str) -> None:
    """Note which launch this identity is on: a titler of an earlier one must not resend."""
    path = _launch_record(cfg, m, name)
    with contextlib.suppress(OSError):  # bookkeeping never fails a launch
        privdirs.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(launch)


def _brief_target_kept(
    cfg: Config, world: World, name: str, m: dict[str, Any] | None, launch: str
) -> bool:
    """Is `name` still the conversation the brief was written for?

    Its cct_uuid survives `--new`, so the launch and the conversation uuid decide. A uuid that
    was not yet known at entry (codex, opencode) proves nothing either way.
    """
    if m is None:
        return True
    cur = world.mapping(name)
    if not cur or mapping.session_ident(cur, name) != mapping.session_ident(m, name):
        return False
    if m.get("uuid") and cur.get("uuid") != m.get("uuid"):
        return False
    if launch:
        with (
            contextlib.suppress(OSError),
            open(_launch_record(cfg, m, name), encoding="utf-8") as fh,
        ):
            return fh.read() == launch
    return True


def park_stale_briefs(cfg: Config, m: dict[str, Any] | None, name: str) -> None:
    """A new launch of `name` starts: a brief still pending is an earlier launch's. Park it."""
    why = "it was written for an earlier launch and never delivered"
    try:
        while pending_brief(cfg, m, name):
            _brief_not_delivered(cfg, name, m or {}, why)
    except OSError as e:  # it stays, and no titler of a newer launch will type it
        print(f"cct: WARN could not park the old brief of '{name}': {e}", file=sys.stderr)


def _parked_path(cfg: Config, name: str) -> str:
    """RESERVE a fresh briefs/undelivered-<name>-<ts>.txt: no parked brief replaces another.

    The name is created empty (O_EXCL), so two processes parking in one second get two names.
    """
    stem = os.path.join(cfg.cct_dir, "briefs", f"undelivered-{name}-{int(time.time())}")
    privdirs.makedirs(os.path.dirname(stem))
    path, n = stem + ".txt", 1
    while True:
        with contextlib.suppress(FileExistsError):
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return path
        n += 1
        path = f"{stem}-{n}.txt"


def _spawn_titler(
    cfg: Config,
    name: str,
    force_title: bool,
    resume_status: str,
    eng: Engine,
    sa: SpawnArgs,
    *,
    new_engine: bool = False,
    launch: str = "",
) -> None:
    """Deferred cosmetics: /rename (+ optional --brief) once the TUI is ready.

    Resumed claude sessions restore their title from the transcript, so those skip it.
    A new codex engine always gets one: its update dialog blocks the start (codexstart).
    """
    _TITLERS.pop(name, None)
    startup = new_engine and eng.name == "codex"
    needed = (
        ((resume_status != "resumed" or force_title) and eng.set_title_line)
        or sa.brief
        # agy needs the detached poller to auto-accept the first-run trust modal
        # (fresh, or a resume landing in an untrusted cwd), even with no title
        # line or brief. Harmless when already trusted: it just polls to ready.
        or eng.trust_prompt
        # INB: parked mail needs the titler to run even when nothing else does. Measured on
        # this tree: the first clause is False on a plain resume (resume_status=="resumed"),
        # and codex/opencode have set_title_line="" with no trust_prompt, so for them the
        # titler NEVER spawns. Without this the on-wake drain would be dead on exactly the
        # revive paths it exists for -- a `cct <name>` wake of a dormant codex agent.
        or inbox.has_mail(cfg, name)
        # #99 OBX: a STRANDED send needs the titler for the same reason parked mail does. A
        # target that was dead when its sender died is caught up only on its revive, and a
        # plain resume spawns no titler otherwise (OBX-25 measured exactly that: row kept,
        # nothing typed, no bus row).
        or _outbox().has_rows(cfg, name)
        # `adopt --self`: the titler's first good resume is what ends the claim
        or (mapping.load(cfg, name) or {}).get("claim")
    )
    if needed or startup:
        # argv-pin CCT_DIR (X-07): the detached titler refuses to run without it
        argv = [
            *helper_argv(),
            "_rename-when-ready",
            "--cct-dir",
            cfg.cct_dir,
            name,
        ]
        if force_title:
            argv.append("--force")
        if startup:
            argv.append("--new-engine" if needed else "--dialog-only")
        if launch:
            argv += ["--launch", launch]
        _TITLERS[name] = _spawn_detached(argv, cfg.child_env())


# the titler this process started per name: `cmd_spawn` waits on it for the codex verdict
_TITLERS: dict[str, subprocess.Popen[bytes]] = {}


def titler_of(name: str) -> subprocess.Popen[bytes] | None:
    return _TITLERS.get(name)


def _spawn_detached(argv: list[str], env: dict[str, str]) -> subprocess.Popen[bytes]:
    """Start a detached helper (own session, no fds) and REAP it when it exits (GRW).

    The four sites that did this by hand (titler, relauncher, kill executor, branch titler)
    never waited on the child, so in a long-lived caller -- the dashboard, `cct monitor`,
    `cct top` -- every helper that finished became a zombie until the caller died. A daemon
    thread waits on the child; it costs nothing in a short-lived CLI (the process ends first
    and init reaps) and keeps a long-lived one zombie-free.
    """
    proc = subprocess.Popen(
        argv,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    threading.Thread(target=proc.wait, daemon=True, name=f"reap-{proc.pid}").start()
    return proc


def _drain_inbox(cfg: Config, world: World, name: str, m: dict[str, Any]) -> None:
    """INB: inject any parked on-wake backlog, before anything else this session is told.

    Called from `rename_when_ready` once `_pane_takes_keys` has proven the pane idle AND not
    a modal, with the agy trust dialog already accepted by the same loop — which is why the
    drain carries no readiness wait of its own. Extracted to keep rename_when_ready under the
    branch ceiling, the same reason _parse_send_flags was extracted from cmd_send.

    Ahead of the brief deliberately: a brief is the agent's kickoff instruction and the owner's
    standing list is meant to arrive before it. Not ahead of /rename, which is cosmetic and
    takes the same throttle lock anyway.
    """
    if not inbox.has_mail(cfg, name):
        return
    # ON THE BUS, NOT ON STDERR (reviewer F5): this runs in the DETACHED titler
    # (stdout=stderr=DEVNULL), so a print never reached anyone and a REFUSED drain (human draft,
    # tmux failure, refused Enter, forward-refused generation) killed the titler before /rename
    # silently. The bus row also closes the parked->delivered story (a row otherwise sat at parked-
    # on-wake forever).
    project = orgs.project_of_cwd(cfg, m.get("cwd") or os.getcwd())
    # IPC: the SAME carrier the send path uses, resolved the same way. The titler's drain and
    # the send path's drain race on a revive-by-send (inbox.py documents the throttle that
    # serialises them); if this one typed while the other wrote to the socket, the backlog
    # would go through the pane the transport exists to avoid -- measured in IPC-09, where
    # "parked first" arrived as a paste and the payload as a socket line.
    engine_name = m.get("engine") or "claude"
    try:
        drained = inbox.drain(
            cfg, world, name, engine_name, deliver=_revive_carrier(cfg, world, name, m)
        )
    except CctError as e:
        log_message(
            cfg,
            "cct",
            name,
            project,
            "normal",
            "inbox-drain",
            f"on-wake drain REFUSED for '{name}': {e}",
            status="drain-refused",
        )
        raise
    if drained:
        log_message(
            cfg,
            "cct",
            name,
            project,
            "normal",
            "inbox-drain",
            f"delivered {drained} parked on-wake message(s) to '{name}'",
            status="drain-delivered",
        )
        print(f"cct: delivered {drained} parked on-wake message(s) to '{name}'", file=sys.stderr)


def _revive_carrier(
    cfg: Config, world: World, name: str, m: dict[str, Any]
) -> Callable[[str], None] | None:
    """The on-wake carrier, resolved the way send() resolves it (#112 PR-3, ruling 4).

    The pen first: a pty-mapped session's backlog goes through its face (wait for it, the pane
    is ready), and a face that does not answer REFUSES the drain rather than type blind -- the
    rows stay parked, the refusal lands on the bus. Else the IPC socket, with the pen's engine as
    an extra root. Else None: the keystroke paste with every guard a first send has. The titler
    and the send path resolve identically so a revive-by-send cannot split a backlog across two
    carriers (IPC-09's measured split).
    """
    from . import ptyhost
    from .messaging import _pty_deliver

    engine_name = m.get("engine") or "claude"
    if ptyhost.wanted(cfg, m, None):
        ident = mapping.session_ident(m, name)
        sock = ptyhost.wait_for_socket(cfg, world, name, ident, 2.0)
        if not sock:
            raise failed(
                f"cct: '{name}' is a pty-host session but its face is not answering — the "
                f"on-wake backlog stays parked, nothing typed"
            )
        # cfg + engine_name arm the residue guard and the typed-text record, exactly as send()
        # does (#1188): without them the backlog fused onto text already in the box.
        return functools.partial(_pty_deliver, world, name, sock, cfg=cfg, engine_name=engine_name)
    if ipc.wanted(cfg, engines.get(cfg, engine_name), None):
        isock = ipc.wait_for_socket(cfg, world, name, 2.0, ptyhost.extra_roots(cfg, m, name))
        if isock:
            return functools.partial(ipc.deliver, isock)
    return None


def _replay_outbox(cfg: Config, world: World, name: str, m: dict[str, Any]) -> None:
    """#99 OBX: replay sends whose SENDER died mid-flight, now that this pane takes keys.

    The revive path is the journal's second "next idle" (the send path and the monitor sweep
    are the others): a target that was DEAD when a sender was killed can only be caught up
    here. Same readiness contract as _drain_inbox above -- the caller has just proven the pane
    idle and not a modal -- and the replay re-classifies under the lock itself. Verdicts land
    on the bus (kind=replay): this runs in the DETACHED titler, whose stderr is /dev/null.
    """
    outbox = _outbox()
    if not outbox.has_rows(cfg, name):
        return
    engine_name = m.get("engine") or "claude"
    try:
        outbox.replay(cfg, world, name, engine_name, deliver=_revive_carrier(cfg, world, name, m))
    except CctError as e:
        # NEVER lets a stranded row wedge every revive: the rows stay on disk for the send
        # path and the monitor, and the refusal is on the bus where the titler's stderr is not.
        log_message(
            cfg,
            "cct",
            name,
            orgs.project_of_cwd(cfg, m.get("cwd") or os.getcwd()),
            "normal",
            "replay",
            f"stranded-send replay REFUSED for '{name}' on the revive path: {e}",
            status="replay-refused",
        )


def _brief_not_delivered(
    cfg: Config, name: str, m: dict[str, Any], why: str = "", launch: str = ""
) -> None:
    """The titler gave up before delivery: say so LOUDLY and park the brief.

    A detached spawn has no one watching, and a pending file left pending would be typed by
    whichever later attach reaches a ready pane. So the file moves to
    briefs/undelivered-<name>-<ts>.txt (still on disk to `cct send --file`), and the bus carries
    the command to run.
    """
    bp = pending_brief(cfg, m, name)
    if not bp or not _claims_brief(bp, launch):
        return
    dest = _parked_path(cfg, name)
    try:
        os.replace(bp, dest)
    except OSError as e:
        os.unlink(dest)  # our own empty reservation: it holds nothing
        if not isinstance(e, FileNotFoundError):
            raise
        return  # another titler took it between the look and the move
    _forget_launch(bp)
    msg = (
        f"brief NOT delivered to '{name}': "
        + (why or f"the pane never took keys within {cfg.ready_timeout:g}s")
        + f". Deliver by hand: cct send --file {dest} {name}"
    )
    print(f"cct: {msg}", file=sys.stderr)
    log_message(
        cfg,
        "cct",
        name,
        orgs.project_of_cwd(cfg, m.get("cwd") or os.getcwd()),
        "high",
        "brief-undelivered",
        msg,
        status="brief-undelivered",
    )


class _StartDialog:
    """The codex update dialog, handled once while the titler waits for a NEW engine."""

    def __init__(
        self,
        cfg: Config,
        world: World,
        name: str,
        m: dict[str, Any],
        entry_id: str,
        *,
        live: bool,
        launch: str = "",
    ) -> None:
        self.cfg, self.world, self.name, self.m = cfg, world, name, m
        self.entry_id, self.live, self.launch = entry_id, live, launch
        self.blocker = ""

    def _ours(self) -> bool:
        """Still the agent this titler was started for, with no human at its pane."""
        return mapping.session_ident(
            self.world.mapping(self.name)
        ) == self.entry_id and not self.world.tmux.has_human_client(self.name)

    def failed(self) -> bool:
        """Try the dialog; True when it beat cct, which was then reported loudly."""
        if not self.live:
            return False
        why = codexstart.skip_update_dialog(self.world, self.name, self._ours)
        if why:
            _brief_not_delivered(self.cfg, self.name, self.m, why, self.launch)
            msg = f"'{self.name}' did not start: {why}"
            codexstart.report(self.cfg, self.name, msg)
            return True
        self.live = why is None
        if why is None and codexstart.parse_update_dialog(self.world.tmux.capture_pane(self.name)):
            self.blocker = f"the {codexstart.DIALOG} is up and a human is attached"
        return False


def _judge_first_turn(cfg: Config, world: World, eng: Engine, name: str, m: dict[str, Any]) -> None:
    """Codex only: a model the account cannot use errors on the first turn, not at launch."""
    if eng.name == "codex" and (err := codexstart.watch_first_turn(cfg, world, name)):
        codexstart.report_model_error(cfg, name, err, m.get("model") or "")


def rename_when_ready(
    cfg: Config,
    world: World,
    name: str,
    *,
    force: bool = False,
    new_engine: bool = False,
    dialog_only: bool = False,
    launch: str = "",
) -> int:
    """Hidden subcommand body: poll for the ready marker, then send /rename + any brief.

    Gives up gracefully (SPN-09): session gone or timeout -> exit 0; the uuid is already
    safe in the mapping. EVERY exit before the brief's delivery parks it and says so.
    """
    m = world.mapping(name) or {}
    # NAM-RACE: bind the pending brief to the identity we START for; the NAME can change
    # hands before delivery. Resolved through mapping.session_ident at entry and re-check.
    entry_id = mapping.session_ident(m)

    def give_up(why: str) -> None:
        # a name renamed or removed meanwhile is not "gone": its brief has another titler
        if mapping.session_ident(world.mapping(name)) == entry_id:
            _brief_not_delivered(cfg, name, m, why, launch)

    try:
        return _titler(
            cfg,
            world,
            name,
            m,
            entry_id,
            give_up,
            force=force,
            new_engine=new_engine,
            dialog_only=dialog_only,
            launch=launch,
        )
    except Exception as e:
        if not dialog_only:  # that titler was started with no brief to lose
            give_up(f"the titler stopped before delivering it ({type(e).__name__}: {e})")
        raise


def _titler(
    cfg: Config,
    world: World,
    name: str,
    m: dict[str, Any],
    entry_id: str,
    give_up: Callable[[str], None],
    *,
    force: bool,
    new_engine: bool,
    dialog_only: bool,
    launch: str,
) -> int:
    """`rename_when_ready`'s work, so that one handler there sees every way it can fail."""
    from .rename import _pane_takes_keys  # local: rename imports from lifecycle (cycle)

    eng = engines.get(cfg, m.get("engine") or "claude")
    deadline = time.monotonic() + cfg.ready_timeout
    ready = False
    dialog = _StartDialog(
        cfg, world, name, m, entry_id, live=new_engine or dialog_only, launch=launch
    )
    while time.monotonic() < deadline:
        if not world.tmux.has_session(name):
            if not dialog_only and pending_brief(cfg, m, name):
                time.sleep(0.5)  # a rename moves the pane just before it moves the mapping
                give_up("the pane was gone before it took keys")
            return 0
        if eng.trust_prompt and eng.trust_prompt in world.tmux.capture_pane(name):
            # agy trust modal: accept the default-highlighted 'Yes' before classifying ready;
            # other engines have trust_prompt="" so this is a no-op for them
            world.tmux.send_enter(name)
            time.sleep(0.3)
            continue
        if dialog.failed():
            return 0
        if _pane_takes_keys(world, eng, name):
            # NOT "the marker is on screen" (TIL-01): claude's ready_marker is the prompt glyph,
            # which a dialog paints on its selected row too (measured on the dummy's DIALOG mode),
            # so the marker alone said "safe to send keys" while the pane was a modal and the
            # titler's /rename + ENTER confirmed a selected row. `cct rename` has had this gate
            # since RNI-01 (_pane_takes_keys). Keep POLLING: a busy pane becomes idle, and the
            # deadline below is the giving-up condition.
            ready = True
            break
        time.sleep(0.3)
    if not ready:
        give_up(dialog.blocker)
        return 0
    if (m.get("engine") or "claude") == "codex":
        _capture_codex_id(cfg, world, name)
    if m.get("claim") and m.get("resume_status") == "resumed":
        mapping.set_fields(cfg, name, claim=None)  # the first good resume: the claim is proven
    if dialog_only:
        return 0
    from .throttle import throttle

    _drain_inbox(cfg, world, name, m)
    _replay_outbox(cfg, world, name, m)
    if eng.set_title_line and (force or (m.get("resume_status") or "none") != "resumed"):
        # under the GLOBAL injection lock: a concurrent send must never splice
        # into our half-typed /rename (and vice versa). LOCK ONLY (#99 PR-2): a slash
        # command is not a message, so it neither pays the pane's min-gap nor stamps it --
        # measured, this one gap put 6 s between every spawn-with-brief and its brief.
        # lock-only: the titler's /rename is a command, not a message: no gap, no stamp
        with throttle(cfg, gap=False):
            title_line = eng.set_title_line.format(name=name)
            world.tmux.send_literal(name, title_line)
            await_typed(world.tmux, name, title_line)  # was a fixed 0.3 s UNDER the lock
            world.tmux.send_enter(name)
        time.sleep(0.5)
        _await_tui_alive(cfg, name, (m.get("uuid") or "").strip(), pending_brief(cfg, m, name))
    return _type_pending_brief(cfg, world, eng, name, m, entry_id, launch)


def _type_pending_brief(
    cfg: Config,
    world: World,
    eng: Engine,
    name: str,
    m: dict[str, Any],
    entry_id: str,
    launch: str = "",
) -> int:
    """Read, consume and deliver the pending --brief, if this is still the identity it is for."""
    bp = pending_brief(cfg, m, name)
    if bp and _claims_brief(bp, launch):
        # NAM-RACE (TOCTOU): re-verify identity before the destructive read+unlink. The key
        # settles whose FILE this is, not whose PANE `name` is now, and both destructive acts
        # (typing into the pane, unlinking a legacy name-keyed brief) are name-addressed.
        if mapping.session_ident(world.mapping(name)) != entry_id:
            return 0  # not ours anymore — leave the brief (and the operator's cue) intact
        with open(bp, encoding="utf-8") as fh:
            brief = fh.read()
        os.unlink(bp)  # exactly once OBSERVABLE (FLT-08) — the retry inside
        # _deliver_brief re-types only after VERIFYING no turn started (SND-16)
        _forget_launch(bp)
        if brief.strip():
            try:
                uid = (m.get("uuid") or "").strip()
                rc = _deliver_brief(cfg, world, name, uid, brief, m, launch=launch)
            except Exception as e:  # the file is gone: without this the text is too
                _brief_undelivered(
                    cfg,
                    name,
                    brief,
                    f"the titler failed while delivering the --brief ({type(e).__name__}: {e}); "
                    f"it may already be in the pane, so `cct peek {name}` first",
                )
                raise
            _judge_first_turn(cfg, world, eng, name, m)
            return rc
    return 0


def _await_tui_alive(cfg: Config, name: str, uuid: str, brief_path_: str | None) -> None:
    """ROOT CAUSE of the lost --brief: the prompt PAINTS before the TUI's input loop runs.

    Measured 2026-12-16 (cct-brief-land-cl): `_pane_takes_keys` said idle, the /rename and the
    brief were typed, and the TUI first PROCESSED its input ~18 s later (the /rename's transcript
    record is stamped when the loop woke, the same second both verify windows expired). Keys
    typed into that window are lost or garbled. The /rename's customTitle record is the proof the
    loop is running, so wait for it (bounded by ready_timeout; a miss falls through to the
    verified delivery, which now resends through the send path). Only when a brief waits.
    """
    if not brief_path_ or not uuid:
        return
    from .rename import _title_landed

    _title_landed(cfg, uuid, name, time.monotonic() + cfg.ready_timeout)


# The rollout file can open a moment AFTER the ready marker, so one read would miss it. Short on
# purpose: this is an optimisation and the lazy backstop catches whatever it misses.
_CODEX_ID_WINDOW = 3.0


def _capture_codex_id(cfg: Config, world: World, name: str) -> None:
    """Bounded attempt to read the codex session id once the pane is ready (CODEX-ID a).

    Never blocks the spawn and never raises: capped at _CODEX_ID_WINDOW, and a miss is not
    a failure because `fleet.resume_risks` retries on every later path that holds a pid.
    """
    from . import codexid

    try:
        _by_tty, by_pid, _err = _pane_table(world)
    except (AttributeError, OSError):
        # "we could not look": capture is an optimisation that must never fail a spawn.
        # AttributeError is real (tmux doubles without run()); the lazy backstop retries later.
        return
    pane = next((p for p, sess in by_pid.items() if sess == name), 0)
    if not pane:
        return
    from . import ptyhost

    roots = ptyhost.extra_roots(cfg, mapping.load(cfg, name), name)  # a pen (#112 PR-3)
    deadline = time.monotonic() + _CODEX_ID_WINDOW
    while True:
        if codexid.capture(cfg, name, pane, extra_roots=roots)[0]:
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.3)


def _brief_snippet(brief: str) -> str:
    """A short, whitespace-normalised prefix of the brief's first line, for a screen check."""
    first = next((ln for ln in brief.splitlines() if ln.strip()), "")
    return " ".join(first.split())[:24]


def _brief_landed(
    world: World,
    name: str,
    jf: str | None,
    brief: str,
    m: dict[str, Any] | None,
    since: float,
    *,
    awaits_transcript: bool = False,
) -> bool:
    """Was THIS brief's own text submitted? Never "something happened" (tool results, mail).

    With a transcript: the text in a user turn newer than `since`, or queued behind the running
    turn. `awaits_transcript` (a claude uuid): the file only appears with the first turn, so no
    file means not yet. Otherwise the pane is the only witness: the brief's first words on
    screen and NOT still sitting in the input box (a swallowed Enter).
    """
    from . import transcripts

    engine = str((m or {}).get("engine") or "claude")
    if jf:
        texts = [brief]
        if brief.startswith("/"):  # a slash command is recorded as its tag, not as typed
            texts.append(f"<command-name>{brief.split(maxsplit=1)[0]}</command-name>")
        if any(transcripts.payload_ran(jf, t, since) for t in texts):
            return True
        events = transcripts.queue_events(jf, brief, since)
        if events and (events[-1][1] not in ("remove", "popAll") or events[-1][2] == _ABSORBED):
            return True
    if engine == "codex" and engines.codex_holds(world.tmux.capture_pane(name), brief):
        return True  # codex writes no queue record: its pending block is the proof
    if jf or awaits_transcript:
        return False
    pane = world.tmux.capture_pane(name)
    snip = _brief_snippet(brief)
    shown = bool(snip) and snip in " ".join(pane.split())
    return shown and (m is None or not _brief_unsent(engine, pane, brief))


# claude's queue `remove` reason for "the running turn took it": a delivery, not a discard
_ABSORBED = "absorbed_mid_turn"


def _brief_unsent(engine: str, pane: str, brief: str) -> bool:
    """Is the brief still on the input line: typed, never submitted?"""
    line = engines.input_line_text(engine, pane) or ""
    got, want = "".join(line.split()), "".join(brief.split())
    if not got:
        return False
    return (
        line.strip().lower().startswith("[pasted ")  # a collapsed paste, still in the box
        or got == want
        or got.endswith(want[-32:])
        or (len(got) >= 12 and want.startswith(got))  # a long one: the prompt row holds its head
    )


def _brief_undelivered(cfg: Config, name: str, brief: str, why: str = "") -> None:
    """The loud failure: park the text in a file, print + log the exact `cct send --file` fix.

    The brief file was unlinked on read (FLT-08, deliberate), so without this a brief that two
    typing attempts could not land is gone. stderr alone is /dev/null for the detached titler,
    hence the bus row too.
    """
    try:
        fb = _parked_path(cfg, name)
        with open(fb, "w", encoding="utf-8") as fh:
            fh.write(brief)
    except OSError:
        fb = ""
    fix = (
        f"cct send --file {fb} {name}"
        if fb
        else f"cct send {name} '<the brief text>'  (could not save a file; text is in stderr)"
    )
    why = why or (
        "the --brief did NOT land after one retry (a startup warning/dialog likely ate it)"
    )
    msg = f"WARNING '{name}': {why}. Re-send it with:\n  {fix}"
    print(f"cct: {msg}", file=sys.stderr)
    if not fb:
        print(brief, file=sys.stderr)
    log_message(cfg, "cct", name, "", "high", "brief-undelivered", msg, status="brief-undelivered")


def _brief_unconfirmed(cfg: Config, name: str, lost: CctError | None = None) -> None:
    """The carrier has (or may have) the brief and no turn is visible: never invite a resend."""
    if lost:
        msg = (
            f"'{name}': the --brief may have landed: the carrier's reply was lost ({lost}). "
            f"Peek before re-sending: cct peek {name}"
        )
    else:
        msg = (
            f"'{name}': the --brief was delivered, not yet confirmed (no turn seen within "
            f"{cfg.send_verify_timeout:g}s). Do NOT re-send it; check with: cct peek {name}"
        )
    print(f"cct: {msg}", file=sys.stderr)
    log_message(
        cfg, "cct", name, "", "normal", "brief-unconfirmed", msg, status="brief-unconfirmed"
    )


def _brief_refused(cfg: Config, name: str, brief: str, why: CctError) -> None:
    """The carrier would not take the brief: say why, park it, print the `cct send --file` fix."""
    print(f"cct: WARNING '{name}': the brief could not be delivered: {why}", file=sys.stderr)
    _brief_undelivered(cfg, name, brief)


class _BriefRefused(Exception):  # noqa: N818 control flow: the carrier refused, already reported
    """The carrier refused the brief; it was reported and parked."""


def _brief_send(
    cfg: Config, world: World, name: str, brief: str, m: dict[str, Any] | None
) -> tuple[Callable[[str], None] | None, CctError | None]:
    """The first delivery: (carrier used, None = keystrokes; its lost reply, if any).

    A reply lost AFTER the request was sent (`maybe_typed`) is no refusal: the text may be in.
    Raises _BriefRefused.
    """
    from .throttle import throttle

    carrier: Callable[[str], None] | None = None
    try:
        carrier = _revive_carrier(cfg, world, name, m) if m is not None else None
        if carrier is not None:
            carrier(brief)
            return carrier, None
    except CctError as e:
        if getattr(e, "maybe_typed", False):
            return carrier, e
        _brief_refused(cfg, name, brief, e)
        raise _BriefRefused from None
    from .messaging import _note_typed

    _note_typed(
        cfg, name, brief
    )  # a remnant in the box is then PROVEN ours (no duplicate, no draft)
    with throttle(cfg, target=name):  # the brief IS a message: it stamps its pane
        typed = world.tmux.send_literal(name, brief)
        await_typed(world.tmux, name, brief)  # was a fixed 0.3 s under the lock
        world.tmux.send_enter(name)
    if not typed:
        # SND-TERM: the brief file is already unlinked (FLT-08, deliberate), so a refused
        # keystroke has destroyed the operator's text; it must not also be silent.
        print(
            f"cct: WARNING '{name}': tmux REFUSED the brief keystrokes — not delivered yet, "
            f"retrying through the send path. The text, in case that fails too:\n"
            f"{brief}",
            file=sys.stderr,
        )
    return None, None


def _brief_resend(
    cfg: Config,
    world: World,
    name: str,
    brief: str,
    landed: Callable[[], bool],
    same: Callable[[], bool] = lambda: True,
) -> bool:
    """Deliver an unverified brief THROUGH THE NORMAL SEND PATH, retrying until the TUI is ready.

    The first typing can be lost while the TUI is still starting (the prompt paints before the
    input loop runs). A blind C-u + re-type raced that same startup. `messaging.send` is the path
    every other message takes: outbox row (a retry supersedes a stranded one, so ONE copy), settle
    wait (idle, no dialog/form), residue guard (our own remnant, recorded by `_note_typed`, is
    cleared; anything else is refused, never clobbered) and turn verification. Returns True when
    the brief is delivered or journaled for the outbox replayer; False when it could not be.
    `landed()` is re-checked before every attempt: a slow TUI may have taken the first typing
    after all, and a second copy would be a duplicate.
    """
    from . import messaging

    deadline = time.monotonic() + cfg.ready_timeout
    while True:
        if landed():
            return True
        if not same():  # re-asked before EVERY attempt
            return False
        try:
            rc = messaging.send(cfg, world, name, brief, attribute=False)
        except CctError as e:
            if getattr(e, "queueable", False):
                return True  # journaled in the outbox: replayed at the pane's next idle
            if not world.tmux.has_session(name) or time.monotonic() >= deadline:
                return False
        else:
            if rc in (0, 5):  # 5 = reached the pane, turn unconfirmed: never resend
                return True
            if time.monotonic() >= deadline:
                return False
        time.sleep(1.0)


def _brief_fallback(
    cfg: Config,
    world: World,
    name: str,
    brief: str,
    carrier: Callable[[str], None] | None,
    m: dict[str, Any] | None,
    landed: Callable[[], bool],
    *,
    same: Callable[[], bool] = lambda: True,
    lost: CctError | None = None,
) -> int:
    """The first delivery is unverified: resend through the send path, else be loud and clean up."""
    from .messaging import _clear_own_residue

    if carrier is None:  # the carrier is byte-exact: a second delivery would only double it
        if landed():
            return 0  # a slow TUI took the first typing after all
        # nothing to resend into a dead pane: that is reported below
        if world.tmux.has_session(name) and _brief_resend(cfg, world, name, brief, landed, same):
            log_message(
                cfg,
                "cct",
                name,
                "",
                "normal",
                "brief-resent",
                f"'{name}': the first --brief typing was not seen to land (TUI still starting); "
                f"it was handed to the send path instead.",
                status="brief-resent",
            )
            return 0
        if not same():  # the pane now under this name is not ours to type into or clear
            _brief_undelivered(
                cfg,
                name,
                brief,
                "the --brief was not seen to land and the name now holds another conversation, "
                "so it was NOT resent",
            )
            return 0
    if not world.tmux.has_session(name):
        _brief_undelivered(
            cfg,
            name,
            brief,
            "the pane died before the --brief was confirmed; the engine may not have read it",
        )
    elif carrier is None:  # never leave the brief in the box: cleared iff byte-equal ours
        with contextlib.suppress(AttributeError, OSError, TypeError):
            _clear_own_residue(
                world.tmux, name, (m or {}).get("engine") or "claude", brief, attributed=True
            )
        _brief_undelivered(cfg, name, brief)
    else:
        _brief_unconfirmed(cfg, name, lost)
        return EXIT_UNCONFIRMED
    return 0


def _deliver_brief(
    cfg: Config,
    world: World,
    name: str,
    uuid: str,
    brief: str,
    m: dict[str, Any] | None = None,
    *,
    launch: str = "",
) -> int:
    """Deliver the pending brief, verify it, resend if typed and lost, then say what happened.

    Through the carrier the session's own supervision gives (the PTY pen, or the IPC socket),
    exactly as the parked inbox and the outbox replay just went (`_revive_carrier`): byte-exact,
    no fixed sleeps. Only a session with neither takes the keystroke path below. A carrier that
    cannot deliver (face not answering, socket gone) is loud, never a blind type.

    #50-B: a post-ready dialog can EAT the delivery. cct-29: the verification used to run only
    when a transcript already existed, which a fresh spawn does not have; it now verifies the
    brief's own text (`_brief_landed`). A typed miss is resent through the normal send path
    (`_brief_resend`: outbox, settle, residue guard, retried until the TUI is ready); only if
    that fails does it print a WARNING with the exact
    `cct send --file` fallback (`_brief_undelivered`) and clear our own remnant from the box.
    """
    from . import messaging
    from . import transcripts as transcripts_mod

    mm = {**(m or {}), "uuid": uuid}
    engine = str(mm.get("engine") or "claude")
    since = time.time() - 1.0  # records older than this typing cannot be this brief

    def where() -> str | None:
        # TRL: the file the engine writes NOW; re-resolved each poll because a fresh session
        # creates it only after its first user turn. codex/opencode have no id before it: the
        # prompt itself names their session, as on a send.
        return (
            transcripts_mod.locate(cfg, mm)
            or messaging._codex_first_prompt_file(cfg, mm, brief)  # noqa: SLF001 -- as send
            or messaging._opencode_first_prompt_file(cfg, mm, brief, since)  # noqa: SLF001
        )

    def landed() -> bool:
        return _brief_landed(
            world,
            name,
            where(),
            brief,
            m,
            since,
            awaits_transcript=bool(uuid) and engine in ("claude", "dummy"),
        )

    try:
        carrier, lost = _brief_send(cfg, world, name, brief, m)
    except _BriefRefused:
        return 0  # the carrier refused: said so loudly, brief parked

    deadline = time.monotonic() + cfg.send_verify_timeout
    while not landed():
        if time.monotonic() >= deadline:
            return _brief_fallback(
                cfg,
                world,
                name,
                brief,
                carrier,
                m,
                landed,
                same=lambda: _brief_target_kept(cfg, world, name, m, launch),
                lost=lost,
            )
        time.sleep(0.3)
    return 0


# ── restart / switch (RSM) ───────────────────────────────────────────────────
# ── self-identification (SND-ATTR-FALLBACK) ─────────────────────────────────
# The verdicts. The old self_session_name returned '' for both "I am not inside tmux" (a
# bare human CLI, CCT_HUMAN correct) and "I could not tell" (an agent whose env/tmux failed,
# CCT_HUMAN a lie); collapsing them let an AGENT stamp as the human and flipped the three
# self-lifecycle guards onto their non-self paths.
SELF_RESOLVED = "resolved"  # we know which session this is
SELF_BARE = "bare"  # POSITIVE evidence of no tmux ancestry anywhere
SELF_UNKNOWN = "unknown"  # undecidable -> never claim to be the human

# SND-ORIGIN: the agent runtime's own marker in the environment, MEASURED on live panes: a claude
# pane's descendants carry CLAUDECODE=1 and CLAUDE_CODE_ENTRYPOINT, codex panes
# CODEX_MANAGED_BY_NPM / CODEX_MANAGED_PACKAGE_ROOT. CLAUDE_CODE_OAUTH_TOKEN is deliberately absent
# (codex panes inherit it). agy/opencode prefixes are UNMEASURED; a missing marker costs a low-
# trust label, never a wrong human one.
# The exact names live in callerenv (one table, also used to name the engine in the sentinel).
_AGENT_ENV_EXACT = callerenv.EXACT_MARKERS
# NAMESPACE CONFIRMED REAL, EXPORT UNPROVEN: `strings` on agy and opencode shows AGY_* and
# OPENCODE_* names, but those are names the binaries READ; a marker must be one the runtime
# EXPORTS, and 0 of 714 readable process environments carried either prefix. Testable once a
# session of either is spawned.
_AGENT_ENV_PREFIX = ("AGY_", "OPENCODE_")


def agent_runtime_env(env: Mapping[str, str]) -> bool:
    """True when the environment carries an agent runtime's own marker (SND-ORIGIN)."""
    if any(env.get(k) for k in _AGENT_ENV_EXACT):
        return True
    return any(k.startswith(_AGENT_ENV_PREFIX) and v for k, v in env.items())


def has_controlling_tty() -> bool:
    """True when this process has a CONTROLLING TERMINAL, i.e. positive evidence of interactivity.

    THIS IS THE LOAD-BEARING HALF for the population that caused the defect. Measured across
    7 launch shapes from inside an agent pane (cct-rev-lastact) it returned False in ALL of
    them, in-pane included, so an agent-launched detached helper is already excluded here and
    the marker check never decides. The markers cover a DIFFERENT population: something
    launched from a human's interactive shell that is really an agent.

    Opening /dev/tty, not isatty(), because every fd can be redirected while the controlling
    terminal remains — and the reverse. Measured on this fleet: cct invoked from inside an agent has
    NO controlling terminal even when the pane resolves, because the agent runs its shell detached;
    a login shell has one. So this separates "a human typed this" from "an agent launched this"
    without consulting the process tree at all.
    """
    try:
        fd = os.open("/dev/tty", os.O_RDONLY)
    except OSError:
        return False
    os.close(fd)
    return True


# tmux has TWO "no server" shapes: "no server running on <path>" (a socket that existed) and
# "error connecting to <path> (No such file or directory)" (never created). The second needs
# BOTH halves: "(Permission denied)" is a server we cannot reach, undecidable, never bare.
_NO_SERVER = "no server running"
_NO_SOCKET = ("error connecting to", "no such file or directory")
_NO_TTY = ("?", "??", "-", "")


_ps_memo: list[tuple[float, dict[int, tuple[int, str]]] | None] = [None]
_ps_scope = [0]  # depth of open `ps_snapshot` scopes
_PS_MEMO_TTL = 5.0  # seconds; a scope never serves a table older than this


@contextlib.contextmanager
def ps_snapshot() -> Iterator[None]:
    """Within the block every `_ps_parents()` shares ONE `ps -e` scan (M19 #2).

    A send identifies its sender up to three times (provenance, ssh hint, worker id) and each
    `ps -e` costs 40+ ms on a 1,000-process box. The table is only reused inside the scope and
    for `_PS_MEMO_TTL` seconds, so a long-lived process never reads a stale tree.
    """
    _ps_scope[0] += 1
    try:
        yield
    finally:
        _ps_scope[0] -= 1
        if not _ps_scope[0]:
            _ps_memo[0] = None


def _ps_parents() -> dict[int, tuple[int, str]]:
    """``pid -> (ppid, tty)`` for every process; one shared scan inside a `ps_snapshot` scope."""
    memo = _ps_memo[0]
    if _ps_scope[0] and memo and time.monotonic() - memo[0] < _PS_MEMO_TTL:
        return dict(memo[1])
    table = _ps_scan()
    if _ps_scope[0] and table:  # a failed scan ({}) is never remembered
        _ps_memo[0] = (time.monotonic(), dict(table))
    return table


def _ps_scan() -> dict[int, tuple[int, str]]:
    """``pid -> (ppid, tty)`` for every process, via POSIX ``ps``, NOT ``/proc``.

    /proc is a Linux-only hole this tree has fallen into twice, so the walk uses
    ``ps -e -o pid=,ppid=,tty=``. Any failure returns {} and the caller reports UNKNOWN,
    never BARE. Measured on macOS 26.2 (reviewer, 4024cd9): 737/737 rows parsed, ttys in
    ``ttys000`` form normalised to /dev/ttysNNN, ``??`` covered by _NO_TTY, 8 of 8 real
    pane ttys matched.
    """
    try:
        r = system_run("ps", "-e", "-o", "pid=,ppid=,tty=")
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode != 0:
        return {}
    out: dict[int, tuple[int, str]] = {}
    for line in r.stdout.splitlines():
        f = line.split(None, 2)
        if len(f) < 2:
            continue
        try:
            out[int(f[0])] = (int(f[1]), f[2].strip() if len(f) > 2 else "")
        except ValueError:  # a header or a malformed row — skip, never abort the walk
            continue
    return out


def _proc_chain(pid: int) -> dict[int, tuple[int, str]] | None:
    """``pid -> (ppid, tty)`` for ``pid`` and each of its ancestors, read from ``/proc``; or None.

    The fast half of `_ancestor_parents`. None means "ask `ps` instead", and it is returned for
    ANY doubt -- not Linux, a pid that vanished mid-walk, a stat line that does not parse, a
    controlling tty this cannot name -- so the caller never sees a half chain.
    """
    if not sys.platform.startswith("linux"):
        return None
    out: dict[int, tuple[int, str]] = {}
    while pid > 1 and pid not in out:
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
                data = fh.read()
            # `pid (comm) state ppid pgrp session tty_nr ...`; comm may hold spaces and ")".
            rest = data[data.rindex(")") + 2 :].split()
            ppid, tty_nr = int(rest[1]), int(rest[4])
        except (OSError, ValueError, IndexError):
            return None
        major, minor = (tty_nr >> 8) & 0xFFF, (tty_nr & 0xFF) | ((tty_nr >> 12) & 0xFFF00)
        if tty_nr == 0:
            tty = "?"
        elif 136 <= major <= 143:
            tty = f"pts/{(major - 136) * 256 + minor}"
        elif major == 4 and minor < 64:
            tty = f"tty{minor}"
        else:
            return None  # a tty this cannot name the way `ps` does: let `ps` decide
        out[pid] = (ppid, tty)
        pid = ppid
    return out


def _ancestor_parents(pid: int) -> dict[int, tuple[int, str]]:
    """``pid -> (ppid, tty)`` covering ``pid`` and every ancestor; the ONE ancestry source.

    `_self_by_ancestry`, the sshd walk and the worker-engine walk all read this, so they can never
    disagree about the tree. A walk needs only our own chain (6-10 pids), so on Linux it is read
    from /proc in well under a millisecond; ANYTHING else (macOS, a race, a parse doubt) takes the
    whole walk from `ps -e` exactly as before (the ~50 ms fork this saves, M25).
    """
    return _proc_chain(pid) or _ps_parents()


def _ps_sids() -> dict[int, str]:
    """``pid -> session id``, loaded LAZILY and only when the tty rung is reached.

    `sess`, not `sid`: POSIX ps defines neither, but `sess` is the spelling macOS documents and
    Linux accepts as an alias, and this walk is deliberately POSIX-ps rather than /proc (a
    Linux-only hole this tree has fallen into twice). Verified on this box: both spellings parse.
    Needs the reviewer's macOS check for `sess` the way _ps_parents got one.

    Lazy because the COMMON path never needs it: resolution happens at the by_pid rung for an
    ordinary pane descendant (measured at hop 3 here, with and without TMUX in the environment), so
    `ls` walking every session pays nothing for a guard that only the fallback rung consults.
    """
    try:
        r = system_run("ps", "-e", "-o", "pid=,sess=")
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode != 0:
        return {}
    out: dict[int, str] = {}
    for line in r.stdout.splitlines():
        f = line.split()
        if len(f) < 2:
            continue
        try:
            out[int(f[0])] = f[1]
        except ValueError:
            continue
    return out


def _pane_rows(stdout: str) -> tuple[dict[str, tuple[str, int]], dict[int, str], str]:
    """Parse `list-panes` output in the `tty|pid|session` format into the two pane maps (err '')."""
    by_tty: dict[str, tuple[str, int]] = {}
    by_pid: dict[int, str] = {}
    for line in stdout.splitlines():
        parts = line.split("|")
        if len(parts) != 3:
            continue
        tty, pid, sess = parts
        try:
            pane_pid = int(pid)
        except ValueError:
            continue
        if tty:
            # the pane's PID rides with its tty: the SND-ORIGIN sid guard needs it, and a tty
            # without the pid it belongs to cannot be checked against anything.
            by_tty[tty] = (sess, pane_pid)
        by_pid[pane_pid] = sess
    return by_tty, by_pid, ""


def _pane_table(world: World) -> tuple[dict[str, tuple[str, int]], dict[int, str], str]:
    """``(tty->session, pane_pid->session, err)`` from the CONFIGURED tmux socket.

    ``err`` is '' on success, else SELF_BARE / SELF_UNKNOWN. Via ``world.tmux``, never a raw
    ambient ``tmux`` call (that reads whatever server $TMUX_TMPDIR points at: a sandbox
    escape in the identity path). 'no server running' is POSITIVE evidence of no panes
    (BARE); every other tmux failure is UNKNOWN, never proof of a human (F5).
    """
    # a "|" separator, not a tab: WITHOUT a UTF-8 locale tmux 3.4 turns control characters
    # in -F formats into underscores (measured: 0x09 -> 0x5f), which makes every row
    # unparseable and the table silently empty. CPython's PEP 538 locale coercion puts
    # LC_CTYPE=C.UTF-8 into os.environ on every real cct path today (measured under
    # env -i and LANG=C), but that masking is one PYTHONCOERCECLOCALE=0 away — the
    # separator closes the latent break instead of relying on it. tty, pid and session
    # name cannot contain "|".
    r = world.tmux.run("list-panes", "-a", "-F", PANE_FORMAT)
    if r.returncode != 0:
        err = (r.stderr or "").lower()
        no_server = _NO_SERVER in err or all(part in err for part in _NO_SOCKET)
        return {}, {}, SELF_BARE if no_server else SELF_UNKNOWN
    return _pane_rows(r.stdout)


TMUX_SERVER_COMM = "tmux: server"  # the process title tmux gives its own server process


def is_tmux_server_comm(comm: str) -> bool:
    """Is ``comm`` the kernel's name for a tmux SERVER process?

    Linux: tmux sets its own server's title, so /proc/<pid>/comm reads ``tmux: server``.
    macOS has no /proc and POSIX ``ps`` shows the executable name, so there the comm is
    ``tmux`` — accepted here so an in-pane caller on a mac is not misread as bare (the
    fail-open direction; a mac reviewer should verify `ps -p <server pid> -o comm=`
    really answers ``tmux``, the same open check `_ps_sids` documents). Both spellings can
    only cause REFUSALS in a forger's hands: a same-uid process that prctl-renames itself
    into one adds a fake server to its own chain (exec resets comm, so the rename cannot
    survive into a real cct run), and a tmux CLIENT is never an ancestor of anything that
    runs commands — commands are children of the SERVER.
    """
    return comm == "tmux" or comm.startswith(TMUX_SERVER_COMM)


def _proc_comm(pid: int) -> str:
    """``<pid>``'s comm (the kernel's name for it), or '' when it cannot be read.

    From /proc first (milliseconds, kernel truth); a vanished or unparsable pid falls back to
    ONE POSIX ``ps`` fork, the same portability rule the parent walk uses. The comm is what
    the human gate identifies a tmux server by (modelswitch._human_gate): tmux sets its
    server's title itself, and a same-uid process cannot reach a NON-descendant's /proc (the
    pane's server is nobody's descendant).
    """
    try:
        with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as fh:
            v = fh.read().strip()
        if v:
            return v
    except OSError:
        pass
    try:
        r = system_run("ps", "-p", str(pid), "-o", "comm=")
        comm = r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    # NB: kept off the one-line `... if r.returncode == 0 else ""` shape on purpose: the
    # vorg-03 mutation arm anchors on exactly that line in env_pane_name and must stay unique
    return comm if r.returncode == 0 else ""


def _first_userns() -> bool:
    """Is this process in the host's first user namespace, the only one where uid 0 is root?

    Asked by syscalls on our own pidfd (Linux 6.11), never by a path: a user namespace may have its
    own mounts, and a mount can put any file over /proc/self/uid_map or ns/user. The first one has a
    fixed inode number that no other gets. An older kernel is asked by uid_map, which can be
    covered.
    """
    import errno
    import fcntl

    try:
        me = os.pidfd_open(os.getpid())
        try:
            ns = fcntl.ioctl(me, 0xFF09, 0)  # PIDFD_GET_USER_NAMESPACE
        finally:
            os.close(me)
        try:
            return os.fstat(ns).st_ino == 0xEFFFFFFD  # PROC_USER_INIT_INO
        finally:
            os.close(ns)
    except AttributeError:
        pass  # no pidfd_open here (macOS)
    except OSError as e:
        if e.errno not in (errno.ENOTTY, errno.EINVAL, errno.ENOSYS):
            return False
    try:
        with open("/proc/self/uid_map", encoding="ascii") as fh:
            return fh.read().split() == ["0", "0", "4294967295"]
    except OSError:
        return True  # no /proc: the ps answer decides


def _proc_uid(pid: int) -> int:
    """``<pid>``'s real uid, or -1 when it cannot be read (and -1 FAILS CLOSED).

    `/proc/<pid>/status` is world-readable — it is what ``ps`` reads — so unlike the exe
    link (EACCES on another user's process) the ROOT sshd's uid is readable by exactly the
    same-uid caller that must check it: the human gate's relayed-hop rule
    (modelswitch._bare_verdict) accepts an sshd ancestor only when its OWN parent is a
    root-owned sshd, and root ownership is the one thing a same-uid forger cannot paint
    onto a binary it named ``sshd`` itself. /proc first, then ONE POSIX ``ps`` fork, the
    same portability rule `_proc_comm` uses; unreadable (no /proc AND a failed ps, a pid
    that vanished mid-walk) returns -1, which the caller treats as NOT proven.
    """
    if not _first_userns():  # in a user namespace the caller's own processes read as uid 0
        return -1
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("Uid:"):
                    parts = line.split()
                    if len(parts) > 1 and parts[1].isdigit():
                        return int(parts[1])
    except OSError:
        pass
    try:
        r = system_run("ps", "-p", str(pid), "-o", "uid=")
        out = r.stdout.strip()
        if r.returncode == 0 and out.isdigit():
            return int(out)
    except (OSError, subprocess.SubprocessError):
        pass
    return -1


def tmux_server_socket(server_pid: int) -> str:
    """The socket path the tmux server ``server_pid`` serves, from KERNEL state, or ''.

    The human gate must never learn a socket from the environment (caller-settable), so it
    reads the server's OWN file descriptors: every fd that is a unix socket, matched against
    /proc/net/unix, yields the one NAMED socket a tmux server holds — its listening socket.
    A same-uid process cannot forge this (it cannot close or repoint another process's fds),
    and it cannot hide the real server's socket: the fd is the server's, not the caller's.
    On a host without /proc (macOS) this returns '' — the caller under that server is refused
    regardless, the evidence just names no socket.
    """
    inodes: set[str] = set()
    for fd in glob.glob(f"/proc/{server_pid}/fd/*"):
        try:
            target = os.readlink(fd)
        except OSError:
            continue
        m = re.fullmatch(r"socket:\[(\d+)\]", target)
        if m:
            inodes.add(m.group(1))
    if not inodes:
        return ""
    try:
        with open("/proc/net/unix", encoding="utf-8", errors="replace") as fh:
            rows = fh.read().splitlines()
    except OSError:
        return ""
    for line in rows:
        f = line.split()
        if len(f) >= 8 and f[-2] in inodes and f[-1].startswith("/"):
            return f[-1]
    return ""


def pane_table_on(
    cfg: Config, socket: str
) -> tuple[dict[str, tuple[str, int]], dict[int, str], str]:
    """``(tty->session, pane_pid->session, err)`` from ONE tmux socket, FAIL-CLOSED.

    The one pane-table read of the human gate, bound to the socket the gate derived from the
    CALLER'S ANCESTRY (never the configured one, never the environment). ``err`` is ``''``
    ONLY when that server answered: 'no server running', any tmux error, a wedged server
    past ``CCT_TMUX_TIMEOUT`` and a missing tmux binary are ALL errors here — a socket that
    did not answer never proves anything about the caller.

    EVIDENCE-ONLY, NEVER A VERDICT INPUT (keep it that way): the caller can influence this
    read's binary and PATH through the environment (``CCT_TMUX_BIN`` / ``PATH`` come from
    ``cfg.env``), so a forged evidence read can at worst lie in the audit row about a
    session name or stall past an unset ``CCT_TMUX_TIMEOUT`` — the verdict was already
    decided by the comm match before this runs. Any future change that lets this read back
    into the decision hands the caller the very forge the gate exists to refuse.
    ``TMUX_TMPDIR`` is deliberately NOT passed: ``-S <absolute socket>`` overrides the
    default dir, so the variable does nothing here.
    """
    # a "|" separator, not a tab: WITHOUT a UTF-8 locale tmux 3.4 turns control characters
    # in -F formats into underscores (measured: 0x09 -> 0x5f). CPython's PEP 538 locale
    # coercion masks this on every real cct path today, but the separator does not depend
    # on the masking. tty, pid and session name cannot contain "|".
    child = {
        "PATH": cfg.env.get("PATH") or os.defpath,
        "HOME": cfg.env.get("HOME") or "",
    }
    try:
        r = subprocess.run(
            [cfg.tmux_bin, "-S", socket, "list-panes", "-a", "-F", PANE_FORMAT],
            capture_output=True,
            text=True,
            check=False,
            timeout=cfg.tmux_timeout or None,
            env=child,
        )
    except FileNotFoundError:
        return {}, {}, "tmux not found on PATH"
    except subprocess.TimeoutExpired:
        return {}, {}, f"no answer within {cfg.tmux_timeout or 0:g}s"
    except (subprocess.SubprocessError, OSError) as e:
        return {}, {}, f"tmux failed: {type(e).__name__}"
    if r.returncode != 0:
        why = " ".join((r.stderr or "").split())[:200]
        return {}, {}, why or f"tmux exited {r.returncode}"
    return _pane_rows(r.stdout)


def _self_by_ancestry(world: World) -> tuple[str, str]:
    """``(name, verdict)`` from the PROCESS TREE; no environment variable has a say in a name.

    The first walk uses the CONFIGURED server, and the environment picks that server and even the
    tmux program that asks it. So a name found there only says whom to ask about: the walk runs a
    second time on the panes of that session as the server cct trusts for it lists them, and only
    that one proves. A name it does not confirm is undecidable: not that agent, and not evidence of
    a bare human either.
    """
    by_tty, by_pid, err = _pane_table(world)
    if err:
        return "", err
    name, verdict = _walk_to_pane(by_tty, by_pid)
    if name:
        by_tty, by_pid, _ = _pane_rows(world.tmux.trusted_panes(name))
        if _walk_to_pane(by_tty, by_pid) != (name, SELF_RESOLVED):
            return "", SELF_UNKNOWN
    return name, verdict


def _walk_to_pane(by_tty: dict[str, tuple[str, int]], by_pid: dict[int, str]) -> tuple[str, str]:
    """``(name, verdict)``: the pane of this table that this process really runs in.

    Rung 2 of self-identification: pid -> ppid, each ancestor matched by pane_pid first and
    then by controlling tty. Measured: resolves with TMUX/TMUX_PANE stripped and under
    ``env -i``, and declines for a REPARENTED process (adopted by the session subreaper,
    ``systemd --user`` on this box, NOT by pid 1 — no code here assumes ppid == 1 and none should).
    """
    parents = _ancestor_parents(os.getpid())
    if not parents:
        return "", SELF_UNKNOWN  # cannot walk -> undecidable, NEVER bare
    pid = os.getpid()
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)  # a cycle cannot happen in a pid tree, but a corrupt ps must not hang us
        if pid in by_pid:
            return by_pid[pid], SELF_RESOLVED
        ppid, tty = parents.get(pid, (0, ""))
        if tty not in _NO_TTY:
            cand = tty if tty.startswith("/dev/") else "/dev/" + tty
            hit = by_tty.get(cand)
            if hit is not None:
                sess, pane_pid = hit
                # SND-ORIGIN sid guard. A tty match is a match on a pty NAME and the kernel
                # recycles ptys, so this rung could resolve to whichever session owns that number
                # NOW: a confident wrong answer (an agent claiming to be another agent). The sids
                # compared are the MATCHING ANCESTOR's and the PANE's, never the caller's (the
                # caller's shell may be its own session leader). When ps cannot answer the result
                # is undecidable, not RESOLVED (a guess) and not BARE (claims the human). A
                # DEGENERATE SID IS NOT A MATCH: macOS `ps -e -o sess=` answers 0 for every row,
                # which would make every comparison succeed and the guard inert there. `mine !=
                # "0"` is enough: `mine == theirs` carries the other side. On linux only kernel
                # threads have sess 0.
                sids = _ps_sids()
                mine, theirs = sids.get(pid), sids.get(pane_pid)
                if mine is not None and theirs is not None and mine != "0" and mine == theirs:
                    return sess, SELF_RESOLVED
                return "", SELF_UNKNOWN
        pid = ppid
    # chain EXHAUSTED against a table we successfully read: positive evidence of bare
    return "", SELF_BARE


def self_origin(cfg: Config) -> str:
    """``CCT_SEND_ORIGIN`` read as a session name, or '' — NOT a rung, a floor discriminator.

    HISTORY, BECAUSE THE RULING REVERSED ITSELF ON MEASURED EVIDENCE AND THE REASON MATTERS.
    This value WAS rung 1 of the one ladder (e2d8537): a session with no pane of its own could
    send but could not `agent-status`, `register` or `set-task`, and an agent that can send should
    be able to say what it is doing. Then prod measurement showed a shared engine daemon freezes
    its first caller's origin and outlives it, so the value is as likely to name a GHOST as the
    caller, and no corroboration exists that the pane rung does not already provide. So for every
    WRITE verb the rung is gone and this function now only separates "positively bare" from
    "undecidable" at the floor (see self_session_id). `send` keeps its own origin rung, where a
    wrong answer is a mislabel rather than a write into another agent's record.

    COST OF THE REVERSAL, MEASURED BEFORE TAKING IT: all 10 live agents on this box resolve their
    OWN pane (TMUX_PANE present, `display-message` returning their own session name, equal to the
    origin they carry), so no live claude session loses a verb. What loses is a codex worker's
    tool-exec, which runs under the shared daemon rather than under its own pane: it keeps `send`
    (its own rung) and must pass `--name` for a write verb PERMANENTLY, absent new facts.
    MEASURED 2026-10-20: a derived identity is UNACHIEVABLE for daemon-exec codex, not merely
    hard. The shared daemon's exec child carries no TMUX_PANE and no origin, and the daemon is
    shared across sessions, so NOTHING in such a process's state is per-session: not a pid (no
    per-session ancestor exists), not cwd (96.6% of live sessions share one), not the codex
    session uuid (the worker cannot learn its own). The marker index this line used to promise
    cannot be keyed, so it is not coming -- see cct/provenance.py.

    A HOST-QUALIFIED ORIGIN IS NOT SELF. `name@host` is a RELAY origin: it says who a forwarded
    message is FROM, which on this box names a session on ANOTHER machine. Taking it as our identity
    would make `agent-status` on a relay hop write the status of a session that is not here, and
    every self-check in restart/switch/kill compare against a foreign name. `send` keeps accepting
    the `@` form, because for the bus the question really is "who is this from".

    THE `@` IS REFUSED BY validate_name, NOT BY A CHECK HERE, and that is deliberate after
    measuring.
    An explicit `"@" in raw` guard was written first and its ARM SURVIVED: the RES-23 choke point
    already refuses `@`, with a better message ("reserved for host"). A second enforcement point
    is a
    line with no reader, so it is gone; the CONTRACT is pinned one layer up by test_attr_29, which
    asserts the behaviour rather than the check.

    INVALID VALUES FALL THROUGH RATHER THAN RAISE, and that split is deliberate. `resolved_sender`
    REFUSES a malformed origin, because a bus identity is load-bearing and a guess there propagates
    as the RMT-11 origin. Here the cost of refusing is that a bad env var stops an agent setting its
    status at all, so a malformed value is simply not an answer and the pane and ancestry rungs get
    their turn.
    """
    from . import names  # local, matching this module's other validate_name call sites

    raw = (cfg.env.get("CCT_SEND_ORIGIN") or "").strip()
    if not raw:
        return ""
    try:
        return names.validate_name(raw, what="CCT_SEND_ORIGIN")
    except CctError:
        return ""


def env_pane_name(cfg: Config, world: World) -> str:
    """The session named by ``TMUX_PANE``, resolved through tmux, or ''.

    EXTRACTED SO THERE IS ONE IMPLEMENTATION, not two: the ladder and the provenance predicate
    must agree about this exact question, and a second copy would let them drift on the one
    comparison the refusal depends on.

    IT TESTS tmux's OUTPUT, NOT ITS EXIT CODE, and that was already right before this unit:
    `display-message -t %8` on a DEAD pane answers rc 0 with EMPTY stdout, so an rc check would
    read a dead pane as an answer. Measured again 2026-10-20: TMUX_PANE=%99999 yields '' here and
    the caller falls through to ancestry.

    THIS VALUE IS NOT EVIDENCE OF IDENTITY, it is evidence of what the ENVIRONMENT SAYS. A
    same-uid sender can set TMUX_PANE to any live pane and be answered faithfully — measured:
    TMUX_PANE=%4 returned another agent's session name. See cct/provenance.py.
    """
    pane = cfg.env.get("TMUX_PANE")
    if not (cfg.env.get("TMUX") and pane):
        return ""
    r = world.tmux.run("display-message", "-p", "-t", pane, "#{session_name}")
    return r.stdout.strip() if r.returncode == 0 else ""


def self_session_id(cfg: Config, world: World) -> tuple[str, str]:
    """``(name, verdict)``: the tri-state self-identity. See the verdicts above.

    ANCESTRY FIRST, then the TMUX env, and the floor is a verdict rather than a guess. The
    ancestry walk with its sid guard is PRIMARY because it is the only rung whose input the sender
    does not control; the TMUX env is consulted, and where it AGREES every caller keeps
    byte-identical behaviour, but where it DISAGREES with a live ancestry it is refused rather
    than believed. There is no ORIGIN rung at all (see below, and self_origin).

    THE ORDER WAS REVERSED ON 2026-10-20 AND THE OLD TEXT OF THIS PARAGRAPH IS THE WARNING: it
    called the TMUX env "authoritative when it answers". Measured from a live agent pane,
    ``TMUX_PANE=%4`` made this function return ANOTHER AGENT'S session name with verdict
    SELF_RESOLVED -- and this ladder feeds agent-status, the rename self-checks, fleet, broadcast's
    sender, the chat session header and heartbeat, so that is a write into another agent's
    RECORD. An authoritative rung reading an env var the caller owns was a CLAIM wearing
    derivation's clothes. Fleet-wide cost of the reversal, measured before taking it: of 219 live
    processes carrying an identity env, 168 AGREE (byte-identical), 39 are ancestry-silent with an
    env present, and ZERO are in the refusal set. See cct/provenance.py for the full predicate.

    ONLY `ESTABLISHED` IS SELF. A name the ladder found any other way (a TMUX_PANE with a silent
    process tree, a CCT_SEND_ORIGIN whose recorded cwd is the caller's) is something the caller
    set: any process can `cd` and export. Those stay UNDECIDABLE, so a write verb asks for --name.

    AN INHERITED ORIGIN CANNOT IDENTIFY A WRITER (design ruling, 2026-10-11), so this
    ladder no longer has an origin RUNG at all: a `CCT_SEND_ORIGIN` that reaches the floor only
    changes BARE into UNDECIDABLE. `send` keeps its own origin rung in `resolved_sender`, where the
    damage is bounded at a mislabel and the per-call prefix stays the supported path for a worker
    whose engine hides its pane.

    WHY A RUNG WOULD BE REDUNDANT RATHER THAN MERELY RISKY, which is what makes this a deletion
    instead of a check: the only corroboration available today is "a live pane of THIS process
    resolves to the claimed name", and that is precisely what the pane rung above already answers.
    An origin that agrees adds nothing; an origin that disagrees must lose. Measured on prod
    2026-10-11: codex app-server daemon pid 12345 (0.162.1, started 05:03:22, a REPLACEMENT for
    the 0.160.1 daemon in the original report) carried `CCT_SEND_ORIGIN=alpha-manager` and that
    spawn's stale `TMUX_PANE=%2`. alpha-manager was LIVE (session $3, pane %3), so a liveness
    test on the claimed name PASSES and still hands a codex worker the wrong identity; `%2` was
    dead, and `tmux display-message -t %2` answers rc 0 with EMPTY stdout, which is why the pane
    rung above tests the OUTPUT and not just the exit code.

    THE FLOOR IS WHY `self_origin` IS STILL READ. "Bare" means POSITIVE evidence of no tmux
    ancestry; a process holding an origin it cannot corroborate has evidence of the opposite, so
    calling it bare would feed `resolved_sender`'s human rung and make kill/restart skip the
    detached executor. Undecidable is the truthful verdict, and it is the conservative one at every
    consumer. An origin must NOT short-circuit the structural rungs, because a legitimate agent
    whose TMUX was stripped still resolves by ancestry (measured: "nohup, TMUX stripped, parent
    ALIVE -> resolved"), and refusing that would break a case that works today.
    """
    from . import provenance

    # ANCESTRY-PRIMARY (architect ruling 2026-10-20, at the SIGNAL SOURCE rather than in the send
    # path): this ladder feeds agent-status, the rename self-checks, fleet, broadcast's sender, the
    # chat session header and heartbeat, so a forgeable first rung here is a write into another
    # agent's RECORD, not merely a mislabel on the bus. `self_origin`'s docstring removed the
    # ORIGIN rung from every write verb for exactly that reason; the env rung had the identical
    # defect and kept its place. The ladder passes NO claim: it has no origin rung by that ruling.
    sig = provenance.gather(cfg, world)
    name, prov = provenance.decide(sig)
    if prov == provenance.ESTABLISHED:
        return name, SELF_RESOLVED
    if name or self_origin(cfg):
        return "", SELF_UNKNOWN  # a claim, whoever's: neither proof of self nor evidence of bare
    return "", sig.ancestry_verdict


def self_session_name(cfg: Config, world: World) -> str:
    """Name of the tmux session THIS process runs inside, or ''.

    Callers that must tell "not me" from "cannot tell" use self_session_id's VERDICT.
    """
    return self_session_id(cfg, world)[0]


def _resume_res(cfg: Config, m: dict[str, Any], name: str) -> Resolution:
    """The Resolution a resume launches from, with BOTH cwd questions already asked.

    THE ASKING IS THE POINT (#154). `restart` and `relaunch` killed the tmux session and only
    then built this and called `create_session`, where a cwd refusal lives -- and both
    refusals are reachable on a revive: a tree that moved, and the locked agent root that 343
    of 746 mappings recorded. So a session whose record needed one command to repair was
    KILLED and not brought back, and on the detached self-restart path the refusal went to a
    child nobody reads. Two agents were lost this way, and both had to be repaired by
    hand. Both callers now resolve through here BEFORE the kill, so the refusal lands while
    the session is still alive and the operator still has the pane the message names.

    It also retires one of the seven `or cfg.agent_root` fallbacks: a mapping with no cwd
    resolved to the bare locked root, which is a directory the engine cannot write in. The
    root still answers the GONE question (it exists, so no cwd is not a moved tree), and then
    the gate places the session in its org folder or refuses with the command that ends it.
    """
    from . import transcripts
    from .resolve import Resolution

    # FORK-COMPACT: restart/relaunch/revive must land on the TERMINAL file too
    uuid, _hops = transcripts.terminal_uuid(cfg, m["uuid"])
    recorded = str(m.get("cwd") or "")
    _refuse_gone_cwd(recorded or cfg.agent_root)
    cwd = _usable_cwd(
        cfg, recorded, str(m.get("fleet") or ""), str(m.get("project") or ""), name=name
    )
    return Resolution(name=name, mode="resume", uuid=uuid, cwd=cwd)


def _spawn_detached_relauncher(
    cfg: Config, name: str, account: str = "", *, pty: bool | None = None
) -> None:
    """A session cannot synchronously kill itself pre-resume (CCT_SPEC §5 open glitch).

    Fixed here: hand the kill+resume to a detached child that survives the
    caller's (and the pane's) death.
    """
    argv = [*helper_argv(), "_relaunch", "--cct-dir", cfg.cct_dir, name]
    if account:
        argv += ["--account", account]
    if pty is not None:
        argv.append("--pty" if pty else "--no-pty")
    env = cfg.child_env()
    env.pop("TMUX", None)  # the relauncher must be able to new-session
    env.pop("TMUX_PANE", None)
    _spawn_detached(argv, env)


def _kill_and_wait(world: World, name: str, timeout: float = 10, *, reattach: bool = False) -> bool:
    """Kill the tmux host and wait for it to be gone — and, under --pty, for its ENGINE too.

    #112 PR-2: a pty engine is the holder's child, not the pane's, so the pane's hangup reaches
    it only through the holder's shutdown (SIGHUP → TERM → KILL, up to ~5 s). A restart's
    `--resume <uuid>` must not open the transcript the dying engine still holds. The holder keeps
    its record (with pid + start ticks) until the engine is dead, so that is what is waited on; a
    stale record never blocks (dead pid, recycled start).

    An ORPHAN (its tmux server died, its holder kept the engine) is left alone only when the
    caller says the launch that follows will REATTACH it (`reattach`: a pty launch, not
    contained). Every other caller is about to start a second writer on the conversation (or
    to move or roll it back), so the orphan is stopped here, TERM to its holder.
    """
    world.tmux.kill_session(name)
    deadline = time.monotonic() + timeout
    while world.tmux.has_session(name):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)
    m = world.mapping(name) or {}
    if not m.get("pty"):
        return True
    ident = mapping.session_ident(m, name)
    kept = ptyholder.orphan_record(world.cfg, ident)
    if kept and reattach:
        return True  # no pane to kill: the launch that follows reattaches the kept engine
    if kept:
        _stop_orphan(world.cfg, name, ident, kept)
        return not ptyholder.orphan_record(world.cfg, ident)
    return _wait_pty_engine_gone(world.cfg, ident, max(0.0, deadline - time.monotonic()))


def _stop_orphan(cfg: Config, name: str, ident: str, orphan: dict[str, Any]) -> None:
    """Stop a kept engine: mark the end deliberate, TERM its holder, wait for the engine.

    The holder pid comes from a record, not from a fresh fork: a recycled or corrupt pid
    could point at anything, so the killguard refuses to signal a protected process (pid 1,
    the systemd --user manager, a tmux server, cct-daemon, the dash) — the signal is
    skipped and the operator is told, never a fleet-critical kill (P1 guard, 2026-12-21).
    """
    from . import panegone

    holder_pid = int(orphan["holder_pid"])
    if reason := killguard.guard_reason(holder_pid):
        print(
            f"cct: REFUSING to signal orphan holder pid {holder_pid} of '{name}': "
            f"it resolves to {reason}; the record is stale or corrupt — fix it by hand",
            file=sys.stderr,
        )
        return
    panegone.expect(cfg, name)
    with contextlib.suppress(OSError):
        os.kill(holder_pid, signal.SIGTERM)  # its shutdown: HUP, TERM, KILL
    _wait_pty_engine_gone(cfg, ident)


def _wait_pty_engine_gone(cfg: Config, ident: str, timeout: float = 10.0) -> bool:
    """True once no LIVE engine is recorded for the pty ident (record gone, or its pid dead)."""
    from . import ptyhost

    deadline = time.monotonic() + timeout
    while ptyhost.engine_pid(cfg, ident) is not None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _refuse_unready_conversion(cfg: Config, world: World, name: str, pty: bool | None) -> None:
    if pty is None or not world.tmux.has_session(name):
        return
    from . import monitor

    state = monitor.classify(cfg, world, name)
    if state not in ("idle", "idle_bg"):
        raise failed(
            f"cct restart: '{name}' is {state} — wait for a ready pane before "
            "changing PTY supervision; nothing restarted"
        )


def _will_reattach(cfg: Config, m: dict[str, Any], pty: bool | None, fresh: bool) -> bool:
    """Whether a restart's launch will give a KEPT engine a pane (so it must not be stopped).

    A pty launch that is not contained reattaches; `--no-pty`, a contained agent, or `--fresh`
    does not. The launch itself re-checks with the exact answer (`_launch_prepared`).
    """
    if fresh:
        return False
    from . import containerrunner

    want = bool(m.get("pty")) if pty is None else pty
    fleet = str(m.get("fleet") or "")
    host, org = containerrunner.launch_view(cfg, fleet, str(m.get("cwd") or ""))
    return want and not containerrunner.wanted(host, org, fleet)


def _stop_after_mapping(world: World, name: str, *, reattach: bool = False) -> None:
    if not _kill_and_wait(world, name, reattach=reattach):
        raise failed(
            f"cct restart: '{name}' did not stop — mapping committed; "
            "retry the restart once the old pane can stop"
        )


def _restart_dry(world: World, name: str) -> int:
    """`restart --dry-run`: the refusals that need no write, then what a restart WOULD do.

    No spawn lock, no codex-id backstop write, no kill: a session whose codex id is not yet
    captured is reported as "would capture first" rather than refused, since the real restart
    fills it in before it decides.
    """
    m = world.mapping(name)
    if not m:
        raise failed(
            f"cct restart: no mapping for '{name}' — is it a cct session? (spawn one: {name})"
        )
    codex = (m.get("engine") or "claude") == "codex"
    if not m.get("uuid") and not codex:
        raise failed(
            f"cct restart: '{name}' has no recorded uuid — a restart would lose the conversation"
        )
    note = " (codex id captured first)" if codex and not m.get("uuid") else ""
    live = "kill the live session, then " if world.has_live(name) else ""
    print(f"cct restart: would {live}resume '{name}' on its recorded session{note}")
    return 0


def restart(
    cfg: Config,
    world: World,
    name: str,
    *,
    pty: bool | None = None,
    dry_run: bool = False,
    fresh: bool = False,
) -> int:
    """Kill + resume the SAME uuid (RSM-05..07), one spawn of the name at a time (W9).

    Self-restart delegates to the detached relauncher.
    """
    from . import headless

    headless.refuse_verb(
        cfg, name, "restart", "there is no pane to restart — its body is the app it runs in"
    )
    if dry_run:
        return _restart_dry(world, name)
    with spawnlock.spawn_lock(cfg, name, verb="restart"):
        return _restart_locked(cfg, world, name, pty=pty, fresh=fresh)


def _restart_locked(
    cfg: Config, world: World, name: str, *, pty: bool | None = None, fresh: bool = False
) -> int:
    """`restart` under the name's spawn lock."""
    m = world.mapping(name)
    if not m:
        namehint.unknown(cfg, world, "restart", name, f"cct restart: no mapping for '{name}'.")
        raise failed(
            f"cct restart: no mapping for '{name}' — is it a cct session? (spawn one: cct {name})"
        )
    # Capture BEFORE the generic refusal below: a restart kills the process, so this is the last
    # moment the id can be read, and filling it here turns a refusal into a working restart.
    codexid.backstop(cfg, world, name)
    opencodeid.backstop(cfg, name)
    m = world.mapping(name) or m
    if not m.get("uuid") and (m.get("engine") or "claude") == "codex":
        raise CctError(
            f"cct restart: no session id captured for '{name}': cannot restart safely. "
            f"A codex restart with no id would resume the NEWEST codex conversation on this "
            f"box, which may not be this one. `cct {name} --last` to accept that risk, or "
            f"`cct adopt <uuid> --as {name}` to bind the right conversation.",
            EXIT_USAGE,
        )
    if not m.get("uuid"):
        raise failed(
            f"cct restart: '{name}' has no recorded uuid — a restart would "
            f"lose the conversation. Open it once (cct {name}) first."
        )
    _refuse_unready_conversion(cfg, world, name, pty)
    # PREFLIGHT BEFORE ANYTHING IRREVERSIBLE (#154), and before the self-delegation too: on
    # that path the kill happens inside a detached child, so a refusal raised there is written
    # to a log nobody opens, while raised here it lands in the pane of the very session that
    # would have died.
    res = _resume_res(cfg, m, name)
    from . import dbmappings
    from .resolve import SpawnArgs

    db_mapping = dbmappings.enabled(cfg)
    reattach = _will_reattach(cfg, m, pty, fresh)
    launch = prepare_session(
        cfg,
        world,
        res,
        SpawnArgs(detach=True, pty=pty),
        before_pane=(
            functools.partial(_stop_after_mapping, world, name, reattach=reattach)
            if db_mapping
            else None
        ),
    )
    self_nm, verdict = self_session_id(cfg, world)
    # SND-ATTR-FALLBACK: UNDECIDABLE takes the SELF path: the detached relauncher is a
    # superset IN OUTCOME (same kill, resume and log, from outside, correct for self and
    # non-self; the direct path run against ourselves kills our own pane, measured) but NOT
    # in REPORTING (returns 0 before the work, the child's rc is discarded). That price is
    # paid only in the undecidable case.
    if self_nm == name or verdict == SELF_UNKNOWN:
        why = "SELF" if self_nm == name else "an UNVERIFIABLE self"
        print(
            f"cct: restarting {why} — detached relauncher takes over; "
            f"'{name}' is back in a few seconds",
            file=sys.stderr,
        )
        _spawn_detached_relauncher(cfg, name, pty=pty)
        return 0
    from . import panegone  # lazy: only a restart can find a kept dead cell pane

    # after every preflight above (nothing touches the host before them): a cell pane kept dead
    # by remain-on-exit gets its cause recorded and its name freed
    panegone.bury(cfg, world, name)
    kept = _orphan_of(cfg, name) if reattach else None
    if kept:
        # the engine is NOT restarted: a new pane is given to the same (maybe hung) process
        print(
            f"cct restart: '{name}' is an orphan — its kept engine (pid {kept['engine_pid']}) gets "
            f"a new pane, it is not restarted. If it is hung, `cct restart {name} --fresh` "
            f"stops it and starts a new engine on the same conversation.",
            file=sys.stderr,
        )
    if not db_mapping and not _kill_and_wait(world, name, reattach=reattach):
        raise failed(f"cct restart: '{name}' did not stop — refusing a second conversation writer")
    _launch_confirmed(cfg, world, name, m, launch, "restart")
    log_message(
        cfg,
        "cct",
        name,
        m.get("project") or orgs.project_of_cwd(cfg, m.get("cwd", "")),
        "normal",
        "restart",
        f"session restarted (engine={m.get('engine') or 'claude'})",
    )
    # only now: the new pane was watched (`_launch_confirmed` raises when it was not seen alive)
    kept_engine = " (its engine was kept, not restarted)" if kept else ""
    print(f"cct restart: '{name}' restarted and is up{kept_engine}", file=sys.stderr)
    return 0


def switch(  # noqa: C901, PLR0912, PLR0915 — launch preflight shared across the self and DB paths
    cfg: Config,
    world: World,
    name: str,
    account: str,
    *,
    dry_run: bool = False,
    drop_limits: bool = False,
) -> int:
    """Move a session to another account LOSSLESSLY, IN PLACE (RSM-08..11 / ACC-09).

    A LIVE session is reloaded via `tmux respawn-pane` under the new account env, so an
    ATTACHED client is never kicked out and @acct/@fleet/mouse/window-size survive (C4);
    a DORMANT one takes the spawn-resume path. Engine-generic; key-based engines refuse.
    Self-switch needs no detached relauncher: the respawn reloads our pane after the
    durable mapping has committed.
    """
    m = world.mapping(name)
    if not m:
        raise failed(f"cct switch: no mapping for '{name}' (is it a cct session?)")
    eng = engines.get(cfg, m.get("engine") or "claude")
    if not eng.supports_account or not eng.config_home_env:
        raise failed(
            f"cct switch: '{eng.name}' is a key-based engine — accounts don't apply "
            f"(use per-fleet keys)."
        )
    if not m.get("uuid") and eng.supports_session_id:
        raise failed(f"cct switch: '{name}' has no recorded uuid yet — open it once, then switch.")
    from .accounts import canonical, refuse_split

    account = canonical(account) or "a"
    if account not in DEFAULT_ACCOUNTS:
        acct_dir = eng.account_dir(cfg, account)
        if not os.path.isfile(os.path.join(acct_dir, eng.creds_file)):
            raise failed(
                f"cct switch: account '{account}' not set up for {eng.name}. "
                f"Run: cct account add {account} --engine {eng.name}"
            )
    from . import mcp as mcp_mod  # local: mcp imports cct_bin from here

    _refuse_contained_switch(cfg, world, name, m, account)
    # Validate before a legacy PTY identity is allocated or the account env changes.
    res = _resume_res(cfg, m, name)  # the file the conversation is on NOW, not the recorded one
    from .resolve import refuse_second_writer

    refuse_second_writer(world, name, res)
    scwd = res.cwd
    cfg = replay_engine_cmd(cfg, m, "switch", name)
    env_prefix, acct_label = _account_env(cfg, eng, account)
    refuse_split(cfg, eng, name, m, account, str(m.get("uuid") or ""), res.uuid)
    yolo = yolo_forever(cfg)
    argv = (
        eng.resume_argv(
            cfg,
            model=m.get("model", ""),
            session_id=res.uuid,
            yolo=yolo,
            effort=m.get("effort", ""),
            # #101 Unit B: an in-place switch is a resume too; the opt-in replays off the mapping
            mcp_config=(mcp_mod.launch_config(cfg, eng) if m.get("mcp") else ""),
        )
        if world.tmux.has_session(name)
        else None
    )
    fleet = str(m.get("fleet") or "")
    if argv is not None:
        argv += engineargs.launch(
            cfg,
            engineargs.record(m),
            name=name,
            engine=eng.name,
            fleet=fleet,
            cwd=scwd,
            account=account,
        )
    # the sandbox may refuse: before any identity or account write, and before a dormant agent's
    # kept engine is stopped for a launch that then does not happen
    launch_preflight(cfg, eng, fleet, scwd, start=not dry_run)
    if argv is not None:
        _refuse_lost_limits(
            cfg, world, name, m, eng, scwd, account, drop=drop_limits, dry_run=dry_run
        )
    if dry_run:  # every refusal above ran; say which path the real switch takes and stop
        how = "spawn-resume" if argv is None else "in-place respawn, lossless"
        print(f"cct switch: would move '{name}' to account '{account}' ({how})")
        return 0
    if argv is None:
        # DORMANT (no attached client to kick) OR no reliable in-place resume ->
        # spawn-resume as before (create_session handles RSM-15 fresh-fallback).
        from .resolve import SpawnArgs

        print(f"cct switch: '{name}' -> account '{account}' (spawn-resume)", file=sys.stderr)
        with spawnlock.spawn_lock(cfg, name, verb="switch"):
            _end_kept_engine(cfg, eng, name, m, account)
            create_session(cfg, world, res, SpawnArgs(account=account, detach=True))
        return 0
    print(
        f"cct switch: '{name}' -> account '{account}' (in-place respawn, resuming "
        f"{res.uuid}, lossless)",
        file=sys.stderr,
    )
    # asked before anything is written: a refused switch leaves the session env as it was
    self_nm, verdict = self_session_id(cfg, world)
    if verdict == SELF_UNKNOWN:
        # SND-ATTR-FALLBACK: switch REFUSES under UNDECIDABLE. The SELF ordering (commit the
        # mapping, then respawn) is a NEAR-superset: right in three quadrants, wrong only for
        # actually-non-self AND a failed respawn (a silent stale label); the NON-SELF ordering
        # is always broken for actual self (the respawn replaces the writer before the write).
        # If a fail-safe is ever wanted it is SELF (reviewer, 4024cd9). We refuse because the
        # near-superset's failure is silent and a retry from the session's own pane is free.
        raise failed(
            f"cct switch: cannot determine whether '{name}' is THIS session "
            f"(tmux env absent and the process tree could not be walked) — refusing "
            f"to guess, because the self and non-self orderings are not "
            f"interchangeable. Retry from the session's own pane."
        )
    # #40: the TARGET account's token rides the SESSION env (respawn-pane has no -e; the
    # command string must never carry it); a stale value from a prior switch is UNSET
    tok = _auth_env(cfg, eng, account)
    supervised = bool(m.get("pty", cfg.pty_default))
    pty_ident = ""
    if supervised:
        # #112 PR-2: an in-place switch of a pty session relaunches the FACE with a NEW token. The
        # old holder (which loses its face with the pane alive, or refuses the new token) shuts
        # its engine down, and the new face waits for that before starting fresh — no transcript
        # race, and the stale-socket window is closed by the token, not by timing.
        # A later account write upgrades a legacy identity. Allocate it before wrapping,
        # so the launched supervisor and the durable record use the same socket identity.
        m = m if m.get("cct_uuid") else mapping.set_fields(cfg, name)
        pty_ident = mapping.session_ident(m, name)
    # the SAME command a launch would run: sandbox, cgroup scope, exit record
    cmd, _ = _pane_command(
        cfg,
        name,
        scwd,
        argv,
        eng,
        env_prefix,
        tok,
        fleet,
        pty_ident,
        session=name,
        reattach=False,
    )
    # SPAWN-TRUST site 2 of 2: a switch moves the session to a DIFFERENT config home, so a cwd
    # trusted under the old account is unknown to the new one and the respawn parks like a fresh
    # spawn. In-place respawn never reaches create_session, so it needs the same gate, resolved
    # once so pre-trust and respawn name the same cwd.
    _pretrust_cwd(cfg, eng, env_prefix, scwd)
    from . import dbmappings

    db_mapping = dbmappings.enabled(cfg)
    if eng.token_env and not db_mapping:
        world.tmux.set_session_env(name, eng.token_env, tok.get(eng.token_env))
    record = _recorded_account(cfg, fleet, account, acct_label)
    if db_mapping:
        return _switch_db_mapping(
            cfg,
            world,
            name,
            account,
            acct_label,
            record,
            supervised,
            eng,
            tok,
            cmd,
            scwd,
            is_self=self_nm == name,
        )
    if self_nm == name:
        # SELF: the respawn REPLACES us and cannot be verified from inside: pre-check the
        # pane, commit the durable mapping (ACC-14: ->default CLEARS) + @acct pill FIRST,
        # respawn LAST, no wait-ready.
        if not world.tmux.has_session(name):
            raise failed(f"cct switch: '{name}' vanished before the in-place switch could fire.")
        mapping.set_fields(cfg, name, account=record, pty=supervised)
        world.tmux.set_option(name, "@acct", acct_label)
        world.tmux.respawn_pane(name, cmd, cwd=scwd)
        return 0
    # NON-SELF: respawn FIRST (a failed respawn raises before the account write, so no
    # stale label), then commit mapping + @acct pill, then wait for ready.
    world.tmux.respawn_pane(name, cmd, cwd=scwd)
    mapping.set_fields(cfg, name, account=record, pty=supervised)
    world.tmux.set_option(name, "@acct", acct_label)
    return _switched_ready(cfg, world, eng, name, account)


def _end_kept_engine(cfg: Config, eng: Engine, name: str, m: dict[str, Any], account: str) -> None:
    """Stop the kept engine of a pane-less `name` before its conversation moves to `account`.

    The launch would hand that old process the new pane: still on the old account, under a mapping
    and a pill that say the new one.
    """
    kept = _orphan_of(cfg, name)
    if not kept:
        return
    _auth_env(cfg, eng, account)  # refuses while the engine still runs
    print(
        f"cct switch: '{name}' has a kept engine (pid {kept['engine_pid']}) on its old account; "
        f"stopping it, the conversation resumes on '{account}'",
        file=sys.stderr,
    )
    _stop_orphan(cfg, name, mapping.session_ident(m, name), kept)
    if _orphan_of(cfg, name):
        raise failed(
            f"cct switch: the kept engine of '{name}' did not stop, so nothing was moved. "
            f"`cct kill {name}`, then retry."
        )


def _switch_db_mapping(
    cfg: Config,
    world: World,
    name: str,
    account: str,
    acct_label: str,
    record: str,
    supervised: bool,
    eng: Engine,
    tok: dict[str, str],
    cmd: str,
    cwd: str,
    *,
    is_self: bool,
) -> int:
    """Commit the account before replacing a pane, with an explicit retry after a tmux failure."""
    if not world.tmux.has_session(name):
        raise failed(f"cct switch: '{name}' vanished before the in-place switch could fire.")
    mapping.set_fields(cfg, name, account=record, pty=supervised)
    if eng.token_env:
        world.tmux.set_session_env(name, eng.token_env, tok.get(eng.token_env))
    if is_self:
        world.tmux.set_option(name, "@acct", acct_label)
    try:
        world.tmux.respawn_pane(name, cmd, cwd=cwd)
    except CctError as e:
        raise failed(f"{e}; mapping committed, retry `cct switch {name} {account}`") from None
    if is_self:
        return 0
    world.tmux.set_option(name, "@acct", acct_label)
    return _switched_ready(cfg, world, eng, name, account)


def _switched_ready(cfg: Config, world: World, eng: Engine, name: str, account: str) -> int:
    """0 once the switched engine is ready; else say what the pane shows, with its exit code."""
    state = _wait_ready_marker(cfg, world, eng, name)
    if state is None:
        return 0
    exited = ("its engine exited, so nothing runs on the conversation", EXIT_FAILED)
    why, rc = {
        "dormant": exited,
        "dead-pane": exited,
        "needs_login": (f"account '{account}' needs a login", EXIT_NEEDS_LOGIN),
        "blocked": ("it stands at a dialog", EXIT_UNCONFIRMED),
    }.get(state, ("it is not at its prompt yet (a big conversation loads slowly)", 0))
    print(
        f"cct switch: '{name}' was moved to account '{account}', but {why}. "
        f"Look: `cct peek {name}`",
        file=sys.stderr,
    )
    return rc


def warn_mid_turn(cfg: Config, world: World, name: str) -> None:
    """Say it when a switch is about to end another agent's running turn (`--fleet` skips it)."""
    from . import monitor

    if not world.has_live(name) or self_session_id(cfg, world)[0] == name:
        return
    if monitor.classify(cfg, world, name) == "cooking":
        print(
            f"cct switch: '{name}' is mid-turn: that turn is LOST, its conversation is kept. "
            f"Send it a message to go on.",
            file=sys.stderr,
        )


def _wait_ready_marker(cfg: Config, world: World, eng: Engine, name: str) -> str | None:
    """Poll for the engine's ready marker. None = ready; else what the pane is at the timeout.

    A vanished session is answered at once ("dormant").
    """
    deadline = time.monotonic() + cfg.ready_timeout
    while time.monotonic() < deadline:
        if eng.ready_marker in world.tmux.capture_pane(name):
            return None
        if not world.tmux.has_session(name):
            return "dormant"
        time.sleep(0.3)
    from . import monitor

    return monitor.classify(cfg, world, name)


def switch_fleet(
    cfg: Config,
    world: World,
    fleet: str,
    account: str,
    *,
    force: bool = False,
    out: TextIO | None = None,
) -> int:
    """ACC-12: move EVERY member of `fleet` to `account`, in one action.

    A dormant member has no process to move: its RECORD is, or its own old account would beat
    the fleet's on the next wake and bring it back on the account the fleet just left.

    Iterates switch() (no new switch logic) and updates the fleet->account default.
    Idempotent; a COOKING member is skipped unless `force` (then switched, losing its
    turn). Summary of moved/skipped/failed; exit != 0 iff any member failed.
    """
    out = sys.stderr if out is None else out
    from . import monitor
    from .accounts import canonical, set_fleet

    # defaults move WITH the live members (ACC-12); hint=False since we ARE moving them now.
    set_fleet(cfg, world, fleet, account, hint=False, out=out)
    target = canonical(account)
    listing = mapping.load_all_listing(cfg)  # ONE query, not one SQLite open per member
    members = sorted(
        n
        for n in listing  # its keys are the active names: no second read of the table
        if (listing.get(n) or {}).get("fleet") == fleet and world.has_live(n)
    )
    moved: list[str] = []
    skipped: list[tuple[str, str]] = []
    failures: list[tuple[str, str]] = []
    for n in members:
        if canonical((listing.get(n) or {}).get("account") or "") == target:
            skipped.append((n, "already on target"))
            continue
        if monitor.classify(cfg, world, n) == "cooking":
            if not force:
                skipped.append((n, "cooking — rerun with --force to switch now (or wait for idle)"))
                continue
            print(f"cct switch --fleet: '{n}' COOKING — switching now, LOSING its turn", file=out)
        try:
            rc = switch(cfg, world, n, account)
        except CctError as e:
            failures.append((n, str(e)))
            continue
        if rc in (EXIT_FAILED, EXIT_NEEDS_LOGIN):
            why = "needs a login" if rc == EXIT_NEEDS_LOGIN else "its engine exited"
            failures.append((n, f"moved, but {why} on the new account"))
        else:
            moved.append(n)
    asleep = {
        n: _move_dormant(cfg, n, m, account)
        for n, m in sorted(listing.items())
        if m.get("fleet") == fleet and n not in members and m.get("account", "") != target
    }
    skipped += [(n, why) for n, why in asleep.items() if why]
    dormant = list(asleep.values()).count("")
    print(
        f"cct switch --fleet {fleet} -> {account or 'a'}: "
        f"{len(moved)} moved, {len(skipped)} skipped, {len(failures)} failed"
        + (f"; {dormant} dormant will wake on it" if dormant else ""),
        file=out,
    )
    for n, why in skipped:
        print(f"  skip {n}: {why}", file=out)
    for n, why in failures:
        print(f"  FAIL {n}: {why[:80]}", file=out)
    return 3 if failures else 0


def _move_dormant(cfg: Config, name: str, m: dict[str, Any], account: str) -> str:
    """Record `account` for a dormant member's next wake; '' or why it stays where it is."""
    if _orphan_of(cfg, name):
        return f"dormant with a kept engine on the old account: `cct switch {name} {account}`"
    try:
        _env, label = _account_env(cfg, engines.get(cfg, m.get("engine") or "claude"), account)
        record = _recorded_account(cfg, str(m.get("fleet") or ""), account, label)
        mapping.set_fields(cfg, name, account=record)
    except CctError as e:
        return f"dormant: {e}"
    return ""


def relaunch(
    cfg: Config, world: World, name: str, account: str = "", *, pty: bool | None = None
) -> int:
    """Hidden `_relaunch` body: the detached side of self-restart/self-switch."""
    m = world.mapping(name)
    if not m or not m.get("uuid"):
        print(
            f"cct _relaunch: '{name}' has no recorded uuid — nothing restarted; "
            f"open it once (cct {name}) or adopt its conversation first.",
            file=sys.stderr,
        )
        return 3
    from .resolve import SpawnArgs

    time.sleep(0.3)  # let the caller's output flush
    _refuse_unready_conversion(cfg, world, name, pty)
    res = _resume_res(cfg, m, name)  # shared cwd preflight from #157
    from . import dbmappings

    db_mapping = dbmappings.enabled(cfg)
    launch = prepare_session(
        cfg,
        world,
        res,
        SpawnArgs(account=account, detach=True, pty=pty),
        before_pane=functools.partial(_stop_after_mapping, world, name) if db_mapping else None,
    )
    if not db_mapping and not _kill_and_wait(world, name):
        return 3
    _launch_confirmed(cfg, world, name, m, launch, "switch" if account else "restart")
    if not account:
        log_message(
            cfg,
            "cct",
            name,
            m.get("project") or orgs.project_of_cwd(cfg, m.get("cwd", "")),
            "normal",
            "restart",
            f"session restarted (engine={m.get('engine') or 'claude'})",
        )
    return 0


def _log_killed(cfg: Config, name: str, m: dict[str, Any]) -> None:
    """The bus row `kill` and `kill_exec` both write once the host is gone."""
    log_message(
        cfg,
        "cct",
        name,
        m.get("project") or orgs.project_of_cwd(cfg, m.get("cwd", "")),
        "normal",
        "kill",
        "session killed (mapping kept, resumable)",
    )


def kill(
    cfg: Config, world: World, name: str, *, plain: bool = False, dry_run: bool = False
) -> int:
    """KILL-01..06: kill the tmux host, keep the mapping (resumable).

    `plain`: the caller (`cct move`) stops its own source on purpose and has already refused a
    SELF kill; an undecidable identity then says "stopping", not the UNVERIFIABLE-self warning.

    Logs kind=kill (except for -grid viewers, KILL-04). Self-kill uses the
    detached executor (KILL-03, restart's pattern) — a session can't kill
    itself synchronously and then log.
    """
    from . import headless

    headless.refuse_verb(
        cfg, name, "kill", "there is no pane to kill and the identity stays registered"
    )
    is_grid = name.endswith("-grid")
    if not world.has_live(name):
        orphan = _orphan_of(cfg, name)
        if orphan:
            return _kill_orphan(cfg, name, orphan, dry_run=dry_run)
        if (rc := _kill_lingering(cfg, name, dry_run=dry_run)) is not None:
            return rc
        namehint.unknown(cfg, world, "kill", name, f"cct kill: no live session '{name}'.")
        raise failed(
            f"cct kill: no live session '{name}' (nothing to kill; "
            f"the mapping, if any, is untouched — `cct {name}` resumes)"
        )
    if not world.mapping(name):
        return _kill_unmapped(cfg, world, name, dry_run=dry_run)
    if dry_run:
        # DRYRUN: the same refusal as a real kill (above), then say what WOULD happen. No backstop
        # write, no kill, no status drop, no log row.
        self_nm, _v = self_session_id(cfg, world)
        how = " (SELF: via the detached executor)" if self_nm == name else ""
        print(f"cct kill: would kill '{name}'{how}; the mapping stays, `cct {name}` resumes")
        return 0
    # CODEX-ID backstop that cannot wait: after the kill the descriptor is gone and the id
    # is unrecoverable forever
    codexid.backstop(cfg, world, name)
    opencodeid.backstop(cfg, name)
    self_nm, verdict = self_session_id(cfg, world)
    # KILL-03 + SND-ATTR-FALLBACK: same superset-in-outcome argument as restart (the
    # executor kills from outside, same end state for both cases, rc discarded), so an
    # UNDECIDABLE identity takes it rather than risking a synchronous self-kill.
    if self_nm == name or verdict == SELF_UNKNOWN:
        why = "SELF" if self_nm == name else "an UNVERIFIABLE self"
        if plain and self_nm != name:
            print(f"cct kill: stopping '{name}' here", file=sys.stderr)
        else:
            print(f"cct kill: killing {why} '{name}' via detached executor", file=sys.stderr)
        argv = [*helper_argv(), "_kill-exec", "--cct-dir", cfg.cct_dir, name]
        env = cfg.child_env()
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        _spawn_detached(argv, env)
        return 0
    m = world.mapping(name) or {}
    _kill_host(world, name)
    if not is_grid:  # KILL-04: no member log
        # GRW: the status record is the AGENT's, and the agent is gone. Left behind, its open
        # `Q:`/`HARD:` items sat in `cct inbox --all` forever (ghost items from dead sessions);
        # a resumed agent re-publishes its state on its next turn.
        from . import status as status_mod  # local: status imports lifecycle

        status_mod.drop(cfg, name, str(m.get("uuid") or ""))
        _log_killed(cfg, name, m)
    _see_engine_gone(cfg, name, m)
    print(
        f"cct: killed host '{name}'"
        + ("" if is_grid else f" (mapping kept — `cct {name}` resumes it)"),
        file=sys.stderr,
    )
    return 0


def _kill_unmapped(cfg: Config, world: World, name: str, *, dry_run: bool) -> int:
    """KILL-06: a live session with no mapping is not a cct agent, so only the human may kill it.

    It can be a person's own tmux session on the fleet's server. Killed here and never through
    the detached executor: `_kill-exec` cannot ask for the human, so it refuses such a session.
    """
    if dry_run:
        print(f"cct kill: would kill '{name}'; it has no cct mapping, so only the human may")
        return 0
    from . import isolation, status

    why = "kills a tmux session that is not a cct agent (it has no mapping)"
    isolation.gate(cfg, f"session '{name}'", "kill", "killed", [why], cmd="cct kill")
    _kill_host(world, name)  # a refused kill is never reported as done
    status.drop(cfg, name, "")
    print(f"cct: killed session '{name}' (it had no cct mapping)", file=sys.stderr)
    return 0


def _kill_host(world: World, name: str) -> None:
    """Kill the tmux host; REFUSE to call a session that is still there killed."""
    if not world.tmux.kill_session(name) and world.has_live(name):
        raise failed(
            f"cct kill: tmux refused to kill '{name}' — it is still running, nothing changed"
        )


def _see_engine_gone(cfg: Config, name: str, m: dict[str, Any]) -> None:
    """Wait (bounded) for a stopped agent's pty engine. Call AFTER the stop is recorded."""
    if m.get("pty") and not _wait_pty_engine_gone(cfg, mapping.session_ident(m, name)):
        raise failed(
            f"cct kill: '{name}' is stopped but its pty engine is STILL RUNNING — "
            f"run `cct kill {name}` again before resuming it"
        )


def _kill_lingering(cfg: Config, name: str, *, dry_run: bool) -> int | None:
    """A second `cct kill`: no pane, but the pty engine outlived it. None when there is none."""
    from . import ptyhost

    m = mapping.load_listing(cfg, name) or {}
    ident = mapping.session_ident(m, name) if m.get("pty") else ""
    pid = ptyhost.engine_pid(cfg, ident) if ident else None
    if pid is None:
        return None
    if dry_run:
        print(f"cct kill: would stop the engine of '{name}' still running (pid {pid})")
        return 0
    if holder := ptyhost.holder_pid(cfg, ident):
        _stop_orphan(cfg, name, ident, {"holder_pid": holder})
    # the stop is recorded before the engine is judged, as `_kill_orphan` does: right after a
    # tmux crash this is the only `cct kill`, and `cct recover` must not list it as crashed
    from . import status as status_mod  # local: status imports lifecycle

    status_mod.drop(cfg, name, str(m.get("uuid") or ""))
    _log_killed(cfg, name, m)
    if not _wait_pty_engine_gone(cfg, ident):
        raise failed(f"cct kill: the engine of '{name}' is STILL RUNNING (pid {pid})")
    print(f"cct: the engine of '{name}' is gone", file=sys.stderr)
    return 0


def _orphan_of(cfg: Config, name: str) -> dict[str, Any] | None:
    """The kept-engine record of `name` (its tmux server died, its pty holder lives on), or None."""
    m = mapping.load_listing(cfg, name) or {}
    return ptyholder.orphan_record(cfg, mapping.session_ident(m, name)) if m.get("pty") else None


def engine_alive(cfg: Config, name: str, m: dict[str, Any]) -> bool:
    """A pty holder or engine process of `name` runs, whatever tmux says (it outlives the pane)."""
    from . import ptyhost

    ident = mapping.session_ident(m, name)
    return bool(ptyhost.holder_pid(cfg, ident) or ptyhost.engine_pid(cfg, ident))


def has_writer(cfg: Config, world: World, name: str, m: dict[str, Any]) -> bool:
    """THE live test before a conversation is moved, cut or repointed: a pane OR a kept engine.

    `world.has_live` alone is a question about tmux: after a tmux crash it answers no while the
    engine still holds the conversation open and goes on writing it.
    """
    return world.has_live(name) or engine_alive(cfg, name, m)


def _kill_orphan(cfg: Config, name: str, orphan: dict[str, Any], *, dry_run: bool) -> int:
    """`cct kill` of an ORPHAN: no pane, so the holder is signalled and takes its engine down."""
    if dry_run:
        print(f"cct kill: would stop the orphaned '{name}' (holder pid {orphan['holder_pid']})")
        return 0
    m = mapping.load_listing(cfg, name) or {}
    _stop_orphan(cfg, name, mapping.session_ident(m, name), orphan)  # expected-gone, TERM, wait
    from . import status as status_mod  # local: status imports lifecycle

    status_mod.drop(cfg, name, str(m.get("uuid") or ""))
    _log_killed(cfg, name, m)
    print(
        f"cct: stopped orphaned '{name}' (mapping kept — `cct {name}` resumes it)", file=sys.stderr
    )
    return 0


def kill_exec(cfg: Config, world: World, name: str) -> int:
    """Hidden `_kill-exec`: the detached side of self-kill, so only ever for a mapped session."""
    time.sleep(0.3)
    m = world.mapping(name)
    if not m:  # KILL-06: any caller can run this verb, and here nobody can prove to be the human
        raise failed(f"cct _kill-exec: '{name}' has no cct mapping; not killed")
    uuid = str(m.get("uuid") or "")
    is_grid = name.endswith("-grid")
    try:
        _kill_host(world, name)
        if not is_grid:
            # The same drop `kill` does. Without it a SELF-killed agent kept its status record: its
            # open `Q:` items stayed in `cct inbox --all`, and `cct recover` read the record as
            # "was live before the crash" and revived an agent that had stopped itself on purpose.
            from . import status as status_mod  # local: status imports lifecycle

            status_mod.drop(cfg, name, uuid)
            _log_killed(cfg, name, m)
        _see_engine_gone(cfg, name, m)
    except CctError as e:  # detached: the bus is the only place this can be read
        log_message(
            cfg,
            "cct",
            name,
            m.get("project") or orgs.project_of_cwd(cfg, m.get("cwd", "")),
            "high",
            "kill-failed",
            str(e),
        )
        return e.exit_code
    return 0


def restore(  # noqa: C901, PLR0912, PLR0915 — one loop with the per-member skips, shared with the dry run
    cfg: Config,
    world: World,
    fleet: str | None,
    *,
    tags: list[str] | None = None,
    dry_run: bool = False,
) -> int:
    """Resume every dormant member of a fleet (RSM-03/04) or matching tag(s) (TAG-04).

    Passes NOTHING per member — engine/model/account/fields replay from each
    mapping, so F6 merge-writes are proven on this path.
    """
    from . import mapping as mapping_mod
    from .jsonio import read_json
    from .resolve import SpawnArgs
    from .tags import matches

    members = []
    for n in mapping_mod.all_names(cfg):
        raw = read_json(mapping_mod.path(cfg, n), default="__corrupt__")
        if raw == "__corrupt__":
            # RSM-17 (mirror of FLT-06 for mappings): a corrupt mapping JSON in
            # the fleet is SKIPPED with a warning, the rest still restore.
            print(f"  {n}: corrupt mapping JSON — skipped", file=sys.stderr)
            continue
        m = raw if isinstance(raw, dict) else {}
        if tags:
            if matches(m.get("tags"), tags):
                members.append(n)
        elif m.get("fleet") == fleet:
            members.append(n)
    if not members:
        sel = f"tag(s) {tags}" if tags else f"fleet='{fleet}'"
        raise failed(
            f"cct restore: no mapped members match {sel} "
            f"(spawn with --fleet/--tag, or check the name)"
        )
    up = skipped = 0
    broken: list[str] = []
    from . import panegone  # lazy: only a restore can find a kept dead cell pane

    for n in members:
        # a cell pane kept dead by remain-on-exit is not a live agent
        if not dry_run and world.has_live(n):
            panegone.bury(cfg, world, n)
        if world.has_live(n):
            print(f"  {n}: live — skipped", file=sys.stderr)
            skipped += 1
            continue
        m = mapping_mod.load_listing(cfg, n) or {}
        if not m.get("uuid"):
            print(f"  {n}: no uuid recorded — cannot resume, skipped", file=sys.stderr)
            skipped += 1
            continue
        if dry_run:  # the same skips as the real run, then "would resume"; nothing is launched
            print(f"  {n}: would resume", file=sys.stderr)
            up += 1
            continue
        # ONE MEMBER'S REFUSAL DOES NOT ABORT THE FLEET: create_session raises CctError for a
        # launch it will not make, and that used to stop a 40-member restore at the first bad
        # record with no line naming the members never attempted. Report the member, keep going,
        # refuse at the END with rc 3 (as `switch_fleet` does).
        try:
            create_session(cfg, world, _resume_res(cfg, m, n), SpawnArgs(detach=True))
        except AlreadyUpError:  # a rival wake got there first: up, not a failure
            print(f"  {n}: came up meanwhile — skipped", file=sys.stderr)
            skipped += 1
            continue
        except CctError as e:
            print(f"  {n}: NOT resumed — {e}", file=sys.stderr)
            broken.append(n)
            continue
        registry.heal_from_mapping(cfg, n)  # RSM-16: mapping wins
        up += 1
    sel = f"tag(s) {tags}" if tags else f"fleet '{fleet}'"
    print(
        f"cct restore: {sel} — {up} {'would resume' if dry_run else 'resumed'}, {skipped} skipped"
        + (f", {len(broken)} FAILED ({', '.join(broken)})" if broken else ""),
        file=sys.stderr,
    )
    return EXIT_FAILED if broken else 0
