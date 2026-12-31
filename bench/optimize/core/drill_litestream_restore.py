#!/usr/bin/env python3
"""OPTIMIZE drill (core): prove the Litestream backup of the primary RESTORES, and time it.

`cct db status` only checks that the newest file under the replica directory is young. That says
Litestream is writing; it does not say the files restore. This drill is the missing half:

  1. `litestream restore -config <yml> -o <scratch file> <primary path>` (reads the replica
     directory only; the output goes to a scratch file, NEVER over the primary);
  2. `PRAGMA quick_check` on the result (`--integrity` runs the full integrity_check);
  3. compares it with the live primary, opened read-only: max op seq, schema version, row counts
     of ops / bus / mappings. `seq_behind` is how many ops the newest restorable state lacks
     (the real recovery point), `restore_s` is the recovery time for the file itself.

Exit code 0 = restorable and at most --max-behind ops behind; 3 = the drill FAILED (that is an
incident: the backup cannot be trusted). Run on the PRIMARY host only.

This is the one script here that reads live state: the replica directory and the primary, both
read-only. It writes one scratch file of the primary's size (deleted at the end) under --scratch.

Why it is not measured today: nothing ever runs a restore; `cct db restore --from-litestream`
is only tested against a fake `litestream` binary.

Runtime: 10-60 s for a 270 MB primary (disk bound). Tier: OPTIMIZE (weekly), nice'd:
    nice ionice -c3 python3 bench/optimize/core/drill_litestream_restore.py [--out result.json]
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import tempfile
import time

import _sandbox as S

TABLES = ("ops", "bus", "mappings")


def _facts(path: str, *, immutable: bool) -> dict[str, int]:
    con = sqlite3.connect(f"file:{path}?mode=ro" + ("&immutable=1" if immutable else ""), uri=True)
    try:
        out = {
            "seq": int(con.execute("SELECT COALESCE(MAX(seq), 0) FROM ops").fetchone()[0]),
            "user_version": int(con.execute("PRAGMA user_version").fetchone()[0]),
        }
        for t in TABLES:
            out[t] = int(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])  # noqa: S608
        return out
    finally:
        con.close()


def main() -> int:
    home = os.path.expanduser("~")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--primary", default=os.path.join(home, ".cct", "db", "primary.sqlite"))
    ap.add_argument("--config", default=os.path.join(home, ".config", "cct", "litestream.yml"))
    ap.add_argument("--scratch", help="directory for the restored copy (default: system temp)")
    ap.add_argument("--timestamp", help="restore to this RFC3339 time instead of the newest state")
    ap.add_argument("--integrity", action="store_true", help="full integrity_check (slower)")
    ap.add_argument("--max-behind", type=int, default=500, help="ops the restore may lack")
    ap.add_argument("--out", help="also write the JSON result here")
    ap.add_argument("--keep", action="store_true", help="keep the restored copy")
    a = ap.parse_args()
    for what, p in (("primary", a.primary), ("litestream config", a.config)):
        if not os.path.isfile(p):
            raise SystemExit(f"drill: no {what} at {p} (run this on the DB primary host)")
    base = tempfile.mkdtemp(prefix="cct-restore-drill-", dir=a.scratch)
    out = os.path.join(base, "restored.sqlite")
    res: dict[str, object] = {"primary": a.primary, "config": a.config, "ok": False}
    try:
        live_before = _facts(a.primary, immutable=False)
        argv = ["litestream", "restore", "-config", a.config, "-o", out]
        argv += ["-timestamp", a.timestamp] if a.timestamp else []
        t = time.perf_counter()
        try:
            r = subprocess.run([*argv, a.primary], capture_output=True, text=True, check=False)
        except OSError as e:
            res["error"] = f"cannot run litestream: {e}"
            S.report("core/litestream_restore_drill", res, a.out)
            return 3
        res["restore_s"] = round(time.perf_counter() - t, 2)
        if r.returncode != 0 or not os.path.isfile(out):
            res["error"] = (
                f"litestream restore rc {r.returncode}: {(r.stderr or r.stdout).strip()[-400:]}"
            )
            S.report("core/litestream_restore_drill", res, a.out)
            return 3
        res["restored_mb"] = round(os.path.getsize(out) / (1 << 20), 1)
        con = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
        try:
            pragma = "integrity_check" if a.integrity else "quick_check"
            t = time.perf_counter()
            check = [str(x[0]) for x in con.execute(f"PRAGMA {pragma}").fetchall()]
            res["check"], res["check_s"] = pragma, round(time.perf_counter() - t, 2)
            res["check_result"] = check[:5]
        finally:
            con.close()
        restored = _facts(out, immutable=False)
        res["restored"], res["live"] = restored, live_before
        behind = live_before["seq"] - restored["seq"]
        res["seq_behind"] = behind
        res["ok"] = (
            check == ["ok"]
            and restored["user_version"] == live_before["user_version"]
            and (a.timestamp is not None or 0 <= behind <= a.max_behind)
            and (a.timestamp is not None or behind >= 0)
        )
        if behind < 0:
            res["note"] = "restored seq is AHEAD of the snapshot read before the restore: rerun"
            res["ok"] = check == ["ok"] and restored["user_version"] == live_before["user_version"]
        S.report("core/litestream_restore_drill", res, a.out)
        return 0 if res["ok"] else 3
    finally:
        if a.keep:
            print(f"(kept {out})")
        else:
            for f in os.listdir(base):
                os.unlink(os.path.join(base, f))
            os.rmdir(base)


if __name__ == "__main__":
    raise SystemExit(main())
