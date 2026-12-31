"""CCT_TEST_WAIT_LOG: the opt-in wait_for log used to hunt cov-leg stalls (unit 17).

Covers both outcomes and the off state, so the instrumentation itself stays at 100% and
can never be the thing that hides a flake.
"""

from __future__ import annotations

import json

import pytest
from conftest import wait_for


def _rows(path):
    with open(path) as fh:
        return [json.loads(ln) for ln in fh if ln.strip()]


def test_wait_log_records_success_and_timeout(tmp_path, monkeypatch):
    log = tmp_path / "waits.jsonl"
    monkeypatch.setenv("CCT_TEST_WAIT_LOG", str(log))
    assert wait_for(lambda: 42, timeout=1, desc="instant") == 42
    with pytest.raises(AssertionError, match=r"timed out after 0\.05s waiting for never"):
        wait_for(lambda: False, timeout=0.05, interval=0.01, desc="never")
    rows = _rows(log)
    assert [(r["desc"], r["ok"], r["timeout"]) for r in rows] == [
        ("instant", True, 1),
        ("never", False, 0.05),
    ]
    assert rows[0]["elapsed"] < 1 and rows[1]["elapsed"] >= 0.05
    assert "test_wait_log_records_success_and_timeout" in rows[0]["test"]
    assert isinstance(rows[0]["load1"], float)


def test_wait_log_off_writes_nothing(tmp_path, monkeypatch):
    log = tmp_path / "waits.jsonl"
    monkeypatch.delenv("CCT_TEST_WAIT_LOG", raising=False)
    assert wait_for(lambda: True, desc="quiet") is True
    assert not log.exists()


def test_wait_log_write_failure_never_changes_the_outcome(tmp_path, monkeypatch):
    monkeypatch.setenv("CCT_TEST_WAIT_LOG", str(tmp_path / "no-such-dir" / "w.jsonl"))
    assert wait_for(lambda: "ok", desc="unwritable") == "ok"
