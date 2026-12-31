# Fuzzing the parsers on a trust boundary

The gate runs the hypothesis properties (`test/test_prop_boundaries.py`, 25 fixed examples).
The nightly runs the same properties with many random ones, and atheris on the raw-byte parsers:

    HYPOTHESIS_PROFILE=nightly python -m pytest -q -n 16 test/test_prop_boundaries.py
    for t in fuzz_parsers:profile fuzz_parsers:manifest fuzz_export:words fuzz_export:reviewed; do
      python test/fuzz/${t%:*}.py ${t#*:} -max_total_time=600 -max_len=4096 -rss_limit_mb=2048 || exit 1
    done

`fuzz_export.py` and `test/test_prop_export.py` (the export's word file and reviewed list) are not
in the public copy: leave those two targets out there.

The second needs `atheris` (dev only, not in the gate venv). A crash leaves a `crash-*` file in
the working folder: run it from a scratch folder, and pin the input as a plain test with the fix.
