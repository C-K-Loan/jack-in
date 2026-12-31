"""`cct adopt --self --as <name>`: record the conversation the caller runs in.

Starts nothing, resumes nothing, types nothing. The conversation id comes from the engine's
environment, so it is a claim: it is checked against the engine process above the caller, and
until the first good resume every launch of the name is judged as a first bind (adopt's guard),
plus the claiming process itself.
"""

from __future__ import annotations

import os
import re
import time
from typing import TYPE_CHECKING, Any

from . import adopt, mapping, membership, names, privacy, transcripts
from .errors import failed
from .jsonio import locked
from .tmuxctl import pane_target, sess_target

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

ENV = {"claude": "CLAUDE_CODE_SESSION_ID", "codex": "CODEX_THREAD_ID"}
_UNSUPPORTED = ("opencode", "gemini", "vibe", "qwen", "pi", "goose", "aider", "crush", "agy")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_RESUME_WORDS = ("--resume", "-r", "--session-id", "resume", "fork")
_FRESH_S = 300  # the running turn writes the transcript; an older one is not this turn's


def _boot_id(root: str) -> str:
    try:
        with open(os.path.join(root, "sys/kernel/random/boot_id"), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _start(root: str, pid: int) -> str:
    try:
        with open(os.path.join(root, str(pid), "stat"), encoding="utf-8") as fh:
            return fh.read().rpartition(")")[2].split()[19]
    except (OSError, IndexError):
        return ""


def _lineage(table: dict[int, adopt.Proc], pid: int) -> list[int]:
    """`pid` and its ancestors, nearest first."""
    out: list[int] = []
    while pid in table and pid not in out:
        out.append(pid)
        pid = table[pid][0]
    return out


def _engine_of(argv: list[str]) -> str:
    return next(
        (e for e in (*ENV, *_UNSUPPORTED) if adopt._is_engine(argv, e)),  # noqa: SLF001
        "",
    )


def _is_launcher(parent: list[str], child: list[str]) -> bool:
    """A node/bun shim that runs the engine's own binary with the same arguments."""
    runtime = os.path.basename(parent[0]) in adopt._RUNTIMES  # noqa: SLF001
    tail = child[1:]
    return runtime and len(parent) > len(tail) and parent[len(parent) - len(tail) :] == tail


def _engine_above(table: dict[int, adopt.Proc], pid: int) -> tuple[int, str]:
    """(pid, engine) of the one engine above `pid`; a second one above it refuses."""
    found: list[tuple[int, str]] = []
    last = 0  # the engine process just below, its launcher not counted
    for p in _lineage(table, pid)[1:]:
        argv = table[p][1]
        if "app-server" in argv and any("codex" in os.path.basename(a) for a in argv[:2]):
            raise failed("cct adopt --self: not supported: the caller runs under codex app-server")
        engine = _engine_of(argv)
        if not engine:
            continue
        shim = (
            last
            and table[last][0] == p
            and engine == found[-1][1]
            and _is_launcher(argv, table[last][1])
        )
        if not shim:
            found.append((p, engine))
        last = p
    if not found:
        raise failed("cct adopt --self: no claude or codex process above this command")
    if len(found) > 1:
        raise failed(
            f"cct adopt --self: not supported: {found[0][1]} was started by another engine "
            f"({found[1][1]}), so the conversation here is not this window's"
        )
    if found[0][1] not in ENV:
        raise failed(f"cct adopt --self: not supported: {found[0][1]} gives no session id")
    return found[0]


def _names_another(argv: list[str], uuid: str) -> bool:
    """`uuid` is lower case; any other conversation named on the command line counts."""
    if any(found.lower() != uuid for a in argv for found in _UUID.findall(a)):
        return True
    pairs = list(zip(argv, argv[1:], strict=False))
    joined = (a.partition("=") for a in argv if a.startswith(("--resume=", "--session-id=")))
    pairs += [(flag, value) for flag, _eq, value in joined]
    return any(
        flag in _RESUME_WORDS and value and not value.startswith("-") and value.lower() != uuid
        for flag, value in pairs
    )


def _checked_transcript(cfg: Config, engine: str, uuid: str, cwd: str) -> None:
    """The claimed id has a transcript of the ENGINE's folder, written just now."""
    if engine == "codex":
        jf, own = adopt._codex_rollout_by_uuid(cfg, uuid) or ("", "")  # noqa: SLF001
        here = bool(own) and os.path.realpath(own) == os.path.realpath(cwd)
    else:
        jf = transcripts.find_transcript(cfg, uuid) or ""
        here = bool(jf) and os.path.basename(os.path.dirname(jf)) == transcripts.encode(cwd)
    if not here:
        raise failed(f"cct adopt --self: no transcript of {uuid[:8]} under {cwd}; nothing recorded")
    if time.time() - os.path.getmtime(jf) > _FRESH_S:
        raise failed(
            f"cct adopt --self: the transcript of {uuid[:8]} was not written in the last "
            f"minutes, so it is not the running conversation; nothing recorded"
        )


def _identity(cfg: Config, as_name: str) -> tuple[dict[int, adopt.Proc], int, str, str, str, str]:
    """(table, engine pid, engine, uuid, the engine's folder, /proc root), all checked."""
    cwd = os.getcwd()
    root = adopt._proc_root(cfg, "", cwd)  # noqa: SLF001
    table = adopt._processes(root)  # noqa: SLF001
    pid, engine = _engine_above(table, os.getpid())
    argv, cwd = table[pid][1], table[pid][2] or ""  # the engine's folder: a caller can cd
    uuid = cfg.env.get(ENV[engine], "").lower()
    if not _UUID.fullmatch(uuid) or not cwd:
        raise failed(f"cct adopt --self: not supported: no {ENV[engine]} or engine folder")
    if _names_another(argv, uuid):
        raise failed(
            "cct adopt --self: the engine was started on another conversation; nothing "
            f"recorded. Quit it, then run `cct adopt {uuid} --as {as_name}`."
        )
    _checked_transcript(cfg, engine, uuid, cwd)

    return table, pid, engine, uuid, cwd, root


def _own_session(
    cfg: Config, world: World, table: dict[int, adopt.Proc], pid: int, uuid: str, as_name: str
) -> tuple[str, bool]:
    """(the tmux session the engine has to itself, joined), or ('', False) outside tmux."""
    from . import lifecycle

    current, verdict = lifecycle.self_session_id(cfg, world)
    if verdict == lifecycle.SELF_RESOLVED:
        r = world.tmux.run("list-panes", "-s", "-t", pane_target(current), "-F", "#{pane_pid}")
        panes = [int(x) for x in r.stdout.split()] if r.returncode == 0 else []
        if len(panes) > 1:  # cct types into the active pane, and a kill ends them all
            raise failed(
                "cct adopt --self: this tmux session has more panes; nothing recorded. "
                f"Quit, then run `cct adopt {uuid} --as {as_name}`."
            )
        if not panes or panes[0] not in _lineage(table, pid):
            raise failed("cct adopt --self: the engine does not run in this pane; nothing recorded")
        if world.mapping(current):
            raise failed(f"cct adopt --self: this session is already '{current}'")
    elif verdict != lifecycle.SELF_BARE:
        raise failed(
            "cct adopt --self: cannot tell which session this is; nothing recorded. "
            "A cct agent already has its name (`cct who`)."
        )
    return current, verdict == lifecycle.SELF_RESOLVED


def adopt_self(cfg: Config, world: World, as_name: str, fleet: str = "") -> int:
    """Record the caller's conversation as `as_name`; prints `joined` or `saved`."""
    from . import lifecycle

    as_name = names.validate_spawn_name(
        names.slug(as_name), what="--as name", test_mode=cfg.test_mode
    )
    table, pid, engine, uuid, cwd, root = _identity(cfg, as_name)
    current, joined = _own_session(cfg, world, table, pid, uuid, as_name)

    if not fleet and (privacy.private_fleets(cfg) or privacy.undecided(cfg)):
        raise failed(
            "cct adopt --self: this host has private fleets, and a record without a fleet "
            "would make the conversation's text public; add --fleet <name>"
        )

    cfg.ensure_dirs()
    with locked(os.path.join(cfg.mon_dir, "adopt")):
        if fleet:
            names.validate_name(fleet, what="--fleet value")
            membership.check_agent(
                cfg,
                "cct adopt --self --fleet",
                as_name,
                lifecycle._proven_fleet(cfg),  # noqa: SLF001 - a spawn's rule
                fleet,
            )
        owner = adopt._managed_uuids(cfg).get(uuid)  # noqa: SLF001 - archived ones too
        if owner:
            raise failed(f"cct adopt --self: this conversation is already '{owner}'")
        mapping.refuse_archived(cfg, as_name)
        if world.mapping(as_name) or (world.has_live(as_name) and as_name != current):
            raise failed(f"cct adopt --self: '{as_name}' is taken; pick another --as name")
        claim: dict[str, Any] = {
            "by": "self",  # the id was claimed by the session itself
            "pid": pid,
            "start": _start(root, pid),
            "boot": _boot_id(root),
            "host": cfg.host_label,  # pid and boot id mean nothing elsewhere
        }
        if joined and current != as_name:
            r = world.tmux.run("rename-session", "-t", sess_target(current), as_name)
            if r.returncode != 0:
                raise failed("cct adopt --self: tmux could not rename it; nothing recorded")
        mapping.upsert(cfg, as_name, cwd=cwd, engine=engine, fleet=fleet)
        # ONE write for the id and the claim: never a conversation without its guard
        mapping.set_fields(cfg, as_name, uuid=uuid, claim=claim)

    if not joined:
        print(f"saved: '{as_name}'. Quit this session, then run `cct {as_name}`.")
        return 0
    if current != as_name:
        print(f"the tmux session '{current}' is now '{as_name}'")
    print(f"joined: you are now '{as_name}'.")
    return 0


def refuse_claimant_running(
    cfg: Config, world: World, prev: dict[str, Any], *, quit_it: bool, verb: str
) -> None:
    """Refuse a launch while the process that claimed this conversation may still run.

    A claimant inside a cct session is accounted for (a restart of a joined agent). A reboot
    ends it (another boot id). Another host or unreadable is "cannot tell": only --i-quit-it.
    """
    claim = prev.get("claim") or {}
    cwd = str(prev.get("cwd") or "")
    root = adopt._proc_root(cfg, "", cwd)  # noqa: SLF001
    here = claim.get("host") == cfg.host_label
    boot = _boot_id(root)
    if here and boot and claim.get("boot") and boot != claim["boot"]:
        return
    table = adopt._processes(root)  # noqa: SLF001
    pid = int(claim.get("pid") or 0)
    start = _start(root, pid)
    if here and pid in table and start and start == claim.get("start"):
        managed = adopt._cct_roots(cfg, world)  # noqa: SLF001
        if not adopt._outside_cct(table, pid, managed):  # noqa: SLF001
            return
        raise failed(
            f"{verb}: the {prev.get('engine')} process that saved this conversation (pid {pid}) "
            f"is still running. Quit it first, then run this command again."
        )
    unsure = not (here and boot and claim.get("boot") and table) or (pid in table and not start)
    if unsure and not quit_it:
        raise failed(
            f"{verb}: cannot tell whether the session that saved this conversation has quit. "
            f"If the user says it has, add --i-quit-it."
        )
