#!/usr/bin/env python3
"""OPTIMIZE bench (core): what ONE write to the central DB primary costs, and where it goes.

Measures, in a sandbox primary (never `~/.cct`):
  * `db.apply` of one small op (p50/p95), on a near-empty primary and again after the file was
    grown to --mb (the live primary is about 270 MB);
  * the share of that spent in `_migrate`, which `apply` runs on EVERY call (a write
    transaction of its own: ~70 DDL statements, two meta upserts, `PRAGMA user_version`);
  * a 256-op batch (the drain's hop size), per op.

Why it is not measured today: the suite pins what apply DOES, not what it costs; every status
stamp, bus row and task of the fleet goes through this one function on one host.

Runtime: ~10 s at --mb 20, ~60 s at --mb 270. Tier: OPTIMIZE (weekly / deep perf work).
    python3 bench/optimize/core/bench_db_apply.py [--mb 20] [--n 200] [--out result.json]
"""

from __future__ import annotations

import argparse
import os

import _sandbox as S


def _hide(cfg, i):  # a tiny registry op: one row, no fan-out
    from cct import db

    return db.make_op(
        cfg, "orgs", "hide", {"kind": "agent_prefix", "pattern": f"b{i}"}, writer="b@b"
    )


def _singles(cfg, n, start):
    from cct import db

    return [S.timed(db.apply, cfg, [_hide(cfg, start + i)])[0] for i in range(n)]


def _migrate_only(cfg, n):
    from cct import db

    out = []
    for _ in range(n):
        con = db._connect_rw(db.primary_path(cfg))  # noqa: SLF001 -- the cost under test
        try:
            out.append(S.timed(db._migrate, con, cfg.host_label, 0.0)[0])  # noqa: SLF001
        finally:
            con.close()
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--mb", type=float, default=20.0, help="grow the primary to this size")
    ap.add_argument("--n", type=int, default=200, help="single-op applies per phase")
    ap.add_argument("--out", help="also write the JSON result here")
    ap.add_argument("--root", help="put the sandbox under this directory (default: system temp)")
    ap.add_argument("--keep", action="store_true", help="keep the sandbox")
    a = ap.parse_args()
    from cct import db

    base = S.sandbox("apply", a.root)
    try:
        cfg = S.cfg_for(base, "primary")
        db.init(cfg)
        small = _singles(cfg, a.n, 0)
        mig_small = _migrate_only(cfg, min(a.n, 50))
        grow_s, rows = S.timed(S.grow_primary, cfg, a.mb)
        big = _singles(cfg, a.n, a.n)
        mig_big = _migrate_only(cfg, min(a.n, 50))
        batch_s, _ = S.timed(db.apply, cfg, [_hide(cfg, 10**6 + i) for i in range(256)])
        p = db.primary_path(cfg)
        res = {
            "primary_mb": round(os.path.getsize(p) / (1 << 20), 1),
            "wal_mb": round(S._wal(p) / (1 << 20), 1),  # noqa: SLF001
            "grow": {
                "rows": rows,
                "seconds": round(grow_s, 2),
                "rows_per_s": round(rows / grow_s) if grow_s else None,
            },
            "apply_one_small_db": S.pcts(small),
            "apply_one_grown_db": S.pcts(big),
            "migrate_alone_small_db": S.pcts(mig_small),
            "migrate_alone_grown_db": S.pcts(mig_big),
            "migrate_share_of_apply_p50": round(
                S.pcts(mig_big)["p50_ms"] / max(S.pcts(big)["p50_ms"], 1e-9), 2
            ),
            "batch_256_ms_per_op": round(batch_s * 1000 / 256, 3),
        }
        S.report("core/db_apply", res, a.out)
    finally:
        S.cleanup(base, a.keep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
