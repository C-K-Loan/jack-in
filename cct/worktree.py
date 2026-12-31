"""One git worktree + branch per agent (`cct <name> --new --worktree`) and its cleanup.

Opt-in: nothing here runs unless the spawn carries `--worktree` or the operator runs
`cct worktree-clean`. The worktree and the branch are both named after the agent and sit in
`<repo>/../wt/<name>`. A `.worktreeinclude` at the repo root (gitignore syntax, the convention
Claude Code and ccmanager share) lists gitignored files to copy in; a file is copied only if it
matches a pattern AND is gitignored, and files that look like secrets are never copied.

Cleanup never deletes: it refuses while the worktree has uncommitted work, an unmerged branch or a
live agent, and otherwise MOVES the worktree into `<repo>/../wt/.merged/` (the branch stays).

An agent can write the repo, so its config, hooks and filters must run nothing here: every git call
goes through gitsafe. `worktree add|list|move` need the real common dir (under the shadow a new
worktree would be registered in the temp folder), so they run with GIT_SAFE and touch no file
content: `add` checks nothing out, the checkout is its own call under the shadow.
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import stat
import subprocess
import sys
import time
from typing import IO

from . import beneath, gitsafe, names, privdirs
from .errors import failed, usage

__all__ = ["clean", "copy_includes", "create"]

INCLUDE_FILE = ".worktreeinclude"
_SAFE_SUFFIX = (".example", ".sample", ".template", ".dist")
_SECRET_GLOBS = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*")
_SECRET_WORDS = ("secret", "credential", "token", "password", ".netrc")


def _git(repo: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Git with GIT_SAFE only: for `rev-parse` and `worktree`, which read no file content."""
    return subprocess.run(
        ["git", *gitsafe.GIT_SAFE, "-C", repo, *args], env=gitsafe.clean_env(),
        capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip


def _toplevel(cwd: str) -> str:
    r = _git(cwd, "rev-parse", "--show-toplevel")
    if r.returncode != 0:
        raise usage(f"cct: --worktree needs a git repository (cwd {cwd} is not one)")
    return r.stdout.strip()


def _is_secret(rel: str) -> bool:
    base = os.path.basename(rel).lower()
    if base.endswith(_SAFE_SUFFIX):
        return False
    return any(fnmatch.fnmatch(base, g) for g in _SECRET_GLOBS) or any(
        w in base for w in _SECRET_WORDS
    )


def _listed(repo: str, *opts: str) -> set[str]:
    r = gitsafe.run(repo, "ls-files", "--others", "--ignored", "-z", *opts)
    return {p for p in r.stdout.split("\0") if p}


def _plain_path(dest: str, rel: str) -> bool:
    """`rel` under `dest` is a new file reached through real folders only (no symlink, no clash)."""
    here = dest
    parts = rel.split("/")
    for part in parts[:-1]:
        here = os.path.join(here, part)
        if os.path.islink(here) or (os.path.exists(here) and not os.path.isdir(here)):
            return False
    return not os.path.lexists(os.path.join(here, parts[-1]))


def _open_source(repo: str, rel: str) -> IO[bytes]:
    """The plain file `rel` of `repo`, opened without following a link.

    A live agent can write `repo`: a link swapped in after the listing is an OSError here, never a
    copy of the file it points at.
    """
    st = beneath.lstat(repo, rel)
    return beneath.open_file(repo, rel, (st.st_dev, st.st_ino))


def _copy_new(src: IO[bytes], target: str) -> None:
    """Copy open file `src` with its mode and times to `target`, which must not exist yet."""
    privdirs.makedirs(os.path.dirname(target))
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        shutil.copyfileobj(src, out)
        out.flush()  # before the times: a later write would move them
        st = os.fstat(src.fileno())
        os.fchmod(out.fileno(), stat.S_IMODE(st.st_mode))
        os.utime(out.fileno(), ns=(st.st_atime_ns, st.st_mtime_ns))


def copy_includes(repo: str, dest: str) -> tuple[list[str], list[str], list[str]]:
    """Copy the `.worktreeinclude` files from `repo` into `dest`: (copied, secrets, in the way).

    Secrets are not copied. Neither is a file whose target exists in `dest` or sits behind a
    symlink there: the branch checked out in `dest` can track links, and a copy through one would
    overwrite any file of the user. Checked before anything is made.
    """
    if not os.path.isfile(os.path.join(repo, INCLUDE_FILE)):
        return [], [], []
    wanted = _listed(repo, "--exclude-standard") & _listed(repo, f"--exclude-from={INCLUDE_FILE}")
    copied: list[str] = []
    skipped: list[str] = []
    in_the_way: list[str] = []
    for rel in sorted(wanted):
        src = os.path.join(repo, rel)
        if _is_secret(rel):
            skipped.append(rel)
        elif not os.path.isfile(src) or os.path.islink(src):
            continue
        elif not _plain_path(dest, rel):
            in_the_way.append(rel)
        else:
            try:
                fh = _open_source(repo, rel)
            except OSError as e:
                print(f"cct: NOT copied ({e.strerror or e}): {rel}", file=sys.stderr)
                continue
            with fh:
                _copy_new(fh, os.path.join(dest, rel))
            copied.append(rel)
    return copied, skipped, in_the_way


def wt_root(repo: str) -> str:
    """Where the worktrees of `repo` live: the `wt` folder beside it."""
    return os.path.join(os.path.dirname(repo), "wt")


def create(cwd: str, name: str, base: str = "") -> str:
    """Make worktree + branch `name` from `base` (default HEAD) of the repo at `cwd`; its path."""
    names.validate_name(name)
    repo = _toplevel(cwd)
    path = os.path.join(wt_root(repo), name)
    if os.path.exists(path):
        raise failed(f"cct: --worktree: {path} already exists (cct worktree-clean {name}?)")
    r = _git(repo, "worktree", "add", "--no-checkout", "-b", name, path, base or "HEAD")
    if r.returncode == 0:
        r = gitsafe.run(path, "reset", "-q", "--hard")
    if r.returncode != 0:
        raise failed(f"cct: --worktree: git worktree add failed: {r.stderr.strip()}")
    copied, skipped, in_the_way = copy_includes(repo, path)
    print(f"cct: worktree {path} on branch {name}", file=sys.stderr)
    if copied:
        print(f"cct: copied {len(copied)} file(s) from {INCLUDE_FILE}", file=sys.stderr)
    if skipped:
        print(
            f"cct: NOT copied (look like secrets): {', '.join(skipped)}",
            file=sys.stderr,
        )
    if in_the_way:
        print(
            f"cct: NOT copied (the branch has a file or a link there): {', '.join(in_the_way)}",
            file=sys.stderr,
        )
    return path


def _find(repo: str, name: str) -> str:
    """The path of the linked worktree whose branch is `name` ('' if none)."""
    path = ""
    out = _git(repo, "worktree", "list", "--porcelain").stdout
    for ln in out.splitlines():
        if ln.startswith("worktree "):
            path = ln[9:]
        elif ln == f"branch refs/heads/{name}" and path != repo:
            return path
    return ""


def clean(cwd: str, name: str, base: str = "", live: bool = False) -> str:
    """Move the merged, clean worktree of agent `name` aside (never deletes); its new path.

    Refuses while the agent is live (`live`), the worktree has uncommitted or untracked work, or
    the branch is not merged into `base` (default: the main checkout's HEAD).
    """
    repo = _toplevel(cwd)
    path = _find(repo, name)
    if not path:
        raise failed(f"cct: worktree-clean: no worktree on branch '{name}' in {repo}")
    if live:
        raise failed(f"cct: worktree-clean: '{name}' is live; `cct kill {name}` first")
    if gitsafe.dirty(path) != []:  # None = git cannot say: refused too
        raise failed(f"cct: worktree-clean: {path} has uncommitted work; commit or move it first")
    merged = gitsafe.run(repo, "merge-base", "--is-ancestor", name, base or "HEAD")
    if merged.returncode != 0:
        raise failed(f"cct: worktree-clean: branch '{name}' is not merged into {base or 'HEAD'}")
    aside = os.path.join(wt_root(repo), ".merged")
    privdirs.makedirs(aside)
    target = os.path.join(aside, f"{name}-{time.strftime('%Y%m%d-%H%M%S')}")
    r = _git(repo, "worktree", "move", path, target)
    if r.returncode != 0:
        raise failed(f"cct: worktree-clean: move failed: {r.stderr.strip()}")
    return target
