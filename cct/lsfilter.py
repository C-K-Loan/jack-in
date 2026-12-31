"""`cct ls --role/--active/--host/--org/--fleet`: row filters that cost no extra I/O per row.

Every attribute a filter needs is already in hand when `ls` builds a row: the mapping (fleet,
cwd, an optional role), the tmux session list (live), and the local DB replica (remote rows'
host/fleet/state). The org of a row comes from ONE registry read made when the filter is built
(fleet -> org, plus the org's folder for rows whose fleet is unregistered), never one per row,
and there is no ssh here: a remote host's rows come from the replica `ls` already reads. A
`--host` that replica knows nothing about (`unanswered`) is asked itself, by the CLI.

A filtered `ls` is a roster query, so it does not run the adoptable scan: adoptable transcripts
are not agents yet and carry no fleet, role, org or host to match.
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Any

from . import machines, names, orgs, remotels, roles

if TYPE_CHECKING:
    from .config import Config

__all__ = ["LsFilter", "from_ls_opts"]


class LsFilter:
    """The combinable `ls` filters; every given one must match (AND)."""

    def __init__(
        self,
        cfg: Config,
        *,
        role: str = "",
        active: bool = False,
        host: str = "",
        org: str = "",
        fleet: str = "",
        no_subfleets: bool = False,
    ) -> None:
        """Bind the filters, resolving the org's fleets + folder once."""
        self.cfg = cfg
        self.role = role.casefold()
        self.active = active
        self.host = host.casefold()
        self.fleet = names.slug(fleet) if fleet else ""
        # `--fleet <parent>` also shows its sub-fleets' members (--no-subfleets hides them)
        self._fleets: set[str] = {self.fleet} if self.fleet else set()
        if self.fleet and not no_subfleets:
            self._fleets.update(names.slug(f) for f in orgs.subfleets(cfg, self.fleet))
        self.org = org
        self._org_fleets: set[str] = set()
        self._org_root = ""
        if org:
            self._bind_org(org)

    def _bind_org(self, org: str) -> None:
        try:
            doc, _facts = orgs.registry_doc(self.cfg)
        except Exception:  # noqa: BLE001 - an unreadable registry is "no fleets known"
            doc = {}
        for row in doc.get("orgs", []):
            if isinstance(row, dict) and str(row.get("org") or "").casefold() == org.casefold():
                self._org_fleets.update(names.slug(f) for f in row.get("fleets") or [])
        folder = orgs.folder_of(self.cfg, org)
        if folder:
            self._org_root = os.path.join(self.cfg.agent_root, folder) + os.sep

    @property
    def any(self) -> bool:
        """True when at least one filter is set."""
        return bool(self.role or self.active or self.host or self.org or self.fleet)

    @property
    def local_wanted(self) -> bool:
        """False when --host names another host, so no local row can match."""
        return not self.host or self.is_host(self.cfg.host_label)

    @property
    def remote_wanted(self) -> bool:
        """False when --host names THIS host."""
        return not self.host or not self.is_host(self.cfg.host_label)

    def unanswered(self) -> bool:
        """--host names another host and the replica has no row of it: "no rows" is no answer."""
        return (
            bool(self.host)
            and self.remote_wanted
            and not any(self.is_host(e["host"]) for e in remotels.remote_agents(self.cfg))
        )

    def is_host(self, key: str) -> bool:
        """--host names this machine: by its internal key OR its friendly name (host-a/host-b)."""
        return self.host in (key.casefold(), machines.friendly(self.cfg, key).casefold())

    def _role_ok(self, name: str, role: str, tags: tuple[str, ...]) -> bool:
        """A name-suffix / recorded role, or the spawn role profile (`--role master` at spawn)."""
        return (
            not self.role
            or (role or name.rsplit("-", 1)[-1]).casefold() == self.role
            or roles.tag_of(self.role) in tags
        )

    def _attrs(
        self, name: str, fleet: str, cwd: str, role: str, tags: tuple[str, ...] = ()
    ) -> bool:
        if not self._role_ok(name, role, tags):
            return False
        if self.fleet and names.slug(fleet) not in self._fleets:
            return False
        if self.org:
            in_fleet = bool(fleet) and names.slug(fleet) in self._org_fleets
            in_folder = bool(self._org_root) and (cwd.rstrip(os.sep) + os.sep).startswith(
                self._org_root
            )
            if not (in_fleet or in_folder):
                return False
        return True

    def match_local(self, name: str, m: dict[str, Any], *, live: bool) -> bool:
        """Does this local row (mapping `m`, `live` = has a tmux session) pass?"""
        if not self.local_wanted or (self.active and not live):
            return False
        return self._attrs(
            name,
            str(m.get("fleet") or ""),
            str(m.get("cwd") or ""),
            str(m.get("role") or ""),
            tuple(m.get("tags") or ()),
        )

    def wants_host(self, host: str) -> bool:
        """Does `--host` let another computer through? True when it was not given."""
        return not self.host or self.is_host(host)

    def match_remote(self, e: dict[str, Any], *, now: float | None = None) -> bool:
        """Does this replica row (`remotels.remote_agents`) pass?"""
        if not self.remote_wanted or not self.wants_host(e["host"]):
            return False
        if self.active and not remotels.is_live(e, time.time() if now is None else now):
            return False
        return self._attrs(e["name"], e["fleet"], e["cwd"], "")


def from_ls_opts(cfg: Config, opts: dict[str, Any]) -> LsFilter:
    """Build the filter from `cct ls`'s parsed option dict."""
    return LsFilter(
        cfg,
        role=str(opts.get("role") or ""),
        active=bool(opts.get("active")),
        host=str(opts.get("host") or ""),
        org=str(opts.get("org") or ""),
        fleet=str(opts.get("fleet") or ""),
        no_subfleets=bool(opts.get("no_subfleets")),
    )
