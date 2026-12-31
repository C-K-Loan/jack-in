"""Per-agent engine flags (`cct engine-args`), re-applied whenever the conversation is resumed.

A CLOSED list with ONE entry: claude's `--remote-control[=<name>]`. It is a grant of INPUT, not
only of viewing: any Claude session signed in to the same account with Remote Control connected
can list such a session and send it text, beside cct (no sender proof, no bus row, no private
wall). So only the human sets it, and it holds only for the login, host and privacy state the
human saw: a launch that differs leaves it out and says so.

The mapping rider `engine_args` is {flag, account, host, private}. Its flag is parsed again at
every launch, so a hand-edited record puts nothing else into the engine's argv.
"""

from __future__ import annotations

import socket
import sys
import time
from typing import TYPE_CHECKING, Any, TextIO

from . import mapping, names
from .errors import EXIT_BLOCKED, EXIT_OK, CctError, failed, usage

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

KEY = "engine_args"
FLAG = "--remote-control"
MARK = "remote-control"
_USAGE = "cct: usage: cct engine-args <name> [--set --remote-control[=<name>] | --clear]"


def parse(value: str) -> str:
    """`value` if it is an allowed flag, else a refusal."""
    flag, eq, name = value.partition("=")
    if flag != FLAG:
        raise usage(f"cct: engine flag {value!r} is not allowed (only {FLAG}[=<name>])")
    if eq:
        names.validate_name(name, what=f"{FLAG} name")
    return value


def record(m: dict[str, Any] | None) -> dict[str, Any]:
    """The stored setting of the mapping `m`, or {}."""
    got = (m or {}).get(KEY)
    return got if isinstance(got, dict) and isinstance(got.get("flag"), str) else {}


def suffix(m: dict[str, Any] | None) -> str:
    """The same mark for a `cct ls` text row ('' for every other agent: its row is unchanged)."""
    return f"  [{MARK}]" if record(m) else ""


def field(m: dict[str, Any] | None) -> dict[str, str]:
    """The `cct ls --json` field, only on an agent that has one."""
    return {KEY: record(m)["flag"]} if record(m) else {}


def _login(account: str) -> str:
    from .accounts import canonical

    return canonical(account) or "a"


def _private(cfg: Config, name: str, fleet: str) -> bool:
    from . import privacy

    return privacy.is_private(cfg, name) or privacy.is_private_fleet(cfg, fleet)


def _in_cell(cfg: Config, fleet: str, cwd: str) -> bool:
    from . import containerrunner, sandboxmodel

    view, org = containerrunner.launch_view(cfg, fleet, cwd, strict=False)
    return bool(org) and (
        containerrunner.effective(view, org, fleet) == "container"
        or sandboxmodel.cell_applies(view, org, fleet)
    )


def _unfit(cfg: Config, engine: str, fleet: str, cwd: str) -> str:
    """Why no launch like this may carry an engine flag ('' = it may)."""
    if engine != "claude":
        return f"{FLAG} is a claude flag and this agent runs {engine}"
    if _in_cell(cfg, fleet, cwd):
        return "a cell agent never gets Remote Control"
    return ""


def grant(
    cfg: Config, value: str, *, name: str, engine: str, fleet: str, cwd: str, account: str
) -> dict[str, Any]:
    """The record for `value` on this agent; refused unless the human asks and it fits."""
    from . import isolation

    value = parse(value)
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    why = f"only the human may set engine flags ({who})" if who else _unfit(cfg, engine, fleet, cwd)
    rec = {
        "flag": value,
        "account": _login(account),
        "host": socket.gethostname(),
        "private": _private(cfg, name, fleet),
    }
    _log(cfg, name, rec, who, why)
    if why:
        raise CctError(f"cct engine-args: refused for '{name}': {why}", EXIT_BLOCKED)
    isolation.warn_unproven(f"engine flag {value} for agent {name}")
    return rec


def launch(
    cfg: Config,
    rec: dict[str, Any],
    *,
    name: str,
    engine: str,
    fleet: str,
    cwd: str,
    account: str,
) -> list[str]:
    """The argv words this launch adds for the stored record `rec` (none, with a reason said)."""
    if not rec:
        return []
    try:
        value = parse(rec["flag"])
        why = _unfit(cfg, engine, fleet, cwd)
    except CctError as e:
        why = str(e)
    if not why and _private(cfg, name, fleet) and rec.get("private") is not True:
        why = "the agent is private now and the flag was set while it was not"
    if not why and rec.get("account") != _login(account):
        why = f"it was set for account '{rec.get('account')}', not '{_login(account)}'"
    if not why and rec.get("host") != socket.gethostname():
        why = f"it was set on host '{rec.get('host')}'"
    if why:
        print(
            f"cct: '{name}' starts WITHOUT {FLAG}: {why}. The human sets it again with "
            f"`cct engine-args {name} --set {FLAG}`.",
            file=sys.stderr,
        )
        return []
    # ONE word and always named: a bare flag would take the next word of the argv as its name
    return [f"{FLAG}={value.partition('=')[2] or name}"]


def _log(cfg: Config, name: str, rec: dict[str, Any], who: str, why: str) -> None:
    """One audit row for every attempt, one bus row for every change."""
    from . import bus, isolation

    what = rec.get("flag") or "cleared"
    isolation._audit(  # noqa: SLF001 -- the one audit file of the human-gated verbs
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": f"agent {name}",
            "verb": "engine-args",
            "to": what,
            **isolation.who_fields(who),
            "verdict": "refused" if why else "ok",
        },
    )
    if not why:
        by = isolation.who_fields(who)["by"]
        bus.log_message(cfg, by, name, "global", "normal", "engine-args", f"engine flag: {what}")


def recorded(
    cfg: Config, name: str, m: dict[str, Any], *, new: bool, granted: dict[str, Any] | None
) -> dict[str, Any]:
    """The mapping after a launch: a `new` conversation loses the old flag, `granted` is stored."""
    if new:
        m = forget(cfg, name, m)
    if granted:
        m = mapping.set_fields(cfg, name, journal_op="role", engine_args=granted)
    return m


def forget(cfg: Config, name: str, m: dict[str, Any]) -> dict[str, Any]:
    """A NEW conversation takes over the name: the human allowed the old one, not this."""
    if not record(m):
        return m
    print(f"cct: '{name}' starts a new conversation; its {FLAG} is dropped", file=sys.stderr)
    return mapping.set_fields(cfg, name, journal_op="role", engine_args={})


def command(cfg: Config, world: World, argv: list[str], out: TextIO) -> int:
    """`cct engine-args <name> [--set F | --clear]`: show, set or clear."""
    if not argv or argv[0].startswith("-") or ":" in argv[0]:
        raise usage(_USAGE)
    name, rest = names.slug(argv[0]), argv[1:]
    if not (rest in ([], ["--clear"]) or (len(rest) == 2 and rest[0] == "--set")):
        raise usage(_USAGE)
    m = mapping.load(cfg, name)
    if not m:
        raise failed(f"cct engine-args: no mapping for '{name}' (is it a cct session?)")
    if not rest:
        print(record(m).get("flag") or "(none)", file=out)
        return EXIT_OK
    if rest == ["--clear"]:
        _clear(cfg, name)
        rec: dict[str, Any] = {}
    else:
        rec = grant(
            cfg,
            rest[1],
            name=name,
            engine=str(m.get("engine") or "claude"),
            fleet=str(m.get("fleet") or ""),
            cwd=str(m.get("cwd") or ""),
            account=str(m.get("account") or "default"),
        )
    mapping.set_fields(cfg, name, journal_op="role", engine_args=rec)
    later = " (works from its next restart on; nothing is restarted)" * world.has_live(name)
    print(f"cct engine-args: {name}: {rec.get('flag') or '(none)'}{later}", file=out)
    return EXIT_OK


def _clear(cfg: Config, name: str) -> None:
    from . import isolation

    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    why = f"only the human may change engine flags ({who})" if who else ""
    _log(cfg, name, {}, who, why)
    if why:
        raise CctError(f"cct engine-args: refused for '{name}': {why}", EXIT_BLOCKED)
