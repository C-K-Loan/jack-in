#!/usr/bin/env python3
"""OPTIMIZE bench (core): what a replica refresh costs, incremental versus full, by DB size.

`cct db pull` is "incremental" on the wire, but both ends still do work that grows with the
WHOLE file. This measures each piece, with no ssh (the two sandboxes call each other in-process):

  primary   rows_since          read transaction: changed rows + a digest of every table
            stage_snapshot      the full fallback: VACUUM INTO + gzip (what a first pull costs)
  replica   have_digests        digests of its whole-shipped tables (sent with the request)
            apply_rows          copy its own file (a reflink only where the filesystem has them,
                                else a full copy + fsync), insert the rows, digest every table
            quick_check         PRAGMA quick_check over the whole candidate file, every pull

Result: seconds and bytes per piece, the incremental total, and its ratio to the full path.
A ratio that creeps toward 1 means "incremental" stopped paying for itself at this size.

Why it is not measured today: test_dbrows pins correctness on kilobyte fixtures; nothing runs the
pull at the size of the live primary (about 270 MB), on the file system a replica really has.

Runtime: ~15 s at --mb 20, 2-4 min at --mb 270. Tier: OPTIMIZE (weekly / deep perf work).
    python3 bench/optimize/core/bench_db_pull.py [--mb 20] [--new-rows 50] [--out result.json]
"""

from __future__ import annotations

import argparse
import json
import os

import _sandbox as S


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--mb", type=float, default=20.0, help="size of the primary to pull from")
    ap.add_argument("--new-rows", type=int, default=50, help="bus rows written between two pulls")
    ap.add_argument("--out", help="also write the JSON result here")
    ap.add_argument("--root", help="put the sandbox under this directory (default: system temp)")
    ap.add_argument("--keep", action="store_true", help="keep the sandbox")
    a = ap.parse_args()
    from cct import db, dbbus, dbrows

    base = S.sandbox("pull", a.root)
    try:
        pcfg = S.cfg_for(base, "primary")
        rcfg = S.cfg_for(base, "replica", primary="bench-primary")  # never contacted
        db.init(pcfg)
        rows0 = S.grow_primary(pcfg, a.mb)
        # the first (full) pull: stage on the primary, install on the replica
        stage_s, (_token, header) = S.timed(db.stage_snapshot, pcfg)
        snap = db.snapshot_bytes(pcfg)
        install_s, meta = S.timed(db.install_replica, rcfg, snap, db.snapshot_header(pcfg, snap))
        del snap
        # the fleet writes a little; then the incremental pull, piece by piece
        rec = {
            "ts": "2026-12-08T00:00:00Z",
            "from": "bench",
            "to": "x",
            "project": "bench",
            "priority": "normal",
            "kind": "send",
            "text": "new",
        }
        db.apply(
            pcfg,
            [
                dbbus.make_append(pcfg, 10**9 + i, json.dumps({**rec, "text": f"new {i}"}))
                for i in range(a.new_rows)
            ],
        )
        have_s, have = S.timed(dbrows._have_arg, rcfg)  # noqa: SLF001 -- the piece under test
        have_doc = dbrows.parse_have(have[len(dbrows.HAVE_FLAG) :])
        since_s, (head, body) = S.timed(dbrows.rows_since, pcfg, int(meta["seq"]), have_doc)
        rows = [json.loads(ln) for ln in body.decode().splitlines() if ln]
        tmp = os.path.join(rcfg.db_dir, ".pull.bench.sqlite")
        apply_s, ok = S.timed(dbrows.apply_rows, rcfg, tmp, rows, head)
        check_s, _ = S.timed(db._check_db_file, tmp, "pull")  # noqa: SLF001
        os.unlink(tmp)
        inc = have_s + since_s + apply_s + check_s
        full = stage_s + install_s
        res = {
            "primary_mb": round(os.path.getsize(db.primary_path(pcfg)) / (1 << 20), 1),
            "rows_in_primary": rows0 + a.new_rows,
            "replica_fs_reflink": _reflink(rcfg.db_dir),
            "full": {
                "primary_stage_s": round(stage_s, 3),
                "wire_mb": round(header["wire_bytes"] / (1 << 20), 2),
                "replica_install_s": round(install_s, 3),
                "total_s": round(full, 3),
            },
            "incremental": {
                "mode": head.get("mode"),
                "accepted": bool(ok),
                "rows_shipped": len(rows),
                "wire_kb": round(len(body) / 1024, 1),
                "replica_have_digests_s": round(have_s, 3),
                "primary_rows_since_s": round(since_s, 3),
                "replica_apply_rows_s": round(apply_s, 3),
                "replica_quick_check_s": round(check_s, 3),
                "total_s": round(inc, 3),
            },
            "incremental_over_full": round(inc / full, 2) if full else None,
        }
        S.report("core/db_pull", res, a.out)
    finally:
        S.cleanup(base, a.keep)
    return 0


def _reflink(d: str) -> bool:
    """Does this filesystem clone files (FICLONE)? If not, every pull copies the whole file."""
    import fcntl

    a, b = os.path.join(d, ".reflink-a"), os.path.join(d, ".reflink-b")
    try:
        with open(a, "wb") as s:
            s.write(b"x" * 4096)
        with open(a, "rb") as s, open(b, "wb") as t:
            fcntl.ioctl(t.fileno(), 0x40049409, s.fileno())
        return True
    except OSError:
        return False
    finally:
        for f in (a, b):
            if os.path.exists(f):
                os.unlink(f)


if __name__ == "__main__":
    raise SystemExit(main())
