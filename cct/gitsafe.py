"""Run git on the host in a repo an agent can write, without running anything its config names.

A repo's own config can make a plain `git status` or `git fetch` start a program. The knobs:

- `core.fsmonitor`, `core.hooksPath` and `.git/hooks/*`;
- `filter.<name>.clean|smudge|process`, picked by `.gitattributes` or `.git/info/attributes`;
- `core.sshCommand`, `core.gitProxy`, `core.askPass`, `credential.helper`,
  `core.alternateRefsCommand`, `remote.<name>.uploadpack|receivepack|vcs`, `ext::` URLs
  (`protocol.ext.allow`);
- `diff.external`, `diff.<name>.command|textconv`, `merge.<name>.driver`, `gpg.program`
  (`log.showSignature`, `merge.verifySignatures`), `core.pager`, `pager.*`, `core.editor`,
  `sequence.editor`, `alias.*`;
- `include.path` (any of these from another file), `submodule.<name>.update = !cmd`, and all of
  the above again in the config of every submodule git descends into.

`-c` cannot close that list: filter names are the repo's to choose, and a live agent can add one
between a listing and the run. So the repo's config is never what git reads. `shadow` builds a
private GIT_COMMON_DIR in a temp folder: links to the repo's objects, refs and worktrees, no
hooks, no attributes file, and a config holding only SAFE_CONFIG plus the values matched by INERT
(an allowlist). The user's own ~/.gitconfig and /etc/gitconfig still apply: they are the host's.

GIT_SAFE alone is enough only for commands that touch no file content and no network: `rev-parse`,
`worktree list|move|repair|prune` and `worktree add --no-checkout` (they read or write paths in the
real common dir, so they need it).
The caller's own GIT_* variables are dropped too (`clean_env`; UNSET in a shell): with GIT_DIR set
to repo b, a `git -C a reset --hard` resets b. `cwd` alone names the repo.
Submodules: never let git descend (`--ignore-submodules=dirty`); `dirty` visits each one itself.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import subprocess
import tempfile
from typing import TYPE_CHECKING

from cct import privdirs

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

__all__ = ["GIT_SAFE", "SH", "UNSET", "clean_env", "dirty", "run", "shadow"]

GIT_SAFE = (
    "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
    "-c", "protocol.ext.allow=never",
)  # fmt: skip
SAFE_CONFIG = """[core]
\tbare = false
\tfsmonitor = false
\thooksPath = /dev/null
[protocol "ext"]
\tallow = never
[submodule]
\trecurse = false
[fetch]
\trecurseSubmodules = false
[gc]
\tauto = 0
[maintenance]
\tauto = false
"""
# Plain values only, none of which git runs or takes a program from.
_FIXED = (
    "core.repositoryformatversion", "core.filemode", "core.ignorecase", "core.symlinks",
    "core.autocrlf", "core.eol", "core.precomposeunicode", "core.sparsecheckout",
    "core.sparsecheckoutcone", "extensions.objectformat", "extensions.refstorage",
)  # fmt: skip
INERT = re.compile(
    "|".join(map(re.escape, _FIXED))
    + r"|branch\..+\.(?:remote|merge)|remote\..+\.(?:url|pushurl|fetch|gh-resolved)",
    re.DOTALL,
)
_LINKS = ("objects", "refs", "packed-refs", "logs", "shallow", "worktrees", "reftable")
_SETUP_S = 10.0
_DEPTH = 4  # nested submodules looked into; a deeper one counts as changed


def clean_env() -> dict[str, str]:
    """This process's environment without any GIT_* variable (GIT_CONFIG_COUNT/KEY_n included)."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _out(argv: list[str], cwd: str) -> str | None:
    try:
        r = subprocess.run(
            ["git", *GIT_SAFE, *argv], cwd=cwd, env=clean_env(), capture_output=True,
            timeout=_SETUP_S, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return os.fsdecode(r.stdout) if r.returncode == 0 else None


def _entry(key: str, value: str) -> str:
    """One `key = value` in config file syntax, quoted so that it can only be that value."""
    section, _, rest = key.partition(".")
    sub, _, name = rest.rpartition(".")
    esc = sub.replace("\\", "\\\\").replace('"', '\\"')
    val = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    head = f'[{section} "{esc}"]' if sub else f"[{section}]"
    return f'{head}\n\t{name} = "{val}"\n'


def _inert(path: str) -> str:
    """The allowlisted entries of one config file; its includes are not followed."""
    raw = _out(["config", "--file", path, "--no-includes", "--list", "-z"], "/")
    out = []
    for item in (raw or "").split("\0"):
        key, eq, value = item.partition("\n")
        if INERT.fullmatch(key):
            out.append(_entry(key, value if eq else "true"))
    return "".join(out)


def _submodules_unread(top: str) -> str:
    """`ignore = dirty` per submodule: keeps a git started by a child (gh) out of them too."""
    path = os.path.join(top, ".gitmodules")
    raw = _out(["config", "--file", path, "--no-includes", "--list", "--name-only", "-z"], "/")
    names = {
        k.partition(".")[2].rpartition(".")[0]
        for k in (raw or "").split("\0")
        if k.startswith("submodule.")
    }
    return "".join(_entry(f"submodule.{n}.ignore", "dirty") for n in sorted(names) if n)


@contextlib.contextmanager
def shadow(cwd: str) -> Iterator[dict[str, str] | None]:
    """The env for git (or a program that calls git) in `cwd`'s repo; None when there is none."""
    found = _out(
        [
            "rev-parse", "--path-format=absolute", "--absolute-git-dir", "--git-common-dir",
            "--show-toplevel",
        ],
        cwd,
    )  # fmt: skip
    paths = (found or "").splitlines()
    if len(paths) != 3:
        yield None
        return
    gitdir, common, top = paths
    with tempfile.TemporaryDirectory(prefix="cct-git-") as tmp:
        for name in _LINKS:
            if os.path.lexists(os.path.join(common, name)):
                os.symlink(os.path.join(common, name), os.path.join(tmp, name))
        privdirs.makedirs(os.path.join(tmp, "info"), 0o700)
        os.symlink(os.path.join(common, "info/exclude"), os.path.join(tmp, "info/exclude"))
        text = (
            SAFE_CONFIG
            + _inert(os.path.join(common, "config"))
            + _inert(os.path.join(gitdir, "config.worktree"))
            + _submodules_unread(top)
        )
        with open(os.path.join(tmp, "config"), "wb") as fh:
            fh.write(os.fsencode(text))
        yield {
            **clean_env(),
            "GIT_DIR": gitdir,
            "GIT_WORK_TREE": top,
            "GIT_COMMON_DIR": tmp,
            "GIT_OPTIONAL_LOCKS": "0",
        }


def run(
    cwd: str, *args: str, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """`git args` in `cwd` under `shadow`; rc 128 when there is no repo.

    `env` adds to the child's environment: the only way a GIT_* variable gets there.
    """
    argv = ["git", *GIT_SAFE, *args]
    with shadow(cwd) as repo:
        if repo is None:
            return subprocess.CompletedProcess(argv, 128, "", "not a git work tree")
        return subprocess.run(
            argv, cwd=cwd, env={**repo, **(env or {})}, capture_output=True, text=True,
            errors="surrogateescape", check=False,
        )  # fmt: skip


def dirty(cwd: str, depth: int = _DEPTH) -> list[str] | None:
    """`git status --porcelain` lines, submodules included; None when git cannot say."""
    r = run(cwd, "status", "--porcelain", "--ignore-submodules=dirty")
    top, idx = run(cwd, "rev-parse", "--show-toplevel"), run(cwd, "ls-files", "-s", "-z", ":/")
    if r.returncode or top.returncode or idx.returncode:
        return None
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    for item in idx.stdout.split("\0"):
        meta, _, _ = item.partition("\t")
        if not meta.startswith("160000 "):
            continue
        # `ls-files` names are relative to cwd
        rel = item.partition("\t")[2]
        sub = os.path.join(cwd, rel)
        if os.path.lexists(os.path.join(sub, ".git")) and (
            depth <= 0 or dirty(sub, depth - 1) != []
        ):
            lines.append(f" M {rel}")
    return lines


# `clean_env` for a shell script: a statement to put in front of its first git
UNSET = (
    r"for _v in $(env | sed -n 's/^\(GIT_[A-Za-z0-9_]*\)=.*/\1/p'); "
    'do unset "$_v"; done; '
)
# The same for a shell on another host, whose cct may be older than this one. `cct_git <top> args`
# is `run`, `cct_dirty <top>` prints the lines of `dirty`. Only the values the callers need are
# carried over: the fixed ones and origin's URL.
SH = (
    f"{UNSET}"
    "cct_git() ( w=$1; shift; "
    'g=$(git -C "$w" rev-parse --absolute-git-dir) || exit 128; '
    'c=$(cd "$w" && cd "$(git rev-parse --git-common-dir)" && pwd -P) || exit 128; '
    "s=$(mktemp -d) || exit 128; r=0; "
    f'for n in {" ".join(_LINKS)}; do [ ! -e "$c/$n" ] || ln -s "$c/$n" "$s/$n"; done; '
    'mkdir "$s/info"; ln -s "$c/info/exclude" "$s/info/exclude"; '
    f'printf %s {shlex.quote(SAFE_CONFIG)} > "$s/config"; '
    f'for k in {" ".join(_FIXED)} remote.origin.url; do for f in "$c/config" "$g/config.worktree"; '
    'do if v=$(git config --file "$f" --no-includes --get "$k" 2>/dev/null); '
    'then case $v in -*) ;; *) git config --file "$s/config" "$k" "$v";; esac; fi; done; done; '
    'git config --file "$s/config" remote.origin.fetch "+refs/heads/*:refs/remotes/origin/*"; '
    '( cd "$w" && GIT_DIR=$g GIT_WORK_TREE=$w GIT_COMMON_DIR=$s '
    f'git {" ".join(GIT_SAFE)} "$@" ) || r=$?; '
    'rm -rf "$s"; exit $r ); '
    "cct_dirty() ( w=$1; d=${2:-0}; "
    'cct_git "$w" status --porcelain --ignore-submodules=dirty || echo "?? $w"; '
    'cct_git "$w" ls-files -s | grep "^160000 " | cut -f2- | while IFS= read -r m; do '
    'case $m in \\"*) echo " M $m"; continue;; esac; '
    '[ -e "$w/$m/.git" ] || continue; '
    f'if [ "$d" -ge {_DEPTH} ] || [ -n "$(cct_dirty "$w/$m" $((d + 1)))" ]; '
    'then echo " M $m"; fi; done ); '
)
