"""Run every proof and every expected counterexample: `python3 -m formal [--smoke]`.

--smoke is the seconds-long subset the PR gate may run (no pane_state sweep, no netoutbox search);
without it this is the DEEP run (weekly, and before a STABLE tag). Exit 0 = every proof holds and
every counterexample the work orders track still exists; a counterexample that DISAPPEARED fails
too, on purpose: that is the moment its test must be flipped from must_fail to must_hold.
"""

from __future__ import annotations

import sys
import time
import traceback

from formal import (
    db_replica,
    dbq,
    identity,
    inbox_drain,
    lock_order,
    netoutbox,
    outbox_local,
    pane_state,
    reaper_keep,
    routing,
    send_record,
    spawn_chaos,
    ttl_reaper,
)

SMOKE = [
    ttl_reaper.test_never_harms_real,
    ttl_reaper.test_ttl_cannot_escape,
    send_record.test_fixed,
    outbox_local.test_today,
    outbox_local.test_pane_path_with_transcript_is_exactly_once,
    outbox_local.test_fixed,
    identity.test_spawn_lock_closes_both,
    identity.test_without_the_lock_the_model_sees_the_race,
    identity.test_name_dead_end,
    db_replica.test_header_seq_comes_from_the_snapshot,
    db_replica.test_fixed,
    db_replica.test_without_the_lock_the_model_sees_the_race,
    lock_order.test_kernel_locks_are_acyclic,
    lock_order.test_no_cycle_through_a_ticket,
    lock_order.test_ticket_self_wait_on_the_real_code,
    routing.test_seen_survives_crash,
    reaper_keep.test_keep_wins_in_every_order,
    dbq.test_today,
    dbq.test_fixed,
    inbox_drain.test_today,
    inbox_drain.test_fixed,
]
DEEP = [
    ttl_reaper.test_two_ttl_agents,
    routing.test_hops_only_own_host,
    pane_state.test_safety,
    pane_state.test_debounce_counts_non_consecutive_ticks,
    pane_state.test_settles,
    pane_state.test_canon_is_sound,
    netoutbox.test_today_safe_part,
    netoutbox.test_today_dishonest_failure,
    netoutbox.test_fixed,
    netoutbox.test_receiver_kill_boundary,
    spawn_chaos.run,  # real tmux + pytest: W9 on the real cct
]


def main(argv: list[str]) -> int:
    tests = SMOKE if "--smoke" in argv else SMOKE + DEEP
    quiet = "-q" in argv
    failed = 0
    t0 = time.monotonic()
    for fn in tests:
        t = time.monotonic()
        try:
            if quiet:
                import contextlib
                import io

                with contextlib.redirect_stdout(io.StringIO()):
                    fn()
            else:
                fn()
            verdict = "ok"
        except Exception:  # noqa: BLE001 - report every model, then fail
            failed += 1
            verdict = "FAILED"
            traceback.print_exc()
        print(f"[{verdict:6s}] {time.monotonic() - t:6.2f}s  {fn.__module__}.{fn.__name__}", flush=True)
    print(f"formal: {len(tests) - failed}/{len(tests)} ok in {time.monotonic() - t0:.1f}s")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
