# bench/optimize/burn

OPTIMIZE tier checks for the usage dashboard (token-usage-analyzer) data correctness. Not part of the PR gate: run weekly, and after
any host move, cron change or parser change. Both are read-only on burn's data and call no model.

| Script | What it measures | Runtime on host-b | Exit |
|---|---|---|---|
| `doctor.py` | The published files against themselves and the clock: every view of a dataset adds up to the same total, `meta.totalTokens` and `usage_summary.json` match the session list, the 1h/6h/24h numbers in `stats.json` match the minute buckets, nothing is stale, the served copy is the built copy, the quota feed is live, the % estimate agrees with the feed, alerts had recipients. | about 1 s | 1 on any FAIL |
| `reconcile_claude.py` | An independent recount of Claude tokens for the last N hours from the raw transcripts on this host (shares no code with `parse_sessions.py`), compared per session with `data.json`. Finds a wrong parse cache, a missed transcript root, a double count, and a stale copy from another host that overrides a live session. | about 30 to 60 s for 6 h (reads about 5 GB) | 1 when the difference is over `--tol` (0.5%) |

```bash
nice -n 19 python3 bench/optimize/burn/doctor.py            --pub ~/Agent/usagemeter/dashboard/public
nice -n 19 ionice -c3 python3 bench/optimize/burn/reconcile_claude.py --hours 6 --pub ~/Agent/usagemeter/dashboard/public
```

Both take `--json`. `--pub` defaults to `~/Agent/usagemeter/dashboard/public` (the archived repo's checkout; or `BURN_PUB`).

First run, 2026-12-08 on host-b (deployed f3078000): doctor 7 FAIL of 28 checks, reconcile 2.4% short (3 moved agents whose
stale host-a copy overrides the live host-b transcript). Details: FINDINGS-burn.md of the 2026-12-08 review round.

Why not GATE: they check the live deployment and its data, not the code in a PR. `doctor.py` is cheap enough to run from
cron every 20 min after the datasets job if the owner wants an alarm instead of a weekly look.
