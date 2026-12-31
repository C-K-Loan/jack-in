"""A sandboxed cell agent gets NO automated nudge; a normal agent still does.

A cell agent (opencode, HOME=/state) got the harness's 'YO there is NO
fleet report for your fleet ... ~/Agent/cct/FLEET-REPORT-SCHEMA.md' and went looking for a host path
it cannot reach. Every automated sender (the dash's `--from cct-harness-system` nudges, the reaper's
ask, heartbeat ticks) funnels through `messaging.send`, so the ONE gate lives there.
Fakes only: no tmux, no engine.
"""

from __future__ import annotations

import pytest

from cct import messaging, orgs, sandboxmodel, settings
from cct.config import Config

NUDGES = {  # one real text per nudge kind (dash/app.py), each sent the way the dash sends it
    "missing-report": (
        "cct-harness-system",
        "YO there is NO fleet report for your fleet. Run: cct fleet-report set",
    ),
    "stale-report": (
        "cct-harness-system",
        "your fleet report is 5h old: cct fleet-report set (~/Agent/cct/FLEET-REPORT-SCHEMA.md)",
    ),
    "stale-status": (
        "cct-harness-system",
        "Status is stale (>2 h): refresh cct agent-status + cct fleet-report set.",
    ),
    "stale-ask": (
        "cct-harness-system",
        "USER asks: is your fleet-report NEEDS-HUMAN item 'x' still relevant, or is it stale?",
    ),
    "reaper-ask": ("cct-reaper", "cct-reaper: you have been idle 3h. Reply KEEP"),
}


class _World:
    """The two calls `send` makes before the gate: the mapping row and `has_live`."""

    def __init__(self, rows):
        self.rows = rows

    def mapping(self, name):
        return self.rows.get(name)

    def has_live(self, name):
        return False


@pytest.fixture
def fleets(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    cfg = Config.from_env({"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"})
    orgs.add_org_file(cfg, "acme")
    orgs.add_fleet(cfg, "acme", "cellf")
    orgs.add_fleet(cfg, "acme", "plain")
    settings.set_value(cfg, "fleet", "cellf", "isolation", {"state": "on", "model": "local"})
    world = _World(
        {
            "cell-a": {"fleet": "cellf"},
            "norm-a": {"fleet": "plain"},
            "loose": {},
            "ghost": {"fleet": "nowhere"},
        }
    )
    parked = []
    monkeypatch.setattr(
        messaging,
        "_park_on_wake",
        lambda cfg, world, target, m, msg, **kw: parked.append((target, msg)) or 0,
    )
    monkeypatch.setattr(messaging.mapping_mod, "refuse_archived", lambda cfg, t: None)
    monkeypatch.setattr(messaging.codexid, "backstop", lambda cfg, world, t: None)
    return cfg, world, parked


@pytest.mark.parametrize("kind", sorted(NUDGES))
def test_cn_01_no_nudge_kind_reaches_a_cell_agent(fleets, kind, capsys):
    cfg, world, parked = fleets
    sender, text = NUDGES[kind]
    assert messaging.send(cfg, world, "cell-a", text, from_override=sender, on_wake=True) == 0
    assert parked == []  # nothing parked, nothing typed, nothing revived
    assert "sandboxed cell agent gets no automated nudges" in capsys.readouterr().err


@pytest.mark.parametrize("kind", sorted(NUDGES))
def test_cn_02_every_nudge_kind_still_reaches_a_normal_agent(fleets, kind):
    cfg, world, parked = fleets
    sender, text = NUDGES[kind]
    assert messaging.send(cfg, world, "norm-a", text, from_override=sender, on_wake=True) == 0
    assert parked == [("norm-a", text)]


def test_cn_03_a_heartbeat_tick_skips_a_cell_but_not_a_normal_agent(fleets):
    cfg, world, parked = fleets
    tick = "[heartbeat] keep going"
    assert messaging.send(cfg, world, "cell-a", tick, attribute=False, on_wake=True) == 0
    assert messaging.send(cfg, world, "norm-a", tick, attribute=False, on_wake=True) == 0
    assert parked == [("norm-a", tick)]


def test_cn_04_a_peer_or_human_message_to_a_cell_is_not_gated(fleets):
    cfg, world, parked = fleets
    assert (
        messaging.send(
            cfg, world, "cell-a", "hello from a peer", from_override="some-peer", on_wake=True
        )
        == 0
    )
    assert (
        messaging.send(
            cfg, world, "cell-a", "/model x", from_override="user", attribute=False, on_wake=True
        )
        == 0
    )
    assert [t for t, _ in parked] == ["cell-a", "cell-a"]


def test_cn_05_the_cell_predicate_needs_a_fleet_in_an_org_with_an_isolated_cell(fleets):
    cfg, world, _ = fleets
    is_cell = sandboxmodel.is_cell_agent
    assert is_cell(cfg, world.mapping("cell-a")) is True
    assert not is_cell(cfg, world.mapping("norm-a"))
    assert not is_cell(cfg, world.mapping("loose"))  # no fleet
    assert not is_cell(cfg, world.mapping("ghost"))  # a fleet no org owns
    assert not is_cell(cfg, None)  # no mapping row
