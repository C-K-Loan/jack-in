# formal/: cct's implicit invariants, proved or broken

Written by the analyst `fable-invariants` in the Fable ultra round of 2026-12-08, against the tag
`baseline/pre-fable-ultra-2026-12-08` (main 9f581d60). The report with the findings and work
orders is `reviews/fable-ultra-2026-12-08/fable-invariants.md` on host-b.

    python3 -m formal --smoke     a few seconds: what the PR gate may run
    python3 -m formal             the DEEP run (weekly, and before a STABLE tag): about 45 s; the last check races the real `cct` in the test sandbox and needs pytest: `make deep PY=<gate python>`

Stdlib only, like cct. Nothing here is imported by `cct/`.

## How to read a result

`mc.py` is a 120-line explicit-state model checker: breadth-first over every reachable state, so
a violation comes with the SHORTEST trace. Two kinds of check use it:

- **REAL CODE**: the transitions call the real functions (`cct.state.step`, `cct.ttl.sweep`,
  `cct.sendledger`, `cct.throttle`, `cct.netoutbox`, `cct.db`, `cct.reaper`) against a temp
  directory. A counterexample here is a reproduced bug.
- **MODEL**: the protocol spans processes, tmux or ssh, so it is abstracted. Every transition
  names the file:line it stands for. A counterexample is a trace to replay by hand or in an
  integration test; a proof holds for the model and its bounds, not for lines the model left out.

A test named `test_today*` or carrying "COUNTEREXAMPLE" asserts that a known violation STILL
EXISTS (`mc.must_fail`). When the work order that fixes it lands, that test goes red: flip it to
`mc.must_hold` (for a model: switch the default config to the fixed one) in the same PR. That is
the contract between this folder and the fixes.

## Files

| file | invariant | kind | today |
|---|---|---|---|
| `pane_state.py` | override priority, never guess READY, a turn is never missed, settles | real code | proved; 1 low counterexample (debounce) |
| `ttl_reaper.py` | the TTL sweep never touches an agent spawned without a TTL; a TTL agent cannot escape: the record follows the identity through renames and reused names | real code | proved (W1); a second TTL agent in the deep run |
| `reaper_keep.py` | a KEEP answer is never ignored | real code | counterexample in 2 of 3 orders |
| `send_record.py` | a send record ends with an rc, never regresses, `--status` is true | real code | proof |
| `netoutbox.py` | cross-host: at most once per id, per-target FIFO, honest failure, no silent loss | model | first two proved; honest failure broken; fixed design proved |
| `routing.py` | a row is hopped only to its own host; the receiver's dedupe memory survives a kill | real code | 2 counterexamples |
| `outbox_local.py` | local replay: at most once, a live send never overtakes | model | proved on pane+transcript; 3 counterexamples elsewhere; fixed design proved |
| `inbox_drain.py` | a parked message is deleted only after it was submitted | model | counterexample; fixed design proved |
| `lock_order.py` | no cycle between lock classes; the ticket self-wait | inventory + real code | flocks proved acyclic; ticket counterexample |
| `db_replica.py` | the replica never claims more than it holds, never moves backwards | real code + model | proved (W8); control: both break without the install lock |
| `dbq.py` | writer order at the primary; a failed write was not applied | model | 2 counterexamples; fixed design proved |
| `identity.py` | a live session runs what its mapping names and owns an active mapping; no dead-end name | model | spawn lock (W9) proved in both modes; without the lock the model finds the race; dead-end name still open (W12) |
| `spawn_chaos.py` | the same two properties on the REAL `cct`: racing spawns, wakes and archives of one name | real code, real tmux (deep only, needs pytest) | holds; fails in the first round with the lock disabled |

## What the models leave out

- netoutbox: journal compaction, the write lock, batch framing (file-level, covered by test_netoutbox / test_obx), more than two senders or one target.
- outbox_local: the verify windows as real time; more than one stranded row.
- identity: rename, move, adopt (read, tabled in the report, not modelled).
- lock_order: the edge list is an inventory read from the code. Work order W7 adds a runtime witness so the suite itself checks it.
