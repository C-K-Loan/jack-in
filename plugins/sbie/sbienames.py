r"""The names boxd and boxproxy use for things outside the code: folder, pipe, tasks, closed files.

The defaults below are neutral. A tree may carry `live-names.json` beside this module; then ITS
names count, all of them. It lies in the code folder (admin-write on the box host) and no setting
points to another file. The values go into Sandboxie rules and into scripts, so each has a strict
shape, and a file that is broken in any way is an error, never "no names": nothing starts on it.

Imports nothing from `cct`: boxd runs from a copy of this folder alone.
"""

from __future__ import annotations

import functools
import json
import ntpath
import os
import re
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "FILE",
    "Names",
    "NamesError",
    "code",
    "is_busy",
    "load",
    "parse",
    "present",
    "root_files",
]

FILE = "live-names.json"
CODES = ("user_busy", "user_held", "box_not_windows")
# What a reader takes for "stop, a human needs the machine", whatever name an older or newer boxd
# gives it. etc/org-agent/cct-box.js holds the same shape. `wsb_busy` is an ordinary error.
STOP_SHAPE = re.compile(r"(?!wsb_)[a-z0-9]+_(?:busy|held|not_windows)")
_BUSY = re.compile(r"(?!wsb_)[a-z0-9]+_busy")

_WORD = re.compile(r"[A-Za-z0-9-]{1,60}")
_ROOT = re.compile(r"C:\\ProgramData\\[A-Za-z0-9-]{1,60}")
# a bare file name. A comma would make Sandboxie read the text before it as a program name, and
# the rule would then close nothing for every other program.
_BARE = re.compile(r"[^\\:/|,!<>\"=%@?*\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]{1,100}")
_BOX = re.compile(r"[a-z0-9_-]{1,40}")


class NamesError(ValueError):
    """The file of names cannot be used, so nothing that depends on it may start."""


@dataclass(frozen=True)
class Names:
    """One set of names; the defaults are what a tree without the file uses."""

    data_root: str = r"C:\ProgramData\cct-box"
    pipe: str = "cct-boxd"
    firewall_task: str = "CCT-CellFirewall"
    boxd_task: str = "CCT-Boxd"
    # files in `C:\` closed by name (`*` at the end = any ending); Windows itself writes this one
    closed_root_files: tuple[str, ...] = ("DumpStack.log",)
    closed_program_data: tuple[str, ...] = ()
    # top-level names on a data drive, under a first letter that has to stay open
    closed_drive_names: dict[str, tuple[str, ...]] = field(default_factory=dict)
    never_boxes: tuple[str, ...] = ()  # box names refused on top of the Cell_NN shape
    codes: dict[str, str] = field(default_factory=lambda: {c: c for c in CODES})

    @property
    def boxd_dir(self) -> str:
        """Boxd's data folder."""
        return self.data_root + r"\boxd"

    def same_dir(self, path: str) -> bool:
        """True when `path` is boxd's data folder, however it is spelled."""
        return ntpath.normcase(ntpath.normpath(path)) == ntpath.normcase(self.boxd_dir)


def _bare(value: Any, *, star: bool = False) -> bool:
    """A plain name; with `star` also one `*` as the last of at least four characters."""
    if not isinstance(value, str) or value != value.strip():
        return False
    if star and value.endswith("*"):
        value = value[:-1]
        if len(value) < 3:
            return False
    return _BARE.fullmatch(value) is not None


def _text(rx: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and rx.fullmatch(value) is not None


def _is_list(value: Any, ok: Any) -> bool:
    return isinstance(value, list) and all(ok(v) for v in value)


def _drive_names_ok(value: Any) -> bool:
    return isinstance(value, dict) and all(
        re.fullmatch("[a-z0-9]", key)
        and _is_list(names, lambda v, key=key: _bare(v) and v[0].lower() == key)
        for key, names in value.items()
    )


def _codes_ok(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == set(CODES)
        and all(_text(STOP_SHAPE, v) for v in value.values())
        and _text(_BUSY, value["user_busy"])
    )


def _root_files_ok(value: Any) -> bool:
    return _is_list(value, lambda n: _bare(n, star=True))


_CHECKS = {
    "data_root": lambda v: _text(_ROOT, v),
    "pipe": lambda v: _text(_WORD, v),
    "firewall_task": lambda v: _text(_WORD, v),
    "boxd_task": lambda v: _text(_WORD, v),
    "closed_root_files": _root_files_ok,
    "closed_program_data": lambda v: _is_list(v, _bare),
    "closed_drive_names": _drive_names_ok,
    "never_boxes": lambda v: _is_list(v, lambda n: _text(_BOX, n)),
    "codes": _codes_ok,
}


def parse(raw: bytes) -> Names:
    """The names in `raw`; NamesError (naming the key, never the value) unless all are right."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):  # the latter: nested too deep
        raise NamesError(f"{FILE} is not JSON") from None
    if not isinstance(data, dict) or set(data) != set(_CHECKS):
        raise NamesError(f"{FILE} must hold exactly: {', '.join(_CHECKS)}")
    for key, ok in _CHECKS.items():
        if not ok(data[key]):
            raise NamesError(f"{FILE}: {key} is refused")
    return Names(
        **{
            **data,
            "closed_root_files": tuple(data["closed_root_files"]),
            "closed_program_data": tuple(data["closed_program_data"]),
            "closed_drive_names": {k: tuple(v) for k, v in data["closed_drive_names"].items()},
            "never_boxes": tuple(data["never_boxes"]),
        }
    )


def root_files(raw: Any) -> tuple[tuple[str, ...], str]:
    """`(names, '')` for config.json's own `closed_root_files` (absent = none), else `((), why)`.

    The same shape as in the file, and the reason never repeats a name.
    """
    if raw is None:
        return (), ""
    if not _root_files_ok(raw):
        return (), "closed_root_files must be a list of plain file names (one * at the end is fine)"
    return tuple(raw), ""


def _read() -> bytes | None:
    """The file's bytes, None when this tree has none; NamesError when it cannot be read."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), FILE), "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise NamesError(f"{FILE} cannot be read ({type(exc).__name__})") from None


def present() -> bool:
    """True when this tree carries the file."""
    return _read() is not None


@functools.lru_cache(maxsize=1)
def load() -> Names:
    """The names this process uses, read once."""
    raw = _read()
    return Names() if raw is None else parse(raw)


def code(name: str) -> str:
    """The error code sent for `name` (one of CODES)."""
    return load().codes[name]


def is_busy(error: object) -> bool:
    """True when `error` is boxd's "a human is busy" code, under its old or its new name."""
    return isinstance(error, str) and _BUSY.fullmatch(error) is not None
