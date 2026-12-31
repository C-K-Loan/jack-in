"""Verified process lineage for mapped PTY engines and short-lived local workers."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, Any

from . import codexid, mapping, ptyhost
from .errors import CctError, usage
from .outbox import _proc_start
from .tmuxctl import store_vouches

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World


def _ancestors(parents: dict[int, tuple[int, str]], pid: int) -> set[int]:
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        pid = parents.get(pid, (0, ""))[0]
    return seen


def _pane_pids(world: World, name: str) -> set[int]:
    """Every pid under `name`'s panes on the server cct TRUSTS for it.

    Not `ptyhost._pane_pids`: that asks the server the caller names, where a spawn of `name` puts
    an engine (and its record) of the caller's own.
    """
    panes = {int(row.split("|")[1]) for row in world.tmux.trusted_panes(name).splitlines()}
    return panes.union(*(codexid._descendants(p) or () for p in panes))  # noqa: SLF001


def _refuse(name: str, pid: int) -> bool:
    print(f"cct: not attesting '{name}': cannot read the start time of pid {pid}", file=sys.stderr)
    return False


def _attests(  # noqa: PLR0911 -- one refusal per missing proof
    cfg: Config, world: World, name: str, m: dict[str, Any], chain: set[int]
) -> bool:
    if not m.get("pty"):
        return False
    try:
        ident = mapping.session_ident(m, name)
        rec = ptyhost.read_record(cfg, ident) or {}
        pid, start = rec.get("engine_pid"), rec.get("engine_start")
        if not isinstance(pid, int) or pid not in chain or not start:
            return False
        now = _proc_start(pid)
        if not now:
            return _refuse(name, pid)
        if now != start:
            return False
        # a peer without a readable start time cannot be trusted, so it is not offered
        pids = _pane_pids(world, name)
        peers = {p: s for p in pids if (s := _proc_start(p))}
        if not peers:
            return _refuse(name, min(pids)) if pids else False
        reply = ptyhost.request(
            ptyhost.sock_path(cfg, ident), {"op": "hello"}, timeout=1.0, peer_starts=peers
        )
        return (
            reply.get("ident") == ident
            and reply.get("engine_pid") == pid
            and _proc_start(pid) == start
        )
    except (CctError, OSError):
        return False  # stale files/unavailable faces confer no identity


def engine_ancestor(cfg: Config, world: World) -> str:
    """The mapped engine in our real ancestry, corroborated by its authenticated live face."""
    if not os.path.isdir(cfg.pty_dir) or not store_vouches(cfg):
        return ""  # CCT_PTY_DIR is the caller's: records outside the store prove nothing
    from .lifecycle import _ancestor_parents

    parents = _ancestor_parents(os.getpid())
    if not parents:
        return ""
    chain = _ancestors(parents, os.getpid())
    listing = mapping.load_all_listing(cfg)  # ONE query, not one SQLite open per name
    # Its keys are the active names, sorted: asking `all_names` as well was a second read of the
    # whole table on every send and status stamp.
    for name in listing:
        m = listing.get(name) or {}
        if _attests(cfg, world, name, m, chain):
            return name
    return ""


def env_pane_is_stale(cfg: Config) -> bool:
    """TMUX_PANE names the pane our engine was STARTED in, and the engine has left that pane.

    A kept engine (its tmux server died, it got a new pane) keeps the environment it was started
    with, and on the new server the old pane id is another agent's. Read from kernel state: the
    engine is one of our ancestors (pid and start ticks as its holder recorded them) and its own
    environment holds the same value. A value set by anybody below it is not stale but false, and
    stays for the caller to refuse.
    """
    from .lifecycle import _ancestor_parents

    pane = cfg.env.get("TMUX_PANE") or ""
    if not pane or not os.path.isdir(cfg.pty_dir):
        return False
    chain = _ancestors(_ancestor_parents(os.getpid()), os.getpid())
    for name, m in mapping.load_all_listing(cfg).items():
        rec = _engine_record(cfg, name, m, chain)
        if rec:
            moved = rec.get("state") == "orphaned" or rec.get("pane_id") != pane
            return moved and _started_in(rec["engine_pid"]) == pane
    return False


def _engine_record(
    cfg: Config, name: str, m: dict[str, Any], chain: set[int]
) -> dict[str, Any] | None:
    """The holder's record of `name` when its live engine is in `chain`, else None."""
    if not m.get("pty"):
        return None
    try:
        rec = ptyhost.read_record(cfg, mapping.session_ident(m, name)) or {}
    except (CctError, OSError):
        return None
    pid, start = rec.get("engine_pid"), rec.get("engine_start")
    return rec if pid in chain and start and _proc_start(pid) == start else None


def _started_in(pid: int) -> str:
    """The TMUX_PANE process `pid` was started with, '' when it cannot be read."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            env = fh.read().split(b"\0")
    except OSError:
        return ""
    return next((v[10:].decode(errors="replace") for v in env if v[:10] == b"TMUX_PANE="), "")


def parent_sender(cfg: Config, world: World, parent: str) -> tuple[str, str]:
    """A named parent is a request for proof, never the proof itself."""
    from . import names, provenance

    names.validate_name(parent, what="worker parent")
    sig = provenance.gather(cfg, world)
    actual, grade = provenance.decide(sig)
    if (
        actual != parent
        or grade != provenance.ESTABLISHED
        or not mapping.load_listing(cfg, parent)
        or not world.has_live(parent)
    ):
        raise usage(
            f"cct send: cannot verify worker of '{parent}' from this process's live parent "
            "chain; keep the mapped parent alive and invoke send from its descendant. "
            "An origin claim or shared cwd is not worker proof."
        )
    return parent, provenance.WORKER_VERIFIED
