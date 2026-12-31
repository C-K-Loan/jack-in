"""`cct uninstall [--apply]`: take cct's own traces off this account. Never deletes user data.

Without --apply it only lists. With it (the human only) every file is moved into, or copied
into before an edit, one folder `~/.cct-removed-<UTC>/`, whose RESTORE.txt is a shell script that
undoes each step; a step's undo is written before the step runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import shlex
import stat
import sys
import time
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from . import adopt, engines, killguard, mapping, privdirs, secretprov
from .config import Config
from .errors import EXIT_BLOCKED, CctError, failed, usage
from .resolve import World

if TYPE_CHECKING:
    from collections.abc import Callable

    Edit = tuple[Path, Callable[[bytes], bytes]]

_STATE_MARKS = ("config", "mon", "ids", "hooks", "outbox", "inbox", "sessions", "bus.log")
_UNIT_DIR = ".config/systemd/user"
_BUSY_NAMES = ("cct", "cct.pyz", "claude")

LISTED = (
    "root's files: /etc/cct-*, the human-proof file, sudoers entries, user lingering",
    "cells and their containers; other users' homes",
    "account folders (~/.claude-*: they hold logins), backups and replicas",
    "folders you trusted in an engine, and crossSessionInbound in Claude Code's settings",
    "shell completion, the marked block in ~/.zshrc, the install skill, tmux helpers beside cct",
)


@dataclass
class Plan:
    """What an uninstall would do."""

    hooks: list[Path] = field(default_factory=list)  # settings files holding cct's hook
    mcp: list[Path] = field(default_factory=list)  # files with an mcpServers entry of this cct
    units: list[Path] = field(default_factory=list)
    conf: list[Path] = field(default_factory=list)  # tmux configs that source cct's keys
    links: list[Path] = field(default_factory=list)
    state: list[Path] = field(default_factory=list)
    program: Path | None = None
    kept: list[str] = field(default_factory=list)  # found, not ours to change


def program_root() -> str:
    """The checkout, or the single file, this cct runs from."""
    return os.path.realpath(Path(__file__).parent.parent)


def _ours(command: str) -> bool:
    real = os.path.realpath(command)
    root = program_root()
    return os.path.basename(command) in ("cct", "cct.pyz") or real.startswith(root + os.sep)


def _config_dir() -> Path | None:
    """The state folder the account's own config names, read as cct itself reads it."""
    value = secretprov.own_env().get("CCT_DIR")
    if not value:
        return None
    if not os.path.isabs(value):
        raise failed(f"cct uninstall: your config's CCT_DIR is not an absolute path: {value}")
    return Path(value)


def _passwd_home() -> str:
    return pwd.getpwuid(os.getuid()).pw_dir


def _config_for(home: str, state: Path) -> Config:
    """A Config from the account alone: nothing of the caller's environment picks a store."""
    keep = ("PATH", "LANG", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "USER", "LOGNAME")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    return Config.from_env({**env, "HOME": home, "CCT_DIR": str(state)})


def _account_config(cfg: Config) -> Config:
    home = _passwd_home()
    if os.path.realpath(cfg.home) != os.path.realpath(home):
        raise failed(f"cct uninstall: HOME is {cfg.home}, this account's home is {home}")
    return _config_for(home, _config_dir() or Path(home) / ".cct")


def _state_dirs(home: Path) -> list[Path]:
    """The folders to move; CctError when one is not safe to move."""
    out = []
    for path in dict.fromkeys(p for p in (home / ".cct", _config_dir()) if p is not None):
        if not os.path.lexists(path):
            continue
        real = os.path.realpath(path)
        if path.is_symlink():
            raise failed(f"cct uninstall: {path} is a link; moving it would leave the data behind")
        if not path.is_absolute() or os.path.commonpath([real, os.path.realpath(home)]) == real:
            raise failed(f"cct uninstall: {path} is your home or above it; not moved")
        if os.path.ismount(path):
            raise failed(f"cct uninstall: {path} is a mount point; not moved")
        if not any(os.path.lexists(path / mark) for mark in _STATE_MARKS):
            raise failed(f"cct uninstall: {path} does not look like cct's state; not moved")
        out.append(path)
    reals = [os.path.realpath(p) for p in out]
    if len(reals) > 1 and os.path.commonpath(reals) in reals:
        raise failed(f"cct uninstall: one state folder lies inside the other: {reals}")
    return out


def _load(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _is_hook(entry: object) -> bool:
    hooks = entry.get("hooks") if isinstance(entry, dict) else None
    return isinstance(hooks, list) and any(
        killguard._SHIM_RE.search(str(h.get("command", "")))  # noqa: SLF001 - cct's marker
        for h in hooks
        if isinstance(h, dict)
    )


def _mcp_entry(data: object) -> object:
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return servers.get("cct") if isinstance(servers, dict) else None


def _find_hooks(plan: Plan, accounts: list[Path]) -> None:
    for settings in (a / "settings.json" for a in accounts):
        data = _load(settings)
        hooks = data.get("hooks") if isinstance(data, dict) else None
        entries = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
        if isinstance(entries, list) and any(_is_hook(e) for e in entries):
            plan.hooks.append(settings)
        elif data is None and settings.is_file():
            raise failed(f"cct uninstall: {settings} cannot be read as JSON; nothing changed")


def _find_mcp(plan: Plan, home: Path, accounts: list[Path]) -> None:
    desktop = home / ".config" / "Claude" / "claude_desktop_config.json"
    for path in (home / ".claude.json", desktop, *(a / ".claude.json" for a in accounts)):
        data = _load(path)
        if data is None and os.path.lexists(path):
            raise failed(f"cct uninstall: {path} cannot be read as JSON; nothing changed")
        entry = _mcp_entry(data)
        if isinstance(entry, dict):
            if _ours(str(entry.get("command", ""))):
                plan.mcp.append(path)
            else:
                plan.kept.append(f"{path}: an MCP server 'cct' that runs something else")


def inventory(cfg: Config) -> Plan:
    """Find cct's traces on this account; changes nothing."""
    home = Path(cfg.home)
    plan = Plan(state=_state_dirs(home))
    named = _config_dir()
    if named and not os.path.lexists(named):
        plan.kept.append(f"{named}: the CCT_DIR your config names does not exist")
    accounts = [home / ".claude", *sorted(home.glob(".claude-*"))]
    _find_hooks(plan, accounts)
    _find_mcp(plan, home, accounts)
    plan.units = [
        p
        for p in sorted((home / _UNIT_DIR).glob("cct-*"))
        if p.suffix in (".service", ".timer") and "cct" in p.read_text(errors="replace")
    ]
    codex = home / ".codex" / "config.toml"
    if codex.is_file() and "[mcp_servers.cct" in codex.read_text(errors="replace"):
        plan.kept.append(f"{codex}: [mcp_servers.cct] (you pasted it there; remove it by hand)")
    for conf in (home / ".tmux.conf", home / ".config" / "tmux" / "tmux.conf"):
        text = conf.read_text(errors="replace") if conf.is_file() else ""
        if any(_keys_line(x, plan.state) for x in text.splitlines()):
            plan.conf.append(conf)
    program = home / ".local" / "bin" / "cct"
    root = program_root()
    for path in sorted((home / ".local" / "bin").glob("*")):
        real = os.path.realpath(path)
        if path.is_symlink() and (real == root or real.startswith(root + os.sep)):
            plan.links.append(path)
    if program.is_file() and not program.is_symlink() and os.path.realpath(program) == root:
        plan.program = program
    else:
        plan.kept.append(f"{root}: the cct this runs from, which stays")
    return plan


def _keys_line(line: str, states: list[Path]) -> bool:
    """The one line cct itself wrote; a user's own `…/tmux-keys.conf` is theirs."""
    return line in {f"source-file -q {state / 'tmux-keys.conf'}" for state in states}


def _without(text: str, spans: list[tuple[int, int]], drop: list[int]) -> str:
    """`text` without the comma-separated members `drop` of `spans`; every other byte stays."""
    for i in sorted(drop, reverse=True):
        a, b = spans[i]
        if i > 0:
            a = spans[i - 1][1]
        elif len(spans) > 1:
            b = spans[1][0]
        text = text[:a] + text[b:]
        spans = spans[:i] if i > 0 else spans[1:]
    return text


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key")
    return out


def _parse(raw: bytes) -> tuple[str, dict[str, Any]]:
    """(text, the object in it); CctError on anything a splice could get wrong."""
    try:
        text = raw.decode("utf-8")
        data = json.loads(text, object_pairs_hook=_no_duplicates)
    except ValueError as e:
        raise failed(f"cct uninstall: a settings file cannot be edited safely ({e})") from e
    if not isinstance(data, dict):
        raise failed("cct uninstall: a settings file does not hold an object")
    return text, data


def _members(text: str, start: int) -> tuple[list[str], list[tuple[int, int]]]:
    """Keys of the object at `start` and each member's (key start, value end), in order."""
    found = killguard._object_spans(text, start)  # noqa: SLF001
    values = found[0] if found else {}
    spans, at = [], killguard._skip_ws(text, start) + 1  # noqa: SLF001
    for _value, end in values.values():
        first = killguard._skip_ws(text, at)  # noqa: SLF001 - where the parser met the key
        spans.append((first, end))
        at = killguard._skip_ws(text, end) + 1  # noqa: SLF001 - past the comma
    return list(values), spans


def _value_start(text: str, start: int, key: str) -> int:
    found = killguard._object_spans(text, start)  # noqa: SLF001
    assert found  # noqa: S101 - the caller saw the key in the parsed data
    return found[0][key][0]


def _checked(after: str, expected: dict[str, Any]) -> bytes:
    """The edited text, only if it parses to exactly the old data minus cct's entry."""
    if json.loads(after) != expected:
        raise failed("cct uninstall: an edit would change more than cct's entry; nothing done")
    return after.encode("utf-8")


def strip_hook(raw: bytes) -> bytes:
    """The settings without cct's PreToolUse entries; CctError when one is mixed with others."""
    text, data = _parse(raw)
    hooks = data.get("hooks")
    entries = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    if not isinstance(entries, list):
        raise failed("cct uninstall: cannot take cct's hook out of a settings file")
    drop = [i for i, entry in enumerate(entries) if _is_hook(entry)]
    if any(len(entries[i]["hooks"]) != 1 for i in drop):
        raise failed("cct uninstall: cct's hook shares an entry; remove it by hand")
    top = killguard._skip_ws(text, 0)  # noqa: SLF001
    at = _value_start(text, _value_start(text, top, "hooks"), "PreToolUse")
    listed = killguard._list_spans(text, at)  # noqa: SLF001
    assert listed  # noqa: S101 - the entries parsed as a list
    after = _without(text, listed[0], drop)
    data["hooks"]["PreToolUse"] = [e for i, e in enumerate(entries) if i not in drop]
    return _checked(after, data)


def strip_mcp(raw: bytes) -> bytes:
    """The config without `mcpServers.cct`."""
    text, data = _parse(raw)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or "cct" not in servers:
        raise failed("cct uninstall: cannot take cct's MCP entry out of a config file")
    top = killguard._skip_ws(text, 0)  # noqa: SLF001
    names, spans = _members(text, _value_start(text, top, "mcpServers"))
    after = _without(text, spans, [names.index("cct")])
    del servers["cct"]
    return _checked(after, data)


def _engine(argv: list[str]) -> str:
    return next(
        (e for e in engines.ENGINES if e != "dummy" and adopt._is_engine(argv, e)),  # noqa: SLF001
        "",
    )


def busy(cfg: Config, states: list[Path]) -> str:
    """Why uninstall must not run now ('' = nothing runs that reads or writes what moves)."""
    for state in states:
        own = _config_for(cfg.home, state)
        world = World(own)
        for name in cfg_names(own):
            if world.has_live(name):
                return f"the agent '{name}' is running (cct kill {name})"
    table = adopt._processes(adopt._PROC)  # noqa: SLF001
    if not table:
        return "the processes cannot be listed"
    mine: set[int] = set()
    pid = os.getpid()
    while pid in table and pid not in mine:
        mine.add(pid)
        engine = _engine(table[pid][1])
        if engine:  # a `!` command: that engine rewrites its own config
            return f"you run this from inside {engine} (pid {pid}); use your own shell"
        pid = table[pid][0]
    for pid, (_ppid, argv, _cwd) in sorted(table.items()):
        if pid in mine:
            continue
        engine = _engine(argv)
        if engine:
            return f"process {pid} ({engine}) is running; quit it first"
        for i, arg in enumerate(argv[:4]):
            base = os.path.basename(arg)
            module = i and argv[i - 1] == "-m" and arg.split(".")[0] == "cct"
            if base in _BUSY_NAMES or base.startswith("cct-") or module or "/dash/app.py" in arg:
                return f"process {pid} ({base}) is running; stop it first"
    return ""


def cfg_names(cfg: Config) -> list[str]:
    """Every agent name on record."""
    return sorted(mapping.load_all_listing(cfg))


def _human(cfg: Config) -> None:
    from . import isolation

    who = isolation._not_human(cfg)  # noqa: SLF001 - the one shared human check
    isolation._audit(  # noqa: SLF001 - the one shared audit file
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": cfg.home,
            "verb": "uninstall",
            **isolation.who_fields(who),
            "verdict": "refused" if who else "ok",
        },
    )
    if who:
        raise CctError(f"cct uninstall: refused: only the human may apply it ({who})", EXIT_BLOCKED)


_RESTORE_HEAD = """# sh RESTORE.txt puts every step back; the newest step is first
set -e
edited() {  # copy, file, sha256 of what the uninstall wrote, where a later version goes
  if [ -e "$2" ] && ! cmp -s "$1" "$2" && [ "$(sha256sum < "$2" | cut -d' ' -f1)" != "$3" ]; then
    to="$4"
    n=0
    while [ -e "$to" ]; do n=$((n + 1)); to="$4.$n"; done  # never over an earlier one
    cp -p "$2" "$to"
    echo "$2 was changed after the uninstall; that version is kept in $to"
  fi
  (umask 077; cat "$1" > "$2")
}
back() {  # what was moved, where it was
  if [ -e "$1" ] || [ -L "$1" ]; then
    if [ -e "$2" ] || [ -L "$2" ]; then
      echo "stopped: $2 exists again. Move it aside, then run this script again." >&2
      exit 1
    fi
    mv "$1" "$2"
  fi
}
linked() {  # where the link pointed, where it was
  if [ -L "$2" ]; then return 0; fi
  if [ -e "$2" ]; then echo "stopped: $2 exists again, the link is not made" >&2; exit 1; fi
  ln -s "$1" "$2"
}
"""


class Aside:
    """The one folder everything goes to, and its RESTORE.txt (newest undo first)."""

    def __init__(self, home: Path) -> None:
        """Make the folder (0700) and an empty script."""
        self.root = home / f".cct-removed-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
        if os.path.lexists(self.root):
            raise failed(f"cct uninstall: {self.root} exists; try again in a second")
        privdirs.makedirs(str(self.root), 0o700)
        for name in ("state", "edited", "units", "program", "replaced"):
            privdirs.makedirs(str(self.root / name), 0o700)
        self.undo: list[str] = []
        self.count = 0
        self.save()

    def save(self) -> None:
        """Write RESTORE.txt as it stands."""
        head = _RESTORE_HEAD
        tmp = self.root / "RESTORE.tmp"
        tmp.write_text(head + "".join(f"{c}\n" for c in reversed(self.undo)), encoding="utf-8")
        tmp.replace(self.root / "RESTORE.txt")

    def note(self, command: str) -> None:
        """Keep the undo of the step about to run."""
        self.undo.append(command)
        self.save()

    def move(self, path: Path, into: str) -> Path:
        """Move `path` into the folder `into`."""
        self.count += 1
        dest = self.root / into / f"{self.count}-{path.name}"
        q, d = shlex.quote(str(path)), shlex.quote(str(dest))
        self.note(f"back {d} {q}")
        os.rename(path, dest)  # one filesystem only: never copy and delete
        return dest

    def unlink_link(self, path: Path) -> None:
        """Remove a link; its undo makes it again."""
        q, to = shlex.quote(str(path)), shlex.quote(os.readlink(path))
        self.note(f"linked {to} {q}")
        path.unlink()

    def edit(self, path: Path, change: Callable[[bytes], bytes]) -> None:
        """Rewrite `path` (through a link) as change(bytes), with a 0600 copy kept first."""
        real = Path(os.path.realpath(path))
        before = real.read_bytes()
        after = change(before)
        self.count += 1
        copy = self.root / "edited" / f"{self.count}-{real.name}"
        with os.fdopen(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
            fh.write(before)
        later = self.root / "replaced" / copy.name
        words = [str(copy), str(real), hashlib.sha256(after).hexdigest(), str(later)]
        self.note(f"edited {shlex.join(words)}")
        mode = stat.S_IMODE(real.stat().st_mode)
        tmp = real.with_name(real.name + ".cct-uninstall")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
            fh.write(after)
            os.fchmod(fh.fileno(), mode)
        if real.read_bytes() != before:
            tmp.unlink()
            raise failed(f"cct uninstall: {real} changed while it was read; run it again")
        tmp.replace(real)


def _drop_lines(drop: set[str], raw: bytes) -> bytes:
    lines = raw.decode("utf-8", "surrogateescape").splitlines(keepends=True)
    kept = [x for x in lines if x.rstrip("\n") not in drop]
    return "".join(kept).encode("utf-8", "surrogateescape")


def _by_hand(command: str) -> str:
    """A unit manager that says no must not stop the rest of the restore."""
    return f"{command} || echo {shlex.quote('run by hand: ' + command)}"


def _move_units(cfg: Config, aside: Aside, units: list[Path]) -> None:
    """Disable and move the unit files and their `.d` folders; the undo enables what was on."""
    from .outboxtimer import _systemctl

    if not units:
        return
    names = [p.name for p in units]
    on = [  # is-enabled says 0 for "static" too: only [Install] can have been enabled
        u.name
        for u in units
        if "[Install]" in u.read_text(errors="replace")
        and _systemctl(cfg, "is-enabled", "-q", u.name) == 0
    ]
    if on:  # noted first = run last by RESTORE.txt, after the files are back
        aside.note(_by_hand(f"systemctl --user enable --now {shlex.join(on)}"))
    aside.note(_by_hand("systemctl --user daemon-reload"))
    if _systemctl(cfg, "disable", "--now", *names) != 0:
        raise failed(f"cct uninstall: systemctl could not disable {shlex.join(names)}")
    for unit in units:
        aside.move(unit, "units")
        dropins = unit.with_name(unit.name + ".d")
        if os.path.lexists(dropins):
            aside.move(dropins, "units")
    _systemctl(cfg, "daemon-reload")


def _one_disk(home: Path, plan: Plan) -> None:
    """A rename cannot cross file systems: find that out before the first step."""
    here = os.lstat(home).st_dev
    dropins = [u.with_name(u.name + ".d") for u in plan.units]
    moved = [*plan.state, *plan.units, *dropins, *([plan.program] if plan.program else [])]
    for path in moved:
        if os.path.lexists(path) and os.lstat(path).st_dev != here:
            raise failed(
                f"cct uninstall: {path} is on another disk than your home, so it cannot be "
                "moved aside; nothing changed. Move it by hand."
            )


def _steps(cfg: Config, aside: Aside, plan: Plan, edits: list[Edit]) -> None:
    for path, strip in edits:
        aside.edit(path, strip)
    _move_units(cfg, aside, plan.units)
    lines = {f"source-file -q {state / 'tmux-keys.conf'}" for state in plan.state}
    for conf in plan.conf:
        aside.edit(conf, partial(_drop_lines, lines))
    for link in plan.links:
        aside.unlink_link(link)
    why = busy(cfg, plan.state)  # again, right before the state goes
    if why:
        raise failed(f"cct uninstall: {why}; stopped before the state folder")
    for state in plan.state:
        aside.move(state, "state")
    if plan.program:
        aside.move(plan.program, "program")


def apply(cfg: Config, plan: Plan, out: TextIO) -> Path:
    """Run the plan into a new aside folder and return it."""
    why = busy(cfg, plan.state)
    if why:
        stop = shlex.join(u.name for u in plan.units)
        hint = f" If a cct service runs it: systemctl --user stop {stop}" if stop else ""
        raise failed(f"cct uninstall: {why}; nothing changed.{hint}")
    # judged before anything moves: an entry that cannot come out leaves the script it runs
    edits: list[Edit] = [(p, strip_hook) for p in plan.hooks]
    edits += [(p, strip_mcp) for p in plan.mcp]
    for path, strip in edits:
        strip(path.read_bytes())
    _one_disk(Path(cfg.home), plan)
    aside = Aside(Path(cfg.home))
    print(f"everything goes to {aside.root}", file=out)
    try:
        _steps(cfg, aside, plan, edits)
    except (OSError, CctError) as e:
        undo = f"sh {shlex.quote(str(aside.root / 'RESTORE.txt'))}"
        raise failed(f"{e}\nPart is done. To undo it: {undo}") from e
    return aside.root


def show(plan: Plan, out: TextIO) -> None:
    """Print the plan, then what is only listed."""
    rows = [
        *(f"edit    {p}: remove cct's kill-guard hook" for p in plan.hooks),
        *(f"edit    {p}: remove the MCP server 'cct'" for p in plan.mcp),
        *(f"move    {p} (disabled first)" for p in plan.units),
        *(f"edit    {p}: remove the line that sources cct's keys" for p in plan.conf),
        *(f"unlink  {p} -> {os.readlink(p)}" for p in plan.links),
        *(f"move    {p} (your agents, chats and records: kept)" for p in plan.state),
        *([f"move    {plan.program}"] if plan.program else []),
    ]
    print("\n".join(rows) or "nothing of cct's to remove", file=out)
    for line in (*plan.kept, *LISTED):
        print(f"kept    {line}", file=out)


def command(cfg: Config, argv: list[str], out: TextIO | None = None) -> int:
    """`cct uninstall [--apply]`."""
    out = sys.stdout if out is None else out
    if argv not in ([], ["--apply"]):
        raise usage("cct: usage: cct uninstall [--apply]")
    own = _account_config(cfg)
    plan = inventory(own)
    show(plan, out)
    if not argv:
        print("nothing changed. Apply with: cct uninstall --apply", file=out)
        return 0
    if not any((plan.hooks, plan.mcp, plan.units, plan.conf, plan.links, plan.state, plan.program)):
        return 0  # before the audit line: it would make a new ~/.cct
    _human(own)
    root = apply(own, plan, out)
    print(f"done. To undo: sh {root}/RESTORE.txt", file=out)
    return 0
