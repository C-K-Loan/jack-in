"""Scoped configuration values: the one store of the per-org and per-fleet settings.

Limits, sandbox, isolation, egress, the container runner, devices, privacy and the backup flag
all read it.

What a reader does with a settings FILE that is not what this version writes:
- a row whose `scope_kind` this version does not know: skipped with one line, the rest is used
  (no reader could match it); a write keeps the row as it is.
- an empty file: no settings (fleets the dash mirror names as private stay private).
- a newer `v`: read, never written.
- anything else it cannot read (no JSON, no permission, a damaged or doubled row): every reader
  REFUSES, naming the file. The security readers above therefore fail closed. `cct settings set`
  repairs it: the file is moved aside, never overwritten, and the readable rows are kept. Only
  the human may do that, because the rows that are lost may be the ones that contain an agent.
"""

from __future__ import annotations

import contextlib
import difflib
import glob
import json
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import db, dbsmall, isolation
from .errors import EXIT_BLOCKED, CctError, usage
from .jsonio import keep_copy, locked, read_existing, write_json_atomic

if TYPE_CHECKING:
    from .config import Config

USAGE = (
    "usage: cct settings get <key> | set <key> <value> [--json] | ls "
    "[--global|--fleet <fleet>|--org <org>|--account <account>]"
)


# Daemons whose settings are read from their own process env only (registry set `ENV_ONLY`).
_ENV_ONLY_UNITS = (("CCT_SANDBOX_", "cct-boxproxy"), ("CCT_BOXPROXY_", "cct-boxproxy"))


def env_only_hint(key: str) -> str:
    """Where an `env-only` registry key is read and how to set it ('' for any other key)."""
    from .knownkeys import ENV_ONLY

    if key not in ENV_ONLY and not any(f.endswith("_") and key.startswith(f) for f in ENV_ONLY):
        return ""
    unit = next((u for pre, u in _ENV_ONLY_UNITS if key.startswith(pre)), "")
    if not unit:
        return f"{key} is read only from the process environment of its daemon"
    return (
        f"{key} is read from the {unit} process environment, never from settings; a human sets "
        f"`Environment={key}=<value>` in ~/.config/systemd/user/{unit}.service.d/*.conf "
        f"and restarts {unit}.service"
    )


def profile_key_hint(key: str) -> str:
    """Why `cct settings` never reads the `CCT_*` name `key` ('' for any other key)."""
    from .knownkeys import KNOWN_KEYS

    if not key.startswith("CCT_"):
        return ""
    if env_hint := env_only_hint(key):
        return f"env-only key, never read from settings: {env_hint}"
    if key not in KNOWN_KEYS:
        near = difflib.get_close_matches(key, KNOWN_KEYS, n=3)
        maybe = f"; did you mean {', '.join(near)}?" if near else ""
        return f"unknown key {key}{maybe}"
    if KNOWN_KEYS[key][0] == "profile":
        return f"{key} is a profile key: put `{key}=<value>` in ~/.cct/config"
    return f"{key} is read from the process environment, never from settings"


_NOTED: set[str] = set()


def _note(line: str) -> None:
    """One line on stderr, once per process (every launch reads the store several times)."""
    if line not in _NOTED:
        _NOTED.add(line)
        print(f"cct settings: {line}", file=sys.stderr)


class DamagedSettingsError(CctError):
    """The settings file is there but its content cannot be used; `doc` = what could be parsed.

    `newer`: a newer cct wrote it, so this one must never rewrite it, not even as a repair.
    """

    def __init__(self, filename: str, why: str, doc: dict[str, Any] | None = None) -> None:
        """Name the file and the way out."""
        self.doc = doc or {}
        v = self.doc.get("v")
        self.newer = type(v) is int and v > 1
        fix = (
            f"It is v {v}, written by a newer cct; this one never rewrites it. Upgrade cct"
            if self.newer
            else "Fix it by hand, or let the human run any `cct settings set` (it keeps a copy of"
            " the file and the readable rows)"
        )
        super().__init__(f"cct settings: {filename} cannot be used: {why}. {fix}", EXIT_BLOCKED)


def _unknown_scope(row: Any) -> bool:
    """True for a row of a scope kind this version has never heard of (a newer cct's row)."""
    kind = row.get("scope_kind") if isinstance(row, dict) else None
    return isinstance(kind, str) and kind not in dbsmall.SCOPE_KINDS


def _hides_guard(row: dict[str, Any]) -> bool:
    """True when an unknown-scope row may be one that contains an agent (or its key is unusable).

    Skipping such a row would open what it closes, so the file counts as damaged instead.
    """
    from .sandbox import SETTING_KEY

    key = row.get("key")
    return not isinstance(key, str) or key == SETTING_KEY or bool(isolation.guarded_verb(key))


def _split(rows: list[Any]) -> tuple[list[dict[str, Any]], list[Any], list[str]]:
    """(good rows, unknown-scope rows, why each remaining row is damaged)."""
    good: dict[tuple[str, str, str], dict[str, Any]] = {}
    unknown, bad = [], []
    for i, raw in enumerate(rows):
        if _unknown_scope(raw):
            if _hides_guard(raw):
                kind, key = raw["scope_kind"], raw.get("key")
                bad.append(f"row {i}: security key {key!r} in unknown scope kind {kind!r}")
            else:
                unknown.append(raw)
            continue
        try:
            row = dbsmall.check_setting(raw)
        except CctError as e:
            bad.append(f"row {i}: {e}")
            continue
        if _key(row) in good:
            bad.append(f"row {i}: duplicate scoped key {_key(row)}")
        else:
            good[_key(row)] = row
    return list(good.values()), unknown, bad


def _mirror_fleets(cfg: Config) -> list[str] | None:
    """The private fleets the dash mirror names; None when it is there but cannot be read."""
    from . import privacy

    try:
        doc = read_existing(os.path.join(cfg.cct_dir, privacy.MIRROR), {"fleets": []})
    except (OSError, ValueError):
        return None
    fleets = doc.get("fleets") if isinstance(doc, dict) else None
    return [f for f in fleets if isinstance(f, str) and f] if isinstance(fleets, list) else None


def _mirrored_private(cfg: Config) -> list[dict[str, Any]]:
    """The `private` rows of the fleets the dash mirror names.

    A repair must not make a private fleet readable, so it says so when the mirror is unreadable.
    """
    from . import privacy

    fleets = _mirror_fleets(cfg)
    if fleets is None:
        _note(
            f"{os.path.join(cfg.cct_dir, privacy.MIRROR)} cannot be read: private fleets could NOT"
            " be recovered from it; set each one again with `cct org set-private`"
        )
    return [
        {"scope_kind": "fleet", "scope": f, "key": privacy.SETTING_KEY, "value": {"on": True}}
        for f in fleets or []
    ]


def _file(cfg: Config) -> dict[str, Any]:
    """The settings document, unknown-scope rows included; raises when it cannot be used."""
    filename = dbsmall.path(cfg, "settings")
    try:
        with open(filename, encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        return {"v": 1, "settings": []}
    except OSError as e:
        raise usage(f"cct settings: cannot read {filename}: {e}") from None
    except ValueError as e:
        raise DamagedSettingsError(filename, str(e)) from None
    if not text.strip():
        raise DamagedSettingsError(filename, "it is empty (cct never writes an empty file)")
    try:
        doc = dbsmall.object_body(text)
    except CctError as e:
        raise DamagedSettingsError(filename, str(e)) from None
    v, rows = doc.get("v", 1), doc.get("settings")
    if type(v) is not int or v < 1:
        raise DamagedSettingsError(filename, f"v is {v!r}, not a version number", doc)
    if not isinstance(rows, list):
        raise DamagedSettingsError(filename, "settings must be an array", doc)
    _good, unknown, bad = _split(rows)
    if bad:
        raise DamagedSettingsError(filename, "; ".join(bad), doc)
    if v > 1:
        _note(f"{filename} is v {v}, newer than this cct (v 1): read-only until cct is upgraded")
    if unknown:
        kinds = ", ".join(sorted({str(r["scope_kind"]) for r in unknown}))
        _note(f"{filename}: skipped {len(unknown)} row(s) of unknown scope kind {kinds}")
    return doc


def problem(cfg: Config) -> str:
    """Why the settings cannot be read ('' when they can). Read-only, for `cct doctor`."""
    try:
        _rows(cfg)
    except CctError as e:
        return str(e)
    return "" if db.enabled(cfg, "settings") else _missing(cfg)


def _missing(cfg: Config) -> str:
    """Why a settings file that is not there should be ('' when nothing says it ever was)."""
    filename = dbsmall.path(cfg, "settings")
    if os.path.lexists(filename):
        return ""
    signs = sorted(glob.glob(glob.escape(filename) + ".corrupt-*"))[-1:]  # the newest copy
    if os.path.exists(filename + ".lock"):  # only a settings write makes it
        signs.append(filename + ".lock")
    fleets = _mirror_fleets(cfg)
    if fleets is None or fleets:
        signs.append(f"the private-fleet list ({', '.join(fleets or ['unreadable'])})")
    if not signs:
        return ""
    return (
        f"cct settings: {filename} is missing, but it existed ({'; '.join(signs)}): isolation,"
        " private and limits read as unset. Put a good copy back, or set them again"
    )


def _repair(cfg: Config, filename: str, err: DamagedSettingsError) -> dict[str, Any]:
    """Keep a copy of a damaged settings file and return the document of its readable rows.

    The damaged file stays in place until the caller's write replaces it: a missing file means
    "no settings" to every reader, so there must be no moment without one.

    Human only, and audited: a dropped row may be the one that sandboxes an agent or makes its
    fleet private, so an agent must not be able to clear it by breaking the file.
    """
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    isolation._audit(  # noqa: SLF001 -- the one shared audit file
        cfg,
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scope": filename,
            "verb": "settings-repair",
            **isolation.who_fields(who),
            "verdict": "refused" if who else "ok",
        },
    )
    if who:
        raise CctError(f"{err} -- refused here: only the human may ({who})", EXIT_BLOCKED)
    raw = err.doc.get("settings")
    good, unknown, bad = _split(raw if isinstance(raw, list) else [])
    have = {_key(r) for r in good}
    good += [r for r in _mirrored_private(cfg) if _key(r) not in have]
    print(
        f"cct settings: damaged {filename} kept as {keep_copy(filename)}; {len(good)} row(s) kept."
        f" Copy what is missing back from it{': ' + '; '.join(bad) if bad else ''}",
        file=sys.stderr,
    )
    return {**err.doc, "v": 1, "settings": [*good, *unknown]}


def _rows(cfg: Config) -> list[dict[str, Any]]:
    if db.enabled(cfg, "settings"):
        with contextlib.closing(dbsmall.open_store(cfg)) as con:
            rows: list[dict[str, Any]] = dbsmall.settings_doc(con)["settings"]
            return rows
    from typing import cast

    return [
        r for r in cast("list[dict[str, Any]]", _file(cfg)["settings"]) if not _unknown_scope(r)
    ]


def rows(cfg: Config, *, quietly: bool = False) -> list[dict[str, Any]]:
    """Every settings row, read once (for listings that would otherwise read per scope).

    `quietly`: create no file in the DB folder, for a check that asks a store the caller did not.
    """
    if quietly and db.enabled(cfg, "settings"):
        return dbsmall.settings_quietly(cfg)
    return _rows(cfg)


def stored(cfg: Config, kind: str, scope: str, key: str) -> dict[str, Any]:
    """The dict value stored for (kind, scope, key), or `{}` when unset / not a dict.

    The one reader the per-setting modules (limits, sandbox, egress, container) filter over.
    """
    for row in _rows(cfg):
        if (row["scope_kind"], row["scope"], row["key"]) == (kind, scope, key):
            val = row.get("value")
            return dict(val) if isinstance(val, dict) else {}
    return {}


def find(cfg: Config, kind: str, scope: str, key: str) -> dict[str, Any] | None:
    """The whole row for (kind, scope, key), damaged value or not; None when unset."""
    return next((r for r in _rows(cfg) if _key(r) == (kind, scope, key)), None)


def note_damaged(row: dict[str, Any], reads: str, verb: str) -> None:
    """Name a damaged row once per process, with what it reads as and the verb that repairs it."""
    _note(
        f"the {row['key']} row of {row['scope_kind']} {row['scope']} is damaged and {reads};"
        f" set it again with `cct org set-{verb}`"
    )


def _key(row: dict[str, Any]) -> tuple[str, str, str]:
    return row["scope_kind"], row["scope"], row["key"]


def set_value(cfg: Config, kind: str, scope: str, key: str, value: Any) -> dict[str, Any]:
    """Set exactly one scoped value and retain its other fields (and every other row)."""
    row = dbsmall.check_setting({"scope_kind": kind, "scope": scope, "key": key, "value": value})
    if db.enabled(cfg, "settings"):
        if isolation.guarded_verb(key):  # the primary compares this with its own rows
            from . import orgs

            row = {**row, "judged": dbsmall.judged(_rows(cfg), orgs.registry_doc(cfg)[0])}
        return dbsmall.write(cfg, "settings", "set", row)
    filename = dbsmall.path(cfg, "settings")
    with locked(filename):
        try:
            doc = _file(cfg)
        except DamagedSettingsError as e:
            if e.newer:
                raise
            doc = _repair(cfg, filename, e)
        if doc.get("v", 1) > 1:
            raise CctError(
                f"cct settings: {filename} is v {doc['v']}, written by a newer cct; this one only"
                f" reads it. Upgrade cct to change a setting",
                EXIT_BLOCKED,
            )
        unknown = [r for r in doc["settings"] if _unknown_scope(r)]
        rows = {_key(r): r for r in doc["settings"] if not _unknown_scope(r)}
        ident = _key(row)
        row = {**rows.get(ident, {}), **row}
        rows[ident] = row
        doc["settings"] = [*rows.values(), *unknown]
        write_json_atomic(filename, doc, indent=2)
    return row


def set_rows(cfg: Config, new: list[dict[str, Any]]) -> None:
    """Set several whole rows in ONE write: one transaction on the primary, or one file replace."""
    new = [dbsmall.check_setting(r) for r in new]
    if db.enabled(cfg, "settings"):
        from . import dbq, orgs

        who = dbq.writer_label(cfg)
        seen = {_key(r): r for r in _rows(cfg)}
        registry = orgs.registry_doc(cfg)[0]
        ops = []
        for row in new:
            args = row
            if isolation.guarded_verb(row["key"]):
                # the primary judges each op AFTER the ones before it: so is it judged here
                args = {**row, "judged": dbsmall.judged(list(seen.values()), registry)}
            seen[_key(row)] = row
            ops.append(db.make_op(cfg, "settings", "set", args, writer=who))
        dbsmall.refresh(cfg, orgs.write_ops(cfg, "settings set", ops, atomic=True))
        return
    filename = dbsmall.path(cfg, "settings")
    with locked(filename):
        doc = _file(cfg)
        rows = {_key(r): r for r in doc["settings"]}
        rows.update({_key(r): r for r in new})
        doc["settings"] = list(rows.values())
        write_json_atomic(filename, doc, indent=2)


def command(cfg: Config, argv: list[str]) -> int:
    """Dispatch the scoped settings CLI."""
    from .cli import _take_flags

    opts, rest = _take_flags(
        argv,
        {"--fleet": "fleet", "--org": "org", "--account": "account"},
        {"--global": "global", "--json": "json"},
    )
    scopes = [
        (kind, "" if kind == "global" else opts[kind])
        for kind in dbsmall.SCOPE_KINDS
        if kind in opts
    ]
    if len(scopes) > 1 or not rest:
        raise usage(USAGE)
    kind, scope = scopes[0] if scopes else ("global", "")
    sub, args = rest[0], rest[1:]
    if sub == "set" and len(args) == 2:
        isolation.refuse_generic(args[0])
        if hint := profile_key_hint(args[0]):
            raise usage(f"cct settings: refused: {hint}")
        value: Any = args[1]
        if opts.get("json"):
            try:
                value = json.loads(value)
            except ValueError:
                raise usage("cct settings set: --json needs a JSON value") from None
        print(dbsmall.encode(set_value(cfg, kind, scope, args[0], value)))
        return 0
    if sub == "get" and len(args) == 1:
        ident = (kind, scope, args[0])
        row = next((r for r in _rows(cfg) if _key(r) == ident), None)
        if row is None:
            raise usage(f"cct settings: no {kind} setting {args[0]!r} in {scope or 'global'}")
        hint = profile_key_hint(args[0])
        print(dbsmall.encode({"value": row["value"], "ignored": hint} if hint else row["value"]))
        return 0
    if sub == "ls" and not args:
        rows = [r for r in _rows(cfg) if not scopes or _key(r)[:2] == (kind, scope)]
        rows = [{**r, "ignored": h} if (h := profile_key_hint(r["key"])) else r for r in rows]
        print(dbsmall.encode(sorted(rows, key=_key)))
        return 0
    raise usage(USAGE)
