"""M22 A: parked mail and a stuck-box flag get a PERIODIC visit, not just the next send."""

import io
import types

import pytest

from cct import alerts, boxstuck, cli, engines, mapping, monitor, outbox, registry
from cct.errors import CctError


class _Tmux:
    def __init__(self, live):
        self.live = live

    def list_session_names(self):
        return list(self.live)

    def capture_pane(self, name, scrollback=0):
        return " > words\n"


def _world(*live):
    return types.SimpleNamespace(tmux=_Tmux(live))


def _stuck(cfg, name, age=400.0):
    boxstuck.note_refusal(cfg, None, name)
    rec = boxstuck._read(cfg, name)
    rec["first"] -= age
    boxstuck._write(cfg, name, rec)


class _Seen(list):
    """What the tick did (replay/heal calls) plus the state each pane is scripted to be in."""

    def __init__(self):
        super().__init__()
        self.state = {}


@pytest.fixture
def seen(monkeypatch):
    calls = _Seen()
    monkeypatch.setattr(monitor, "classify", lambda cfg, w, n: calls.state[n])
    monkeypatch.setattr(
        outbox, "replay", lambda cfg, w, n, e, out=None, **k: calls.append(("replay", n)) or []
    )
    monkeypatch.setattr(boxstuck, "heal", lambda cfg, w, n, e: calls.append(("heal", n)))
    return calls


def test_m22a_the_tick_visits_a_stuck_pane_that_the_sweep_skipped(iso, seen):
    """M22 A: the sweep visited only `idle` panes and a stuck pane is `input_busy`: no replay, no
    age flag, no alert, ever. The tick visits every pane with parked rows or a flag, by state.
    FIX-REVERT: `_PARKED_STATES` back to idle/idle_bg -> the input_busy pane is not visited.
    """
    name = iso.name("stuck")
    outbox._append(iso.cfg, name, {"op": "open", "id": "x", "pid": 2**30}, sync=False)
    seen.state[name] = "input_busy"
    assert monitor.parked_tick(iso.cfg, _world(name), io.StringIO()) == 1
    assert seen == [("replay", name), ("heal", name)]


@pytest.mark.parametrize("state", ["cooking", "booting", "dormant", "blocked"])
def test_m22a_a_pane_that_is_not_at_a_prompt_is_left_alone(iso, seen, state):
    name = iso.name("busy")
    outbox._append(iso.cfg, name, {"op": "open", "id": "x", "pid": 2**30}, sync=False)
    seen.state[name] = state
    assert monitor.parked_tick(iso.cfg, _world(name), io.StringIO()) == 1
    assert seen == []


def test_m22a_the_tick_skips_dead_panes_and_costs_nothing_when_nothing_is_parked(iso, seen):
    no_tmux = types.SimpleNamespace()  # any tmux call raises AttributeError: nothing to visit
    assert monitor.parked_tick(iso.cfg, types.SimpleNamespace(tmux=no_tmux)) == 0
    gone = iso.name("gone")
    outbox._append(iso.cfg, gone, {"op": "open", "id": "x", "pid": 2**30}, sync=False)
    boxstuck.note_refusal(iso.cfg, None, iso.name("flagonly"))  # a flag with no rows is visited too
    seen.state[iso.name("flagonly")] = "idle"
    assert monitor.parked_tick(iso.cfg, _world(iso.name("flagonly")), io.StringIO()) == 1
    assert seen == [("heal", iso.name("flagonly"))]  # no rows: replay has nothing to do


def test_m22a_the_age_alert_fires_from_the_tick_for_a_stuck_pane(iso, monkeypatch):
    """The flag/alert after 5 minutes reaches the manager although no send comes and the pane is
    input_busy (real heal, real flag file). FIX-REVERT: no tick -> nothing alerts -> RED."""
    sent = []
    monkeypatch.setattr(alerts, "_route", lambda c, w, d: "live")
    monkeypatch.setattr(alerts, "_deliver", lambda c, w, d, r, b: sent.append(d) or 0)
    monkeypatch.setattr(mapping, "load_listing", lambda c, n, **kw: {})
    monkeypatch.setattr(registry, "fleet_agents", lambda c, f: ([], True))
    monkeypatch.setattr(engines, "input_line_text", lambda e, p: "foreign words")
    monkeypatch.setattr(monitor, "classify", lambda cfg, w, n: "input_busy")
    monkeypatch.setattr(outbox, "replay", lambda *a, **k: [])
    name = iso.name("old")
    _stuck(iso.cfg, name)
    monitor.parked_tick(iso.cfg, _world(name), io.StringIO())
    monitor.parked_tick(iso.cfg, _world(name), io.StringIO())
    assert sent == [iso.cfg.alert_target]  # once


def test_m22a_the_minute_timer_runs_the_tick(iso, monkeypatch):
    """`cct outbox --revive` is what the installed minute timer runs. A tick that raises must not
    fail it. FIX-REVERT: drop the `_parked_tick(cfg)` call -> RED."""
    ticks = []
    monkeypatch.setattr(monitor, "parked_tick", lambda cfg, world: ticks.append(1))
    assert cli._outbox_act(iso.cfg, {"revive": True}) == 0
    assert ticks == [1]

    def boom(cfg, world):
        raise CctError("tmux gone", 1)

    monkeypatch.setattr(monitor, "parked_tick", boom)
    assert cli._outbox_act(iso.cfg, {"revive": True}) == 0


def test_m22a_listings_of_parked_targets_and_flags(iso):
    assert outbox.targets(iso.cfg) == [] and boxstuck.flagged_names(iso.cfg) == []
    outbox._append(iso.cfg, "b", {"op": "open", "id": "1"}, sync=False)
    outbox._append(iso.cfg, "a", {"op": "open", "id": "2"}, sync=False)
    import os

    os.makedirs(os.path.join(iso.cfg.outbox_dir, "net"), exist_ok=True)  # the cross-host store
    boxstuck.note_refusal(iso.cfg, None, "z")
    assert outbox.targets(iso.cfg) == ["a", "b"]
    assert boxstuck.flagged_names(iso.cfg) == ["z"]


def test_m22_alert_goes_to_the_alert_target_when_the_manager_is_dormant(iso, monkeypatch):
    """host-c-infra-manager's box sat stuck 50 min: its fleet manager was a DORMANT agent, so the
    alert was only parked in a sleeping inbox and nobody saw it."""
    import dataclasses

    cfg = dataclasses.replace(iso.cfg, alert_target="the-master")
    sent = []
    monkeypatch.setattr(boxstuck, "_still_stuck", lambda *a: True)
    monkeypatch.setattr(boxstuck, "_manager", lambda c, n: "sleeping-manager")
    monkeypatch.setattr(
        alerts, "_route", lambda c, w, d: "park" if d == "sleeping-manager" else "live"
    )
    monkeypatch.setattr(alerts, "_deliver", lambda c, w, d, route, body: sent.append((d, route)))
    boxstuck._alert(cfg, object(), "stuck-one", {"first": 1.0, "last": 700.0})
    assert sent == [("the-master", "live")]
    # a LIVE manager still gets it (and the target is not also told)
    sent.clear()
    monkeypatch.setattr(alerts, "_route", lambda c, w, d: "live")
    boxstuck._alert(cfg, object(), "stuck-one", {"first": 1.0, "last": 700.0})
    assert sent == [("sleeping-manager", "live")]
