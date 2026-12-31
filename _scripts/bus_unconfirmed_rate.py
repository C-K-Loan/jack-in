#!/usr/bin/env python3
"""Unconfirmed/queued/parked send rate from the bus. NOT the IDLE-BG acceptance measurement.

usage: bus_unconfirmed_rate.py [--since ISO8601] [--to NAME]

WHAT THIS IS NOT, first, because it was filed as the wrong thing and whoever runs it reads these
lines rather than TEST_SPEC §50: these figures are NOT the idle-bg fix's before-number. That fix
addressed a refusal inside `_Progress.tick()` which, until it was marked `_bounced`, wrote no
ledger row and no bus row — so the quantity it fixed was recorded in NO store. Every row counted
here, numerator AND denominator, is a send whose text WAS typed, i.e. one where `_settle` returned
and `classify` did not say cooking: a CONFIRMATION failure, not a reachability one. It was also
confounded in the fix's favour, since a previously-bouncing send that now goes through lands as a
confirmed no-status row and inflates the denominator. Measure idle-bg by settle-timeout BOUNCES
instead (ledger, reason "settle-timeout"), which nothing else produces.

WHY A SCRIPT ANYWAY: any before/after comparison of a bus quantity has to use the same query on
both halves, and the halves are taken days apart by different people. A remembered query is not
the same query.

THE WINDOW IS THE WHOLE ARGUMENT. Measured 2026-10-05, the same target gives:

    design-master, last ~2 days                 65/71  = 91.5% unconfirmed
    design-master, since the evening's gates     46/46  = 100%
    design-master, ALL TIME                      65/695 = 9.4%   <- under a "<10%" target already

So an all-time measurement passes a "<10%" bar before anything is fixed, and a windowed "after"
compared against an all-time "before" is two different quantities wearing one name. Pass --since
for both halves, with the same window length.

The fleet figure moves the same way and for the same reason: all-time it is 205/23664 = 0.9%
unconfirmed, but in the recent window it is 24-49% — because many agents now run background work,
which is precisely the state this defect misreads. So the fix should move the FLEET number too,
which is a stronger prediction than moving one target's.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from typing import Any

# The kinds that CAN CARRY A PANE-DELIVERY STATUS. Everything else on the bus is a lifecycle
# event or a human-feed message, not a pane delivery, so it can be neither confirmed nor
# unconfirmed. An ALLOW-list, not a deny-list: a new non-send kind is then excluded by default,
# which is the direction that fails safe. `inbox-drain` is exactly the case a deny-list missed.
#
# `dm` WAS IN THIS SET AND DID NOT BELONG. It is the HUMAN FEED -- monitor.py logs a login alert
# with to="human" -- so it never injects into an agent pane and cannot carry a delivery status.
# Measured on the live bus: 779 dm rows, ZERO with delivered-unconfirmed or delivered-queued,
# 779 of 779 status-absent, targets human 371 / user 237 / projects 171. All 779 were landing in
# the `confirmed` remainder: the same defect the 736 lifecycle rows had, on a larger population.
#
# PROVABLY COMPLETE from the code rather than inferred from the data, which matters because the
# data census is what misled us: `_UNCONFIRMED` and `_QUEUED` are defined ONLY in cct/messaging.py,
# whose `send()` defaults `kind="send"` with exactly one override anywhere -- broadcast.py's
# `kind="broadcast"`. So the pane-delivery path emits EXACTLY these two. GR-13 asserts it.
#
# HOW IT WAS FOUND, because the method transfers: cct-rev-lastact and I both measured "736
# non-send rows" using THIS definition, so our agreement tested the DATA and not the DEFINITION.
# Two measurements agreeing is independent evidence only if they do not share the component that
# generates the answer. The independent check was asking what the kinds MEAN.
# SND-SENTINEL added a THIRD: alerts.py's unknown-sender DM sends with kind="alert". It is in the
# allow-list because GR-13's invariant is EQUALITY with what `send()` can emit, not a curated
# subset -- `dm` sitting here while NOT being emitted by send() is the defect the rule was written
# for, and omitting a kind that IS emitted is the same error facing the other way. Worth knowing
# when reading the rate: alert sends are `fast=True`, so they settle at `delivered-queued` by
# design and are not evidence of a delivery problem. They are also throttled to one per hour per
# (label, origin-host), so they cannot move the denominator much.
_SEND_KINDS = frozenset({"send", "broadcast", "alert"})


_Z = 1.96  # 95%


def _wilson(k: int, n: int) -> tuple[float, float]:
    """Wilson 95% interval for k of n. No scipy; the score interval, not the normal one.

    PRINTED, NEVER USED AS A GATE, and that was ruled after measuring the alternative. A width
    threshold looks principled and is perverse: Wilson width scales with p(1-p), so it is minimal
    at rate 0 and maximal at 50%. Held at n=800 it runs 0.48pp at rate 0 to 6.91pp at rate 50%,
    and on the live bus an agent (n=574, 0.0%) has a 0.66pp interval while
    `design-master` (n=859, 13.7%) has 4.61pp. So any delta tight enough to mean something refuses
    the scopes whose rate is most worth reading and prints the ones that are all zeros -- at 1pp,
    6 of 541 scopes survive and the fleet's most informative scope is not among them. No tuning
    fixes that, because the perversity is in gating on width at all.

    An interval qualifies an observation; a refusal discards it. `100.0% [34.2-100.0]` over two
    sends tells the reader it is unusable without anyone choosing a cutoff on their behalf, which
    is also why there is no minimum-N refusal: N would not conspire with the rate, but the
    interval already does that job.

    WHAT AN INTERVAL DOES NOT DO, and this caveat is here rather than in a note nobody reads: it
    measures SAMPLING NOISE, not whether the denominator is the RIGHT ROWS. Before the dm fix,
    `--to human` had n=371 and a 1.0pp interval -- narrow, confident, and meaningless, because
    all 371 rows were `kind=dm` and could not carry a pane-delivery status. No interval or N guard
    would have said a word about that. The allow-list and GR-13 are what cover the denominator;
    these intervals cover the rate over it. Orthogonal, and neither substitutes.
    """
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    denom = 1 + _Z * _Z / n
    centre = (p + _Z * _Z / (2 * n)) / denom
    half = _Z * math.sqrt(p * (1 - p) / n + _Z * _Z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def _bucket(label: str, k: int, n: int, *, note: str = "") -> dict[str, Any]:
    """One bucket as a dict: count, rate and interval, shared by both output shapes."""
    lo, hi = _wilson(k, n)
    return {"label": label, "n": k, "rate": k / n, "ci": [lo, hi], "note": note}


def _counts(rows: list[dict[str, Any]]) -> tuple[int, int, int, int]:
    """(total, unconfirmed, queued, parked) over the rows that are SENDS.

    A reap/kill/restart row carries no status, so it used to land in the `confirmed` remainder
    and a lifecycle event was counted as a confirmed delivery. Measured on the live bus
    2026-10-20: 736 of 26,378 rows (2.79%) are non-send -- reap 438, kill 249, restart 37,
    rename 9, capture 2, resume_fallback 1 -- and ALL 736 are status-absent, so all 736 were
    counted as confirmed deliveries. This also covers the `inbox-drain` rows the on-wake unit
    added (`drain-delivered` / `drain-refused`), whose own leak is what sent me looking: a
    REFUSED drain was reported as a confirmed delivery. Filtering on the send kinds fixes the
    pre-existing 736 and the new family in one place.
    """
    total = unconfirmed = queued = parked = held = 0
    for row in rows:
        if (row.get("kind") or "") not in _SEND_KINDS:
            continue
        total += 1
        status = row.get("status") or ""
        if status == "delivered-unconfirmed":
            unconfirmed += 1
        elif status == "delivered-queued":
            queued += 1
        elif status == "parked-on-wake":
            # INB/F3: a parked row is ACCEPTED, NOT DELIVERED, and it used to fall into the
            # `confirmed` remainder below -- so the metric that exists to count undelivered
            # messages reported the one status meaning "never delivered" as delivered
            # (measured: 2 of 5 synthetic rows parked -> "confirmed 3 = 60.0%").
            # Counted in its own bucket and subtracted from confirmed, rather than dropped
            # from `total`: the send happened and the operator asked for it, so hiding it
            # would understate how much of the fleet's traffic is still in flight.
            parked += 1
        elif status == "held-by-inbound-gate":
            # #129: the socket line reached a bypass-permissions target's HARNESS, which holds
            # it for the human; Claude never saw it. Its own bucket, subtracted from confirmed
            # like parked: counting it as delivered is the exact misreport the status exists
            # to end (senders saw rc 5 and believed the message went through).
            held += 1
    return total, unconfirmed, queued, parked, held


def main() -> int:
    """Print the unconfirmed/queued rates for the selected window and target."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="", help="ISO8601 lower bound on ts (inclusive)")
    ap.add_argument("--to", default="", help="only sends to this target")
    ap.add_argument("--bus", default="", help="bus path (default: the configured one)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()

    bus = args.bus
    if not bus:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from cct.config import Config

        bus = Config.from_env().bus

    rows: list[dict[str, Any]] = []
    with open(bus, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue  # a torn append is not a record
            if not isinstance(row, dict):
                continue
            if args.to and row.get("to") != args.to:
                continue
            if args.since and str(row.get("ts") or "") < args.since:
                continue
            rows.append(row)
    total, unconfirmed, queued, parked, held = _counts(rows)

    if not total:
        print("no rows in this window — a rate over zero sends is not a measurement")
        return 1
    scope = args.to or "FLEET"
    since = args.since or "all time"
    confirmed = total - unconfirmed - queued - parked - held
    buckets = [
        _bucket("unconfirmed", unconfirmed, total),
        _bucket("queued", queued, total),
        _bucket("parked", parked, total, note="on-wake: accepted, not delivered"),
        _bucket("held", held, total, note="inbound gate: reached the harness, not Claude"),
        _bucket("confirmed", confirmed, total),
    ]
    if args.json:
        # --json so a consumer never parses the text. My own verification script read these
        # numbers with an UNANCHORED regex and `confirmed` matched inside `unconfirmed`, which
        # nearly reported a false deviation against a correct fix. A structured shape retires
        # that class the way `cct send --file` retires the inline-body one.
        print(
            json.dumps(
                {
                    "scope": scope,
                    "window": since,
                    "sends": total,
                    "buckets": {b["label"]: b for b in buckets},
                },
                indent=2,
            )
        )
        return 0
    print(f"{scope}  window={since}  sends={total}")
    for b in buckets:
        lo, hi = b["ci"]
        line = (
            f"  {b['label']:<11} {b['n']:5} = {100 * b['rate']:5.1f}%  "
            f"[{100 * lo:4.1f}-{100 * hi:5.1f}]"
        )
        print(f"{line}  ({b['note']})" if b["note"] else line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
