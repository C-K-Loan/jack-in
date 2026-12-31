# ruff: noqa: E501
"""LIVE, opt-in: the INSTALLED opencode against the fake provider; re-capture every surface and diff.

Skipped unless `CCT_LIVE_OC=1` (needs `opencode` and `tmux`, a quiet box: load under 25). No network and no
model: the fake provider (test/oc_fake_provider.py) is loopback-only. Omitted from the coverage floor like
the other opt-in files (pyproject omit, named in test_qa). Run:

    CCT_LIVE_OC=1 nice -n 19 python -m pytest test/test_oc_live.py

A new opencode version that moves a surface fails HERE (the parser verdict of the fresh capture no longer
matches the one of the committed fixture), instead of silently turning into a send typed into a dialog.
"""

import os
import shutil
from pathlib import Path

import oc_live_harness as rig
import pytest
from test_ocfixtures import NOT_A_PANE

from cct import engines, prompts

FIX = Path(__file__).resolve().parent.parent / "dash" / "tests" / "fixtures"
LIVE = os.environ.get("CCT_LIVE_OC") == "1"


def verdict(txt, esc):
    """What cct makes of a screen: (lifecycle state, form_open, detected kind)."""
    d = prompts.detect("opencode", esc, esc=esc)
    return (
        engines.classify("opencode", txt),
        engines.form_open("opencode", txt),
        d.kind if d else None,
    )


@pytest.mark.skipif(
    not LIVE or not shutil.which("opencode") or not shutil.which("tmux"),
    reason="CCT_LIVE_OC=1 (needs opencode + tmux): boots a real opencode against a loopback fake model",
)
def test_every_fresh_capture_reads_like_its_committed_fixture(tmp_path):
    if not rig.quiet_box():
        pytest.skip(
            f"box busy (load {rig.load1():.0f} >= {rig.MAX_LOAD:.0f}): a live run would spin opencode"
        )
    assert rig.capture_all(tmp_path) == []
    drift = []
    for fresh in sorted(tmp_path.glob("opencode-*.txt")):
        old = FIX / fresh.name
        if not old.exists():  # a fixture the repo does not pin yet
            continue
        if fresh.name in NOT_A_PANE:  # the shell after /exit: not judged by its text
            continue
        new_v = verdict(fresh.read_text(), fresh.with_suffix(".ansi").read_text())
        old_txt = "".join(ln for ln in old.read_text().splitlines(True) if not ln.startswith("# "))
        old_ansi = old.with_suffix(".ansi")
        old_v = verdict(old_txt, old_ansi.read_text() if old_ansi.exists() else old_txt)
        if new_v != old_v:
            drift.append(f"{fresh.name}: committed {old_v} -> fresh {new_v}")
    assert not drift, "\n".join(drift)
