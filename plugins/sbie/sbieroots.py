r"""The three host roots of the cell boxes, from boxd's `config.json` (one block, `roots`).

`stage_root` (installers, first-contact output, `_wsb`), `apps_root` (install targets) and
`box_root` (Sandboxie's FileRootPath parent, `Cell_nn` below it). No layout is assumed: a `roots`
block must name all three, and a `config.json` without one is an error (`from_mapping`), so boxd
says the feature is unconfigured instead of adopting somebody else's disks. `DEFAULT_ROOTS` is
only the reference layout `plugins/sbie/etc/Cell.ini.template` is written for.
Everything derived (the
`_wsb` dir, the `_log` dirs, the firewall roots, the closed lines the startup check requires)
comes from these three strings: see `sbieiso` and `plugins/sbie/etc/render.py`.
Pure text: nothing here
touches the disk.

`roots` is EITHER that one object (one set covering every cell, the original form, unchanged) OR a
list of sets, each for a range of cells (docs/SBIE-ROOTS.md, "Per cell range"):

    [{"cells": "01-40", "stage": "D:\\CellStage", "apps": "D:\\CellApps", "box": "D:\\Sandbox",
      "max_item_gb": 20},
     {"cells": "41-48", "stage": "C:\\CellStage", "apps": "C:\\CellApps", "box": "C:\\Sandbox",
      "min_item_gb": 20}]

Everything that uses roots asks `.for_box("Cell_NN")` (a plain `Roots` answers itself): a box only
ever sees ITS set's stage/apps: the other sets' paths on C: and on its own drives are closed in its
ini section (`Roots.closed_extra`), every other drive is closed whole as before.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "DEFAULT_ROOTS",
    "GB",
    "KEYS",
    "RootSet",
    "RootSets",
    "Roots",
    "RootsError",
    "check_quarantine",
    "firewall_json",
    "from_mapping",
]

GB = 1 << 30  # an item's "GB" is GiB, like every other size in boxd
MAX_SETS = 8
CELL = re.compile(r"^Cell_([0-9]{2})$")
_CELLS = re.compile(r"^(\d{1,2})(?:-(\d{1,2}))?$")
# a set's keys: the short names (as the user writes them) or the `_root` names of the single object
_SET_KEYS = {"stage": "stage_root", "apps": "apps_root", "box": "box_root"}
_SET_BOUNDS = ("min_item_gb", "max_item_gb")

KEYS = ("stage_root", "apps_root", "box_root")

# What boxd says (and refuses to start on) when `config.json` names no roots block at all: the
# Sandboxie feature is then clearly unconfigured, there is no built-in layout to fall back to.
NO_ROOTS = (
    "roots: not configured: config.json needs a `roots` block naming stage_root, apps_root"
    " and box_root (docs/SBIE-ROOTS.md)"
)


_PATH = re.compile(r"^([C-Z]):\\([A-Za-z0-9._()+ -]+\\)*[A-Za-z0-9._()+ -]+$")
# a root may not sit in (or be) a tree the boxes close or hide, or one that is not ours
_FORBIDDEN = (
    "c:\\users",
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
    "c:\\$recycle.bin",
    "c:\\system volume information",
)
_MAX = 120


class RootsError(ValueError):
    """A root that is not an absolute local drive path, or that overlaps another."""


def _lower(p: str) -> str:
    return p.casefold()


def _inside(child: str, parent: str) -> bool:
    c, p = _lower(child), _lower(parent)
    return c == p or c.startswith(p + "\\")


def _check_one(key: str, value: object) -> str:
    if not isinstance(value, str) or len(value) > _MAX:
        raise RootsError(f"{key}: not a path string")
    if not _PATH.fullmatch(value) or any(part in (".", "..") for part in value.split("\\")):
        raise RootsError(f"{key}: must be an absolute local path like C:\\Name (no .., UNC, /)")
    if any(part.endswith((".", " ")) or not part.strip() for part in value.split("\\")[1:]):
        raise RootsError(f"{key}: a path part ends in a dot or space")
    if any(_inside(value, bad) for bad in _FORBIDDEN):
        raise RootsError(f"{key}: inside a tree the boxes close or hide")
    return value


def check_quarantine(value: object) -> str:
    r"""Boxd's `quarantine`: the dir `items` lists and `install` copies an item from.

    `None` (a `config.json` without the key) = `''`: not configured, so nothing is listed and every
    install is refused `quarantine_unset`. A value is a UNC dir (`\\host\share\dir`) or an absolute
    local one (`D:\Name`); it is the only UNC path boxd ever reads. No `.`/`..` part, no part that
    ends in a dot or a space, no `/`, no Win32 device namespace (`\\?\`, `\\.\`), and a local one
    may not sit in a tree the boxes close or hide (`C:\Windows`, `C:\Program Files*`,
    `C:\ProgramData`, `C:\Users`, ...), the same rule the roots follow.
    """
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > _MAX:
        raise RootsError("quarantine: not a path string")
    parts = value.split("\\")
    unc = len(parts) > 3 and parts[0] == "" and parts[1] == "" and bool(parts[2])
    if unc and not parts[2].isprintable():
        raise RootsError("quarantine: the host holds a control character")
    if unc and parts[2] in ("?", "."):  # \\?\C:\Windows, \\.\pipe\x: a device, not a share
        raise RootsError(r"quarantine: a device path (\\?\ or \\.\) is not a quarantine dir")
    if not unc and not _PATH.fullmatch(value):
        raise RootsError(
            r"quarantine: must be \\host\share\dir (or an absolute local path like D:\Name)"
        )
    if not unc and any(_inside(value, bad) for bad in _FORBIDDEN):
        raise RootsError("quarantine: inside a tree the boxes close or hide")
    tail = parts[3:] if unc else parts  # a UNC's host is checked above; its share/dirs are not
    if any(
        not part
        or not part.isprintable()
        or "/" in part
        or part in (".", "..")
        or part != part.rstrip(". ")
        for part in tail
    ):
        raise RootsError("quarantine: a path part is empty, . or .., or ends in a dot or a space")
    return value


@dataclass(frozen=True)
class Roots:
    """Three named host roots; every one is required (checked ones: `from_mapping`)."""

    stage_root: str
    apps_root: str
    box_root: str
    # paths of the OTHER sets this set's boxes must not read (ClosedFilePath, see `RootSets`)
    closed_extra: tuple[str, ...] = ()

    def for_box(self, box: str) -> Roots:  # noqa: ARG002 - the one set covers every box
        """The roots of `box`: a single object is the set of every cell."""
        return self

    def size_refusal(self, box: str, gb: float) -> str | None:  # noqa: ARG002
        """No size rule without sets."""
        return None

    def info(self) -> list[dict[str, object]]:
        """No sets to show: `status` stays as it was."""
        return []

    @property
    def wsb(self) -> str:
        """First-contact (Windows Sandbox) work dir."""
        return f"{self.stage_root}\\_wsb"

    def log_dir(self, target: str) -> str:
        """The unpacker's log dir for an install target."""
        return f"{target}\\_log"

    def box(self, box: str) -> str:
        """The box's FileRootPath on the host."""
        return f"{self.box_root}\\{box}"

    @property
    def firewall(self) -> re.Pattern[str]:
        """Allowed firewall exes: group 1 = the `Cell_nn` of a box-root path, else None."""
        box, stage, apps = (re.escape(p) for p in (self.box_root, self.stage_root, self.apps_root))
        return re.compile(rf"(?:{box}\\(Cell_\d{{2}})|{stage}|{apps})\\[^\\]", re.IGNORECASE)


# the reference layout `plugins/sbie/etc/Cell.ini.template` is written for: the renderer's
# default, never boxd's (a config.json with no `roots` block is refused, see `from_mapping`)
DEFAULT_ROOTS = Roots("D:\\CellStage", "D:\\CellApps", "D:\\Sandbox")


def _drive(path: str) -> str:
    return path[0].upper()


def _cells_text(first: int, last: int) -> str:
    return f"{first:02d}" if first == last else f"{first:02d}-{last:02d}"


@dataclass(frozen=True)
class RootSet:
    """One set of roots for cells `first..last`, with optional item-size bounds (GiB).

    `max_item_gb` is inclusive (an item of exactly that size fits), `min_item_gb` exclusive (an item
    must be LARGER): 20 GB exactly goes to the max set, so no item fits two sets.
    """

    first: int
    last: int
    roots: Roots
    min_gb: float | None = None
    max_gb: float | None = None

    @property
    def cells(self) -> str:
        """`01-40` (or `05` for a single cell)."""
        return _cells_text(self.first, self.last)

    def accepts(self, gb: float) -> bool:
        """Whether an item of `gb` GiB may be installed into this set's cells."""
        return (self.min_gb is None or gb > self.min_gb) and (
            self.max_gb is None or gb <= self.max_gb
        )

    def info(self) -> dict[str, object]:
        """What a cell may learn: the range, the drive and the size bounds (never a host path)."""
        out: dict[str, object] = {"cells": self.cells, "disk": _drive(self.roots.apps_root) + ":"}
        if self.min_gb is not None:
            out["min_item_gb"] = self.min_gb
        if self.max_gb is not None:
            out["max_item_gb"] = self.max_gb
        return out


@dataclass(frozen=True)
class RootSets:
    """Roots per cell range; same `.for_box` / `.size_refusal` surface as a single `Roots`."""

    sets: tuple[RootSet, ...]

    def get(self, box: str) -> RootSet | None:
        """The set whose range holds `Cell_NN`, else None."""
        m = CELL.fullmatch(box)
        n = int(m.group(1)) if m else -1
        return next((s for s in self.sets if s.first <= n <= s.last), None)

    def for_box(self, box: str) -> Roots:
        """The roots `box` may use; the other sets' paths it must not read are `closed_extra`."""
        mine = self.get(box)
        if mine is None:
            raise RootsError(f"no root set covers {box[:12]}")
        own = {p.casefold() for p in _paths(mine.roots)}
        drives = {_drive(mine.roots.stage_root), _drive(mine.roots.apps_root)}
        extra: list[str] = []
        for other in self.sets:
            r = other.roots
            for p, shown in ((r.stage_root, r.stage_root), (r.apps_root, r.apps_root),
                             (r.box_root, r.box_root + "\\")):  # fmt: skip
                near = _drive(p) == "C" or _drive(p) in drives
                if near and p.casefold() not in own and shown not in extra:
                    extra.append(shown)
        return Roots(mine.roots.stage_root, mine.roots.apps_root, mine.roots.box_root, tuple(extra))

    def uncovered(self, boxes: list[str]) -> list[str]:
        """The boxes (`Cell_NN`) no set covers."""
        return [b for b in boxes if self.get(b) is None]

    def size_refusal(self, box: str, gb: float) -> str | None:
        """None when an item of `gb` GiB belongs in `box`'s set, else the text for the refusal."""
        mine = self.get(box)
        if mine is not None and mine.accepts(gb):
            return None
        use = [s.cells for s in self.sets if s.accepts(gb)]
        where = "cells " + ", ".join(use) if use else "no cell range takes this size"
        return f"item {gb:.1f} GB does not belong in {box}: use {where}"

    def info(self) -> list[dict[str, object]]:
        """The sets as `status` shows them to a cell."""
        return [s.info() for s in self.sets]

    def use_cells(self, gb: float) -> str:
        """The cell ranges an item of `gb` GiB may go to (`items` lists it per item)."""
        return ", ".join(s.cells for s in self.sets if s.accepts(gb)) or "none"


def _paths(r: Roots) -> tuple[str, str, str]:
    return (r.stage_root, r.apps_root, r.box_root)


def firewall_json(roots: Roots | RootSets) -> dict[str, object]:
    """The `CellFirewall-roots.json` content: the old flat object, or `{"sets": [...]}`."""
    if isinstance(roots, Roots):
        return {
            "stage_root": roots.stage_root,
            "apps_root": roots.apps_root,
            "box_root": roots.box_root,
        }
    return {
        "sets": [
            {
                "cells": s.cells,
                "stage_root": s.roots.stage_root,
                "apps_root": s.roots.apps_root,
                "box_root": s.roots.box_root,
            }
            for s in roots.sets
        ]
    }


def _single(raw: dict[object, object]) -> Roots:
    for k in raw:
        if k not in KEYS:
            raise RootsError(f"roots: unknown key {str(k)[:40]}")
    for k in KEYS:
        if k not in raw:
            raise RootsError(f"roots: {k} is missing (a block names all three)")
    vals = {k: _check_one(k, raw[k]) for k in KEYS}
    roots = Roots(vals["stage_root"], vals["apps_root"], vals["box_root"])
    names = list(KEYS)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            if _inside(vals[a], vals[b]) or _inside(vals[b], vals[a]):
                raise RootsError(f"roots: {a} and {b} overlap")
    return roots


def _range(i: int, text: object) -> tuple[int, int]:
    m = _CELLS.match(text) if isinstance(text, str) else None
    if not m:
        raise RootsError(f"roots[{i}]: cells must be NN or NN-MM (cell numbers)")
    first = int(m.group(1))
    last = int(m.group(2) or first)
    if not 1 <= first <= last <= 99:
        raise RootsError(f"roots[{i}]: cells must run 01..99, low to high")
    return first, last


def _bound(i: int, key: str, v: object) -> float | None:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 100_000:
        raise RootsError(f"roots[{i}]: {key} must be a number of GB above 0")
    return float(v)


def _one_set(i: int, e: object) -> RootSet:
    if not isinstance(e, dict):
        raise RootsError(f"roots[{i}]: not an object")
    allowed = {"cells", *_SET_KEYS, *_SET_KEYS.values(), *_SET_BOUNDS}
    for k in e:
        if k not in allowed:
            raise RootsError(f"roots[{i}]: unknown key {str(k)[:40]}")
    first, last = _range(i, e.get("cells"))
    paths: dict[object, object] = {}
    for short, long in _SET_KEYS.items():
        if short in e and long in e:
            raise RootsError(f"roots[{i}]: {short} and {long} both given")
        if short not in e and long not in e:
            raise RootsError(f"roots[{i}]: {short} is missing (a set names all three roots)")
        paths[long] = e.get(short, e.get(long))
    try:
        roots = _single(paths)
    except RootsError as exc:
        raise RootsError(f"roots[{i}]: {str(exc).removeprefix('roots: ')}") from exc
    lo, hi = (_bound(i, k, e.get(k)) for k in _SET_BOUNDS)
    if lo is not None and hi is not None and lo >= hi:
        raise RootsError(f"roots[{i}]: min_item_gb must be below max_item_gb")
    return RootSet(first, last, roots, lo, hi)


def _sets(raw: list[object]) -> RootSets:
    if not 1 <= len(raw) <= MAX_SETS:
        raise RootsError(f"roots: a list of 1 to {MAX_SETS} sets")
    sets = tuple(_one_set(i, e) for i, e in enumerate(raw))
    for i, a in enumerate(sets):
        for b in sets[i + 1 :]:
            if a.first <= b.last and b.first <= a.last:
                raise RootsError(f"roots: cells {a.cells} and {b.cells} overlap")
            _cross(a, b)
    return RootSets(tuple(sorted(sets, key=lambda s: s.first)))


def _cross(a: RootSet, b: RootSet) -> None:
    """Two sets may share a path exactly, but never nest or overlap (a box would see the other)."""
    for p in _paths(a.roots):
        for q in _paths(b.roots):
            same = p.casefold() == q.casefold()
            if not same and (_inside(p, q) or _inside(q, p)):
                raise RootsError(f"roots: cells {a.cells} and {b.cells} have overlapping roots")


def from_mapping(raw: object) -> Roots | RootSets:
    """Validated roots from the `roots` value of boxd's config.json; there is no default layout.

    One object = one set for every cell (the original form); a list = sets per cell range; both name
    all three roots. Raises `RootsError` for a missing block (`None`), a block with a missing key,
    anything that is not an absolute local drive path (A:/B: and UNC are refused, `..` too), a path
    in a tree the boxes close, roots that overlap each other, or cell ranges that are malformed or
    overlap.
    """
    if raw is None:
        raise RootsError(NO_ROOTS)
    if isinstance(raw, list):
        return _sets(raw)
    if not isinstance(raw, dict):
        raise RootsError("roots: not an object or a list of sets")
    return _single(raw)
