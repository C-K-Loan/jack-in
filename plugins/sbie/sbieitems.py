r"""W2's file-level parts: list quarantine items, stage them, find the installer, diff the box.

Pure over the filesystem API (tests use `tmp_path`; on the box the same code walks `D:\\CellStage`).
Staging refuses anything that is not plain: reparse points / symlinks, alternate data streams,
odd names, too many bytes. Nothing is ever executed or unpacked here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import sbiearch, sbiecfg, sbieinstall

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "STAGE_CAP",
    "Pick",
    "StageAvError",
    "StageError",
    "StageWriteError",
    "classify",
    "item_id",
    "list_items",
    "outside_dir_diff",
    "pick_installer",
    "read_probe",
    "renamed_pairs",
    "resolve_item",
    "scan_installed",
    "scan_tree",
    "slug",
    "stage",
    "staged_changes",
    "unpacked_changes",
    "written_paths",
]

STAGE_CAP = sbiecfg.DEFAULT_STAGE_CAP
PART = re.compile(r"^[A-Za-z0-9._ ()\[\]+,'&!#@%=~-]{1,120}$")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
DISPLAY_BAD = re.compile(r"[^A-Za-z0-9._ ()\[\]+,'&!#@%=~-]")
REPARSE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
INSTALLER_EXT = (".exe", ".msi")
SETUP_NAMES = ("setup", "install")
MAX_DEPTH = 3  # folders below the item root that the installer search looks into
MAX_ENTRIES = 100_000
NAME_MAX = 120  # the longest staged name part (PART's cap)
EXT_MAX = 16  # the longest `.ext` kept apart from the stem when a name is mapped
RENAMED_MAX = 20  # original -> safe pairs shown in an install answer
CHANGED_MAX = 5  # names per kind in a `staged_changed` detail


class StageError(Exception):
    """A staging refusal; `code` is the short reason shown as `detail`."""

    def __init__(self, code: str) -> None:
        """Remember the reason."""
        super().__init__(code)
        self.code = code


class StageWriteError(OSError):
    """The staging WRITE failed (full disk, path too long): not the antivirus; `rel` = the file."""

    def __init__(self, rel: str, why: str) -> None:
        """Keep the item-relative file and the OS error name (never its text: it names a path)."""
        super().__init__(rel)
        self.rel = rel
        self.why = why


class StageAvError(OSError):
    """A read was refused mid-staging (the antivirus, RC12 W2-V); `rel` = the item-relative file.

    Python shows ERROR_VIRUS_INFECTED as `[Errno 22] Invalid argument: <full path>`: that text names
    the real quarantine dir and never says "virus", so it is replaced by `rel` alone.
    """

    def __init__(self, rel: str) -> None:
        """Remember the relative path."""
        super().__init__(rel)
        self.rel = rel


def slug(name: str) -> str:
    """The fixed target-dir name for an item: `[A-Za-z0-9_-]`, at most 60 chars."""
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")[:60] or "item"


def _is_link(path: str) -> bool:
    st = os.lstat(path)
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & REPARSE)


def _refuse_name(name: str) -> None:
    """Names no mapping can save: `.`/`..`, control characters, an alternate data stream (`:`)."""
    if name in (".", "..") or CONTROL.search(name) or ":" in name:
        raise StageError("odd_name")


def _ascii(text: str) -> str:
    """NFKD transliteration (`™` -> `TM`, `é` -> `e`), then what PART refuses -> `_`."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return DISPLAY_BAD.sub("_", plain)


def _tag(name: str, size: int) -> str:
    """`-` + the first `size` hex of sha256(original name): the collision suffix."""
    return "-" + hashlib.sha256(os.fsencode(name)).hexdigest()[:size]


def _safe_name(name: str, tag_size: int = 0) -> str:
    """The staged name of one path part: PART-safe, deterministic, extension kept, capped.

    The SAME function maps files and folders, so an Inno `<stem>.exe` + `<stem>-1.bin` pair keeps
    sharing its stem. `tag_size` > 0 adds the collision suffix before the extension.
    """
    stem, dot, ext = name.rpartition(".")
    if not (dot and stem and 0 < len(ext) <= EXT_MAX):
        stem, ext = name, ""
    else:
        ext = _ascii("." + ext)
    stem = _ascii(stem).strip(" ")
    if not ext:
        stem = stem.rstrip(". ")
    if not stem:
        raise StageError("odd_name")
    tag = _tag(name, tag_size) if tag_size else ""
    return stem[: max(1, NAME_MAX - len(ext) - len(tag))] + tag + ext


def _safe_names(names: list[str]) -> dict[str, str]:
    """`{original: staged}` for the entries of ONE folder (files and folders alike).

    A name PART accepts stays as it is. The others are mapped by `_safe_name`; one that lands on
    a sibling's name (case-insensitive, like Windows) gets `-<4 hex of sha256(original)>`, more hex
    while it still collides.
    """
    for name in names:
        _refuse_name(name)
    out = {n: n if PART.fullmatch(n) else _safe_name(n) for n in names}
    size = dict.fromkeys(names, 0)
    while True:
        taken = Counter(v.lower() for v in out.values())
        clash = [n for n in names if out[n] != n and taken[out[n].lower()] > 1]
        if not clash:
            return out
        for n in clash:
            size[n] += 4
            out[n] = _safe_name(n, size[n])


def _walk(
    src: str, max_depth: int | None = None, renames: list[tuple[str, str]] | None = None
) -> Iterator[tuple[str, str, int]]:
    """`(relpath with /, abs path, size)` of every file; refuses links, ADS and odd names.

    `max_depth` = how many folders deep files are listed (3: `a/b/c/file`); deeper dirs are not
    entered, but their names and links are still checked. With `renames` (a list the caller owns)
    odd names are MAPPED to safe ones instead of refused: the yielded relpath is the staged one and
    every renamed entry appends `(original rel, staged rel)`; without it an odd name refuses.
    """
    seen = 0
    safe_dir = {src: ""}  # real dir -> its staged rel
    real_dir = {src: ""}  # real dir -> its original rel
    for base, dirs, files in os.walk(src, followlinks=False):
        names = [*dirs, *files]
        if renames is None:
            for name in names:
                _refuse_name(name)
                if not PART.fullmatch(name):
                    raise StageError("odd_name")
            mapped = {n: n for n in names}
        else:
            mapped = _safe_names(names)
        for name in names:
            full = os.path.join(base, name)
            seen += 1
            if seen > MAX_ENTRIES:
                raise StageError("too_many_files")
            if _is_link(full):
                raise StageError("reparse_point")
            if name in dirs:
                safe_dir[full] = f"{safe_dir[base]}{mapped[name]}/"
                real_dir[full] = f"{real_dir[base]}{name}/"
            if renames is not None and mapped[name] != name:
                suffix = "/" if name in dirs else ""
                renames.append(
                    (real_dir[base] + name + suffix, safe_dir[base] + mapped[name] + suffix)
                )
        depth = 0 if base == src else os.path.relpath(base, src).count(os.sep) + 1
        if max_depth is not None and depth >= max_depth:
            dirs[:] = []
        for name in files:
            full = os.path.join(base, name)
            yield safe_dir[base] + mapped[name], full, os.lstat(full).st_size


def item_id(name: str) -> str:
    """A stable, plain id for an item dir: its slug (40 chars) + 8 hex of sha256 of its name."""
    digest = hashlib.sha256(os.fsencode(name)).hexdigest()[:8]
    return f"{slug(name)[:40].strip('_') or 'item'}-{digest}"


def _display(name: str) -> str:
    """The name the cell sees: printable ASCII, anything else shown as `_`, at most 120 chars."""
    return DISPLAY_BAD.sub("_", name)[:120]


def renamed_pairs(pairs: list[tuple[str, str]]) -> list[dict[str, str]]:
    """The answer's `renamed`: the first `RENAMED_MAX` `{from, to}`, `from` display-cleaned."""
    return [{"from": _display_path(a), "to": b} for a, b in pairs[:RENAMED_MAX]]


def _display_path(rel: str) -> str:
    return "/".join(_display(part) for part in rel.split("/"))[:240]


def _entries(root: str, limit: int) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for name in sorted(os.listdir(root)):
        full = os.path.join(root, name)
        if not name or len(name) > 255 or CONTROL.search(name) or name.startswith("."):
            continue
        if _is_link(full) or not os.path.isdir(full):
            continue
        size = 0
        for _rel, _full, n in _safe_walk(full):
            size += n
        out.append({"id": item_id(name), "name": _display(name), "size": size, "dir": name})
    return out[-limit:]


def list_items(root: str, limit: int = 50) -> list[dict[str, object]]:
    """`{id, name, size}` of the quarantine item dirs, the last `limit` by name.

    `name` is a safe display name, `id` the stable handle `install` takes. Links, files and names
    with control characters are not listed. The real dir name never leaves boxd.
    """
    return [{k: v for k, v in e.items() if k != "dir"} for e in _entries(root, limit)]


def resolve_item(root: str, ident: str) -> dict[str, object] | None:
    """The listed item whose `id` (else plain dir name) is `ident`; `dir` = its real name."""
    items = _entries(root, 10**6)
    return next((i for i in items if i["id"] == ident), None) or next(
        (i for i in items if i["dir"] == ident), None
    )


def _safe_walk(src: str) -> Iterator[tuple[str, str, int]]:
    try:
        yield from _walk(src, renames=[])
    except StageError:
        return  # an item that cannot be staged is still listed, with the size seen so far


def manifest_of(root: str, *, mapped: bool = False) -> dict[str, dict[str, object]]:
    """`{rel: {size, sha256}}` of a tree, read fresh (links and ADS refused, odd names too).

    `mapped` = a quarantine source: odd names are listed under the staged names `stage` gives them.
    """
    out: dict[str, dict[str, object]] = {}
    for rel, full, n in _walk(root, renames=[] if mapped else None):
        try:
            out[rel] = {"size": n, "sha256": _sha_of(full)}
        except OSError as exc:  # noqa: PERF203 - one read per file, the file is named
            raise StageAvError(rel) from exc
    return out


def manifest_sha(manifest: dict[str, dict[str, object]]) -> str:
    """One sha256 over a whole manifest (every path, size and content hash): what an OK covers."""
    rows = sorted((rel, e["size"], e["sha256"]) for rel, e in manifest.items())
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def _sha_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def stage(
    src: str, dst: str, cap: int = STAGE_CAP, renames: list[tuple[str, str]] | None = None
) -> dict[str, dict[str, object]]:
    """Copy `src` into `dst`, hashing while copying; `{rel: {size, sha256}}`.

    Odd names inside `src` (`™`, accents, ...) are not refused: the copy uses a safe name for each
    (see `_safe_name`). `renames`, if given, is filled with the `(original rel, staged rel)` pairs.

    An existing `dst` (a REVIEW retry) is REUSED when its files hash exactly like `src` now;
    anything else refuses `stage_exists`. A copy that dies midway (an AV-blocked read, `too_big`)
    removes the half-staged `dst` it created, so the next try starts clean; the reuse path never
    removes anything.

    A `dst` (and stage root) made here is 0700, so only boxd's user can write it; an existing
    folder is never changed. No `cct.privdirs`: boxd runs without the `cct` package. On Windows
    the mode becomes an ACL only from Python 3.12.4 on, older ones ignore it.
    """
    entries = list(_walk(src, renames=renames if renames is not None else []))
    if sum(n for _, _, n in entries) > cap:
        raise StageError("too_big")
    if os.path.lexists(dst):
        if os.path.isdir(dst) and not _is_link(dst):
            have = manifest_of(dst)
            if have == manifest_of(src, mapped=True):
                return have
        raise StageError("stage_exists")
    os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
    os.mkdir(dst, 0o700)
    try:
        return _copy(entries, dst, cap)
    except (OSError, StageError):
        shutil.rmtree(dst, ignore_errors=True)
        raise


def staged_changes(root: str, manifest: dict[str, dict[str, object]]) -> str:
    """How the staged copy at `root` differs from `manifest` now ('' = not at all).

    Read fresh: every path, size and content hash, what `manifest_sha` covers. A tree that
    cannot be read the same strict way (a link, an odd name, a blocked read) counts as changed.
    """
    try:
        if _is_link(root):
            return "reparse_point"
        now = manifest_of(root)
    except StageError as exc:
        return exc.code
    except StageAvError as exc:
        return f"unreadable: {exc.rel}"
    except OSError:
        return "unreadable"
    return _differences(now, manifest)


def unpacked_changes(box_tree: str, guest_tree: str) -> str:
    """How the tree unpacked in the box differs from the first contact's ('' = not at all).

    Every file at every depth: path, size and content. Archive names are not held to the staging
    name rule. A link, or anything that cannot be listed or read on either side, counts.
    """
    try:
        return _differences(_hash_tree(box_tree), _hash_tree(guest_tree))
    except StageError as exc:
        return exc.code
    except OSError:
        return "unreadable"


def _raise(exc: OSError) -> None:
    raise exc


def _hash_tree(root: str) -> dict[str, dict[str, object]]:
    if _is_link(root):
        raise StageError("reparse_point")
    out: dict[str, dict[str, object]] = {}
    seen = 0
    for base, dirs, files in os.walk(root, onerror=_raise, followlinks=False):
        for name in [*dirs, *files]:
            seen += 1
            if seen > MAX_ENTRIES:
                raise StageError("too_many_files")
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if _is_link(full):
                raise StageError(f"reparse_point: {rel}")
            if name in files:
                out[rel] = {"size": os.lstat(full).st_size, "sha256": _sha_of(full)}
    return out


def _differences(now: dict[str, dict[str, object]], manifest: dict[str, dict[str, object]]) -> str:
    kinds = (
        ("added", now.keys() - manifest.keys()),
        ("removed", manifest.keys() - now.keys()),
        ("changed", {r for r in now.keys() & manifest.keys() if now[r] != manifest[r]}),
    )
    return "; ".join(
        f"{kind}: {', '.join(sorted(rels)[:CHANGED_MAX])}"
        + (f" (+{len(rels) - CHANGED_MAX} more)" if len(rels) > CHANGED_MAX else "")
        for kind, rels in kinds
        if rels
    )


def _copy(entries: list[tuple[str, str, int]], dst: str, cap: int) -> dict[str, dict[str, object]]:
    total, manifest = 0, {}
    for rel, full, _n in entries:
        target = os.path.join(dst, *rel.split("/"))
        h = hashlib.sha256()
        err: type[OSError] = StageWriteError  # the folder first: a failed WRITE is not the AV
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            err = StageAvError  # opening or reading the quarantined source is the antivirus
            with open(full, "rb") as fin:
                err = StageWriteError
                with open(target, "wb") as fout:
                    while True:
                        err = StageAvError
                        chunk = fin.read(1 << 20)
                        err = StageWriteError  # the flush on close and the size read are writes
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > cap:
                            raise StageError("too_big")
                        h.update(chunk)
                        fout.write(chunk)
            size = os.path.getsize(target)
        except OSError as exc:
            if err is StageWriteError:
                raise StageWriteError(rel, type(exc).__name__) from exc
            raise StageAvError(rel) from exc
        manifest[rel] = {"size": size, "sha256": h.hexdigest()}
    return manifest


@dataclass(frozen=True)
class Pick:
    """What to run: an installer or exe, or the FIRST volume of an archive (`kind` says which)."""

    rel: str
    kind: str  # "installer" (setup/install .exe, any .msi), "fallback" (largest exe), "archive"
    volumes: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()  # the other setup*.exe/.msi of the tree (DLCs), not run


def _stem_is_setup(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1].lower()
    return name.endswith(INSTALLER_EXT) and name.startswith(SETUP_NAMES)


def _best(cands: list[tuple[int, str]]) -> str:
    """Shallowest, then largest, then by name."""
    return min(cands, key=lambda c: (c[1].count("/"), -c[0], c[1]))[1]


def _bin_total(rel: str, sizes: dict[str, int]) -> int:
    """Bytes of the Inno `<stem>-<n>.bin` parts next to a setup exe (0: it has none)."""
    folder, _, name = rel.rpartition("/")
    rx = re.compile(re.escape(name.rsplit(".", 1)[0].lower()) + r"-\d+\.bin")
    return sum(
        n
        for r, n in sizes.items()
        if r.rpartition("/")[0] == folder and rx.fullmatch(r.rpartition("/")[2].lower())
    )


def _dedupe(
    manifest: dict[str, dict[str, object]], cands: list[tuple[int, str]]
) -> list[tuple[int, str]]:
    """Identical setups count once: same size + sha256 (or, with no hash, same name + size).

    The shallowest path of a group stays (then the name), an Inno item holding its setup exe at the
    top AND inside a renamed inner folder is one candidate, never "picked" and "skipped" at once.
    """
    groups: dict[tuple[object, ...], tuple[int, str]] = {}
    for n, rel in sorted(cands, key=lambda c: (c[1].count("/"), c[1])):
        sha = manifest[rel].get("sha256")
        key = (n, sha) if sha else (n, rel.rsplit("/", 1)[-1].lower())
        groups.setdefault(key, (n, rel))
    return list(groups.values())


def pick_installer(
    manifest: dict[str, dict[str, object]], *, portable: bool = False
) -> Pick | None:
    """Find what to run in a tree, at most `MAX_DEPTH` folders down.

    Order:

    top-level setup/install .exe/.msi > any-depth setup/install .exe/.msi > (staged item) the
    largest top-level .exe/.msi, or (`portable`, an extracted tree) any .msi, then the largest .exe
    at any depth > the first volume of an archive set, at any depth > None. Any archive set with a
    missing volume refuses with `StageError('archive_incomplete')`.
    """
    sizes = {
        rel: int(v["size"])  # type: ignore[call-overload]
        for rel, v in manifest.items()
        if rel.count("/") <= MAX_DEPTH
    }
    exes = [(n, rel) for rel, n in sizes.items() if rel.lower().endswith(INSTALLER_EXT)]
    setups = _dedupe(manifest, [c for c in exes if _stem_is_setup(c[1])])
    if setups:
        # Inno: a setup exe with sibling `<stem>-N.bin` parts is a BASE, ranked by exe + bins;
        # one without bins never beats one with (a bigger DLC exe has no bins of its own here).
        totals = {rel: n + _bin_total(rel, sizes) for n, rel in setups}
        based = [c for c in setups if totals[c[1]] > c[0]]
        pool = [(totals[rel], rel) for _n, rel in (based or setups)]
        top = [c for c in pool if "/" not in c[1]]
        rel = _best(top or pool)
        return Pick(rel, "installer", skipped=tuple(sorted(r for _n, r in setups if r != rel)))
    if portable:
        msis = [c for c in exes if c[1].lower().endswith(".msi")]
        if msis:
            return Pick(_best(msis), "installer")
        if exes:
            return Pick(max(exes)[1], "fallback")
    elif top_any := [c for c in exes if "/" not in c[1]]:
        return Pick(max(top_any)[1], "fallback")
    sets = sbiearch.archive_sets(sizes)
    if any(not s.complete for s in sets):
        raise StageError("archive_incomplete")
    if sets:
        best = min(sets, key=lambda s: (s.first.count("/"), -s.size, s.first))
        return Pick(best.first, "archive", best.volumes)
    return None


def scan_tree(root: str) -> dict[str, dict[str, object]]:
    """`{rel: {size}}` of an extracted tree, `MAX_DEPTH` deep, with staging's link/name refusals."""
    return {rel: {"size": n} for rel, _full, n in _walk(root, MAX_DEPTH)}


def scan_installed(root: str) -> dict[str, dict[str, object]]:
    """`{rel: {size}}` of an INSTALLED (or unpacked) tree, `MAX_DEPTH` deep, with NO name rule.

    Programs ship non-ASCII names (`Catal` + a-grave, Japanese, Korean packs): `PART` is for
    staging untrusted items, not for what an installer wrote in the box. Links, junctions and
    reparse points are neither followed nor
    listed. Only names and sizes are read; `too_many_files` past `MAX_ENTRIES`.
    """
    out: dict[str, dict[str, object]] = {}
    seen = 0
    for base, dirs, files in os.walk(root, followlinks=False):
        depth = 0 if base == root else os.path.relpath(base, root).count(os.sep) + 1
        dirs[:] = (
            [] if depth >= MAX_DEPTH else [d for d in dirs if not _is_link(os.path.join(base, d))]
        )
        for name in files:
            seen += 1
            if seen > MAX_ENTRIES:
                raise StageError("too_many_files")
            full = os.path.join(base, name)
            if not _is_link(full):
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                out[rel] = {"size": os.lstat(full).st_size}
    return out


def read_probe(path: str) -> tuple[bytes, bytes]:
    """`(head, tail)` for `sbieinstall.detect`: the first 4 MiB and the overlay after it."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(sbieinstall.HEAD_BYTES)
        tail = b""
        if size > sbieinstall.HEAD_BYTES:
            fh.seek(max(sbieinstall.HEAD_BYTES, size - sbieinstall.HEAD_BYTES))
            tail = fh.read(sbieinstall.HEAD_BYTES)
    return head, tail


def written_paths(box_root: str) -> set[str]:
    r"""Every file a box wrote, as the path the box saw (`D:\\x`), from its Sandboxie root.

    Layout: `<root>/drive/<X>/...` -> `X:\\...`; `<root>/user/current/...` -> `%USERPROFILE%\\...`;
    `<root>/user/all/...` -> `%ProgramData%\\...`; registry hive files are skipped.
    """
    out: set[str] = set()
    for base, _dirs, files in os.walk(box_root, followlinks=False):
        for name in files:
            rel = os.path.relpath(os.path.join(base, name), box_root).replace(os.sep, "/")
            parts = rel.split("/")
            if parts[0].lower().startswith("reghive"):
                continue
            if parts[0] == "drive" and len(parts) > 2:
                out.add(parts[1] + ":\\" + "\\".join(parts[2:]))
            elif parts[0] == "user" and len(parts) > 2:
                head = {"current": "%USERPROFILE%", "all": "%ProgramData%"}.get(parts[1], parts[1])
                out.add(head + "\\" + "\\".join(parts[2:]))
            else:
                out.add("box:\\" + "\\".join(parts))
    return out


def outside_dir_diff(before: set[str], after: set[str], target: str, limit: int = 200) -> list[str]:
    """Files the install wrote that are NOT under `target` (case-insensitive), sorted, capped."""
    prefix = target.rstrip("\\").lower() + "\\"
    new = sorted(p for p in after - before if not p.lower().startswith(prefix))
    return new[:limit]


def classify(*, exit_code: int | None, timed_out: bool, outside: list[str], net: int) -> str:
    """The install verdict, from heuristics (the raw exit code and outside list ship too).

    One of: installed, needs_driver, needs_reboot, needs_internet, silent_failed, timeout.
    """
    if timed_out:
        return "timeout"
    if any(p.lower().endswith(".sys") or "\\drivers\\" in p.lower() for p in outside):
        return "needs_driver"
    if exit_code in (3010, 1641):
        return "needs_reboot"
    if exit_code not in (0, None):
        return "needs_internet" if net > 0 else "silent_failed"
    return "installed"


INNO_LOG = "inno-setup.log"
# Inno's own log line: `YYYY-MM-DD HH:MM:SS.mmm   <text>` (three spaces after the stamp);
# only such a line counts as the success
_INNO_DONE = re.compile(
    r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?[ \t]+"
    r"Installation process succeeded\.?[ \t]*$",
    re.MULTILINE,
)
_NOT_APP_DIR = re.compile(r"^(?:_log|_tmp|_x\d+)$|redist", re.IGNORECASE)  # _x<N>: unpacked archive
_NOT_APP_EXE = re.compile(r"^(?:setup|unins)|redist", re.IGNORECASE)


def inno_postinstall(text: str) -> str | None:
    """The last log line when an Inno log has its own timestamped `Installation process succeeded`.

    Setup can die anywhere after that (a `[Run]` redist step, or its finish page: an access
    violation in `setup_*.tmp`), the files are in place. None (fail closed): no such line.
    """
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not _INNO_DONE.search(text):
        return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1]


def app_exe(files: dict[str, dict[str, object]]) -> str | None:
    """The biggest program `.exe` of an installed tree, or None.

    Skipped: anything under `_log`, `_tmp`, an unpacked-archive dir `_x<N>` or a `*redist*` dir,
    nor a `setup*`, `unins*` or `*redist*` exe (the unpacked setup itself lives in `_x<N>`).
    """
    exes = [
        (int(v["size"]), rel)  # type: ignore[call-overload]
        for rel, v in files.items()
        if rel.lower().endswith(".exe")
        and not any(_NOT_APP_DIR.search(d) for d in rel.split("/")[:-1])
        and not _NOT_APP_EXE.search(rel.rsplit("/", 1)[-1])
    ]
    return max(exes)[1] if exes else None
