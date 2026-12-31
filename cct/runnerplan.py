"""`cct org provision-runner <org>`: the sudo steps a human runs to give an org a container runner.

PRINTS commands, never runs sudo and never changes the host: the only things executed here are
read-only probes (`podman --version`, `getent`, a few /proc and /etc reads). The report says what
is already in place on THIS host, and the plan lists only the steps that are not. Nothing here is
reachable from a spawn: it is a doc generator, so it needs no flag (the runner itself ships
behind `CCT_RUNNER_CONTAINER`, default off, in a later PR of the series).

Network design this prepares (see CONTAINER-RUNNER-DESIGN.md): the org container has NO network
namespace of its own (`--network=none`); all egress goes through a per-org broker. So `pasta` is
optional, and rootless Podman >= 4.4 is enough. The sudoers line names ONE org user: sudoers
does not wildcard a run-as user, so each org gets its own line, allowing only a hop DOWN to that
org user and only to `cct-enter`.
"""

from __future__ import annotations

import getpass
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from . import cellbrowser, isolation, names, orgs, sandboxmodel, secretprov, toolscatalog
from .errors import EXIT_BLOCKED, CctError, failed, usage

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

__all__ = ["Check", "Env", "plan", "probe", "run", "user_of"]

MIN_PODMAN = (4, 4)  # Quadlet and rootless `--network=none` + secrets
SUBID_SIZE = 65536
SUBID_FLOOR = 200000
UID_LO, UID_HI = 60000, 60999  # org users live here: far from login users and container uids
ENTER = "/usr/local/bin/cct-enter"
KEY_SECRET = "provider_key"  # noqa: S105 — a secret NAME, not a value; CCT_RUNNER_KEY overrides
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,23}$")  # `cct-org-` + 24 = the 32 a user name may hold


def home_of(user: str) -> str:
    """The user's real home directory (its passwd entry); `/home/<user>` when it has none yet."""
    try:
        return pwd.getpwnam(user).pw_dir
    except KeyError:
        return f"/home/{user}"


def secret_get(name: str) -> str:
    """The shell fragment that prints the stored secret `name` (the secret provider's)."""
    return secretprov.shell_get(name)


def key_secret() -> str:
    """The NAME of the provider key secret: CCT_RUNNER_KEY, else `provider_key`."""
    return secretprov.environment().get("CCT_RUNNER_KEY") or KEY_SECRET


def user_of(org: str) -> str:
    """The Linux user that owns an org's containers: `cct-org-<org>`."""
    return f"cct-org-{org}"


@dataclass
class Check:
    """One probe result: `ok` (in place), `warn` (works, note it) or `todo` (needs a step)."""

    name: str
    status: str
    detail: str


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def _out(argv: list[str]) -> str | None:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _proc_uids() -> set[int]:
    """Every uid (real, effective, saved, fs) a running process holds, from /proc/*/status."""
    found: set[int] = set()
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return found
    for pid in pids:
        text = _read(f"/proc/{pid}/status") or ""
        for line in text.splitlines():
            if line.startswith("Uid:"):
                found.update(int(x) for x in line.split()[1:] if x.isdigit())
    return found


@dataclass
class Env:
    """Everything the probe reads, injectable so tests drive it with fakes."""

    which: Callable[[str], str | None] = shutil.which
    read: Callable[[str], str | None] = _read
    exists: Callable[[str], bool] = os.path.exists
    out: Callable[[list[str]], str | None] = _out
    uids: Callable[[], set[int]] = _proc_uids


def _podman(env: Env) -> Check:
    if not env.which("podman"):
        return Check("podman", "todo", "not installed (need >= 4.4)")
    text = env.out(["podman", "--version"]) or ""
    m = re.search(r"(\d+)\.(\d+)", text)
    if not m:
        return Check("podman", "warn", f"installed, version unreadable: {text.strip()[:40]}")
    ver = (int(m.group(1)), int(m.group(2)))
    note = f"{ver[0]}.{ver[1]}"
    if ver < MIN_PODMAN:
        return Check("podman", "todo", f"{note} is older than 4.4")
    return Check("podman", "ok", note)


def _tools(env: Env) -> list[Check]:
    out = [
        Check(t, "ok" if env.which(t) else "todo", env.which(t) or "not found")
        for t in ("newuidmap", "newgidmap", "crun")
    ]
    pasta = env.which("pasta")
    out.append(Check("pasta", "ok" if pasta else "warn", pasta or "absent (optional: no netns)"))
    return out


def _userns(env: Env) -> list[Check]:
    restrict = (env.read("/proc/sys/kernel/apparmor_restrict_unprivileged_userns") or "").strip()
    maxns = (env.read("/proc/sys/user/max_user_namespaces") or "").strip()
    out = [
        Check(
            "userns (AppArmor)",
            "warn" if restrict == "1" else "ok",
            "restricted: Podman needs an AppArmor profile allowing userns"
            if restrict == "1"
            else "not restricted"
            if restrict == "0"
            else "no restriction sysctl",
        )
    ]
    out.append(
        Check(
            "user namespaces",
            "ok" if maxns.isdigit() and int(maxns) > 0 else "todo",
            f"max_user_namespaces={maxns or '?'}",
        )
    )
    return out


def _ranges(text: str) -> list[tuple[str, int, int]]:
    out = []
    for line in text.splitlines():
        who, _, rest = line.partition(":")
        start, _, size = rest.partition(":")
        if start.isdigit() and size.isdigit():
            out.append((who, int(start), int(start) + int(size)))
    return out


def _overlap(rows: list[tuple[str, int, int]], user: str) -> str:
    """A range of `user` that shares ids with another range (or with itself twice), else ''."""
    for i, (who, lo, hi) in enumerate(rows):
        for j, (_, lo2, hi2) in enumerate(rows):
            if i != j and (who == user or rows[j][0] == user) and lo < hi2 and lo2 < hi:
                return f"{lo}:{hi - lo} overlaps {lo2}:{hi2 - lo2}"
    return ""


def _subid(env: Env, user: str) -> tuple[Check, int]:
    """The user's subuid range check, and the first free start for a new one.

    The start is after EVERY range in /etc/subuid and /etc/subgid. A range that overlaps another
    (useradd's SUB_UID auto-range plus a hand-added one) breaks newuidmap, so it is a todo.
    """
    uid_rows = _ranges(env.read("/etc/subuid") or "")
    gid_rows = _ranges(env.read("/etc/subgid") or "")
    end = max([SUBID_FLOOR] + [hi for _, _, hi in uid_rows + gid_rows])
    mine = [f"{lo}:{hi - lo}" for who, lo, hi in uid_rows if who == user]
    bad = _overlap(uid_rows, user) or _overlap(gid_rows, user)
    if bad:
        return Check("subuid range", "todo", f"{user}: overlapping ranges ({bad})"), end
    if mine:
        return Check("subuid range", "ok", f"{user} has {mine[0]}"), end
    return Check("subuid range", "todo", f"{user} has none; next free start {end}"), end


def pick_uid(env: Env) -> int:
    """The first uid in UID_LO..UID_HI that no /etc/passwd entry and no running process uses."""
    used = set(env.uids())
    for line in (env.read("/etc/passwd") or "").splitlines():
        f = line.split(":")
        if len(f) > 2 and f[2].isdigit():
            used.add(int(f[2]))
    for uid in range(UID_LO, UID_HI + 1):
        if uid not in used:
            return uid
    raise CctError(f"cct org provision-runner: no free uid in {UID_LO}-{UID_HI}")


def _uid_check(env: Env, user: str) -> Check | None:
    """Flag an org user whose uid is outside our range AND held by running processes.

    A uid shared with e.g. docker containers shares ACLs and podman storage with them.
    """
    fields = (env.out(["getent", "passwd", user]) or "").strip().split(":")
    if len(fields) < 3 or not fields[2].isdigit():
        return None
    uid = int(fields[2])
    if UID_LO <= uid <= UID_HI or uid not in env.uids():
        return Check("org user uid", "ok", f"{user} is uid {uid}")
    return Check("org user uid", "todo", f"{user} uid {uid} is shared with running processes")


def _lockdown_src() -> Path | None:
    """The repo's lockdown.py (the same file the plugin loader imports), or None.

    Same resolution as the loader's second allowlisted dir (cct/plugins.py `_REPO_PLUGINS`):
    the checkout this cct package lives in. The shipped zipapp has no plugins dir, so the
    helper leg is simply not installed there (such a host cannot enable the devices plugin
    either — no devices, no --device flags, nothing for the helper to gate).
    """
    src = Path(__file__).resolve().parent.parent / "plugins" / "devices" / "lockdown.py"
    return src if src.is_file() else None


def _enter_check(env: Env) -> Check:
    text = env.read(ENTER)
    if text is None:
        return Check("cct-enter", "todo", f"{ENTER} (root-owned hop script)")
    if f"# cct-enter {ENTER_VERSION}" not in text:
        return Check("cct-enter", "todo", f"{ENTER} is outdated: reinstall ({ENTER_VERSION})")
    if _lockdown_src() is not None:
        helper = env.read(LOCKDOWN_HELPER)
        if helper is None or LOCKDOWN_TAG not in helper:
            return Check(
                "cct-enter",
                "todo",
                f"{LOCKDOWN_HELPER} is missing/outdated: reinstall ({ENTER_VERSION})",
            )
    return Check("cct-enter", "ok", f"{ENTER} {ENTER_VERSION}")


# Groups that would hand a cell user the host's container engine, root or the logs. A `root=on`
# cell is root only INSIDE its own userns; a cell user in one of these would not be contained by it.
BAD_GROUPS = ("docker", "podman", "sudo", "adm", "wheel", "root")


def _groups_check(env: Env, user: str) -> Check | None:
    """The cell user must be in NO group of `BAD_GROUPS` (`id -nG`); None when unreadable."""
    out = env.out(["id", "-nG", user])
    if out is None:
        return None
    bad = [g for g in out.split() if g in BAD_GROUPS]
    if bad:
        return Check("cell groups", "todo", f"{user} is in {', '.join(bad)}: remove it")
    return Check("cell groups", "ok", f"{user} is in no privileged group")


# Filesystems that hold no operator data: a world-readable mount of these is normal.
_PSEUDO_NAMES = (
    "autofs binfmt_misc bpf cgroup cgroup2 configfs debugfs devpts devtmpfs efivarfs fusectl "
    "fuse.gvfsd-fuse fuse.lxcfs fuse.portal hugetlbfs mqueue nsfs overlay proc pstore ramfs "
    "rpc_pipefs securityfs squashfs sysfs tmpfs tracefs"
)
_PSEUDO_FS = frozenset(_PSEUDO_NAMES.split())


def _other_bits(env: Env, path: str) -> int:
    """The "other" permission bits of `path`; 0 when it cannot be read."""
    mode = (env.out(["stat", "-c", "%a", path]) or "").strip()
    return int(mode, 8) & 7 if mode else 0


def _unescape(path: str) -> str:
    """A path of /proc/self/mounts, with its octal escapes read (a space is one)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), path)


def _open_mounts(env: Env, deny: tuple[str, ...]) -> Check | None:
    """WARN with every mount point a cell user could read that no deny entry covers."""
    found = []
    for line in (env.read("/proc/self/mounts") or "").splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[2] in _PSEUDO_FS:
            continue
        path = _unescape(parts[1])
        if path == "/" or any(path == d or path.startswith(d.rstrip("/") + "/") for d in deny):
            continue
        # readable or walkable for "other", and every directory above it is walkable
        above = (str(p) for p in Path(path).parents)
        if _other_bits(env, path) & 5 and all(_other_bits(env, a) & 1 for a in above):
            found.append(path)
    if not found:
        return None
    return Check(
        "open mounts",
        "warn",
        f"world-readable and not denied to cell users: {', '.join(sorted(set(found)))} "
        "(add to CCT_RUNNER_DENY_PATHS, then provision again)",
    )


def probe(org: str, env: Env | None = None, deny: tuple[str, ...] | None = None) -> list[Check]:
    """What this host already has for `org`'s container runner (read-only).

    `deny` is what THIS cell is denied (`_deny_paths`), so a root it is exempt from is reported.
    """
    env = env or Env()
    user = user_of(org)
    sub, _ = _subid(env, user)
    exists = bool(env.out(["getent", "passwd", user]))
    uid_check = _uid_check(env, user)
    groups = _groups_check(env, user) if exists else None
    mounts = _open_mounts(env, DENY_PATHS if deny is None else deny)
    return [
        _podman(env),
        *_tools(env),
        *_userns(env),
        Check("org user", "ok" if exists else "todo", user),
        *([uid_check] if uid_check else []),
        *([groups] if groups else []),
        sub,
        Check(
            "linger",
            "ok" if env.exists(f"/var/lib/systemd/linger/{user}") else "todo",
            "loginctl enable-linger (the org's containers outlive logins)",
        ),
        Check(
            "cgroup delegation",
            "ok"
            if any(
                env.exists(p) for p in ("/etc/systemd/system/user@.service.d/cct-delegate.conf",)
            )
            else "todo",
            "memory/cpu/pids limits for rootless containers",
        ),
        _enter_check(env),
        _img_builder(env),
        Check(
            "sudoers",
            "ok" if env.exists(f"/etc/sudoers.d/cct-org-{org}") else "todo",
            f"/etc/sudoers.d/cct-org-{org}",
        ),
        *([mounts] if mounts else []),
    ]


ENTER_VERSION = "v22"
# The devices plugin's hid-lockdown check, installed root-owned from the repo
# (plugins/devices/lockdown.py — the same file the plugin loader imports) and run BY
# cct-enter for every invocation that binds a device: the sudoers hop makes cct-enter
# callable by any operator-uid process, so the live check cannot live only in the
# runner (r2-3). LOCKDOWN_TAG is the installed copy's version marker (grep'd by the
# cct-enter probe).
LOCKDOWN_HELPER = "/usr/local/bin/cct-devices-lockdown"
LOCKDOWN_TAG = "# devices-lockdown v4"
_ENTER_TEMPLATE = r"""#!/bin/sh
# cct-enter v22 (root-owned; run as an org user via sudo, never as root)
#   cct-enter --check                              the deploy smoke: the fetch settings (rc 0 / 2)
#   cct-enter <name> <abs cwd> -- <argv...>       exec <argv> inside the org container
#   cct-enter --ensure -- podman run <args...>    start the org container (create it once)
#   cct-enter --view                              the cell's desktop as a byte stream (no TTY)
# Credentials are NEVER on a command line: this script adds the org user's own podman secrets,
# by name from the fixed table below, for those that exist (a missing one is simply absent).
# v14: a provisioned cell may carry --device=<node>:/dev/cct/dev<n> flags and the
# CCT_DEVICES_TRANSMIT env (the devices plugin), but ONLY for the nodes the ROOT-OWNED
# marker <cell root>/devices lists by its stable by-id path, and the transmit mode must
# match the marker's transmit= line (fail closed on any disagreement).
# v15: every --device invocation ALSO runs the root-owned hid-lockdown helper LIVE:
# the runner is not the only caller (any operator-uid process can hop here via sudoers),
# so the check must not live only in the runner; a missing helper or a failing check
# refuses the device, fail closed, exactly like the runner's own re-check.
# v16: a device node is NEVER a plain volume. A --volume whose source is or resolves
# (readlink -f) under /dev — or is any character/block device node anywhere — must pass
# the SAME devices gate (strict cell + root-owned marker naming exactly the resolved
# node + the live helper, r3-1), else exit 65; the runner only ever passes
# state/project/sock volumes, so nothing legitimate is refused. The helper itself is
# verified root-owned and not a symlink before it runs (r3-S2).
# v17: a device-node volume source must BE the resolved node — a symlinked source is
# refused outright (r4-1: the gate once validated the link's TARGET, but podman opens
# the LINK itself after the whole gate+helper chain, so a swapped link bound a node the
# marker does not list; the --device route compares the literal node for exactly this
# reason). The helper must also carry no group/world write bit (r4-S1: a root-owned
# 0666 helper is agent-writable and passed the v16 uid check).
# v18: EVERY cell is created only with cap-drop=all, network=none and no-new-privileges; the
# image is the one positional argument and the last one (podman reads every later argument as the
# container's command); a cell with no cell root mounts only its state, the operator's org folder
# <operator home>/Agent/<slug> and (read-only) its socket directory; one fixed /tmp tmpfs; a
# device destination is exactly /dev/cct/dev<n>; a provisioned cell's seccomp.json is root-owned.
# v19: one symlink rule. NO volume source of any cell goes through a symlink (the project is
# writable from inside the box). podman resolves the sources again at every start, so a stopped
# container's own mounts get the same test before it is started, only once its processes have
# ended (a box being stopped can still swap a folder), and one --ensure per cell runs at a time.
# v20: fetch on (a torrent_token secret) needs a fetch_addr secret: no new container without it,
# and --check says so (and asks a running box whether the address is well-formed).
# v21: an optional fetch_done_dir secret names the folder `cct-fetch status` shows (display only).
# v22: --view runs ONE fixed command in a running provisioned cell, nothing from the caller in it.
# Never for a cell with root=on or a device: the marker files AND the running container are asked,
# since a marker can be gone while the container still has what it allowed. The container is asked
# for its own command line: rootless podman lists a device nowhere else (it becomes a bind mount).
set -eu
user=$(id -un)
case $user in cct-org-*) ;; *) exit 77;; esac
export XDG_RUNTIME_DIR=/run/user/$(id -u)
# A cell provisioned at @CELLS@/<slug> may mount ONLY its own project, socket directory and
# state, and read only its own seccomp profile. A cell without that root is an old one (project
# under /home), until it is re-provisioned: it keeps the old looser rule.
slug=${user#cct-org-}
cells=@CELLS@
strict=0; [ -d "$cells/$slug" ] && strict=1
# the operator's home, for the old cells: SUDO_USER is set by sudo itself, never by the caller
ophome=$(getent passwd "${SUDO_USER:-}" | cut -d: -f6)
# true when $1 is its own resolved path. Only the cell user's home itself may sit behind a link
# (a host whose /home is one): root made that, and it is not mounted in the box.
unlinked() {
  r=$(readlink -f "$1" 2>/dev/null) || r=
  [ -n "$r" ] || return 1
  [ "$1" = "$r" ] && return 0
  [ "$1" = "$HOME/state" ] && [ "$r" = "$(readlink -f "$HOME")/state" ]
}
# rc 0: fetch is off, or both secrets are there. Names only: no secret value is ever read.
fetch_secrets() {
  rc=0; podman secret exists torrent_token || rc=$?
  [ "$rc" != 1 ] || return 0
  [ "$rc" = 0 ] && { rc=0; podman secret exists fetch_addr || rc=$?; }
  [ "$rc" != 0 ] || return 0
  if [ "$rc" = 1 ]; then
    echo "cct-enter: $user has fetch on but the podman secret fetch_addr is missing" >&2
  else
    echo "cct-enter: cannot read the podman secrets of $user (fetch_addr unchecked)" >&2
  fi
  return 2
}
if [ "${1:-}" = "--check" ]; then
  [ "$#" = 1 ] || exit 64
  fetch_secrets || exit 2
  podman secret exists torrent_token || exit 0
  st=$(podman inspect --format '{{.State.Status}}' "$user" 2>/dev/null) || st=
  if [ "$st" != running ]; then
    echo "cct-enter: $user is not running: the value of fetch_addr is not checked" >&2
    exit 0
  fi
  # connects nowhere; an old image has no `check` and fails here too. What answers is a program of
  # the box: only its exit code counts, its words stay out of the log, and it may not hang.
  timeout -k 5 20 podman exec "$user" cct-fetch check </dev/null >/dev/null 2>&1 || {
    echo "cct-enter: $user: fetch_addr is missing or bad in the box, the image is old," \
      "or the box does not answer" >&2
    exit 2
  }
  exit 0
fi
if [ "${1:-}" = "--view" ]; then
  [ "$#" = 1 ] || exit 64
  [ "$strict" = 1 ] || exit 65
  for m in root devices; do
    [ ! -e "$cells/$slug/$m" ] && [ ! -L "$cells/$slug/$m" ] || exit 65
  done
  # `container inspect`: the short form would also find an image or a volume of this name
  ask='{{.State.Status}}/{{index .Config.Labels "cct.profile"}}/'
  ask=$ask'{{range .Config.CreateCommand}}{{println .}}{{end}}'
  st=$(podman container inspect --format "$ask" "$user" 2>/dev/null) || exit 69
  case $st in
    running//*--device*|running//*--volume=/dev/*) exit 65;;  # it holds a device
    running//*--network=none*) ;;  # every cell has this flag: the command line was really read
    running/*) exit 65;;  # a root cell, or an answer nobody understands
    *) exit 69;;  # not running: a view never starts a cell
  esac
  # the caller cannot signal this process (sudo runs as root), so it ends itself: just above the
  # 60 minutes a view may last
  exec timeout -k 5 3660 podman exec -i -w / "$user" /usr/local/bin/cct-view
fi
if [ "${1:-}" = "--ensure" ]; then
  [ "${2:-}" = "--" ] && [ "${3:-}" = podman ] && [ "${4:-}" = run ] || exit 64
  shift 4
  # One --ensure per cell at a time: a box that another launch starts could swap a folder between
  # this one's tests and its mount. The lock is in the cell user's home, which no box mounts. No
  # podman call may inherit it: what podman leaves running (conmon) would hold it for good.
  podman() { command podman "$@" 9>&-; }
  exec 9>"$HOME/.cct-enter.lock"
  if ! flock -w 60 9; then
    echo "cct-enter: another launch into $user is still starting it: try again" >&2
    exit 75
  fi
  named=0; last=; npos=0; rootcaps=0; keepid=0; capdrop=0; nnp=0; netnone=0
  seccomp=0; ro=0; devtx=; dev=0
  for a in "$@"; do
    case $a in
      --name=$user) named=1;;
      # root=on (a profile cell): root INSIDE its own rootless container. With NO --userns flag
      # podman's rootless default maps container uid 0 to the cell uid itself (never to a person or
      # root); the capability set is EXACTLY this string and every one of them is namespaced.
      # Only a provisioned (strict) cell WITH the root-owned marker may have it (checked below).
      --cap-add=CHOWN,DAC_OVERRIDE,FOWNER,FSETID,SETUID,SETGID,SETFCAP,KILL)
        [ "$strict" = 1 ] || exit 65; rootcaps=1;;
      --label=cct.profile=root) ;;
      --label=cct.tools=*)  # exactly 12 hex digits: a hash of catalog names, never text
        case ${a#--label=cct.tools=} in *[!0-9a-f]*) exit 65;; esac
        [ "${#a}" = 30 ] || exit 65;;
      --env=http_proxy=http://127.0.0.1:3128|--env=https_proxy=http://127.0.0.1:3128) ;;
      --env=no_proxy=127.0.0.1,localhost) ;;
      --read-only) ro=1;;
      --cap-drop=all) capdrop=1;;
      --network=none) netnone=1;;
      --userns=keep-id) keepid=1;;
      --detach|--init) ;;
      --security-opt=no-new-privileges) nnp=1;;
      --tmpfs=/tmp:rw,nosuid,nodev,size=512m|--memory=*|--memory-swap=*|--pids-limit=*|--cpus=*) ;;
      --env=HOME=/state) ;;
      --env=HTTPS_PROXY=http://127.0.0.1:3128|--env=HTTP_PROXY=http://127.0.0.1:3128) ;;
      --env=NO_PROXY=127.0.0.1,localhost) ;;
      --env=CCT_MODEL_FWD=127.0.0.1:[1-9]*) case ${a#*:} in *[!0-9]*|??????*) exit 65;; esac;;
      # the devices plugin (DEVICES-PLUGIN): the transmit filter mode the grant set. Only
      # `full` needs the marker to say so; `filtered` is the safe default either way.
      --env=CCT_DEVICES_TRANSMIT=filtered) devtx=filtered;;
      --env=CCT_DEVICES_TRANSMIT=full) devtx=full;;
      # a device node bind: ONLY a provisioned (strict) cell, ONLY to the stable in-box
      # path /dev/cct/dev<n>, and ONLY a node that is (right now) the resolved target of a
      # by-id path the ROOT-OWNED marker lists. The marker is what a host agent cannot
      # forge; podman does not follow the by-id symlink, so the node is resolved on both
      # sides and must agree.
      --device=/*:*)
        v=${a#--device=}; dst=${v##*:}; src=${v%:*}
        case $dst in /dev/cct/dev[0-9]|/dev/cct/dev[1-9][0-9]) ;; *) exit 65;; esac
        [ "$strict" = 1 ] || exit 65
        case $src in *..*|*' '*|*,*) exit 65;; esac
        [ -c "$src" ] || exit 65
        [ -f "$cells/$slug/devices" ] || exit 65
        hit=0
        while IFS= read -r mline; do
          case $mline in ''|\#*|transmit=*) continue;; esac
          [ "$(readlink -f "$mline" 2>/dev/null)" = "$src" ] && hit=1
        done < "$cells/$slug/devices"
        [ "$hit" = 1 ] || exit 65
        dev=1;;
      --env=CCT_EGRESS_SOCK=/*/proxy.sock)
        case $a in *..*|*\ *) exit 65;; esac
        [ "$strict" = 0 ] || [ "$a" = "--env=CCT_EGRESS_SOCK=$cells/$slug/sock/proxy.sock" ] \
          || exit 65;;
      --security-opt=seccomp=/*)
        case $a in *..*|*\ *) exit 65;; esac
        [ "$strict" = 0 ] || [ "$a" = "--security-opt=seccomp=$cells/$slug/seccomp.json" ] \
          || exit 65
        seccomp=1;;
      --volume=/*:/*:rw|--volume=/*:/*:ro|--volume=/*:/*:rw,nosuid,nodev|--volume=/*:/*:ro,nosuid,nodev)
        v=${a#--volume=}; opts=${v##*:}; p=${v%:*}
        case $p in *..*|*,*|*\ *) exit 65;; esac
        src=${v%%:*}
        # v16, r3-1: a device node is NEVER a plain volume. --device= is the devices
        # route, but this hop is callable by any operator-uid process, so a --volume
        # whose source is /dev, resolves into it (a symlink), or is any character/block
        # node must pass the SAME gate: a strict cell, the root-owned marker naming
        # exactly the resolved node, and the live hid-lockdown helper (dev=1, below).
        devnode=0
        case $src in /dev|/dev/*) devnode=1;; esac
        rsrc=$(readlink -f "$src" 2>/dev/null) || rsrc=
        case $rsrc in /dev|/dev/*) devnode=1;; esac
        if [ "$devnode" = 0 ]; then
          if [ -c "$src" ] || [ -b "$src" ] || [ -c "$rsrc" ] || [ -b "$rsrc" ]; then
            devnode=1
          fi
        fi
        if [ "$devnode" = 1 ]; then
          # r4-1: the gate and the bind must be the SAME file. A symlinked source is
          # refused outright — the gate would validate the link's target once, but
          # podman opens the LINK itself after the whole gate+helper chain, so a swap
          # in between bound a node the marker does not list. The --device route
          # compares the literal node for exactly this reason.
          [ "$src" = "$rsrc" ] || exit 65
          hit=0
          if [ "$strict" = 1 ] && [ -f "$cells/$slug/devices" ]; then
            while IFS= read -r mline; do
              case $mline in ''|\#*|transmit=*) continue;; esac
              [ "$(readlink -f "$mline" 2>/dev/null)" = "$rsrc" ] && hit=1
            done < "$cells/$slug/devices"
          fi
          [ "$hit" = 1 ] || exit 65
          dev=1
        else
          if ! unlinked "$src"; then
            echo "cct-enter: volume source $src is missing or goes through a symlink" \
              "(resolves to ${rsrc:-nothing}): refused" >&2
            exit 65
          fi
          case $src in
            "$HOME/state"|"$cells/$slug/project"|"$cells/$slug/project/"*|"$cells/$slug/sock") ;;
            *)
              # not the cell's own paths: only a cell with no root yet has any other, and
              # only the ones its launch sends
              [ "$strict" = 0 ] && [ -n "$ophome" ] || exit 65
              case $src in
                "$ophome/Agent/$slug"|"$ophome/Agent/$slug/"*) ;;
                "$ophome/.cct/egress-sock/$slug")
                  case $opts in ro|ro,*) ;; *) exit 65;; esac;;
                *) exit 65;;
              esac;;
          esac
        fi
        # a writable mount of a provisioned cell is nosuid,nodev: root in the container could
        # plant a setuid binary or a device node in the project (E2E-PROFILES SHOULD 4)
        [ "$opts" != rw ] || [ "$strict" = 0 ] || exit 65;;
      -*) exit 65;;
      *) npos=$((npos+1)); last=$a;;
    esac
  done
  # exactly one positional argument, the image, and it is the LAST: podman stops reading options
  # at the first one, so anything after it would be the container's command, not a checked flag
  for a in "$@"; do tail=$a; done
  [ "$named" = 1 ] && [ "$npos" = 1 ] && [ "$last" = cct-org-agent ] && [ "$tail" = "$last" ] \
    || exit 65
  # A cell is created ONLY hardened: every one of these flags is required, so a host agent that
  # runs this hop while the container is absent cannot make a looser one (no --network=none would
  # be a direct path around the broker; no NNP allows privilege gain).
  [ "$capdrop" = 1 ] && [ "$nnp" = 1 ] && [ "$netnone" = 1 ] || exit 65
  # A provisioned cell also needs its own seccomp profile (no nested userns), root-owned.
  if [ "$strict" = 1 ]; then
    [ "$seccomp" = 1 ] || exit 65
    f=$cells/$slug/seccomp.json
    if [ ! -f "$f" ] || [ -L "$f" ] || [ "$(stat -c %u "$f")" != 0 ]; then
      echo "cct-enter: $f is not a root-owned file: re-run \`cct org provision-runner\`" >&2
      exit 65
    fi
    case $(stat -c %A "$f") in ?????w*|????????w*) exit 65;; esac
    if [ "$rootcaps" = 1 ]; then
      # root only for a cell the human provisioned as root: a ROOT-OWNED marker file (a host agent
      # runs as the operator and cannot make a root-owned file), and the plain rootless userns
      m=$cells/$slug/root
      [ -f "$m" ] && [ ! -L "$m" ] && [ "$(stat -c %u "$m")" = 0 ] || exit 65
      [ "$keepid" = 0 ] || exit 65
    else
      [ "$ro" = 1 ] && [ "$keepid" = 1 ] || exit 65
    fi
  fi
  # the devices plugin: transmit=full is the one loosening the transmit filter, so it needs
  # the root-owned marker to say exactly that (filtered is the safe default, marker or not).
  if [ "$devtx" = full ]; then
    grep -qx "transmit=full" "$cells/$slug/devices" || exit 65
  fi
  # v15 (r2-3), tightened in v16: the hid-lockdown check runs HERE too, live, on every
  # invocation that wants a device — this hop is reachable by any operator-uid process
  # (the sudoers line), not only by the runner, so the check must not live only there.
  # The helper is root-owned (provision-runner installs it); a missing, agent-writable or
  # failing helper and an unreadable state all refuse the device, fail closed — the same
  # verdicts the runner's own re-check gets.
  if [ "$dev" = 1 ]; then
    # r3-S2 + r4-S1: the helper is verified like the root= marker before it runs —
    # root-owned, not a symlink, and no group/world write bit (a root-owned 0666 helper
    # is agent-writable: a devices gate the cell user itself could rewrite).
    [ ! -L @LOCKDOWN@ ] || exit 65
    [ "$(stat -c %u @LOCKDOWN@ 2>/dev/null)" = 0 ] || exit 65
    case $(stat -c %A @LOCKDOWN@ 2>/dev/null) in
      ?????w*|????????w*) exit 65;;  # group/world-writable: refuse
    esac
    @LOCKDOWN@ --marker "$cells/$slug/devices" || exit 65
  fi
  # What makes the container THIS container: every validated flag except the per-launch sizing.
  # An existing container made with other mounts/secrets/env (an older cct-enter, or by hand) is
  # never started as-is: it must be recreated (Opus F17).
  sig=$(for a in "$@"; do
    case $a in
      --memory=*|--memory-swap=*|--pids-limit=*|--cpus=*) ;;
      --volume=*/.git/hooks:*/.git/hooks:ro) ;;
      *) echo "$a";;
    esac
  done | sha256sum | cut -d' ' -f1)
  # the signature SCHEME stays v6: a script bump that changes no flag must not recreate containers
  sig=v6-$sig
  if podman container exists "$user"; then
    have=$(podman inspect --format '{{index .Config.Labels "cct.sig"}}' "$user" 2>/dev/null || true)
    if [ "$have" != "$sig" ]; then
      echo "cct-enter: $user was made with other settings; recreate: podman rm -f $user" >&2
      exit 66
    fi
    # already up: its mounts are made, and starting it is a no-op. Never `podman start` here: a
    # box that stops itself right now would be started without the test below.
    state=$(podman inspect --format '{{.State.Status}}' "$user")
    case $state in
      running) echo "$user"; exit 0;;
      created|exited|stopped) ;;  # no process of the box is left to change what is tested here
      *)
        echo "cct-enter: $user is still $state: try again (if it stays so: podman rm -f $user)" >&2
        exit 75;;
    esac
    mounts=$(podman inspect --format \
      '{{range .Mounts}}{{if eq .Type "bind"}}{{println .Source}}{{end}}{{end}}' "$user")
    printf '%s\n' "$mounts" | while IFS= read -r src; do
      [ -z "$src" ] || unlinked "$src" || {
        echo "cct-enter: mount source $src of $user is gone or goes through a symlink now;" \
          "recreate: podman rm -f $user" >&2
        exit 66
      }
    done || exit 66
    podman start "$user"  # no exec: the lock is held until it has returned
    exit 0
  fi
  fetch_secrets || exit 2
  mkdir -p "$HOME/state"
  n=$#; i=1
  while [ "$i" -lt "$n" ]; do set -- "$@" "$1"; shift; i=$((i+1)); done
  shift
  set -- "$@" "--label=cct.sig=$sig"
  # env secrets only. claude_token must be a long-lived `claude setup-token` token; a rotating
  # credential (codex's auth.json, a copied ~/.claude login) is never put in the container.
  for s in mistral_key:MISTRAL_API_KEY claude_token:CLAUDE_CODE_OAUTH_TOKEN \
    torrent_token:CCT_FETCH_TOKEN fetch_addr:CCT_FETCH_ADDR \
    fetch_done_dir:CCT_FETCH_DONE_DIR openrouter_key:OPENROUTER_API_KEY; do
    sname=${s%%:*}; target=${s#*:}
    podman secret exists "$sname" || continue
    set -- "$@" "--secret=$sname,type=env,target=$target"
  done
  podman run "$@" "$last"
  exit 0
fi
[ "$#" -ge 4 ] && [ "$3" = "--" ] || exit 64
name=$1; cwd=$2; shift 3
case $name in ''|*[!a-z0-9._-]*) exit 64;; esac
case $cwd in /*) ;; *) exit 64;; esac
exec podman exec -it -e CCT_SEND_ORIGIN="$name" -w "$cwd" "$user" "$@"
"""
_ENTER_SCRIPT = _ENTER_TEMPLATE.replace("@CELLS@", isolation.CELLS_ROOT).replace(
    "@LOCKDOWN@", LOCKDOWN_HELPER
)


def _traverse_chain(path: str) -> list[str]:
    """Ancestors of `path` the org user needs `--x` on, outermost first (those with no world-x)."""
    return [d for d in _ancestors(path) if _no_world_x(d)]


def _ancestors(path: str) -> list[str]:
    out = []
    cur = os.path.dirname(os.path.abspath(path))
    while cur != os.path.dirname(cur):
        out.append(cur)
        cur = os.path.dirname(cur)
    return out[::-1]


def _no_world_x(d: str) -> bool:
    try:
        return not os.stat(d).st_mode & 0o001
    except OSError:
        return False


def _blocked_ancestors(path: str) -> list[str]:
    """Ancestors of `path` the org user could not walk through (no world-x), outermost first.

    A 750 login home blocks the bind mount of an org folder under it (`statfs ... permission
    denied`, seen on a real host): a traverse-only ACL on that directory is the whole fix. Only a
    WHOLE-ORG cell (its folder is under /home) still needs this; a fleet cell lives at its cell
    root and never touches /home (`_cell_steps`).
    """
    return _traverse_chain(path)


def _folder_steps(user: str, orgdir: str, me: str) -> list[tuple[str, str]]:
    """A WHOLE-ORG cell's steps: walk-through ACLs, then the one rwX grant on the org folder."""
    steps: list[tuple[str, str]] = []
    blocked = _traverse_chain(orgdir)
    if blocked:
        steps.append(
            (
                f"let {user} walk down to its folder (traverse only, no read/list) through "
                + ", ".join(blocked),
                " && ".join(f"sudo setfacl -m u:{user}:x {shlex.quote(d)}" for d in blocked),
            )
        )
    steps.append(
        (
            f"let the org user work in its folder, and {me} read its home",
            f"sudo setfacl -R -m u:{user}:rwX -m d:u:{user}:rwX "
            f"-m u:{me}:rwX -m d:u:{me}:rwX {shlex.quote(orgdir)} && "
            f"sudo setfacl -m u:{me}:rX {home_of(user)}",
        )
    )
    return steps


# Data disks are often wide open (777), and a cell user is "other" there: it could read the
# operator's projects, write a share, or reach the backups. THE one built-in list: the two folders
# data disks are mounted under, so an explicit DENY ACL on each closes every disk below it.
# CCT_RUNNER_DENY_PATHS only adds to it (disks mounted elsewhere). A whole-org cell whose folder
# lives under one is denied each other disk there (`_with_disks`). Provisioning denies each,
# teardown removes each. A cell's own folders live under /srv/cct-cells and are unaffected.
DENY_PATHS = ("/mnt", "/media")


def deny_list(raw: str) -> tuple[str, ...]:
    """`DENY_PATHS` plus those in CCT_RUNNER_DENY_PATHS (`:`-separated), each once.

    The setting only adds: dropping a built-in entry would loosen every cell with no human gate.
    """
    items = [os.path.normpath(p.strip()) for p in raw.split(":") if p.strip()]
    for p in items:
        if not p.startswith("/") or not p.strip("/"):
            raise usage(
                f"cct org provision-runner: CCT_RUNNER_DENY_PATHS: {p!r} is not an absolute "
                "path below /"
            )
    return tuple(dict.fromkeys((*DENY_PATHS, *items)))


def _deny_paths(
    orgdir: str, cell: isolation.CellPaths | None, deny: tuple[str, ...] = ()
) -> list[str]:
    """The deny targets for one cell. A WHOLE-ORG cell whose own folder sits under one is exempt.

    Only from that one: `_with_disks` put every other disk below it on the list.
    """
    own = os.path.abspath(orgdir)
    return [
        d
        for d in deny or DENY_PATHS
        if cell is not None or not (own == d or own.startswith(d.rstrip("/") + "/"))
    ]


def _with_disks(
    orgdir: str, cell: isolation.CellPaths | None, deny: tuple[str, ...], env: Env
) -> tuple[str, ...]:
    """`deny` plus every mount point below a root this cell is exempt from (`_deny_paths`).

    Of any file system, world-readable or not. Left out: the disk its own folder is on, the parents
    of that disk, and what is mounted inside the folder. Mounts that cannot be read, or one whose
    name could break out of the script, refuse the cell: without them it would be denied less.
    """
    own = os.path.abspath(orgdir)
    dropped = [d.rstrip("/") + "/" for d in deny if d not in _deny_paths(orgdir, cell, deny)]
    if not dropped:
        return deny
    lines = (env.read("/proc/self/mounts") or "").splitlines()
    mounts = [_unescape(parts[1]) for ln in lines if len(parts := ln.split()) > 2]
    if "/" not in mounts:  # every Linux host has a root mount: this list is empty or cut
        raise failed("cct org provision-runner: cannot read the mounts, so no disk can be denied")
    below = [p for p in mounts if p.startswith(tuple(dropped)) and not p.startswith(own + "/")]
    others = [p for p in below if own != p and not own.startswith(p.rstrip("/") + "/")]
    if any(not p.isprintable() for p in others):
        raise failed("cct org provision-runner: a mount point has a control character in its name")
    return tuple(dict.fromkeys((*deny, *others)))


def _deny_steps(
    user: str, orgdir: str, cell: isolation.CellPaths | None, deny: tuple[str, ...] = ()
) -> list[tuple[str, str]]:
    paths = _deny_paths(orgdir, cell, deny)
    if not paths:
        return []
    # a disk without ACLs (vfat, some nfs) stops the script: say which one
    why = "cannot deny %s to the cell user: does this disk support ACLs? Nothing after this ran."
    return [
        (
            f"deny {user} the wide-open data roots {' and '.join(paths)} (explicit ACL, no access)",
            "\n".join(
                f"[ ! -d {q} ] || sudo setfacl -m u:{user}:--- {q} || "
                f"{{ printf '{why}\\n' {q} >&2; exit 1; }}"
                for q in map(shlex.quote, paths)
            ),
        )
    ]


# The desktop audio stack starts for every user with a user manager; a cell user needs none of it.
AUDIO_UNITS = (
    "pipewire.socket",
    "pipewire.service",
    "pipewire-pulse.socket",
    "pipewire-pulse.service",
    "wireplumber.service",
)


def _audio_step(user: str) -> tuple[str, str]:
    """Mask the audio units in the cell user's own systemd config, then stop any running one."""
    d = shlex.quote(f"{home_of(user)}/.config/systemd/user")
    units = " ".join(AUDIO_UNITS)
    ctl = f"sudo -u {user} env -C / XDG_RUNTIME_DIR=/run/user/$(id -u {user}) systemctl --user"
    return (
        f"mask the audio services for {user} (pipewire, pipewire-pulse, wireplumber)",
        f"sudo -u {user} mkdir -p {d} && for u in {units}; do "
        f"sudo -u {user} ln -sfn /dev/null {d}/$u; done\n"
        f"{ctl} daemon-reload && {ctl} stop {units} || true",
    )


def _cell_steps(user: str, cell: isolation.CellPaths, me: str) -> list[tuple[str, str]]:
    """A FLEET cell's steps: its root OUTSIDE /home, and not one ACL anywhere under /home/<me>.

    `<cells>/<slug>/{project,sock}` are owned by `me`; the cell user gets walk-through (`--x`) on
    the cell root and the socket directory, and rwX on the project folder alone. `seccomp.json`
    is installed there root-owned (0644, behind the root's walk-through ACL); cct rewrites it at
    launch only when the profile changes, and `cct-enter` then refuses until this runs again.
    The human-facing `<agent root>/<org>/<project>` becomes a symlink to the project: made here when
    absent, never over a real folder (that is the data move, which is the operator's, not this
    script's).
    """
    q = shlex.quote
    cells = os.path.dirname(cell.root)
    link = q(cell.link)
    elsewhere = q(f"cct: {cell.link} is a symlink to somewhere else; refusing")
    real = q(
        f"cct: {cell.link} is a real folder: move its contents to {cell.project} first (see the"
        " migration note), then re-run"
    )
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = "from cct.containerrunner import seccomp_text; print(seccomp_text(), end='')"
    return [
        (
            f"make the cell root {cell.root} OUTSIDE /home (owned by {me}); {user} may only walk "
            "through it and its socket directory",
            f"sudo install -d -m 0755 -o root -g root {q(cells)} && "
            f'sudo install -d -m 0700 -o {me} -g "$(id -gn)" {q(cell.root)} {q(cell.project)} '
            f"{q(cell.sock)} && sudo setfacl -m u:{user}:x {q(cell.root)} {q(cell.sock)}",
        ),
        (
            "write the cell's seccomp profile as a root-owned file (cct-enter requires it)",
            f"s=$(PYTHONPATH={q(repo)} {q(sys.executable)} -c {q(text)})\n"
            "printf '%s\\n' \"$s\" | sudo install -m 0644 -o root -g root /dev/stdin "
            f"{q(os.path.join(cell.root, 'seccomp.json'))}",
        ),
        (
            f"let {user} work in the project folder (and only there), and {me} read its home",
            f"sudo setfacl -R -m u:{user}:rwX -m d:u:{user}:rwX "
            f"-m u:{me}:rwX -m d:u:{me}:rwX {q(cell.project)} && "
            f"sudo setfacl -m u:{me}:rX {home_of(user)}",
        ),
        (
            f"link {cell.link} to the project folder (never over a real folder)",
            f'if [ -L {link} ]; then [ "$(readlink {link})" = {q(cell.project)} ] || '
            f"{{ echo {elsewhere} >&2; exit 1; }}; "
            f"elif [ -e {link} ]; then echo {real} >&2; exit 1; "
            f"else ln -s {q(cell.project)} {link}; fi",
        ),
    ]


_ETC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "etc")

# Where the built org-agent images are published for reuse between cells: a root-owned,
# cell-READ-only archive OUTSIDE /home (a sibling of the cells root). The provisioning
# script itself creates it (`sudo install -d`), so no new system user or sudoers line is
# needed for the LOAD side. Per image content key (`toolscatalog.image_key`) lives one
# root-owned directory `cct-org-agent-<key>/` with `image.oci` (an oci-archive) and
# `image.meta` (`tar=<sha256>` + `digest=<manifest digest>`), both 0644 — swapped in whole
# by the builder leg below (one `mv`), never written a file at a time.
IMAGE_ARCHIVE_ROOT = "/srv/cct-org-images"

# The one identity allowed to PUBLISH the shared archive: a dedicated system user with its
# own rootless store (NOT a cell user — a cell must never write what another cell loads, and
# a compromised cell must not be able to poison a later cell's image). Creating it and its
# sudoers line is a deploy step for the operator: the code only DETECTS
# it and emits the publish half of the image step when found. Until it is deployed, no
# archive can exist and every cell builds its own image, exactly as before; the report says
# so once. The publish itself is ONE root-owned script (etc/imgbuild/cct-image-publish in the
# repo, installed as IMG_BUILDER_SCRIPT): the builder leg runs exactly `sudo -u cct-imgbuild
# <script> <16-hex key>` — the one and only builder-uid command shape the sudoers line has
# to authorize (everything else in the leg is plain root sudo, like every other step).
IMG_BUILDER = "cct-imgbuild"
IMG_BUILDER_SUDOERS = "/etc/sudoers.d/cct-imgbuild"
IMG_BUILDER_SCRIPT = "/usr/local/libexec/cct-image-publish"
IMG_BUILDER_STAGE = "/var/lib/cct-imgbuild"  # its home; <it>/publish/<key> holds the inputs


def _builder_script_ok(env: Env) -> bool:
    """The publish wrapper is installed root-owned, a plain executable, no g/w write."""
    owner = (env.out(["stat", "-c", "%u", IMG_BUILDER_SCRIPT]) or "").strip()
    mode = (env.out(["stat", "-c", "%a", IMG_BUILDER_SCRIPT]) or "").strip()
    kind = (env.out(["stat", "-c", "%F", IMG_BUILDER_SCRIPT]) or "").strip()
    return owner == "0" and mode in ("755", "555") and kind == "regular file"


def _builder_script_current(env: Env) -> bool:
    """The installed publish wrapper is the one of this cct, byte for byte.

    An older one ignores a build argument it does not know, and would publish an image without it
    under the right key: every later provisioning would load that image again.
    """
    want = _read(os.path.join(_ETC_DIR, "imgbuild", "cct-image-publish"))
    return want is not None and env.read(IMG_BUILDER_SCRIPT) == want


def _img_builder(env: Env) -> Check:
    """The builder probe: deployed, half-deployed, or absent (each cell then builds its own)."""
    have = {
        "user": bool(env.out(["getent", "passwd", IMG_BUILDER])),
        "sudoers line": env.exists(IMG_BUILDER_SUDOERS),
        f"publish script {IMG_BUILDER_SCRIPT}": _builder_script_ok(env),
    }
    if all(have.values()) and not _builder_script_current(env):
        why = f"{IMG_BUILDER_SCRIPT} is outdated: reinstall; cells build locally"
        return Check("img builder", "warn", why)
    if all(have.values()):
        return Check("img builder", "ok", f"{IMG_BUILDER} (shared image builds active)")
    if any(have.values()):
        missing = "; no ".join(n for n, ok in have.items() if not ok)
        return Check("img builder", "warn", f"half-deployed (no {missing}); cells build locally")
    return Check("img builder", "ok", "not deployed (each cell builds its own image)")


def _builder_absent(checks: list[Check]) -> bool:
    """True when the builder probe says 'not deployed' (the report's one-time note)."""
    c = next((c for c in checks if c.name == "img builder"), None)
    return c is not None and "not deployed" in c.detail


def _builder_on(checks: list[Check]) -> bool:
    """True when the probe found the builder fully deployed (the publish half is emitted)."""
    c = next((c for c in checks if c.name == "img builder"), None)
    return c is not None and c.status == "ok" and "active" in c.detail


def _org_agent_files() -> dict[str, bytes]:
    """`etc/org-agent/*` as `{name: bytes}`: the whole input of the image build.

    The reuse key is hashed from exactly these files plus the tools row
    (`toolscatalog.image_key`), so a key can never drift from what the build reads. Every
    entry must be a plain file, exactly what the step copies into the build context: a
    symlink or a subdirectory would make the key and the build context disagree, so it is
    refused loudly instead of skipped. The one exception is `__pycache__`: bytecode litter
    from importing a module in the tree is never build input, and one stray import must
    not brick provisioning.
    """
    out: dict[str, bytes] = {}
    d = os.path.join(_ETC_DIR, "org-agent")
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for n in names:
        if n == "__pycache__":  # bytecode litter from importing a module in the tree; never
            continue  # build input, and refusing on it would brick provisioning for litter
        p = os.path.join(d, n)
        if os.path.islink(p) or not os.path.isfile(p):
            raise CctError(
                f"cct org provision-runner: {p} is not a plain file (the image build copies "
                "exactly the plain files in etc/org-agent); fix the tree",
                EXIT_BLOCKED,
            )
        with open(p, "rb") as fh:
            out[n] = fh.read()
    return out


# The image step as shell. CELLS ONLY LOAD: the shared archive is published by the builder
# identity alone (IMG_BUILDER, its own rootless store; a cell can never write what another
# cell loads), and only when the probe found the builder deployed — until then no archive can
# exist, the step is exactly today's local build, and the report says so once. Every check
# around the shared archive fails CLOSED (fall through to a local build): the archive root,
# the key dir and both files must be plain ROOT-owned entries with no group/world write bit,
# the archive's sha256 must match the manifest, and the digest of the LOADED image must equal
# the recorded one (oci-archive keeps the manifest digest; docker-archive would rewrite it) —
# so a poisoned, partial or swapped archive is rmi'd, never run, and even a same-path swap
# after the checks can only deliver an image the digest comparison refuses. The builder saves
# BY IMAGE ID, never by tag (a tag can be re-pointed), into its OWN staging dir under its home
# (an operator-owned temp dir is not writable by another uid); root installs the pair and
# swaps the whole dir in with one mv. A failed publish or builder is a warning only.
_IMAGE_STEP_TEMPLATE = r"""d=$(mktemp -d) && for p in @ETC@/org-agent/*; do
  case "$p" in */__pycache__) continue;; esac  # bytecode litter: never build input
  [ -f "$p" ] && [ ! -L "$p" ] || {  # the key's own rule: plain files only, no more
    echo "cct: refusing to copy $p into the image context: etc/org-agent must hold " \
      "only plain files; fix the tree and re-run" >&2
    rm -rf $d
    exit 1
  }
  cp "$p" "$d"
done && chmod -R a+rX $d
key=@KEY@
imgd=@ROOT@/cct-org-agent-$key
uimg() { sudo -u @USER@ env XDG_RUNTIME_DIR=/run/user/$(id -u @USER@) "$@"; }
cct_img_load() {
  for e in "@ROOT@" "$imgd"; do
    [ -d "$e" ] && [ ! -L "$e" ] || return 1
    [ "$(stat -c %u "$e" 2>/dev/null)" = 0 ] || return 1
    case $(stat -c %A "$e" 2>/dev/null) in ?????w*|????????w*|"") return 1;; esac
  done
  for f in "$imgd/image.oci" "$imgd/image.meta"; do
    [ -f "$f" ] && [ ! -L "$f" ] || return 1
    [ "$(stat -c %u "$f" 2>/dev/null)" = 0 ] || return 1
    case $(stat -c %A "$f" 2>/dev/null) in ?????w*|????????w*|"") return 1;; esac
  done
  tar_sha=$(sed -n 's/^tar=\([0-9a-f]\{64\}\)$/\1/p' "$imgd/image.meta" | head -n 1)
  img_digest=$(sed -n 's/^digest=\(sha256:[0-9a-f]\{64\}\)$/\1/p' "$imgd/image.meta" | head -n 1)
  img_id=$(sed -n 's/^id=\(sha256:[0-9a-f]\{64\}\)$/\1/p' "$imgd/image.meta" | head -n 1)
  [ -n "$tar_sha" ] && [ -n "$img_digest" ] && [ -n "$img_id" ] || return 1
  echo "$tar_sha  $imgd/image.oci" | sha256sum -c --status 2>/dev/null || return 1
  uimg podman load -i "$imgd/image.oci" || return 1
  # verify BY THE RECORDED IMAGE ID, never by a tag: the archive is saved by ID, so it loads
  # UNTAGGED — a tag the archive does not carry (or a tag still on an older local build)
  # would refuse a perfectly good image and rmis the wrong one
  got=$(uimg podman image inspect --format '{{.Digest}}' "$img_id" 2>/dev/null) || got=
  [ "$got" = "$img_digest" ] || {
    uimg podman rmi -f "$img_id" >/dev/null 2>&1 || true
    return 1
  }
  uimg podman tag "$img_id" cct-org-agent || return 1  # the runner's reference, after the check
  return 0
}
ok=0
cct_img_load && ok=1
@BUILDER@rc=0
if [ "$ok" != 1 ]; then  # no verified shared image: this cell builds its own
  @BUILD@ || rc=$?
fi
rm -rf $d
[ $rc = 0 ] || exit $rc  # its own line: `set -e` ignores a failure inside an `&&` list@RECORD@"""

# The builder half (in place of @BUILDER@, only when the probe found it deployed): build once
# as the builder, publish for every cell, retry the load. Root NEVER OPENS a builder-owned
# path: the two published files are read AS THE BUILDER and only root's own copies are
# installed, so a builder that swaps a checked path for a symlink mid-flight can only ever
# deliver what the builder itself can read (a root-only file cannot reach the archive, with
# no check-then-use window at all). The plain/owner checks stay as a sanity step; the
# builder-uid commands are exactly the shapes the proposed sudoers lines pin.
_BUILDER_BLOCK = r"""if [ "$ok" != 1 ]; then
  # the builder-uid commands are exactly the sudoers shapes (publish + the two cat reads)
  bd=$(getent passwd @BUILDER@ | cut -d: -f 6)
  w=$bd/.cct-img-publish/$key
  s=@STAGE@/publish/$key
  printf '%s' @ARGS@ > $d/cct-image-args
  if sudo install -d -o root -g root -m 0755 @STAGE@/publish \
     && sudo rm -rf "$s" \
     && sudo install -d -o root -g root -m 0755 "$s" \
     && sudo install -o root -g root -m 0644 -- $d/* "$s"/ \
     && sudo -u @BUILDER@ @SCRIPT@ "$key"; then
    # a sanity pre-check of the builder-owned output (plain, not a symlink, builder-owned);
    # the race-free guarantee is the builder-side read below, not this check
    bu=$(id -u @BUILDER@)
    pd=$bd/.cct-img-publish
    if [ "$(sudo stat -c %u "$bd" 2>/dev/null)" = "$bu" ] && sudo test -d "$bd" \
       && sudo test ! -L "$bd" \
       && [ "$(sudo stat -c %u "$pd" 2>/dev/null)" = "$bu" ] && sudo test -d "$pd" \
       && sudo test ! -L "$pd" \
       && [ "$(sudo stat -c %u "$w" 2>/dev/null)" = "$bu" ] && sudo test -d "$w" \
       && sudo test ! -L "$w" \
       && [ "$(sudo stat -c %u "$w/image.oci" 2>/dev/null)" = "$bu" ] \
       && sudo test -f "$w/image.oci" && sudo test ! -L "$w/image.oci" \
       && [ "$(sudo stat -c %u "$w/image.meta" 2>/dev/null)" = "$bu" ] \
       && sudo test -f "$w/image.meta" && sudo test ! -L "$w/image.meta"; then
      t="@ROOT@/.stage-$key.$$"
      sudo rm -rf "$t"
      if sudo install -d -o root -g root -m 0755 @ROOT@ \
         && sudo install -d -o root -g root -m 0755 "$t" \
         && sudo -u @BUILDER@ /usr/bin/cat "$w/image.oci" \
            | sudo install -o root -g root -m 0644 /dev/stdin "$t/image.oci" \
         && sudo -u @BUILDER@ /usr/bin/cat "$w/image.meta" \
            | sudo install -o root -g root -m 0644 /dev/stdin "$t/image.meta" \
         && { sudo rm -rf "$imgd"; sudo mv -T "$t" "$imgd"; }; then
        cct_img_load && ok=1
      else
        sudo rm -rf "$t" 2>/dev/null || true
        echo 'cct: publishing the shared image failed; this cell builds its own' >&2
      fi
    else
      echo 'cct: the builder output failed the root checks; this cell builds its own' >&2
    fi
  else
    echo 'cct: the shared image builder failed; this cell builds its own' >&2
  fi
  sudo rm -rf "$s" "$w" 2>/dev/null || true
fi
"""


def _builder_args_file(tools: list[str]) -> str:
    """The `cct-image-args` content the leg stages next to the build context.

    The publish wrapper's whole parameterisation: the tools row's build args plus the
    `cct.tools` label — exactly the values `image_key` hashed the key from, so the archive
    published under a key is the image that key describes.
    """
    lines = [f"{k}={v}\n" for k, v in toolscatalog.build_args(tools).items()]
    lines.append(f"CCT_TOOLS_LABEL={toolscatalog.tools_hash(tools)}\n")
    return "".join(lines)


def _image_step(
    user: str, tools: list[str], record: str, names: str, *, builder: bool = False
) -> tuple[str, str]:
    """The image step: load the published build for this content key, else build locally.

    `builder`: emit the publish-as-cct-imgbuild half (only when the probe found it deployed).
    """
    key = toolscatalog.image_key(tools, _org_agent_files())
    block = (
        _BUILDER_BLOCK.replace("@BUILDER@", IMG_BUILDER)
        .replace("@STAGE@", IMG_BUILDER_STAGE)
        .replace("@SCRIPT@", IMG_BUILDER_SCRIPT)
        .replace("@ROOT@", IMAGE_ARCHIVE_ROOT)
        .replace("@ARGS@", shlex.quote(_builder_args_file(tools)))
        if builder
        else ""
    )
    cmd = (
        _IMAGE_STEP_TEMPLATE.replace("@ETC@", _ETC_DIR)
        .replace("@ROOT@", IMAGE_ARCHIVE_ROOT)
        .replace("@KEY@", key)
        .replace("@USER@", user)
        .replace("@BUILDER@", block)
        .replace("@BUILD@", toolscatalog.build_command(user, tools))
        .replace("@RECORD@", record)
    )
    title = (
        f"build the org image as {user} (opencode + node"
        + (f" + tools {names}" if names else "")
        + f"; reuse the verified archive for key {key} if one is published"
        + (f", or build and publish it once as {IMG_BUILDER}" if builder else "")
        + "; re-run after a cct upgrade or a tools= change)"
    )
    return title, cmd


_PLAIN_PATH = re.compile(r"/[A-Za-z0-9._/-]+")


def _refuse_odd_paths(cfg: Config, folder: str) -> None:
    """REFUSE to print steps (run with sudo) for a path that is not plain and absolute.

    Any agent of this user can edit both settings in the profile. Every step quotes its paths too.
    """
    for key, path in (
        ("CCT_ROOT", cfg.agent_root),
        ("CCT_DIR", cfg.cct_dir),
        ("the org folder", os.path.join(cfg.agent_root, folder)),
    ):
        if not _PLAIN_PATH.fullmatch(path) or ".." in path.split("/"):
            raise CctError(
                f"cct org provision-runner: {key}: {path!r} is not a plain absolute path"
                " (letters, digits, . _ - /); nothing printed",
                EXIT_BLOCKED,
            )


def _refuse_dev_tree(cfg: Config) -> None:
    """REFUSE to emit the image-build step from anywhere but the deployed tree (Fable SHOULD 6).

    The step copies `etc/org-agent`'s plain files from the tree that ran this verb and builds
    it as the cell user, with network. From a dev worktree that is unreviewed code in a
    root-adjacent build, so
    the operator must run the verb from the deployed `<agent root>/cct/cct-prod`.
    """
    deployed = os.path.realpath(os.path.join(cfg.agent_root, "cct", "cct-prod"))
    if not os.path.realpath(_ETC_DIR).startswith(deployed + os.sep):
        raise CctError(
            f"cct org provision-runner: refusing to emit the image-build step from {_ETC_DIR}: "
            f"it is not the deployed tree ({deployed}). Run the deployed cct "
            "(`cd " + deployed + " && bin/cct ...`).",
            EXIT_BLOCKED,
        )


def _steps(
    org: str,
    orgdir: str,
    start: int,
    todo: set[str],
    me: str,
    uid: int = 0,
    sockdir: str = "",
    *,
    skip_mistral: bool = False,
    cell: isolation.CellPaths | None = None,
    tools: list[str] | None = None,
    stamp: str = "",
    builder: bool = False,
    deny: tuple[str, ...] = (),
) -> list[tuple[str, str]]:
    user = user_of(org)
    tools = tools or []
    steps: list[tuple[str, str]] = []
    pkgs = "podman uidmap crun passt aardvark-dns acl"
    if todo & {"podman", "newuidmap", "newgidmap", "crun"}:
        steps.append(("install the container tools", f"sudo apt-get install -y {pkgs}"))
    if "org user" in todo:
        fixed_uid = f"-u {uid} " if uid else ""
        steps.append(
            (
                f"create the org user (no login shell, own home, own subuid range {start})",
                f"id -u {user} >/dev/null 2>&1 || "  # re-running the script must not fail here
                f'sudo useradd --create-home --shell /usr/sbin/nologin --comment "cct org {org}" '
                f"-K SUB_UID_COUNT=0 -K SUB_GID_COUNT=0 {fixed_uid}{user}",
            )
        )
    if "org user uid" in todo and uid:
        steps.append(
            (
                f"move the org user off a uid that running processes use (to {uid})",
                f'[ "$(id -u {user})" = {uid} ] || '
                f"{{ sudo loginctl terminate-user {user} || true; sudo usermod -u {uid} {user}; }}",
            )
        )
    if "cell groups" in todo:
        steps.append(
            (
                f"take {user} out of every privileged group ({', '.join(BAD_GROUPS)})",
                f"for g in {' '.join(BAD_GROUPS)}; do id -nG {user} | grep -qw $g && "
                f"sudo gpasswd -d {user} $g; done || true",
            )
        )
    if "subuid range" in todo:
        end = start + SUBID_SIZE - 1
        drop = (
            f"sudo usermod --del-subuids 0-4294967295 --del-subgids 0-4294967295 {user} && "
            if "subuid overlap" in todo
            else f"grep -q '^{user}:' /etc/subuid || "  # already has its range: nothing to add
        )
        steps.append(
            (
                "give it a private subuid/subgid range",
                f"{drop}sudo usermod --add-subuids {start}-{end} "
                f"--add-subgids {start}-{end} {user}",
            )
        )
    if "linger" in todo:
        steps.append(("let its containers outlive logins", f"sudo loginctl enable-linger {user}"))
    if "cgroup delegation" in todo:
        d = "/etc/systemd/system/user@.service.d"
        steps.append(
            (
                "delegate cgroup controllers to user managers (limits for rootless containers)",
                f"sudo mkdir -p {d} && printf '[Service]\\nDelegate=cpu cpuset io memory pids\\n' "
                f"| sudo tee {d}/cct-delegate.conf >/dev/null && sudo systemctl daemon-reload",
            )
        )
    steps += _cell_steps(user, cell, me) if cell else _folder_steps(user, orgdir, me)
    steps += _deny_steps(user, orgdir, cell, deny)
    steps.append(_audio_step(user))
    if "cct-enter" in todo:
        src = _lockdown_src()
        pre = f"sudo install -o root -g root -m 0755 {src} {LOCKDOWN_HELPER} && " if src else ""
        steps.append(
            (
                f"install the root-owned hop script {ENTER}"
                + (f" + the devices-lockdown helper {LOCKDOWN_HELPER}" if src else ""),
                f"{pre}sudo install -o root -g root -m 0755 /dev/stdin {ENTER} <<'EOF'\n"
                f"{_ENTER_SCRIPT}EOF",
            )
        )
    if "sudoers" in todo:
        line = shlex.quote(f"{me} ALL=({user}) NOPASSWD: {ENTER}")
        live = f"/etc/sudoers.d/cct-org-{org}"
        steps.append(
            (
                f"allow {me} one hop DOWN to {user}, only to cct-enter (never to root)",
                # a line that does not parse must never be live (sudo can refuse to run at all):
                # built and checked in a root-only dir on the same disk, then moved in, in one step
                "sd=$(sudo mktemp -d /etc/.cct-sudoers.XXXXXX)\n"
                f"if printf '%s\\n' {line} | sudo tee \"$sd/new\" >/dev/null \\\n"
                '  && sudo chmod 0440 "$sd/new" && sudo visudo -cf "$sd/new" \\\n'
                f'  && sudo mv -T "$sd/new" {live}; then\n'
                '  sudo rm -rf "$sd"\n'
                "else\n"
                '  sudo rm -rf "$sd"\n'
                f"  echo 'cct: the sudoers line was refused; {live} is unchanged' >&2\n"
                "  exit 1\n"
                "fi",
            )
        )
    if sockdir and not cell:  # a fleet cell's socket directory is made in `_cell_steps`
        chain = [*_blocked_ancestors(os.path.join(sockdir, "x")), sockdir]
        steps.append(
            (
                f"make the egress socket directory (ours, outside the org folder) and let {user} "
                "walk to it: traverse only, nothing else",
                f"mkdir -p -m 700 {shlex.quote(sockdir)} && setfacl -m u:{user}:x "
                + " ".join(map(shlex.quote, chain)),
            )
        )
    if not skip_mistral:  # a sandbox org gets ITS secrets from sandboxmodel.provision_steps only
        steps.append(
            (
                f"store the provider key as a podman secret of {user} (the value never prints)",
                # rm then create, not `create --replace`: errors on a user's empty secret store
                f"sudo -u {user} env XDG_RUNTIME_DIR=/run/user/$(id -u {user}) podman secret rm "
                f"mistral_key 2>/dev/null || true; "
                f"{secret_get(key_secret())} | sudo -u {user} env "
                f"XDG_RUNTIME_DIR=/run/user/$(id -u {user}) podman secret create mistral_key -",
            )
        )
    names_ = toolscatalog.stamp_text(tools)
    # the stamp is written only when the image step succeeded (it exits first), for a load from the
    # archive as much as for a fresh build; `cct org isolation` compares it with `tools=`
    # to say "image stale: rebuild". Tools come from the catalog, never free text.
    record = (
        f"\nmkdir -p {shlex.quote(os.path.dirname(stamp))}\nprintf '%s\\n' "
        f"{shlex.quote(names_)} > {shlex.quote(stamp)}"
        if stamp
        else ""
    )
    steps.append(_image_step(user, tools, record, names_, builder=builder))
    return steps


def plan(
    org: str,
    orgdir: str,
    checks: list[Check],
    me: str,
    start: int,
    uid: int = 0,
    sockdir: str = "",
    *,
    skip_mistral: bool = False,
    cell: isolation.CellPaths | None = None,
    tools: list[str] | None = None,
    stamp: str = "",
    deny: tuple[str, ...] = (),
) -> list[tuple[str, str]]:
    """The (title, shell) steps still needed given the probe `checks`.

    `cell` marks a FLEET cell: its project, socket directory and profile live under
    `/srv/cct-cells/<slug>`, ACL'd for the cell user there ONLY (`_cell_steps`); the script sets no
    ACL anywhere under /home/<operator>. Without it (a whole-org cell) `orgdir` is the org folder.

    `skip_mistral`: a sandbox org (`CCT_SANDBOX_ORGS`) has no use for the generic Mistral
    provider key -- it gets exactly the secrets its sandbox mode needs from
    `sandboxmodel.provision_steps`, called separately by every caller of `plan`.
    """
    todo = {c.name for c in checks if c.status == "todo"}
    if any(c.name == "subuid range" and "overlapping" in c.detail for c in checks):
        todo.add("subuid overlap")
    return _steps(
        org,
        orgdir,
        start,
        todo,
        me,
        uid,
        sockdir,
        skip_mistral=skip_mistral,
        cell=cell,
        tools=tools,
        stamp=stamp,
        builder=_builder_on(checks),
        deny=deny,
    )


def _sockdir(cfg: Config, org: str, fleet: str = "") -> str:
    from . import egressbroker

    return egressbroker.sock_dir(cfg, org, fleet)


def _acl_paths(
    orgdir: str,
    cell: isolation.CellPaths | None,
    sockdir: str,
    user: str,
    deny: tuple[str, ...] = (),
) -> list[str]:
    """EVERY path the provisioning steps put an ACL entry on (for the cell user or the operator)."""
    if cell:
        paths = [cell.root, cell.sock, cell.project]
    else:
        paths = [*_traverse_chain(orgdir), orgdir]
        if sockdir:
            paths += [*_blocked_ancestors(os.path.join(sockdir, "x")), sockdir]
    paths += [home_of(user), *_deny_paths(orgdir, cell, deny)]
    return list(dict.fromkeys(paths))


def teardown_steps(
    org: str,
    orgdir: str,
    me: str,
    sockdir: str = "",
    cell: isolation.CellPaths | None = None,
    deny: tuple[str, ...] = (),
) -> list[tuple[str, str]]:
    """The steps that REMOVE a cell: every ACL entry provisioning added, THEN the user.

    The ACL entries go first and on every path (`_acl_paths`): an entry names a uid, and a
    deleted user's uid is reused (60001 was, and inherited a stale entry on /home/<operator>).
    The user's home and the cell folders are left in place (no deletes: those are the operator's).
    """
    user = user_of(org)
    clear = []
    work = cell.project if cell else orgdir  # where the operator got an entry too (and home)
    for d in _acl_paths(orgdir, cell, sockdir, user, deny):
        mine = d in (work, home_of(user))
        spec = f"u:{user},d:u:{user}" + (f",u:{me},d:u:{me}" if mine else "")
        q = shlex.quote(d)
        clear.append(f"[ ! -e {q} ] || sudo setfacl {'-R ' if d == work else ''}-x {spec} {q}")
    # A `root=on` cell may have chowned project files to one of its subuids (or planted setuid
    # bits): they are foreign to the operator. `podman unshare` as the cell user maps its root to
    # itself, so chown -R 0:0 there gives them back to the cell uid (the project's owner).
    give_back = (
        [
            (
                f"give files {user} made foreign inside the project back to {user}",
                f"[ ! -d {cell.project} ] || sudo -u {user} env -C / "
                f"XDG_RUNTIME_DIR=/run/user/$(id -u {user}) podman unshare chown -R 0:0 "
                f"{cell.project} || true",
            ),
            _root_marker_step(cell, False),  # the user is going: so is its root marker
        ]
        if cell
        else []
    )
    return [
        *give_back,
        (f"remove every ACL entry {user} and {me} were given for this cell", "\n".join(clear)),
        (
            f"stop {user}'s session and remove the user (its home stays)",
            f"sudo loginctl disable-linger {user} || true; sudo loginctl terminate-user {user} "
            f"|| true; sudo rm -f /etc/sudoers.d/cct-org-{org}; sudo userdel {user}",
        ),
    ]


def _plan_steps(
    cfg: Config,
    org: str,
    fleet: str,
    folder: str,
    slug: str,
    checks: list[Check],
    me: str,
    start: int,
    env: Env,
) -> list[tuple[str, str]]:
    """Every step for `org` (or its `fleet` cell): a fleet cell is laid out at its cell root."""
    _refuse_odd_paths(cfg, folder)
    _refuse_dev_tree(cfg)
    cell = isolation.cell_paths(cfg, org, fleet) if fleet else None
    own = cell.project if cell else os.path.join(cfg.agent_root, folder)
    deny = deny_list(cfg.env.get("CCT_RUNNER_DENY_PATHS", ""))
    eff = isolation.effective_sandbox(cfg, org, fleet)
    steps = plan(
        slug,
        own,
        checks,
        me,
        start,
        pick_uid(env),
        _sockdir(cfg, org, fleet),
        skip_mistral=sandboxmodel.cell_applies(cfg, org, fleet),
        cell=cell,
        tools=isolation.image_tools(eff),
        stamp=isolation.image_stamp_path(cfg, org, fleet),
        deny=_with_disks(own, cell, deny, env),
    )
    if eff["browser"] != "off":  # before the image step, the last one of `plan`
        steps[-1:-1] = cellbrowser.provision_steps(user_of(slug))
    if cell:
        steps += [_root_marker_step(cell, bool(eff["root"]))]
    return steps + sandboxmodel.provision_steps(cfg, org, user_of(slug), fleet)


def _root_marker_step(cell: isolation.CellPaths, root: bool) -> tuple[str, str]:
    """The human-run step that makes (or removes) `<cell root>/root`, the marker `cct-enter` needs.

    The file is ROOT-owned: the operator's own agents cannot create one, so a root container can
    only be made for a cell the human provisioned as `root=on` (re-run provisioning after
    changing `root=`).
    """
    m = shlex.quote(os.path.join(cell.root, "root"))
    if root:
        return (
            "mark the cell as root=on for cct-enter (a root-owned file)",
            f"sudo install -m 0644 -o root -g root /dev/null {m}",
        )
    return ("clear the root=on marker (root=off)", f"sudo rm -f {m}")


def script(org: str, steps: list[tuple[str, str]], fleet: str = "", *, probe: bool = True) -> str:
    """The steps as one `set -eu` shell script that ends by re-probing the host."""
    org_arg = f"{org} --fleet {fleet}" if fleet else org
    lines = [
        "#!/bin/sh",
        f"# container runner for org '{org}', from `cct org provision-runner {org_arg} --script`.",
        "# Run ONCE as the operator (it uses sudo); safe to re-run. cct itself never runs sudo.",
        "set -eu",
        "cd /  # sudo -u keeps this cwd and the cell user cannot enter your home",
    ]
    for i, (title, cmd) in enumerate(steps, 1):
        lines += ["", "echo " + shlex.quote(f"== {i}/{len(steps)}: {title}"), cmd]
    if probe:
        lines += ["", "echo '== done: probing'", f"cct org provision-runner {org_arg} --probe"]
    return "\n".join(lines) + "\n"


def _teardown(
    cfg: Config, org: str, fleet: str, folder: str, slug: str, me: str, deny: tuple[str, ...]
) -> str:
    """The teardown script of `org` (or its `fleet` cell)."""
    _refuse_odd_paths(cfg, folder)
    cell = isolation.cell_paths(cfg, org, fleet) if fleet else None
    orgdir = cell.project if cell else os.path.join(cfg.agent_root, folder)
    steps = teardown_steps(slug, orgdir, me, _sockdir(cfg, org, fleet), cell, deny)
    return script(org, steps, fleet, probe=False)


def run(cfg: Config, argv: list[str], out: TextIO, env: Env | None = None, me: str = "") -> int:
    """`cct org provision-runner <org> [--probe|--script]`: the probe report, then the steps to run.

    `--script` prints ONE runnable shell script instead (no report): the steps still needed, in
    order, `set -eu`, ending in the probe. A human runs it once per new org:
    `cct org provision-runner <org> --script > p.sh && sh p.sh`. Re-running it is safe (each
    step is idempotent) and only the steps the host still lacks are in it.
    """
    probe_only = "--probe" in argv
    as_script = "--script" in argv
    do_teardown = "--teardown" in argv
    usage_msg = (
        "cct: usage: cct org provision-runner <org> [--fleet <fleet>] "
        "[--probe | --script | --teardown]"
    )
    fleet = ""
    if "--fleet" in argv:  # a fleet's own cell: its own user, container and broker
        i = argv.index("--fleet")
        if i + 1 >= len(argv):
            raise usage(usage_msg)
        fleet = argv[i + 1]
        argv = [*argv[:i], *argv[i + 2 :]]
    rest = [a for a in argv if a not in ("--probe", "--script", "--teardown")]
    if len(rest) != 1 or [probe_only, as_script, do_teardown].count(True) > 1:
        raise usage(usage_msg)
    org = orgs.resolve_org(cfg, rest[0]) or rest[0]
    folder = orgs.folder_of(cfg, org) or names.slug(org)
    slug = isolation.cell_name(cfg, org, fleet)
    if not _NAME.fullmatch(slug):
        raise usage(f"cct org provision-runner: '{org}' does not make a Linux user name")
    env = env or Env()
    me = me or (os.environ.get("USER") or getpass.getuser())
    deny = deny_list(cfg.env.get("CCT_RUNNER_DENY_PATHS", ""))
    cell = isolation.cell_paths(cfg, org, fleet) if fleet else None
    own = cell.project if cell else os.path.join(cfg.agent_root, folder)
    deny = _with_disks(own, cell, deny, env)
    checks = probe(slug, env, tuple(_deny_paths(own, cell, deny)))
    if do_teardown:
        print(_teardown(cfg, org, fleet, folder, slug, me, deny), file=out, end="")
        return 0
    if as_script:
        _, start = _subid(env, user_of(slug))
        steps = _plan_steps(cfg, org, fleet, folder, slug, checks, me, start, env)
        if _builder_absent(checks):
            print(  # stderr: stdout is the script, often piped to a file
                "cct: note: no shared image builder on this host, so every new cell builds "
                "its own image; deploy cct-imgbuild (docs/ISOLATION.md) to share builds.",
                file=sys.stderr,
            )
        print(script(org, steps, fleet), file=out, end="")
        return 0
    where = f"org '{org}'" + (f" fleet '{fleet}'" if fleet else "")
    print(f"container runner for {where} (user {user_of(slug)}) on this host:", file=out)
    for c in checks:
        print(f"  {c.status.upper():5} {c.name}: {c.detail}", file=out)
    if _builder_absent(checks):
        print(
            "note: no shared image builder on this host, so every new cell builds its own "
            "image; deploy cct-imgbuild (docs/ISOLATION.md, the reuse PR) to share builds "
            "between cells.",
            file=out,
        )
    if probe_only:
        return 0
    todo = [c for c in checks if c.status == "todo"]
    _, start = _subid(env, user_of(slug))
    steps = _plan_steps(cfg, org, fleet, folder, slug, checks, me, start, env)
    print(file=out)
    print(
        f"{len(todo)} item(s) to do. Run these as {me} (cct never runs sudo), in order:", file=out
    )
    print(
        "\n# 0. start from / (sudo -u keeps your cwd; the cell user cannot enter /home)", file=out
    )
    print("cd /", file=out)
    for i, (title, cmd) in enumerate(steps, 1):
        print(f"\n# {i}. {title}\n{cmd}", file=out)
    print(
        "\n# then re-run `cct org provision-runner "
        + (f"{org} --fleet {fleet}" if fleet else org)
        + " --probe`: every line should say OK",
        file=out,
    )
    return 0
