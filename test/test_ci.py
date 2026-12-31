"""CI section — the metric reports an INTERVAL and refuses nothing (TEST_SPEC §68).

`--to <human>` read a confident `100.0%` over TWO sends, and the zero-sends guard could not see it
because it catches zero and not two. The obvious fix was a minimum-N or CI-width refusal; it was
measured first and it is PERVERSE.

Wilson width scales with p(1-p), so it is minimal at rate 0 and maximal at 50%. Held at n=800 it
runs 0.48pp at rate 0 to 6.91pp at rate 50%. On the live bus one reviewer (n=574,
0.0%) has a 0.66pp interval while one busy agent (n=859, 13.7%) has 4.61pp -- so ANY delta
tight enough to mean something refuses the scopes whose rate is most worth reading and prints
the all-zero ones. At 1pp, 6 of 541 scopes survive and the fleet's most informative scope is not
among them. No tuning fixes it, because the perversity is gating on width at all.

So the ruling was: PRINT the interval, refuse nothing beyond the structural zero-sends guard. An
interval QUALIFIES an observation where a refusal DISCARDS it, and `100.0% [34.2-100.0]` tells
the reader it is unusable without anyone choosing a cutoff on their behalf.
"""

import json
import os
import subprocess
import sys

import pytest

SCRIPT = "_scripts/bus_unconfirmed_rate.py"


def _bus(iso, rows):
    os.makedirs(iso.cct_dir, exist_ok=True)
    path = os.path.join(iso.cct_dir, "ci-bus.jsonl")
    base = {"ts": "t", "from": "a", "to": "b", "project": "p", "priority": "normal"}
    with open(path, "w", encoding="utf-8") as fh:
        for kind, status in rows:
            row = dict(base, kind=kind, text="x")
            if status:
                row["status"] = status
            fh.write(json.dumps(row) + "\n")
    return path


def _run(iso, path, *extra):
    return subprocess.run(
        [sys.executable, SCRIPT, "--bus", path, *extra],
        env={**iso.env},
        capture_output=True,
        text=True,
        check=False,
    )


def test_ci_01_a_tiny_population_is_reported_with_a_wide_interval(iso):
    """CI-01 [U] TWO sends, all confirmed: the rate is 100% and the interval says so is unusable.

    The case that prompted the whole question, and the reason no threshold was needed: the
    reader is told the uncertainty instead of being refused the observation.
    """
    out = _run(iso, _bus(iso, [("send", None), ("send", None)]))
    assert out.returncode == 0, out.stderr
    assert "sends=2" in out.stdout
    assert "confirmed       2 = 100.0%" in out.stdout
    assert "[34.2-100.0]" in out.stdout, out.stdout


def test_ci_02_a_high_rate_scope_is_reported_not_refused(iso):
    """CI-02 [U] THE PERVERSITY A WIDTH GATE WOULD HAVE HAD: width grows with p(1-p), so the
    scopes worth reading have the widest intervals. A 50-50 split must still be REPORTED."""
    rows = [("send", "delivered-unconfirmed")] * 10 + [("send", None)] * 10
    out = _run(iso, _bus(iso, rows))
    assert out.returncode == 0, out.stderr
    assert "unconfirmed    10 =  50.0%" in out.stdout
    # a 50% rate over n=20 is the widest case there is, and it is still printed
    assert "unconfirmed" in out.stdout and "50.0%" in out.stdout


def test_ci_03_the_zero_sends_guard_is_kept(iso):
    """CI-03 [U] zero is STRUCTURAL, not a judgement: a rate over no observations is not a
    measurement. That guard stays while every threshold was declined."""
    out = _run(iso, _bus(iso, [("reap", None), ("kill", None)]))
    assert out.returncode == 1
    assert "not a measurement" in out.stdout


def test_ci_04_json_carries_the_same_counts_as_the_text(iso):
    """CI-04 [U] `--json` exists so a consumer never parses the text. My own verification script
    read these numbers with an UNANCHORED regex and `confirmed` matched inside `unconfirmed`,
    nearly reporting a false deviation against a correct fix.

    Asserted AGAINST THE TEXT rather than against expected literals, because the property is
    that the two shapes agree -- a json block with its own independent bug would pass a
    literals-only check.
    """
    path = _bus(
        iso,
        [
            ("send", "delivered-unconfirmed"),
            ("send", "delivered-queued"),
            ("send", "parked-on-wake"),
            ("send", "held-by-inbound-gate"),
            ("send", None),
        ],
    )
    text, js = _run(iso, path), _run(iso, path, "--json")
    assert text.returncode == 0 and js.returncode == 0
    doc = json.loads(js.stdout)
    assert doc["sends"] == 5
    assert f"sends={doc['sends']}" in text.stdout
    for label, bucket in doc["buckets"].items():
        assert f"{label:<11} {bucket['n']:5} =" in text.stdout, label
        assert bucket["ci"][0] <= bucket["rate"] <= bucket["ci"][1], label


@pytest.mark.parametrize(
    ("k", "n", "lo", "hi"),
    [(2, 2, 34.2, 100.0), (0, 2, 0.0, 65.8), (10, 20, 29.9, 70.1), (0, 100, 0.0, 3.7)],
)
def test_ci_05_the_interval_is_the_wilson_score_interval(k, n, lo, hi):
    """CI-05 [U] the arithmetic, pinned at known points so a refactor cannot drift it.

    Wilson and not the normal approximation: at k=0 the normal interval is [0,0], which would
    claim certainty from no positive observations. Wilson gives [0, 3.7] at n=100.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("bur", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    got_lo, got_hi = mod._wilson(k, n)
    assert round(100 * got_lo, 1) == lo, (k, n, got_lo)
    assert round(100 * got_hi, 1) == hi, (k, n, got_hi)
