"""dash/tests/test_webpush.py (the dash half of phone push) as a pytest id for the mutation arms."""

import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_the_dash_push_routes_and_sender():
    script = os.path.join(REPO, "dash", "tests", "test_webpush.py")
    got = subprocess.run(
        [sys.executable, script], capture_output=True, text=True, timeout=240, check=False
    )
    failed = [line for line in got.stdout.splitlines() if line.startswith("FAIL")]
    assert (got.returncode, failed) == (0, []), got.stderr[-2000:]
