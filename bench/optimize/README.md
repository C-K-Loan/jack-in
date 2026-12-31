# bench/optimize: the weekly OPTIMIZE suite, and the test tiers

The human, 2026-12-08: "every component high quality, benchmarked and jank free, but no 4 hour test chain
again; a dedicated optimize suite that only runs once a week or for deep perf work."

## The tiers

| Tier | What runs | When | Wall budget | Blocks a merge |
|---|---|---|---|---|
| PREPUSH | `make prepush`: lint, mypy daemon, source-scan tests, the tests the branch touched | before every push, on the dev's box | 60 s | yes (stamp) |
| GATE | core `make check` (10 workers) and the dash leg `sh dash/tests/run_all.sh` (4 workers) AT THE SAME TIME | every PR batch, on the gate host | **10 min**, target 7 | yes |
| OPTIMIZE | everything under `bench/optimize/`, one at a time, through `bench/optimize/run.sh` | weekly (Sunday night) and by hand during deep perf work | none per run; each bench names its own timeout | **never** |

The GATE answers one question: did this change break something. The OPTIMIZE tier answers the other
one: is it still fast, smooth and stable. Mixing them is how a gate reaches hours: every measurement
looks cheap alone.

### What may go into the GATE

A check goes into the GATE only if all of these hold. If one fails, it belongs here.

1. It takes under 20 s on a quiet gate host.
2. It is deterministic: a correctness verdict or a static count, never a timing against the clock of a
   shared box. A timing belongs here, with the load printed next to it.
3. An ordinary PR can break it. A number that only moves on deep perf work is not a gate.
4. It needs no model, no real host, no real `~/.cct`, no browser download.

### Keeping the GATE under 10 minutes

The gate's wall is the longer of its two legs. Measured on host-b from the stored gate logs
(`~/Agent/cct-train-logs`): core 386 to 460 s on a quiet box at 10 workers, dash 290 to 353 s for 187
to 190 files. Both legs double on a loaded box (2026-12-08 01:47: core 977 s, dash 737 s, both red).

The dash leg is the one that grows: 156 files on 12-05, 205 on 12-08. The budget for it is written in
`tests/bench_tier_budget.py` and read from the tree alone (under 2 s, static):

- every dash test file has a measured entry in `dash/tests/durations.json`;
- projected dash wall (recorded seconds / 4 workers) stays under 360 s;
- no single dash file is over 60 s;
- fixed waits (`time.sleep(n)`, `wait_for_timeout(ms)`) only go down.

When a budget is exceeded, the answer is one of: replace a fixed wait by a condition wait, merge
files that start the same server and browser, or move a measurement here. Never raise the budget
without a measured gate wall next to the new number.

## Running the suite

    bench/optimize/run.sh --list                 # what would run; starts nothing
    bench/optimize/run.sh                        # everything, one at a time, nice'd
    bench/optimize/run.sh --only core,send       # some dimensions
    bench/optimize/run.sh --only tests/bench_tier_budget.py

Report: `~/.cct/optimize-reports/<YYYY-MM-DD_HHMM>/REPORT.md` (plus `report.json` and one log per
bench). Each row carries the verdict, the wall time, the load before and after, and how it compares
with the previous report (`was ok REGRESSED`, `SLOWER 20s -> 31s`).

The runner waits for a quiet box before EVERY bench (1-minute load under half the cores, no gate run
active), up to `--wait` seconds, and reports the bench as BLOCKED otherwise. BLOCKED is not a failure.
Exit code: 0 all ok, 1 a bench failed or timed out, 2 nothing could run.

Browser benches need an interpreter with Playwright; on host-b:

    CCT_OPTIMIZE_PYTHON=~/Agent/cct-train/.venv/bin/python bench/optimize/run.sh

Weekly schedule (an ops action on the gate host, not part of this repo; the box is shared, and the
load guard refuses a run that lands on top of other work):

    17 3 * * 0  cd <checkout of main> && git pull -q --ff-only && CCT_OPTIMIZE_PYTHON=<venv python> bench/optimize/run.sh >> ~/.cct/optimize-reports/cron.log 2>&1

## Adding a bench

Put one file in `bench/optimize/<dimension>/`, named `bench_*.py`, `audit_*.py`, `drill_*.py` or
`*.sh`. Helpers start with `_`. No registration. The contract:

- runs alone with no arguments, from any cwd; stdlib only where possible;
- works in a throwaway sandbox (own HOME, CCT_DIR, ports); touches no live agent, store or service,
  or says so in a header (`needs=live`) and only reads;
- calls no model. If it must, the header says `needs=model` and the runner refuses it without
  `--allow-model` (ask the maintainer first);
- exit 0 when it measured and its CORRECTNESS checks hold. Timings are printed next to a soft budget
  and never fail the bench unless it is run with its own `--strict`;
- prints the load it ran under, and one summary line LAST (the report shows the last line);
- says its runtime in the docstring, and sets a header when it needs more than 15 minutes.

Header (optional, first 60 lines, read by the runner):

    # optimize: timeout=1800 needs=browser args="--n 5"

`CCT_OPTIMIZE=1` and `CCT_OPTIMIZE_OUT=<report dir>/<dimension>` are set for the bench; a bench may
write extra files (JSON, screenshots) into `CCT_OPTIMIZE_OUT`.

## The tests dimension (`bench/optimize/tests/`)

| Script | Measures | Runtime | Starts tests |
|---|---|---|---|
| `bench_tier_budget.py` | is the GATE on course for its 10 min: unrecorded dash files, projected dash wall, files over the per-file cap, seconds of fixed waits per suite, files that skip silently without Playwright | 2 s | no (static) |
| `audit_hermetic.py` | which dash test files open files under the real HOME, connect off loopback, or start real `ssh` / `cct` / `tmux` while they run (Python audit hook; observes, never blocks) | 5 to 8 min (non-browser files), `--browser` 20 min more | yes, one at a time |
| `bench_flake_repeat.py` | pass rate and wall spread of the known load-flaky dash files, N times alone and N times next to busy processes | 25 min at N=5 | yes, one at a time, needs Playwright |

The core suite's own weekly checks already exist in `_scripts/gate.sh --lane nightly` (20x full suite,
the whole mutation matrix). It was never scheduled; run it in the same weekly window, after this
suite, not at the same time.
