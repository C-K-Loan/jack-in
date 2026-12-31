"""Keep the default tmux server out of every service cgroup (2026-12-18 incident 2).

A tmux server started by a systemd SERVICE (the daemon's autorevive, a recover, a spawn) lives
in that service's cgroup. With KillMode=control-group a restart of that service kills the
server and every agent in it. So the FIRST start of a server (the only start that matters: a
running server is reused) goes through `systemd-run --user --scope --collect`, which moves the
server into a scope of its own. `cct doctor tmux-cgroup` reports where the server is now, for
a deploy precheck.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING, TextIO

from . import errlog, runner

if TYPE_CHECKING:
    from .config import Config
    from .tmuxctl import Tmux

PROC_ROOT = "/proc"  # a test points this at a fake tree
_SAFE_KILL_MODES = ("process", "none")  # only these leave a service's other processes alone


def _test_mode(cfg: Config) -> bool:
    """Test mode; a bare fake cfg with no such field counts as one (never probe the real host)."""
    return bool(getattr(cfg, "test_mode", True))


def _systemd_run(cfg: Config) -> str | None:
    """The systemd-run to use (test mode: only the named fake), or None."""
    if _test_mode(cfg):
        return cfg.env.get("CCT_TEST_SYSTEMD_RUN") or None
    return shutil.which("systemd-run", path=cfg.env.get("PATH"))


def start_prefix(cfg: Config, tmux: Tmux) -> list[str]:
    """Argv to put before a tmux command that may START the server: [] when it need not.

    [] when a server already answers (it is reused, wherever it lives). Otherwise a transient
    scope named `cct-tmux-<socket>-<epoch>`. No usable systemd-run: [] and a warning row in
    errors.jsonl (not in test mode: nothing real is probed there).
    """
    exe = _systemd_run(cfg)
    if _test_mode(cfg) and not exe:
        return []  # nothing real is probed in test mode: no tmux call, no warning
    if tmux.run("list-sessions").returncode == 0:
        return []
    if exe and runner.probe(cfg, exe):
        sock = "".join(c if c.isalnum() else "_" for c in cfg.tmux_socket or "default")
        unit = f"--unit=cct-tmux-{sock}-{int(time.time())}"
        return [exe, "--user", "--scope", "--quiet", "--collect", unit, "--"]
    if not _test_mode(cfg):
        errlog.note(
            cfg,
            "tmuxscope",
            "tmux server starts without its own scope",
            "systemd-run --user --scope is unusable here; the server may land in the caller's "
            "service cgroup and die with that service's restart",
            throttle_s=3600,
        )
    return []


def no_new_privs_prefix(cfg: Config) -> list[str]:
    """Argv that makes a server this client may START write no utmp/wtmp login records.

    tmux logs every pane as a login: the server execs its setgid utempter helper
    (group utmp) per pane, which appends USER_PROCESS/DEAD_PROCESS records to
    /var/log/wtmp — on a lab host the gate's test sockets grew that file to
    hundreds of MB in weeks and accounts-daemon burned a core re-parsing it.
    `setpriv --no-new-privs` (PR_SET_NO_NEW_PRIVS) is inherited by the server the
    wrapped client forks, so the helper cannot gain the utmp group and records
    nothing; a server that already answers is untouched (it keeps its own state).
    Measured on the lab host: 4-pane server lifecycle = 8 records without the
    prefix, 0 with it, and every pane feature (split, capture, buffers, clients)
    behaves identically. Only the calls that can START a server are wrapped (a
    spawn; the interactive and control-mode attaches, which auto-start one on a
    dead socket; the grid tile), so the steady-state monitor pays nothing.

    [] when CCT_TMUX_NO_NEW_PRIVS is off. setpriv (util-linux) missing: [] and a
    warning row in errors.jsonl outside test mode — the panes keep logging, the
    key is a no-op rather than a broken spawn.

    BLAST RADIUS (why agent hosts should prefer the patched tmux): the flag is
    inherited by EVERY process in every pane of a server started under it, so
    setuid/setgid helpers stop working in those panes — `sudo` (including the
    cells' `sudo -n -u cct-org-* cct-enter`), `newuidmap`/`newgidmap` (rootless
    podman), `fusermount3`. Never enable the key on a profile whose agents use
    sudo or cells; for those hosts a tmux built --disable-utempter via
    CCT_TMUX_BIN writes no records with no privilege fallout at all.
    """
    if not getattr(cfg, "tmux_no_new_privs", False):
        return []
    exe = shutil.which("setpriv", path=cfg.env.get("PATH"))
    if exe:
        return [exe, "--no-new-privs"]
    if not _test_mode(cfg):
        errlog.note(
            cfg,
            "tmuxscope",
            "CCT_TMUX_NO_NEW_PRIVS is set but setpriv is missing",
            "util-linux setpriv is not on PATH, so servers cct starts keep writing "
            "per-pane utmp/wtmp login records; install util-linux to silence this",
            throttle_s=3600,
        )
    return []


def _cgroup_path(pid: int) -> str | None:
    """The cgroup path of `pid` (the v2 `0::` line, else the first line); None if unreadable."""
    try:
        with open(os.path.join(PROC_ROOT, str(pid), "cgroup"), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    for ln in lines:
        if ln.startswith("0::"):
            return ln[3:]
    return lines[0].split(":", 2)[-1] if lines else None


def _kill_mode(unit: str) -> str:
    """KillMode of a service (user manager first, then the system one); unknown = the default."""
    exe = shutil.which("systemctl")
    for scope in (["--user"], []):
        if not exe:
            break
        try:
            r = subprocess.run(
                [exe, *scope, "show", "-p", "KillMode", "--value", unit],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    return "control-group"


def check(tmux: Tmux, out: TextIO | None = None) -> int:
    """`cct doctor tmux-cgroup`: rc 1 when the server dies with a service restart, else 0."""
    out = sys.stdout if out is None else out
    info = tmux.server_info()
    if info is None:
        print("tmux-cgroup: no tmux server running (nothing to protect)", file=out)
        return 0
    pid = info[0]
    path = _cgroup_path(pid)
    if path is None:
        print(f"tmux-cgroup: FAIL cannot read the cgroup of tmux server pid {pid}", file=out)
        return 1
    unit = path.rstrip("/").rsplit("/", 1)[-1]
    mode = _kill_mode(unit) if unit.endswith(".service") else "scope"
    if mode == "scope" or mode in _SAFE_KILL_MODES:
        print(f"tmux-cgroup: ok tmux server pid {pid} is in {path}", file=out)
        return 0
    print(
        f"tmux-cgroup: FAIL tmux server pid {pid} is inside {unit} (KillMode={mode}): "
        f"restarting {unit} kills the server and every agent ({path})",
        file=out,
    )
    return 1
