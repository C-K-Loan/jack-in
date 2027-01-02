"""A `retrying` record of an earlier dash process reads as failed AND stale: it may have arrived."""

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dash"))


def test_a_record_of_a_dead_retry_job_is_marked_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app

    monkeypatch.setattr(app, "FAILED_SENDS", str(tmp_path / "failed.jsonl"))
    now = int(time.time())
    rec = {"ts": now, "name": "a", "text": "t", "rc": 2, "state": "retrying"}
    app.fs_update(add={**rec, "id": "old", "boot": "another"})
    app.fs_update(add={**rec, "id": "own", "boot": app._FS_BOOT})
    got = {r["id"]: (r["state"], r.get("stale")) for r in app.failed_sends_view("a")}
    assert got == {"old": ("failed", True), "own": ("retrying", None)}
