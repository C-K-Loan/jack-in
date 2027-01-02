"""`cct plugin list` and `cct plugin info <name>`: what plugins and bundles declare. Read-only.

It reads each plugin's manifest and the bundle files of this checkout as data. It imports no
plugin, writes no file, starts no process, opens no socket and looks up no secret: a setting is
shown as set or not set, never its value, and a credential by its declared name only.

A bundle (``bundles/<name>.json``) is a public list of plugins. Listing it installs and enables
nothing. What is refused shows its name and the reason, nothing else out of its files.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import pluginmanifest, plugins
from .errors import EXIT_FAILED, EXIT_OK, EXIT_USAGE, CctError

if TYPE_CHECKING:
    from .config import Config

__all__ = ["bundles", "command", "describe"]

USAGE = "cct: usage: cct plugin list | info <name> [--json]"
# next to the checkout's plugins; a `cct.pyz` has none. A module attribute for the tests.
_REPO_BUNDLES = Path(__file__).resolve().parent.parent / "bundles"
_TEXT = {"type": "string", "minLength": 1}
_NAME = {"type": "string", "pattern": plugins._NAME_RE.pattern}  # noqa: SLF001 -- the one name rule
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["bundle", "version", "description", "visibility", "items"],
    "properties": {
        "bundle": _NAME,
        "version": _TEXT,
        "description": _TEXT,
        "visibility": {"type": "string", "enum": ["public"]},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["plugin"],
                "properties": {"plugin": _NAME, "optional": {"type": "boolean"}},
            },
        },
    },
}
_ENABLED_NOTE = "named in CCT_PLUGINS for this call; it does not say loaded or approved"
_DIGEST_NOTE = "sha256 of plugin.json; it does not cover the plugin's code"


def _tier(*names: str) -> str:
    """From core's own list: a plugin has no say in its tier."""
    held = any(n.casefold() in plugins.SECURITY_PLUGINS for n in names)
    return "security" if held else "optional"


def _refusal(name: str, why: str) -> dict[str, Any]:
    return {"name": name, "refused": pluginmanifest.escape(why)}


def describe(cfg: Config, name: str, place: Path | str | None) -> dict[str, Any]:
    """One plugin of ``plugins.placed`` as data; a refused one is its name and the reason."""
    if place is None:
        dirs = ", ".join(map(str, plugins.allowlist(cfg)))
        return _refusal(name, f"named in CCT_PLUGINS, but not found in {dirs}")
    if isinstance(place, str):
        return _refusal(name, place)
    try:
        man, digest = plugins.manifest_digest(place)
    except (pluginmanifest.ManifestError, CctError) as e:
        return _refusal(name, str(e).removeprefix("cct: "))
    req = man["requires"]
    settings = req.get("config", [])
    env = plugins.settings_env(cfg, [c["key"] for c in settings])
    return {
        "name": name,
        "version": man["version"],
        "description": man["description"],
        "tier": _tier(name, place.name),
        "enabled": name in plugins.enabled_names(cfg),
        "manifest_sha256": digest,
        "folder": str(place),
        "python": req["python"],
        "host": req["host"],
        "settings": [{**c, "set": bool((env.get(c["key"]) or "").strip())} for c in settings],
        **{
            k: req.get(k, [])
            for k in (
                "credentials",
                "network",
                "units",
                "privileges",
                "binaries",
                "depends_on",
                "conflicts",
            )
        },
        "unverified": man.get("unverified", []),
    }


def _bundle(path: Path, taken: set[str]) -> dict[str, Any]:
    """One validated bundle file; raises `ManifestError` with a reason that quotes no value."""
    if path.is_symlink():
        raise pluginmanifest.ManifestError("is a link")
    try:
        data = json.loads(pluginmanifest._read(str(path)).decode("utf-8"))  # noqa: SLF001 -- the bounded reader
    except (OSError, ValueError, RecursionError) as e:
        why = e.strerror if isinstance(e, OSError) else str(e)
        raise pluginmanifest.ManifestError(f"not readable JSON ({why})") from None
    why = ""
    if isinstance(data, dict) and data.get("visibility") != "public":
        why = "field visibility: is not public (a missing one counts as private)"
    why = why or pluginmanifest.validate(data, _SCHEMA) or pluginmanifest._unclean(data)  # noqa: SLF001 -- the manifest's text rule
    if not why:
        members = [i["plugin"] for i in data["items"]]
        if data["bundle"] != path.stem:
            why = "field bundle: must equal the file name"
        elif not members or len(set(members)) != len(members):
            why = "field items: needs at least one plugin, and each only once"
        elif path.stem.casefold() in taken:
            why = "a plugin has the same name"
    if why:
        raise pluginmanifest.ManifestError(why)
    return dict(data)


def bundles(cfg: Config, found: dict[str, Path | str | None]) -> list[dict[str, Any]]:
    """Every bundle file of this checkout, with where each member stands on this host."""
    try:
        files = sorted(n for n in os.listdir(_REPO_BUNDLES) if n.endswith(".json"))
    except OSError:
        return []
    enabled = plugins.enabled_names(cfg)
    taken = {n.casefold() for n in found}

    def member(item: dict[str, Any]) -> dict[str, Any]:
        name = item["plugin"]
        place = found.get(name)
        state = "found" if isinstance(place, Path) else "refused" if place else "not found"
        return {
            "plugin": name,
            "optional": item.get("optional", False),
            "tier": _tier(name),
            "enabled": name in enabled,
            "state": state,
        }

    out = []
    for file in files:
        try:
            data = _bundle(_REPO_BUNDLES / file, taken)
        except pluginmanifest.ManifestError as e:
            out.append(_refusal(pluginmanifest.escape(file.removesuffix(".json")), str(e)))
            continue
        row = {"name": data["bundle"], **{k: data[k] for k in ("version", "description")}}
        out.append({**row, "members": [member(i) for i in data["items"]]})
    return out


def _on(row: dict[str, Any]) -> str:
    return "enabled" if row["enabled"] else "disabled"


def _print_list(rows: list[dict[str, Any]], lists: list[dict[str, Any]]) -> None:
    print("Plugins")
    for r in rows:
        if "refused" in r:
            print(f"  {r['name']:<12} REFUSED: {r['refused']}")
            continue
        head = f"  {r['name']:<12} {r['tier']:<8} {_on(r):<8} {r['version']:<4}"
        print(f"{head} {r['manifest_sha256'][:12]}  {r['description']}")
    if lists:
        print("Bundles (lists of plugins; nothing is installed)")
    for b in lists:
        if "refused" in b:
            print(f"  {b['name']:<12} REFUSED: {b['refused']}")
            continue
        names = (m["plugin"] + (" (optional)" if m["optional"] else "") for m in b["members"])
        print(f"  {b['name']:<12} {b['version']:<4} {', '.join(names)}  {b['description']}")


def _lines(r: dict[str, Any]) -> list[tuple[str, str]]:
    """(label, text) of everything a plugin declares, in the order a reader asks for it."""

    def tail(item: dict[str, Any]) -> str:
        return f": {item['what']}" if item.get("what") else ""

    def need(item: dict[str, Any]) -> str:
        return "required" if item.get("hard") or item.get("required") else "optional"

    out = []
    for c in r["settings"]:
        default = "no default" if c["default"] is None else f"default {c['default']}"
        state = "set" if c["set"] else "not set"
        out.append(("setting", f"{c['key']} ({need(c)}, {state}, {default}){tail(c)}"))
    for c in r["credentials"]:
        renamed = f", {c['config']} can rename it" if "config" in c else ""
        text = f"{c['name']} ({need(c)}, from {c['from']}{renamed}; not looked up){tail(c)}"
        out.append(("credential", text))
    out += [
        ("network", f"{n['kind']} {n['address']} ({n['scope']}){tail(n)}") for n in r["network"]
    ]
    out += [("unit", f"{u['name']} ({need(u)}, {u['scope']}){tail(u)}") for u in r["units"]]
    out += [("privilege", f"{p['who']}: {p['step']}") for p in r["privileges"]]
    out += [("binary", f"{b['name']} ({need(b)}){tail(b)}") for b in r["binaries"]]
    if "venv" in r["python"]:
        need_venv = "required" if r["python"].get("hard", True) else "optional"
        out.append(("python", f"a venv named by {r['python']['venv']} ({need_venv})"))
    note = f" ({r['host']['note']})" if "note" in r["host"] else ""
    out.append(("host", ", ".join(r["host"]["os"]) + note))
    out += [("needs plugin", n) for n in r["depends_on"]]
    out += [("conflicts", n) for n in r["conflicts"]]
    return out + [("unverified", n) for n in r["unverified"]]


def _print_info(r: dict[str, Any]) -> None:
    if "refused" in r:
        print(f"{r['name']}: REFUSED: {r['refused']}")
        return
    kind = "bundle" if "members" in r else "plugin"
    print(f"{kind} {r['name']} {r['version']}: {r['description']}")
    if kind == "bundle":
        print("  a list of plugins; nothing is installed or enabled by it")
        for m in r["members"]:
            need = "optional" if m["optional"] else "member"
            print(f"  {need:<8} {m['plugin']:<12} {m['tier']:<8} {_on(m):<8} {m['state']}")
        return
    rows = [
        ("tier", r["tier"]),
        ("state", f"{_on(r)} ({_ENABLED_NOTE})"),
        ("folder", pluginmanifest.escape(r["folder"])),
        ("manifest digest", f"{r['manifest_sha256']} ({_DIGEST_NOTE})"),
        *_lines(r),
        ("check", f"`cct plugins check {r['name']}` tests these on this host"),
    ]
    for label, text in rows:
        print(f"  {label:<15} {text}")


def command(cfg: Config, argv: list[str]) -> int:
    """`cct plugin list | info <name> [--json]`."""
    as_json = "--json" in argv
    args = [a for a in argv if a != "--json"]
    if args != ["list"] and not (len(args) == 2 and args[0] == "info"):
        raise CctError(USAGE, EXIT_USAGE)
    if args[0] == "info" and not plugins._NAME_RE.fullmatch(args[1]):  # noqa: SLF001 -- the one name rule
        raise CctError(f"cct: {args[1]!a} is not a plugin or bundle name", EXIT_USAGE)
    found = plugins.placed(cfg)
    lists = bundles(cfg, found)
    if args[0] == "list":
        rows = [describe(cfg, name, place) for name, place in found.items()]
        if as_json:
            print(json.dumps({"plugins": rows, "bundles": lists}, indent=2))
        else:
            _print_list(rows, lists)
        return EXIT_OK
    name = args[1]
    if name in found:
        row = describe(cfg, name, found[name])
    else:
        match = [b for b in lists if b["name"] == name]
        if not match:
            raise CctError(f"cct: no plugin or bundle '{name}' (see `cct plugin list`)", EXIT_USAGE)
        row = match[0]
    if as_json:
        print(json.dumps(row, indent=2))
    else:
        _print_info(row)
    return EXIT_FAILED if "refused" in row else EXIT_OK
