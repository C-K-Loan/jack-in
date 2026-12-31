"""The pass/fail counter of a standalone dash test: `check(label, ok, extra)` prints one line and counts a failure in `bad`.
A test ends with `sys.exit(1 if _check.bad else 0)`. One process runs one test file (run_all.sh, run_sharded.py), so the counter is per file."""
bad = 0


def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else extra)
