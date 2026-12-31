"""`cct recover`: after a crash, show what was live, clear stale debris, revive on request.

The evidence for "was live" is each agent's last status record (state working/waiting/blocked/
idle, reported within --since hours) on a mapping that nothing hosts now. A tmux host or a live
pty holder/engine process always wins: anything live now is never listed, cleared or revived.
Debris is a pty record whose holder AND engine are both dead; its socket/record files are what
make a plain-killed agent look "pty-held". Dry-run by default; --apply acts.

Not every listed agent crashed: one that ended with `/exit` also keeps an idle record. A pty
holder leaves an `<ident>.exited` marker ONLY when its engine ended by itself with status 0; a
SIGTERM/reboot, an engine killed by a signal and a SIGKILLed holder leave none (the process
record is dropped on every orderly path, so its absence proves nothing). So a pty agent WITH the
marker EXITED and any other CRASHED. `--apply` revives the crashed ones;
the exited need `--include-exited` (or their name). A non-pty agent leaves no such evidence and
counts as crashed, as before.

`--apply` launches one agent at a time but confirms up to `_IN_FLIGHT` together, and prints one
line as each settles.
"""

from __future__ import annotations

import calendar
import contextlib
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import fleet, lifecycle, mapping, ptyholder, ptyhost, spawnlock, status
from .errors import EXIT_FAILED, EXIT_OK, AlreadyUpError, CctError, failed, usage

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = ["cmd_recover", "plan"]

_WAS_LIVE = ("working", "waiting", "blocked", "idle")
_SINCE_HOURS = 24.0
# launched but not yet confirmed at once: bounds how many engines start together on a host
_IN_FLIGHT = 4
# every file the pty holder keeps for one ident, except its append-only log
_DEBRIS_SUFFIXES = (".json", ".sock", ".holder", ".modes.json")


def _epoch(stamp: str) -> float:
    try:
        return float(calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return 0.0


def _held(cfg: Config, name: str, m: dict[str, Any]) -> bool:
    """A surviving holder or engine process owns the agent (never touch it)."""
    return lifecycle.engine_alive(cfg, name, m)


def _orphaned(cfg: Config, m: dict[str, Any], name: str) -> bool:
    """The tmux server died but the engine lives on, waiting for a pane (PR-2)."""
    return bool(m.get("pty")) and bool(ptyholder.orphan_record(cfg, mapping.session_ident(m, name)))


def waiting_for_pane(cfg: Config, names: list[str]) -> list[str]:
    """Those of `names` whose engine still runs: reviving one starts no engine."""
    scan = fleet.scan_mappings(cfg)
    return [n for n in names if _orphaned(cfg, scan.get(n) or {}, n)]


def _debris(cfg: Config, live_idents: set[str], names: dict[str, str] | None = None) -> list[str]:
    """Paths of pty files whose process record names only dead processes.

    `names` maps an ident to its agent. One being spawned right now is left alone: its new holder
    binds the socket BEFORE it rewrites the dead holder's record.
    """
    out: list[str] = []
    try:
        entries = sorted(os.listdir(cfg.pty_dir))
    except OSError:
        return out
    for fn in entries:
        if not fn.endswith(".json") or fn.endswith(".modes.json"):
            continue
        ident = fn[: -len(".json")]
        if ident in live_idents:
            continue
        try:
            held = ptyhost.holder_pid(cfg, ident) or ptyhost.engine_pid(cfg, ident)
        except CctError:  # an ident the supervisor would refuse is not a record of ours
            continue
        if held or spawnlock.busy(cfg, (names or {}).get(ident, "")):
            continue
        for suffix in _DEBRIS_SUFFIXES:
            path = os.path.join(cfg.pty_dir, ident + suffix)
            if os.path.lexists(path):
                out.append(path)
    return out


def plan(cfg: Config, world: World, *, since_hours: float = _SINCE_HOURS) -> dict[str, Any]:
    """{'was_live': [{name, state, age_s, cwd, kind}], 'debris': [paths], 'held': [names]}.

    `held` are agents that look live by their status record but whose pty holder/engine process
    still runs (not listed, never touched). Right after a tmux server death that is a race: the
    holders notice the lost face a moment later and shut their engines down.
    """
    live = set(world.live_names())
    scan = fleet.scan_mappings(cfg)
    now = time.time()
    was_live: list[dict[str, Any]] = []
    held_idents: set[str] = set()
    held_names: list[str] = []
    for name, m in sorted(scan.items()):
        if name in live:
            continue
        if _orphaned(cfg, m, name):
            # a LIVE engine without a pane: not a crash, a view lost -- `--apply` reattaches it
            was_live.append(
                {
                    "name": name,
                    "state": "orphaned",
                    "age_s": 0,
                    "cwd": m.get("cwd"),
                    "kind": "orphaned",
                }
            )
            held_idents.add(mapping.session_ident(m, name))
            continue
        rec = status.record(cfg, name, str(m.get("uuid") or ""))
        state = str(rec.get("state") or "")
        age = now - _epoch(str(rec.get("updated_at") or ""))
        eligible = state in _WAS_LIVE and age <= since_hours * 3600 and bool(m.get("uuid"))
        if _held(cfg, name, m):
            held_idents.add(mapping.session_ident(m, name))
            if eligible:
                held_names.append(name)
            continue
        if eligible:
            ident = mapping.session_ident(m, name)
            exited = bool(m.get("pty")) and os.path.lexists(ptyhost.exited_path(cfg, ident))
            was_live.append(
                {
                    "name": name,
                    "state": state,
                    "age_s": int(age),
                    "cwd": m.get("cwd"),
                    "kind": "exited" if exited else "crashed",
                }
            )
    names = {mapping.session_ident(m, name): name for name, m in scan.items()}
    debris = _debris(cfg, held_idents, names)
    return {"was_live": was_live, "debris": debris, "held": held_names}


def _debris_of(cfg: Config, names: list[str], paths: list[str]) -> list[str]:
    """The `paths` that belong to one of `names`."""
    idents = {mapping.session_ident(mapping.load_listing(cfg, n) or {}, n) for n in names}
    mine = {ident + suffix for ident in idents for suffix in _DEBRIS_SUFFIXES}
    return [p for p in paths if os.path.basename(p) in mine]


def _revive(cfg: Config, world: World, name: str, out: TextIO) -> bool:
    """Revive one agent, blocking until it is confirmed; False when it was refused."""
    ok, note = lifecycle.run_steps(_revive_steps(cfg, world, name))
    if note:
        print(f"  {name}: {note}", file=out)
    return ok


def _revive_steps(cfg: Config, world: World, name: str) -> Generator[float, None, tuple[bool, str]]:
    """Resume one agent exactly as `cct restore` does; returns (revived, what to say about it).

    A stepped launch (`lifecycle.create_session_steps`): each yield is a confirm-poll pause.

    "Revived" now means PROVEN (P0, 12-21 host-A): the launch asserts the tmux session is
    live afterwards, so an engine that refuses its argv and dies — the vibe `--resume
    --model` refusal — is reported NOT revived instead of counted. An engine that cannot
    resume at all is started FRESH in the same cwd, and the note says so.
    """
    from .resolve import SpawnArgs

    m = mapping.load_listing(cfg, name) or {}
    launched: dict[str, Any] | None = None  # bound on EVERY arm: a rival wake raises below
    note = ""
    try:
        res = lifecycle._resume_res(cfg, m, name)  # noqa: SLF001 — restore's own resume path
        launched = yield from lifecycle.create_session_steps(
            cfg, world, res, SpawnArgs(detach=True)
        )
    except AlreadyUpError:  # a rival wake got there first: it is up, which is what was asked
        note = "came up meanwhile"
    except CctError as e:
        return False, f"NOT revived — {e}"
    if launched and launched.get("resume_status") == "fresh-fallback":
        uuid = str(m.get("uuid") or "")  # the DROPPED id: the one the engine could not resume
        note = (
            f"revived FRESH in {launched.get('cwd')} — the engine could not resume "
            f"{'uuid ' + uuid if uuid else 'its session'}; the old conversation is not in the "
            f"new pane"
        )
    with contextlib.suppress(OSError, CctError):  # a revived agent is not "exited" any more
        os.unlink(ptyhost.exited_path(cfg, mapping.session_ident(m, name)))
    return True, note


def _step(
    steps: Generator[float, None, tuple[bool, str]],
) -> tuple[float, tuple[bool, str] | None]:
    """One step: (pause before the next, None) while confirming, (0, verdict) once settled."""
    try:
        return next(steps), None
    except StopIteration as done:
        return 0.0, done.value
    except Exception as e:  # noqa: BLE001 -- one agent's bug must not end the others' revive
        return 0.0, (False, f"NOT revived — {type(e).__name__}: {e}")


def _revive_all(cfg: Config, world: World, names: list[str], out: TextIO) -> list[str]:
    """Revive `names`, confirming up to `_IN_FLIGHT` together; returns the refused, in order.

    One thread: launches stay serial (tmux server start, mapping writes), only the confirm
    waits overlap. Each agent keeps its own spawn lock until it settles.
    """
    queue = list(names)
    flying: dict[str, Generator[float, None, tuple[bool, str]]] = {}
    refused: set[str] = set()
    settled = 0
    while queue or flying:
        while queue and len(flying) < _IN_FLIGHT:
            name = queue.pop(0)
            flying[name] = _revive_steps(cfg, world, name)
        pauses: list[float] = []
        for name, steps in list(flying.items()):
            pause, result = _step(steps)
            if result is None:
                pauses.append(pause)
                continue
            del flying[name]
            ok, note = result
            if not ok:
                refused.add(name)
            settled += 1
            print(f"  [{settled}/{len(names)}] {name}: {note or 'revived'}", file=out, flush=True)
        if pauses and not (queue and len(flying) < _IN_FLIGHT):  # a free slot launches at once
            time.sleep(min(pauses))
    return [n for n in names if n in refused]


def _need_tmux(world: World) -> None:
    """A tmux that cannot be asked is not "nothing is live"."""
    if why := world.tmux.unreadable():
        raise failed(f"cct recover: cannot ask tmux what is live, so nothing is listed: {why}")


def cmd_recover(cfg: Config, world: World, argv: list[str], *, out: TextIO | None = None) -> int:
    """Dispatch `cct recover [name...] [--apply] [--include-exited] [--since H]`."""
    out = out or sys.stdout
    apply = "--apply" in argv
    include_exited = "--include-exited" in argv
    since = _SINCE_HOURS
    rest: list[str] = []
    it = iter([a for a in argv if a not in ("--apply", "--include-exited")])
    for a in it:
        if a == "--since":
            try:
                since = float(next(it, ""))
            except ValueError:
                raise usage("cct recover: --since needs a number of hours") from None
        elif a.startswith("-"):
            raise usage(
                "cct: usage: cct recover [<name>...] [--apply] [--include-exited] [--since <hours>]"
            )
        else:
            rest.append(a)
    _need_tmux(world)
    found = plan(cfg, world, since_hours=since)
    known = {e["name"] for e in found["was_live"]}
    kind = {e["name"]: e["kind"] for e in found["was_live"]}
    # named agents are explicit intent; the bulk revive takes only what crashed unless asked
    chosen = list(dict.fromkeys(rest)) or sorted(
        n for n in known if include_exited or kind[n] in ("crashed", "orphaned")
    )
    skipped = [] if rest else sorted(known - set(chosen))
    for n in rest:
        if n not in known:
            raise usage(f"cct recover: '{n}' was not live before the crash (or is live now)")
    if rest:  # named agents: the files of the others are not this command's to touch
        found["debris"] = _debris_of(cfg, rest, found["debris"])
    print(f"# was live before the crash ({len(known)}) — not hosted now", file=out)
    for e in found["was_live"]:
        tag = {"crashed": "", "orphaned": "  [engine alive, needs a pane]"}.get(
            e["kind"], "  [exited on its own]"
        )
        print(
            f"  {e['name']:28} {e['state']:8} {e['age_s'] // 60:>5}m ago  {e['cwd']}{tag}", file=out
        )
    print(f"# stale pty debris ({len(found['debris'])} files)", file=out)
    for p in found["debris"]:
        print(f"  {p}", file=out)
    if not apply:
        print(
            "dry run — `cct recover --apply` clears the debris and revives the crashed above"
            + (f" ({len(skipped)} exited on their own: --include-exited)" if skipped else ""),
            file=out,
        )
        return EXIT_OK
    for p in found["debris"]:
        with contextlib.suppress(OSError):
            os.unlink(p)
    bad = _revive_all(cfg, world, chosen, out)
    from . import autorevive  # lazy: it imports this module

    autorevive.person_started(cfg, world, *(n for n in chosen if n not in bad))
    return _summary(chosen, bad, skipped, out)


def _summary(chosen: list[str], bad: list[str], skipped: list[str], out: TextIO) -> int:
    """The closing lines of `--apply`, and its exit code."""
    if skipped:
        print(f"cct recover: left {len(skipped)} that exited on their own: {skipped}", file=out)
    if bad:
        print(f"cct recover: NOT revived: {', '.join(bad)}", file=out)
    print(f"cct recover: {len(chosen) - len(bad)} revived, {len(bad)} refused", file=out)
    return EXIT_FAILED if bad else EXIT_OK
