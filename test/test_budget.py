"""cct-45: token budget caps and the weekly-quota warning (% only, warn-only)."""

import dataclasses
import io
import json
import os

import pytest

from cct import budget as B
from cct import cli
from cct.errors import CctError

pytestmark = pytest.mark.integration

NOW = 1_800_000_000.0


def stats(week=59, resets="R1", **agents):
    return {
        "dataAsOf": "t",
        "quota": {"claude": {"resets": resets, "measured": {"week_pct": week}}},
        "agents": {
            n: (a if isinstance(a, dict) else {"pct_24h": a, "provider": "claude"})
            for n, a in agents.items()
        },
    }


def cfg_with(iso, **env):
    return dataclasses.replace(iso.cfg, env={**iso.cfg.env, **env})


class _Resp:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return io.BytesIO(self.body)

    def __exit__(self, *a):
        return False


def test_bud_01_fetch_reads_only_the_configured_url(iso, monkeypatch):
    seen = []

    def fake(url, timeout):
        seen.append(url)
        if url == "bad":
            return _Resp(b"{nope")
        if url == "list":
            return _Resp(b"[1]")
        if url == "down":
            raise OSError("down")
        return _Resp(b'{"a": 1}')

    monkeypatch.setattr(B.urllib.request, "urlopen", fake)
    assert B.fetch_stats(cfg_with(iso, CCT_BURN_URL="http://x")) == {"a": 1}
    for u in ("bad", "list", "down"):
        assert B.fetch_stats(cfg_with(iso, CCT_BURN_URL=u)) is None
    seen.clear()
    assert B.fetch_stats(iso.cfg) is None and seen == []  # nothing configured: no request at all


def test_bud_02_limits_file_then_env(iso):
    assert B.limits(iso.cfg) == (15.0, 70.0, {})
    path = os.path.join(iso.cfg.cct_dir, "budget.json")
    os.makedirs(iso.cfg.cct_dir, exist_ok=True)
    with open(path, "w") as fh:
        json.dump({"day_pct": 20, "week_warn_pct": 60, "agents": {"big": 40}}, fh)
    assert B.limits(iso.cfg) == (20.0, 60.0, {"big": 40.0})
    assert B.limits(cfg_with(iso, CCT_BUDGET_DAY_PCT="5", CCT_BUDGET_WEEK_WARN="50"))[:2] == (5, 50)
    with open(path, "w") as fh:
        json.dump(["not", "a", "dict"], fh)
    assert B.limits(iso.cfg) == (15.0, 70.0, {})
    with open(path, "w") as fh:
        json.dump({"agents": ["x"]}, fh)
    assert B.limits(iso.cfg)[2] == {}


def test_bud_03_evaluate_caps_worst_first_and_null_is_unknown(iso):
    s = stats(
        week=None,
        low=3,
        mid=16,
        top=21.3,
        nopct={"pct_24h": None, "provider": "gemini"},
        cx={"pct_24h": 30, "provider": "codex"},
    )
    rep = B.evaluate(iso.cfg, s)
    assert [r["name"] for r in rep["over"]] == ["cx", "top", "mid"]
    assert rep["over"][0]["of"] == "monthly" and rep["over"][1]["of"] == "weekly"
    assert rep["week"]["pct"] is None and rep["week"]["warn"] is False  # unknown, not 0
    assert B.evaluate(iso.cfg, {}) == {
        "week": {"pct": None, "warn_at": 70.0, "warn": False, "resets": None},
        "day_cap": 15.0,
        "over": [],
        "as_of": None,
    }


def test_bud_04_weekly_warning_at_70(iso):
    assert B.evaluate(iso.cfg, stats(week=69.9))["week"]["warn"] is False
    assert B.evaluate(iso.cfg, stats(week=70))["week"]["warn"] is True


def test_bud_05_per_agent_cap_overrides_the_default(iso):
    os.makedirs(iso.cfg.cct_dir, exist_ok=True)
    with open(os.path.join(iso.cfg.cct_dir, "budget.json"), "w") as fh:
        json.dump({"agents": {"big": 40}}, fh)
    rep = B.evaluate(iso.cfg, stats(big=25, small=25))
    assert [r["name"] for r in rep["over"]] == ["small"]


def _sweep(cfg, now, monkeypatch, doc):
    monkeypatch.setattr(B, "fetch_stats", lambda c: doc)
    out = io.StringIO()
    B.sweep(cfg, out, now)
    return out.getvalue()


def test_bud_06_sweep_says_each_thing_once(iso, monkeypatch):
    cfg = cfg_with(iso, CCT_BURN_URL="http://x")
    doc = stats(week=75, hog=21)
    out = _sweep(cfg, NOW, monkeypatch, doc)
    assert "weekly quota at 75%" in out and "'hog' used 21% of one weekly limit" in out
    assert "$" not in out
    assert _sweep(cfg, NOW + 10, monkeypatch, doc) == ""  # throttled
    assert _sweep(cfg, NOW + B.CHECK_EVERY + 1, monkeypatch, doc) == ""  # already told
    nxt = stats(week=75, resets="R2", hog=21, hog2=30)
    out = _sweep(cfg, NOW + 3 * B.CHECK_EVERY, monkeypatch, nxt)
    assert "weekly quota" in out and "'hog2'" in out and "'hog'" not in out
    out = _sweep(cfg, NOW + 2 * 86400, monkeypatch, nxt)  # next calendar day: told again
    assert "'hog'" in out and "'hog2'" in out


def test_bud_07_sweep_is_quiet_when_off_unreachable_or_untested(iso, monkeypatch):
    doc = stats(week=99, hog=50)
    cfg = cfg_with(iso, CCT_BURN_URL="http://x")
    assert _sweep(cfg_with(iso, CCT_BURN_URL="u", CCT_BUDGET="off"), NOW, monkeypatch, doc) == ""
    assert _sweep(iso.cfg, NOW, monkeypatch, doc) == ""  # test mode without a url: no network
    assert _sweep(cfg, NOW, monkeypatch, None) == ""  # exporter down
    assert "weekly" in _sweep(cfg, NOW + B.CHECK_EVERY + 1, monkeypatch, doc)


def test_bud_08_sweep_survives_a_corrupt_state_file(iso, monkeypatch):
    cfg = cfg_with(iso, CCT_BURN_URL="http://x")
    os.makedirs(cfg.mon_dir, exist_ok=True)
    with open(os.path.join(cfg.mon_dir, "budget-state.json"), "w") as fh:
        json.dump([1], fh)
    assert "weekly" in _sweep(cfg, NOW, monkeypatch, stats(week=90))


def test_bud_09_cct_budget_command(iso, monkeypatch, capsys):
    cfg = cfg_with(iso, CCT_BURN_URL="http://x")  # an exporter must be configured
    monkeypatch.setattr(B, "fetch_stats", lambda c: stats(week=75, hog=21))
    assert cli.cmd_budget(cfg, []) == 0
    out = capsys.readouterr().out
    assert "weekly quota: 75% (warn at 70%)  WARNING" in out and "hog" in out
    assert cli.cmd_budget(cfg, ["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["over"][0]["name"] == "hog"
    monkeypatch.setattr(B, "fetch_stats", lambda c: stats(week=None))
    assert cli.cmd_budget(cfg, []) == 0
    out = capsys.readouterr().out
    assert "unknown (live feed offline)" in out and "over 15%/day: none" in out


def test_bud_10_cct_budget_refusals(iso, monkeypatch):
    with pytest.raises(CctError, match="unknown arg 'x'"):
        cli.cmd_budget(iso.cfg, ["x"])
    with pytest.raises(CctError, match="set CCT_BURN_URL"):  # nothing configured
        cli.cmd_budget(iso.cfg, [])
    monkeypatch.setattr(B, "fetch_stats", lambda c: None)
    with pytest.raises(CctError, match="unreachable"):
        cli.cmd_budget(cfg_with(iso, CCT_BURN_URL="http://x"), [])


def test_burn_url_takes_a_comma_list_and_falls_through_to_the_next(iso, monkeypatch):
    seen = []

    def fake(url, timeout=0):
        seen.append(url)
        if url == "down":
            raise OSError("down")
        return _Resp(b'{"a": 1}')

    monkeypatch.setattr(B.urllib.request, "urlopen", fake)
    assert B.fetch_stats(cfg_with(iso, CCT_BURN_URL=" down , http://y ,")) == {"a": 1}
    assert seen == ["down", "http://y"]


def test_burn_digest_and_dash_repo_keys_are_profile_keys(iso, tmp_path):
    """A `~/.cct/config` line for these must not be dropped as an unknown key."""
    from cct.config import Config

    prof = tmp_path / "profile"
    prof.write_text("CCT_BURN_URL=http://a,http://b\nCCT_DIGEST_REPOS=o/r\nCCT_DASH_REPO=o/r\n")
    cfg = Config.from_env({**iso.env, "CCT_PROFILE": str(prof)})
    assert cfg.env["CCT_BURN_URL"] == "http://a,http://b"
    assert cfg.env["CCT_DIGEST_REPOS"] == "o/r" and cfg.env["CCT_DASH_REPO"] == "o/r"


def test_a_blank_install_makes_no_request_in_the_monitor_sweep(iso, monkeypatch):
    """No CCT_BURN_URL = no outbound call at all (it used to poll USER's exporter)."""
    import io

    calls = []
    monkeypatch.setattr(B.urllib.request, "urlopen", lambda *a, **k: calls.append(a))
    B.sweep(dataclasses.replace(iso.cfg, test_mode=False), io.StringIO(), now=10_000_000.0)
    assert calls == []  # a request would have landed here


def test_a_cap_of_zero_is_a_cap_not_unset(tmp_path):
    from cct.config import Config

    env = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path), "CCT_TEST_MODE": "1"}
    path = tmp_path / "budget.json"
    path.write_text('{"day_pct": 0, "week_warn_pct": 0}')
    assert B.limits(Config.from_env(env))[:2] == (0.0, 0.0)
    path.write_text('{"day_pct": null}')
    assert B.limits(Config.from_env({**env, "CCT_BUDGET_WEEK_WARN": ""}))[:2] == (15.0, 70.0)
    assert B.limits(Config.from_env({**env, "CCT_BUDGET_DAY_PCT": "3"}))[0] == 3.0
