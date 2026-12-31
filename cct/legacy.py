"""Old names this installation still reads: `legacy-names.json`, packed beside this module.

A tree without the file knows no old names. The file also holds deny entries, so it fails closed:
a broken file is an error, and so is a missing one where the account's own `~/.cct/config` says
`CCT_LEGACY_NAMES=required`. That setting can only demand the file. No setting names another file
or adds an entry: a human label gives the rights of the human.

Nothing is read at import, because the guards import modules that use this one. The first question
reads the file, and a caller that cannot get its answer must refuse.
"""

from __future__ import annotations

import functools
import json
import os
from typing import Any

from .errors import CctError

__all__ = ["FILE", "LegacyError", "expected", "names", "read_report", "renamed"]

FILE = "legacy-names.json"
_LISTS = (
    "blocked_suffixes",
    "browserless_hosts",
    "bus_files",
    "call_names",
    "human_labels",
    "marker_files",
    "roster_files",
    "secret_dirs",
)
_MAPS = ("flags", "ref_types", "report_keys", "routes")  # old name -> new name


class LegacyError(CctError):
    """The old names cannot be read, so nothing that depends on them may be allowed."""


def _read() -> bytes | None:
    """The packed file, None when this build has none.

    The module's own loader reads it, so a checkout, a wheel and the single file work alike.
    (`importlib.resources` does the same, but its import adds 30 ms to every cct start.)
    """
    loader: Any = __spec__.loader
    try:
        return bytes(loader.get_data(os.path.join(os.path.dirname(__file__), FILE)))
    except FileNotFoundError:
        return None
    except OSError as e:
        if type(e) is OSError and e.errno == 0:  # what zipimport raises for a missing member
            return None
        raise LegacyError(f"cct: {FILE} cannot be read ({type(e).__name__})") from None


def _required() -> bool:
    """True when the account's own config demands the file. Nothing comes from the caller's env."""
    from . import secretprov  # lazy: only a tree without the file asks

    try:
        want = secretprov.own_env().get("CCT_LEGACY_NAMES", "")
    except secretprov.SecretError:
        return False  # no account entry, so no config that could demand it
    if want not in ("", "required"):
        raise LegacyError("cct: CCT_LEGACY_NAMES must be `required` or unset")
    return want == "required"


@functools.lru_cache(maxsize=1)
def _load() -> dict[str, Any]:
    raw = _read()
    if raw is None:
        if _required():
            raise LegacyError(f"cct: {FILE} is missing, and CCT_LEGACY_NAMES=required demands it")
        return {**{k: [] for k in _LISTS}, **{k: {} for k in _MAPS}}
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if not isinstance(data, dict) or set(data) != {*_LISTS, *_MAPS}:
        raise LegacyError(f"cct: {FILE} is broken")
    words = [w for k in _LISTS for w in (data[k] if isinstance(data[k], list) else [None])]
    for k in _MAPS:
        words += [w for kv in data[k].items() for w in kv] if isinstance(data[k], dict) else [None]
    if not all(isinstance(w, str) and w for w in words):
        raise LegacyError(f"cct: {FILE} is broken")
    return data


def expected() -> bool:
    """True when this installation has the file of old names; LegacyError when it must and has not.

    A plugin with a file of its own asks this, so that a forgotten copy is noticed there too.
    """
    _load()
    return _read() is not None


def names(kind: str) -> tuple[str, ...]:
    """The old names of one kind (a key of the file), () in a tree without the file."""
    return tuple(_load()[kind])


def renamed(kind: str) -> dict[str, str]:
    """{old name: new name} of one kind that maps, {} in a tree without the file; a copy."""
    return dict(_load()[kind])


def read_report(rep: dict[str, Any]) -> dict[str, Any]:
    """`rep` in place, a field under its new name moved to the name this cct works with.

    Machines update one by one, so a report may already carry the new name. When both are there,
    the new one counts: only a newer writer sets it.
    """
    for old, new in _load()["report_keys"].items():
        if new in rep:
            rep[old] = rep.pop(new)
    return rep
