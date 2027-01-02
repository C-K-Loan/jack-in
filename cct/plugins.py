"""Plugin loader (PLG-01, slice 1): CCT_PLUGINS -> allowlisted dirs -> register(api).

A plugin is a directory with an ``__init__.py`` exposing a ``PLUGIN`` manifest dict
and a ``register(api)`` function (docs/PLUGINS.md is the interface contract). Discovery
is ONE knob, auditable in the profile: ``CCT_PLUGINS``, a comma list, default EMPTY —
an empty or absent list loads nothing and changes nothing. Each named plugin is looked
up in EXACTLY two allowlisted places, and nowhere else:

  1. ``<CCT_DIR>/plugins/<name>/``  — the host's installed plugins
  2. ``<repo>/plugins/<name>/``     — this checkout's dev plugins

The security plugins (``SECURITY_PLUGINS``) are looked up in 2 only, and refused if 1 has one too
(a ``cct.pyz`` has no 2, so there they load from 1).

Nothing else is ever imported: a plugin gets the same trust as core code (it sees
every send, spawn and status), so the set of places it can load from stays this
small and this visible. A name with no plugin in those dirs, or a name with a path
in it, is skipped with one stderr warning (one typo must not take every cct command
down); a plugin that is there but broken, or a symlink that escapes, is refused.

A plugin that is PRESENT but not in CCT_PLUGINS is disabled, yet its declared verbs
still answer a loud "needs plugin X (set CCT_PLUGINS)" instead of falling through to
spawn: the manifest is read STATICALLY (ast, no import) so a disabled plugin's code
never runs.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.machinery
import importlib.util
import json
import os
import re
import stat
import sys
from ast import literal_eval as _literal  # aliased: snd-11 refuses bare eval call sites
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import config as config_mod
from . import hooks, pluginmanifest
from .errors import EXIT_BLOCKED, EXIT_USAGE, CctError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import TextIO

    from .commands import Command
    from .config import Config

    # A handler has the core contract: handler(cfg, argv-after-the-verb) -> exit code.
    Handler = Callable[["Config", list[str]], int]
    # A doctor sub-check: fn(cfg, out) -> exit code, printed to `out` (DEVICES-PLUGIN).
    DoctorCheck = Callable[["Config", "TextIO"], int]


__all__ = [
    "DOCTOR_CHECKS",
    "SERVICES",
    "SUBCOMMANDS",
    "allowlist",
    "command",
    "disabled_verb_hint",
    "doctor_rows",
    "load",
    "placed",
    "read_manifest",
    "require",
    "settings_env",
]

# Sub-checks plugins register for `cct doctor <name>` (the devices plugin's hid-lockdown is
# the first). Core's own `tmux-cgroup` is NOT here: it is dispatched in initcmd directly.
# Module state like the hooks registry: process-wide, the loader is the only writer.
DOCTOR_CHECKS: dict[str, DoctorCheck] = {}
# Sub-verbs of a CORE verb that a plugin serves (`cct sandbox-model box-proxy`): keyed
# "verb sub". The set of seams is fixed here, so a plugin cannot take over any other word.
SUBCOMMANDS: dict[str, Handler] = {}
_SEAMS = frozenset(
    f"sandbox-model {s}"
    for s in (
        "box-proxy",
        "box-proxy-unit",
        "box-allow",
        "brief",
        "template",
        "claude-proxy",
        "claude-key",
        "claude-unit",
    )
)
# What core CALLS a plugin for (not a CLI word): name -> the object a LOADED plugin handed in.
# `require` is the one reader, so an asked-for but absent plugin can never look present.
SERVICES: dict[str, Any] = {}
_SERVICE_SEAMS = frozenset({"fetch"})  # also the name of the plugin that serves it
_DOCTOR_CORE = frozenset({"tmux-cgroup"})  # a plugin check may never shadow a core one
_CHECK_NAME = re.compile(r"^[a-z][a-z0-9-]*$")

# A plugin name is ONE plain path segment: letters/digits/dash/underscore only, no
# separator or dot. This is the allowlist's other half — "<base>/<name>" cannot
# escape its base, so CCT_PLUGINS="../evil" is a refused NAME, not a loaded path.
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

# The second allowlisted dir: the repo this cct package lives in (dev-checkout
# plugins). A module attribute so tests can point it at a sandbox; the shipped
# zipapp has no such dir and the lookup just misses.
_REPO_PLUGINS = Path(__file__).resolve().parent.parent / "plugins"

# Plugins that hold a security boundary load from this checkout ONLY. A same-named entry under
# <CCT_DIR>/plugins is refused: never picked over the reviewed code and never silently ignored.
SECURITY_PLUGINS = frozenset({"calls", "cellclaude", "cells", "fetch", "devices", "sbie"})

# Plugins already registered in THIS process (load is idempotent: a second load of
# the same name reuses the import and skips register, so nothing is added twice).
_loaded: set[str] = set()

# Enabled plugins that are there but refused (bad manifest, missing hard requirement): why.
_refused: dict[str, str] = {}

# CCT_PLUGIN_* key -> the plugin that registered it. Two names can share a prefix (`a` with key
# B_X and `a_b` with key X, or `a-b` and `a_b`), so the prefix alone does not decide the owner.
_key_owner: dict[str, str] = {}

# CCT_PLUGINS names already warned about as skipped: one warning per name per process.
_warned: set[str] = set()


def allowlist(cfg: Config) -> tuple[Path, Path]:
    """The only two dirs a plugin may load from (see the module docstring)."""
    return (Path(cfg.cct_dir) / "plugins", _REPO_PLUGINS)


def enabled_names(cfg: Config) -> list[str]:
    """CCT_PLUGINS split into plain names; empty/unset -> [] (nothing loads).

    A malformed name (a path in it) is warned about on stderr and left out. A name in
    this list is only ASKED for: whether it loaded is what ``load()`` did, not this.
    """
    out: list[str] = []
    for part in str(cfg.env.get("CCT_PLUGINS", "")).split(","):
        name = part.strip()
        if not name:
            continue
        if _NAME_RE.fullmatch(name):
            out.append(name)
        else:
            _warn_skipped(
                cfg,
                name,
                "is not a plain name (letters, digits, - and _ only)",
                "fix or remove that name in CCT_PLUGINS",
            )
    return out


def _searched(cfg: Config) -> str:
    return ", ".join(str(b) for b in allowlist(cfg))


def _warn_skipped(cfg: Config, name: str, why: str, fix: str) -> None:
    """One stderr line per name per process; stdout and the exit code stay the command's."""
    if name in _warned:
        return
    _warned.add(name)
    with contextlib.suppress(OSError, ValueError):  # a closed stderr never fails the command
        print(
            f"cct: WARNING: plugin {name!r} (CCT_PLUGINS) {why}; skipped. Plugin dirs: "
            f"{_searched(cfg)}. Fix: {fix}.",
            file=sys.stderr,
        )


def _realpath(p: Path) -> str:
    """os.path.realpath, spelled once: the allowlist checks below resolve EVERY hop."""
    return os.path.realpath(str(p))


def _contained(base: Path, name: str) -> Path | None:
    """The plugin dir iff its REAL path — and its __init__.py's — stay under the base.

    A symlinked ``<base>/<name>`` (or a symlinked ``__init__.py``) whose target
    lives anywhere else would load code from outside the allowlist while every
    audit shows it "inside": ``is_file()`` follows links, so containment has to be
    checked on the RESOLVED paths. The dir must resolve to a direct child of the
    resolved base; the ``__init__.py`` must resolve to a file under the resolved
    dir. A link that stays inside (a sibling plugin dir) is not an escape.

    Returns the UNRESOLVED dir (the ordinary layout; the loader reads files
    through it) or None when the entry is absent — an ESCAPE raises, via
    ``_find_dir``/``_plugin_dirs`` callers that want it loud or silent.
    """
    d = base / name
    if not (d / "__init__.py").is_file():
        return None
    real_base = _realpath(base)
    real_dir = _realpath(d)
    if not real_dir.startswith(real_base + os.sep):
        raise CctError(
            f"cct: plugin '{name}' at {d} resolves to {real_dir} — OUTSIDE the allowlisted "
            f"plugin dir {real_base} (a symlink that leaves the allowlist is refused, "
            f"not loaded from its target)",
            EXIT_USAGE,
        )
    real_init = _realpath(d / "__init__.py")
    if not real_init.startswith(real_dir + os.sep):
        raise CctError(
            f"cct: plugin '{name}': its __init__.py resolves to {real_init} — outside the "
            f"plugin dir {real_dir} (a symlinked entry file is refused, not loaded)",
            EXIT_USAGE,
        )
    return d


def _link_stays(link: str, root: str) -> bool:
    """True when a relative link reaches its target without ever leaving `root`, step by step.

    Where it ENDS is not enough: a path out and back runs through folders nothing has checked.
    """
    target = os.readlink(link)
    cur = os.path.realpath(os.path.dirname(link))
    for part in target.split(os.sep):
        cur = os.path.realpath(os.path.join(cur, part))
        if cur != root and not cur.startswith(root + os.sep):
            return False
    return not os.path.isabs(target)


def _require_private(base: Path, plugin_dir: Path) -> None:
    """REFUSE an installed plugin that another user could change, before any of it is imported.

    `plugin_dir` is the REAL path, the one imported. It, everything in it, <CCT_DIR> and its
    plugins/ (never a link) must belong to this user or root with no group or world write; no
    link inside may leave the folder; the folders above the real <CCT_DIR> follow ssh's rule
    (a sticky one may be writable). An ACL write grant shows in the group bits. It is no
    defence against another process of this user.
    """
    root = str(plugin_dir)

    def refuse(path: str, why: str) -> CctError:
        chmod = "chmod -R go-w" if path == root or path.startswith(root + os.sep) else "chmod go-w"
        return CctError(
            f"cct: plugin '{plugin_dir.name}' is not loaded: {path} {why}. Code cct runs must be "
            f"private to you: make it yours and `{chmod} {path}`; refusing.",
            EXIT_USAGE,
        )

    if base.is_symlink():
        raise refuse(str(base), "is a link (make it a real folder)")
    cct_dir = _realpath(base.parent)
    own = (cct_dir, str(base))
    above = tuple(str(p) for p in Path(cct_dir).parents)
    todo = [root, *own, *above]
    seen: set[tuple[int, int]] = set()  # folders already listed, so a link loop ends
    while todo:
        path = todo.pop()
        try:
            inside = path.startswith(root + os.sep)
            if inside and os.path.islink(path) and not _link_stays(path, root):
                raise refuse(path, "is a link that leaves the plugin folder (or is absolute)")
            st = os.stat(path)
            if st.st_uid not in (os.geteuid(), 0):
                raise refuse(path, f"belongs to uid {st.st_uid}")
            if st.st_mode & 0o022 and not (path in above and st.st_mode & stat.S_ISVTX):
                raise refuse(path, f"is group or world writable ({stat.S_IMODE(st.st_mode):o})")
            key = (st.st_dev, st.st_ino)
            if (inside or path == root) and stat.S_ISDIR(st.st_mode) and key not in seen:
                seen.add(key)
                todo.extend(e.path for e in os.scandir(path))
        except OSError as e:
            raise refuse(path, f"cannot be checked ({e.strerror})") from e


def _bases(name: str, allow: tuple[Path, Path]) -> tuple[Path, ...]:
    """The dirs `name` may load from; REFUSES a security plugin with a copy in <CCT_DIR>/plugins."""
    host, repo = allow
    # casefold: a case-blind filesystem. A `cct.pyz` (its parent here is the archive FILE) carries
    # no plugin code, so the installed copy is the only one there and nothing can be shadowed.
    if name.casefold() not in SECURITY_PLUGINS or repo.parent.is_file():
        return allow
    if os.path.lexists(host / name):  # any entry: a dir, a link, a dangling link
        raise CctError(
            f"cct: plugin '{name}' is a security plugin and loads only from {repo / name}, but "
            f"{host / name} also exists. Move or delete that copy; refusing to pick one.",
            EXIT_USAGE,
        )
    return (repo,)


def load_dirs(cfg: Config, name: str) -> list[Path]:
    """Where plugin `name` may be installed: a security plugin only in the repo (`_bases`)."""
    return [base / name for base in _bases(name, allowlist(cfg))]


def _find_dir(name: str, allow: tuple[Path, Path]) -> Path | None:
    """The first allowlisted base holding <base>/<name>/__init__.py, else None.

    Loud on a symlink escape (containment is part of the allowlist, so the refusal
    must name it), silent on a plain miss (the caller says "not found").
    """
    for base in _bases(name, allow):
        if (base / name / "__init__.py").is_file():
            found = _contained(base, name)  # raises when the entry escapes the base
            if found is not None and base != _REPO_PLUGINS:
                # import by the checked path: no link above it can redirect the import later
                found = Path(_realpath(found))
                _require_private(base, found)
                # a __pycache__ written under umask 002 would fail this check the next time
                sys.dont_write_bytecode = True
            return found
    return None


def read_manifest(plugin_dir: Path) -> dict[str, Any]:
    """Read the PLUGIN manifest WITHOUT importing the plugin (ast, literals only).

    A disabled plugin's declared verbs must be known without running its code, so
    the manifest is extracted statically; a non-literal value is a loud refusal,
    not a best-effort guess. Every failure is a CctError, so a caller that scans
    DISABLED plugins can skip a half-written one.
    """
    try:
        raw = pluginmanifest._read(str(plugin_dir / "__init__.py"))  # noqa: SLF001 -- the bounded reader
        tree = ast.parse(raw.decode("utf-8"))
    except (OSError, SyntaxError, ValueError, RecursionError, MemoryError) as e:
        # ValueError: not UTF-8, a NUL byte, too big, not a regular file; the last two: nested
        # too deep for the parser
        raise CctError(
            f"cct: plugin at '{plugin_dir.name}': __init__.py cannot be read as Python: {e}",
            EXIT_USAGE,
        ) from e
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "PLUGIN" for t in node.targets
        ):
            try:
                man = _literal(node.value)
            except (ValueError, TypeError) as e:
                raise CctError(
                    f"cct: plugin at '{plugin_dir.name}': the PLUGIN manifest must be a "
                    f"plain dict literal (unimportable value: {e})",
                    EXIT_USAGE,
                ) from e
            if not isinstance(man, dict) or "name" not in man or "version" not in man:
                raise CctError(
                    f"cct: plugin at '{plugin_dir.name}': the PLUGIN manifest must be a "
                    f"dict with at least 'name' and 'version'",
                    EXIT_USAGE,
                )
            bad = _bad_field(man)
            if bad:
                raise CctError(
                    f"cct: plugin at '{plugin_dir.name}': PLUGIN field {bad}", EXIT_USAGE
                )
            return man
    raise CctError(
        f"cct: plugin at '{plugin_dir.name}': no PLUGIN manifest — plugins/<name>/__init__.py "
        f"must define PLUGIN = {{'name': ..., 'version': ...}} (see docs/PLUGINS.md)",
        EXIT_USAGE,
    )


def _bad_field(man: dict[str, Any]) -> str:
    """What is wrong with the lists the loader enforces, or ''."""
    for field in ("verbs", "hooks", "doctor", "subcommands", "services"):
        value = man.get(field, [])
        if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
            return f"'{field}' must be a list of strings"
    rows = man.get("keys", [])
    if not isinstance(rows, (list, tuple)) or not all(
        isinstance(r, (list, tuple)) and len(r) == 3 and all(isinstance(v, str) for v in r)
        for r in rows
    ):
        return "'keys' must be a list of (name, tier, doc) strings"
    return ""


def _plugin_dirs(base: Path) -> list[Path]:
    """Every plugin dir under one allowlisted base (skips unreadable/odd entries).

    ``_contained`` does the filtering: no ``__init__.py`` -> skipped, a symlink
    that escapes the base -> skipped too (a disabled plugin's hint must not come
    from code outside the allowlist); ``load()`` is the one that refuses an escape
    loudly, because being asked to RUN it is the loud case.
    """
    try:
        entries = sorted(p for p in base.iterdir() if p.is_dir())
    except OSError:
        return []  # the base not existing is the ordinary case: no plugins installed
    out: list[Path] = []
    for p in entries:
        with contextlib.suppress(CctError, OSError):  # OSError: a folder we may not look into
            d = _contained(base, p.name)
            if d is not None:
                out.append(d)
    return out


def disabled_verb_hint(cfg: Config, verb: str) -> str | None:
    """The refusal for a verb a PRESENT but disabled plugin declares, else None.

    Called from dispatch for an unknown first word, before the typo-guard: like a
    RETIRED verb, a plugin verb must never fall through to spawn. Reads the
    manifests statically — a disabled plugin's code never runs. An enabled but absent
    plugin has no manifest to read, so only the verb spelled like its name is known.
    """
    enabled = frozenset(enabled_names(cfg))
    if verb in enabled and _find_dir(verb, allowlist(cfg)) is None:
        return (
            f"cct: '{verb}' is named in CCT_PLUGINS but no such plugin is installed "
            f"(searched {_searched(cfg)}) — install it or drop it from CCT_PLUGINS"
        )
    for base in allowlist(cfg):
        for plugin_dir in _plugin_dirs(base):
            refused = _refused.get(plugin_dir.name)
            if plugin_dir.name in enabled and refused is None:
                continue  # enabled: its verbs dispatch for real, no hint
            try:
                man = read_manifest(plugin_dir)
            except CctError:
                continue  # broken manifest of a present plugin: load() refuses loudly
            if verb in man.get("verbs", ()):
                name = plugin_dir.name  # what CCT_PLUGINS takes, whatever the manifest says
                if refused is not None:
                    return f"cct: '{verb}' needs plugin '{name}', which refused: {refused}"
                return (
                    f"cct: '{verb}' is a plugin verb — it needs plugin "
                    f"'{name}' (set CCT_PLUGINS in your profile to enable it)"
                )
    return None


def load(cfg: Config) -> list[str]:
    """Import and register every CCT_PLUGINS plugin; empty list -> no-op.

    A name that is not a plain name, or has no plugin in the allowlisted dirs, gets
    one stderr warning and is skipped; the rest load. It is never looked for anywhere
    else. So a normal return does NOT mean every named plugin loaded: a caller that
    needs one must check ``_loaded`` itself and refuse. A plugin that is there but
    broken (manifest, import, register) or escapes by symlink still raises CctError.
    Returns the names loaded by THIS call.
    """
    loaded: list[str] = []
    for name in enabled_names(cfg):
        if name in _loaded:
            continue
        plugin_dir = _find_dir(name, allowlist(cfg))
        if plugin_dir is None:
            _warn_skipped(
                cfg,
                name,
                "was not found",
                "install it in one of those dirs or drop it from CCT_PLUGINS",
            )
            continue
        if not _admit(cfg, name, plugin_dir):
            continue
        _register_one(name, plugin_dir)
        _loaded.add(name)
        loaded.append(name)
    return loaded


def require(cfg: Config, name: str, why: str) -> Any:
    """The service of plugin `name`; REFUSES, naming the plugin, unless it really loaded.

    `load` only warns about an absent plugin, so what matters is what registered, never what
    CCT_PLUGINS asks for.
    """
    load(cfg)  # idempotent; a broken plugin raises
    if name not in SERVICES:
        cause = _refused.get(name, "not in CCT_PLUGINS, or not installed")
        raise CctError(
            f"cct: {why} needs plugin '{name}', which is not loaded ({cause})."
            f" Add {name} to CCT_PLUGINS in your profile; refusing.",
            EXIT_BLOCKED,
        )
    return SERVICES[name]


def _manifest(plugin_dir: Path) -> dict[str, Any]:
    """plugin.json, validated and in agreement with the in-code PLUGIN (name, version)."""
    return manifest_digest(plugin_dir)[0]


def manifest_digest(plugin_dir: Path) -> tuple[dict[str, Any], str]:
    """`_manifest`, plus the sha256 of the plugin.json it was read from."""
    man, digest = pluginmanifest.load_digest(plugin_dir)
    code = read_manifest(plugin_dir)
    for field in ("name", "version"):
        if code[field] != man[field]:
            raise pluginmanifest.ManifestError(
                f"plugin manifest {plugin_dir / pluginmanifest.FILE}: field {field}: does not"
                f" match PLUGIN in __init__.py"
            )
    return man, digest


def settings_env(cfg: Config, keys: Iterable[str]) -> dict[str, str]:
    """The environment with those `keys` filled in from the profile (it reads nothing else)."""
    env = dict(cfg.env)
    # cfg.env holds only the profile keys core knows; a plugin's own are not registered yet
    path = env.get("CCT_PROFILE") or os.path.join(cfg.home, ".cct", "config")
    profile = config_mod._load_profile(path)  # noqa: SLF001 -- the profile's one reader
    for key in keys:
        if key in profile:
            env.setdefault(key, profile[key])
    return env


def _rows(cfg: Config, man: dict[str, Any]) -> list[pluginmanifest.Row]:
    env = settings_env(cfg, pluginmanifest.keys(man))
    return pluginmanifest.check(man, env, str(cfg.cct_dir), enabled_names(cfg))


def _say(key: str, line: str) -> None:
    """One stderr line per key per process."""
    if key not in _warned:
        _warned.add(key)
        with contextlib.suppress(OSError, ValueError):
            print(f"cct: WARNING: {line}", file=sys.stderr)


def _why(row: pluginmanifest.Row) -> str:
    return f"{row.kind} {row.name} is missing. Fix: {row.fix}"


def _admit(cfg: Config, name: str, plugin_dir: Path) -> bool:
    """False (with one line) when the manifest is bad or a HARD requirement is missing.

    Refused, not raised: one host's missing binary must not take down every cct command,
    `cct plugins check` above all. What needs the plugin refuses through ``require``.
    A missing soft binary or credential warns and loads.
    """
    try:
        rows = _rows(cfg, _manifest(plugin_dir))
    except pluginmanifest.ManifestError as e:
        why = str(e)
    else:
        why = "; ".join(_why(r) for r in pluginmanifest.blockers(rows))
        if not why:
            for r in rows:
                if r.kind in ("binary", "credential") and r.status == pluginmanifest.MISSING:
                    _say(f"{name}/{r.name}", f"plugin {name!r}: {_why(r)}")
            return True
    _refused[name] = why
    _say(name, f"plugin {name!r} (CCT_PLUGINS) refused to load: {why}")
    return False


def _present(cfg: Config) -> set[str]:
    """Every plain name with a plugin entry in the allowlisted dirs, usable or not.

    `_plugin_dirs` drops an escaping link without a word; here it stays, so that it can be shown
    as refused. A name that is not plain gets one warning, escaped, and is left out.
    """
    out: set[str] = set()
    for base in allowlist(cfg):
        try:
            entries = os.listdir(base)
        except OSError:
            continue  # no such dir: the ordinary case
        for name in entries:
            d = base / name
            closed = not os.path.isfile(d) and not os.access(d, os.X_OK)  # or a dangling link
            if not closed and not os.path.lexists(d / "__init__.py"):
                continue
            if _NAME_RE.fullmatch(name):
                out.add(name)
            else:
                _say(f"odd/{name}", f"a plugin in {base} has a bad name, not listed: {name!a}")
    return out


def placed(cfg: Config) -> dict[str, Path | str | None]:
    """Each present or enabled plugin: the dir it WOULD load from, why it is refused, or None.

    Asked per name through ``_find_dir``, so it is never another copy than the one `load` takes.
    None is an enabled name that is nowhere.
    """
    out: dict[str, Path | str | None] = {}
    present = _present(cfg)
    for name in sorted(present | set(enabled_names(cfg))):
        try:
            out[name] = _find_dir(name, allowlist(cfg))
        except (CctError, OSError) as e:
            out[name] = pluginmanifest.escape(str(e)).removeprefix("cct: ")
        if out[name] is None and name in present:
            out[name] = "its folder or its __init__.py cannot be read"
    return out


def _verdict(
    cfg: Config, plugin_dir: Path | str | None
) -> tuple[str, str, list[pluginmanifest.Row]]:
    """(version, one line, rows) of one found plugin; rows are empty when it cannot be read."""
    if plugin_dir is None:
        return "-", "NOT FOUND in " + _searched(cfg), []
    if isinstance(plugin_dir, str):
        return "-", f"REFUSED: {plugin_dir}", []
    try:
        man = _manifest(plugin_dir)
    except (pluginmanifest.ManifestError, CctError) as e:
        return "-", f"BROKEN: {pluginmanifest.escape(str(e))}", []
    return man["version"], man["description"], _rows(cfg, man)


def doctor_rows(cfg: Config) -> list[tuple[str, bool, str, bool]]:
    """One `cct doctor` check per ENABLED plugin: (label, ok, detail, required)."""
    out: list[tuple[str, bool, str, bool]] = []
    found = placed(cfg)
    for name in dict.fromkeys(enabled_names(cfg)):
        version, line, rows = _verdict(cfg, found[name])
        missing = [r for r in rows if r.status == pluginmanifest.MISSING]
        hard = not rows or bool(pluginmanifest.blockers(rows))
        missing.sort(key=lambda r: not r.hard)
        if missing:
            line = _why(missing[0]) + (f" (+{len(missing) - 1} more)" if missing[1:] else "")
        elif rows:
            line = f"version {version}, requirements met"  # else: why it cannot be read
        out.append((f"plugin {name}", bool(rows) and not missing, line, hard))
    return out


def command(cfg: Config, argv: list[str]) -> int:
    """`cct plugins [check <name> [--json]]`: list the plugins, or one's requirements."""
    found = placed(cfg)
    enabled = enabled_names(cfg)
    if not argv:
        for name, plugin_dir in found.items():
            version, line, _ = _verdict(cfg, plugin_dir)
            state = "enabled" if name in enabled else "disabled"
            print(f"{name:<12} {state:<8} {version:<6} {line}")
        return 0
    args = [a for a in argv if a != "--json"]
    if len(args) != 2 or args[0] != "check":
        raise CctError("cct: usage: cct plugins [check <name> [--json]]", EXIT_USAGE)
    name = args[1]
    if name not in found:
        raise CctError(f"cct: no plugin '{name}' in {_searched(cfg)}", EXIT_USAGE)
    version, line, rows = _verdict(cfg, found[name])
    ok = bool(rows) and not pluginmanifest.blockers(rows)
    if "--json" in argv:
        report = {
            "plugin": name,
            "version": version,
            "enabled": name in enabled,
            "ok": ok,
            "error": "" if rows else line,
            "requirements": [r._asdict() for r in rows],
        }
        print(json.dumps(report, indent=2))
    else:
        state = "enabled" if name in enabled else "disabled"
        print(f"plugin {name} {version} ({state})" if rows else f"plugin {name}: {line}")
        for r in rows:
            need = "hard" if r.hard else "soft"
            tail = f"  fix: {r.fix}" if r.fix else ""
            print(f"  {r.status:<7} {need} {r.kind} {r.name}  {r.detail}{tail}")
    return 0 if ok else 1


def _register_one(name: str, plugin_dir: Path) -> None:
    """Manifest-check, import and register one plugin directory."""
    man = read_manifest(plugin_dir)  # static first: a malformed one refuses BEFORE any import
    mod = _import_plugin(name, plugin_dir)
    register = getattr(mod, "register", None)
    if not callable(register):
        raise CctError(
            f"cct: plugin '{name}' defines no register(api) function — there is nothing to "
            f"load (see docs/PLUGINS.md)",
            EXIT_USAGE,
        )
    try:
        register(PluginApi(name, man))
    except Exception:
        _drop_plugin(f"cct_plugin_{name}")  # a refused lazy import must not leave its finder behind
        raise


def _outside(real_dir: str, spec: Any) -> str | None:
    """The first real path of spec's source, search dirs or cached bytecode that leaves real_dir.

    ``spec.cached`` is the .pyc Python runs INSTEAD of the source (an unchecked-hash .pyc is
    never compared with it), and the dir it lives in is written to: a linked ``__pycache__``
    or ``.pyc`` is as much an escape as a linked source file.
    """
    places = [spec.origin] if spec.origin else []
    places += list(spec.submodule_search_locations or [])
    if spec.cached:
        places.append(spec.cached)
    for place in places:
        real = _realpath(Path(place))
        if real != real_dir and not real.startswith(real_dir + os.sep):
            return real
    return None


def _drop_plugin(modname: str) -> None:
    """Un-register a plugin whose import failed: its module, submodules and finder."""
    for k in [k for k in sys.modules if k == modname or k.startswith(modname + ".")]:
        del sys.modules[k]
    sys.meta_path[:] = [f for f in sys.meta_path if getattr(f, "prefix", None) != modname + "."]


class _ContainedFinder:
    """Meta-path finder: submodules of ``cct_plugin_<name>`` must resolve inside the plugin dir.

    ``submodule_search_locations`` only names the folder, so a symlinked ``helper.py`` (or a
    symlinked subpackage dir) pointing elsewhere would run code from outside the allowlist.
    Sits first on ``sys.meta_path`` and covers lazy imports made after ``register`` too.
    """

    def __init__(self, name: str, plugin_dir: Path) -> None:
        self.prefix = f"cct_plugin_{name}."
        self.name = name
        self.real_dir = _realpath(plugin_dir)

    def find_spec(self, fullname: str, path: Any = None, _target: Any = None) -> Any:
        if not fullname.startswith(self.prefix):
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None:
            return None
        real = _outside(self.real_dir, spec)
        if real is not None:
            raise CctError(
                f"cct: plugin '{self.name}': module '{fullname[len(self.prefix) :]}' resolves "
                f"to {real} — outside the plugin dir {self.real_dir} (a symlinked submodule "
                f"or bytecode file that leaves the plugin folder is refused, not loaded)",
                EXIT_USAGE,
            )
        return spec


def _import_plugin(name: str, plugin_dir: Path) -> Any:
    """Import plugins/<name>/__init__.py as module ``cct_plugin_<name>``.

    Registered in sys.modules (with search locations) so the plugin can import its
    own submodules; a failed import un-registers so a later retry starts clean.
    """
    modname = f"cct_plugin_{name}"
    if modname in sys.modules:  # a re-import in one process reuses the module (register is not
        return sys.modules[modname]  # re-run; load()'s _loaded skip is the primary guard)

    spec = importlib.util.spec_from_file_location(
        modname, plugin_dir / "__init__.py", submodule_search_locations=[str(plugin_dir)]
    )
    if spec is None or spec.loader is None:
        # not reachable for an __init__.py that exists (checked by _find_dir), but the
        # loader never proceeds on a half-built spec: refuse instead of None-deref
        raise CctError(
            f"cct: plugin '{name}' has no importable __init__.py (spec build failed)",
            EXIT_USAGE,
        )
    real = _outside(_realpath(plugin_dir), spec)
    if real is not None:
        raise CctError(
            f"cct: plugin '{name}': its __init__.py (or its cached bytecode) resolves to {real} "
            f"— outside the plugin dir (a linked bytecode file is refused, not loaded)",
            EXIT_USAGE,
        )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[modname] = mod
    sys.meta_path.insert(0, _ContainedFinder(name, plugin_dir))
    try:
        spec.loader.exec_module(mod)
    except CctError:
        _drop_plugin(modname)
        raise
    except Exception as e:
        _drop_plugin(modname)
        raise CctError(
            f"cct: plugin '{name}' failed to import: {e} (from {plugin_dir})", EXIT_USAGE
        ) from e
    return mod


class PluginApi:
    """What register(api) receives (slice 1): commands, hooks, config keys.

    ``manifest`` is the STATIC read of PLUGIN, never the imported module's dict (the plugin's
    own code could change that one): what it does not list is refused. None declares nothing.
    """

    def __init__(self, plugin: str, manifest: dict[str, Any] | None = None) -> None:
        self.plugin = plugin
        self._manifest = manifest or {}

    def _declared(self, field: str, what: str, value: str) -> None:
        """Refuse a registration the manifest does not list under PLUGIN[field]."""
        if value not in self._manifest.get(field, ()):
            raise CctError(
                f"cct: plugin '{self.plugin}' registers {what} '{value}', which its manifest "
                f"does not declare: add it to PLUGIN['{field}'] in __init__.py",
                EXIT_USAGE,
            )

    def add_command(self, cmd: Command, handler: Handler) -> None:
        """Append one verb to every registry the core derives from the command table.

        The handler has the same contract as a core one: ``handler(cfg, argv-after-the-verb)
        -> exit code``. The verb lands in --help, the typo-guard and the reserved names
        exactly like a commands.py row, so a plugin verb can never spawn a session. The
        name (and every alias) must be FREE across the whole verb space: the public
        registry, the dispatch table's underscore internals (``_relaunch`` & co. are
        load-bearing entrypoints a shadow would silently break), the RETIRED words and
        the reserved names — plugins extend, they never shadow. Both must be listed in
        PLUGIN["verbs"]: the disabled-plugin hint knows only those.
        """
        from . import cli, commands, names

        taken = commands.all_names() | set(cli._DISPATCH) | set(names.RETIRED)  # noqa: SLF001 — the registry the loader writes
        bad = [w for w in (cmd.name, *cmd.aliases) if w in taken or w.startswith("_")]
        if bad:
            raise CctError(
                f"cct: plugin '{self.plugin}' verb '{bad[0]}' is taken (a core subcommand, "
                f"internal entrypoint, retired or reserved word) — plugin verbs extend the "
                f"registry, they never shadow it",
                EXIT_USAGE,
            )
        for word in (cmd.name, *cmd.aliases):
            self._declared("verbs", "verb", word)
        old_section = commands.render_subcommands()  # the slice of USAGE_TEXT to swap out
        commands.COMMANDS = (*commands.COMMANDS, cmd)
        # ":" cannot occur in a plugin name: `a` + `b_c` and `a_b` + `c` stay two handlers
        handler_name = f"plugin_cmd_{self.plugin}:{cmd.name}"
        setattr(cli, handler_name, handler)
        cli._DISPATCH[cmd.name] = handler_name  # noqa: SLF001 — the loader IS the registry writer
        cli._KNOWN_SUBCOMMANDS = commands.known_subcommands()  # noqa: SLF001 — ditto
        names.RESERVED = commands.all_names() | frozenset(names.RETIRED)
        names.RESERVED_NAMES = names.RESERVED_NAMES | {cmd.name, *cmd.aliases}
        # USAGE_TEXT embeds the rendered section at import; swap in the re-render so
        # `cct --help` (read at call time) keeps matching the registry the pin diffs.
        cli.USAGE_TEXT = cli.USAGE_TEXT.replace(old_section, commands.render_subcommands())

    def add_subcommand(self, verb: str, sub: str, handler: Handler) -> None:
        """Serve one sub-verb a core verb delegates: ``handler(cfg, argv-after-the-verb)``.

        Only the seams core declares (``_SEAMS``) can be filled, and only once.
        """
        key = f"{verb} {sub}"
        if key not in _SEAMS or key in SUBCOMMANDS:
            raise CctError(
                f"cct: plugin '{self.plugin}' sub-verb '{key}' is not a free core seam", EXIT_USAGE
            )
        self._declared("subcommands", "sub-verb", key)
        SUBCOMMANDS[key] = handler

    def add_service(self, name: str, service: Any) -> None:
        """Hand core the object it calls for seam `name` (``require``); once, and only declared."""
        if name not in _SERVICE_SEAMS or name != self.plugin or name in SERVICES:
            raise CctError(
                f"cct: plugin '{self.plugin}' service '{name}' is not its free core seam",
                EXIT_USAGE,
            )
        self._declared("services", "service", name)
        SERVICES[name] = service

    def add_hook(self, event: str, fn: hooks.Subscriber) -> None:
        """Subscribe ``fn(**ctx)`` to a core event (cct/hooks.py: the four + their ctx)."""
        if event not in hooks.EVENTS:
            raise CctError(
                f"cct: plugin '{self.plugin}' hooks unknown event '{event}' — one of: "
                f"{', '.join(hooks.EVENTS)} (a typo here would subscribe to silence)",
                EXIT_USAGE,
            )
        self._declared("hooks", "hook", event)
        hooks.subscribe(event, fn)

    def add_doctor_check(self, name: str, fn: DoctorCheck) -> None:
        """Register a `cct doctor <name>` sub-check: ``fn(cfg, out) -> exit code``.

        The check is read-only like every doctor check; it prints its findings to ``out``
        and returns 0 (pass) or 1 (fail). The name must be a plain lowercase word that is
        free: never ``tmux-cgroup`` (the core check) or an already-registered plugin check —
        a shadow would silently run the wrong code under a borrowed name.
        """
        if name in _DOCTOR_CORE or not _CHECK_NAME.fullmatch(name):
            raise CctError(
                f"cct: plugin '{self.plugin}' doctor check '{name}' is not a free plain"
                f" lowercase name (tmux-cgroup is the core one)",
                EXIT_USAGE,
            )
        if name in DOCTOR_CHECKS:
            raise CctError(
                f"cct: plugin '{self.plugin}' doctor check '{name}' is already registered"
                f" (by another plugin or a double register)",
                EXIT_USAGE,
            )
        self._declared("doctor", "doctor check", name)
        DOCTOR_CHECKS[name] = fn

    def add_keys(self, keys: Iterable[tuple[str, str, str]]) -> None:
        """Merge (name, tier, doc) rows into this process's knownkeys check.

        Only CCT_PLUGIN_<NAME>_* names (upper case, - as _) listed in PLUGIN["keys"] with the
        same tier and doc: a core key is never a plugin's to redefine. The merge keeps the
        CFG-03 unknown-profile-key warning quiet for them without touching the generated
        table (scripts/gen_known_keys.py --plugins covers that later).
        """
        from . import config as config_mod
        from . import knownkeys

        prefix = f"CCT_PLUGIN_{self.plugin.upper().replace('-', '_')}_"
        declared = {tuple(row) for row in self._manifest.get("keys", ())}
        for key, tier, doc in keys:
            if not re.fullmatch(r"CCT_[A-Z0-9_]*[A-Z0-9]", key):
                raise CctError(
                    f"cct: plugin '{self.plugin}' key '{key}' is not a CCT_* setting name",
                    EXIT_USAGE,
                )
            if not key.startswith(prefix):
                raise CctError(
                    f"cct: plugin '{self.plugin}' key '{key}' is not its own: a plugin may add "
                    f"only {prefix}* keys",
                    EXIT_USAGE,
                )
            if (key, tier, doc) not in declared:
                raise CctError(
                    f"cct: plugin '{self.plugin}' registers key '{key}' ({tier}), which its "
                    f"manifest does not declare: add that row to PLUGIN['keys'] in __init__.py",
                    EXIT_USAGE,
                )
            owner = _key_owner.setdefault(key, self.plugin)
            if owner != self.plugin:
                raise CctError(
                    f"cct: plugin '{self.plugin}' key '{key}' is already registered by plugin "
                    f"'{owner}'",
                    EXIT_USAGE,
                )
            knownkeys.KNOWN_KEYS[key] = (tier, doc)
            if tier == "profile":
                # the CFG-03 allowlist is exactly what add_keys extends (the loader is the
                # one writer allowed to touch it after import)
                config_mod._KNOWN_PROFILE_KEYS = config_mod._KNOWN_PROFILE_KEYS | {key}  # noqa: SLF001
