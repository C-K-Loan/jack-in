# bench/optimize/core: daemon, central DB, sync, backup

OPTIMIZE tier: run weekly or during deep perf work, never in the PR gate. Every script is
stdlib-only, prints one JSON document (`--out file.json` also writes it), calls no model, no ssh
and no tmux, and works in a throwaway sandbox (`HOME` and `CCT_DIR` under a temp dir). The one
exception is the restore drill, which reads the live Litestream replica and the live primary
read-only and writes one scratch file.

| Script | Measures | Runtime | Reads live state |
|---|---|---|---|
| `bench_db_apply.py` | one write to the primary (p50/p95), the share spent in the per-call `_migrate`, a 256-op batch | 10 s at `--mb 20`, 60 s at `--mb 270` | no |
| `bench_db_pull.py` | replica refresh piece by piece, incremental versus full, by DB size; says whether the replica's filesystem can reflink | 15 s at `--mb 20`, 2-4 min at `--mb 270` | no |
| `bench_dbq_backlog.py` | the write queue during a primary outage: cost per journaled op and of `pending_count` as the backlog grows, catch-up rate; exits 1 if any op is lost | 20 s at `--rows 4000` | no |
| `bench_daemon.py` | poll helper round trip versus in-process, serial queueing under K clients, the double run on an empty answer, RSS | 25 s | no (private daemon and socket) |
| `drill_litestream_restore.py` | restores the Litestream backup to a scratch file, checks it, compares it with the live primary; exit 3 = the backup does not restore | 10-60 s | yes, read-only (primary host only) |

Run them one at a time, nice'd, on a quiet box (the numbers carry `load1` so a noisy run shows):

    nice python3 bench/optimize/core/bench_db_apply.py --mb 270 --out apply.json
    nice python3 bench/optimize/core/bench_db_pull.py --mb 270 --out pull.json
    nice python3 bench/optimize/core/bench_dbq_backlog.py --rows 20000 --out dbq.json
    nice python3 bench/optimize/core/bench_daemon.py --out daemon.json
    nice ionice -c3 python3 bench/optimize/core/drill_litestream_restore.py --out drill.json

First numbers (host-b, 2026-12-08, load 45-57, so treat them as upper bounds):

- apply, 8 MB primary: one op p50 24 ms, `_migrate` alone 4.6 ms (19 % of it); batch of 256: 0.25 ms per op.
- pull, 100 MB primary, 50 new rows, ext4 (no reflink): incremental 1.6 s of local work for 22 KB
  on the wire (primary digests 0.54 s, replica copy + apply + digests 0.83 s, quick_check 0.21 s);
  full 3.2 s and 42 MB on the wire. Ratio 0.5.
- queue: journal one op p50 1.8 ms; `pending_count` 15 ms per 500 queued rows (linear);
  catch-up 1050 ops/s.
- daemon: empty `ls --names` p50 372 ms through the daemon versus 304 ms in-process (computed
  twice); 6 clients at once: the slowest waits 4.5 single answers.
- restore drill on the live backup: restored 256 MB in 5.4 s, quick_check ok, 0 ops behind.
