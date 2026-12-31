"""Reaper self-deallocate mode: idle agents are ASKED to end themselves; nothing is ever killed."""

import dataclasses
import io
import os

import pytest
from test_reaper import NOW, UUID, _Tmux, _World

from cct import errlog
from cct import messaging as MSG
from cct import monitor as M
from cct import reaper as R
from cct.config import Config
from cct.errors import failed

H12 = 43200


def _cfg(iso, **env):
    return dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_REAP_SELF": "on", **env})


def _make(iso, **mapping):
    name = iso.name("sd")
    iso.write_mapping(name, **({"uuid": UUID, "engine": "claude"} | mapping))
    return name, _Tmux(name, act=NOW - 13 * 3600)


def _sweep(cfg, tmux, *, reap="on", now=NOW, ask_max=5):
    out = io.StringIO()
    res = M.monitor_pass(
        cfg, _World(cfg, tmux), reap=reap, after=H12, now=now, out=out, ask_window=900.0,
        ask_max=ask_max,
    )  # fmt: skip
    return res, out.getvalue()


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(MSG, "send", lambda cfg, w, t, m, **kw: calls.append((t, m, kw)) or 0)
    return calls


def test_rps_01b_a_target_that_killed_itself_on_the_ask_counts_as_asked(iso, monkeypatch):
    """2026-12-08: ghost-marketing and tracker ran the `cct kill` the ask told them to run, while
    send was still verifying; send said 'died mid-send' and the monitor printed 'ask FAILED'."""
    cfg = _cfg(iso)
    name, tmux = _make(iso)

    def died(cfg, world, target, msg, **kw):
        raise failed(f"cct send: target '{target}' died mid-send — nothing delivered")

    monkeypatch.setattr(MSG, "send", died)
    tmux.has_session = lambda n: False  # it obeyed: the pane is gone
    res, out = _sweep(cfg, tmux)
    assert f"ASKED '{name}'" in out and "FAILED" not in out
    assert R.load(cfg, name)["asked"] == NOW and tmux.killed == []
    # the same error with the pane still there is a real failure, asked again next sweep
    R.clear(cfg, name)
    tmux.has_session = lambda n: True
    _, out2 = _sweep(cfg, tmux)
    assert "ask FAILED" in out2 and R.load(cfg, name)["asked"] is None


def test_rps_01_a_long_idle_agent_is_asked_once_in_plain_english(iso, sent):
    cfg = _cfg(iso)
    name, tmux = _make(iso)
    res, out = _sweep(cfg, tmux)
    [(target, msg, kw)] = sent
    assert target == name and kw["from_override"] == "cct-reaper"
    assert msg == (
        "cct-reaper (the operator's standing policy): You've been idle for 13h. "
        f"If nothing is in progress right now, run `cct kill {name}`. Think of it as cryo sleep, "
        "not shutdown: your transcript and mapping are kept, and you are auto-revived the moment "
        "the human or any agent messages you (the message wakes you and is delivered). "
        "Waiting for someone's next "
        "message is NOT a reason to stay up. Only stay up if a job you started is still running "
        "(a build, bench, download, timer); then reply `cct send cct-reaper KEEP`."
    )
    assert f"ASKED '{name}'" in out and tmux.killed == [] and "reaped" not in res.values()
    assert R.load(cfg, name)["asked"] == NOW


def test_rps_02_asked_again_only_after_another_full_idle_stretch_and_never_killed(iso, sent):
    cfg = _cfg(iso)
    name, tmux = _make(iso)
    _sweep(cfg, tmux)
    _sweep(cfg, tmux, now=NOW + 1800)  # next timer tick: still the same stretch
    assert len(sent) == 1
    tmux.act = NOW  # the ask's own reply turn restarted the idle clock
    _sweep(cfg, tmux, now=NOW + H12 - 60)
    assert len(sent) == 1
    _sweep(cfg, tmux, now=NOW + H12 + 61)
    assert len(sent) == 2 and tmux.killed == []


def test_rps_03_dry_prints_who_would_be_asked_and_sends_nothing(iso, sent):
    cfg = _cfg(iso)
    name, tmux = _make(iso)
    _, out = _sweep(cfg, tmux, reap="dry")
    assert sent == [] and f"would-ask '{name}' to deallocate itself (idle 13h)" in out
    assert R.load(cfg, name)["asked"] is None


def test_rps_04_skip_rules_attached_heartbeat_and_not_idle_long_enough(iso, sent):
    cfg = _cfg(iso)
    name, tmux = _make(iso)
    tmux.attached = True
    assert "a client is attached" in _sweep(cfg, tmux, reap="dry")[1]
    tmux.attached = False
    os.makedirs(cfg.hb_dir, exist_ok=True)
    with open(os.path.join(cfg.hb_dir, name + ".json"), "w") as fh:
        fh.write(f'{{"pid": {os.getpid()}}}')
    assert "live heartbeat" in _sweep(cfg, tmux, reap="dry")[1]
    os.unlink(os.path.join(cfg.hb_dir, name + ".json"))
    tmux.act = NOW - 3600  # one hour idle
    assert "↳" not in _sweep(cfg, tmux)[1] and sent == []


def test_rps_05_a_blocked_agent_is_spared_live_and_the_cap_postpones(iso, sent):
    cfg = _cfg(iso)
    name, tmux = _make(iso, uuid="")
    assert "↳" not in _sweep(cfg, tmux)[1] and sent == []  # spared silently when live
    name, tmux = _make(iso)
    _, out = _sweep(cfg, tmux, ask_max=0)
    assert "ask postponed" in out and sent == []


def test_rps_06_failures_are_retried_and_an_unproven_send_is_not_repeated(iso, monkeypatch):
    cfg = _cfg(iso)
    name, tmux = _make(iso)

    from cct.errors import CctError

    monkeypatch.setattr(MSG, "send", lambda *a, **k: (_ for _ in ()).throw(CctError("gone")))
    assert "ask FAILED" in _sweep(cfg, tmux)[1] and R.load(cfg, name)["asked"] is None
    assert [r["signature"] for r in errlog.read(cfg.cct_dir)] == ["reaper ask not delivered"]
    monkeypatch.setattr(MSG, "send", lambda *a, **k: 8)
    assert "NOT DELIVERED" in _sweep(cfg, tmux)[1] and R.load(cfg, name)["asked"] is None
    monkeypatch.setattr(MSG, "send", lambda *a, **k: 5)
    assert "ASKED" in _sweep(cfg, tmux)[1] and R.load(cfg, name)["asked"] == NOW


def test_rps_07_run_defaults_to_12h_and_dry_flag_beats_env_on_but_not_off(iso, monkeypatch, sent):
    seen = {}
    monkeypatch.setattr(M, "monitor_pass", lambda *a, **k: seen.update(k))
    monkeypatch.setattr(M, "_acquire_monitor_lock", lambda cfg: open(os.devnull))
    cfg = _cfg(iso, CCT_REAP="on")
    M.run(cfg, _World(cfg, None), once=True)
    assert seen["after"] == H12 and seen["reap"] == "on"
    M.run(cfg, _World(cfg, None), once=True, reap="dry")
    assert seen["reap"] == "dry"
    M.run(_cfg(iso, CCT_REAP="off"), _World(cfg, None), once=True, reap="dry")
    assert seen["reap"] == "off"
    plain = dataclasses.replace(cfg, env={"CCT_REAP": "dry"})
    M.run(plain, _World(cfg, None), once=True)
    assert seen["after"] == M.DEFAULT_REAP_AFTER
    assert isinstance(Config, type) and not R.self_mode(plain)


def test_rps_08_monitor_dry_flag_reaches_run(iso, monkeypatch):
    from cct import cli

    seen = {}
    monkeypatch.setattr(M, "run", lambda cfg, world, **k: seen.update(k) or 0)
    assert cli.cmd_monitor(iso.cfg, ["--once", "--dry"]) == 0
    assert seen["reap"] == "dry" and seen["once"] is True


def test_rps_09_a_keep_reply_defers_the_next_self_ask(iso, sent):
    """The text offers KEEP, so KEEP must work in self mode too (it used to clear the ask and the
    very next sweep asked again)."""
    cfg = _cfg(iso)
    name, tmux = _make(iso)
    _sweep(cfg, tmux)
    assert len(sent) == 1
    until = R.record_keep(cfg, name, now=NOW + 60)  # the agent replied KEEP
    _sweep(cfg, tmux, now=NOW + 120)
    assert len(sent) == 1  # still deferred
    _sweep(cfg, tmux, now=until + 1)
    assert len(sent) == 2  # the deferral ended: asked again
