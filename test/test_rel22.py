"""#22: unbounded growth (review B14/B16, the items still open): bus rotation, bounded codex
history read, bounded dash caches."""

import json
import os

import pytest

from cct import bus, codexid, peek

pytestmark = pytest.mark.integration


def _rec(i, to="alpha"):
    return {"ts": "2026-11-18T00:00:00Z", "from": "x", "to": to, "text": f"m{i}"}


def _write_bus(cfg, rows):
    os.makedirs(os.path.dirname(cfg.bus), exist_ok=True)
    with open(cfg.bus, "w") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in rows)


def test_rel22_01_bus_rotates_once_over_the_cap(iso):
    cfg = iso.cfg
    cfg.env["CCT_BUS_MAX_BYTES"] = "300"
    assert bus.rotate_if_big(cfg) is False  # no bus yet (OSError arm)
    _write_bus(cfg, [_rec(i) for i in range(3)])
    assert bus.rotate_if_big(cfg) is False  # under the cap
    _write_bus(cfg, [_rec(i) for i in range(10)])
    old = open(cfg.bus).read()
    assert bus.rotate_if_big(cfg) is True
    assert not os.path.exists(cfg.bus) and open(cfg.bus + ".1").read() == old
    assert bus.rotate_if_big(cfg) is False  # nothing left to rotate


def test_rel22_02_rotation_rechecks_size_under_the_lock(iso, monkeypatch):
    """Two writers both saw the bus big; the second finds it already small under the lock and
    must NOT replace .1 with the fresh file."""
    cfg = iso.cfg
    cfg.env["CCT_BUS_MAX_BYTES"] = "300"
    _write_bus(cfg, [_rec(0)])
    monkeypatch.setattr(os.path, "getsize", lambda p: 10_000)  # the stale pre-lock answer
    assert bus.rotate_if_big(cfg) is False
    assert os.path.exists(cfg.bus) and not os.path.exists(cfg.bus + ".1")


def test_rel22_03_bad_cap_falls_back_to_default(iso):
    cfg = iso.cfg  # a property: a fresh Config per access, so hold ONE
    cfg.env["CCT_BUS_MAX_BYTES"] = "lots"
    assert bus._cap(cfg) == bus.MAX_BYTES
    cfg.env["CCT_BUS_MAX_BYTES"] = "7"
    assert bus._cap(cfg) == 7


def test_rel22_04_log_message_rotates_and_peek_reads_across_the_rotation(iso):
    """Revert the rotate call in log_message -> the bus never rotates -> RED. Revert the `.1`
    chain in peek -> the pre-rotation rows vanish from peek -> RED."""
    cfg = iso.cfg
    cfg.env["CCT_BUS_MAX_BYTES"] = "1200"
    for i in range(12):
        bus.log_message(cfg, "x", "alpha", "p", "normal", "msg", f"m{i}")
    assert os.path.exists(cfg.bus + ".1")
    assert os.path.getsize(cfg.bus) <= 1200 + 300  # the active file stays near the cap
    texts = [r["text"] for r in peek._recent_for(cfg, "alpha", 12)]
    assert texts == [f"m{i}" for i in range(12)]  # newest-last, across both generations


def test_rel22_05_codex_history_reads_only_the_tail(iso, monkeypatch):
    cfg = iso.cfg
    os.makedirs(cfg.codex_dir, exist_ok=True)
    hist = os.path.join(cfg.codex_dir, "history.jsonl")
    old = {"session_id": "S-OLD", "ts": 1, "text": "ancient prompt"}
    new = {"session_id": "S-NEW", "ts": 2, "text": "fresh prompt"}
    pad = [{"session_id": "S-PAD", "ts": 0, "text": "p" * 200}] * 20
    with open(hist, "w") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in [old, *pad, new])
    monkeypatch.setattr(codexid, "HISTORY_TAIL_BYTES", 1500)
    assert codexid.id_from_history(cfg, "fresh prompt") == "S-NEW"
    assert codexid.id_from_history(cfg, "ancient prompt") == ""  # outside the window
    monkeypatch.setattr(codexid, "HISTORY_TAIL_BYTES", 1 << 20)  # whole file inside the window
    assert codexid.id_from_history(cfg, "ancient prompt") == "S-OLD"


def test_rel22_06_dash_transcript_caches_are_capped(monkeypatch):
    import importlib.util
    import pathlib

    dash = pathlib.Path(__file__).resolve().parent.parent / "dash"
    monkeypatch.syspath_prepend(str(dash))
    spec = importlib.util.spec_from_file_location("dash_app_rel22", dash / "app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cache: dict = {}
    for i in range(mod._CACHE_CAP + 50):
        mod._cache_put(cache, f"/t/{i}", (i,))
    assert len(cache) == mod._CACHE_CAP
    assert "/t/0" not in cache and f"/t/{mod._CACHE_CAP + 49}" in cache  # oldest evicted
    mod._cache_put(cache, "/t/60", (99,))  # a refresh moves to the back
    assert list(cache)[-1] == "/t/60"
