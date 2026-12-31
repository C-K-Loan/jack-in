"""Heartbeat self-check: tick counter, reset, Fable threshold, nudge text, kill switch."""

from __future__ import annotations

import dataclasses
import io
import os

from cct import cli, config, heartbeat, mapping


def _cfg(tmp_path, **env):
    base = config.Config.from_env({"CCT_PROFILE": os.devnull})
    return dataclasses.replace(base, hb_dir=str(tmp_path), env=env)


def _beat(cfg, name, n):
    return [heartbeat.count_tick(cfg, name) for _ in range(n)]


def test_hbs_01_the_nudge_fires_at_the_threshold_and_every_threshold_after(tmp_path, monkeypatch):
    monkeypatch.setattr(mapping, "load_listing", lambda *_: {"model": "sonnet"})
    cfg = _cfg(tmp_path)
    out = _beat(cfg, "a", 40)
    assert [i + 1 for i, t in enumerate(out) if t] == [20, 40]
    assert out[19].startswith("You've had 20 heartbeat ticks in a row.")
    assert heartbeat.read_ticks(cfg, "a") == 40


def test_hbs_02_fable_agents_get_the_lower_threshold_and_both_are_config(tmp_path, monkeypatch):
    monkeypatch.setattr(mapping, "load_listing", lambda *_: {"model": "claude-fable-5-2"})
    assert [i + 1 for i, t in enumerate(_beat(_cfg(tmp_path), "f", 20)) if t] == [10, 20]
    cfg = _cfg(tmp_path, CCT_HB_NUDGE_TICKS_FABLE="3", CCT_HB_NUDGE_TICKS="junk")
    assert heartbeat.nudge_threshold(cfg, "f") == 3
    monkeypatch.setattr(mapping, "load_listing", lambda *_: None)  # unknown model: normal
    assert heartbeat.nudge_threshold(cfg, "f") == 20
    assert heartbeat.nudge_threshold(_cfg(tmp_path, CCT_HB_NUDGE_TICKS="5"), "f") == 5


def test_hbs_03_a_real_message_or_a_rearm_resets_the_count(tmp_path, monkeypatch):
    monkeypatch.setattr(mapping, "load_listing", lambda *_: {})
    cfg = _cfg(tmp_path)
    _beat(cfg, "a", 7)
    heartbeat.note_inbound(cfg, "a")
    assert heartbeat.read_ticks(cfg, "a") == 0
    heartbeat.note_inbound(cfg, "a")  # nothing to reset is fine
    _beat(cfg, "a", 3)
    heartbeat.reset_ticks(cfg, "a")
    assert not os.path.exists(os.path.join(str(tmp_path), "a.ticks"))
    open(os.path.join(str(tmp_path), "b.ticks"), "w").write("garbage")
    assert heartbeat.read_ticks(cfg, "b") == 0


def test_hbs_04_the_text_names_the_real_verbs():
    t = heartbeat.nudge_text(20)
    assert "20 heartbeat ticks in a row" in t
    assert "`cct heartbeat <interval> <duration> <message>`" in t
    assert t.count("`cct heartbeat --stop`") == 2
    assert "ask your manager" in t and "If you are a manager, decide yourself." in t


def test_hbs_05_the_kill_switch_counts_nothing(tmp_path):
    cfg = _cfg(tmp_path, CCT_HB_SELFCHECK="OFF")
    assert not heartbeat.selfcheck_on(cfg)
    assert _beat(cfg, "a", 30) == [""] * 30
    assert heartbeat.read_ticks(cfg, "a") == 0


def test_hbs_06_list_and_status_show_the_tick_count(tmp_path):
    row = heartbeat._list_row("a", "live", {"interval_s": 60, "duration_s": 600}, 12)
    assert row.endswith("ticks=12")
    assert "ticks=0" in heartbeat._list_row("a", "expired", {})
    assert "ticks=0" in heartbeat._list_row("a", "stale", {}, 0)


def test_hbs_07_only_a_delivered_real_message_resets(tmp_path, monkeypatch):
    monkeypatch.setattr(mapping, "load_listing", lambda *_: {})
    cfg = _cfg(tmp_path)
    for rc, na, want in [(0, False, 0), (5, False, 0), (0, True, 4), (1, False, 4)]:
        heartbeat.reset_ticks(cfg, "a")
        _beat(cfg, "a", 4)
        cli._heartbeat_inbound(cfg, rc, "a", na)
        assert heartbeat.read_ticks(cfg, "a") == want
    cli._heartbeat_inbound(None, 0, "a", False)  # a failure here never fails the send


def test_hbs_08_list_all_prints_ticks(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(heartbeat, "_row_names", lambda c: ["a"])
    monkeypatch.setattr(heartbeat, "_classify", lambda c, n: ("expired", {}))
    monkeypatch.setattr(heartbeat, "read_ticks", lambda c, n: 9)
    buf = io.StringIO()
    heartbeat.list_all(cfg, None, buf)
    assert "ticks=9" in buf.getvalue()
