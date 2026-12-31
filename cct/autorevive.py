"""Safe rollout / auto revive: when the tmux server dies UNEXPECTEDLY, bring the live agents back.

A tmux crash (2026-12-15 06:44) killed every pane and left the fleet dead until someone typed
`cct recover --apply`. `tick()` is that, automatically. The cct daemon forks it every
CCT_AUTOREVIVE_INTERVAL seconds (daemon.Server._autorevive_pump); it is also what
`cct autorevive tick` runs once.

Each tick asks the tmux server ONE question (`list-sessions`) and keeps
`<CCT_DIR>/autorevive.json`:

  server/live/ts  the server's identity (pid:start_time) and its session names at the last tick
                  that found it up
  handled         the server identity whose death was already dealt with (never twice)
  pending         names still to revive, drained a paced batch at a time
  next_at         earliest epoch the next batch may start
  tries           name -> [revive attempts in a row, epoch of the last one]
  stopped         names auto revive gave up on (see BOUND), with the epoch it did

The file is written BEFORE the first launch of a death and around every launch, so a tick that
fails or is killed (a deploy restarts the daemon, and this child with it) loses no queued agent:
the next tick goes on where it stopped. A failed tick leaves one line in the log.

A death is: the server was up at the last tick (and that snapshot is recent), and now either no
server answers, asked twice, or ANOTHER one does (a new pid:start_time: the crash and the new
server both fell between two ticks). While the process of the old server still runs (dumping core,
its socket lost) it is not dead, whoever answers: the snapshot is kept as it is and the revive
queue pauses, since a queued agent may be up again in that server.
It is DELIBERATE, and nothing is revived, when
  * `cct autorevive hold` left `<CCT_DIR>/autorevive.hold` in the last HOLD_TTL seconds (a
    deploy or a hand `tmux kill-server` says so first; the marker is consumed by the death),
  * the snapshot is older than CCT_AUTOREVIVE_MAX_AGE (the whole host was down, not tmux).
An unexpected death revives exactly what `cct recover` would call crashed (`recover.plan`: a status
record in the last day, nothing hosting it; dormant, archived, `cct kill`ed agents have none) AND
that was a live tmux session at the last tick, minus any name with an expected-gone marker (a
`cct kill`/stop/move seconds before) and any whose pty holder recorded its engine's own exit (the
last agent of a host takes the server along: a reported crash, not a victim). Same path as
`cct recover --apply`: stale pty debris cleared, then `recover._revive` per agent. An agent whose
pty holder still runs at the death (it shuts its engine down a moment later) is waited for up to
CCT_AUTOREVIVE_SETTLE seconds, not dropped. Revival is PACED: CCT_AUTOREVIVE_BATCH agents at a time,
CCT_AUTOREVIVE_GAP seconds apart, and a batch waits while load1 > CCT_AUTOREVIVE_MAX_LOAD
(default: the CPU count, at least 8). Kept engines do not wait: a new pane starts no engine, and
their holders end them at CCT_PTY_ORPHAN_TTL. After CCT_AUTOREVIVE_MAX_WAIT seconds of high load
a second fyi is raised and the rest comes back one agent at a time.
A second death while a queue is still being drained ADDS to that queue (the old names first).
A queued agent is looked at AGAIN when its turn comes: one stopped meanwhile stays stopped.
A kept engine (CCT_PTY_ORPHAN_TTL) is given a pane, never a second engine beside it.
BOUND: an agent whose pane takes tmux down again would otherwise be revived for ever, and the
fleet with it. Attempts are counted per agent; the next one waits CCT_AUTOREVIVE_GAP, then four
times that, and so on (at most BACKOFF_MAX_S), and after CCT_AUTOREVIVE_MAX_TRIES in a row the
agent is left down for a human (`cct recover --apply`). Only an agent SEEN LIVE an hour (STEADY_S)
after its last attempt starts from zero: time spent down, waiting for its turn, proves nothing.
A person who starts the agent (`person_started`) also clears its count, and may get a new item.
One line per step goes to `<CCT_DIR>/autorevive.log`. The dash gets ONE high fyi item for a death
and ONE when agents are left down, each at most once per STEADY_S however many rounds there are.
CCT_AUTOREVIVE=off turns the whole thing off. A tick that fails raises (the daemon runs it in a
child, whose exit code is all it sees).
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import math
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import items, lifecycle, panegone, privdirs, recover, spawnlock
from .errors import CctError, usage
from .jsonio import read_json, write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = ["cmd_autorevive", "hold", "person_started", "tick"]

HOLD_TTL = panegone.HOLD_TTL  # a `hold` marker covers a deploy/kill-server this long
STEADY_S = 3600.0  # live this long after its last attempt: the agent held, its count starts again
BACKOFF = 4.0  # each further attempt on one agent waits this many times longer than the last
BACKOFF_MAX_S = STEADY_S / 2  # and never as long as the time that clears the count
_STOPPED_KEEP_S = 86400.0  # `status` names a given-up agent this long
_SENDER = "cct-autorevive"


def _state_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "autorevive.json")


def _hold_path(cfg: Config) -> str:
    return panegone.hold_path(cfg)


def _log_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "autorevive.log")


def _num(cfg: Config, key: str, default: float) -> float:
    try:
        got = float(cfg.env.get(key) or default)
    except ValueError:
        return default
    return default if math.isnan(got) else got


def _count(cfg: Config, key: str, default: int) -> int:
    """A setting that is a whole number of at least 1 (`inf` has none: the default)."""
    got = _num(cfg, key, default)
    return max(1, int(got)) if math.isfinite(got) else default


def enabled(cfg: Config) -> bool:
    """CCT_AUTOREVIVE=off switches the watcher off (default on)."""
    return (cfg.env.get("CCT_AUTOREVIVE") or "on").lower() != "off"


def _log(cfg: Config, text: str, now: float) -> None:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    with contextlib.suppress(OSError), open(_log_path(cfg), "a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {text}\n")


def _log_new(cfg: Config, text: str, now: float) -> None:
    """`_log`, unless the last line says the same: a tick that fails every 5 s is one line."""
    last = ""
    with contextlib.suppress(OSError), open(_log_path(cfg), "rb") as fh:
        fh.seek(max(0, os.path.getsize(_log_path(cfg)) - 8192))
        last = fh.read().decode("utf-8", "replace").rstrip("\n").rsplit("\n", 1)[-1]
    if last.partition(" ")[2] != text:
        _log(cfg, text, now)


def _save(cfg: Config, st: dict[str, Any]) -> None:
    write_json_atomic(_state_path(cfg), st)


def hold(cfg: Config, now: float | None = None) -> str:
    """Declare the next tmux server exit deliberate (deploy, hand kill-server). Returns the path."""
    path = _hold_path(cfg)
    privdirs.makedirs(cfg.cct_dir)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(str(time.time() if now is None else now))
    return path


def _fresh_dir(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "autorevive.fresh")


def person_started(cfg: Config, world: World, *names: str) -> None:
    """A person just started `names` (`cct <name>`, `restart`, `recover`, the dash): clear counts.

    Leaves a marker for the next tick, the one writer of the state file, and only for an agent
    that has a count. A start from inside an agent's session, a send's wake and autorevive itself
    are no person's: they would lift the bound from a loop nobody looks at.
    """
    st: dict[str, Any] = read_json(_state_path(cfg), {}) or {}
    counted = {*names} & {*(st.get("tries") or {}), *(st.get("stopped") or {})}
    if not counted or lifecycle.self_session_name(cfg, world):
        return
    with contextlib.suppress(OSError):  # the start itself worked
        privdirs.makedirs(_fresh_dir(cfg))
        for name in sorted(counted):
            with open(os.path.join(_fresh_dir(cfg), name), "w", encoding="utf-8"):
                pass


def _forgive(cfg: Config, st: dict[str, Any], now: float) -> None:
    """Clear the counts of the agents a person started since the last tick."""
    try:
        names = sorted(os.listdir(_fresh_dir(cfg)))
    except OSError:
        return
    if not names:
        return
    for key in ("tries", "stopped"):
        st[key] = {n: v for n, v in (st.get(key) or {}).items() if n not in names}
    st.pop("told", None)  # a give-up after this one is news again
    _log(cfg, f"started by a person, counted from zero again: {', '.join(names)}", now)
    _save(cfg, st)
    for n in names:
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(_fresh_dir(cfg), n))


def _held(cfg: Config, now: float, server: str = "") -> bool:
    """True when a fresh hold marker exists. `tick` drops it once the death is on disk as handled.

    A consumed hold leaves `autorevive.deliberate` naming the dead `server`: the pty holders of
    that server notice its death a moment later and must still read it as deliberate.
    """
    path = _hold_path(cfg)
    try:
        age = now - os.path.getmtime(path)
    except OSError:
        return False
    fresh = 0 <= age <= HOLD_TTL
    if fresh and server:
        with (
            contextlib.suppress(OSError),
            open(panegone.deliberate_path(cfg), "w", encoding="utf-8") as fh,
        ):
            fh.write(f"{server}\n{now}\n")
    return fresh


def _drop_hold(cfg: Config) -> None:
    """One hold covers one death; a stale one is dropped, never honoured."""
    with contextlib.suppress(OSError):
        os.unlink(_hold_path(cfg))


def _tries(st: dict[str, Any], name: str) -> int:
    """Revive attempts on `name` in a row. `_server_up` clears the count, nothing else does."""
    return int(((st.get("tries") or {}).get(name) or (0, 0.0))[0])


def _due(cfg: Config, st: dict[str, Any], name: str, now: float) -> bool:
    """Whether the back-off after the last attempt on `name` is over."""
    n = _tries(st, name)
    if not n:
        return True
    # the exponent is bounded first: a large MAX_TRIES must not overflow a float
    wait = _num(cfg, "CCT_AUTOREVIVE_GAP", 30.0) * BACKOFF ** min(n - 1, 10)
    return bool(now >= st["tries"][name][1] + min(wait, BACKOFF_MAX_S))


def _spent(cfg: Config, st: dict[str, Any], name: str) -> bool:
    return _tries(st, name) >= _count(cfg, "CCT_AUTOREVIVE_MAX_TRIES", 3)


def _give_up(cfg: Config, st: dict[str, Any], name: str, now: float) -> None:
    """Leave `name` down for a human; `_tell_stopped` raises the item."""
    st["stopped"] = {**(st.get("stopped") or {}), name: now}
    st["tell"] = True
    _log(cfg, f"{name}: revived {_tries(st, name)} times in a row; left down (bound)", now)


def _post_once(
    cfg: Config, world: World, st: dict[str, Any], key: str, text: str, now: float
) -> bool:
    """Raise a high fyi unless one of this `key` was raised in the last STEADY_S.

    False only when the inbox refused it. The alert is best effort: the revive goes on.
    """
    last = st.get(key)
    if last is not None and now - last < STEADY_S:
        return True
    try:
        items.post(cfg, world, "fyi", text, sender=_SENDER, high=True, clip=True)
    except Exception as e:  # noqa: BLE001 — an inbox that cannot be written must not stop a revive
        _log_new(cfg, f"no inbox item: {e!r}", now)
        return False
    st[key] = now
    return True


def _tell_stopped(cfg: Config, world: World, st: dict[str, Any], now: float) -> None:
    """ONE item for the agents auto revive gave up on; asked again next tick if it failed."""
    names = sorted(st.get("stopped") or {})
    if not st.get("tell") or not names:
        return
    text = (
        f"auto revive STOPPED for {len(names)} agents that kept going down with the tmux server "
        f"or failed to start ({', '.join(names)}). They stay down: find the one that kills tmux "
        f"(`cct autorevive status`, {_log_path(cfg)}), then `cct recover <name> --apply`"
    )
    st["tell"] = not _post_once(cfg, world, st, "told", text, now)


def _sessions(world: World) -> tuple[str, list[str]] | None:
    """(server id, session names) when tmux answers, ("", []) when down, None if wedged."""
    try:
        r = world.tmux.run("list-sessions", "-F", "#{pid}:#{start_time}\t#{session_name}")
    except CctError:
        return None
    if r.returncode != 0 and "protocol version" in (r.stderr or ""):
        return None  # tmux was upgraded under a running server: it lives, this client cannot talk
    if r.returncode != 0:
        return "", []
    rows = [ln.split("\t", 1) for ln in r.stdout.splitlines() if "\t" in ln]
    return (rows[0][0] if rows else ""), [name for _, name in rows]


def _still_runs(server: str, successor: str) -> bool:
    """True while the process of `server` (pid:start_time) is still a tmux server.

    `successor` answers on the socket now, "" for none; given the same pid, it is not the old one.
    Reviving next to a server that lives on would give its agents a second writer.
    """
    pid = server.partition(":")[0]
    if not pid.isdigit() or pid == successor.partition(":")[0]:
        return False
    return lifecycle.is_tmux_server_comm(lifecycle._proc_comm(int(pid)))  # noqa: SLF001


def _ended(cfg: Config, st: dict[str, Any], ident: str, now: float) -> bool:
    """`st["server"]` no longer answers: True when it is dead, False to look again next tick.

    `ident` is the server that answers instead, "" for none: the old one may live on without its
    socket either way. Past CCT_AUTOREVIVE_MAX_AGE there is no more waiting: `_death` then revives
    nothing, and a queued agent that is up in the old server, still running, leaves the queue.
    """
    old = str(st["server"])
    runs = _still_runs(old, ident)
    if not runs or now - float(st.get("ts") or 0) > _num(cfg, "CCT_AUTOREVIVE_MAX_AGE", 600.0):
        up = set(st.get("live") or []) if runs else set()
        dropped = sorted(up & {*(st.get("pending") or []), *(st.get("settle") or {})})
        st["pending"] = [n for n in st.get("pending") or [] if n not in up]
        st["settle"] = {n: due for n, due in (st.get("settle") or {}).items() if n not in up}
        if dropped:
            _log(cfg, f"not revived, still up in tmux server {old}: {', '.join(dropped)}", now)
        if ident:
            _log(cfg, f"tmux server {old} was replaced by {ident} between two ticks", now)
        return True
    if st.get("beside") != ident:  # said once, not every tick
        st["beside"] = ident
        _log(cfg, f"tmux server {ident or '(none)'} answers but {old} still runs: waiting", now)
    return False


def _death(cfg: Config, world: World, st: dict[str, Any], now: float, out: TextIO) -> str:
    """The server in `st["server"]` is gone: decide deliberate or not, queue the revive set.

    Returns the alert to raise ("" for none). Only `st` changes: the caller saves it.
    """
    st["handled"] = st["server"]
    age = now - float(st.get("ts") or 0)
    if _held(cfg, now, str(st.get("server") or "")):
        _log(cfg, "tmux server gone: deliberate (hold marker); nothing revived", now)
        return ""
    if age > _num(cfg, "CCT_AUTOREVIVE_MAX_AGE", 600.0):
        _log(cfg, f"tmux server gone but the last sighting is {age:.0f}s old; nothing revived", now)
        return ""
    was = set(st.get("live") or [])
    found = recover.plan(cfg, world)
    chosen = sorted(
        e["name"]
        for e in found["was_live"]
        if e["kind"] in ("crashed", "orphaned")  # an orphan only needs a pane, not a resume
        and e["name"] in was
        and not _ended_before(cfg, e["name"])
    )
    # A pty holder learns of the dead server a moment after us (2026-12-18: the plan ran at :06,
    # the holders of 18 masters shut their engines down at :07), so their engines still look
    # held. They were alive at the crash: wait for them (bounded), never drop them.
    held = {
        n: now + _num(cfg, "CCT_AUTOREVIVE_SETTLE", 180.0)
        for n in sorted(found["held"])
        if n in was and not _ended_before(cfg, n)
    }
    spent = [n for n in chosen if _spent(cfg, st, n)]
    for n in spent:
        _give_up(cfg, st, n, now)
    chosen = [n for n in chosen if n not in spent]
    if spent and not chosen and not held:
        return ""
    if not chosen and not held:
        _log(cfg, "tmux server gone: no live agent to revive", now)
        return ""
    for p in found["debris"]:
        with contextlib.suppress(OSError):
            os.unlink(p)
    # What an EARLIER death queued and nobody revived yet was never a session of this server, so
    # `was` cannot name it: keep it, ahead of the agents that just died a second time.
    queued: list[str] = list(st.get("pending") or [])
    waiting: dict[str, float] = {**(st.get("settle") or {}), **held}
    if not queued and not st.get("settle"):  # a new incident: count from zero, start at once
        st["revived"], st["refused"] = 0, 0
        st["next_at"] = 0.0
    st["pending"] = [n for n in dict.fromkeys([*queued, *chosen]) if n not in held]
    st["settle"] = {n: due for n, due in waiting.items() if n not in st["pending"]}
    names = sorted({*st["pending"], *st["settle"]})
    text = f"tmux server died unexpectedly: auto-reviving {len(names)} agents ({', '.join(names)})"
    _log(cfg, text, now)
    print(f"cct autorevive: {text}", file=out)
    return text


def _ended_before(cfg: Config, name: str) -> bool:
    """`name` was killed on purpose, or its engine died by itself: not a victim of this death.

    The last session of a host takes its tmux server along, so an engine that crashed there looks
    like a server crash. Its pty holder saw the exit and recorded it: that stays a reported crash.
    A row of the monitor's sweep says only that the pane is gone, which a server crash does too.
    """
    return panegone.is_expected(cfg, name) or panegone.recorded(cfg, name, "holder")


def _settle(cfg: Config, world: World, st: dict[str, Any], now: float) -> None:
    """Move the agents whose holder has gone down since the death into the paced queue.

    One still held after CCT_AUTOREVIVE_SETTLE seconds keeps a live holder/engine on purpose (it
    survived the crash) and is left alone. A held agent is never revived.
    """
    waiting: dict[str, float] = dict(st.get("settle") or {})
    if not waiting:
        return
    found = recover.plan(cfg, world)
    # a holder that noticed the dead server and kept its engine is "orphaned": reattach, not resume
    ready = {e["name"] for e in found["was_live"] if e["kind"] in ("crashed", "orphaned")}
    pending: list[str] = list(st.get("pending") or [])
    for name, deadline in sorted(waiting.items()):
        if name in ready:
            pending.append(name)
            del waiting[name]
            _log(cfg, f"{name}: its holder is down now; queued to revive", now)
        elif name not in found["held"] or now > deadline:
            del waiting[name]
            _log(cfg, f"{name}: not revived (still hosted, or gone for good, after the crash)", now)
    if len(pending) != len(st.get("pending") or []):
        for p in found["debris"]:  # the holders that just died left their files behind
            with contextlib.suppress(OSError):
                os.unlink(p)
        st["pending"] = pending  # `next_at` stands: a late holder does not shorten the gap
    st["settle"] = waiting


def _revive_one(
    cfg: Config, world: World, name: str, out: TextIO, *, spent: bool = False
) -> tuple[str, str]:
    """Revive `name` unless something else already did, alongside `cct <name>` / `cct restart`.

    Returns (verdict, why): "revived", "up" (came up meanwhile), "refused", "stopped", "held" or
    "spent" (`spent`: it is down and out of attempts). The queue can be minutes old, so the agent
    is judged again here: a `cct kill` since then dropped its status record and it stays stopped
    (the expected-gone marker cannot tell: burying a dead pane leaves one too); a holder that
    runs again is waited for, never doubled.

    Under the name's spawn lock (the one `cct <name>` takes), so the two never both start it.
    A dead cell pane kept by remain-on-exit (#1212) is buried first (cause recorded, name freed);
    a name that is live after that was revived by someone else and is left alone.
    """
    try:
        # not 0: `spawnlock.busy` holds the lock for an instant, which is no spawn
        with spawnlock.spawn_lock(cfg, name, wait=0.2, verb="autorevive"):
            panegone.bury(cfg, world, name)
            if world.tmux.has_session(name):
                print(f"  {name}: came up meanwhile", file=out)
                return "up", ""
            found = recover.plan(cfg, world)
            if name in found["held"]:
                return "held", ""
            if not any(
                e["name"] == name and e["kind"] in ("crashed", "orphaned")
                for e in found["was_live"]
            ):
                return "stopped", ""
            if spent:
                return "spent", ""
            said = io.StringIO()
            ok = recover._revive(cfg, world, name, said)  # noqa: SLF001 — recover --apply's path
            out.write(said.getvalue())
            return ("revived", "") if ok else ("refused", " ".join(said.getvalue().split()))
    except CctError as e:  # the lock is held: a `cct <name>` is bringing it up right now
        print(f"  {name}: skipped — {e}", file=out)
        return "refused", str(e)


def _attempt(
    cfg: Config, world: World, st: dict[str, Any], name: str, now: float, out: TextIO
) -> None:
    """Take `name` out of the queue: revive it, or record why not. On disk before and after.

    The attempt is counted BEFORE the launch: one that takes this process down still counts.
    """
    before = dict(st.get("tries") or {})
    spent = _spent(cfg, st, name)
    st["tries"] = {**before, name: [_tries(st, name) + 1, now]}
    _save(cfg, st)
    try:
        did, why = _revive_one(cfg, world, name, out, spent=spent)
    except Exception as e:  # noqa: BLE001 — one agent's failure must not cost the others theirs
        did, why = "failed", repr(e)
    if did not in ("revived", "refused", "failed"):
        st["tries"] = before  # nothing was started
    rest = [n for n in st["pending"] if n != name]
    if did == "failed":
        _log(cfg, f"{name}: revive failed ({why}); queued again, last", now)
        rest.append(name)
    elif did == "spent":
        st["refused"] = int(st.get("refused", 0)) + 1
        _give_up(cfg, st, name, now)
    elif did == "stopped":
        _log(cfg, f"{name}: stopped since the crash; left alone", now)
    elif did == "held":
        due = now + _num(cfg, "CCT_AUTOREVIVE_SETTLE", 180.0)
        st["settle"] = {**(st.get("settle") or {}), name: due}
        _log(cfg, f"{name}: its holder runs again; waiting for it", now)
    elif did == "refused":
        st["refused"] = int(st.get("refused", 0)) + 1
        _log(cfg, f"NOT revived {name}" + (f": {why}" if why else ""), now)
    else:
        st["revived"] = int(st.get("revived", 0)) + 1
        _log(cfg, f"revived {name}", now)
    st["pending"] = rest
    _save(cfg, st)


def _load_gate(
    cfg: Config, world: World, st: dict[str, Any], pending: list[str], now: float, load1: float
) -> tuple[list[str], int]:
    """(`pending`, those that may go now first; how many of them may go) under this load."""
    limit = _num(cfg, "CCT_AUTOREVIVE_MAX_LOAD", max(8.0, float(os.cpu_count() or 0)))
    if load1 <= limit:
        st["waiting"], st["wait_from"] = False, 0.0
        return pending, len(pending)
    if not st.get("waiting") or not st.get("wait_from"):
        text = f"waiting: load1 {load1:.1f} > {limit:g}; {len(pending)} still to revive"
        _log(cfg, text, now)
        st["waiting"], st["wait_from"] = True, now
    kept = recover.waiting_for_pane(cfg, pending)
    pending = [*kept, *(n for n in pending if n not in kept)]
    waited = now - float(st.get("wait_from") or now)
    if kept or waited < _num(cfg, "CCT_AUTOREVIVE_MAX_WAIT", 900.0):
        return pending, len(kept)
    if st["waiting"] != "over":  # said once per wait
        st["waiting"] = "over"
        text = (
            f"load1 is {load1:.1f} (limit {limit:g}) after {waited:.0f}s: reviving the last "
            f"{len(pending)} agents one at a time ({', '.join(pending)})"
        )
        _log(cfg, text, now)
        with contextlib.suppress(CctError):  # the alert is best effort; the revive goes on
            items.post(cfg, world, "fyi", text, sender=_SENDER, high=True, clip=True)
    return pending, 1


def _pump(
    cfg: Config,
    world: World,
    st: dict[str, Any],
    now: float,
    load: Callable[[], float],
    out: TextIO,
) -> None:
    """Revive the next paced batch of `st["pending"]` when its time has come and load allows."""
    pending: list[str] = list(st.get("pending") or [])
    if not pending:
        st["waiting"] = False  # the next incident counts its own wait
    if not pending or now < float(st.get("next_at") or 0):
        return
    # one that just went down again waits out its back-off; the ones behind it do not
    due = [n for n in pending if _due(cfg, st, n, now)]
    if not due:
        return
    due, room = _load_gate(cfg, world, st, due, now, load())
    if not room:
        return
    batch = due[: min(room, _count(cfg, "CCT_AUTOREVIVE_BATCH", 3))]
    began = time.monotonic()
    for name in batch:
        _attempt(cfg, world, st, name, now, out)
    # from the END of the batch, in whole seconds: three slow resumes must not use up the gap
    took = math.floor(time.monotonic() - began)
    st["next_at"] = now + took + _num(cfg, "CCT_AUTOREVIVE_GAP", 30.0)
    if not st["pending"]:
        _log(cfg, f"done: {st.get('revived', 0)} revived, {st.get('refused', 0)} refused", now)


def _server_up(st: dict[str, Any], ident: str, names: list[str], now: float) -> None:
    """Record the server that answers now; forget old attempts and stops."""
    st.update(server=ident, live=names, ts=now)
    waiting = {*(st.get("pending") or []), *(st.get("settle") or {})}
    st["tries"] = {
        n: v
        for n, v in (st.get("tries") or {}).items()
        # held for STEADY_S, or long gone and waiting for nothing (so the file does not grow)
        if now - v[1] < (STEADY_S if n in names else _STOPPED_KEEP_S) or n in waiting - {*names}
    }
    st["stopped"] = {
        n: at
        for n, at in (st.get("stopped") or {}).items()
        if n not in names and now - at < _STOPPED_KEEP_S
    }


def tick(
    cfg: Config,
    world: World,
    *,
    now: float | None = None,
    load: Callable[[], float] = lambda: os.getloadavg()[0],
    out: TextIO | None = None,
) -> None:
    """One watcher pass; see the module doc. A second tick while one runs is skipped."""
    if not enabled(cfg):
        return
    t = time.time() if now is None else now
    out = out or sys.stderr
    privdirs.makedirs(cfg.cct_dir)
    with open(os.path.join(cfg.cct_dir, "autorevive.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        try:
            _pass(cfg, world, t, load, out)
        except Exception as e:
            _log_new(cfg, f"tick failed: {e!r}; the next one goes on with the queue", t)
            raise


def _pass(cfg: Config, world: World, t: float, load: Callable[[], float], out: TextIO) -> None:
    """The body of `tick`, under its lock."""
    st: dict[str, Any] = read_json(_state_path(cfg), {}) or {}
    _forgive(cfg, st, t)
    seen = _sessions(world)
    if seen is None:  # a wedged tmux is not a dead one
        return
    died = bool(st.get("server") and st.get("live") and st["server"] != st.get("handled"))
    if died and not seen[0]:  # a death is handled ONCE: one failed answer must not spend it
        seen = _sessions(world)
        if seen is None:
            return
    ident, names = seen
    gone = died and ident != st["server"]
    if gone and not _ended(cfg, st, ident, t):
        # the queue waits too: a queued agent may be up again in the server that still runs,
        # where neither `has_session` nor (without a pty holder) `recover.plan` can see it
        _save(cfg, st)
        return
    if gone:  # BEFORE the new snapshot: it needs what was live in the OLD server
        alert = _death(cfg, world, st, t, out)
        # the queue is on disk before anything is launched (the first launch starts a new server,
        # and nobody would see this death again), and before the hold marker goes
        _save(cfg, st)
        _drop_hold(cfg)
        if alert:
            _post_once(cfg, world, st, "alerted", alert, t)
    if ident:
        _server_up(st, ident, names, t)
        st.pop("beside", None)
    _settle(cfg, world, st, t)  # also with a new server up: the first revive starts one
    _pump(cfg, world, st, t, load, out)
    _tell_stopped(cfg, world, st, t)
    _save(cfg, st)


def _status(cfg: Config, out: TextIO) -> None:
    st: dict[str, Any] = read_json(_state_path(cfg), {}) or {}
    print(f"autorevive: {'on' if enabled(cfg) else 'OFF (CCT_AUTOREVIVE=off)'}", file=out)
    print(
        f"  tmux server seen: {st.get('server') or '-'}  sessions: {len(st.get('live') or [])}",
        file=out,
    )
    print(f"  pending revive: {', '.join(st.get('pending') or []) or '-'}", file=out)
    print(f"  left down (bound): {', '.join(sorted(st.get('stopped') or {})) or '-'}", file=out)
    print(f"  hold marker: {'yes' if os.path.exists(_hold_path(cfg)) else 'no'}", file=out)


def cmd_autorevive(cfg: Config, world: World, argv: list[str], *, out: TextIO | None = None) -> int:
    """Dispatch `cct autorevive [status | hold | tick]`."""
    out = out or sys.stdout
    verb = argv[0] if argv else "status"
    if verb == "status" and len(argv) <= 1:
        _status(cfg, out)
    elif verb == "hold" and len(argv) == 1:
        hold(cfg)
        print(
            f"autorevive: the next tmux server exit is treated as deliberate for {HOLD_TTL:.0f}s",
            file=out,
        )
    elif verb == "tick" and len(argv) == 1:
        buf = io.StringIO()
        tick(cfg, world, out=buf)
        out.write(buf.getvalue())
    else:
        raise usage("cct: usage: cct autorevive [status | hold | tick]")
    return 0
