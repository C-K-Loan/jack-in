"""Remote agents for `cct ls` and tab completion, read from the LOCAL replica of the central DB.

Both the ``mappings`` store (who exists, on which host) and the ``agent_status`` store (what
state it last reported) replicate to every host, so another host's agents are one local SQLite
read away: no ssh, no network, no python cold-start chain on the remote side. Everything here
degrades to "no remote rows" (never an error) when the DB is off, absent, behind the schema, or
unreadable: `cct ls` must not fail because the replica is cold.
"""

from __future__ import annotations

import calendar
import contextlib
import io
import json
import os
import sqlite3
import time
from typing import TYPE_CHECKING, Any

from . import db, privdirs
from .errors import CctError

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "is_live",
    "kick_pull",
    "peer_claims",
    "refresh_names_cache",
    "remote_agents",
    "remote_names",
    "verify_live",
]

# A peer row counts as LIVE when its agent reported one of these states this recently. The
# replica carries no tmux truth, so this is only the FIRST GUESS: where a decision depends on it
# (verify_live) the peer's own tmux is asked, and this window is the fallback when it cannot be.
_LIVE_STATES = ("working", "waiting", "blocked", "idle")
_LIVE_WINDOW = 1800.0
# A replica older than this is not trusted for a name lookup: the primary is asked about that ONE
# name instead (cct-23: a full pull is a ~250 MB snapshot, ~6 s; this is ~0.1 s). The background
# pull kicked by ls/TAB is throttled on the same horizon.
PULL_MAX_AGE = 120.0
_KICK_EVERY = 300.0
_WHERE_DEADLINE = 3.0

# newest status row per (host, session), joined to the active mapping on the same host
_QUERY = """
SELECT m.name AS name, m.host AS host, m.engine AS engine, m.fleet AS fleet, m.body AS body,
       (SELECT a.body FROM agent_status a
         WHERE a.writer_host = m.host AND a.session_name = m.name AND a.deleted = 0
         ORDER BY a.seq DESC LIMIT 1) AS status
  FROM mappings m
 WHERE m.archived = 0 AND m.host != ? AND (? = '' OR m.name = ?)
 ORDER BY m.host, m.name
"""


def _epoch(stamp: object) -> float:
    """Epoch seconds of a ``%Y-%m-%dT%H:%M:%SZ`` stamp, 0.0 when absent or malformed."""
    try:
        return float(calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return 0.0


def remote_agents(cfg: Config, *, name: str = "", all_hosts: bool = False) -> list[dict[str, Any]]:
    """Active mappings on OTHER hosts: ``{name, host, engine, fleet, spawned_by, cwd, state, ...}``.

    ``mtime`` is the last status report (else the mapping's start), 0.0 when neither is known.
    Sorted newest first. ``[]`` when the DB is off or unreadable. ``name`` narrows to one
    agent; ``all_hosts`` also returns this host's own rows (the primary answering a peer).
    """
    if not db.enabled(cfg, "mappings"):
        return []
    try:
        con = db.open_local(cfg)
    except (CctError, OSError, sqlite3.Error):
        return []
    if con is None:
        return []
    out: list[dict[str, Any]] = []
    try:
        with contextlib.closing(con):
            con.row_factory = sqlite3.Row
            for r in con.execute(_QUERY, ("" if all_hosts else cfg.host_label, name, name)):
                body = json.loads(r["body"])
                status = json.loads(r["status"]) if r["status"] else {}
                out.append(
                    {
                        "name": r["name"],
                        "host": r["host"],
                        "engine": r["engine"] or "claude",
                        "fleet": r["fleet"] or "",
                        "spawned_by": str(body.get("spawned_by") or ""),
                        "cwd": str(body.get("cwd") or ""),
                        "state": str(status.get("state") or ""),
                        "mtime": _epoch(status.get("updated_at") or body.get("started_at")),
                    }
                )
    except (sqlite3.Error, ValueError):
        return []  # a replica mid-pull or behind this schema is "nothing to show", not a crash
    out.sort(key=lambda e: e["mtime"], reverse=True)
    return out


def remote_names(cfg: Config) -> list[str]:
    """Every remote agent name (all other hosts), sorted: the completion source."""
    return sorted({e["name"] for e in remote_agents(cfg)})


def refresh_names_cache(cfg: Config, *, pull: bool = True) -> str:
    """Make TAB completion see the CURRENT remote names at once (after `cct move`).

    Pulls this host's replica first (a replica host only, `pull`), then rewrites
    `<CCT_DIR>/cache/remote-names` atomically and refreshes its stamp. If anything fails the
    cache is INVALIDATED (file and stamp removed) so the next TAB refills it cold: a stale list
    is never left looking fresh. Returns a one-line note of what happened; never raises.
    """
    cache_dir = os.path.join(cfg.cct_dir, "cache")
    path, stamp = (
        os.path.join(cache_dir, "remote-names"),
        os.path.join(cache_dir, "remote-names.stamp"),
    )
    note = "replica current"
    try:
        if pull and _replica_host(cfg):
            try:
                db.pull(cfg, out=io.StringIO())
                note = "replica pulled"
            except (CctError, OSError) as e:
                note = f"replica pull failed ({e}); cache invalidated"
                raise OSError(note) from None
        privdirs.makedirs(cache_dir)
        tmp = f"{path}.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.writelines(f"{n}\n" for n in remote_names(cfg))
        os.replace(tmp, path)
        with open(stamp, "w", encoding="utf-8"):
            pass
    except OSError as e:
        for f in (path, stamp):
            with contextlib.suppress(OSError):
                os.unlink(f)
        return str(e) if "cache invalidated" in str(e) else f"cache write failed ({e}); invalidated"
    return f"{note}; remote-names cache rewritten"


NAMES_MAX_AGE = 600.0


def refresh_names_if_stale(cfg: Config, now: float | None = None) -> bool:
    """Rewrite TAB's remote-names cache when its stamp is older than NAMES_MAX_AGE (10 min).

    Run by the monitor sweep. Without it the cache was refreshed ONLY by a TAB press, so a host
    nobody types on (a server) kept a list weeks old. True when it rewrote.
    """
    try:
        age = (time.time() if now is None else now) - os.stat(
            os.path.join(cfg.cct_dir, "cache", "remote-names.stamp")
        ).st_mtime
    except OSError:
        age = NAMES_MAX_AGE + 1  # never written / invalidated: fill it
    if age <= NAMES_MAX_AGE:
        return False
    refresh_names_cache(cfg, pull=False)
    return True


def _ask_primary(cfg: Config, name: str) -> list[dict[str, Any]] | None:
    """The primary's rows for ONE name (`cct db where`), or None when it cannot answer.

    One ssh over the shared master and a one-name SQLite read: a few hundred ms, against ~6 s
    for pulling the whole snapshot. None (old primary without the verb, asleep, garbage) makes
    the caller fall back to the replica it has, stale or not.
    """
    from . import remote

    try:
        cp = remote.run(
            cfg, cfg.db_primary, ["db", "where", name, "--json"], deadline=_WHERE_DEADLINE
        )
    except CctError:
        return None
    try:
        got = json.loads(cp.stdout or "") if cp.returncode == 0 else None
    except ValueError:
        return None
    if not isinstance(got, list) or not all(_is_row(r, name) for r in got):
        return None
    return [r for r in got if r["host"] != cfg.host_label]


def _is_row(r: object, name: str) -> bool:
    """True for a `db where` row about `name` with every field the routing reads.

    A primary on another build can answer other JSON; its answer is then no answer (the caller
    falls back to the local replica) instead of a KeyError out of every bare-name verb.
    """
    return (
        isinstance(r, dict)
        and r.get("name") == name
        and isinstance(r.get("host"), str)
        and isinstance(r.get("state"), str)
        and isinstance(r.get("fleet", ""), str)
        and isinstance(r.get("mtime"), (int, float))
    )


def is_live(e: dict[str, Any], now: float) -> bool:
    """A replica row is live: a recent, not-done status report."""
    return e["state"] in _LIVE_STATES and e["mtime"] > 0 and now - e["mtime"] <= _LIVE_WINDOW


def peer_claims(
    cfg: Config, name: str, *, now: float | None = None, ask_on_miss: bool = False
) -> list[dict[str, Any]]:
    """Active mappings of `name` on OTHER hosts, each with ``live`` (recent status, not done).

    A fresh (or primary) replica answers locally with no ssh; a stale one asks the primary
    about this one name, and falls back to the stale replica when it cannot. `ask_on_miss`:
    a FRESH replica that knows nothing of `name` may simply predate it (an agent created on
    another host minutes ago), so the primary is asked once before the name is treated as new.
    """
    t = time.time() if now is None else now
    rows = _ask_primary(cfg, name) if _stale(cfg) else None
    if rows is None:
        rows = remote_agents(cfg, name=name)
        if not rows and ask_on_miss and _replica_host(cfg):
            rows = _ask_primary(cfg, name) or []
    return [{**e, "live": is_live(e, t)} for e in rows]


def _replica_host(cfg: Config) -> bool:
    """True on a non-primary host with the mappings DB on (a replica that can lag the primary)."""
    return db.enabled(cfg, "mappings") and not db.is_primary(cfg)


def _stale(cfg: Config) -> bool:
    """True when this host holds a replica that is missing or older than PULL_MAX_AGE."""
    if not db.enabled(cfg, "mappings") or db.is_primary(cfg):
        return False
    age = db.replica_age(cfg)
    return age is None or age > PULL_MAX_AGE


def kick_pull(cfg: Config) -> bool:
    """Start a DETACHED `cct db pull` when the replica is stale; never waits (ls and TAB).

    Throttled by a stamp file so a burst of completions starts one pull, not one each.
    """
    if not _stale(cfg):
        return False
    stamp = os.path.join(cfg.cct_dir, "db-pull-kick")
    with contextlib.suppress(OSError):
        if time.time() - os.path.getmtime(stamp) < _KICK_EVERY:
            return False
    from .lifecycle import _spawn_detached, helper_argv

    env = cfg.child_env()
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    try:
        privdirs.makedirs(cfg.cct_dir)
        with open(stamp, "w"):
            pass
        _spawn_detached([*helper_argv(), "db", "pull"], env)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(stamp)  # no pull started: the next call may try again
        return False
    return True


def _host_live(cfg: Config, host: str, name: str) -> bool | None:
    """Is `name` a LIVE tmux session on `host`? Asked of that host (`ls --names --live`).

    None when the host cannot answer (down, old cct without --live, bad output): the caller
    then keeps the status-window guess instead of treating silence as "dead".
    """
    from . import remote

    try:
        cp = remote.run(cfg, host, ["ls", "--names", "--live", "--json"], deadline=_WHERE_DEADLINE)
    except CctError:
        return None
    try:
        got = json.loads(cp.stdout or "") if cp.returncode == 0 else None
    except ValueError:
        return None
    if not isinstance(got, list):
        return None
    return name in got


def verify_live(cfg: Config, name: str, peers: list[dict[str, Any]]) -> None:
    """Replace each peer's status-window ``live`` guess with its tmux truth, where answerable.

    The window misroutes both ways (O6): an agent idle for 2 h reads dormant, so a stale local
    mapping resumes and FORKS the conversation; a crashed session reads live for 30 min.
    """
    from . import remote

    for p in peers:
        alias = remote.alias_for(cfg, p["host"])  # the row has a display label, not an address
        truth = _host_live(cfg, alias, name) if alias else None
        if truth is not None:
            p["live"] = truth
