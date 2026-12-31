"""DRYRUN (lifecycle): `--dry-run` on restart, switch and restore runs the refusals, says what
WOULD happen, and launches, kills and writes nothing."""

from __future__ import annotations

import os

import pytest

from cct import cli, lifecycle, mapping
from cct.config import Config
from cct.errors import CctError

UUID = "11111111-1111-4111-8111-111111111111"
UUID2 = "22222222-2222-4222-8222-222222222222"


class Tmux:
    """A dry run must not use tmux beyond asking whether a session exists."""

    def __init__(self, live):
        self.live = live

    def has_session(self, name):
        return name in self.live

    def display(self, _name, _fmt):
        return "claude"  # its start command: no sandbox, no scope


class World:
    def __init__(self, cfg, live=()):
        self.cfg, self.live = cfg, set(live)
        self.tmux = Tmux(self.live)

    def has_live(self, name):
        return name in self.live

    def live_names(self):
        return sorted(self.live)

    def mapping(self, name):
        return mapping.load(self.cfg, name)


@pytest.fixture
def cfg(tmp_path):
    return Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )


@pytest.fixture
def boom(monkeypatch):
    """Anything that would act on a dry run fails the test."""
    for fn in ("create_session", "prepare_session", "_kill_and_wait", "_spawn_detached_relauncher"):
        monkeypatch.setattr(lifecycle, fn, lambda *a, _f=fn, **k: pytest.fail(f"{_f} on dry run"))
    monkeypatch.setattr(
        lifecycle.codexid, "backstop", lambda *a: pytest.fail("codex backstop wrote on dry run")
    )


def _map(cfg, name, **kw):
    os.makedirs(cfg.agent_root, exist_ok=True)  # a resume needs its recorded cwd to exist
    return mapping.upsert(cfg, name, cwd=cfg.agent_root, engine="claude", **kw)


def test_dn_01_restart_says_what_it_would_do(cfg, boom, capsys):
    _map(cfg, "w1", uuid=UUID)
    assert lifecycle.restart(cfg, World(cfg), "w1", dry_run=True) == 0
    assert "would resume 'w1' on its recorded session" in capsys.readouterr().out
    assert lifecycle.restart(cfg, World(cfg, live=["w1"]), "w1", dry_run=True) == 0
    assert "would kill the live session, then resume 'w1'" in capsys.readouterr().out


def test_dn_02_restart_refuses_what_the_real_one_refuses_without_a_write(cfg, boom):
    with pytest.raises(CctError, match="no mapping for 'ghost'"):
        lifecycle.restart(cfg, World(cfg), "ghost", dry_run=True)
    _map(cfg, "w1")
    with pytest.raises(CctError, match="no recorded uuid"):
        lifecycle.restart(cfg, World(cfg), "w1", dry_run=True)


def test_dn_03_a_codex_session_without_an_id_is_told_not_refused(cfg, boom, capsys):
    mapping.upsert(cfg, "cx", cwd=cfg.agent_root, engine="codex")
    assert lifecycle.restart(cfg, World(cfg), "cx", dry_run=True) == 0
    assert "(codex id captured first)" in capsys.readouterr().out


def test_dn_04_switch_names_the_path_and_keeps_the_refusals(cfg, boom, capsys):
    _map(cfg, "w1", uuid=UUID)
    assert lifecycle.switch(cfg, World(cfg), "w1", "a", dry_run=True) == 0
    assert "would move 'w1' to account 'a' (spawn-resume)" in capsys.readouterr().out
    assert lifecycle.switch(cfg, World(cfg, live=["w1"]), "w1", "a", dry_run=True) == 0
    assert "in-place respawn, lossless" in capsys.readouterr().out
    with pytest.raises(CctError, match="not set up"):
        lifecycle.switch(cfg, World(cfg), "w1", "nosuchacct", dry_run=True)
    with pytest.raises(CctError, match="no mapping"):
        lifecycle.switch(cfg, World(cfg), "ghost", "a", dry_run=True)


def test_dn_05_restore_lists_would_resume_and_launches_nothing(cfg, boom, capsys):
    _map(cfg, "f-a", uuid=UUID, fleet="f")
    _map(cfg, "f-b", uuid=UUID2, fleet="f")
    _map(cfg, "f-nouuid", fleet="f")
    assert lifecycle.restore(cfg, World(cfg, live=["f-b"]), "f", dry_run=True) == 0
    err = capsys.readouterr().err
    assert "f-a: would resume" in err
    assert "f-b: live — skipped" in err
    assert "f-nouuid: no uuid recorded" in err
    assert "1 would resume, 2 skipped" in err
    with pytest.raises(CctError, match="no mapped members"):
        lifecycle.restore(cfg, World(cfg), "none", dry_run=True)


def test_dn_06_the_real_restore_still_says_resumed(cfg, monkeypatch, capsys):
    _map(cfg, "f-a", uuid=UUID, fleet="f")
    monkeypatch.setattr(lifecycle, "create_session", lambda *a, **k: None)
    assert lifecycle.restore(cfg, World(cfg), "f") == 0
    assert "1 resumed, 0 skipped" in capsys.readouterr().err


def test_dn_07_the_cli_forwards_the_flag(cfg, monkeypatch):
    seen = {}
    monkeypatch.setattr(lifecycle, "restart", lambda c, w, n, **kw: seen.update(rs=kw) or 0)
    monkeypatch.setattr(lifecycle, "switch", lambda c, w, n, a, **kw: seen.update(sw=kw) or 0)
    monkeypatch.setattr(lifecycle, "restore", lambda c, w, f, **kw: seen.update(rt=kw) or 0)
    assert cli.cmd_restart(cfg, ["w1", "--dry-run"]) == 0
    assert seen["rs"] == {"pty": None, "dry_run": True, "fresh": False}
    assert cli.cmd_restart(cfg, ["w1"]) == 0
    assert seen["rs"]["dry_run"] is False
    assert cli.cmd_switch(cfg, ["w1", "a", "--dry-run"]) == 0
    assert seen["sw"] == {"dry_run": True, "drop_limits": False}
    assert cli.cmd_switch(cfg, ["w1", "a", "--dry-run", "--drop-limits"]) == 0
    assert seen["sw"] == {"dry_run": True, "drop_limits": True}
    assert cli.cmd_restore(cfg, ["f", "--dry-run"]) == 0
    assert seen["rt"]["dry_run"] is True
    with pytest.raises(CctError, match="not --fleet"):
        cli.cmd_switch(cfg, ["--fleet", "f", "a", "--dry-run"])


def test_dn_08_without_the_flag_restart_and_switch_take_their_real_paths(cfg, monkeypatch, capsys):
    _map(cfg, "w1", uuid=UUID)
    monkeypatch.setattr(lifecycle, "_restart_locked", lambda *a, **k: 7)
    assert lifecycle.restart(cfg, World(cfg), "w1") == 7
    launched = []
    monkeypatch.setattr(lifecycle, "create_session", lambda *a, **k: launched.append(1))
    assert lifecycle.switch(cfg, World(cfg), "w1", "a") == 0
    assert launched == [1]
    assert "(spawn-resume)" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("fn", "argv"),
    [(cli.cmd_restart, []), (cli.cmd_restart, ["a", "b"]), (cli.cmd_restore, ["--dry-run"])],
)
def test_dn_09_bad_arguments_are_still_a_usage_error(cfg, fn, argv):
    with pytest.raises(CctError, match="usage"):
        fn(cfg, argv)


def test_dn_10_switch_fleet_without_the_flag_is_unchanged(cfg, monkeypatch):
    seen = {}
    monkeypatch.setattr(lifecycle, "switch_fleet", lambda c, w, f, a, **kw: seen.update(kw) or 0)
    assert cli.cmd_switch(cfg, ["--fleet", "f", "a", "--force"]) == 0
    assert seen == {"force": True}
    with pytest.raises(CctError, match="usage"):
        cli.cmd_switch(cfg, ["--fleet", "f"])
