"""One answer to "where does this bare name live?" for spawn/attach, send, peek, kill, restart.

ORDER (first hit wins): live here > live on a peer > dormant here > dormant on a peer >
archived here (refuse, with the moved_to hint when the archive recorded one). LIVE ANYWHERE
BEATS A DORMANT RECORD, so a stale local mapping can never shadow the agent that is running
on another host. Two or more peers at the winning tier REFUSE and list host:name choices.

Peer evidence is the LOCAL replica of the central DB (remotels); a replica older than ~2 min
is not trusted, so the primary is asked about this one name (one cheap ssh, never a full pull).
An archived name the replica knows nothing about falls back to the cluster slices
(cluster.route), so DB-off hosts still get the redirect.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import cluster, mapping, remotels
from .errors import EXIT_FAILED, CctError, usage

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = ["Where", "locate", "reroute"]


@dataclass(frozen=True)
class Where:
    """`here` (stay local) or `peer` (its ssh alias + why, for the one-line note)."""

    kind: str
    host: str = ""
    why: str = ""


_HERE = Where("here")


def _refuse(name: str, tier: str, hosts: list[str]) -> CctError:
    rows = "\n".join(f"  {h}:{name}" for h in sorted(hosts))
    return CctError(
        f"cct: '{name}' is {tier} on {len(hosts)} hosts — not guessing which you mean. "
        f"Say which:\n{rows}",
        EXIT_FAILED,
    )


def already_routed(cfg: Config) -> bool:
    """True when this process was started by a cct hop (CCT_ROUTED=1): never route it again.

    An explicit `B:foo` arrives on B as a bare `foo`; without this marker B would bounce it
    back to wherever else `foo` is live (O2), and two dead copies would recurse to the deadline.
    """
    return cfg.env.get("CCT_ROUTED") == "1"


def locate(cfg: Config, world: World, name: str) -> Where:
    """Where `name` should be reached; raises on a same-tier tie between peers."""
    if already_routed(cfg) or not cluster.enabled(cfg) or world.has_live(name):
        return _HERE
    peers = remotels.peer_claims(cfg, name, ask_on_miss=world.mapping(name) is None)
    if peers and (len(peers) > 1 or world.mapping(name) is not None):
        # Liveness only changes the answer against a local record or a second peer; then ask
        # the peer's tmux rather than trust a 30-minute status window (O6).
        remotels.verify_live(cfg, name, peers)
    live = [p for p in peers if p["live"]]
    if live:
        return _go(cfg, world, name, "live", live)
    if world.mapping(name) is not None:
        return _HERE
    if peers:
        return _go(cfg, world, name, "mapped", peers)
    return _archived_via_slices(cfg, name)


def _go(cfg: Config, world: World, name: str, tier: str, rows: list[dict[str, Any]]) -> Where:
    """The one peer behind `rows`, as an ssh alias; refuses a tie and a host it cannot place.

    A replica row carries the peer's DISPLAY label (its CCT_HOST or hostname). Only the hosts
    file turns that into an address: ssh must never be handed a name cct does not know.
    """
    from . import remote

    spots = {remote.alias_for(cfg, p["host"]) or p["host"]: p["host"] for p in rows}
    if len(spots) > 1:
        raise _refuse(name, tier, list(spots))
    ((alias, label),) = spots.items()
    if remote.alias_for(cfg, label) is None:
        raise usage(
            f"cct: '{name}' is {tier} on '{label}', and no host in {remote.hosts_file(cfg)} goes "
            f"by that name, so cct has no ssh alias for it; nothing was done. List it there: "
            f"`{label}`, or `<alias> label={label}` when its ssh alias is another name."
        )
    mine = world.mapping(name) or mapping.load_archived(cfg, name)
    if mine is not None:
        for p in rows:
            _same_agent(cfg, name, alias, mine, str(p.get("fleet") or ""))
    return Where("peer", alias, f"{tier} on {alias}" + ("" if alias == label else f" ({label})"))


def _same_agent(
    cfg: Config, name: str, alias: str, mine: dict[str, Any], theirs: str | None
) -> None:
    """Refuse to leave this host for a namesake: a name is not an identity, its fleet must match.

    A fleet missing on one side proves nothing and is let through, unless a private fleet is
    involved (or the list of them is lost): its messages go only where the fleet is known to be the
    same. `theirs` None = the evidence is a slice, which holds names only.
    """
    from . import privacy

    own = str(mine.get("fleet") or "")
    if own == theirs and (own or not privacy.undecided(cfg)):  # two unknown ones are not the same
        return
    private = privacy.private_fleets(cfg) & {own, theirs}
    if (own and theirs) or private or privacy.undecided(cfg):
        raise CctError(
            f"cct: '{name}' is a record of this host, and the '{name}' on {alias} is not shown to "
            f"be the same agent (its fleet {'is another one' if theirs else 'is not known'}). "
            f"Nothing was done. Say which:\n  {cfg.host_label}:{name}\n  {alias}:{name}",
            EXIT_FAILED,
        )


def _archived_via_slices(cfg: Config, name: str) -> Where:
    """Archived here, unknown to the replica: the cluster slices may still know a peer."""
    mine = mapping.load_archived(cfg, name)
    if mine is None:
        return _HERE  # unknown here and in the replica: spawn's own U1 hook asks the slices
    host = cluster.route(cfg, name)
    if host:
        _same_agent(cfg, name, host, mine, None)
        return Where("peer", host, f"archived here but mapped on {host}")
    return _HERE  # archived, nowhere else: the caller's refuse_archived says so


def reroute(cfg: Config, world: World, name: str) -> str | None:
    """`host:name` when a bare name lives on a peer (one stderr note), else None."""
    w = locate(cfg, world, name)
    if w.kind != "peer":
        return None
    print(f"cct: '{name}' is {w.why}; going there.", file=sys.stderr)
    return f"{w.host}:{name}"
