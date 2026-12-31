r"""Archives for W2b: volume sets, 7-Zip listing verdicts, and the boxed 7-Zip console.

Pure except `BoxUnpacker`, which only builds argv and asks the `Runner` to run it INSIDE the box:
7-Zip never runs on the host. The console is a pinned `7z.exe` + `7z.dll` (see `sbiecfg`); `.iso`
is extracted with it read-only, nothing is mounted.
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "ArchiveSet",
    "BoxUnpacker",
    "Unpacker",
    "archive_sets",
    "box_host_path",
    "is_archive_name",
    "parse_listing",
    "safe_arg",
]

SINGLE_EXT = (".7z", ".zip", ".iso", ".rar")
RAR_PART = re.compile(r"^(?P<stem>.+)\.part(?P<n>\d+)\.rar$", re.IGNORECASE)
RAR_R = re.compile(r"^(?P<stem>.+)\.r(?P<n>\d{2,3})$", re.IGNORECASE)
SPLIT = re.compile(r"^(?P<stem>.+\.(?:7z|zip|rar))\.(?P<n>\d{3})$", re.IGNORECASE)
SAFE_ARG = re.compile(r"^[A-Za-z0-9._ ()\[\]+,'#@=~:\\-]{1,400}$")
PASSWORD = re.compile(r"Wrong password|Enter password|Encrypted = \+", re.IGNORECASE)
INCOMPLETE = re.compile(
    r"Missing volume|Unexpected end of archive|Cannot find volume", re.IGNORECASE
)
SIZE_LINE = re.compile(r"^Size = (\d{1,15})$", re.MULTILINE)
TYPE_LINE = re.compile(r"^Type = \S", re.MULTILINE)  # every real `7z l -slt` listing has one


@dataclass(frozen=True)
class ArchiveSet:
    """One archive as the user sees it: the first volume plus every volume the set needs."""

    first: str
    volumes: tuple[str, ...]
    complete: bool
    size: int


def is_archive_name(name: str) -> bool:
    """True for a name 7-Zip would open as an archive (any volume of a split set counts)."""
    low = name.lower()
    return low.endswith(SINGLE_EXT) or bool(RAR_R.match(name) or SPLIT.match(name))


def safe_arg(text: str) -> bool:
    """True when `text` can sit inside a quoted cmd.exe argument (no `& ^ % ! "` and no control)."""
    return SAFE_ARG.fullmatch(text) is not None


def _contiguous(nums: set[int], start: int) -> bool:
    return nums == set(range(start, max(nums) + 1)) if nums else False


def archive_sets(files: Mapping[str, int]) -> list[ArchiveSet]:
    """Group `{rel: size}` into archive sets; each set names its FIRST volume only.

    Understood: `x.part1.rar`/`.part01.rar`, `x.rar` + `x.r00..`, `x.7z.001`/`x.zip.001`, and the
    plain `.7z .zip .iso .rar`. A set is incomplete when a numbered volume is missing, the first
    volume is missing, or `.r00` volumes exist without `x.rar`. All volumes must sit in one folder.
    """
    groups: dict[tuple[str, str, str], dict[int, str]] = {}
    plain: dict[str, str] = {}  # lower rel -> rel, for `x.rar` / singles
    for rel in files:
        folder, _, name = rel.rpartition("/")
        for kind, rx in (("part", RAR_PART), ("split", SPLIT), ("r", RAR_R)):
            m = rx.match(name)
            if m:
                key = (folder.lower(), m.group("stem").lower(), kind)
                groups.setdefault(key, {})[int(m.group("n"))] = rel
                break
        else:
            if name.lower().endswith(SINGLE_EXT):
                plain[rel.lower()] = rel
    out: list[ArchiveSet] = []
    claimed: set[str] = set()
    for (folder, stem, kind), vols in groups.items():
        if kind == "r":
            main = plain.get((folder + "/" if folder else "") + stem + ".rar")
            if main:
                claimed.add(main.lower())
            rels = ([main] if main else []) + [vols[n] for n in sorted(vols)]
            ok = main is not None and _contiguous(set(vols), 0)
            first = main or vols[min(vols)]
        else:
            rels = [vols[n] for n in sorted(vols)]
            ok = _contiguous(set(vols), 1)
            first = rels[0]
        out.append(ArchiveSet(first, tuple(rels), ok, sum(files[r] for r in rels)))
    out.extend(
        ArchiveSet(rel, (rel,), True, files[rel])
        for low, rel in plain.items()
        if low not in claimed
    )
    return sorted(out, key=lambda s: s.first)


def parse_listing(code: int | None, text: str) -> tuple[str, int]:
    """`(error, unpacked_bytes)` from `7z l -slt`.

    `error` is '' or `archive_password`, `archive_incomplete` or `listing_failed`.

    Never prompts and never guesses a password: stdin is NUL, so an encrypted archive can only fail.
    FAILS CLOSED (RC12 log W2b-Y): password and missing-volume text is looked for first, but then
    any non-zero or missing exit code, an empty log, or a log without a `Type = ` line is
    `listing_failed`, never "OK with 0 bytes", so the size and disk checks cannot be skipped.
    """
    if PASSWORD.search(text):
        return "archive_password", 0
    if INCOMPLETE.search(text):
        return "archive_incomplete", 0
    if code != 0 or not TYPE_LINE.search(text):
        return "listing_failed", 0
    return "", sum(int(n) for n in SIZE_LINE.findall(text))


def box_host_path(box_root: str, view: str) -> str:
    r"""The host path of a box-view path: `D:\x\y` -> `<root>/drive/D/x/y` (Sandboxie's layout)."""
    return os.path.join(box_root, "drive", view[0], *view[3:].split("\\"))


class Unpacker(Protocol):
    """Runs 7-Zip inside a box."""

    def list(self, box: str, archive_view: str, tag: str) -> tuple[int | None, str]:
        """`(exit code, listing text)` for the archive (its first volume), as the box sees it."""

    def extract(self, box: str, archive_view: str, dest_view: str, tag: str) -> int | None:
        """Extract into `dest_view` (inside the box); the exit code (None: timed out)."""


class BoxUnpacker:
    """`Unpacker` over the boxed pinned `7z.exe`; output goes to a log file inside the box."""

    def __init__(self, runner: object, exe: str, log_dir: str, timeout: int) -> None:
        r"""`exe` = the pinned `7z.exe`; `log_dir` = a box-view dir (`D:\CellApps\<id>\_log`)."""
        self.runner, self.exe, self.log_dir, self.timeout = runner, exe, log_dir, timeout

    def _run(self, box: str, args: list[str], tag: str) -> tuple[int | None, str]:
        log = f"{self.log_dir}\\{tag}.txt"
        root = self.runner.box_root(box)  # type: ignore[attr-defined]
        # cmd's `> <log>` fails when the dir is missing (RC12 W2b-Y): make it first.
        # If that fails the listing is empty and the caller refuses (`listing_failed`).
        with contextlib.suppress(OSError):
            os.makedirs(os.path.dirname(box_host_path(root, log)), exist_ok=True)
        res = self.runner.run(  # type: ignore[attr-defined]
            box, [self.exe, *args], self.timeout, wait=True, capture=log
        )
        try:
            with open(box_host_path(root, log), encoding="utf-8-sig", errors="replace") as fh:
                text = fh.read(8 << 20)
        except OSError:
            text = ""
        return (None if res.timed_out else res.exit_code), text

    def list(self, box: str, archive_view: str, tag: str) -> tuple[int | None, str]:
        """`7z l -slt` on the first volume."""
        return self._run(box, ["l", "-slt", "-y", "-bd", archive_view], tag + "-list")

    def extract(self, box: str, archive_view: str, dest_view: str, tag: str) -> int | None:
        """`7z x` into `dest_view`; `-aoa` is safe because the dir is new."""
        code, _ = self._run(
            box, ["x", "-y", "-bd", "-aoa", f"-o{dest_view}", archive_view], tag + "-x"
        )
        return code
