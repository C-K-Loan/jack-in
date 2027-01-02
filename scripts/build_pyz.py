#!/usr/bin/env python3
"""QA-09 / VER-07 — build a reproducible `cct.pyz` (stdlib zipapp).

The shipped artifact is a single executable zip: `#!interpreter` shebang followed
by a zip whose index lives at the tail, so python runs it directly. Build is
BYTE-DETERMINISTIC — every ZipInfo carries a fixed timestamp + mode, members
are added in sorted order and stored uncompressed (DEFLATE output differs between zlib
builds) — so VER-07's double-build byte-compare holds on any machine at any time.
stdlib only.

In a git checkout the members are the bytes COMMITTED at HEAD, never the working tree: an
untracked or edited file is named on stderr and left out. The build records that commit
(`cct --version`; each plugin zip has a `VERSION` member). A symlink is refused. The command
line also runs what it built before it replaces the destination, and exits non-zero otherwise.

Importable (build()/main()) so test_qa exercises it in-process under the 100%
coverage gate.

The core artifact holds `cct/` and the role docs `etc/roles/*.md`. Each optional plugin is
built on its own with
`--plugin NAME|all` into `NAME.zip` (members `NAME/...`, extract into `<CCT_DIR>/plugins/`;
docs/INSTALL.md "Plugins").
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

__all__ = [
    "DEFAULT_INTERPRETER",
    "EPOCH",
    "build",
    "build_plugin",
    "head_commit",
    "iter_plugin_files",
    "iter_role_docs",
    "iter_sources",
    "main",
    "plugin_names",
    "verify",
    "zip_date_time",
]

# Fixed zip timestamp (the zip epoch floor, 1980-01-01) — identical across builds.
EPOCH = (1980, 1, 1, 0, 0, 0)
DEFAULT_INTERPRETER = "/usr/bin/env python3"

# bin/cct's dispatch: the verbs that are not cli.main's own go to their module first.
_MAIN_PY = """\
import sys

if sys.argv[1:2] == ["_exit-wrap"]:
    from cct import exitwrap

    sys.exit(exitwrap.main(sys.argv[2:]))

if sys.argv[1:2] == ["_fake-engine"]:
    from cct import fakeengine

    sys.exit(fakeengine.main(sys.argv[2:]))

if sys.argv[1:2] and sys.argv[1] in ("pty-host", "_pty-holder"):
    from cct import ptyentry

    rc = ptyentry.main(sys.argv[1:])
    if rc is not None:
        sys.exit(rc)

from cct.cli import main

sys.exit(main(sys.argv[1:]))
"""


def zip_date_time(env: dict[str, str] | None = None) -> tuple[int, int, int, int, int, int]:
    """The zip member timestamp (VER-07 reproducible build).

    Honors SOURCE_DATE_EPOCH (the reproducible-builds convention) when it is set and valid, so a
    downstream release pins its own timestamp and still gets a byte-identical zipapp; otherwise the
    fixed 1980 EPOCH. Clamped to what a zip can encode (1980..2107). Either way
    the value is deterministic, so VER-07's double-build byte-compare holds.
    """
    sde = (env if env is not None else os.environ).get("SOURCE_DATE_EPOCH")
    if not sde:
        return EPOCH
    try:
        t = time.gmtime(int(sde))
    except (ValueError, OverflowError, OSError):
        return EPOCH  # garbage SOURCE_DATE_EPOCH -> fall back to the fixed epoch, never crash
    dt = (t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec)
    return min(max(dt, EPOCH), (2107, 12, 31, 23, 59, 58))


def _git_bytes(cwd: Path, *args: str, stdin: bytes = b"") -> bytes:
    """Output of `git -C cwd args`; b"" outside a checkout or without git."""
    # the checkout around cwd, not one a git hook names; and the objects the commit id stands for
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        r = subprocess.run(
            ["git", "-C", str(cwd), *args], input=stdin, capture_output=True, check=False, env=env
        )
    except OSError:
        return b""
    return r.stdout if r.returncode == 0 else b""


def _git(cwd: Path, *args: str) -> str:
    """`_git_bytes` as text."""
    return _git_bytes(cwd, *args).decode("utf-8", "surrogateescape")


def _commit(root: Path) -> str:
    """The full id of HEAD, "" outside a checkout.

    ValueError in a checkout that cannot say what is committed under root (git missing or refusing,
    no commit yet, a folder HEAD does not hold): its working tree must not ship as a release.
    """
    commit = _git(root, "rev-parse", "--verify", "-q", "HEAD").strip()
    if commit and _git(root, "ls-tree", "--name-only", commit):
        return commit
    here = root.resolve()
    if commit or any((d / ".git").exists() for d in (here, *here.parents)):
        raise ValueError(f"{root} is in a git checkout, but git finds nothing committed there")
    return ""


def _wanted(rel: str, suffixes: tuple[str, ...]) -> bool:
    """A release file: no cache or dot file, and one of the suffixes (empty = any)."""
    parts = rel.split("/")
    if any(part.startswith(".") or part == "__pycache__" for part in parts):
        return False
    return not rel.endswith(".pyc") and (not suffixes or rel.endswith(suffixes))


def _walk(root: Path, suffixes: tuple[str, ...]) -> list[tuple[str, bytes]]:
    """The files of a tree that is no checkout; a symlink anywhere in it is refused."""
    found = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink() and _wanted(rel, ()):
            raise ValueError(f"{path} is a symlink; an archive takes real files only")
        if path.is_file() and _wanted(rel, suffixes):
            found.append((rel, path.read_bytes()))
    return found


def _committed(root: Path, commit: str, suffixes: tuple[str, ...]) -> list[tuple[str, bytes]]:
    """(path under root, bytes) of the files of `commit` under root, read from the object store."""
    wanted = []
    for entry in _git(root, "ls-tree", "-r", "-z", commit).split("\0"):
        if not entry:
            continue
        meta, rel = entry.split("\t", 1)
        mode, _, oid = meta.split()
        if not _wanted(rel, suffixes):
            continue
        if not mode.startswith("100"):
            what = "a symlink" if mode == "120000" else "a submodule"
            raise ValueError(f"{root / rel} is {what}; an archive takes real files only")
        wanted.append((rel, oid))
    out = _git_bytes(
        root, "cat-file", "--batch", stdin="".join(f"{oid}\n" for _, oid in wanted).encode()
    )
    files, pos = [], 0
    for rel, _oid in wanted:
        head_end = out.index(b"\n", pos)
        size = int(out[pos:head_end].split()[2])
        files.append((rel, out[head_end + 1 : head_end + 1 + size]))
        pos = head_end + size + 2
    return sorted(files)


def _left_out(root: Path, files: list[tuple[str, bytes]], suffixes: tuple[str, ...]) -> None:
    """Name on stderr every file of the working tree that is not what goes into the archive."""
    packed = dict(files)
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if not _wanted(rel, suffixes) or not (path.is_file() or path.is_symlink()):
            continue
        if rel not in packed:
            print(f"build_pyz: left out (not committed): {path}", file=sys.stderr)
        elif path.is_symlink() or path.read_bytes() != packed[rel]:
            print(f"build_pyz: differs from HEAD, built as committed: {path}", file=sys.stderr)


def _files(root: Path, *suffixes: str) -> list[tuple[str, bytes]]:
    """(path under root, bytes) of the release files, sorted.

    In a checkout: what HEAD holds. A developer's scratch module, an unfinished edit or a config
    a plugin wrote next to itself must not ship. Elsewhere (an unpacked source archive): the tree.
    """
    if root.is_symlink():
        raise ValueError(f"{root} is a symlink; an archive takes real files only")
    commit = _commit(root)
    if not commit:
        return _walk(root, suffixes)
    files = _committed(root, commit, suffixes)
    _left_out(root, files, suffixes)
    return files


def head_commit(root: Path) -> str:
    """The first 8 digits of the HEAD root is in, "" when there is none.

    Cut here: `--short=8` prints more digits in a clone that holds more objects.
    """
    return _commit(root)[:8]


def iter_sources(pkg_root: Path) -> list[tuple[str, bytes]]:
    """(arcname, bytes) for every cct package file, sorted — the zip member order."""
    return [(f"{pkg_root.name}/{rel}", data) for rel, data in _files(pkg_root, ".py", ".json")]


def plugin_names(plugins_root: Path) -> list[str]:
    """Every plugin under plugins_root (a dir with an __init__.py), sorted; in git: HEAD's."""
    commit = _commit(plugins_root) if plugins_root.is_dir() else ""
    if commit:
        held = _git(plugins_root, "ls-tree", "-r", "-z", "--name-only", commit).split("\0")
        return sorted(
            n[: -len("/__init__.py")] for n in held if re.fullmatch(r"[^/]+/__init__\.py", n)
        )
    return sorted(p.parent.name for p in plugins_root.glob("*/__init__.py"))


def iter_plugin_files(plugin_dir: Path) -> list[tuple[str, bytes]]:
    """(arcname, bytes) for every file of one plugin, sorted."""
    return [(f"{plugin_dir.name}/{rel}", data) for rel, data in _files(plugin_dir)]


def _zip_bytes(members: list[tuple[str, bytes]]) -> bytes:
    """A byte-deterministic zip of the members, added in name order."""
    buf = io.BytesIO()
    date_time = zip_date_time()  # SOURCE_DATE_EPOCH-honoring, else the fixed 1980 EPOCH
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for arcname, data in sorted(members, key=lambda m: m[0]):
            info = zipfile.ZipInfo(arcname, date_time=date_time)
            info.create_system = 3  # the builder's OS would otherwise be recorded
            info.external_attr = (0o644 & 0xFFFF) << 16  # regular file, rw-r--r--
            zf.writestr(info, data)
    return buf.getvalue()


def _version(pkg_root: Path) -> str:
    """`__version__` of the package at pkg_root, "unknown" when it cannot be read."""
    name = "__init__.py"
    # as committed, like the members
    text = _git(pkg_root, "show", f"HEAD:./{name}") if pkg_root.is_dir() else ""
    if not text and (pkg_root / name).is_file():
        text = (pkg_root / name).read_text(encoding="utf-8")
    m = re.search(r'^__version__ = "([^"]+)"', text, re.MULTILINE)
    return m.group(1) if m else "unknown"


def build_plugin(plugins_root: Path, name: str, dest: Path) -> Path:
    """Write one plugin's reproducible zip to dest; return dest. ValueError on an unknown name."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name) or name not in plugin_names(
        plugins_root
    ):
        known = ", ".join(plugin_names(plugins_root)) or "none"
        raise ValueError(f"no plugin {name!r} in {plugins_root} (found: {known})")
    members = iter_plugin_files(plugins_root / name)
    stamp = f"{_version(plugins_root.resolve().parent / 'cct')} {head_commit(plugins_root)}"
    members.append((f"{name}/VERSION", f"{stamp.strip()}\n".encode()))
    dest.write_bytes(_zip_bytes(members))
    return dest


def _stamp(source: bytes, values: dict[str, str]) -> bytes:
    """version.py with each empty `NAME = ""` line of `values` filled in."""
    for name, value in values.items():
        source = source.replace(f'{name} = ""'.encode(), f'{name} = "{value}"'.encode())
    return source


def iter_role_docs(pkg_root: Path) -> list[tuple[str, bytes]]:
    """(arcname, bytes) for the shipped role docs, `etc/roles/*.md` beside the package."""
    roles = pkg_root.resolve().parent / "etc" / "roles"
    if not roles.is_dir():
        return []
    return [(f"etc/roles/{rel}", data) for rel, data in _files(roles, ".md")]


def build(pkg_root: Path, dest: Path, *, interpreter: str = DEFAULT_INTERPRETER) -> Path:
    """Write a reproducible cct.pyz to dest; return dest."""
    members = [("__main__.py", _MAIN_PY.encode("utf-8")), *iter_sources(pkg_root)]
    members += iter_role_docs(pkg_root)
    names = {name for name, _ in members}
    missing = [
        n for n in (f"{pkg_root.name}/__init__.py", f"{pkg_root.name}/cli.py") if n not in names
    ]
    if missing:
        raise ValueError(f"{pkg_root} is not the cct package: no {', '.join(missing)}")
    sha = head_commit(pkg_root)
    if sha:
        stamps = {"_EMBEDDED_COMMIT": sha, "_EMBEDDED_COMMIT_ID": _commit(pkg_root)}
        members = [
            (n, _stamp(d, stamps) if n == f"{pkg_root.name}/version.py" else d) for n, d in members
        ]
    shebang = f"#!{interpreter}\n".encode()
    dest.write_bytes(shebang + _zip_bytes(members))
    dest.chmod(dest.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return dest


def _compiles(archive: Path) -> None:
    """ValueError unless every python member of the archive compiles."""
    with zipfile.ZipFile(archive) as zf:
        for name in zf.namelist():
            if name.endswith(".py"):
                try:
                    compile(zf.read(name), name, "exec")
                except SyntaxError as e:
                    raise ValueError(f"{name} does not compile: {e}") from e


def verify(pyz: Path, version: str, commit: str) -> None:
    """ValueError unless the built file runs and says it is `version` built from `commit`."""
    _compiles(pyz)
    with tempfile.TemporaryDirectory() as home:
        env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "CCT_DIR": home}
        try:
            r = subprocess.run(
                [sys.executable, str(pyz.resolve()), "--version", "--json"],
                cwd=home,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            raise ValueError("the built file does not answer --version in 60 s") from e
    try:
        said = json.loads(r.stdout) if r.returncode == 0 else {}
    except ValueError:
        said = {}
    if (said.get("version"), said.get("commit")) != (version, commit or "unknown"):
        raise ValueError(
            f"the built file does not run as cct {version} ({commit or 'unknown'}):"
            f" rc {r.returncode}, {(r.stdout + r.stderr).strip()[-400:]}"
        )


def main(argv: list[str] | None = None) -> int:
    """CLI. Core: build_pyz.py [DEST] [--pkg-root DIR].

    Plugins: build_pyz.py --plugin NAME|all [DEST_DIR] [--plugins-root DIR] (default dist/plugins).
    """
    ap = argparse.ArgumentParser(description="build cct.pyz or the plugin zips")
    ap.add_argument("dest", nargs="?", help="output file, or the folder for --plugin")
    ap.add_argument("--pkg-root", type=Path, default=Path("cct"))
    ap.add_argument("--plugins-root", type=Path, default=Path("plugins"))
    ap.add_argument("--plugin", help="a plugin name, or 'all'")
    args = ap.parse_args(argv)
    try:
        if args.plugin is None:
            dest = Path(args.dest or "dist/cct.pyz")
            dest.parent.mkdir(parents=True, exist_ok=True)
            part = dest.with_name(dest.name + ".part")
            build(args.pkg_root, part)
            try:
                verify(part, _version(args.pkg_root), head_commit(args.pkg_root))
            except ValueError:
                part.unlink()
                raise
            part.replace(dest)
            print(f"built {dest} ({dest.stat().st_size} bytes)")
            return 0
        out_dir = Path(args.dest or "dist/plugins")
        out_dir.mkdir(parents=True, exist_ok=True)
        root = args.plugins_root
        names = plugin_names(root) if args.plugin == "all" else [args.plugin]
        if args.plugin == "all":
            for found in sorted(p.parent for p in root.glob("*/__init__.py")):
                if found.name not in names:
                    print(f"build_pyz: left out (not committed): {found}", file=sys.stderr)
        if not names:
            print(f"build_pyz: no plugin in {root}", file=sys.stderr)
            return 2
        for name in names:
            part = out_dir / f"{name}.zip.part"
            build_plugin(root, name, part)
            try:
                _compiles(part)
            except ValueError:
                part.unlink()
                raise
            built = part.replace(out_dir / f"{name}.zip")
            print(f"built {built} ({built.stat().st_size} bytes)")
    except (ValueError, OSError) as e:
        print(f"build_pyz: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
