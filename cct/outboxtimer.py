"""cct-31 — an optional systemd USER timer that drains an orphaned cross-host outbox.

Rows queued by `cct send` are normally delivered by the per-host retrier it spawns. If every
cct process is gone (reboot, kill) nothing drains them until the next cct call. This installs a
once-a-minute `cct outbox --revive` (a directory stat when nothing is queued, a retrier start
when something is), supervised by systemd, no daemon of ours. Opt-in: `cct outbox --timer on`.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import subprocess
from typing import TYPE_CHECKING

from . import privdirs
from .errors import usage
from .version import entry_argv, entry_path

if TYPE_CHECKING:
    from .config import Config

SERVICE = "cct-outbox.service"
TIMER = "cct-outbox.timer"


def unit_dir(cfg: Config) -> str:
    """The systemd user unit directory (XDG_CONFIG_HOME aware)."""
    base = cfg.env.get("XDG_CONFIG_HOME") or os.path.join(cfg.home, ".config")
    return os.path.join(base, "systemd", "user")


def _exe(cfg: Config) -> str:
    """The launcher the unit runs (the installed `cct`, not this checkout).

    PATH's `cct` with symlinks resolved, so `--timer on` from a dev worktree does not pin the
    unit to that worktree; this code's own launcher when there is none.
    """
    own = entry_path()
    found = shutil.which("cct", path=cfg.env.get("PATH") or os.defpath)
    if found:
        real = os.path.realpath(found)  # which() already proved it is an executable file
        if os.path.basename(real) == "cct":
            return real
    return own


def _unit_arg(text: str) -> str:
    """One systemd word: double-quoted, backslash and quote escaped, `%` doubled (specifier).

    A control character is a usage error: a line break would start a directive of its own.
    """
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise usage(f"cct: control character in {text!r}: refusing to write it to a unit file")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def unit_texts(cfg: Config) -> tuple[str, str]:
    """(service, timer) unit file texts."""
    exe = _exe(cfg)
    # this code's own launcher may be a `.pyz` without its executable bit
    run = entry_argv() if exe == entry_path() else [exe]
    exec_start = " ".join(_unit_arg(a) for a in run)
    env = f"Environment={_unit_arg('CCT_DIR=' + cfg.cct_dir)}\n" if cfg.env.get("CCT_DIR") else ""
    service = (
        "[Unit]\nDescription=cct: revive the cross-host outbox retrier\n\n"
        "[Service]\nType=oneshot\n"
        # --revive returns at once after starting a DETACHED retrier; the default
        # KillMode=control-group would kill it when this unit exits (M13).
        f"KillMode=process\n{env}ExecStart={exec_start} outbox --revive\n"
    )
    timer = (
        "[Unit]\nDescription=cct: revive the cross-host outbox every minute\n\n"
        "[Timer]\nOnBootSec=60\nOnUnitActiveSec=60\nAccuracySec=10\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return service, timer


def _systemctl(cfg: Config, *args: str) -> int:
    argv = [*shlex.split(cfg.env.get("CCT_SYSTEMCTL") or "systemctl"), "--user", *args]
    try:
        return subprocess.run(argv, capture_output=True, check=False, timeout=20).returncode
    except (OSError, subprocess.SubprocessError):
        return 1


systemctl = _systemctl  # the public name for sibling timers (cct digest)


def user(cfg: Config) -> str:
    """The login name linger is queried and enabled for."""
    return cfg.env.get("USER") or cfg.env.get("LOGNAME") or "$USER"


def linger(cfg: Config) -> bool | None:
    """Is user lingering on (the timer survives logout / starts at boot)? None = unknown."""
    argv = [
        *shlex.split(cfg.env.get("CCT_LOGINCTL") or "loginctl"),
        "show-user",
        user(cfg),
        "-p",
        "Linger",
        "--value",
    ]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode:
        return None
    return r.stdout.strip() == "yes"


def install(cfg: Config) -> int:
    """Write the units and enable the timer; 0 on success."""
    d = unit_dir(cfg)
    privdirs.makedirs(d)
    service, timer = unit_texts(cfg)
    for name, text in ((SERVICE, service), (TIMER, timer)):
        with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
            fh.write(text)
    if _systemctl(cfg, "daemon-reload") or _systemctl(cfg, "enable", "--now", TIMER):
        return 1
    return 0


def remove(cfg: Config) -> int:
    """Disable the timer and delete the units; 0 always (absent is fine)."""
    _systemctl(cfg, "disable", "--now", TIMER)
    d = unit_dir(cfg)
    for name in (SERVICE, TIMER):
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(d, name))
    _systemctl(cfg, "daemon-reload")
    return 0
