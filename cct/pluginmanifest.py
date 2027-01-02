"""A plugin's static manifest, ``plugins/<name>/plugin.json``: load, validate, check.

The shape is ``cct/plugin.schema.json`` (docs/PLUGINS.md). Checking a manifest reads the
environment and stats files: it opens no socket, starts no process and never reads a secret.

Stdlib only and no relative imports: the dash loads this file by path (it imports nothing from
cct), so the two loaders cannot drift apart.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import unicodedata
from typing import Any, NamedTuple

__all__ = [
    "FILE",
    "ManifestError",
    "Row",
    "blockers",
    "check",
    "escape",
    "keys",
    "load",
    "load_digest",
    "validate",
]

FILE = "plugin.json"
MAX_BYTES = 256 * 1024
# control characters (terminal escape codes, newlines, NUL), invisible format characters (zero
# width, right-to-left override), surrogates, line separators
_UNPRINTABLE = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
# a field name shown in an error: a typo reads as itself, but nothing shaped like a token does
_PLAIN_KEY = re.compile(r"[A-Za-z_$]{1,30}")
PASS, MISSING, UNKNOWN = "PASS", "MISSING", "UNKNOWN"
_OS = {"linux": "linux", "darwin": "macos", "win32": "windows"}
_TYPES: dict[str, type] = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "null": type(None),
}


class ManifestError(Exception):
    """A missing or bad manifest; the message is one line naming the file and the field."""


class Row(NamedTuple):
    """One requirement's verdict."""

    kind: str
    name: str
    status: str  # PASS | MISSING | UNKNOWN
    hard: bool
    detail: str
    fix: str


def _schema() -> dict[str, Any]:
    path = os.path.join(os.path.dirname(__file__), "plugin.schema.json")
    data: dict[str, Any] = json.loads(__loader__.get_data(path))  # type: ignore[name-defined]  # the zipapp too
    return data


def validate(value: Any, schema: dict[str, Any], where: str = "") -> str:  # noqa: PLR0911
    """``''`` when `value` fits, else ``field <path>: <why>`` (the subset of JSON Schema we use)."""
    here = where or "(top level)"
    kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    if not any(isinstance(value, _TYPES[k]) for k in kinds):
        return f"field {here}: must be {' or '.join(kinds)}"
    if "enum" in schema and value not in schema["enum"]:
        return f"field {here}: must be one of {', '.join(map(json.dumps, schema['enum']))}"
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            return f"field {here}: must not be empty"
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            return f"field {here}: does not match {schema['pattern']}"
    if isinstance(value, list):
        for i, item in enumerate(value):
            bad = validate(item, schema["items"], f"{where}[{i}]")
            if bad:
                return bad
    if isinstance(value, dict):
        return _validate_object(value, schema, where)
    return ""


def _validate_object(value: dict[str, Any], schema: dict[str, Any], where: str) -> str:
    dot = f"{where}." if where else ""
    props = schema["properties"]
    for key in schema.get("required", ()):
        if key not in value:
            return f"field {dot}{key}: missing"
    for key, item in value.items():
        if key not in props:
            shown = key if _PLAIN_KEY.fullmatch(key) else "(an odd name)"  # never quoted
            return f"field {dot}{shown}: unknown field"
        bad = validate(item, props[key], f"{dot}{key}")
        if bad:
            return bad
    return ""


def _clean(text: str) -> bool:
    return not any(unicodedata.category(c) in _UNPRINTABLE for c in text)


def escape(text: str) -> str:
    """`text` on one line, with every character `_clean` refuses written as its escape code."""
    return "".join(c if _clean(c) else ascii(c)[1:-1] for c in text)


def _unclean(value: Any, where: str = "") -> str:
    """The first field of a VALIDATED manifest (so: shallow, known keys) with a bad character."""
    if isinstance(value, str):
        return (
            ""
            if _clean(value)
            else f"field {where}: has a control character, an invisible character or a surrogate"
        )
    items: Any = ()
    if isinstance(value, dict):
        items = ((f"{where}.{k}" if where else k, v) for k, v in value.items())
    elif isinstance(value, list):
        items = ((f"{where}[{i}]", v) for i, v in enumerate(value))
    return next((bad for at, v in items if (bad := _unclean(v, at))), "")


def _read(path: str) -> bytes:
    """A regular file of at most MAX_BYTES; a FIFO or a device never blocks the caller."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise ValueError("not a regular file")
        raw = fh.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError(f"larger than {MAX_BYTES} bytes")
    return raw


def load(plugin_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """The validated manifest of one plugin directory; raises `ManifestError`."""
    return load_digest(plugin_dir)[0]


def load_digest(plugin_dir: str | os.PathLike[str]) -> tuple[dict[str, Any], str]:
    """`load`, plus the sha256 of the very bytes that were validated (one read)."""
    path = os.path.join(plugin_dir, FILE)

    def bad(why: str) -> ManifestError:
        return ManifestError(f"plugin manifest {path}: {why}")

    if not os.path.realpath(path).startswith(os.path.realpath(plugin_dir) + os.sep):
        raise bad("resolves outside the plugin dir")
    try:
        raw = _read(path)
        data = json.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        raise bad("missing (docs/PLUGINS.md, 'The manifest')") from None
    except (OSError, ValueError, RecursionError) as e:
        raise bad(f"not readable JSON ({' '.join(str(e).split())})") from None
    why = validate(data, _schema()) or _unclean(data)
    if not why and data["name"] != os.path.basename(os.path.normpath(plugin_dir)):
        why = "field name: must equal the plugin's directory name"
    python = {} if why else data["requires"]["python"]
    if not why and ("stdlib" in python) == ("venv" in python):
        why = "field requires.python: needs exactly one of stdlib, venv"
    for i, cred in enumerate([] if why else data["requires"].get("credentials", [])):
        name = cred["name"]
        if cred["from"] == "file" and (os.path.isabs(name) or ".." in name.split("/")):
            why = f"field requires.credentials[{i}].name: a file is relative to HOME, without .."
    if why:
        raise bad(why)
    return dict(data), hashlib.sha256(raw).hexdigest()


def keys(manifest: dict[str, Any]) -> set[str]:
    """Every setting `check` reads: a loader fills these from the profile, known to core or not."""
    req = manifest["requires"]
    out = {c["key"] for c in req.get("config", ())}
    out |= {c["config"] for c in req.get("credentials", ()) if "config" in c}
    if "venv" in req["python"]:
        out.add(req["python"]["venv"])
    return out


def _row(kind: str, name: str, ok: bool, hard: bool, detail: str, fix: str) -> Row:
    return Row(kind, name, PASS if ok else MISSING, hard, detail, "" if ok else fix)


def _secret(cred: dict[str, Any], env: Any, cct_dir: str, home: str) -> Row:
    """Presence by the declared method: a name, a path or a variable; never a value."""
    name, hard, source = cred["name"], cred["hard"], cred["from"]
    if source == "external":  # a login or a token command of the plugin's own
        how = cred.get("what", "")
        return Row("credential", name, UNKNOWN, hard, "not checkable; not run", how)
    if source == "env":
        return _row("credential", name, bool(env.get(name)), hard, "env variable", f"export {name}")
    if source == "file":
        path = os.path.join(home, name)
        return _row("credential", name, os.path.isfile(path), hard, path, f"create {path} (0600)")
    # the looked-up name is used and NEVER shown: a key pasted where its name belongs is a secret
    key = cred.get("config", "")
    wanted = (env.get(key) or "").strip() or name
    renamed = wanted != name
    shown = f"<the name in {key}>" if renamed else name
    note = f" (renamed by {key})" if renamed else ""

    def var(secret: str) -> str:
        return "CCT_SECRET_" + re.sub(r"[^A-Za-z0-9]", "_", secret).upper()

    if (env.get("CCT_SECRET_CMD") or "").strip():  # it wins over the other two, and runs a program
        how = f"run: $CCT_SECRET_CMD {shown} >/dev/null"
        detail = f"CCT_SECRET_CMD is set; not run{note}"
        return Row("credential", name, UNKNOWN, hard, detail, how)
    try:
        st = os.lstat(os.path.join(cct_dir, "secrets", wanted))
        filed = stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077
    except (OSError, ValueError):
        filed = False
    path = os.path.join(cct_dir, "secrets", shown)
    variable = f"CCT_SECRET_<the name in {key}>" if renamed else var(name)
    fix = f"set CCT_SECRET_CMD or {variable}, or write {path} with mode 0600"
    found = bool(env.get(var(wanted))) or filed
    return _row("credential", name, found, hard, f"secret provider{note}", fix)


def _config(item: dict[str, Any], env: Any) -> Row:
    key, default = item["key"], item["default"]
    hard = item.get("hard", False)
    if (env.get(key) or "").strip():
        return Row("config", key, PASS, hard, "set", "")
    if default is not None:
        return Row("config", key, PASS, hard, f"default {default!r}", "")
    ok = not item.get("required", False)
    return _row("config", key, ok, hard, "unset", f"set {key} in ~/.cct/config")


def _unit(item: dict[str, Any], env: Any, home: str) -> Row:
    name, hard = item["name"], item["hard"]
    if item["scope"] == "system":
        path = os.path.join("/etc/systemd/system", name)
    else:
        base = env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
        path = os.path.join(base, "systemd", "user", name)
    return _row("unit", name, os.path.isfile(path), hard, f"{item['scope']} unit", item["fix"])


def check(
    manifest: dict[str, Any], env: Any, cct_dir: str, enabled: Any, platform: str = sys.platform
) -> list[Row]:
    """Every declared requirement with its verdict, in the order they are worth fixing."""
    req = manifest["requires"]
    home = env.get("HOME") or os.path.expanduser("~")
    here = _OS.get(platform, platform)
    wanted = req["host"]["os"]
    listed = ", ".join(wanted)
    rows = [_row("os", listed, here in wanted, True, f"this is {here}", f"run it on {listed}")]
    venv = req["python"].get("venv")
    if venv:
        exe = env.get(venv) or ""  # the venv dir, or its python
        if os.path.isdir(exe):
            exe = os.path.join(exe, "bin", "python")
        ok = os.path.isfile(exe) and os.access(exe, os.X_OK)
        hard = req["python"].get("hard", True)
        rows.append(_row("python", venv, ok, hard, "venv", f"set {venv} to a venv or its python"))
    else:
        rows.append(Row("python", "stdlib", PASS, True, "no packages needed", ""))
    for other in req.get("depends_on", ()):
        fix = f"add {other} to CCT_PLUGINS"
        rows.append(_row("depends_on", other, other in enabled, True, "plugin", fix))
    for other in req.get("conflicts", ()):
        fix = f"remove {other} or {manifest['name']} from CCT_PLUGINS"
        rows.append(_row("conflicts", other, other not in enabled, True, "plugin", fix))
    for b in req.get("binaries", ()):
        found = shutil.which(b["name"], path=env.get("PATH") or os.defpath)
        fix = f"install {b['name']} or add it to PATH"
        what = b.get("what", "")
        rows.append(_row("binary", b["name"], bool(found), b["hard"], what, fix))
    rows += [_secret(c, env, cct_dir, home) for c in req.get("credentials", ())]
    rows += [_config(c, env) for c in req.get("config", ())]
    rows += [_unit(u, env, home) for u in req.get("units", ())]
    for n in req.get("network", ()):
        name = f"{n['kind']} {n['address']} ({n['scope']})"
        rows.append(
            Row("network", name, UNKNOWN, False, n.get("what", ""), "not probed: no network")
        )
    for p in req.get("privileges", ()):
        rows.append(Row("privilege", p["who"], UNKNOWN, False, "not checkable", p["step"]))
    for note in manifest.get("unverified", ()):
        rows.append(Row("unverified", "note", UNKNOWN, False, note, "check by hand"))
    return rows


def blockers(rows: list[Row]) -> list[Row]:
    """The missing HARD requirements: any one of them keeps the plugin from loading."""
    return [r for r in rows if r.hard and r.status == MISSING]
