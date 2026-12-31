# Parity protection: how each ledger feature is pinned (2026-10-04)

Audit of docs/FEATURE-LEDGER.md at prod ee028ff (asked for during the pause). Every pin name in the "Pinning tests" column was checked to exist (def found in the named file).
Classification: OUTSIDE = drives the real cct CLI as a subprocess (conftest iso.run / iso.run_in call subprocess.run([bin/cct, ...]); tmux-hosted bin/cct also counts); IMPORT = calls cct functions in-process (FakeWorld rr(), cli.main, direct module calls); MIXED = both. A row is outside-pinned if at least one pin is OUTSIDE or MIXED. Manager spot-check: conftest.py:35 CCT_BIN = bin/cct, and iso.run is a subprocess.run at about line 1072; test_res_unit.rr calls resolve() on a FakeWorld.

## Totals
- 53 of 53 rows have at least one existing pin; 0 pin names are missing. One stale name sits in row 1's notes (TRACEABILITY cites test_res_26_full_precedence_ladder, which does not exist).
- Outside-pinned: 51 (including #50 doctor, DROP: its pin drives the removed verb from outside).
- Import-only: 2. #4 (--id force-resume) and #49 (schema stamping, atomic JSON).

## Import-only features: the outside test each needs
- #4 --id: `cct <name> --id <uuid> --detach` against a seeded mapping holding a different uuid, asserting the dummy-engine launch shows a resume of the forced uuid; `cct <name> --id not-a-uuid` gives a nonzero rc, a stderr refusal, and no session or mapping created.
- #49: seed a mapping with schema KNOWN+1, then `cct ls` / `cct <name>` gives rc 3 plus the exact refusal text; spawn or rename via the CLI and assert the exact on-disk bytes of the mapping and the bus line. The atomicity pin (test_x_06) stays in-process, since it monkeypatches a crash.

## Outside-pinned only through a narrow path (weak spots)
- #12 auto-resume: only test_ar_10 (send against a live picker) is outside; the monitor arm and the selection logic are import-only.
- #27 transcript path encoding: encoding is pinned in-process only; test_rsm_13 covers it indirectly.
- #53 deprecation shims: the warn-and-dispatch shim test (test_cov_dep) is in-process; only the dm alias goes through the CLI (test_shv_04).
- #43 backup: test_bkp_09..13 (source kind, placement, prev selection, same-file and link candidates) are import-only; bkp_01, 02, 07, 08 and 14..18 are outside.
- #36 reaper: test_rp_11 drives the CLI only for setup; its assertion is the in-process reap_ok().
