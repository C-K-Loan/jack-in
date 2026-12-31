#!/usr/bin/env python3
"""OPTIMIZE bench (core): the DB write queue during and after a primary outage.

While the primary host is off (or this host is offline), every status stamp, bus row and task of
a replica host lands in `<CCT_DIR>/dbq/<store>.jsonl` and waits. This measures how the queue
behaves as that backlog grows, and how long the catch-up takes when the primary is back:

  journal      cost of journaling one op (fsync'd `open` row) at each backlog size
  pending      `dbq.pending_count` (what `cct db status`, the sweep and every through-write's
               pre-drain read): it parses the WHOLE journal each time, so it grows with the backlog
  drain        the catch-up: ops per second into the (sandbox, in-process) primary, 256 per hop

Why it is not measured today: the suite pins that nothing is lost or doubled, on a handful of
rows; nothing shows what a night-long outage (host-a off, 200 agents stamping) costs per write or
how long the morning catch-up blocks the one-drainer lock.

Runtime: ~20 s at --rows 4000 (fsync bound; slower on a busy disk). Tier: OPTIMIZE.
    python3 bench/optimize/core/bench_dbq_backlog.py [--rows 4000] [--step 1000] [--out r.json]
"""

from __future__ import annotations

import argparse
import json
import os

import _sandbox as S


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--rows", type=int, default=4000, help="ops queued during the outage")
    ap.add_argument("--step", type=int, default=1000, help="measure every this many rows")
    ap.add_argument("--out", help="also write the JSON result here")
    ap.add_argument("--root", help="put the sandbox under this directory (default: system temp)")
    ap.add_argument("--keep", action="store_true", help="keep the sandbox")
    a = ap.parse_args()
    from cct import db, dbbus, dbq

    base = S.sandbox("dbq", a.root)
    try:
        cfg = S.cfg_for(base, "primary")  # queue and primary on one sandbox host: no ssh
        db.init(cfg)
        rec = {
            "ts": "2026-12-08T00:00:00Z",
            "from": "bench",
            "to": "x",
            "project": "bench",
            "priority": "normal",
            "kind": "send",
        }
        steps = []
        n = 0
        while n < a.rows:
            lap = []
            for _ in range(min(a.step, a.rows - n)):
                op = dbbus.make_append(
                    cfg, n, json.dumps({**rec, "text": f"queued {n} " + "y" * 600})
                )
                lap.append(S.timed(dbq.write_queued, cfg, [op], wake=False)[0])
                n += 1
            pend_s, count = S.timed(dbq.pending_count, cfg)
            steps.append(
                {
                    "backlog": n,
                    "journal_one": S.pcts(lap),
                    "pending_count_ms": round(pend_s * 1000, 2),
                    "journal_kb": round(os.path.getsize(dbq.path(cfg, "bus")) / 1024),
                    "pending": count,
                }
            )
        drain_s, shipped = S.timed(dbq.drain, cfg, out=open(os.devnull, "w"))  # noqa: SIM115
        con = db.open_read(cfg)
        try:
            landed = con.execute("SELECT COUNT(*) FROM bus").fetchone()[0]
        finally:
            con.close()
        res = {
            "steps": steps,
            "drain": {
                "shipped": shipped,
                "seconds": round(drain_s, 2),
                "ops_per_s": round(shipped / drain_s) if drain_s else None,
                "hops": -(-shipped // dbq.BATCH),
            },
            "landed_in_primary": landed,
            "left_pending": dbq.pending_count(cfg),
            "lossless": landed == a.rows and dbq.pending_count(cfg) == 0,
        }
        S.report("core/dbq_backlog", res, a.out)
        return 0 if res["lossless"] else 1
    finally:
        S.cleanup(base, a.keep)


if __name__ == "__main__":
    raise SystemExit(main())
