"""A chosen CCT_ROOT accepts its own projects, and a first fleet creates no `~/Agent`."""

from __future__ import annotations

import io
import os
import stat

import pytest

from cct import cli, initcmd, orgs, registry, remote, resolve
from cct import fleet as fleet_mod
from cct.config import Config
from cct.errors import CctError
from cct.resolve import SpawnArgs


@pytest.fixture
def fresh(iso, tmp_path):
    """A new user's host: no CCT_ROOT, no `~/Agent`, the real top-level rule; -> a project."""
    iso.env.pop("CCT_ROOT")
    iso.env.pop("CCT_ALLOW_TOPDIR")
    proj = tmp_path / "shop"
    proj.mkdir()
    return str(proj)


def _roster(cfg, repo):
    return os.path.join(cfg.cct_dir, "registry", repo, cfg.registry_file)


def test_first_fleet_creates_no_agent_root_and_stays_in_the_project(iso, fresh):
    repo = iso.name("shop")
    iso.run("up", repo, "dev", cwd=fresh, check=0)
    solo = iso.name("solo")
    iso.run(solo, "--detach", cwd=fresh, check=0)
    cfg = iso.cfg
    assert not os.path.exists(cfg.agent_root)
    assert os.listdir(fresh) == []
    world = resolve.World(cfg)
    assert world.mapping(f"{repo}-dev")["cwd"] == fresh
    assert world.mapping(solo)["cwd"] == fresh
    assert registry.path(cfg, repo) == _roster(cfg, repo)
    assert stat.S_IMODE(os.stat(os.path.dirname(_roster(cfg, repo))).st_mode) == 0o700
    agents, repo_has = registry.fleet_agents(cfg, repo)
    assert repo_has and [a["name"] for a in agents] == [f"{repo}-dev"]


def test_up_cwd_wins_is_checked_and_is_forwarded(iso, fresh, tmp_path, monkeypatch):
    repo = iso.name("shop")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    iso.run("up", repo, "dev", "--cwd", fresh, cwd=str(elsewhere), check=0)
    assert resolve.World(iso.cfg).mapping(f"{repo}-dev")["cwd"] == fresh
    r = iso.run("up", repo, "ops", "--cwd", "relative", check=None)
    assert r.returncode != 0 and "absolute" in r.stderr
    sent = []
    monkeypatch.setattr(remote, "spawn_target", lambda cfg, host: host)
    monkeypatch.setattr(remote, "spawn_hop", lambda cfg, host, args: sent.append(args) or 0)
    assert cli.cmd_up(iso.cfg, ["p", "dev", "--host", "far", "--cwd", "/srv/p"]) == 0
    assert sent == [["up", "p", "dev", "--cwd", "/srv/p"]]
    sent.clear()  # without --cwd nothing is forwarded for it
    assert cli.cmd_up(iso.cfg, ["p", "dev", "--host", "far"]) == 0
    assert sent == [["up", "p", "dev"]]


def test_a_roster_stays_where_it_is_and_a_state_roster_stays_found(iso):
    cfg = iso.cfg
    assert not registry.rosters_in_state_dir(cfg)  # a set root without the key: as before
    beside = os.path.join(cfg.agent_root, "old")
    os.makedirs(beside)
    registry.upsert(cfg, "old", "old-dev", cwd=beside)
    here = Config.from_env({**iso.env, "CCT_START_IN": "here"})
    assert registry.path(here, "old") == os.path.join(beside, cfg.registry_file)
    registry.upsert(here, "new", "new-dev", cwd=beside)
    assert not os.path.exists(os.path.join(cfg.agent_root, "new"))
    os.makedirs(os.path.join(cfg.agent_root, "new"))  # the project appears later
    assert registry.path(cfg, "new") == _roster(cfg, "new")
    assert _roster(cfg, "new") in registry.all_paths(cfg)
    assert fleet_mod._wd(here, "new") == os.path.join(cfg.agent_root, "new")
    assert fleet_mod._wd(here, "absent") == os.getcwd()


def _init(iso, tmp_path, monkeypatch, root):
    prof = str(tmp_path / "home" / ".cct" / "config")
    cfg = Config.from_env({**iso.env, "CCT_PROFILE": prof})
    monkeypatch.setattr(initcmd, "checks", lambda c: [("tmux", True, "3.4", True)])
    assert initcmd.init(cfg, ["--human", "alice", "--root", root], io.StringIO()) == 0
    return prof


def test_init_root_writes_a_profile_that_accepts_the_projects_in_it(
    iso, fresh, tmp_path, monkeypatch
):
    root = tmp_path / "my code"
    proj = root / "shop"
    proj.mkdir(parents=True)
    prof = _init(iso, tmp_path, monkeypatch, str(root))
    cfg = Config.from_env({**iso.env, "CCT_PROFILE": prof})
    assert cfg.agent_root == str(root)
    assert resolve._fresh_cwd(cfg, None, SpawnArgs(cwd=str(proj)), "") == str(proj)
    monkeypatch.chdir(fresh)
    assert resolve._root_cwd(cfg) == fresh  # the current directory, though the root exists
    assert registry.rosters_in_state_dir(cfg)


def test_doctor_says_where_new_agents_start(iso):
    cfg = Config.from_env({**iso.env, "CCT_START_IN": "here"})
    detail = next(d for label, _ok, d, _req in initcmd.checks(cfg) if label == "agent root")
    assert "current directory (CCT_START_IN=here)" in detail


def test_the_agent_root_is_the_cwd_when_writable_and_refused_when_locked(iso, monkeypatch):
    cfg = iso.cfg
    os.makedirs(cfg.agent_root, exist_ok=True)
    assert resolve._root_cwd(cfg) == cfg.agent_root
    monkeypatch.setattr(resolve.os, "access", lambda *a: False)
    with pytest.raises(CctError, match="is write-locked"):
        resolve._root_cwd(cfg)


def test_start_here_in_an_unwritable_directory_refuses(iso, monkeypatch):
    cfg = Config.from_env({**iso.env, "CCT_START_IN": "here"})
    monkeypatch.setattr(resolve.os, "access", lambda *a: False)
    with pytest.raises(CctError, match="CCT_START_IN=here and the current directory"):
        resolve._root_cwd(cfg)


@pytest.mark.parametrize("bad", ['a"b', "a$b", "a`b", "a\\b", "a\nb"])
def test_init_refuses_a_root_the_profile_cannot_hold(iso, tmp_path, bad):
    with pytest.raises(CctError, match="must not contain"):
        initcmd.init(iso.cfg, ["--root", str(tmp_path / bad)], io.StringIO())


def test_init_refuses_a_root_that_cannot_hold_projects(iso, tmp_path, monkeypatch):
    cfg = iso.cfg
    inside = os.path.join(cfg.cct_dir, "sub")
    os.makedirs(inside)
    os.makedirs(cfg.home, exist_ok=True)
    cases = [("/", "cannot hold"), (cfg.home, "cannot hold"), (cfg.cct_dir, "cannot hold")]
    cases += [(inside, "cannot hold"), (str(tmp_path / "absent"), "create it first")]
    for root, why in cases:
        with pytest.raises(CctError, match=why):
            initcmd.init(cfg, ["--root", root], io.StringIO())
    monkeypatch.setattr(initcmd.os, "access", lambda *a: False)
    with pytest.raises(CctError, match="not writable"):
        initcmd.init(cfg, ["--root", str(tmp_path)], io.StringIO())


def test_the_refusal_names_the_real_root_and_offers_the_switch_without_orgs(iso, monkeypatch):
    iso.env.pop("CCT_ALLOW_TOPDIR")
    cfg = iso.cfg
    p = os.path.join(cfg.agent_root, "shop")
    os.makedirs(p)
    why = orgs.topdir_refusal(cfg, p)
    assert f"{cfg.agent_root}/<org>/<project>" in why and "CCT_ALLOW_TOPDIR=1" in why
    monkeypatch.setattr(orgs, "folders", lambda c: frozenset({"acme"}))
    assert "CCT_ALLOW_TOPDIR" not in orgs.topdir_refusal(cfg, p)
    iso.env["CCT_ROOT"] = os.path.join(cfg.home, "Agent")
    p = os.path.join(iso.env["CCT_ROOT"], "shop")
    assert "~/Agent/<org>/<project>" in orgs.topdir_refusal(iso.cfg, p)
