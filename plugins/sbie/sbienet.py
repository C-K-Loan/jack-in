r"""Per-box, per-exe internet exceptions (`config.json` `network_exceptions`), strictly validated.

Every Cell box has `AllowNetworkAccess=*,n`: no network at all. The user OKed ONE exception
(2026-12-18): Example Party App 3 in Cell_44, so phones can join a room on rooms.example. It is an
explicit allowlist in boxd's admin-written `config.json`:

    {"network_exceptions": [{"box": "Cell_44",
                             "path": "D:\\CellApps\\<id>\\The Example Party App 3.exe",
                             "sha256": "<64 hex>", "why": "..."}]}

The exception is ONE file: `path` is the full path as the box sees it and `sha256` its content.
A bare file name is refused, because the cell chooses names: another exe of that name (from another
item, or a copy a boxed process made) must not inherit the exception.

Three layers must agree, and each refuses what it does not expect (docs/SBIE-NETEXC.md):
1. Sandboxie (matches the image NAME only, it knows no paths): the render adds
   `AllowNetworkAccess=<exe>,y` to THAT box only (syntax and the
   per-program override of the blanket gate: https://sandboxie-plus.com/wfpsupport/, section
   AllowNetworkAccess). `sbieiso` (the ini file) and `sbielive` (what the driver loaded)
   refuse any other `AllowNetworkAccess ...,y` line, in any box, and a missing expected one.
2. boxd's launch asks the firewall helper for `internet_only` instead of `block` for that
   (box, path) pair, and only while the file still has the pinned sha256. boxd also refuses
   `install` into a box that has an exception: no new code joins it there.
3. The SYSTEM helper refuses `internet_only` unless the (box, path) pair is in ITS OWN admin-written
   `CellFirewall-netexc.json`: boxd's config alone can never open the network.

What this cannot close: layer 1 goes by name, so a process ALREADY running in the excepted box can
copy itself to a new path under that name and has no firewall rule there. Such a box holds the one
excepted program and nothing else, and is locked (docs/SBIE-NETEXC.md).
"""

from __future__ import annotations

import ntpath
import re
from dataclasses import dataclass
from typing import Any

__all__ = [
    "MAX_EXCEPTIONS",
    "NetExc",
    "allow_line",
    "audit_lines",
    "box_has",
    "find",
    "lines_for",
    "parse",
    "section_problems",
]

MAX_EXCEPTIONS = 4
BOX = re.compile(r"^Cell_[0-9]{2}\Z")
# a bare file name: no path separators, no wildcards, no `,` (it is the `exe,y` separator),
# no `:` (stream), no quotes or shell metacharacters, must end in .exe
EXE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ ()+&'!#@=~-]{0,98}\.exe$", re.IGNORECASE)
# its folder: a plain absolute path, every part starting and ending like a real Windows name
FOLDER = re.compile(
    r"[C-Z]:(?:\\(?:[A-Za-z0-9._()\[\]+,'&!#@%=~ -]*[A-Za-z0-9_()\[\]+'&!#@%=~-]))+"
)
SHA = re.compile(r"[0-9a-f]{64}")
PATH_MAX = 400
WHY_MAX = 120
BLOCK_ALL = "*,n"


@dataclass(frozen=True)
class NetExc:
    """One allowed file in one box; `why` is only for the audit line."""

    box: str
    path: str  # as the box sees it, `D:\\CellApps\\...\\x.exe`
    sha256: str
    why: str = ""

    @property
    def exe(self) -> str:
        """The bare file name: all that Sandboxie's `AllowNetworkAccess` can match."""
        return ntpath.basename(self.path)


def _path_ok(path: str) -> bool:
    """True for a plain absolute box-view path of an .exe (no `..`, `/`, stream or wildcard)."""
    folder, exe = ntpath.split(path)
    return bool(len(path) <= PATH_MAX and FOLDER.fullmatch(folder) and EXE.fullmatch(exe))


def _entry(i: int, e: Any) -> NetExc | str:
    """One validated entry, or the reason it is refused."""
    if not isinstance(e, dict) or set(e) - {"box", "path", "sha256", "why"}:
        return f"network_exceptions[{i}]: an object with box, path, sha256, why"
    box, path, sha, why = e.get("box"), e.get("path"), e.get("sha256"), e.get("why", "")
    if not isinstance(box, str) or not BOX.fullmatch(box):
        return f"network_exceptions[{i}]: box must be Cell_NN"
    if not isinstance(path, str) or not _path_ok(path):
        return f"network_exceptions[{i}]: path must be the full path of an .exe as the box sees it"
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        return f"network_exceptions[{i}]: sha256 must be 64 lower-case hex digits"
    if not isinstance(why, str) or len(why) > WHY_MAX or not why.isprintable():
        return f"network_exceptions[{i}]: why must be short printable text"
    return NetExc(box, path, sha, why)


def parse(raw: Any) -> tuple[tuple[NetExc, ...], str]:
    """`(exceptions, '')` or `((), why)`: ONE bad entry refuses the whole list (fail closed)."""
    if raw is None:
        return (), ""
    if not isinstance(raw, list) or len(raw) > MAX_EXCEPTIONS:
        return (), f"network_exceptions: a list of at most {MAX_EXCEPTIONS} entries"
    out: list[NetExc] = []
    for i, e in enumerate(raw):
        got = _entry(i, e)
        if isinstance(got, str):
            return (), got
        if allow_line(got.exe).casefold() in {v.casefold() for v in lines_for(got.box, tuple(out))}:
            return (), f"network_exceptions[{i}]: duplicate"
        out.append(got)
    return tuple(out), ""


def allow_line(exe: str) -> str:
    """The Sandboxie.ini value: `AllowNetworkAccess=<exe>,y` (value part)."""
    return f"{exe},y"


def lines_for(box: str, exceptions: tuple[NetExc, ...]) -> list[str]:
    """The `AllowNetworkAccess` values `box` must carry besides `*,n` (empty for most boxes)."""
    return [allow_line(x.exe) for x in exceptions if x.box.casefold() == box.casefold()]


def box_has(box: str, exceptions: tuple[NetExc, ...]) -> bool:
    """True when `box` holds an excepted program (then nothing may be installed into it)."""
    return bool(lines_for(box, exceptions))


def find(box: str, path: str, exceptions: tuple[NetExc, ...]) -> NetExc | None:
    """The exception for this box and this FULL box-view path (case-blind, as Windows), or None."""
    for x in exceptions:
        if x.box.casefold() == box.casefold() and x.path.casefold() == path.casefold():
            return x
    return None


def section_problems(name: str, values: list[str], exceptions: tuple[NetExc, ...]) -> list[str]:
    """Problems of the `AllowNetworkAccess` values of one box section (`values` = the raw values).

    Allowed: `*,n` and exactly the allowlisted `<exe>,y` lines of THIS box (each present).
    Anything else (a template-wide or unlisted `...,y`, a bare `y`) is refused.
    """
    want = {v.casefold() for v in lines_for(name, exceptions)}
    have = {v.replace(" ,", ",").strip().casefold() for v in values}
    out = [f"{name}: missing AllowNetworkAccess=*,n"] if BLOCK_ALL not in have else []
    out.extend(
        f"{name}: AllowNetworkAccess={v} is not an allowlisted network exception"
        for v in values
        if v.replace(" ,", ",").strip().casefold() not in want | {BLOCK_ALL}
    )
    out.extend(
        f"{name}: missing AllowNetworkAccess={v}"
        for v in lines_for(name, exceptions)
        if v.casefold() not in have
    )
    return out


def audit_lines(exceptions: tuple[NetExc, ...]) -> list[dict[str, Any]]:
    """One audit record per exception, written at boxd start."""
    return [
        {"verb": "start", "ok": True, "note": "network_exception", "box": x.box,
         "path": x.path, "sha256": x.sha256, "why": x.why}
        for x in exceptions
    ]  # fmt: skip
