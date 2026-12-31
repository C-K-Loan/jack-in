"""DRYRUN: `--dry-run` on mutating verbs says what would happen and changes nothing."""

from __future__ import annotations

import pytest

from cct import cli, lifecycle
from cct.config import Config
from cct.errors import CctError


class Tmux:
    """Any tmux call on a dry run is a failure: attribute access raises."""


class World:
    def __init__(self, live=("w1",)):
        self.live, self.tmux = set(live), Tmux()

    def has_live(self, name):
        return name in self.live

    def mapping(self, name):
        return {"uuid": "u1"}


@pytest.fixture
def cfg(tmp_path):
    return Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )


def test_dry_01_kill_dry_run_kills_nothing_and_says_so(cfg, monkeypatch, capsys):
    w = World()
    touched = []
    monkeypatch.setattr(lifecycle.codexid, "backstop", lambda *a: touched.append("backstop"))
    monkeypatch.setattr(lifecycle, "self_session_id", lambda c, wd: ("me", "resolved"))
    assert lifecycle.kill(cfg, w, "w1", dry_run=True) == 0
    assert touched == []
    assert "would kill 'w1'" in capsys.readouterr().out


def test_dry_02_kill_dry_run_names_a_self_kill(cfg, monkeypatch, capsys):
    monkeypatch.setattr(lifecycle, "self_session_id", lambda c, wd: ("w1", "resolved"))
    assert lifecycle.kill(cfg, World(), "w1", dry_run=True) == 0
    assert "SELF" in capsys.readouterr().out


def test_dry_03_kill_dry_run_still_refuses_a_missing_session(cfg):
    with pytest.raises(CctError, match="kill: no live session 'w1'"):
        lifecycle.kill(cfg, World(live=()), "w1", dry_run=True)


def test_dry_04_cmd_kill_takes_the_flag_and_forwards_it(cfg, monkeypatch):
    seen = {}

    def relay(c, t, n, *a):
        seen["relay"] = a
        return None, "w1"

    monkeypatch.setattr(cli, "_relay", relay)
    monkeypatch.setattr(lifecycle, "kill", lambda c, w, n, **kw: (seen.update(kw=kw, name=n), 0)[1])
    assert cli.cmd_kill(cfg, ["w1", "--dry-run"]) == 0
    assert seen["kw"] == {"dry_run": True} and seen["name"] == "w1"
    assert "--dry-run" in seen["relay"]


def test_dry_05_a_relayed_kill_returns_the_remote_rc_and_never_kills_here(cfg, monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "_relay", lambda c, t, n, *a: (seen.setdefault("a", a), (7, "w1"))[1])
    monkeypatch.setattr(lifecycle, "kill", lambda *a, **k: seen.setdefault("killed", True))
    assert cli.cmd_kill(cfg, ["host:w1", "--dry-run"]) == 7
    assert "killed" not in seen and "--dry-run" in seen["a"]


def test_dry_06_a_plain_kill_is_unchanged(cfg, monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "_relay", lambda c, t, n, *a: (None, "w1"))
    monkeypatch.setattr(lifecycle, "kill", lambda c, w, n, **kw: seen.update(kw=kw) or 0)
    assert cli.cmd_kill(cfg, ["w1"]) == 0 and seen["kw"] == {}
    assert cli.cmd_kill(cfg, ["w1", "--"]) == 0
    with pytest.raises(CctError, match="usage: cct kill <name>"):
        cli.cmd_kill(cfg, ["--dry-run"])


def test_dry_07_a_real_kill_still_kills_when_the_flag_is_off(cfg, monkeypatch, capsys):
    """The other side of the flag: without --dry-run the same call reaches tmux (a grid viewer,
    so no status drop or log row is involved)."""
    killed = []

    class LiveTmux:
        def kill_session(self, name):
            killed.append(name)
            return True

    class RealWorld(World):
        def __init__(self):
            super().__init__(live=("w1-grid",))
            self.tmux = LiveTmux()

    monkeypatch.setattr(lifecycle.codexid, "backstop", lambda *a: None)
    monkeypatch.setattr(lifecycle, "self_session_id", lambda c, wd: ("me", "resolved"))
    assert lifecycle.kill(cfg, RealWorld(), "w1-grid") == 0
    assert killed == ["w1-grid"] and "killed host 'w1-grid'" in capsys.readouterr().err
