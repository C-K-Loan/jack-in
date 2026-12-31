"""`cct move <name> <host>`: move an agent (its cwd, transcript and mapping) to another host.

The by-hand recipe this automates: kill the agent, rsync its cwd to the SAME path on the target,
copy the transcript (sha256 checked on both ends), spawn it there with the same name / fleet /
engine / model / account / flags, and only once it is live AND answering archive the source.

Safety shape (every line below is a refusal or an ordering that exists for a measured reason):
- dry-run by default; ``--apply`` acts. The plan is printed either way.
- a mid-turn agent, or one a human is attached to, is refused unless ``--force``.
- rsync NEVER deletes, and never carries secrets (the secrets folder, OAuth credential files).
- ``--exclude <pattern>`` (repeatable) keeps big or machine-bound subtrees out of the cwd copy.
- ``--merge`` lets the copy land in a target folder that already holds files (a different copy
  of the tree): rsync ``--update`` never overwrites a file that is NEWER on the target, nothing
  is moved aside, and the plan lists what WOULD be overwritten. A dirty git target is still
  refused.
- the DEFAULT target on a bulk host (one of ``CCT_MOVE_BULK_HOSTS``) is
  ``<CCT_MOVE_BULK_ROOT>/<org>/<project>/<same subpath>`` derived from the agent's
  ``~/Agent/<org>/<project>/...`` cwd: the root disk's ``~/Agent`` there is for cct itself only,
  so a ``~/Agent/cct/...`` cwd keeps its own path. ``--to-cwd`` overrides; ``CCT_MOVE_BULK_ROOT``
  re-roots it (empty turns it off).
- AFTER a move to a bulk host: ``MOVED-TO-<HOST>.md`` (date + the path there) is left in the
  source cwd (the source copy stays; ``--mark`` does the same for any host) and the human is
  told what this command does not do: ``register-app.sh --host <host>`` for a registry card,
  private vhosts, crons.
- PREFLIGHT (bulk hosts): crons, systemd --user units or listening ports on THIS host that
  reference the cwd, and hardware markers (chrome profile dirs, ``.needs-human``) make
  ``--apply`` refuse with the list; ``--force-preflight`` overrides. A dry run lists them.
- the copy is SIZE-CHECKED against the target (``df`` of the nearest existing parent of the target
  folder): a tree that will not fit (plus 10% headroom) is refused always, and one over
  ``BIG_CWD_BYTES`` is refused unless ``--big`` (is this really ONE agent's folder?).
- CODE goes git-first: a cwd that is a repo ROOT (not a linked worktree) with an ``origin``, a clean
  tree and HEAD pushed to its upstream is cloned on the target at the same commit (a failed clone
  falls back to rsync). Anything else is rsynced without ``node_modules .venv __pycache__ dist build
  target .next``. Ignored ``.env`` files are copied either way, mode 600.
- ``--no-copy`` / ``--to-cwd <path>`` adopt a cwd that already exists on the target (``--to-cwd``
  names it): nothing of the tree is copied, only the transcript (sha256 checked) and the mapping.
- a LIVE agent's cwd is copied once BEFORE it is killed: an unreachable path, a missing rsync
  or a full disk on the target refuses the move with the agent still running. The copy after
  the kill is then only the delta, so the agent is down for the delta, not the whole tree.
- the name claim is handed over BEFORE the target spawns: once the source is stopped and
  copied it is archived (`moved_to` recorded), so it cannot hold the name (or, in the central
  DB, the claim) against the target; a failed spawn unarchives it and, for a live agent,
  RESTORES it (resumed here). A target that spawned but did not verify may be LIVE: the
  message says so, the source is unarchived but never resumed (two copies of one
  conversation).
- a name-claim conflict still retries (the target's replica lags the primary for minutes).
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import io
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

from . import archive, engines, gitsafe, legacy, lifecycle, mapping, monitor, remote, transcripts
from .errors import (
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_QUEUED,
    EXIT_UNCONFIRMED,
    EXIT_USAGE,
    CctError,
    failed,
    usage,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = ["EXCLUDES", "run"]


def _never_copied() -> tuple[str, ...]:
    """`EXCLUDES` and the secret folders of this installation; no copy when those are unreadable."""
    return (*(f"{d}/" for d in legacy.names("secret_dirs")), *EXCLUDES)


# Never copied: the secrets tree and rotating OAuth credentials (a copied refresh token
# invalidates the original on its next rotation).
EXCLUDES = (
    ".credentials.json",
    ".credentials.json.*",
    ".claude.json",
    ".oauth*",
    # codex's login: a rotating refresh token, exactly like claude's. The target logs in for itself.
    "auth.json",
    "auth.json.*",
    ".codex/auth*",
)
# Build output and caches the rsync copy leaves behind (the move runbook).
# `/.git/worktrees/` (anchored) is the repo's linked-worktree admin: its gitdir files name
# source-host paths, so on the target they lock the branches to checkouts that are not there.
COPY_EXCLUDES = (
    "node_modules", ".venv", "__pycache__", "dist", "build", "target", ".next", "/.git/worktrees/",
)  # fmt: skip
# A cwd that is (inside) one of these is refused outright: it is a home, not an agent folder.
# (and every `.claude-<account>`, checked by prefix in the guard)
_FORBIDDEN_UNDER = (".claude", ".ssh", ".cct", ".gnupg")
# claude-shaped engines: the same transcript store and resume flags. `dummy` is the test-only
# stand-in (it needs CCT_ENGINE_CMD_DUMMY on the target too, forwarded by `_target_env`), which is
# what lets a move be benchmarked without a real claude (M16). `codex` keeps its transcript as a
# rollout file under <codex home>/sessions/Y/M/D/ (found by the uuid in its NAME, copied to the same
# relative place on the target) and resumes with `codex resume <uuid>`. opencode and agy have no
# resume proven, so they still refuse.
MOVABLE_ENGINES = ("claude", "dummy", "codex")
CWD_PROMPT = "Use session directory"  # codex resume's cwd choice dialog
SPAWN_DEADLINE = (
    120.0  # the spawn hop's own budget: a loaded target spawns past the 20 s probe default
)
CLAIM_RETRIES = 4  # replica lag is minutes; the spawn is retried a few times, spaced out
VERIFY_POLLS = 30
# A probe sent but not turn-confirmed: the reply is waited for up to REPLY_BUDGET_S of sleeping. The
# pane is looked at ONCE at once, then after 1, 2, 4, 8 s and every REPLY_POLL_S (cap) after that: a
# reply that is already there costs no wait (a fixed 15 s sleep BEFORE the first look added ~42 s to
# every move whose probe was not confirmed within send's own 8 s window).
REPLY_BUDGET_S = 600.0
REPLY_FIRST_S = 1.0
REPLY_POLL_S = 15.0
_GIT = " ".join(("git", *gitsafe.GIT_SAFE))  # in scripts: only where gitsafe says it is enough


def _bulk_hosts(env: Mapping[str, str]) -> tuple[str, ...]:
    """The ssh aliases that have a bulk disk (`CCT_MOVE_BULK_HOSTS`, comma list).

    The shipped default is EMPTY: no host is a "lab box" until the profile names it, so nothing
    silently treats a stranger's machine as one.
    """
    raw = env.get("CCT_MOVE_BULK_HOSTS") or ""
    return tuple(h for h in (s.strip() for s in raw.split(",")) if h)


BIG_CWD_BYTES = 5 * 1024**3  # the plan warns above this
MERGE_LIST = 20  # how many to-be-overwritten files a --merge plan names


def _sh(
    cfg: Config, host: str, command: str, *, timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    """Run a plain shell command on `host` over cct's own ssh settings (BatchMode, timeouts)."""
    argv = [*remote.ssh_prefix(cfg, host), host, command]
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, env=cfg.child_env(), check=False
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        # A CctError, like every other transport failure here: the callers' `except CctError`
        # arms are what restore a source that was already stopped (a raw TimeoutExpired skipped
        # them, left the agent down and aborted the rest of a --fleet move with a traceback).
        what = (
            f"gave no answer within {timeout:g}s" if isinstance(e, subprocess.TimeoutExpired) else e
        )
        raise failed(f"cct move: a shell command on '{host}' {what}") from None


def _rsync(
    cfg: Config,
    host: str,
    src: str,
    dst: str,
    *,
    is_dir: bool,
    progress: bool = False,
    exclude: tuple[str, ...] = (),
    update: bool = False,
    copy_links: bool = False,
    extra: tuple[str, ...] = (),
    include: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    """Rsync `src` to `host:dst`. NO --delete, ever. `progress` shows rsync's own progress line.

    `exclude` adds caller patterns to the fixed secrets list; `update` (--merge) makes rsync skip
    every file that is NEWER on the target. `copy_links` sends the file a symlink points to when
    the link leaves the copied tree (an absolute link into ANOTHER session's dir), so the target
    never gets a dangling link; links that stay inside the tree are kept as links. `include`
    holds rsync filter args (`--include=...`) that go BEFORE every exclude (first match wins).
    """
    ssh = " ".join(shlex.quote(a) for a in remote.ssh_prefix(cfg, host))
    excl = [*include, *(f"--exclude={e}" for e in (*_never_copied(), *exclude))]
    s = src.rstrip("/") + "/" if is_dir else src
    d = dst.rstrip("/") + "/" if is_dir else dst
    argv = ["rsync", "-a", *(["-u"] if update else []), *(["--info=progress2"] if progress else [])]
    argv += ["--copy-unsafe-links"] if copy_links else []
    argv += ["-e", ssh, *excl, *extra]  # `extra`: raw filter args, after the secrets excludes
    argv += [s, f"{host}:{d}"]
    # progress: rsync's stdout is the terminal; only stderr is kept (for the error message)
    return subprocess.run(
        argv,
        stdout=None if progress else subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=cfg.child_env(),
        check=False,
    )


def _rsync_names(
    cfg: Config, host: str, src: str, dst: str, exclude: tuple[str, ...], *, update: bool
) -> list[str]:
    """Files a dry-run rsync would REPLACE on the target (it exists there and differs)."""
    ssh = " ".join(shlex.quote(a) for a in remote.ssh_prefix(cfg, host))
    excl = [f"--exclude={e}" for e in (*_never_copied(), *exclude)]
    argv = ["rsync", "-rn", *(["-u"] if update else []), "--existing", "--out-format=%n"]
    argv += ["-e", ssh, *excl, src.rstrip("/") + "/", f"{host}:{dst.rstrip('/')}/"]
    r = subprocess.run(
        argv, capture_output=True, text=True, env=cfg.child_env(), check=False, timeout=900
    )
    if r.returncode != 0:
        raise failed(
            f"cct move: could not compare {src} with {host}:{dst} (rsync rc {r.returncode})"
        )
    return [ln for ln in r.stdout.splitlines() if ln and not ln.endswith("/")]


def _merge_preview(cfg: Config, host: str, p: dict[str, Any]) -> None:
    """What `--merge` would overwrite on the target, and how many newer target files it keeps.

    Both lists come from dry runs: `--existing` limits rsync to files already on the target;
    without `-u` that is every differing file, with `-u` only those the source has NEWER.
    """
    ex = p["exclude"]
    differ = _rsync_names(cfg, host, p["cwd"], p["tcwd"], ex, update=False)
    over = _rsync_names(cfg, host, p["cwd"], p["tcwd"], ex, update=True)
    p["overwrite"], p["kept"] = over, len(differ) - len(over)


def _cwd_bytes(cwd: str) -> int | None:
    """Disk size of the cwd tree (`du -sk`), None when it cannot be measured in time."""
    try:
        # rc ignored on purpose: du exits 1 on one unreadable
        # file but still prints the total; an unparsable output returns None
        r = subprocess.run(
            ["du", "-sk", *(f"--exclude={e}" for e in COPY_EXCLUDES), cwd],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return int(r.stdout.split()[0]) * 1024
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def _tracked_kept(cwd: str) -> tuple[str, ...]:
    """Rsync filter args that keep git-TRACKED files under a `COPY_EXCLUDES` name (#1116).

    The excludes are unanchored (`build` matches `tools/build/gen.py` at any depth), so without
    this a tracked source dir called build/dist/target is dropped. Each tracked path with such a
    component gets `--include=/path` plus its parent dirs; a skipped-name DIR that holds tracked
    files also gets `--exclude=/dir/*` so its untracked build output still stays behind.
    """
    r = gitsafe.run(cwd, "ls-files", "-z")
    out: list[str] = []
    seen: set[str] = set()
    for path in r.stdout.split("\0") if r.returncode == 0 else []:
        parts = path.split("/")
        if not any(c in COPY_EXCLUDES for c in parts):
            continue
        for i in range(1, len(parts) + 1):
            rel = "/".join(parts[:i])
            if rel in seen:
                continue
            seen.add(rel)
            leaf = i == len(parts)
            out.append(f"--include=/{rel}" + ("" if leaf else "/"))
    dirs = {
        rel
        for rel in seen
        if rel.rsplit("/", 1)[-1] in COPY_EXCLUDES and os.path.isdir(os.path.join(cwd, rel))
    }
    stars = sorted(dirs)
    return (*out, *(f"--exclude=/{d}/*" for d in stars))


def _git_head(cwd: str) -> str:
    r = gitsafe.run(cwd, "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else ""


# The userinfo ends at the LAST `@` before the first `/` (a raw `@` may sit inside a password).
# The scheme is optional: the scp form `[user@]host:path` has a userinfo too.
_URL_USERINFO = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://)?([^/]*)@")


def _redact_url(url: str) -> str:
    """`scheme://user:token@host/p` -> `scheme://***@host/p`: userinfo is never printed.

    A bare scp login (`git@host:o/r`) is no secret and stays readable.
    """
    m = _URL_USERINFO.match(url)
    if m is None or (m.group(1) is None and ":" not in m.group(2)):
        return url
    return f"{m.group(1) or ''}***@{url[m.end() :]}"


def _url_has_credential(url: str) -> bool:
    """A password or token in the URL: `user:pw@` anywhere, or any userinfo on http(s).

    `ssh://git@host/...` and `git@host:o/r` carry only a login name, not a secret.
    """
    m = _URL_USERINFO.match(url)
    if m is None:
        return False
    return ":" in m.group(2) or (m.group(1) or "").lower().startswith("http")


def _git_transfer(cwd: str) -> dict[str, str] | None:
    """The clone recipe when the code can travel by git, else None (rsync it).

    Needs a repo ROOT (a real `.git` dir: a linked worktree's git data is elsewhere), an `origin`,
    a branch, a clean tree (untracked files count) and HEAD EQUAL to its upstream, which must be
    `origin/<same branch>` (a HEAD behind it would clone a newer tip than the one here, #1117).
    """

    def git(*a: str) -> str | None:
        r = gitsafe.run(cwd, *a)
        return r.stdout.strip() if r.returncode == 0 else None

    if not os.path.isdir(os.path.join(cwd, ".git")) or gitsafe.dirty(cwd) != []:
        return None
    url, branch, head = (
        git("remote", "get-url", "origin"),
        git("symbolic-ref", "-q", "--short", "HEAD"),
        git("rev-parse", "HEAD"),
    )
    if not (url and branch and head) or url.startswith("-") or branch.startswith("-"):
        return None  # a leading dash would be read as an option on the target
    if (
        git("rev-parse", "@{u}") != head
        or git("rev-parse", "--abbrev-ref", "@{u}") != f"origin/{branch}"
    ):
        return None
    if _url_has_credential(url):
        return None  # the target authenticates for itself; a secret never rides a command line
    return {"url": url, "branch": branch, "head": head}


def _git_clone(cfg: Config, host: str, p: dict[str, Any]) -> bool:
    """Clone (or fast-forward) the repo on the target to the commit that is here."""
    g, t = p["git"], shlex.quote(p["tcwd"])
    url, br, head = shlex.quote(g["url"]), shlex.quote(g["branch"]), g["head"]
    # a fresh clone that fails is moved aside (moves only) and the empty dir put back, so the
    # rsync fallback never mixes the source tree into half a clone (#1117)
    aside = _aside_sh('"$t"', '"$t.cct-clone-failed.$$"')  # worktree-aware rename (#1158)
    script = (
        f'{gitsafe.SH}set -e; t={t}; b={br}; if [ -d "$t/.git" ]; then '
        f'n=$(cct_git "$t" rev-parse -q --verify "refs/heads/$b" || true); '
        f'cct_git "$t" fetch -q origin; '
        f'cct_git "$t" checkout -q "$b"; cct_git "$t" merge -q --ff-only {head}; '
        # a branch checkout just made: its upstream went to the shadow config, record it for real
        f'if [ -z "$n" ]; then git config --file "$t/.git/config" "branch.$b.remote" origin; '
        f'git config --file "$t/.git/config" "branch.$b.merge" "refs/heads/$b"; fi; '
        f'else mkdir -p "$(dirname "$t")"; '
        f'if ! {{ {_GIT} clone -q -b "$b" -- {url} "$t" '
        f'&& cct_git "$t" reset -q --hard {head}; }}; '
        f'then {aside}; mkdir -p "$t"; exit 1; fi; fi; '
        f'[ "$(cct_git "$t" rev-parse HEAD)" = {head} ]'
    )
    return _sh(cfg, host, script, timeout=600).returncode == 0


def _probe_script(tcwd: str) -> str:
    """Shell that prints none | empty | plain | git <HEAD|-> <dirty count> for `tcwd`."""
    d = shlex.quote(tcwd)
    # git only when `d` IS the repo's top level: a subfolder of some other repo is just a folder
    return (
        f"if [ ! -e {d} ]; then echo none; "
        f'elif [ -d {d} ] && [ -z "$(ls -A {d})" ]; then echo empty; '
        f"else {gitsafe.SH}if t=$({_GIT} -C {d} rev-parse --show-toplevel 2>/dev/null) "
        f'&& [ "$t" = "$(cd {d} && pwd -P)" ]; '
        f"then echo git; {_GIT} -C {d} rev-parse -q --verify HEAD 2>/dev/null || echo -; "
        f"cct_dirty {d} 2>/dev/null | wc -l; "
        f"else echo plain; fi; fi"
    )


def _probe_target_cwd(cfg: Config, host: str, tcwd: str) -> dict[str, Any]:
    """What is at `tcwd` on the target: ``{exists, git, head, dirty}`` (one read-only ssh)."""
    r = _sh(cfg, host, _probe_script(tcwd))
    if r.returncode != 0:
        raise failed(f"cct move: cannot probe {tcwd} on {host} (rc {r.returncode})")
    out = (r.stdout or "").split()
    kind = out[0] if out else "none"
    if kind != "git" or len(out) < 3:
        return {
            "exists": kind in ("git", "plain"),
            "dir": kind in ("git", "plain", "empty"),  # an empty folder is a valid adopt target
            "git": False,
            "head": "",
            "dirty": 0,
        }
    return {
        "exists": True,
        "dir": True,
        "git": True,
        "head": "" if out[1] == "-" else out[1],
        "dirty": int(out[2]) if out[2].isdigit() else 0,
    }


def _target_dir(probe: dict[str, Any]) -> bool:
    """A folder is there to adopt (an EMPTY one counts; `exists` means 'holds something')."""
    return bool(probe.get("dir", probe["exists"]))


def _target_conflict(probe: dict[str, Any], local_head: str) -> str:
    """Why the target checkout must not be rsynced over ('' when it is safe to merge)."""
    if not probe["exists"]:
        return ""
    if not probe["git"]:
        return "it already holds files and is not a checkout of this repo"
    if probe["head"] != local_head:
        theirs, ours = probe["head"][:12] or "none", local_head[:12] or "none"
        return f"it is a different checkout (HEAD {theirs}, here {ours})"
    if probe["dirty"]:
        return f"it has {probe['dirty']} uncommitted change(s)"
    return ""


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_host(host: str) -> None:
    if not host or host.startswith("-") or any(c.isspace() for c in host):
        raise usage(f"cct move: bad host {host!r}")


def _probe_target(cfg: Config, host: str) -> str:
    """Prove the target is reachable, runs OUR cct, is NOT this machine; return its $HOME."""
    r = _sh(cfg, host, 'hostname; printf "%s" "$HOME"')
    out = (r.stdout or "").splitlines()
    if r.returncode != 0 or len(out) < 2:
        raise failed(f"cct move: cannot reach host '{host}' over ssh (rc {r.returncode})")
    if out[0].split(".")[0] == socket.gethostname().split(".")[0]:
        raise usage(f"cct move: '{host}' is THIS machine ({out[0]}) — nothing to move")
    v = remote.run(cfg, host, ["--version"])
    if v.returncode != 0 or not remote.is_cct_banner(v.stdout or ""):
        raise failed(f"cct move: no cct on '{host}' (probe rc {v.returncode})")
    return out[1]


def _remote_path(path: str, home: str, remote_home: str) -> str:
    """The same location on the target: re-rooted when under $HOME, else the same absolute path."""
    rel = os.path.relpath(path, home)
    return path if rel.startswith("..") else os.path.join(remote_home, rel)


def _default_target(
    cwd: str, home: str, remote_home: str, host: str, env: Mapping[str, str]
) -> str:
    """Where the tree lands when no --to-cwd names it.

    A bulk host (in `CCT_MOVE_BULK_HOSTS`) gets ``<bulk root>/<org>/<project>/<sub>`` for a cwd
    under ``~/Agent/``; ``cct`` itself keeps its own path (it is what lives in the bulk host's
    ~/Agent), and every other cwd (or host) keeps the same-location rule.
    """
    root = env.get("CCT_MOVE_BULK_ROOT")
    rel = os.path.relpath(cwd, f"{home}/Agent")
    parts = rel.split(os.sep)
    if host not in _bulk_hosts(env) or rel.startswith("..") or parts[0] in (".", "cct"):
        return _remote_path(cwd, home, remote_home)
    if root is None:
        raise usage(
            f"cct move: '{host}' is in CCT_MOVE_BULK_HOSTS, but CCT_MOVE_BULK_ROOT (the folder on "
            "its bulk disk) is not set; set it, or name the target with --to-cwd"
        )
    if not root:  # set but empty: off
        return _remote_path(cwd, home, remote_home)
    return os.path.join(root, *parts)


def _git_dirty(cwd: str) -> list[str]:
    return gitsafe.dirty(cwd) or []


def _self_name(cfg: Config, world: World) -> str:
    """The session this command runs in ('' when it is not inside one)."""
    from . import lifecycle

    return lifecycle.self_session_id(cfg, world)[0]


def _linked_worktree(cwd: str) -> str:
    """The outside gitdir a `.git` FILE in `cwd` points at; '' for a plain clone or no repo.

    A linked worktree (every `cct-wt-*` dev folder) and a submodule keep their git data in
    ANOTHER directory. rsync copies the cwd only, so git is broken on the target.
    """
    try:
        with open(os.path.join(cwd, ".git"), encoding="utf-8", errors="replace") as fh:
            head = fh.read(4096)
    except OSError:  # `.git` is a directory (a plain clone), or there is no repo at all
        return ""
    if not head.startswith("gitdir:"):
        return ""
    gitdir = os.path.realpath(os.path.join(cwd, head[len("gitdir:") :].strip()))
    return "" if gitdir.startswith(os.path.realpath(cwd) + os.sep) else gitdir


def _yolo(world: World, name: str, engine: str = "claude") -> bool:
    """Was this session launched with its engine's skip-permissions flag?"""
    flags = engines.ENGINES[engine].yolo_flags or ("--dangerously-skip-permissions",)
    start = world.tmux.display(name, "#{pane_start_command}") or ""
    return any(f in start for f in flags)


def _plan(
    cfg: Config,
    world: World,
    name: str,
    home: str,
    remote_home: str,
    *,
    force: bool,
    to_cwd: str = "",
    no_copy: bool = False,
    exclude: tuple[str, ...] = (),
    merge: bool = False,
    host: str = "",
    dormant: bool = False,
    set_fleet: str = "",
) -> dict[str, Any]:
    """Everything the move needs, or a CctError saying why this agent cannot move."""
    m = mapping.load(cfg, name)
    if not m:
        raise usage(f"cct move: no saved mapping '{name}'")
    from . import membership

    # asked HERE: the target has no earlier record of the agent to compare with
    old = str(m.get("fleet") or "")
    membership.check_agent(cfg, "cct move --set-fleet", name, old, set_fleet or old)
    engine = m.get("engine") or "claude"
    if engine not in MOVABLE_ENGINES:
        raise usage(
            f"cct move: '{name}' runs engine '{engine}' — only "
            f"{'/'.join(MOVABLE_ENGINES)} agents can move yet"
        )
    cwd, uuid = str(m.get("cwd") or ""), str(m.get("uuid") or "")
    gone_ok = dormant and bool(to_cwd)  # a stopped agent whose folder is gone here: nothing to copy
    if not cwd or not os.path.isabs(cwd) or not (os.path.isdir(cwd) or gone_ok):
        raise usage(f"cct move: '{name}' has no usable cwd ({cwd!r})")
    real = os.path.realpath(cwd)
    parts = os.path.relpath(real, os.path.realpath(home)).split(os.sep)
    if (
        real in (os.path.realpath(home), "/")
        or parts[0] in _FORBIDDEN_UNDER
        or parts[0].startswith(".claude-")
        or set(legacy.names("secret_dirs")) & set(parts)
    ):
        raise usage(
            f"cct move: refusing to copy '{cwd}' — a home or secrets tree, not an agent folder"
        )
    if engine == "codex":
        jf = transcripts.codex_rollout(cfg, uuid) if uuid else None
    else:
        jf = transcripts.find_transcript(cfg, uuid) if uuid else None
    if not jf:
        raise failed(f"cct move: no transcript for '{name}' (uuid {uuid!r}) — nothing to resume")
    live = world.has_live(name)
    if live and _self_name(cfg, world) == name:
        # The kill of one's own session is handed to a detached executor and reported as done;
        # 0.3 s later it takes this very command down with the pane: agent killed, nothing moved.
        raise CctError(
            f"cct move: '{name}' is the session this command runs in — the move would kill "
            f"itself halfway. Run it from another session (or a plain shell).",
            EXIT_BLOCKED,
        )
    state = monitor.classify(cfg, world, name) if live else "not running"
    attached = live and world.tmux.has_human_client(name)
    problems = []
    if live and state != "idle":
        problems.append(f"mid-turn or busy (state: {state})")
    if attached:
        problems.append("being used by an attached human")
    waitable = bool(problems)
    no_copy = no_copy or bool(to_cwd)
    tcwd = to_cwd or _default_target(cwd, home, remote_home, host, cfg.env)
    gitdir = "" if no_copy else _linked_worktree(cwd)  # nothing is copied: git is not at risk
    if gitdir:
        problems.append(
            f"in a linked git worktree (its .git points at {gitdir}, which is NOT copied: "
            f"git will be broken in {cwd} on the target)"
        )
    if problems and not force:
        how = "wait, or pass --force" if waitable else "pass --force to move it anyway"
        raise CctError(f"cct move: '{name}' is {' and '.join(problems)}; {how}", EXIT_BLOCKED)
    m = {**m, **({"fleet": set_fleet} if set_fleet else {})}  # joins that fleet on the target
    return {
        "name": name,
        "m": m,
        "cwd": cwd,
        "tcwd": tcwd,
        "size": None if no_copy else _cwd_bytes(cwd),
        "no_copy": no_copy,
        "exclude": exclude,
        "merge": merge,
        "overwrite": [],
        "kept": 0,
        "aside": "",
        "uuid": uuid,
        "live": live,
        "state": state,
        "problems": problems,
        "attached": bool(attached),
        "jf": jf,
        "jf_dsts": _transcript_dests(cfg, m, engine, tcwd, jf, home, remote_home),
        "sub": "" if engine == "codex" else os.path.join(os.path.dirname(jf), uuid),
        "yolo": live and _yolo(world, name, engine),
        "dirty": _git_dirty(cwd),
        "git": None if no_copy else _git_transfer(cwd),
        "pre": _local_preflight(cwd, host, home, cfg.env),
    }


def _transcript_dests(
    cfg: Config, m: dict[str, Any], engine: str, tcwd: str, jf: str, home: str, remote_home: str
) -> list[str]:
    """Every place the TARGET's `claude --resume` may look for this transcript.

    Found live (a move from user to host-b): the transcript sat under the project key of the
    directory the session was CREATED in (`-home-user-Agent`) while the mapping's cwd is deeper
    (`~/Agent/acme`), and the agent uses another account whose config home is not the default
    `~/.claude` the copy went to. So the copy goes (a) where it was on this side (re-rooted), and
    (b) into the config home the target spawn WILL use (by account) under BOTH the original key
    and the key claude derives from the target cwd. The first entry is always the original.
    """
    if engine == "codex":
        # flat by date, NO cwd encoding: the same relative place under the target's codex home
        return [_remote_path(jf, home, remote_home)]
    eng = engines.ENGINES[engine]
    account = str(m.get("account") or "")
    base = (
        eng.account_base(cfg)
        if account in lifecycle.DEFAULT_ACCOUNTS
        else eng.account_dir(cfg, account)
    )
    root = _remote_path(os.path.join(base, "projects"), home, remote_home)
    keys = [
        os.path.basename(os.path.dirname(jf)),
        transcripts.encode(tcwd),
    ]
    dsts = [_remote_path(jf, home, remote_home)]
    fname = os.path.basename(jf)
    dsts += [os.path.join(root, k, fname) for k in keys]
    return list(dict.fromkeys(dsts))


def _spawn_args(p: dict[str, Any], *, yolo: bool) -> list[str]:
    m = p["m"]
    args = [
        p["name"],
        "--id",
        p["uuid"],
        "--cwd",
        p["tcwd"],
        "--engine",
        m.get("engine") or "claude",
    ]
    for flag, key in (
        ("--fleet", "fleet"),
        ("-m", "model"),
        ("-a", "account"),
        ("--effort", "effort"),
    ):
        if m.get(key):
            args += [flag, str(m[key])]
    for tag in m.get("tags") or []:
        args += ["--tag", str(tag)]
    if m.get("mcp"):
        args.append("--mcp")
    if yolo or p["yolo"]:
        args.append("--yolo")
    return [*args, "--detach"]


def _git_stays_warnings(cwd: str) -> list[str]:
    """What a git move leaves on this host: stashes and branches ahead of or without upstream."""

    def git(*a: str) -> str:
        r = gitsafe.run(cwd, *a)
        return r.stdout.strip() if r.returncode == 0 else ""

    out: list[str] = []
    n = len(git("stash", "list").splitlines())
    if n:
        out.append(f"{n} git stash entr{'y' if n == 1 else 'ies'} stay on this host (not cloned)")
    stay = []
    fmt = "--format=%(refname:short) %(upstream) %(upstream:track)"
    for ln in git("for-each-ref", fmt, "refs/heads").splitlines():
        name, up, track = (*ln.split(" ", 2), "", "")[:3]
        if not up or "ahead" in track or "[gone]" in track:
            stay.append(name)
    if stay:
        out.append(
            f"branch(es) ahead of or without an upstream stay on this host: {', '.join(stay)}"
        )
    return out


def _skipped_dirs(cwd: str) -> list[str]:
    """Every dir the rsync copy skips, at any depth (`COPY_EXCLUDES` match by name)."""
    kept = {a[len("--exclude=/") : -2] for a in _tracked_kept(cwd) if a.endswith("/*")}
    out: list[str] = []
    for root, dirs, _ in os.walk(cwd):
        for d in [d for d in dirs if d in COPY_EXCLUDES]:
            dirs.remove(d)
            rel = os.path.relpath(os.path.join(root, d), cwd)
            out.append(rel + (" (untracked part)" if rel in kept else ""))
        dirs[:] = [d for d in dirs if d != ".git"]
    return sorted(out)


def _copy_warnings(p: dict[str, Any]) -> list[str]:
    """What the chosen copy leaves behind (git: stashes, unpushed branches; rsync: skipped dirs)."""
    if p["no_copy"]:
        return []
    if p["git"] and not p["merge"]:
        return _git_stays_warnings(p["cwd"]) + _worktree_warnings(p["cwd"])
    here = _skipped_dirs(p["cwd"])
    out = [f"not copied (rebuild there): {', '.join(here)}"] if here else []
    return out + _worktree_warnings(p["cwd"])


def _linked_worktrees(cwd: str) -> list[str]:
    """Linked worktree paths of the repo rooted at `cwd` (none if `cwd` is not a repo root)."""
    if not os.path.isdir(os.path.join(cwd, ".git")):
        return []
    r = gitsafe.run(cwd, "worktree", "list", "--porcelain")
    paths = [ln[9:] for ln in r.stdout.splitlines() if ln.startswith("worktree ")]
    return paths[1:]  # the first entry is the main worktree itself


def _worktree_warnings(cwd: str) -> list[str]:
    wts = _linked_worktrees(cwd)
    if not wts:
        return []
    return [f"linked git worktree(s) stay on this host with any uncommitted work: {', '.join(wts)}"]


def _print_plan(p: dict[str, Any], host: str, yolo: bool, out: TextIO) -> None:
    m = p["m"]
    print(f"cct move: {p['name']} -> {host}", file=out)
    print(f"  now:       {'live (' + p['state'] + ')' if p['live'] else 'not running'}", file=out)
    print(
        f"  keeps:     fleet={m.get('fleet') or '-'} model={m.get('model') or '-'} "
        f"account={m.get('account') or '-'} yolo={'yes' if yolo or p['yolo'] else 'no'} "
        f"mcp={'yes' if m.get('mcp') else 'no'}",
        file=out,
    )
    size = p["size"]
    if p["no_copy"]:
        print(
            f"  adopts:    {host}:{p['tcwd']}/ as the cwd (nothing of {p['cwd']}/ is copied)",
            file=out,
        )
    elif p["git"] and not p["merge"]:
        g = p["git"]
        print(
            f"  git:       clone {_redact_url(g['url'])} @ {g['branch']} {g['head'][:12]} "
            f"on {host}:{p['tcwd']}"
            f" (clean + pushed; then ignored files rsynced on top, .env* mode 600; rsync if the "
            f"clone fails)  size: {'unknown' if size is None else _human(size)}",
            file=out,
        )
    else:
        skips = ", ".join((*_never_copied(), *COPY_EXCLUDES, *p["exclude"]))
        mode = "update: never overwrites a newer file there; " if p["merge"] else ""
        print(
            f"  rsync:     {p['cwd']}/ -> {host}:{p['tcwd']}/  (no delete; {mode}skips {skips})"
            f"  size: {'unknown' if size is None else _human(size)}",
            file=out,
        )
    out.writelines(f"  WARNING:   {ln}\n" for ln in _copy_warnings(p))
    if p["merge"]:
        over = p["overwrite"]
        print(
            f"  merge:     {len(over)} file(s) there WOULD be overwritten by the older-or-equal "
            f"copy here; {p['kept']} newer file(s) there are kept",
            file=out,
        )
        for name in over[:MERGE_LIST]:
            print(f"             overwrite {name}", file=out)
        if len(over) > MERGE_LIST:
            print(f"             ... and {len(over) - MERGE_LIST} more", file=out)
    if size is not None and size > BIG_CWD_BYTES:
        print(
            f"  WARNING:   {p['cwd']} is {_human(size)} (over {_human(BIG_CWD_BYTES)}, --big): "
            f"the copy will take a long while",
            file=out,
        )
    if p.get("free") is not None:
        print(f"  space:     {host} has {_human(p['free'])} free for {p['tcwd']}", file=out)
    if p["aside"]:
        print(
            f"  aside:     {host}:{p['tcwd']} ({p['conflict']}) is MOVED to {host}:{p['aside']} "
            f"first (--force; never deleted)",
            file=out,
        )
    for dst in p["jf_dsts"]:
        print(f"  transcript: {p['jf']} -> {host}:{dst}  (sha256 both ends)", file=out)
    print("  release:   archive the source here (--why moved): gives up the name here", file=out)
    print(f"  then:      cct {' '.join(_spawn_args(p, yolo=yolo))}  [on {host}]", file=out)
    print("  finally:   verify live + answering (a failure puts the source back)", file=out)
    _print_warnings(p, out)


def _refuse_if_in_use(p: dict[str, Any], force_preflight: bool) -> None:
    if p["pre"] and not force_preflight:
        raise CctError(
            f"cct move: '{p['name']}' is still in use on this host ({len(p['pre'])} thing(s) "
            f"listed above); stop/repoint them, or pass --force-preflight",
            EXIT_BLOCKED,
        )


def _print_warnings(p: dict[str, Any], out: TextIO) -> None:
    for ln in p["problems"]:
        print(f"  WARNING:   {ln} (--force given)", file=out)
    for ln in p["pre"]:
        print(f"  PREFLIGHT: {ln}", file=out)
    if p["dirty"]:
        print(
            f"  WARNING:   {p['cwd']} is a git repo with {len(p['dirty'])} dirty file(s) — "
            f"the two copies will DRIFT; commit or stash first",
            file=out,
        )


def _human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


_HW_MARKERS = (".needs-human", "chrome-profile", "chromium-profile", ".chrome-profile")


def _cwd_spellings(cwd: str, home: str) -> list[str]:
    """Every way a unit/cron may write `cwd`: absolute, realpath, and the $HOME/%h/~ forms."""
    paths = list(dict.fromkeys([cwd, os.path.realpath(cwd)]))
    homes = list(dict.fromkeys([home, os.path.realpath(home)]))
    out = list(paths)
    for path in paths:
        for h in homes:
            rel = os.path.relpath(path, h)
            if rel.startswith(".."):
                continue
            out += [f"{pre}/{rel}" for pre in ("%h", "$HOME", "${HOME}", "~")]
    return list(dict.fromkeys(out))


def _mentions(text: str, cwd: str, home: str) -> bool:
    """`cwd` (any spelling) appears in `text` at a path boundary: /proj does not hit /proj2."""
    return any(
        re.search(r"(?<![\w./~$%])" + re.escape(sp) + r"(?![\w.-])", text)
        for sp in _cwd_spellings(cwd, home)
    )


def _cron_hits(cwd: str, crontab: str, home: str) -> list[str]:
    return [
        f"cron entry mentions {cwd}: {ln.strip()[:80]}"
        for ln in crontab.splitlines()
        if not ln.lstrip().startswith("#") and _mentions(ln, cwd, home)
    ]


def _unit_hits(cwd: str, unit_dir: str, home: str) -> list[str]:
    paths = sorted(glob.glob(os.path.join(unit_dir, "*.service")))[:500]
    for pat in ("*.timer", "*.path", "*.socket", "*.service.d/*.conf"):
        paths += sorted(glob.glob(os.path.join(unit_dir, pat)))
    return [
        f"systemd --user unit {os.path.relpath(x, unit_dir)} mentions {cwd}"
        for x in paths
        if _mentions(_read_text(x), cwd, home)
    ]


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _port_hits(cwd: str, ss_out: str, readlink: Callable[[str], str]) -> list[str]:
    hits: list[str] = []
    for ln in ss_out.splitlines():
        m = re.search(r"pid=(\d+)", ln)
        if not m:
            continue
        try:
            where = readlink(f"/proc/{m.group(1)}/cwd")
        except OSError:
            continue
        real = os.path.realpath(cwd)  # /proc/<pid>/cwd is always resolved
        if any(where == c or where.startswith(c + "/") for c in (cwd, real)):
            hits.append(f"listening port in {where}: {' '.join(ln.split()[:5])[:80]}")
    return hits


def _hw_hits(cwd: str) -> list[str]:
    return [
        f"needs the human's hardware/session: {m} in {cwd}"
        for m in (*_HW_MARKERS, *legacy.names("marker_files"))
        if os.path.exists(os.path.join(cwd, m))
    ]


def _probe(cmd: list[str]) -> str | None:
    """Run a read-only host probe: its stdout, "" on a non-zero exit, None if missing or hung."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else ""


def _local_preflight(cwd: str, host: str, home: str, env: Mapping[str, str]) -> list[str]:
    """Why this agent should not move yet: something here still uses its cwd (bulk hosts only)."""
    if host not in _bulk_hosts(env):
        return []
    cron, ss, warn = _probe(["crontab", "-l"]), _probe(["ss", "-ltnpH"]), []
    for tool, out in (("crons (crontab)", cron), ("listening ports (ss)", ss)):
        if out is None:
            warn.append(f"could not check {tool} on this host: tool missing or not answering")
    units = f"{home}/.config/systemd/user"
    return [
        *warn,
        *_cron_hits(cwd, cron or "", home),
        *_unit_hits(cwd, units, home),
        *_port_hits(cwd, ss or "", os.readlink),
        *_hw_hits(cwd),
    ]


def _free_bytes(cfg: Config, host: str, path: str) -> int | None:
    """Free bytes on the target filesystem that will hold `path` (nearest existing parent)."""
    q = shlex.quote(path)
    r = _sh(
        cfg,
        host,
        f'd={q}; while [ ! -e "$d" ]; do d=$(dirname "$d"); done; '
        f'df -B1 --output=avail "$d" | tail -1',
    )
    try:
        return int(r.stdout.split()[-1]) if r.returncode == 0 else None
    except (ValueError, IndexError):
        return None


def _check_space(cfg: Config, host: str, p: dict[str, Any], *, big: bool) -> None:
    """Refuse a copy the target cannot hold, or an unusually big one without --big."""
    size = p["size"]
    if p["no_copy"] or size is None:
        return
    if size > BIG_CWD_BYTES and not big:
        raise CctError(
            f"cct move: {p['cwd']} is {_human(size)} (over {_human(BIG_CWD_BYTES)}): is this "
            f"really ONE agent's folder? Pass --big to copy it anyway (or --exclude the bulk)",
            EXIT_BLOCKED,
        )
    free = _free_bytes(cfg, host, p["tcwd"])
    p["free"] = free
    if free is not None and size + size // 10 > free:
        raise CctError(
            f"cct move: {host}:{p['tcwd']} needs {_human(size)} (+10% headroom) but only "
            f"{_human(free)} is free there; free space or --exclude the bulk",
            EXIT_BLOCKED,
        )


def _chmod_env_files(cfg: Config, host: str, p: dict[str, Any]) -> None:
    """`.env*` files are secrets-at-rest on the target: mode 600 (the tree rsync carries them)."""
    _sh(
        cfg,
        host,
        f"find {shlex.quote(p['tcwd'])} -name '.env*' -type f ! -path '*/node_modules/*' "
        f"-exec chmod 600 {{}} +",
    )


def _copy_cwd(cfg: Config, host: str, p: dict[str, Any], out: TextIO) -> None:
    """Copy the cwd (no delete, no secrets); a live agent gets a pass before AND after its kill."""
    dirs = " ".join(shlex.quote(d) for d in (p["tcwd"], *map(os.path.dirname, p["jf_dsts"])))
    mk = _sh(cfg, host, f"mkdir -p {dirs}")
    if mk.returncode != 0:
        raise failed(f"cct move: mkdir on {host} failed: {mk.stderr.strip()}")
    if p["no_copy"]:
        return  # adopting what is already there: only the transcript dirs above were needed
    if p["git"] and not p["merge"]:
        now = _git_transfer(p["cwd"])  # a live agent edits between the plan and the kill
        if now is None or now["head"] != p["git"]["head"]:
            print("cct move: the tree changed since the plan; copying it with rsync", file=out)
            p["git"] = None
    if p["git"] and not p["merge"]:
        if _git_clone(cfg, host, p):
            # the clone has the tracked files; ONE update-mode rsync of the tree adds what git
            # does not carry (ignored + untracked files, e.g. data/, .env*) and, for a live
            # agent, anything edited since the plan. `-u` never replaces a newer file there.
            r = _rsync(
                cfg, host, p["cwd"], p["tcwd"], is_dir=True,
                exclude=(".git", *COPY_EXCLUDES, *p["exclude"]), update=True,
                include=_tracked_kept(p["cwd"]),
            )  # fmt: skip
            if r.returncode != 0:
                raise failed(
                    f"cct move: rsync of the cwd failed (rc {r.returncode}): {r.stderr.strip()}"
                )
            _chmod_env_files(cfg, host, p)
            return
        print(f"cct move: git clone on {host} failed; copying the tree with rsync", file=out)
        p["git"] = None
    kw: dict[str, Any] = {"progress": True} if out.isatty() else {}
    r = _rsync(
        cfg, host, p["cwd"], p["tcwd"], is_dir=True,
        exclude=(*COPY_EXCLUDES, *p["exclude"]), update=p["merge"],
        include=_tracked_kept(p["cwd"]), **kw,
    )  # fmt: skip
    if r.returncode != 0:
        raise failed(f"cct move: rsync of the cwd failed (rc {r.returncode}): {r.stderr.strip()}")
    if _linked_worktrees(p["cwd"]):  # best effort: drop any stale worktree admin already there
        _sh(cfg, host, f"{gitsafe.UNSET}{_GIT} -C {shlex.quote(p['tcwd'])} worktree prune")
    _chmod_env_files(cfg, host, p)  # rsync -a keeps the source mode: .env* is 600 on every path


def _copy_transcript(cfg: Config, host: str, p: dict[str, Any]) -> None:
    """Copy a STOPPED agent's transcript (+ sidecar dir) to every resume location; sha256 each."""
    want = _sha256(p["jf"])
    for dst in p["jf_dsts"]:
        r = _rsync(cfg, host, p["jf"], dst, is_dir=False)
        if r.returncode != 0:
            raise failed(
                f"cct move: transcript copy failed (rc {r.returncode}): {r.stderr.strip()}"
            )
        if p["sub"] and os.path.isdir(p["sub"]):
            side = os.path.join(os.path.dirname(dst), p["uuid"])
            # subagents/agent-*.jsonl may be absolute symlinks into another session's dir (claude
            # shares a subagent transcript that way): send the real file, not a link that dangles
            r = _rsync(cfg, host, p["sub"], side, is_dir=True, copy_links=True)
            if r.returncode != 0:
                raise failed(f"cct move: transcript sidecar copy failed (rc {r.returncode})")
        got = _sh(cfg, host, f"sha256sum {shlex.quote(dst)}").stdout.split()
        theirs = (got or ["?"])[0][:12]
        if not got or got[0] != want:
            raise failed(
                f"cct move: transcript sha256 MISMATCH at {dst} (local {want[:12]}, target "
                f"{theirs}) — refusing to spawn on a damaged copy"
            )


def _aside_sh(d: str, a: str) -> str:
    """Shell that renames `d` to `a` and keeps git's worktree links intact (both shell-ready words).

    A plain `mv` of a repo orphans every linked worktree's `.git` file (it names `<d>/.git/
    worktrees/<n>`), and of a linked worktree breaks the main repo's back-link. So: a linked
    worktree (`.git` is a file) goes through `git worktree move`; a main repo is `mv`ed and
    then `git worktree repair` points its worktrees at the new place. Repair is best effort.
    """
    return (
        f"[ ! -e {a} ] && {{ {gitsafe.UNSET}[ -f {d}/.git ] "
        f"&& {_GIT} -C {d} worktree move {d} {a} 2>/dev/null; }} "
        f"|| {{ [ ! -e {a} ] && mv {d} {a} && {{ {_GIT} -C {a} worktree repair {a} "
        f">/dev/null 2>&1 || true; }}; }}"
    )


def _aside_script(tcwd: str, aside: str) -> str:
    """`_aside_sh` for two literal paths."""
    return _aside_sh(shlex.quote(tcwd), shlex.quote(aside))


def _move_aside(cfg: Config, host: str, p: dict[str, Any]) -> None:
    """Rename the conflicting target checkout out of the way; never overwrite, never delete."""
    r = _sh(cfg, host, _aside_script(p["tcwd"], p["aside"]))
    if r.returncode != 0:
        raise failed(f"cct move: could not move {host}:{p['tcwd']} aside to {p['aside']}")


def _undo_aside(cfg: Config, host: str, p: dict[str, Any], out: TextIO) -> None:
    """The move failed before the target spawned: put the moved-aside folder back (no deletes).

    What was copied into its place is renamed to <tcwd>.cct-move-failed-<UTC time>. If the folder
    cannot be put back, say where it is.
    """
    failed_to = f"{p['tcwd']}.cct-move-failed-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    f, a, d = shlex.quote(failed_to), shlex.quote(p["aside"]), shlex.quote(p["tcwd"])
    r = _sh(cfg, host, f"[ ! -e {f} ] && mv {d} {f} && mv {a} {d}")
    if r.returncode == 0:
        print(
            f"cct move: the move failed: {host}:{p['tcwd']} is PUT BACK as it was; the copy "
            f"made there is kept at {host}:{failed_to} (nothing was deleted)",
            file=out,
        )
    else:
        print(
            f"cct move: the move failed and putting {host}:{p['tcwd']} back FAILED: the original "
            f"folder is at {host}:{p['aside']}; {host}:{p['tcwd']} holds the copy made by this "
            f"move. Swap them by hand (rename, never delete)",
            file=out,
        )


def _target_env(cfg: Config, p: dict[str, Any]) -> dict[str, str] | None:
    """Env prefix for the target spawn: the dummy engine's binary path, when this side has one."""
    cmd = cfg.env.get("CCT_ENGINE_CMD_DUMMY", "")
    return {"CCT_ENGINE_CMD_DUMMY": cmd} if p["m"].get("engine") == "dummy" and cmd else None


class _TargetUnknownError(CctError):
    """The spawn hop failed and the target's state could not be read: a copy MAY be live there."""


def _target_has(cfg: Config, host: str, name: str) -> bool | None:
    """Does `host` list `name` right now? None = could not tell (host not answering)."""
    try:
        r = remote.run(cfg, host, ["ls", "--names"], deadline=30.0)
    except CctError:
        return None
    if r.returncode != 0:
        return None
    return name in (r.stdout or "").split()


def _spawn_hop(
    cfg: Config, world: World, host: str, p: dict[str, Any], args: list[str]
) -> subprocess.CompletedProcess[str] | None:
    """The spawn hop; None when it was cut off but the target HAS the agent (verify decides).

    A hop that raises (deadline, ssh) proves nothing: a loaded target can spawn after the hop gave
    up. Look at the target first; live there = go on, absent = unarchive the source for real,
    unreadable = unarchive and say a copy MAY be live (never resume the source on a guess).
    """
    name = p["name"]
    try:
        return remote.run(cfg, host, args, env=_target_env(cfg, p), deadline=SPAWN_DEADLINE)
    except CctError as e:
        has = _target_has(cfg, host, name)
        if has:
            return None
        _unarchive(cfg, world, name)
        if has is None:
            raise _TargetUnknownError(
                f"cct move: the spawn on {host} did not answer ({e}) and {host} cannot be read, so "
                f"a copy MAY BE LIVE there; the source mapping is back (not archived) but NOT "
                f"resumed. Check `cct peek {host}:{name} --full`; "
                f"stop it there (`cct kill {host}:{name}`)"
                f" before resuming here (`cct {name}`)",
                EXIT_FAILED,
            ) from e
        raise failed(
            f"cct move: the spawn hop to {host} failed ({e}); '{name}' is NOT on {host}"
        ) from e


def _spawn_on_target(
    cfg: Config,
    world: World,
    host: str,
    p: dict[str, Any],
    args: list[str],
    sleep: Callable[[float], None],
) -> None:
    """Spawn on the target, retrying a name-claim conflict (the replica lags the primary).

    The source was archived by the caller (the claim is released); on any final failure it is
    unarchived again, which hands the claim back.
    """
    name = p["name"]
    for attempt in range(CLAIM_RETRIES + 1):
        r = _spawn_hop(cfg, world, host, p, args)
        if r is None or r.returncode == 0:
            return
        text = (r.stderr or "") + (r.stdout or "")
        if "claimed" not in text:
            _unarchive(cfg, world, name)
            raise failed(
                f"cct move: spawn on {host} failed (rc {r.returncode}): {text.strip()[-300:]}"
            )
        if attempt < CLAIM_RETRIES:
            sleep(15.0)  # the target's replica lags the primary for minutes
    _unarchive(cfg, world, name)
    raise failed(
        f"cct move: '{name}' is still claimed after {CLAIM_RETRIES} retries; source restored"
    )


def _archive(
    cfg: Config, world: World, name: str, host: str, sleep: Callable[[float], None]
) -> int:
    """Archive with the by-hand pitfall handled: a fresh kill leaves a stale 'pty-held' record."""
    for _ in range(5):
        try:
            return archive.run(cfg, world, [name], why="moved", moved_to=host, out=io.StringIO())
        except CctError as e:  # noqa: PERF203 — a handful of attempts, not a hot loop
            if e.exit_code != EXIT_BLOCKED:
                raise
            sleep(2.0)
    return archive.run(cfg, world, [name], why="moved", moved_to=host, out=io.StringIO())


def _unarchive(cfg: Config, world: World, name: str) -> None:
    archive.run(cfg, world, [name], restore=True, why="move failed", out=io.StringIO())


def _refuse_live_dormant(world: World, names: list[str]) -> None:
    """--dormant is for agents that are NOT running: a running one needs the normal, probed move."""
    live = [n for n in names if world.has_live(n)]
    if live:
        raise usage(
            f"cct move: --dormant is for stopped agents; running: {', '.join(live)} "
            f"(move those without --dormant, they are verified by a live probe)"
        )


def _verify_target(
    cfg: Config,
    world: World,
    host: str,
    p: dict[str, Any],
    sleep: Callable[[float], None],
    *,
    dormant: bool,
) -> None:
    if dormant:
        _verify_dormant(cfg, host, p, sleep)
    else:
        _verify(cfg, host, p["name"], sleep, world)


def _verify_dormant(
    cfg: Config, host: str, p: dict[str, Any], sleep: Callable[[float], None]
) -> None:
    """--dormant: NO model call, NO message.

    The target spawn only created the mapping; stop it again at once and prove the move by FILES
    (mapping + cwd on the target; the transcript was sha256-checked by _copy_transcript). A
    process start (`claude --resume`) calls no model until someone sends it a prompt.
    """
    name = p["name"]
    for _ in range(VERIFY_POLLS):
        if remote.run(cfg, host, ["peek", "--", name, "1", "--full"]).returncode == 0:
            break
        sleep(2.0)
    else:
        raise failed(f"cct move: '{name}' never came up on {host}")
    r = remote.run(cfg, host, ["kill", "--", name])
    if r.returncode != 0:
        raise failed(f"cct move: could not stop '{name}' on {host} after the dormant move")
    names = remote.run(cfg, host, ["ls", "--names"])
    cwd_ok = _sh(cfg, host, f"test -d {shlex.quote(p['tcwd'])}").returncode == 0
    if names.returncode != 0 or name not in names.stdout.split() or not cwd_ok:
        raise failed(f"cct move: '{name}' is not (fully) on {host}: mapping or cwd missing")
    # (the transcript was sha256-checked at every resume location by _copy_transcript)


def _reply_waits() -> Iterator[float]:
    """The sleeps before each look at the pane: 0, then doubling steps capped at REPLY_POLL_S.

    The steps add up to REPLY_BUDGET_S exactly (the last one is cut short), so the total budget is
    the old one; only a reply that comes early is found early.
    """
    yield 0.0
    spent, step = 0.0, REPLY_FIRST_S
    while spent < REPLY_BUDGET_S:
        step = min(step, REPLY_POLL_S, REPLY_BUDGET_S - spent)
        yield step
        spent += step
        step *= 2


def _verify(
    cfg: Config,
    host: str,
    name: str,
    sleep: Callable[[float], None],
    world: World | None = None,
) -> None:
    """Live on the target AND answering: peek until it is up, then a confirmed send.

    A resumed agent with a long context spends minutes on its first turn, so a send that reached
    the pane but whose turn was not confirmed within the send's own window (rc 5 / queued) is not
    a failure: the reply is then waited for in the pane, for REPLY_BUDGET_S seconds (looked at
    once first, then in short growing steps).
    Any other refusal is final at once. The message carries a nonce; the reply is the nonce
    showing up a SECOND time in the pane (the question holds it once).
    """
    for _ in range(VERIFY_POLLS):
        if remote.run(cfg, host, ["peek", "--", name, "1", "--full"]).returncode == 0:
            break
        sleep(2.0)
    else:
        raise failed(f"cct move: '{name}' never came up on {host}")
    nonce = secrets.token_hex(4)
    msg = f"cct move: you were moved to {host}. Reply with exactly this one word: moved-{nonce}"
    r = remote.run(
        cfg, host, ["send", "--from", _origin(cfg, world), "--", name, msg], deadline=120
    )
    if r.returncode == 0:
        return
    if r.returncode in (EXIT_UNCONFIRMED, EXIT_QUEUED):
        for wait in _reply_waits():
            if wait:
                sleep(wait)
            seen = remote.run(cfg, host, ["peek", "--", name, "60", "--full"])
            if seen.returncode == 0 and "".join(seen.stdout.split()).count(f"moved-{nonce}") >= 2:
                return
        _raise_if_cwd_prompt(cfg, host, name)
        raise failed(
            f"cct move: '{name}' is up on {host} but no reply to the move probe showed within "
            f"{REPLY_BUDGET_S:.0f}s (send rc {r.returncode})"
        )
    _raise_if_cwd_prompt(cfg, host, name)
    raise failed(f"cct move: '{name}' is up on {host} but did not answer (send rc {r.returncode})")


def _raise_if_cwd_prompt(cfg: Config, host: str, name: str) -> None:
    """A codex resume waiting at its working-directory choice is named, not called "dead"."""
    seen = remote.run(cfg, host, ["peek", "--", name, "40", "--full"])
    if seen.returncode == 0 and CWD_PROMPT in seen.stdout:
        raise failed(
            f"cct move: '{name}' is up on {host} but codex waits at its working-directory "
            f"choice ({CWD_PROMPT!r}): attach (`cct {host}:{name}`) and pick it"
        )


def _origin(cfg: Config, world: World | None) -> str:
    """Who the probe is FROM on the target: the caller's own session, else `cct-move`.

    The far `send` would otherwise stamp it `unknown-agent@<this host>`.
    """
    from . import messaging

    who = ""
    if world is not None:
        with contextlib.suppress(CctError):
            who = messaging.resolved_sender(cfg, world, "")
    if not who or who.startswith(messaging.UNKNOWN_AGENT):
        who = "cct-move"
    return who if "@" in who else f"{who}@{cfg.host_label}"


def _settle_target(
    cfg: Config, host: str, p: dict[str, Any], probe: dict[str, Any], *, force: bool
) -> None:
    """Decide what the target folder allows: adopt, merge, move aside, or refuse (CctError)."""
    merge = p["merge"]
    if p["no_copy"]:
        if not _target_dir(probe):
            raise CctError(
                f"cct move: {host}:{p['tcwd']} does not exist; --no-copy/--to-cwd adopt an "
                f"existing folder. Drop the flag to copy the tree, or name another --to-cwd",
                EXIT_BLOCKED,
            )
        p["conflict"] = ""  # nothing is written there
    elif merge and p["conflict"]:
        if probe["git"] and probe["dirty"]:
            raise CctError(
                f"cct move: {host}:{p['tcwd']} is a git checkout with {probe['dirty']} "
                f"uncommitted change(s); --merge will not write into it. Commit it there first",
                EXIT_BLOCKED,
            )
        p["conflict"] = ""  # --update keeps whatever is newer there; nothing is moved aside
    if merge and probe["exists"] and not p["no_copy"]:
        _merge_preview(cfg, host, p)
    if p["conflict"]:
        if not force:
            raise CctError(
                f"cct move: {host}:{p['tcwd']} already exists and {p['conflict']}; "
                f"rsync over it would mix the two. Clean it up there, or pass --force to MOVE it "
                f"aside (to <cwd>.cct-moved-<UTC time>, never deleted)",
                EXIT_BLOCKED,
            )
        p["aside"] = f"{p['tcwd']}.cct-moved-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"


IDLE_WAIT_DEFAULT = 1800.0  # --wait-idle without a value: wait at most 30 minutes
IDLE_POLL_S = 5.0


def _wait_idle(
    cfg: Config,
    world: World,
    name: str,
    cap: float | None,
    sleep: Callable[[float], None],
    out: TextIO,
    verb: str = "move",
) -> None:
    """Block until `name` is idle (or not running), polling; NEVER interrupts a turn.

    `cap` None = no --wait-idle (or a dry run): return at once.

    Counted in polls, not wall time, so a test with a fake `sleep` is deterministic. Past the cap
    the move is refused (EXIT_BLOCKED) with nothing stopped or copied.
    """
    if cap is None:
        return
    waited = 0.0
    said = False
    while world.has_live(name):
        state = monitor.classify(cfg, world, name)
        if state == "idle":
            return
        if waited >= cap:
            raise CctError(
                f"cct {verb}: '{name}' is still {state} after waiting {cap:g}s (--wait-idle); "
                f"nothing was stopped or {'moved' if verb == 'move' else 'changed'}",
                EXIT_BLOCKED,
            )
        if not said:
            print(
                f"cct {verb}: waiting for '{name}' to go idle (now {state}, up to {cap:g}s)",
                file=out,
            )
            said = True
        sleep(IDLE_POLL_S)
        waited += IDLE_POLL_S


def _mark_source(p: dict[str, Any], host: str, out: TextIO) -> None:
    """--mark: leave MOVED-TO-<HOST>.md in the SOURCE cwd (appended; nothing is ever deleted)."""
    path = os.path.join(p["cwd"], f"MOVED-TO-{host.upper()}.md")
    stamp = time.strftime("%Y-%m-%d", time.gmtime())
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(
                f"# {p['name']} moved to {host}\n\n- date: {stamp}\n- target: {host}\n"
                f"- cwd there: {p['tcwd']}\n\n"
            )
        print(f"cct move: left {path}", file=out)
    except OSError as e:
        print(f"cct move: could not write {path} ({e}); the move itself is done", file=out)


def _ask_target(cfg: Config, host: str, args: list[str]) -> str:
    """One best-effort command on the target: 'ok' | 'rc N' | 'failed (...)'. Never raises."""
    try:
        r = remote.run(cfg, host, args, deadline=60)
    except CctError as e:
        return f"failed ({str(e).splitlines()[0][:60]})"
    if r.returncode != 0 and "IS the primary" in (r.stderr or ""):
        return "ok (this is the primary: nothing to pull)"  # db pull refuses on the primary
    return "ok" if r.returncode == 0 else f"rc {r.returncode}"


def _refresh_after(cfg: Config, host: str, out: TextIO) -> None:
    """After a successful move: both ends see the new truth NOW (replica pulled, TAB rewritten).

    Best effort and loud: a failed refresh is a note, never a failed move (the DB is already
    right). This end: pull the replica, rewrite `remote-names`. The target: the same via its own
    cct. The dash re-reads sessions on its next poll (no hook here).
    """
    from . import remotels

    print(f"cct move: this host: {remotels.refresh_names_cache(cfg)}", file=out)
    notes = [
        _ask_target(cfg, host, a)
        for a in (["db", "pull"], ["ls", "--names", "--remote", "--write-cache"])
    ]
    print(f"cct move: {host}: db pull {notes[0]}, names cache {notes[1]}", file=out)


def _dry_missing_cwd(
    apply: bool, p: dict[str, Any], probe: dict[str, Any], host: str, yolo: bool, out: TextIO
) -> bool:
    """A dry run reports a missing --to-cwd/--cwd-map folder as a WARNING.

    So a fleet plan lists every member; --apply still refuses it in _settle_target.
    True = the plan was printed.
    """
    if apply or not (p["no_copy"] and not _target_dir(probe)):
        return False
    _print_plan(p, host, yolo, out)
    print(f"  WARNING:   {host}:{p['tcwd']} does not exist there; --apply would refuse", file=out)
    print("  (dry-run — use --apply to act)", file=out)
    return True


def _detach_attached(world: World, p: dict[str, Any], force: bool, out: TextIO) -> None:
    """--force on an attached agent: detach the human's client(s) first; the turn is untouched."""
    if p["attached"] and force:
        n = world.tmux.detach_humans(p["name"])
        print(f"cct move: detached {n} attached client(s) from '{p['name']}' (--force)", file=out)


def _after_move(cfg: Config, p: dict[str, Any], host: str, mark: bool, out: TextIO) -> None:
    lab = host in _bulk_hosts(cfg.env)
    if mark or (
        lab and not p["no_copy"]
    ):  # --no-copy: the cwd did not move, nothing to point away from
        _mark_source(p, host, out)
    _refresh_after(cfg, host, out)
    if lab:
        print(
            f"cct move: still yours to do: `register-app.sh --host {host}` if {p['name']}'s "
            f"project has a registry card; point private vhosts and any crons at {p['tcwd']}; "
            f"the source copy {p['cwd']} stays (nothing was deleted)",
            file=out,
        )


def _into_private(cfg: Config, p: dict[str, Any]) -> bool:
    """Will the agent be in a private fleet on the target (which judges who joins it)?"""
    from . import privacy

    return privacy.is_private_fleet(cfg, str(p["m"].get("fleet") or ""))


def _stop_copy_spawn(
    cfg: Config,
    world: World,
    p: dict[str, Any],
    host: str,
    *,
    force: bool,
    yolo: bool,
    sleep: Callable[[float], None],
    out: TextIO,
) -> None:
    """Copy, stop the source, hand over the name, spawn on the target (the caller verifies)."""
    name = p["name"]
    if p["live"]:
        _copy_cwd(
            cfg, host, p, out
        )  # while it still runs: a bad target refuses here, agent untouched
        _preflight_target(  # BEFORE the kill: a refusal costs nothing
            cfg, host, p, yolo=yolo, copied=True
        )
        _detach_attached(world, p, force, out)
        try:
            r = remote_kill(cfg, world, name)
        except CctError:
            if not world.has_live(name):
                print(
                    f"cct move: '{name}' was STOPPED here and nothing was moved; once its engine "
                    f"is gone, resume it: cct {name}",
                    file=out,
                )
            raise
        if r:
            raise failed(f"cct move: could not kill '{name}' (rc {r})")
    elif _into_private(cfg, p):  # the one refusal a stopped agent's move can expect: ask first
        _preflight_target(cfg, host, p, yolo=yolo)
    try:
        _copy_cwd(
            cfg, host, p, out
        )  # the delta since the first pass (the only pass when not running)
        _copy_transcript(cfg, host, p)
    except CctError:
        if p["live"]:
            print(f"cct move: '{name}' was STOPPED for the move and the copy then failed", file=out)
            _restore_source(cfg, name, host, out, why=f"the copy to {host} failed")
        raise
    # Hand over the name claim: the source is stopped, so it must not hold the name (and, in the
    # central DB, the claim) while the target spawns. Bench M25b: B -> A was refused 5 times,
    # 15 s apart, "still claimed". Restored below if the target fails.
    try:
        _archive(cfg, world, name, host, sleep)
    except CctError:
        if p["live"]:
            _restore_source(cfg, name, host, out, why=f"releasing '{name}' here failed")
        raise
    args = _spawn_args(p, yolo=yolo)
    try:
        _spawn_on_target(cfg, world, host, p, args, sleep)
    except CctError as e:
        if p["live"] and not isinstance(e, _TargetUnknownError):  # a copy MAY be live: no resume
            _restore_source(cfg, name, host, out, why=f"{host} refused '{name}'")
        raise


def _shared_copy(p: dict[str, Any], copied: dict[str, str]) -> bool:
    """True when an earlier member of this run already copied this member's folder (or a parent).

    Its target then holds that copy (the same re-rooting maps a nested folder under it): it is
    topped up in update mode and never moved aside.
    """
    real = os.path.realpath(p["cwd"])
    return not p["no_copy"] and any(real == src or real.startswith(src + os.sep) for src in copied)


def _move_one(
    cfg: Config,
    world: World,
    name: str,
    host: str,
    home: str,
    remote_home: str,
    *,
    apply: bool,
    force: bool,
    yolo: bool,
    sleep: Callable[[float], None],
    out: TextIO,
    to_cwd: str = "",
    no_copy: bool = False,
    exclude: tuple[str, ...] = (),
    merge: bool = False,
    wait_idle: float | None = None,
    mark: bool = False,
    dormant: bool = False,
    set_fleet: str = "",
    big: bool = False,
    force_preflight: bool = False,
    copied: dict[str, str] | None = None,
) -> None:
    copied = {} if copied is None else copied
    _wait_idle(
        cfg, world, name, wait_idle if apply else None, sleep, out
    )  # never interrupts a turn
    p = _plan(
        cfg, world, name, home, remote_home,
        force=force, to_cwd=to_cwd, no_copy=no_copy, exclude=exclude, merge=merge, host=host,
        dormant=dormant, set_fleet=set_fleet,
    )  # fmt: skip
    probe = _probe_target_cwd(cfg, host, p["tcwd"])
    p["conflict"] = _target_conflict(probe, _git_head(p["cwd"]))
    shared = _shared_copy(p, copied)
    if shared:
        p["conflict"] = ""  # the folder holds this run's own copy: not a stranger's
    if _dry_missing_cwd(apply, p, probe, host, yolo, out):
        return
    _settle_target(cfg, host, p, probe, force=force)
    if shared:
        p["merge"] = True  # an update-mode delta onto this run's copy: never aside, never clone
    _check_space(cfg, host, p, big=big)
    _check_codex_login(cfg, host, p, home, remote_home)
    _print_plan(p, host, yolo, out)
    if not apply:
        print("  (dry-run — use --apply to act)", file=out)
        return
    _refuse_if_in_use(p, force_preflight)
    if p["aside"] and p["live"]:
        _preflight_target(cfg, host, p, yolo=yolo)  # BEFORE anything is moved aside or copied
    asided = False
    try:
        if p["aside"]:
            _move_aside(cfg, host, p)
            asided = True
        _stop_copy_spawn(cfg, world, p, host, force=force, yolo=yolo, sleep=sleep, out=out)
    except CctError as e:
        if asided and not isinstance(e, _TargetUnknownError):  # (a copy MAY be live: keep it)
            _undo_aside(cfg, host, p, out)
        raise
    if not p["no_copy"]:
        copied[os.path.realpath(p["cwd"])] = p["tcwd"]  # a later member of this run shares it
    try:
        _verify_target(cfg, world, host, p, sleep, dormant=dormant)
    except CctError:
        _unarchive(cfg, world, name)  # the claim goes back; the source is NOT resumed
        print(
            f"cct move: '{name}' did NOT verify on {host}, but a copy MAY BE LIVE there; the "
            f"source mapping is as it was (not archived). Do NOT resume it here while it runs "
            f"there (that is two copies of one conversation). Either stop it there "
            f"(`cct kill {host}:{name}`) and then resume here (`cct {name}`), or check it "
            f"(`cct peek {host}:{name} --full`) and, if it is fine, archive the source.",
            file=out,
        )
        raise
    print(f"cct move: {name} is on {host}; source archived (moved)", file=out)
    _after_move(cfg, p, host, mark, out)


def _check_codex_login(
    cfg: Config, host: str, p: dict[str, Any], home: str, remote_home: str
) -> None:
    """A codex agent needs the TARGET's own login: auth.json is never copied (rotating token).

    Checked at plan time, so a dry run says it and nothing is stopped for a target that could not
    resume the agent anyway.
    """
    if (p["m"].get("engine") or "claude") != "codex":
        return
    account = str(p["m"].get("account") or "")
    eng = engines.ENGINES["codex"]
    base = (
        eng.account_base(cfg)
        if account in lifecycle.DEFAULT_ACCOUNTS
        else eng.account_dir(cfg, account)
    )
    auth = _remote_path(os.path.join(base, eng.creds_file), home, remote_home)
    if _sh(cfg, host, f"test -s {shlex.quote(auth)}").returncode != 0:
        raise CctError(
            f"cct move: {host} has no codex login ({auth} missing): log in there first "
            f"(`codex login` on {host}); cct never copies auth.json. Nothing was stopped or moved",
            EXIT_BLOCKED,
        )


def _preflight_target(
    cfg: Config, host: str, p: dict[str, Any], *, yolo: bool, copied: bool = False
) -> None:
    """Ask the target whether it would take this name + --id, BEFORE the source is killed.

    Runs the target's own spawn guards (archive / claim / typo / impostor) with `--would-accept`
    and spawns nothing. Bench M25: the kill came first, the target then refused, and the agent
    was live nowhere. A target too old to know the flag answers usage (rc 1): it cannot be asked,
    so the move goes on as before (the restore after a failed spawn still covers it).
    """
    r = remote.run(
        cfg, host, [*_spawn_args(p, yolo=yolo), "--would-accept"], env=_target_env(cfg, p)
    )
    if r.returncode in (0, EXIT_USAGE):
        return
    text = ((r.stderr or "") + (r.stdout or "")).strip()[-300:]
    if "--i-quit-it" in text:  # the move passes no such flag on: say what to do over there
        text = f"it cannot tell whether the engine still runs this conversation: quit it on {host}"
    done = (
        f"Nothing was stopped (the folder copy already made on {host} is kept, never deleted)"
        if copied
        else "Nothing was stopped or moved"
    )
    raise failed(f"cct move: {host} would refuse '{p['name']}' (rc {r.returncode}): {text}. {done}")


def resume_source(cfg: Config, name: str) -> int:
    """Resume the (just killed) source here, detached; its rc. One seam, like `remote_kill`."""
    from . import cli

    try:
        return cli.cmd_spawn(cfg, [name, "--detach"])
    except CctError as e:
        return e.exit_code


def _restore_source(cfg: Config, name: str, host: str, out: TextIO, *, why: str) -> None:
    """The move failed AFTER the source was killed: bring the source back, and say so."""
    rc = resume_source(cfg, name)
    if rc == 0:
        print(
            f"cct move: {why}; the source was STOPPED for the move, so it was RESTORED here "
            f"(resumed, nothing runs on {host})",
            file=out,
        )
    else:
        print(
            f"cct move: {why} and the source was STOPPED for the move; restoring it here FAILED "
            f"(rc {rc}). Nothing runs on {host}. Resume it: cct {name}",
            file=out,
        )


def remote_kill(cfg: Config, world: World, name: str) -> int:
    """Kill the local session through the one lifecycle path (logs kind=kill)."""
    from . import lifecycle

    return lifecycle.kill(cfg, world, name, plain=True)


def _check_copy_flags(
    names: list[str],
    force: bool,
    exclude: tuple[str, ...],
    merge: bool,
    no_copy: bool,
    to_cwd: str,
) -> None:
    """Flag combinations that contradict each other are refused before anything is probed."""
    if merge and (force or no_copy or to_cwd):
        raise usage("cct move: --merge cannot combine with --force, --no-copy or --to-cwd")
    if (no_copy or to_cwd) and exclude:
        raise usage("cct move: --no-copy/--to-cwd copy nothing; --exclude does not apply")
    if to_cwd and (len(names) != 1 or not to_cwd.startswith("/")):
        raise usage("cct move: --to-cwd takes ONE absolute path on the target and ONE agent")
    if any(not e or any(c.isspace() for c in e) for e in exclude):
        raise usage("cct move: --exclude needs a pattern without whitespace")


def fleet_members(cfg: Config, fleet: str) -> list[str]:
    """The saved agents whose mapping says `fleet` (this host's mappings), sorted."""
    found = sorted(
        n
        for n in mapping.all_names(cfg)
        if str((mapping.load(cfg, n) or {}).get("fleet") or "") == fleet
    )
    if not found:
        raise usage(f"cct move: no saved agent is in fleet '{fleet}' on this host")
    return found


def parse_cwd_map(items: list[str], names: list[str]) -> dict[str, str]:
    """`name=/abs/path` pairs -> {name: path}; each must name a member and be absolute."""
    out: dict[str, str] = {}
    for it in items:
        name, sep, path = it.partition("=")
        if not sep or not name or not path.startswith("/"):
            raise usage(f"cct move: --cwd-map wants name=/absolute/path on the target, got {it!r}")
        if name not in names:
            raise usage(f"cct move: --cwd-map names '{name}', which is not among the agents moved")
        out[name] = path
    return out


def run(
    cfg: Config,
    world: World,
    names: list[str],
    host: str,
    *,
    apply: bool = False,
    force: bool = False,
    yolo: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    out: TextIO | None = None,
    exclude: tuple[str, ...] = (),
    merge: bool = False,
    no_copy: bool = False,
    to_cwd: str = "",
    cwd_map: dict[str, str] | None = None,
    wait_idle: float | None = None,
    mark: bool = False,
    dormant: bool = False,
    set_fleet: str = "",
    big: bool = False,
    force_preflight: bool = False,
) -> int:
    """Move each name to `host`; a failure on one is reported and the rest still go."""
    out = sys.stdout if out is None else out
    _check_host(host)
    names = list(dict.fromkeys(names))
    if not names:
        raise usage("cct move: use <name> <host> | --many a,b,c <host> | --fleet <fleet> <host>")
    cwd_map = cwd_map or {}
    if dormant and apply:
        _refuse_live_dormant(world, names)
    if cwd_map and (to_cwd or merge or exclude):
        raise usage(
            "cct move: --cwd-map replaces --to-cwd and does not combine with --merge/--exclude"
        )
    _check_copy_flags(names, force, exclude, merge, no_copy, to_cwd)
    remote_home = _probe_target(cfg, host)
    home = cfg.home
    worst = 0
    results: list[tuple[str, str]] = []
    copied: dict[str, str] = {}  # source folder -> its target folder, for members sharing one
    for name in names:
        try:
            _move_one(
                cfg,
                world,
                name,
                host,
                home,
                remote_home,
                apply=apply,
                force=force,
                yolo=yolo,
                sleep=sleep,
                out=out,
                to_cwd=cwd_map.get(name, to_cwd),
                no_copy=no_copy,
                exclude=exclude,
                merge=merge,
                wait_idle=wait_idle,
                mark=mark,
                dormant=dormant,
                set_fleet=set_fleet,
                big=big,
                force_preflight=force_preflight,
                copied=copied,
            )
            results.append((name, "moved" if apply else "planned"))
        except CctError as e:  # noqa: PERF203 — per-agent isolation is the point
            print(f"{e}", file=sys.stderr)
            rc = e.exit_code or EXIT_FAILED
            worst = max(worst, rc)
            results.append((name, f"NOT moved (rc {rc})"))
    if len(names) > 1:
        print(f"cct move: summary for {len(names)} agents -> {host}", file=out)
        for name, res in results:
            print(f"  {name}: {res}", file=out)
        ok = sum(1 for _, r in results if not r.startswith("NOT"))
        print(f"  {ok} {'moved' if apply else 'planned'}, {len(names) - ok} not", file=out)
    return worst
