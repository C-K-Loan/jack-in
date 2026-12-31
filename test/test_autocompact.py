"""ACP: CCT_AUTOCOMPACT_TOKENS (default OFF): the monitor types `cct compact` into an IDLE claude
agent over the limit, once per idle stretch, never while busy. Unit level, fakes only."""

import io
import types

import pytest

from cct import compact, mapping, monitor, transcripts
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError


@pytest.fixture
def cfg(tmp_path):
    def make(**env):
        base = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"}
        return Config.from_env({**base, **env})

    return make


@pytest.fixture
def fx(monkeypatch, tmp_path):
    box = types.SimpleNamespace(tokens=500_000, calls=[], rc=5, exc=None)
    monkeypatch.setattr(mapping, "load_listing", lambda cfg, n: {"engine": "claude"})
    monkeypatch.setattr(transcripts, "locate", lambda cfg, m: "jf")
    monkeypatch.setattr(transcripts, "context_tokens", lambda jf: box.tokens)

    def fake(cfg, world, name, keep="", timeout=0, *, origin=""):
        box.calls.append((name, timeout, origin))
        if box.exc:
            raise box.exc
        return box.rc

    monkeypatch.setattr(compact, "compact_local", fake)
    return box


def go(cfg, state="idle", eng="claude", name="a1"):
    out = io.StringIO()
    monitor._autocompact(cfg, None, name, eng, state, out)
    return out.getvalue()


@pytest.mark.parametrize("val", ["", "0", "junk", "-5", "1.5"])
def test_acp_01_off_by_default_and_for_junk_values(cfg, fx, val):
    c = cfg(CCT_AUTOCOMPACT_TOKENS=val) if val else cfg()
    assert monitor.autocompact_limit(c) == 0
    assert go(c) == "" and fx.calls == []


def test_acp_02_an_idle_agent_over_the_limit_is_compacted_once_per_idle_stretch(cfg, fx):
    c = cfg(CCT_AUTOCOMPACT_TOKENS="300000")
    assert monitor.autocompact_limit(c) == 300000
    assert "500000 tokens >= 300000" in go(c)
    assert fx.calls == [("a1", 0, "cct-monitor")]  # typed without waiting, labelled the monitor
    go(c), go(c, "idle_bg")  # still the same idle stretch (it has not worked since): no repeat
    assert len(fx.calls) == 1
    go(c, "cooking")  # it worked: the stretch is over ...
    go(c)  # ... and the next idle one may compact again
    assert len(fx.calls) == 2


@pytest.mark.parametrize("state", ["cooking", "input_busy", "blocked", "dormant"])
def test_acp_03_never_while_busy_or_a_draft_is_open(cfg, fx, state):
    go(cfg(CCT_AUTOCOMPACT_TOKENS="1"), state)
    assert fx.calls == []


def test_acp_04_under_the_limit_unknown_size_and_other_engines_are_left_alone(cfg, fx):
    c = cfg(CCT_AUTOCOMPACT_TOKENS="300000")
    fx.tokens = 299_999
    go(c)
    fx.tokens = None  # unknown, e.g. just compacted: never fire on a missing figure
    go(c)
    fx.tokens = 900_000
    go(c, eng="codex")
    assert fx.calls == []


def test_acp_05_a_refusal_is_reported_and_retried_next_sweep(cfg, fx):
    c = cfg(CCT_AUTOCOMPACT_TOKENS="1")
    fx.exc = CctError("cct compact: 'a1' has a draft", EXIT_BLOCKED)
    assert "has a draft" in go(c)
    fx.exc = None
    fx.rc = 0
    go(c)
    assert len(fx.calls) == 2  # no marker after the refusal, so the next sweep tried again
    fx.calls.clear()
    go(c)
    assert fx.calls == []  # typed (rc 0): marked
    fx.rc = 9  # anything but typed/unconfirmed leaves it unmarked
    go(c, "cooking"), go(c)
    assert len(fx.calls) == 1
    go(c)
    assert len(fx.calls) == 2


def test_acp_06_the_key_is_documented_and_a_profile_key():
    from cct import knownkeys

    tier, doc = knownkeys.KNOWN_KEYS["CCT_AUTOCOMPACT_TOKENS"]
    assert tier == "profile" and "compact" in doc


def sweep(monkeypatch, cfgobj, state, *, auto=False):
    """One real `monitor_pass` over a single fake session, every other stage stubbed out."""
    quiet = lambda *a, **k: None  # noqa: E731
    for fn in ("check_title_drift", "_visit_parked", "_db_sweep", "_ttl_sweep", "_net_replay"):
        monkeypatch.setattr(monitor, fn, quiet)
    monkeypatch.setattr(monitor.panegone, "sweep", quiet)
    monkeypatch.setattr(monitor.codexid, "backstop", quiet)
    monkeypatch.setattr(monitor.registry, "registry_index", lambda cfg: {})
    monkeypatch.setattr(monitor.shadow, "begin", lambda cfg: None)
    monkeypatch.setattr(monitor.shadow, "observe", quiet)
    monkeypatch.setattr(monitor.shadow, "finish", quiet)
    monkeypatch.setattr(monitor.budget_mod, "sweep", quiet)
    monkeypatch.setattr(monitor, "classify", lambda cfg, world, name: state)
    monkeypatch.setattr(monitor, "engine_of", lambda cfg, name: "claude")
    world = types.SimpleNamespace(tmux=types.SimpleNamespace(list_session_names=lambda: ["a1"]))
    monitor.monitor_pass(cfgobj, world, auto=auto, reap="off", out=io.StringIO())


def test_acp_07_the_sweep_compacts_without_auto_when_the_limit_is_set(cfg, fx, monkeypatch):
    # `cct monitor --once` (the prod reaper sweep) has no --auto, which also arms the rate-limit
    # keystrokes: the limit alone is the opt-in
    sweep(monkeypatch, cfg(CCT_AUTOCOMPACT_TOKENS="200000"), "idle")
    assert fx.calls == [("a1", 0, "cct-monitor")]


@pytest.mark.parametrize("state", ["cooking", "input_busy"])
def test_acp_08_no_limit_busy_or_a_draft_is_still_left_alone(cfg, fx, monkeypatch, state):
    sweep(monkeypatch, cfg(), "idle")  # no limit: off
    sweep(monkeypatch, cfg(CCT_AUTOCOMPACT_TOKENS="200000"), state)  # busy / draft
    assert fx.calls == []
