"""Policy for an AGENT switching a session's model (ROADMAP 7, PR 2): pure, not wired.

`decide()` answers allow/deny + the rule that decided, from plain values only (no clock, no tmux,
no disk), so the whole table is unit-testable. `load()` turns the human-edited JSON policy into a
frozen `Policy` and refuses anything unknown (a typo must never widen access). Fail closed: no
policy, a bad policy or an unknown model all deny. The human path never asks this module.

Policy JSON (lookup per actor: agent > fleet > default; a rule omits fields to inherit):
    {"default": {"may_switch": "self", "max_tier": "sonnet", "per_day": 3, "cooldown_min": 60},
     "agents": {"lanes-master": {"may_switch": ["demo-*-dev"], "max_tier": "opus"}},
     "fleets": {"demo": {"max_tier": "opus"}}}
The ACTOR's rule governs the whole decision (what it may touch, how high it may go, how often);
the counters (cooldown, per_day) are counted per TARGET from the `history` the caller passes.
"""

from __future__ import annotations

import dataclasses
import fnmatch
import json
from typing import Any

__all__ = ["HUMAN", "Decision", "Policy", "PolicyError", "Rule", "decide", "load", "load_safe"]

HUMAN = "human"  # the actor name for a measured human; always allowed (known models only)
TIERS = ("haiku", "sonnet", "opus", "fable")  # cheapest first
MODEL_TIER = {
    "claude-haiku-5-5": "haiku",
    "claude-sonnet-5-5": "sonnet",
    "claude-opus-5-5": "opus",
    "claude-fable-5-2": "fable",
}
WHY_MAX = 200
DAY_S = 86400
_FIELDS = ("may_switch", "max_tier", "per_day", "cooldown_min")
_BUILTIN = {"may_switch": "self", "max_tier": "sonnet", "per_day": 3, "cooldown_min": 60}


class PolicyError(ValueError):
    """The policy document is malformed: callers treat it as 'no agent switching'."""


@dataclasses.dataclass(frozen=True)
class Rule:
    """What one actor may do: the OTHER agents it may switch, its tier ceiling and its limits."""

    may_switch: tuple[str, ...] = ()  # globs of OTHER agents; an agent may always switch itself
    max_tier: str = "sonnet"
    per_day: int = 3
    cooldown_min: int = 60


@dataclasses.dataclass(frozen=True)
class Policy:
    """The loaded policy: a default rule plus per-agent and per-fleet overrides."""

    default: Rule
    agents: dict[str, Rule]
    fleets: dict[str, Rule]

    def rule_for(self, agent: str, fleet: str = "") -> Rule:
        """The rule for `agent` (of `fleet`): agent entry, else fleet entry, else the default."""
        return self.agents.get(agent) or self.fleets.get(fleet) or self.default


@dataclasses.dataclass(frozen=True)
class Decision:
    """The verdict: allowed or not, which check decided, and one sentence for the human."""

    allow: bool
    rule: str  # short stable id of the check that decided (goes into the audit row)
    reason: str  # one human sentence


def _field(name: str, v: object) -> object:
    if name == "may_switch":
        if v == "self":
            return ()
        if isinstance(v, list) and all(isinstance(g, str) and g for g in v):
            return tuple(v)
        raise PolicyError('may_switch must be "self" or a list of name globs')
    if name == "max_tier":
        if v not in TIERS:
            raise PolicyError(f"max_tier must be one of {', '.join(TIERS)}")
        return v
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise PolicyError(f"{name} must be a non-negative integer")
    return v


def _rule(doc: object, base: dict[str, object]) -> Rule:
    if not isinstance(doc, dict):
        raise PolicyError("a rule must be an object")
    bad = sorted(set(doc) - set(_FIELDS))
    if bad:
        raise PolicyError(f"unknown rule key: {bad[0]}")
    merged = {**base, **{k: _field(k, v) for k, v in doc.items()}}
    return Rule(**merged)  # type: ignore[arg-type]


def load(raw: str | dict[str, Any] | None) -> Policy:
    """Parse the policy JSON (text or a decoded dict); raise PolicyError on anything off."""
    try:
        doc = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError as e:
        raise PolicyError(f"not JSON: {e}") from None
    if not isinstance(doc, dict):
        raise PolicyError("the policy must be a JSON object")
    bad = sorted(set(doc) - {"default", "agents", "fleets"})
    if bad:
        raise PolicyError(f"unknown policy key: {bad[0]}")
    base = {k: _field(k, v) for k, v in _BUILTIN.items()}
    default = _rule(doc.get("default", {}), base)
    base = dataclasses.asdict(default)
    tables: dict[str, dict[str, Rule]] = {}
    for table in ("agents", "fleets"):
        section = doc.get(table, {})
        if not isinstance(section, dict):
            raise PolicyError(f"{table} must be an object")
        tables[table] = {name: _rule(r, base) for name, r in section.items()}
    return Policy(default, tables["agents"], tables["fleets"])


def load_safe(raw: str | dict[str, Any] | None) -> Policy | None:
    """`load`, but a malformed or missing policy is None (which `decide` denies)."""
    try:
        return load(raw)
    except PolicyError:
        return None


def _deny(rule: str, reason: str) -> Decision:
    return Decision(False, rule, reason)


@dataclasses.dataclass(frozen=True)
class _Ask:
    actor: str
    agent: str
    from_model: str
    to_model: str
    rule: Rule
    why: str
    history: tuple[float, ...]
    now: float
    busy: bool

    @property
    def to_tier(self) -> str:
        return MODEL_TIER[self.to_model]


def _noop(a: _Ask) -> Decision | None:
    if a.to_model == a.from_model:
        return _deny("noop", f"{a.agent} already runs {a.to_model}")
    return None


def _scope(a: _Ask) -> Decision | None:
    if a.actor != a.agent and not any(fnmatch.fnmatchcase(a.agent, g) for g in a.rule.may_switch):
        return _deny("scope", f"{a.actor} may not switch {a.agent}")
    return None


def _fable(a: _Ask) -> Decision | None:
    if a.to_tier == "fable":
        return _deny("fable", "switching to Fable needs a human")
    return None


def _why(a: _Ask) -> Decision | None:
    if not a.why or len(a.why) > WHY_MAX:
        return _deny("why", f"--why is required, at most {WHY_MAX} characters")
    return None


def _tier(a: _Ask) -> Decision | None:
    """Down is always fine; up (or from an unreadable model) only to the ceiling."""
    to_i, max_i = TIERS.index(a.to_tier), TIERS.index(a.rule.max_tier)
    from_tier = MODEL_TIER.get(a.from_model)
    up = from_tier is None or to_i > TIERS.index(from_tier)
    if up and to_i > max_i:
        return _deny("tier", f"{a.actor} may switch up to {a.rule.max_tier}, not {a.to_tier}")
    return None


def _busy(a: _Ask) -> Decision | None:
    if a.actor != a.agent and a.busy:
        return _deny("busy", f"{a.agent} is mid-turn, retry when it is idle")
    return None


def _cooldown(a: _Ask) -> Decision | None:
    if a.history and a.now - max(a.history) < a.rule.cooldown_min * 60:
        return _deny("cooldown", f"{a.agent} switched less than {a.rule.cooldown_min} min ago")
    return None


def _per_day(a: _Ask) -> Decision | None:
    if sum(1 for t in a.history if a.now - t < DAY_S) >= a.rule.per_day:
        return _deny("per-day", f"{a.agent} already switched {a.rule.per_day} times in 24 h")
    return None


_CHECKS = (
    _scope,  # first: "already runs X" would tell an outsider which model the agent is on
    _noop,
    _fable,
    _why,
    _tier,
    _busy,
    _cooldown,
    _per_day,
)  # the order is the contract


def decide(
    actor: str,
    agent: str,
    from_model: str,
    to_model: str,
    policy: Policy | None,
    *,
    fleet: str = "",
    why: str = "",
    history: tuple[float, ...] | list[float] = (),
    now: float = 0.0,
    busy: bool = False,
) -> Decision:
    """May `actor` switch `agent` from `from_model` to `to_model`?

    `actor` is the MEASURED caller (HUMAN or an agent name), `fleet` the actor's fleet, `history`
    the epoch seconds of earlier switches of `agent`, `busy` whether `agent` is mid-turn. The
    first failing check decides; the order of `_CHECKS` is part of the contract.
    """
    if to_model not in MODEL_TIER:
        return _deny("unknown-model", f"{to_model or 'no model'} is not a switchable model")
    if actor == HUMAN:
        return Decision(True, "human", "a human may switch any model")
    if policy is None:
        return _deny("no-policy", "agent model switching is off (no valid policy)")
    ask = _Ask(
        actor,
        agent,
        from_model,
        to_model,
        policy.rule_for(actor, fleet),
        why.strip(),
        tuple(history),
        now,
        busy,
    )
    for check in _CHECKS:
        verdict = check(ask)
        if verdict:
            return verdict
    return Decision(True, "allowed", f"{actor} may switch {agent} to {ask.to_tier}")
