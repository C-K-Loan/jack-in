"""The dashboard's Tailscale listener starts only behind `srv_listen.tailnet()` (audit H1).

dash/tests/test_listen.py checks the decision; this checks the one place in dash/app.py where
it counts, so taking the guard out turns a test red.
"""

from __future__ import annotations

import pathlib

from conftest import REPO


def test_the_tailnet_listener_starts_only_behind_the_switch() -> None:
    lines = (pathlib.Path(REPO) / "dash" / "app.py").read_text(encoding="utf-8").splitlines()
    starts = [n for n, line in enumerate(lines) if "target=serve_tailnet" in line]
    assert len(starts) == 1
    assert lines[starts[0] - 1].strip() == "if srv_listen.tailnet():"
