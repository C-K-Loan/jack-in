"""cct broadcast — deliver one message to many targets, BOUNDED-PARALLEL (BRC).

Delivery goes through the global throttle, which is still the rate limit: every
send() takes the send lock for its type+Enter, so the TYPING is serialized no
matter how many workers run. What overlaps is the expensive part, the per-target
VERIFY, which needs no lock.

THIS USED TO BE SEQUENTIAL, and the reason given was "the throttle serializes" —
true of the typing (~0.5 s under the lock) and false of the cost. Measured
complaint (architect, fleet report #3): 20 busy targets at ~15 s each is 5
minutes of wall clock for one broadcast. The anti-pattern the old comment here
warned about is the dashboard /broadcast BYPASS — delivering without taking the
throttle at all — and that is still forbidden; overlapping DIFFERENT targets,
each through the lock, is a different thing.

EXACTLY-ONCE IS A PER-TARGET PROPERTY — one pane, one payload, one Enter,
enforced by the throttle plus send()'s own enter-at-most-once — so overlapping
different targets cannot weaken it. One dead target never aborts the rest; each
delivery logs its own kind=broadcast bus record, and the bus is
append-under-flock, so concurrent rows are safe.

The fan-out is BOUNDED (cfg.broadcast_workers, CCT_BROADCAST_WORKERS) and the
report is in TARGET order, never completion order, so a broadcast summary can be
diffed between runs.
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from . import mapping as mapping_mod
from . import sendkeys
from .errors import (
    EXIT_BLOCKED,
    EXIT_CONTESTED,
    EXIT_FAILED,
    EXIT_HELD,
    EXIT_IN_PROGRESS,
    EXIT_NEEDS_LOGIN,
    EXIT_OK,
    EXIT_QUEUED,
    EXIT_UNCONFIRMED,
    EXIT_USAGE,
    CctError,
    failed,
    usage,
)
from .messaging import refuse_control_chars, send
from .monitor import is_grid

if TYPE_CHECKING:
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = ["broadcast"]

_STATUS = {  # one member's rc -> the word the --json row carries
    EXIT_OK: "delivered",
    EXIT_USAGE: "usage",
    EXIT_BLOCKED: "blocked",
    EXIT_FAILED: "failed",
    EXIT_NEEDS_LOGIN: "needs_login",
    EXIT_UNCONFIRMED: "delivered_unconfirmed",
    EXIT_CONTESTED: "contested",
    EXIT_HELD: "held",
    EXIT_QUEUED: "queued",
    EXIT_IN_PROGRESS: "in_progress",
}


def _resolve_targets(
    cfg: Config,
    world: World,
    *,
    fleet: str | None = None,
    all_live: bool = False,
    tag: str | list[str] | None = None,
    names: list[str] | None = None,
    out: TextIO | None = None,
) -> tuple[list[str], list[str]]:
    """Return (deliver_now, skippable_dormant).

    Explicit names are ALWAYS attempted (send() resumes or fails per target) —
    the dormant-skip notice is a BULK-selection nicety (fleet/tag/all) only,
    never a way to silently drop a target the operator named.
    """
    live = set(world.tmux.list_session_names())
    self_name = _self(cfg, world)

    if all_live:
        return sorted(n for n in live if not is_grid(n) and n != self_name), []

    if names:  # explicit list: attempt all — ONCE each (`--names a a` used to deliver twice)
        return list(dict.fromkeys(names)), []

    from .tags import matches

    tags = tag if isinstance(tag, (list, tuple)) else ([tag] if tag else [])
    picked: list[str] = []
    dormant: list[str] = []
    # ONE query, not one SQLite open per name. Its keys ARE the active names, sorted: asking
    # `all_names` as well was a second read of the whole table.
    listing = mapping_mod.load_all_listing(cfg)
    for n in listing:
        m = listing.get(n) or {}
        if fleet and m.get("fleet") != fleet:
            continue
        if tags and not matches(m.get("tags"), tags):  # multiple --tag = OR
            continue
        if n == self_name:  # its pane is busy running this: the send would wait, then fail
            print(f"cct broadcast: not sending to yourself ('{n}')", file=out or sys.stderr)
            continue
        (picked if n in live else dormant).append(n)
    return sorted(set(picked)), sorted(set(dormant))


def _elsewhere(cfg: Config, fleet: str | None) -> str:
    """What a fleet broadcast does NOT reach: the fleet's members on other hosts ('' for none)."""
    from . import db, remote, remotels

    if not fleet:
        return ""
    if not db.enabled(cfg, "mappings"):
        if not remote.list_hosts(cfg):
            return ""
        return "cct broadcast: only this host's members were targeted; other hosts not checked"
    far = sorted(
        f"{e['host']}:{e['name']}" for e in remotels.remote_agents(cfg) if e["fleet"] == fleet
    )
    if not far:
        return ""
    return (
        f"cct broadcast: {len(far)} member(s) on other hosts NOT reached ({', '.join(far)}) "
        "— use `cct send <host>:<name>`"
    )


def _say(line: str, out: TextIO) -> None:
    if line:
        print(line, file=out)


def _report(
    results: list[tuple[str, int, str, bool]],
    *,
    dedup_key: str | None,
    as_json: bool,
    out: TextIO,
) -> int:
    """Print the per-member verdicts (and the --json rows); return the broadcast's exit code."""
    ok = [n for n, rc, _err, _again in results if rc == EXIT_OK]
    unconfirmed = [n for n, rc, err, _again in results if rc == EXIT_UNCONFIRMED and not err]
    running = [n for n, rc, _err, _again in results if rc == EXIT_IN_PROGRESS]
    failed_targets = [
        (n, rc, err)
        for n, rc, err, _again in results
        if rc not in (EXIT_OK, EXIT_IN_PROGRESS) and n not in unconfirmed
    ]
    for n in unconfirmed:
        print(f"  ? {n}: delivered-unconfirmed (rc 5 — typed, no transcript proof)", file=out)
    for n in running:
        print(f"  … {n}: in progress (an earlier send with this key is still running)", file=out)
    for n, rc, err in failed_targets:
        if rc == EXIT_HELD and not err:  # #129: the target's harness holds it; nothing to retry
            print(
                f"  ✗ {n}: held-by-inbound-gate (rc 8: reached its harness, not Claude)", file=out
            )
            continue
        print(f"  ✗ {n}: {err or f'rc {rc}'}", file=out)
    print(
        f"cct broadcast: {len(ok)} ok, {len(failed_targets)} failed"
        + (f", {len(unconfirmed)} unconfirmed" if unconfirmed else "")
        + (f", {len(running)} in progress" if running else ""),
        file=out,
    )
    # a member whose message is queued or held (rc 5 with a reason, 8, 9) still gets it: naming it
    # here would deliver it twice
    retry = [t for t in failed_targets if sendkeys.retryable(t[1])]
    if retry and (ok or unconfirmed or len(retry) < len(failed_targets)):
        print(f"cct broadcast: {_retry_advice(retry, dedup_key)}", file=out)
    if as_json:
        rows = [
            {
                "name": n,
                "rc": rc,
                "status": _STATUS.get(rc, "error"),
                **({"error": err} if err else {}),
                **({"deduplicated": True} if again else {}),
            }
            for n, rc, err, again in results
        ]
        print(json.dumps({"results": rows}))
    # rc 3 if anything failed outright; rc 12 if nothing failed but a member's first send with
    # this key is still running (no verdict yet: rc 0 would read as delivered); rc 5 if the only
    # shortfall is unconfirmed delivery (it most likely landed, the proof did not).
    if failed_targets:
        return EXIT_FAILED
    if running:
        return EXIT_IN_PROGRESS
    return EXIT_UNCONFIRMED if unconfirmed else EXIT_OK


def _key_sender(cfg: Config, world: World, dedup_key: str | None) -> str:
    """Whose key it is ("" without one): one refusal up front, not one per member."""
    if dedup_key is None:
        return ""
    sender = sendkeys.owner(cfg, world)
    sendkeys.check(dedup_key)
    return sender


def _retry_advice(failed_targets: list[tuple[str, int, str]], dedup_key: str | None) -> str:
    """How to retry a partly failed broadcast without typing anything twice."""
    if dedup_key is not None:
        return "the same command again retries safely (--dedup-key skips who already got it)"
    who = " ".join(n for n, _rc, _err in failed_targets)
    return f"do NOT repeat the whole broadcast; retry only: cct broadcast {who} -- <message>"


def _self(cfg: Config, world: World) -> str:
    from .lifecycle import self_session_name

    return self_session_name(cfg, world)


def broadcast(
    cfg: Config,
    world: World,
    msg: str,
    *,
    fleet: str | None = None,
    all_live: bool = False,
    tag: str | list[str] | None = None,
    names: list[str] | None = None,
    high: bool = False,
    wake: bool = False,
    on_wake: bool = False,
    out: TextIO | None = None,
    dedup_key: str | None = None,
    as_json: bool = False,
) -> int:
    """Deliver `msg` to every matched target, bounded-parallel; return the exit code."""
    out = sys.stderr if out is None else out
    if not msg or not msg.strip():
        raise usage("cct broadcast: empty message")
    # ONCE, UP FRONT, as a usage error: send() refuses the body too, but inside the per-target
    # guard that would turn one bad byte into N "failed" rows and rc 3 (retryable) for a body
    # that is permanently invalid.
    refuse_control_chars(msg)
    sender = _key_sender(cfg, world, dedup_key)
    live, dormant = _resolve_targets(
        cfg, world, fleet=fleet, all_live=all_live, tag=tag, names=names, out=out
    )
    targets = list(live)
    if wake:
        from . import headless

        listing = mapping_mod.load_all_listing(cfg)
        # CALLS (r1 finding 4): a pane-less member needs no uuid to revive — send() STORES
        # into its inbox — so it is a --wake target like any other. The uuid filter exists
        # because a REVIVE needs one; excluding kind=call on it made the call master the one
        # fleet member a fleet-wide wake send could never reach.
        targets += [
            n
            for n in dormant
            if (listing.get(n) or {}).get("uuid") or headless.is_headless(listing.get(n))
        ]
    elif on_wake:
        # INB/F1 (reviewer-measured at f1ff866: 0 of 2 parked under --fleet AND under --tag,
        # rc 3, while the explicit-name form parked 2 of 2). TARGET SELECTION HAPPENS HERE,
        # before send() ever runs, and it consulted only `wake` -- so threading on_wake down to
        # send() parked nothing on the bulk selectors, which are the documented headline use
        # ("standing list of updates" at fleet scale) and the shape fleets-tags.md advertises.
        #
        # NO uuid FILTER, unlike the wake branch: that filter is there because a REVIVE needs a
        # uuid to resume from, and a park revives nothing. send()'s own `if not m` refusal is the
        # only precondition, and every name from mapping_mod.all_names has a mapping by
        # construction.
        targets += dormant
    elif dormant:
        from . import headless

        listing = mapping_mod.load_all_listing(cfg)
        paneless = [n for n in dormant if headless.is_headless(listing.get(n))]
        print(
            f"cct broadcast: skipping {len(dormant)} dormant member(s) "
            f"({', '.join(dormant)}) — use --wake to resume+deliver"
            + (
                f" (pane-less {', '.join(paneless)}: --wake STORES into its inbox, no resume)"
                if paneless
                else ""
            ),
            file=out,
        )
    elsewhere = _elsewhere(cfg, None if all_live or names else fleet)
    if not targets:
        _say(elsewhere, out)
        raise failed("cct broadcast: no targets matched (empty target set)")

    # BOUNDED-PARALLEL FAN-OUT (architect, fleet report #3). This was sequential "because the
    # throttle serializes", which is true of the TYPING and false of the cost: the throttle is
    # held for the type+Enter (~0.5 s) while the expensive part is the per-target VERIFY, which
    # needs no lock at all. Measured complaint: 20 busy targets at ~15 s each is 5 minutes of
    # wall clock for one broadcast. Exactly-once is a PER-TARGET property — one pane, one
    # payload, one Enter, enforced by the throttle plus send()'s own enter-at-most-once — so
    # overlapping DIFFERENT targets cannot weaken it. The bus is append-under-flock
    # (`append_jsonl`), so concurrent rows are safe too.
    #
    # ONE PATH, NOT TWO: max_workers=1 reproduces the old sequential behaviour exactly, so there
    # is no second branch to leave uncovered — tonight's race-branch lesson applied to a knob.
    # Each worker builds its OWN World: it holds only cfg and a Tmux wrapper and every method is
    # a fresh read, so sharing would be safe today, but a per-worker instance makes that
    # independent of a future cache rather than dependent on its absence.
    def _one(n: str) -> tuple[str, int, str, bool]:
        from .resolve import World as _World  # local: resolve is a TYPE_CHECKING-only import here

        def run() -> int:
            return send(
                cfg, _World(cfg), n, msg, high=high, kind="broadcast", on_wake=on_wake, tree=""
            )

        try:
            if dedup_key is None:
                rc, again = run(), False
            else:  # the key is per member: a retry types only into those not reached yet
                rc, again = sendkeys.once(
                    cfg, run, sender=sender, key=dedup_key, target=n, msg=msg, scope=n
                )
        except CctError as e:  # per-target guard: one dead target never aborts the broadcast
            return n, e.exit_code, str(e), False
        # THE RETURN CODE IS THE VERDICT, and it was being thrown away. send() does not raise
        # for every non-delivery: rc 5 (delivered-UNCONFIRMED: typed, Enter fired, no transcript
        # proof) comes back as a plain return, and a broadcast that read "typed" as "ok" told
        # the operator 20 ok when 20 sends had no confirmation at all. Carry the rc through so
        # the summary and the exit code say what send() said.
        return n, rc, "", again

    workers = max(1, min(cfg.broadcast_workers, len(targets)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(_one, targets))  # ex.map preserves TARGET order: stable output
    rc = _report(results, dedup_key=dedup_key, as_json=as_json, out=out)
    _say(elsewhere, out)
    return rc
