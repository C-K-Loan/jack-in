"""BFQ (M18 PR B): a claude/codex target MID-TURN is queued into by default.

The engine's own queue takes the line and MERGES it into the running turn as one input, as for a
human typing while it works (absorbed_mid_turn) -- it is not a separate turn. CCT_SEND_WAIT_IDLE=1
restores the old wait. Booting, compaction, blocked states and a human draft keep their old rules.
"""

import dataclasses
import types

import pytest
from conftest import wait_for
from test_snd import arrivals, send, spawn_ready, user_count

from cct import config, engines, messaging
from cct.errors import CctError

QUEUED = engines.QUEUE_PLACEHOLDER


class _Obs:
    def __init__(self, pane="❯ "):
        self.pane = pane
        self.ticks = 0

    def pane_text(self):
        return self.pane

    def wait_tick(self):
        self.ticks += 1


def _settle(iso, monkeypatch, states, *, pane="❯ ", human=False, timeout=0.2, **kw):
    """Run messaging._settle over a scripted state list; return (verdict, wait_ticks)."""
    cfg = dataclasses.replace(
        config.Config.from_env(dict(iso.env)),
        send_settle_timeout=timeout,
        send_total_timeout=timeout,
    )
    seq = iter(states)
    monkeypatch.setattr(messaging, "_die_if_dead", lambda *a: None)
    monkeypatch.setattr(messaging, "_classify", lambda *a: next(seq, states[-1]))
    world = types.SimpleNamespace(tmux=types.SimpleNamespace(has_human_client=lambda n: human))
    obs = _Obs(pane)
    verdict = messaging._settle(cfg, world, "t", "claude", obs, None, None, **kw)
    return verdict, obs.ticks


def test_bfq_01_a_cooking_target_is_not_waited_for_when_queue_busy(iso, monkeypatch):
    assert _settle(iso, monkeypatch, ["cooking", "idle"], queue_busy=True) == ("cooking", 0)


def test_bfq_02_without_queue_busy_a_cooking_target_is_waited_for(iso, monkeypatch):
    assert _settle(iso, monkeypatch, ["cooking", "idle"]) == ("idle", 1)


def test_bfq_03_a_booting_pane_is_still_waited_for(iso, monkeypatch):
    assert _settle(iso, monkeypatch, ["booting", "idle"], queue_busy=True) == ("idle", 1)


def test_bfq_04_a_compacting_pane_is_still_waited_for(iso, monkeypatch):
    pane = "✻ Compacting conversation… (esc to interrupt)\n❯ "
    assert _settle(iso, monkeypatch, ["cooking", "idle"], pane=pane, queue_busy=True) == (
        "idle",
        1,
    )


def test_bfq_05_a_human_draft_is_still_refused_never_queued_over(iso, monkeypatch):
    pane = "─────\n ❯ fix the flaky test in\n─────\n"
    with pytest.raises(CctError) as ei:
        _settle(iso, monkeypatch, ["input_busy"], pane=pane, human=True, queue_busy=True)
    assert "human draft" in str(ei.value)


def test_bfq_06_the_queued_placeholder_is_queued_into_not_waited_out(iso, monkeypatch):
    pane = f"─────\n ❯ {QUEUED.capitalize()}\n─────\n"
    assert _settle(iso, monkeypatch, ["input_busy"], pane=pane, queue_busy=True) == (
        "input_busy",
        0,
    )
    # --fast (skip_wait) is the same: waiting for the placeholder to clear IS waiting for the turn
    assert _settle(iso, monkeypatch, ["input_busy"], pane=pane, skip_wait=True) == ("input_busy", 0)


def test_bfq_07_without_either_the_queued_placeholder_still_fails_loud(iso, monkeypatch):
    pane = f"─────\n ❯ {QUEUED.capitalize()}\n─────\n"
    with pytest.raises(CctError) as ei:
        _settle(iso, monkeypatch, ["input_busy"], pane=pane)
    assert "queued messages pending" in str(ei.value)


def test_bfq_08_the_config_default_queues_and_the_env_opts_out(iso):
    env = {k: v for k, v in iso.env.items() if k != "CCT_SEND_WAIT_IDLE"}
    assert config.Config.from_env(env).send_wait_idle is False
    assert config.Config.from_env(dict(env, CCT_SEND_WAIT_IDLE="1")).send_wait_idle is True
    assert config.Config.from_env(dict(env, CCT_SEND_WAIT_IDLE="0")).send_wait_idle is False
    assert config.Config.__dataclass_fields__["send_wait_idle"].default is False


def test_bfq_09_a_send_to_a_busy_target_lands_mid_turn_by_default(iso):
    name, uuid = spawn_ready(iso, "bfqbusy", wait=False, BUSY_SECONDS="8")
    wait_for(lambda: "esc to interrupt" in iso.pane_text(name), desc="busy")
    before = user_count(iso, uuid)
    r = send(iso, name, "queued mid turn", env={"CCT_SEND_SETTLE_TIMEOUT": "20"}, timeout=40)
    assert r.returncode in (0, 5), r.stderr  # delivered or proven queued; never rc 3
    assert len(arrivals(iso, uuid, "queued mid turn")) == 1
    assert "esc to interrupt" in iso.pane_text(name) or user_count(iso, uuid) >= before


def test_bfq_10_a_just_resumed_busy_pane_is_still_waited_for(iso):
    """REVIVE-WAIT survives M18: a pane we resumed a moment ago has no verified state, so a
    mid-turn boot is waited out, not typed into (the dummy reads the ESC that opens any mid-turn
    paste as an interrupt -- its artifact, and exactly the tell that we typed too early)."""
    repo = iso.repo("bfq-revive")
    uuid, _ = iso.seed_transcript(repo)
    name = iso.name("bfqrevive")
    iso.write_mapping(name, uuid=uuid, cwd=repo)
    r = send(
        iso,
        name,
        "after the boot turn",
        env={"BUSY_SECONDS": "3", "CCT_SEND_SETTLE_TIMEOUT": "12", "CCT_SEND_TOTAL_TIMEOUT": "20"},
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    wait_for(lambda: len(arrivals(iso, uuid, "after the boot turn")) == 1, desc="delivered")
    assert not any(x["raw"] == "\x1b" for x in iso.dummy_received(uuid))
