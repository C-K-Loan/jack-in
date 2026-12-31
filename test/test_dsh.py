"""Default spawn host: `cct <new-name>` spawns on CCT_SPAWN_HOST; existing agents stay put."""

from __future__ import annotations

import os

import pytest

from cct import cli, fleet, remote, where
from cct.config import Config
from cct.errors import CctError
from cct.resolve import Resolution


@pytest.fixture
def spawn(iso, monkeypatch):
    """cmd_spawn with every side effect recorded: remote hops, attaches, local creates."""
    seen = {"remote": [], "attach": [], "local": []}
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(
        cli, "resolve", lambda cfg, world, sa: Resolution(name="newbie", mode="fresh", notes=[])
    )
    monkeypatch.setattr(cli, "_spawn_on_peer", lambda *a: None)
    monkeypatch.setattr(cli, "_route_mapped_peer", lambda *a: None)
    monkeypatch.setattr(
        remote, "spawn_hop", lambda cfg, host, args, **k: seen["remote"].append((host, args)) or 0
    )
    monkeypatch.setattr(
        remote, "attach", lambda cfg, host, name, **k: seen["attach"].append((host, name, k)) or 0
    )
    monkeypatch.setattr(
        cli.lifecycle, "create_session", lambda cfg, w, res, sa: seen["local"].append(res.name)
    )
    monkeypatch.setattr(cli.World, "mapping", lambda self, name: None)
    cfg = Config.from_env(dict(iso.env, CCT_SPAWN_HOST="host-b"))
    return cfg, seen


def test_dsh_01_the_config_key_defaults_to_unset(iso):
    assert iso.cfg.spawn_host == ""
    assert Config.from_env(dict(iso.env, CCT_SPAWN_HOST=" host-b ")).spawn_host == "host-b"


def test_dsh_02_flags_parse(iso):
    assert cli.parse_spawn_args(["a", "--host", "mac"]).host == "mac"
    assert cli.parse_spawn_args(["a", "--local"]).host == cli.HOST_HERE
    with pytest.raises(Exception, match="needs a value"):
        cli.parse_spawn_args(["a", "--host"])


def test_dsh_03_a_new_agent_goes_to_the_default_host(spawn):
    cfg, seen = spawn
    assert cli.cmd_spawn(cfg, ["newbie", "-m", "haiku"]) == 0
    assert seen["remote"] == [("host-b", ["newbie", "-m", "haiku", "--detach"])]
    assert seen["attach"] == [("host-b", "newbie", {})] and seen["local"] == []


def test_dsh_04_headless_or_detached_spawns_remotely_without_attaching(spawn, monkeypatch):
    cfg, seen = spawn
    assert cli.cmd_spawn(cfg, ["newbie", "--detach", "--pty"]) == 0
    assert seen["remote"] == [("host-b", ["newbie", "--detach", "--pty"])]  # not doubled
    assert seen["attach"] == []
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    seen["remote"].clear()
    cli.cmd_spawn(cfg, ["newbie", "-d"])
    assert seen["remote"] == [("host-b", ["newbie", "-d"])] and seen["attach"] == []


def test_dsh_05_local_flags_and_unset_default_keep_today_behaviour(spawn, iso):
    cfg, seen = spawn
    for flag in (["--local"], ["--host", "here"]):
        cli.cmd_spawn(cfg, ["newbie", "--detach", *flag])
    assert seen["local"] == ["newbie", "newbie"] and seen["remote"] == []
    cli.cmd_spawn(iso.cfg, ["newbie", "--detach"])  # no default configured
    assert seen["local"][-1] == "newbie" and seen["remote"] == []


def test_dsh_06_an_existing_agent_stays_where_it_is(spawn, monkeypatch):
    cfg, seen = spawn
    monkeypatch.setattr(cli.World, "mapping", lambda self, name: {"uuid": "u"})
    cli.cmd_spawn(cfg, ["newbie", "--detach"])
    assert seen["local"] == ["newbie"] and seen["remote"] == []
    monkeypatch.setattr(cli.World, "mapping", lambda self, name: None)
    monkeypatch.setattr(
        cli, "resolve", lambda cfg, world, sa: Resolution(name="newbie", mode="resume", notes=[])
    )
    cli.cmd_spawn(cfg, ["newbie", "--detach"])  # a dormant resume is not a NEW agent
    assert seen["local"] == ["newbie", "newbie"] and seen["remote"] == []


def test_dsh_07_a_routed_hop_never_bounces_again(spawn, monkeypatch):
    cfg, seen = spawn
    monkeypatch.setattr(where, "already_routed", lambda cfg: True)
    cli.cmd_spawn(cfg, ["newbie", "--detach"])
    assert seen["local"] == ["newbie"] and seen["remote"] == []


def test_dsh_08_an_explicit_host_wins_and_skips_local_resolution(spawn, monkeypatch):
    cfg, seen = spawn
    monkeypatch.setattr(cli, "resolve", lambda *a: pytest.fail("resolved locally"))
    cli.cmd_spawn(cfg, ["newbie", "--host", "mac", "--pty"])
    assert seen["remote"] == [("mac", ["newbie", "--pty", "--detach"])]
    assert seen["attach"] == [("mac", "newbie", {"pty": True})]


def test_dsh_09_a_failed_remote_spawn_returns_its_code_and_does_not_attach(spawn, monkeypatch):
    cfg, seen = spawn
    monkeypatch.setattr(remote, "spawn_hop", lambda cfg, host, args, **k: 3)
    assert cli.cmd_spawn(cfg, ["newbie"]) == 3
    assert seen["attach"] == []


def test_dsh_10_local_in_the_argv_is_not_forwarded_to_the_far_host(spawn):
    """`--local --host mac`: the last host flag wins (mac); neither host flag is forwarded."""
    cfg, seen = spawn
    assert cli.cmd_spawn(cfg, ["newbie", "--local", "--host", "mac", "-m", "haiku"]) == 0
    assert seen["remote"] == [("mac", ["newbie", "-m", "haiku", "--detach"])]


@pytest.fixture
def two_hosts(iso, monkeypatch):
    """A FAKE remote: the hop re-runs cmd_spawn under the far host's config, never ssh.

    "alpha" is where the command is typed; "beta" has CCT_SPAWN_HOST=alpha (where its own
    agents go). `born` records which side created each session, with the cwd it got.
    """
    born: list[tuple[str, str, str]] = []
    side = ["alpha"]
    near = Config.from_env(dict(iso.env))
    far_env = dict(iso.env, CCT_SPAWN_HOST="alpha")

    def hop(cfg, host, args, *, env=None):
        side.append(host)
        try:
            return cli.cmd_spawn(Config.from_env({**far_env, **(env or {})}), args)
        finally:
            side.pop()

    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(remote, "spawn_hop", hop)
    monkeypatch.setattr(remote, "self_labels", lambda cfg: {side[-1]})
    monkeypatch.setattr(
        cli.lifecycle,
        "create_session",
        lambda cfg, w, res, sa: born.append((side[-1], res.name, res.cwd)),
    )
    return near, born


def _registry(cfg, *aliases):
    os.makedirs(cfg.cct_dir, exist_ok=True)
    with open(remote.hosts_file(cfg), "w") as fh:
        fh.write("\n".join(aliases) + "\n")


def test_dsh_11_an_explicit_host_is_not_bounced_back_by_the_far_default(two_hosts, iso, capsys):
    near, born = two_hosts
    name = iso.name("hopper")
    assert cli.cmd_spawn(near, [name, "--new", "--host", "beta"]) == 0
    assert [(host, n) for host, n, _cwd in born] == [("beta", name)]
    assert "spawning on host beta" in capsys.readouterr().err


@pytest.mark.parametrize("words", [["solo"], ["proj", "dev"]])
def test_dsh_12_a_default_host_spawn_checks_cwd_on_the_target(iso, monkeypatch, tmp_path, words):
    seen = []
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(
        remote, "spawn_hop", lambda cfg, host, args, **k: seen.append((host, args)) or 0
    )
    gone = str(tmp_path / "only-on-the-target")
    argv = [*words, "--cwd", gone]
    cfg = Config.from_env(dict(iso.env, CCT_SPAWN_HOST="beta"))
    assert cli.cmd_spawn(cfg, argv) == 0
    assert seen == [("beta", argv)]  # headless: the far side has no tty either
    with pytest.raises(CctError, match="does not exist"):  # staying here: still checked here
        cli.cmd_spawn(cfg, [*argv, "--local"])


@pytest.mark.parametrize("alias", ["nosuch", ""])
def test_dsh_13_an_unknown_or_empty_host_is_refused_and_spawns_nothing(two_hosts, alias):
    near, born = two_hosts
    _registry(near, "beta", "gamma")
    with pytest.raises(CctError, match="Known hosts: beta, gamma" if alias else "is empty"):
        cli.cmd_spawn(near, ["x", "--host", alias])
    with pytest.raises(CctError, match="Known hosts: beta, gamma" if alias else "is empty"):
        cli.cmd_up(near, ["p", "dev", "--host", alias])
    assert born == []


def test_dsh_14_a_name_of_this_machine_spawns_here_and_says_so(two_hosts, iso, capsys):
    near, born = two_hosts
    _registry(near, "beta")
    name = iso.name("selfie")
    assert cli.cmd_spawn(near, [name, "--host", "alpha"]) == 0
    assert [host for host, _n, _cwd in born] == ["alpha"]
    assert "--host alpha is this host; spawning here" in capsys.readouterr().err


def test_dsh_15_known_hosts_are_the_registry_its_fallbacks_and_the_default(iso):
    cfg = Config.from_env(
        dict(iso.env, CCT_SPAWN_HOST="delta", CCT_HOST_FALLBACK="beta:beta-win=windows")
    )
    _registry(cfg, "beta")
    assert remote.known_hosts(cfg) == ["beta", "beta-win", "delta"]
    assert remote.spawn_target(cfg, "beta-win") == "beta-win"
    assert remote.spawn_target(cfg, "here") == ""


def test_dsh_16_up_on_a_registered_host_goes_there(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(remote, "spawn_hop", lambda cfg, host, args: seen.append((host, args)) or 0)
    local = []
    monkeypatch.setattr(
        fleet, "up", lambda cfg, world, project, roles, **k: local.append(roles) or 0
    )
    _registry(iso.cfg, "beta")
    assert cli.cmd_up(iso.cfg, ["p", "dev", "--host", "beta"]) == 0
    assert seen == [("beta", ["up", "p", "dev"])] and local == []
    assert cli.cmd_up(iso.cfg, ["p", "dev", "--host", "here"]) == 0
    assert len(seen) == 1 and local == [["dev"]]
    assert cli.cmd_up(iso.cfg, ["p", "qa"]) == 0  # no --host at all
    assert len(seen) == 1 and local == [["dev"], ["qa"]]


def test_dsh_17_up_on_a_host_keeps_every_flag(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(remote, "spawn_hop", lambda cfg, host, args: seen.append((host, args)) or 0)
    _registry(iso.cfg, "beta")
    argv = ["p", "--engine", "codex", "-m", "gpt-x", "-a", "B", "--fleet", "f", "--brief"]
    assert cli.cmd_up(iso.cfg, argv + ["do $(x) `y`", "--host", "beta", "dev", "qa"]) == 0
    assert seen == [
        (
            "beta",
            ["up", "p", "--engine", "codex", "--model", "gpt-x", "--account", "B"]
            + ["--fleet", "f", "--brief", "do $(x) `y`", "dev", "qa"],
        )
    ]
    assert cli.cmd_up(iso.cfg, ["p", "dev", "--host", "beta", "--no-pty"]) == 0
    assert seen[1] == ("beta", ["up", "p", "dev", "--no-pty"])  # unset flags are not invented
