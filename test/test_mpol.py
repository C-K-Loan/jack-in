"""MPOL: the pure model-switch policy (`decide` + `load`); not wired to `cct model` yet."""

from __future__ import annotations

import itertools
import json

import pytest

from cct import modelpolicy as mp
from cct import modelswitch

H, S, O, F = "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"
NOW = 1_000_000.0
DOC = {
    "default": {"max_tier": "sonnet"},
    "agents": {"lead": {"may_switch": ["cct-*-dev"], "max_tier": "opus"}},
    "fleets": {"lanes": {"max_tier": "opus", "per_day": 1}},
}
POL = mp.load(DOC)


def d(actor, agent, a, b, policy=POL, **kw):
    kw.setdefault("why", "queue empty")
    kw.setdefault("now", NOW)
    return mp.decide(actor, agent, a, b, policy, **kw)


def test_mpol_01_tiers_cover_exactly_the_switchable_models():
    assert set(mp.MODEL_TIER) == set(modelswitch.MODELS)
    assert sorted(mp.MODEL_TIER.values(), key=mp.TIERS.index) == list(mp.TIERS)


def test_mpol_02_human_always_allowed_but_only_for_a_known_model():
    assert d(mp.HUMAN, "x", S, F, None, why="").allow  # no policy, no why, fable: still fine
    r = d(mp.HUMAN, "x", S, "gpt-5")
    assert (r.allow, r.rule) == (False, "unknown-model")
    assert d("a", "a", S, "", POL).rule == "unknown-model"


def test_mpol_03_no_policy_or_malformed_policy_denies():
    assert d("a", "a", S, H, None).rule == "no-policy"
    assert mp.load_safe("{nope") is None
    assert d("a", "a", S, H, mp.load_safe("[]")).rule == "no-policy"
    assert mp.load_safe(None) is None


def test_mpol_04_every_tier_pair_for_self_under_each_ceiling():
    for ceiling in mp.TIERS:
        pol = mp.load({"default": {"max_tier": ceiling, "per_day": 9, "cooldown_min": 0}})
        for a, b in itertools.permutations(mp.MODEL_TIER, 2):
            r = d("a", "a", a, b, pol)
            ta, tb = mp.MODEL_TIER[a], mp.MODEL_TIER[b]
            up = mp.TIERS.index(tb) > mp.TIERS.index(ta)
            if tb == "fable":
                want = "fable"
            elif up and mp.TIERS.index(tb) > mp.TIERS.index(ceiling):
                want = "tier"
            else:
                want = "allowed"
            assert r.rule == want, (ceiling, a, b)
            assert r.allow == (want == "allowed")


def test_mpol_05_moving_down_is_allowed_above_the_ceiling():
    pol = mp.load({"default": {"max_tier": "haiku"}})
    assert d("a", "a", O, S, pol).allow


def test_mpol_06_unreadable_current_model_counts_as_up():
    assert d("a", "a", "", O).rule == "tier"  # sonnet ceiling
    assert d("a", "a", "", H).allow


def test_mpol_07_same_model_is_a_noop():
    assert d("a", "a", S, S).rule == "noop"
    assert d("a", "b", S, S).rule == "scope"  # an outsider does not learn the model from "noop"


def test_mpol_08_scope_self_glob_and_not_others():
    assert d("a", "a", S, H).allow  # self, default rule
    assert d("a", "b", S, H).rule == "scope"  # default may_switch is self only
    assert d("lead", "cct-x-dev", O, S).allow  # glob match
    assert d("lead", "cct-x-master", O, S).rule == "scope"
    assert d("lead", "lead", O, S).allow  # a rule with globs still covers itself


def test_mpol_09_fable_is_human_only_even_for_a_named_master():
    r = d("lead", "lead", O, F)
    assert (r.allow, r.rule) == (False, "fable")


def test_mpol_10_why_is_required_and_capped():
    assert d("a", "a", S, H, why="").rule == "why"
    assert d("a", "a", S, H, why="   ").rule == "why"
    assert d("a", "a", S, H, why="x" * 201).rule == "why"
    assert d("a", "a", S, H, why="x" * 200).allow


def test_mpol_11_fleet_rule_applies_and_agent_rule_wins():
    assert d("m", "m", S, O, fleet="lanes").allow  # fleet raises the ceiling
    assert d("m", "m", S, O, fleet="other").rule == "tier"
    assert d("lead", "lead", S, O, fleet="other").allow  # agent rule beats the fleet/default


def test_mpol_12_busy_blocks_another_agent_but_not_self():
    assert d("lead", "cct-x-dev", O, S, busy=True).rule == "busy"
    assert d("a", "a", S, H, busy=True).allow


def test_mpol_13_cooldown_boundary():
    last = NOW - 60 * 60
    assert d("a", "a", S, H, history=[last]).allow  # exactly 60 min ago
    assert d("a", "a", S, H, history=[last + 1]).rule == "cooldown"
    assert d("a", "a", S, H, history=[]).allow


def test_mpol_14_per_day_boundary():
    pol = mp.load({"default": {"per_day": 2, "cooldown_min": 0}})
    old = NOW - mp.DAY_S  # exactly 24 h ago no longer counts
    assert d("a", "a", S, H, pol, history=[old, NOW - 5]).allow
    assert d("a", "a", S, H, pol, history=[NOW - 9, NOW - 5]).rule == "per-day"
    zero = mp.load({"default": {"per_day": 0}})
    assert d("a", "a", S, H, zero).rule == "per-day"


def test_mpol_15_a_decision_carries_a_reason():
    r = d("a", "b", S, H)
    assert "may not switch" in r.reason


@pytest.mark.parametrize(
    "doc",
    [
        "{nope",
        "[]",
        {"bogus": 1},
        {"default": []},
        {"default": {"bogus": 1}},
        {"default": {"may_switch": "all"}},
        {"default": {"may_switch": [1]}},
        {"default": {"may_switch": [""]}},
        {"default": {"max_tier": "gpt"}},
        {"default": {"per_day": -1}},
        {"default": {"per_day": True}},
        {"default": {"cooldown_min": "60"}},
        {"agents": []},
        {"fleets": {"f": {"max_tier": "x"}}},
    ],
)
def test_mpol_16_malformed_policy_refuses_to_load(doc):
    with pytest.raises(mp.PolicyError):
        mp.load(doc)


def test_mpol_17_load_accepts_text_and_defaults_are_the_conservative_ones():
    p = mp.load(json.dumps({}))
    assert p.default == mp.Rule((), "sonnet", 3, 60)
    assert p.agents == p.fleets == {}
    assert mp.load(DOC).agents["lead"].per_day == 3  # inherits the default's counters
    assert mp.load(DOC).agents["lead"].may_switch == ("cct-*-dev",)
