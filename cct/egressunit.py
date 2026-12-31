"""A managed systemd user unit per sandbox cell's egress broker (`cct org egress-unit`).

The broker (`cct org egress-serve`, cct/egressbroker.py) used to run three ways: detached by the
first container launch, hand-started, or from one hand-written unit. Only the unit restarts it.
This module generates ONE user unit per cell, `cct-egress-<cell_slug>.service`, so a cell's only
way out is supervised, logs to the journal, and survives a reboot (with lingering).

  cct org egress-unit <org> [--fleet F] [print|install|enable|disable|status|rm]

`print` (the default) and `status` touch nothing. `install`/`enable`/`disable`/`rm` are the
HUMAN's: an agent is refused (a contained agent must not start, stop or rewrite its own egress).
Nothing here binds a TCP port: the broker listens on a unix socket only, and `unit_text` refuses
to render any ExecStart that is not `org egress-serve`. The allowlist is NOT in the unit: the
broker re-reads it per connection (`cct org set-net`), so a change needs no restart.
"""

from __future__ import annotations

import contextlib
import os
import time
from typing import TYPE_CHECKING

from . import egressbroker, exitguard, isolation, orgs, privdirs
from .errors import EXIT_BLOCKED, CctError, usage

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "PREFIX",
    "VERBS",
    "active",
    "command",
    "disabled",
    "inside",
    "installed",
    "lines",
    "start",
    "unit_name",
    "unit_text",
]

PREFIX = "cct-egress-"
VERBS = ("print", "install", "enable", "disable", "status", "rm")
LINGER_DIR = "/var/lib/systemd/linger"  # `loginctl enable-linger <user>` creates <user> here
OWN_CGROUP = "/proc/self/cgroup"  # a constant, never a setting: systemd names our unit in it
WAIT_TRIES = 50  # x 0.1 s for the socket to answer after a start


def _slug(cfg: Config, org: str, fleet: str = "") -> str:
    """The cell's on-disk name: the same slug the socket directory carries."""
    return isolation.cell_name(cfg, org, fleet)


def unit_name(cfg: Config, org: str, fleet: str = "") -> str:
    """`cct-egress-<cell_slug>.service` (the slug is hashed when long: always systemd-safe)."""
    return f"{PREFIX}{_slug(cfg, org, fleet)}.service"


def _unit_file(cfg: Config, org: str, fleet: str = "") -> str:
    from . import outboxtimer

    return os.path.join(outboxtimer.unit_dir(cfg), unit_name(cfg, org, fleet))


def _marker(cfg: Config, org: str, fleet: str = "") -> str:
    """The 'disabled on purpose' flag: ours (the host's), outside the folders a cell can write."""
    return os.path.join(cfg.cct_dir, "egress-unit", f"{_slug(cfg, org, fleet)}.disabled")


def installed(cfg: Config, org: str, fleet: str = "") -> bool:
    """True when this cell has a unit file."""
    return os.path.isfile(_unit_file(cfg, org, fleet))


def disabled(cfg: Config, org: str, fleet: str = "") -> bool:
    """True when the human ran `egress-unit disable` for this cell (launches are blocked)."""
    return os.path.exists(_marker(cfg, org, fleet))


def active(cfg: Config, org: str, fleet: str = "") -> bool:
    """True when systemd says this cell's unit is running."""
    from . import outboxtimer

    return outboxtimer.systemctl(cfg, "is-active", "--quiet", unit_name(cfg, org, fleet)) == 0


def inside(cfg: Config, org: str, fleet: str = "") -> bool:
    """True when THIS process is the main or a child process of the cell's installed unit.

    Asked of the kernel (the last part of our cgroup is the unit's name), not of the environment:
    any caller can set INVOCATION_ID.
    """
    if not installed(cfg, org, fleet):
        return False
    try:
        with open(OWN_CGROUP, encoding="utf-8") as fh:
            groups = [line.rstrip("\n").rpartition("/")[2] for line in fh]
    except OSError:
        return False
    return unit_name(cfg, org, fleet) in groups


def _pct(text: str) -> str:
    """A systemd specifier escape: `%` doubled."""
    return text.replace("%", "%%")


def unit_text(cfg: Config, org: str, fleet: str = "") -> str:
    """The user unit for one cell. ExecStart is always `org egress-serve`; no listener of ours."""
    from .outboxtimer import _exe, _unit_arg

    serve = ["org", "egress-serve", org, *(["--fleet", fleet] if fleet else [])]
    exec_start = " ".join([_unit_arg(_exe(cfg)), *(_unit_arg(a) for a in serve)])
    # a cell at its own root writes its socket there (`egressbroker.sock_dir`), not in the cct dir
    sock = (
        egressbroker.sock_dir(cfg, org, fleet)
        if isolation.migrated(cfg, org, fleet)
        else os.path.join(cfg.cct_dir, "egress-sock")
    )
    rw = " ".join(_pct(p) for p in (os.path.join(cfg.cct_dir, "egress"), sock))
    cell = f"{org} fleet {fleet}" if fleet else org
    # web-vpn: the kernel itself denies this process any IP socket (the relay is its only way out);
    # other modes dial upstream themselves and need INET
    web_vpn = egressbroker.effective(cfg, org, fleet)["mode"] == "web-vpn"
    families = "AF_UNIX" if web_vpn else "AF_UNIX AF_INET AF_INET6"
    return (
        f"[Unit]\nDescription=cct egress broker for cell {_pct(cell)} (unix socket, no TCP)\n"
        "StartLimitIntervalSec=60\nStartLimitBurst=5\n\n"
        f"[Service]\nType=simple\nEnvironment={_unit_arg('CCT_DIR=' + cfg.cct_dir)}\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\nRestartSec=2\nNice=5\n"
        "NoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=strict\n"
        f"ReadWritePaths={rw}\n"
        f"RestrictAddressFamilies={families}\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def _human_only(cfg: Config, verb: str) -> None:
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    if who:
        raise CctError(
            f"cct org egress-unit {verb}: refused: only the human may change a cell's egress"
            f" supervision ({who})",
            EXIT_BLOCKED,
        )
    if verb in ("install", "enable"):
        isolation.warn_unproven(f"egress-unit {verb} (a cell's broker supervision)")


def _systemctl(cfg: Config, verb: str, unit: str, *args: str) -> None:
    from . import outboxtimer

    if outboxtimer.systemctl(cfg, verb, *args, unit):
        raise CctError(
            f"cct org egress-unit: `systemctl --user {verb} {unit}` failed (is a user systemd"
            " running?)",
            1,
        )


def start(cfg: Config, org: str, fleet: str = "") -> None:
    """Start the cell's installed unit and wait for its socket (`ensure()`'s path)."""
    _systemctl(cfg, "start", unit_name(cfg, org, fleet))
    path = egressbroker.sock_path(cfg, org, fleet)
    for _ in range(WAIT_TRIES):
        if egressbroker._alive(path):  # noqa: SLF001 -- the broker's own liveness probe
            return
        time.sleep(0.1)
    raise CctError(f"cct: the egress unit of cell {org} did not come up ({path})", 1)


def _write(cfg: Config, org: str, fleet: str) -> tuple[str, bool]:
    """Write the unit file when its text changed: (path, rewritten)."""
    path = _unit_file(cfg, org, fleet)
    text = unit_text(cfg, org, fleet)
    with contextlib.suppress(OSError), open(path, encoding="utf-8") as fh:
        if fh.read() == text:
            return path, False
    privdirs.makedirs(os.path.dirname(path))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path, True


def _need_unit(cfg: Config, org: str, fleet: str, verb: str) -> str:
    if not installed(cfg, org, fleet):
        raise CctError(
            f"cct org egress-unit {verb}: no unit for this cell yet (install it first:"
            f" `{hint(org, fleet, 'install')}`)",
            1,
        )
    return unit_name(cfg, org, fleet)


def hint(org: str, fleet: str, verb: str) -> str:
    """The command line for `verb` on this cell (printed, never run)."""
    return f"cct org egress-unit {org}{f' --fleet {fleet}' if fleet else ''} {verb}"


def _linger_ok(cfg: Config) -> bool:
    user = cfg.env.get("USER") or os.environ.get("USER") or ""
    return os.path.exists(os.path.join(LINGER_DIR, user))


def _last_log(cfg: Config, org: str, fleet: str) -> str:
    try:
        with open(egressbroker.log_path(cfg, org, fleet), encoding="utf-8") as fh:
            rows = fh.read().splitlines()
    except OSError:
        return "(no decisions logged yet)"
    return rows[-1] if rows else "(no decisions logged yet)"


def _proxy_line(cfg: Config, org: str, fleet: str) -> str:
    """One line on the path-filter proxy, only for a cell whose allowlist names it."""
    from . import proxyshared

    addr = proxyshared.addr_of(cfg)
    if addr not in egressbroker.effective(cfg, org, fleet)["allow"]:
        return ""
    host, port = proxyshared.listen_addr(addr)
    return (
        f"proxy: {addr} {'is taken (answers)' if not proxyshared.port_free(host, port) else 'DOWN'}"
    )


def state(cfg: Config, org: str, fleet: str = "") -> str:
    """`unit active | unit inactive | detached | down` for one cell."""
    if installed(cfg, org, fleet):
        return "unit active" if active(cfg, org, fleet) else "unit inactive"
    return "detached" if egressbroker._alive(egressbroker.sock_path(cfg, org, fleet)) else "down"  # noqa: SLF001


def lines(cfg: Config, org: str, fleets: list[str]) -> list[str]:
    """`egress:` lines for `cct org show`: only the cells that have a unit."""
    cells = [("", "egress: {}")] + [(f, f"egress fleet {f}: {{}}") for f in fleets]
    return [fmt.format(state(cfg, org, f)) for f, fmt in cells if installed(cfg, org, f)]


def _status(cfg: Config, org: str, fleet: str) -> int:
    unit = unit_name(cfg, org, fleet)
    path = egressbroker.sock_path(cfg, org, fleet)
    print(f"cell {org}" + (f" fleet {fleet}" if fleet else "") + f": {unit}")
    mark = (
        " (disabled on purpose: launches of this cell are blocked)"
        if disabled(cfg, org, fleet)
        else ""
    )
    print(f"  unit: {state(cfg, org, fleet)}{mark}")
    print(f"  socket: {'answers' if egressbroker._alive(path) else 'DOWN'} {path}")  # noqa: SLF001
    print(f"  last decision: {_last_log(cfg, org, fleet)}")
    proxy = _proxy_line(cfg, org, fleet)
    if proxy:
        print(f"  {proxy}")
    if egressbroker.effective(cfg, org, fleet)["mode"] == "web-vpn":
        print(f"  {exitguard.describe(exitguard.state_path(cfg, org, fleet))}")
    if not _linger_ok(cfg):
        print("  WARNING: lingering is off, so the unit will not restart after a reboot")
        print("           (sudo loginctl enable-linger $USER)")
    return 0


def command(cfg: Config, rest: list[str], fleet: str = "") -> int:
    """`cct org egress-unit <org> [--fleet F] [print|install|enable|disable|status|rm]`."""
    if not rest or len(rest) > 2 or (len(rest) == 2 and rest[1] not in VERBS):
        raise usage(
            "cct org egress-unit: <org> [--fleet <fleet>] [print|install|enable|disable|status|rm]"
        )
    org = orgs.resolve_org(cfg, rest[0])
    if org is None:
        raise usage(f"cct org egress-unit: no such org {rest[0]!r} (cct org ls)")
    verb = rest[1] if len(rest) == 2 else "print"
    unit = unit_name(cfg, org, fleet)
    if verb == "print":
        print(f"# {unit}  (nothing is written or started by `print`)")
        print(unit_text(cfg, org, fleet), end="")
        print(f"# then, as the human:\n#   {hint(org, fleet, 'install')}")
        print(f"#   {hint(org, fleet, 'enable')}")
        return 0
    if verb == "status":
        return _status(cfg, org, fleet)
    _human_only(cfg, verb)
    if verb == "install":
        path, changed = _write(cfg, org, fleet)
        _systemctl_reload(cfg)
        print(f"cct org egress-unit: {'wrote' if changed else 'unchanged'} {path}")
        return 0
    _need_unit(cfg, org, fleet, verb)
    marker = _marker(cfg, org, fleet)
    if verb == "enable":
        _systemctl(cfg, "enable", unit, "--now")
        _drop(marker)
        print(f"cct org egress-unit: {unit} enabled and started")
        return 0
    if verb == "disable":
        privdirs.makedirs(os.path.dirname(marker))
        open(marker, "w", encoding="utf-8").close()
        _stop(cfg, org, fleet)
        print(f"cct org egress-unit: {unit} disabled; launches of this cell are blocked")
        return 0
    # rm: stop the broker first (it would outlive its unit file), then delete the file. A cell the
    # human disabled STAYS blocked: tidying up must not bring its egress back.
    _stop(cfg, org, fleet)
    _drop(_unit_file(cfg, org, fleet))
    _systemctl_reload(cfg)
    print(f"cct org egress-unit: {unit} removed")
    if disabled(cfg, org, fleet):
        print(
            "cct org egress-unit: launches of this cell stay blocked (it was disabled):"
            f" `{hint(org, fleet, 'install')}`, then `enable`, lifts it"
        )
    return 0


def _stop(cfg: Config, org: str, fleet: str) -> None:
    """Stop the unit AND any broker that still serves this cell (started detached or by hand).

    The second half runs even when systemctl fails: this is how the human shuts a cell's egress.
    A cell moved to its own root may still have a broker at the old place under the cct dir.
    """
    old = os.path.join(cfg.cct_dir, "egress-sock", _slug(cfg, org, fleet), "proxy.sock")
    try:
        _systemctl(cfg, "disable", unit_name(cfg, org, fleet), "--now")
    finally:
        for path in dict.fromkeys((egressbroker.sock_path(cfg, org, fleet), old)):
            if pid := egressbroker.retire(path):
                print(f"cct org egress-unit: also stopped a broker outside the unit (pid {pid})")


def _drop(path: str) -> None:
    """Remove a file this module wrote (a flag or a unit file); gone already is fine."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)


def _systemctl_reload(cfg: Config) -> None:
    from . import outboxtimer

    if outboxtimer.systemctl(cfg, "daemon-reload"):
        raise CctError("cct org egress-unit: `systemctl --user daemon-reload` failed", 1)
