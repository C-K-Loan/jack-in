r"""SND-SENTINEL: the unknown-sender alarm (unit G, leg 1).

WHY THIS EXISTS. An `ssh mac 'cct send demo-manager ...'` bypassed the RMT-11 relay and arrived as
`[from unknown-agent]`. Nothing was broken -- the ladder graded it honestly -- and that is the
problem: an honest UNKNOWN is invisible unless somebody happens to read the row. The human's ask was
"u should be getting a DM", so this module turns the rung's verdict into a record plus a nudge.

TWO OUTPUTS, DELIBERATELY UNEQUAL IN STRENGTH:
  * `<CCT_DIR>/alerts.jsonl` -- appended on EVERY unknown sender, never throttled, never
    configurable off. It is the forensic record, and a record with gaps cannot answer "how often".
  * a DM to `CCT_ALERT_TARGET` -- throttled to one per (label, origin-host) per hour and silenced
    entirely by the value "none". It is the nudge, and a nudge that storms gets muted by its
    reader, which costs more than the storm.
The split is the whole design: MEASUREMENT IS UNCONDITIONAL, NOTIFICATION IS RATE-LIMITED.

RE-ENTRY IS PREVENTED STRUCTURALLY, BY TWO DIFFERENT MECHANISMS, because the alarm sends a message
and the send path is what calls the alarm:
  * LOCAL alert -- `messaging.send(..., kind=ALERT_KIND)`, and `note_unknown_sender` returns at its
    first line when `kind` is that value. One hop, no recursion.
  * CROSS-HOST alert -- the relay carries `--from cct-sentinel@<host>`, so rung 1 on the far side
    grades the arrival CLAIMED, and the far side's sentinel never fires because it only fires on
    UNKNOWN. This is NOT belt-and-braces for the local guard: `remote.send`'s surface is FROZEN
    (C8) and cannot carry `kind`, so without an explicit origin a cross-host alert would arrive as
    an unknown sender and trigger the far side's alarm, which would DM back. The throttle would
    bound that ping-pong at roughly one round trip per hour per label, and "bounded by the rate
    limiter" is not the same claim as "cannot happen".

WHY THE ALERT CLAIMS AN IDENTITY AT ALL, when the thing it reports is an unclaimed one: the DM's
author is the SENTINEL, not the unknown agent. Attributing it to `unknown-agent@host-a` would put an
unknown-sender row in the architect's inbox to report an unknown-sender row, which is the exact
confusion the alert exists to end. `cct-sentinel` is CLAIMED, not ESTABLISHED -- the same honest
grade every convention-based identity gets -- and the loop guard does not depend on the `@<host>`
suffix matching a registered alias, which matters because `cfg.host_label` is `host-a-os` here while
peers register this box as `host-a` (the open relay-origin finding).

NEVER FATAL. The sentinel is a side channel on the delivery path; an exception here would turn an
unknown-sender send into a messaging OUTAGE, which is strictly worse than the invisibility it is
fixing. Failures are swallowed and surfaced on stderr, the HUM-03 rule for the notify hook.
"""

from __future__ import annotations

import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import callerenv, sendledger
from . import provenance as provenance_mod
from .errors import EXIT_OK, EXIT_UNCONFIRMED, CctError
from .jsonio import append_jsonl, locked, read_json, write_json_atomic

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = [
    "ALERT_KIND",
    "ALERT_OFF",
    "DAY",
    "SENTINEL_NAME",
    "alerts_path",
    "note_unknown_sender",
    "unknown_recent",
]

# The bus `kind` an alert DM carries. ALSO the local loop guard: see the module docstring.
ALERT_KIND = "alert"
# CCT_ALERT_TARGET value that silences the DM leg while alerts.jsonl keeps writing, so a prod
# storm is muted without a deploy. UNSET is not this: unset means the default target.
ALERT_OFF = "none"
# The alert DM's own author claim. Reserved by convention, not by the registry.
SENTINEL_NAME = "cct-sentinel"
# The ways this box can hand an alert over. A disposition outside this set notifies nobody.
ROUTES = ("relay", "live", "park")
# `_route`'s verdict for a CCT_ALERT_TARGET that is malformed rather than merely absent.
BAD = "bad"
# Row kinds. Counted separately so a failed DM is visible without inflating the incident count.
UNKNOWN_KIND = "unknown-sender"
FAILED_KIND = "alert-failed"
# How much of the offending message the record keeps. Enough to recognise it, short enough that
# alerts.jsonl cannot become a second copy of the bus.
TEXT_HEAD = 120
THROTTLE_WINDOW = 3600.0
DAY = 86400.0


def alerts_path(cfg: Config) -> str:
    """The forensic record. Beside the mapping store, not inside it: host state, not identity."""
    return os.path.join(cfg.cct_dir, "alerts.jsonl")


def _throttle_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "alerts-throttle.json")


def _ts(v: Any) -> float | None:
    """`v` as a timestamp, or None when it is not a real number.

    `bool` is excluded explicitly because it is a subclass of `int`, so a JSON `true` would
    otherwise read as the epoch second 1 -- a throttle entry 56 years stale, silently.
    """
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def _head(text: str) -> str:
    """One line, at most TEXT_HEAD chars, ellipsised when cut so a reader knows it was cut."""
    one = " ".join((text or "").split())
    return one if len(one) <= TEXT_HEAD else one[: TEXT_HEAD - 1] + "…"


def _reserve(cfg: Config, key: str, now: float) -> bool:
    """True when `key` may DM now, which RESERVES its slot for the next THROTTLE_WINDOW.

    RESERVED BEFORE THE ATTEMPT, NOT AFTER IT, and that is a choice with a cost either way. A slot
    taken after a SUCCESSFUL DM would let a persistently failing target retry on every single
    unknown sender -- an ssh storm behind a storm. Taken before, a failed DM burns the hour, so the
    failure is written to alerts.jsonl as its own row rather than being retried silently.

    Read and write under ONE lock: two senders racing the same key must not both see a free slot.
    """
    path = _throttle_path(cfg)
    with locked(path):
        raw = read_json(path, {})
        seen: dict[str, Any] = raw if isinstance(raw, dict) else {}
        last = _ts(seen.get(key))
        if last is not None and 0 <= now - last < THROTTLE_WINDOW:
            return False
        fresh: dict[str, float] = {}
        for k, v in seen.items():
            # PRUNED ON WRITE, and as its own `if` rather than a comprehension filter: a predicate
            # inside a comprehension emits NO branch arcs, so the floor could not see that both
            # sides of it ever ran (measured on this repo, 83 such filters).
            ts = _ts(v)
            if ts is not None and now - ts < THROTTLE_WINDOW:
                fresh[k] = ts
        fresh[key] = now
        write_json_atomic(path, fresh)
        return True


def _body(row: dict[str, Any]) -> str:
    """The DM text. Short, states the action, names the record (ADHD-mode: no narrative)."""
    lines = [
        f"⚠ UNKNOWN SENDER on {row['host']}: '{row['sender']}' → {row['target']}",
        f'   msg: "{row["text"]}"',
    ]
    lines.append(f"   why: {row['why']}")
    cands = row.get("peer_candidates") or []
    if len(cands) > 1:
        # Bare label, several matching aliases. The row may say what the label may not.
        lines.append(f"   peer matched {len(cands)} registered hosts: {', '.join(cands)}")
    lines += [
        "   Likely a direct `ssh <host> 'cct send ...'`, which bypasses the relay and loses the",
        "   sender. Fix: ssh <host> 'CCT_SEND_ORIGIN=<your-session> cct send <name> ...', or the",
        '   relay form: cct send <host>:<name> "..."',
        f"   Every occurrence lands in {row['_record']} (the DM throttles, that file never does).",
    ]
    return "\n".join(lines)


def _route(cfg: Config, world: World, dest: str) -> str:
    """How this box can reach `dest` RIGHT NOW: a ROUTES member, "" (no such agent) or BAD.

    DECIDED BEFORE THE ROW IS WRITTEN so the record states what was actually done, and decided
    AT ALL because of the defect this function exists to prevent: `messaging.send` REVIVES a
    dormant target (`create_session`), so a naive alert would SPAWN A SESSION as a side effect of
    an unidentified send. Three reasons that is wrong, in rising order of seriousness: it lets an
    unauthenticated third party cause process creation on this box; it creates expensive state on
    a box already under whatever storm produced the unknown sender; and it fires inside the test
    suite, where every detached `iso.run("send", ...)` resolves to unknown-agent, so the alarm
    would spawn panes in dozens of unrelated tests.

    A dormant target with a mapping is PARKED instead -- the same mail the `--on-wake` path
    writes, drained when it next wakes. Nothing is lost and nothing is started.
    """
    from . import remote

    if remote.has_host_sep(dest):
        # PARSED HERE, NOT JUST SEPARATOR-MATCHED, and the parse is CAUGHT. `foo@nosuchhost`
        # carries a separator but resolves to no host, and `parse_addr` RAISES on it rather than
        # returning None. Uncaught, that exception reached the outer swallow in
        # `note_unknown_sender` BEFORE the row was appended -- so one bad CCT_ALERT_TARGET
        # silently disabled the forensic record, the one output this unit promises is
        # unconditional. Measured, not theorised: `CCT_ALERT_TARGET=foo@nohost` wrote zero rows.
        try:
            parsed = remote.parse_addr(cfg, dest)
        except CctError:
            return BAD
        return "relay" if parsed else BAD
    if world.tmux.has_session(dest):
        return "live"
    return "park" if world.mapping(dest) else ""


def _deliver(cfg: Config, world: World, dest: str, route: str, body: str) -> int:
    """Hand the alert over by `route`; return the cct rc. Raises too; the caller swallows both.

    `fast=True` ON BOTH SENDING LEGS, and it is load-bearing rather than a preference. The sentinel
    runs INSIDE the offending delivery, so a default send would make an unknown sender's message
    wait on the alert target's next TURN -- up to the full settle budget, serialised, exactly when
    a storm is what put us here. Fast returns once the payload is queued (the SND queued-grace
    verdict), which is the right bar for a notification: the alarm is already durable in
    alerts.jsonl, so the DM only has to be HANDED OVER, not witnessed.

    THE RELAY LEG CANNOT MAKE THE NO-SPAWN PROMISE, and that asymmetry is forced rather than
    chosen: `remote.send`'s surface is FROZEN (C8), so there is no way to tell the far side's
    `cct send` not to revive. A remote alert target may therefore be woken by its own alarm --
    ordinary `cct send` semantics over a hop. Prefer a live manager, or a local target, when that
    matters more than cross-host reach.
    """
    from . import inbox, messaging, names, remote

    if route == "relay":
        # `_route` already proved this parses, so there is no unreachable else-arm here to carry
        # (and none to leave uncovered): the fallback exists only to keep the types honest.
        host, rname = remote.parse_addr(cfg, dest) or ("", "")
        # Validate before ssh, exactly as cmd_send does: a metachar name refuses here.
        names.validate_name(rname, what="remote session name")
        return remote.send(
            cfg, host, rname, body, from_origin=f"{SENTINEL_NAME}@{cfg.host_label}", fast=True
        )
    if route == "park":
        inbox.park(cfg, dest, SENTINEL_NAME, body)
        return EXIT_OK  # a parked row is written or it raises; there is no partial outcome
    # `kind="alert"` IS A LITERAL ON PURPOSE, not `ALERT_KIND`. GR-13 statically enumerates every
    # `send()` call's kind to prove the metric's allow-list equals what the send path can emit, and
    # a named constant is "not statically resolvable" there -- which that rule REPORTS AND FAILS
    # rather than skipping, correctly. The constant still exists for the guard, and SEN-02 asserts
    # the kwarg this call really passes equals it, so the two cannot drift apart silently.
    return messaging.send(
        cfg, world, dest, body, kind="alert", from_override=SENTINEL_NAME, fast=True
    )


def note_unknown_sender(
    cfg: Config,
    world: World,
    *,
    target: str,
    text: str,
    sender: str,
    provenance: str,
    kind: str,
) -> bool:
    """Record an unknown sender and (throttled) notify about it. True when a notification went.

    CALLED AT DELIVERY SITES ONLY -- `send`'s two logging points and `_human_deliver` -- never at
    the ladder's terminal rung, even though that is where UNKNOWN is decided. `lifecycle.py` runs
    the same ladder on every fresh spawn without `--fleet` to pick a spawner label, so a rung-level
    hook would DM once per `cct <name> --new` from a bare shell. The rung decides identity; a
    DELIVERY is the event worth alarming about.
    """
    if kind == ALERT_KIND:
        return False  # LOOP GUARD. First line, before any work: see the module docstring.
    if provenance != provenance_mod.UNKNOWN:
        return False
    try:
        return _fire(cfg, world, target=target, text=text, sender=sender)
    except Exception as e:  # noqa: BLE001 — a side channel must never fail a delivery (HUM-03)
        print(f"cct: sentinel failed (delivery unaffected): {e}", file=sys.stderr)
        return False


def _fire(cfg: Config, world: World, *, target: str, text: str, sender: str) -> bool:
    """The body of `note_unknown_sender`, separated so ONE try/except covers all of it."""
    now = time.time()
    peer = provenance_mod.peer(cfg)
    why = provenance_mod.unknown_why(cfg)
    # The SENDER is told too: an unattributed send used to be silent on the sending side.
    print(f"cct: sent as '{sender}': {why}", file=sys.stderr)
    dest = (cfg.alert_target or "").strip()
    # (label, origin-host) per the brief: one DM an hour about this sender from this box. The
    # label already carries a single-match host, so the key stays stable when both are known.
    key = f"{sender}|{peer.host}"
    # ROUTE, THEN THROTTLE, THEN RECORD, THEN ACT. Routing first keeps an unreachable target from
    # burning the hour's one slot, so the first alert after the config is fixed is not eaten by a
    # reservation made while nothing could be notified.
    route = ""
    if dest == ALERT_OFF or not dest:
        disposition = "off"
    else:
        route = _route(cfg, world, dest)
        if route not in ROUTES:
            # Two different operator problems, kept apart because the fixes differ: BAD is a
            # malformed CCT_ALERT_TARGET, "" is a well-formed name with no agent behind it.
            disposition = "bad-target" if route == BAD else "no-target"
        elif _reserve(cfg, key, now):
            disposition = route
        else:
            disposition = "throttled"
    row = {
        "ts": now,
        "kind": UNKNOWN_KIND,
        "host": cfg.host_label,
        "sender": sender,
        "target": target,
        "provenance": provenance_mod.UNKNOWN,
        "peer_candidates": list(peer.candidates),
        "why": why,
        "caller": callerenv.caller_engine(cfg.env),
        "pid": os.getpid(),
        "text": _head(text),
        "dm": disposition,
    }
    # WRITTEN BEFORE THE DM IS ATTEMPTED. The record is the thing that must survive; a DM that
    # raises must not take the evidence of the incident with it.
    append_jsonl(alerts_path(cfg), row)
    # A notification goes out only when the disposition IS one of the routes; "off", "throttled",
    # "no-target" and "bad-target" are the four ways it is not, and then the record is the whole
    # output. Membership, not inequality, so a fifth disposition cannot become routable by name.
    if disposition not in ROUTES:
        return False
    try:
        with (
            sendledger.stash()
        ):  # the alert is a send of its own: it must not claim the caller's id
            rc = _deliver(cfg, world, dest, route, _body({**row, "_record": alerts_path(cfg)}))
    except Exception as e:  # noqa: BLE001 — same side-channel rule, one rung down
        return _failed(cfg, dest, key, route, str(e))
    # THE rc IS CONSUMED, NOT MERELY RETURNED TO NOBODY. `remote.send` and `messaging.send` report
    # failure as an EXIT CODE, not an exception, so the first version recorded "relay" for an
    # alert that never left the box. OK and UNCONFIRMED are both success here: with `fast=True`,
    # UNCONFIRMED means the payload is QUEUED in the pane, which is delivery for a notification.
    if rc not in (EXIT_OK, EXIT_UNCONFIRMED):
        return _failed(cfg, dest, key, route, f"rc {rc}")
    return True


def _failed(cfg: Config, dest: str, key: str, route: str, why: str) -> bool:
    """Record an alert that did not reach its target, and say so on stderr. Always False.

    ITS OWN ROW KIND, so a notification failure is visible to a reader of the record without
    inflating `unknown_recent`, which answers "how many unknown senders", not "how many alerts".
    """
    append_jsonl(
        alerts_path(cfg),
        {
            "ts": time.time(),
            "kind": FAILED_KIND,
            "dest": dest,
            "route": route,
            "key": key,
            "error": why,
        },
    )
    from . import errlog

    errlog.note(cfg, "alerts", "sentinel alert not delivered", f"dest={dest} route={route}: {why}")
    print(
        f"cct: sentinel alert to '{dest}' failed ({why}); recorded, delivery unaffected",
        file=sys.stderr,
    )
    return False


def unknown_recent(cfg: Config, window: float = DAY) -> int:
    """Unknown-sender rows inside `window` seconds, or 0 when the record is absent/unreadable.

    COUNTS `UNKNOWN_KIND` ONLY, so a failed-DM row cannot inflate the number a human reads as
    "how many unknown senders". Missing file = 0 incidents, which is the truth on a fresh box.
    """
    path = alerts_path(cfg)
    cutoff = time.time() - window
    n = 0
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                row = _row(line)
                ts = _ts(row.get("ts"))
                if row.get("kind") == UNKNOWN_KIND and ts is not None and ts >= cutoff:
                    n += 1
    except OSError:
        return 0
    return n


def _row(line: str) -> dict[str, Any]:
    """One parsed jsonl line, or {} for a torn/corrupt one (never fatal to a count)."""
    import json

    try:
        obj = json.loads(line)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}
