# Mutation arms

One JSON file per arm, run by `_scripts/mutate.py` (see `docs/GATE.md`). An arm is ONE guard,
ONE literal substitution, and the test ids that must go RED because of it.

```json
{
  "id": "unit-NN-what-breaks",     // must equal the filename stem
  "unit": "BRANCH-AS",             // the TEST_SPEC section the arm belongs to
  "kind": "removal | widening",
  "file": "cct/branch.py",
  "old": "the exact source text, matching EXACTLY ONCE in that file",
  "new": "the mutated text",
  "tests": ["test/test_bras.py::test_ba_01_..."],
  "note": "one line: what the product now lets through"
}
```

Rules the runner and `test_gate.py::test_gr_03` enforce between them:

* the anchor must match **exactly once**. Zero matches patches nothing and scores the arm as
  "the guard is unpinned" when the truth is "the manifest is stale" — a hard error, never a
  survivor;
* every named test must exist;
* `kind` is `removal` or `widening`. **Budget both directions per guard.** A narrowing
  mutation is caught by any test that touched the removed branch; only a WIDENING one —
  letting through what the guard should reject — proves the guard is not decorative.

The gate lane runs only the arms whose anchor overlaps lines the diff touched; the nightly
lane runs all of them.
