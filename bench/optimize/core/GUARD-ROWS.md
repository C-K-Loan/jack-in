# Guard rows (core)

Numbers recorded when a knob or default was set, so a later change can be compared against them.

## daemon: 8 parallel `top --all --json` children (WO-Q974, 2026-12-09)

One run, host-b (load 11.5 at start), nice 19, daemon with ttl 0 on a throwaway `CCT_DIR` whose
entries symlink host-b's `~/.cct`; 8 clients, 8 different `TMUX_PANE` values, all at once, 5 rounds.
Reply size about 315 KB. Memory is the sum over the daemon's live children (`/proc/<pid>/status`,
sampled every 20 ms).

| `CCT_DAEMON_MAX_CHILDREN` | children per round | peak summed RSS | sum of child VmHWM | wall per round (median) | answered by fallback |
|---|---|---|---|---|---|
| 8 | 8 | 240.8 MB | 241.6 MB | 7.8 s | 0 of 8 |
| 4 | 4 | 119.7 MB | 120.2 MB | 6.3 s | 4 of 8 (run in the client's own process) |

About 30 MB per `top --all --json` child. 8 children stay under the 400 MB line the work order
named, so the default could go back to 8; it stays 4 until someone repeats this on host-a itself
(this run was on host-b's data, and host-a is the host that froze from OOM on 2026-11-19). Fallback
requests cost the same memory again in the caller, outside the daemon.
