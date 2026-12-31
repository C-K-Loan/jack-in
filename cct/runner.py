"""The runner seam: WHERE an agent's process tree lives, and what bounds it.

Today every agent is a tmux pane running the engine, in whatever cgroup tmux was started in, so
one fleet's build or browser storm can take the whole host (it has: one crashed). A `Runner`
decides how a launch is wrapped, which limits an org gets, and how usage is read back. Only the
launch path (`lifecycle._launch_pane`) calls `wrap`; the dash and `cct org` call the rest.

  NullRunner          today's behaviour, the default: `wrap` returns argv untouched.
  SystemdScopeRunner  `systemd-run --user --scope` under `cct-<org>.slice`: the agent AND every
                      descendant (daemonized or not: a cgroup is inherited) is one scope.
  (later)             a container or kube runner implements the same calls; nothing else changes.

FLAG: `CCT_CGROUP=on` in the host profile, default OFF. On means every launch is limited or
REFUSED: a host that cannot do it now (no systemd-run, no answer from the user manager, no memory
or pids controller, a slice that takes no limits) starts no agent (`get_runner`, `limits.ensure`).
Only a yes of the check is cached (`cache/cgroup-probe`, 10 min): any process of the user can write
that file, and a forged yes only leads to a `systemd-run` that fails. Test mode with the flag on
and no fake systemd-run named refuses too, and says so (`refuse_test_mode`).

NAMES. systemd reads '-' in a slice name as a hierarchy (`cct-demo-lab.slice` would nest under
`cct-demo.slice`), so org and fleet names are escaped to [a-z0-9_] before they become unit names.
Agent scopes are `cct-a-<name>-<id>.scope` (a new id per launch: a resume is a new scope).
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from . import privdirs
from .errors import EXIT_FAILED, CctError

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "NullRunner",
    "Runner",
    "SystemdScopeRunner",
    "get_runner",
    "in_scope",
    "refuse_test_mode",
    "scope_argv",
    "scope_unit",
    "slice_name",
    "unit_part",
]

PROBE_TTL = 600.0
PROBE_TIMEOUT = 15.0  # a "no" refuses the launch, so a busy host gets time to answer
UNASSIGNED = "unassigned"  # a launch with no fleet/org still gets a slice, never the bare root


def unit_part(raw: str) -> str:
    """`raw` as one systemd unit-name component: lowercase [a-z0-9_] ('-' would nest)."""
    return re.sub(r"[^a-z0-9_]+", "_", (raw or "").lower()).strip("_") or UNASSIGNED


def slice_name(org: str, fleet: str = "") -> str:
    """`cct-<org>.slice`, or `cct-<org>-<fleet>.slice` (a child of the org slice)."""
    if fleet:
        return f"cct-{unit_part(org)}-{unit_part(fleet)}.slice"
    return f"cct-{unit_part(org)}.slice"


def scope_unit(name: str, token: str) -> str:
    """The scope unit for ONE launch of agent `name` (`token` makes a resume a new unit)."""
    return f"cct-a-{unit_part(name)}-{token}.scope"


def scope_argv(argv: list[str]) -> bool:
    """Does this pane command start its engine in an agent scope (`SystemdScopeRunner.wrap`)?"""
    return any(a.startswith("--unit=cct-a-") for a in argv)


def in_scope(pid: int) -> bool:
    """Does process `pid` run in an agent scope now?"""
    try:
        with open(f"/proc/{pid}/cgroup", encoding="utf-8") as fh:
            return "/cct-a-" in fh.read()
    except OSError:
        return False


class Runner(Protocol):
    """What the rest of cct may ask of a runner (the seam a container/kube runner fills)."""

    def prepare(self, org: str, fleet: str) -> None:
        """Make the boundary for `org` (and `fleet`) exist with its limits, or refuse."""

    def wrap(self, argv: list[str], ident: str, org: str, fleet: str) -> list[str]:
        """`argv` as the process the pane should run, inside this runner's boundary."""


class NullRunner:
    """No isolation: the launch is exactly what it was before the runner existed."""

    def prepare(self, org: str, fleet: str) -> None:
        """Nothing to make."""

    def wrap(self, argv: list[str], ident: str, org: str, fleet: str) -> list[str]:  # noqa: ARG002
        """`argv`, untouched."""
        return argv


@dataclass(frozen=True)
class SystemdScopeRunner:
    """One transient scope per agent launch, under the org (or fleet) slice."""

    systemd_run: str
    cfg: Config

    def prepare(self, org: str, fleet: str) -> None:
        """Create/limit cct.slice, the org slice and a limited fleet's slice, or refuse."""
        from . import limits

        limits.ensure(self.cfg, org, fleet)

    def wrap(self, argv: list[str], ident: str, org: str, fleet: str) -> list[str]:
        """`argv` under `systemd-run --user --scope` in the org's slice.

        A fleet that carries limits of its own (`cct org set-limits <org> --fleet F ...`) gets
        its own slice under the org's; every other fleet shares the org slice.
        """
        from . import limits

        slice_ = slice_name(org, fleet if limits.fleet_has_limits(self.cfg, fleet) else "")
        return [
            self.systemd_run,
            "--user",
            "--scope",
            "--quiet",
            f"--slice={slice_}",
            f"--unit={scope_unit(ident, os.urandom(3).hex())}",
            # an OOM kill takes the whole agent scope (engine + its runaway child) together,
            # never a random process, and never a sibling agent in the org
            "-p",
            "OOMPolicy=kill",
            "--",
            *argv,
        ]


def probe(cfg: Config, systemd_run: str) -> bool:
    """Can this host run a user scope? A yes is cached for PROBE_TTL, a no never is."""
    stamp = os.path.join(cfg.cct_dir, "cache", "cgroup-probe")
    with contextlib.suppress(OSError, ValueError):
        if time.time() - os.path.getmtime(stamp) < PROBE_TTL:
            with open(stamp, encoding="utf-8") as fh:
                if fh.read().strip() == "ok":
                    return True
    try:
        ok = (
            subprocess.run(
                [systemd_run, "--user", "--scope", "--quiet", "--", "true"],
                capture_output=True,
                timeout=PROBE_TIMEOUT,
                check=False,
                env=cfg.child_env(),
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        ok = False
    if ok:
        with contextlib.suppress(OSError):
            privdirs.makedirs(os.path.dirname(stamp))
            with open(stamp, "w", encoding="utf-8") as fh:
                fh.write("ok")
    return ok


def refuse_test_mode(cfg: Config) -> None:
    """REFUSE a launch whose `CCT_TEST_MODE` would drop the cgroup `CCT_CGROUP=on` asks for."""
    if cfg.cgroup_enabled and cfg.test_mode and not cfg.env.get("CCT_TEST_SYSTEMD_RUN"):
        raise CctError(
            "cct: CCT_CGROUP=on but CCT_TEST_MODE=1 names no CCT_TEST_SYSTEMD_RUN: refusing to"
            " start an agent outside its cgroup. Unset CCT_TEST_MODE (a test names a fake)",
            EXIT_FAILED,
        )


def get_runner(cfg: Config) -> Runner:
    """The runner for this host. With the flag ON it is the scope runner or a refusal."""
    if not cfg.cgroup_enabled:
        return NullRunner()
    refuse_test_mode(cfg)
    if cfg.test_mode:  # a test never reaches the real user manager: only a named fake
        found = cfg.env.get("CCT_TEST_SYSTEMD_RUN")
    else:
        found = shutil.which("systemd-run", path=cfg.env.get("PATH"))
    if not found or not probe(cfg, found):
        why = "the systemd user manager started no scope" if found else "systemd-run is not on PATH"
        raise CctError(
            f"cct: CCT_CGROUP=on but {why}: refusing to start an agent without its memory, CPU and"
            " process limits. Check `systemctl --user status`; on an overloaded host, try again",
            EXIT_FAILED,
        )
    return SystemdScopeRunner(found, cfg)
