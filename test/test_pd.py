"""PD: PTY defaults, explicit conversion and legacy resume compatibility."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import wait_for

from cct import cli, lifecycle, mapping, mcp, ptyhost
from cct.config import Config
from cct.errors import CctError


def _default(iso, value=None):
    iso.env.pop("CCT_PTY_DEFAULT", None)
    if value is not None:
        iso.env["CCT_PTY_DEFAULT"] = value


def _pen(iso, name):
    m = iso.read_mapping(name)
    ident = mapping.session_ident(m, name)
    return wait_for(
        lambda: (r := ptyhost.read_record(iso.cfg, ident)) and r.get("state") == "attached" and r,
        desc="supervised engine attached",
    )


@pytest.mark.parametrize(
    ("knob", "flag", "expected"),
    [(None, [], True), ("off", [], False), ("off", ["--pty"], True), ("on", ["--no-pty"], False)],
)
def test_pd_01_fresh_default_and_explicit_precedence(iso, knob, flag, expected):
    _default(iso, knob)
    name = iso.name("default")
    iso.run(name, "--detach", "--new", *flag, check=0)
    iso.wait_ready(name)
    m = iso.read_mapping(name)
    assert bool(m.get("pty")) == expected
    cmd = iso.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_start_command}").stdout
    assert ("pty-host" in cmd) == expected
    if expected:
        assert _pen(iso, name)["engine_pid"] > 0
        assert " pty" in iso.run("peek", name, check=0).stdout
        assert json.loads(iso.run("peek", name, "--json", check=0).stdout)["pty"] is True
    else:
        assert not Path(iso.cfg.pty_dir).exists()
        assert "pty" not in json.loads(iso.run("peek", name, "--json", check=0).stdout)


def test_pd_02_legacy_resume_inherits_default_and_explicit_opt_out_is_durable(iso):
    _default(iso)
    name = iso.name("legacy")
    uuid, _ = iso.seed_transcript(iso.agent_root)
    iso.write_mapping(name, uuid=uuid)
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    assert iso.read_mapping(name)["pty"] is True
    _pen(iso, name)
    iso.run("kill", name, check=0)
    iso.run(name, "--pty", "--detach", check=0)
    _pen(iso, name)
    assert iso.read_mapping(name)["uuid"] == uuid
    iso.run("kill", name, check=0)
    ident = mapping.session_ident(iso.read_mapping(name), name)
    wait_for(lambda: ptyhost.engine_pid(iso.cfg, ident) is None, desc="old supervised engine gone")
    iso.run(name, "--no-pty", "--detach", check=0)
    iso.wait_ready(name)
    assert iso.read_mapping(name)["pty"] is False
    assert iso.read_mapping(name)["uuid"] == uuid
    iso.run("kill", name, check=0)
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    assert iso.read_mapping(name)["pty"] is False


def test_pd_03_restart_converts_both_directions_and_preserves_conversation(iso):
    _default(iso)
    name, fleet = iso.name("convert"), iso.name("fleet")
    iso.run(name, "--detach", "--no-pty", "--fleet", fleet, check=0)
    iso.wait_ready(name)
    m = iso.read_mapping(name)
    uuid = m["uuid"]
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler finished")
    for flag, enabled in [("--pty", True), ("--no-pty", False)]:
        previous = iso.dummy_launch(uuid)["pid"]
        iso.run("restart", name, flag, check=0)
        wait_for(
            lambda previous=previous: (
                (r := iso.dummy_launch(uuid)) and r["pid"] != previous and r["resumed"]
            ),
            desc="same conversation restarted",
        )
        iso.wait_ready(name)
        current = iso.read_mapping(name)
        assert current["uuid"] == uuid
        assert current.get("cct_uuid") == m.get("cct_uuid")
        assert bool(current.get("pty")) == enabled
        if enabled:
            _pen(iso, name)
        text = iso.run("who", fleet, check=0).stdout
        rows = json.loads(iso.run("who", fleet, "--json", check=0).stdout)
        assert (" pty" in text) == enabled
        assert bool(rows[0].get("pty")) == enabled


@pytest.mark.parametrize("flag", ["--pty", "--no-pty"])
@pytest.mark.parametrize("carrier", ["--pty", "--no-pty"])
def test_pd_04_busy_conversion_refuses_without_kill_or_mapping_write(iso, flag, carrier):
    name = iso.name("busy")
    iso.run(name, "--detach", "--new", carrier, env={"BUSY_FOREVER": "1"}, check=0)
    wait_for(lambda: "esc to interrupt" in iso.pane_text(name), desc="running turn")
    before = Path(iso.mapping_path(name)).read_bytes()
    pid = iso.dummy_launch(iso.read_mapping(name)["uuid"])["pid"]
    result = iso.run("restart", name, flag)
    assert result.returncode == 3 and "cooking" in result.stderr
    assert Path(iso.mapping_path(name)).read_bytes() == before
    assert iso.dummy_launch(iso.read_mapping(name)["uuid"])["pid"] == pid
    assert name in iso.live_sessions()


def test_pd_05_config_profile_validation_and_flag_presence(iso):
    _default(iso)
    assert iso.cfg.pty_default is True
    profile = Path(iso.state_dir, "profile")
    profile.write_text("CCT_PTY_DEFAULT=off\n")
    assert Config.from_env({**iso.env, "CCT_PROFILE": str(profile)}).pty_default is False
    assert (
        Config.from_env(
            {**iso.env, "CCT_PROFILE": str(profile), "CCT_PTY_DEFAULT": "on"}
        ).pty_default
        is True
    )
    with pytest.raises(CctError, match="CCT_PTY_DEFAULT must be on or off"):
        Config.from_env({**iso.env, "CCT_PTY_DEFAULT": "maybe"})
    assert cli.parse_spawn_args(["x"]).pty is None
    assert cli.parse_spawn_args(["x", "--pty", "--no-pty"]).pty is False
    assert cli.parse_spawn_args(["x", "--no-pty", "--pty"]).pty is True
    assert not cli._bare_name_invocation(cli.parse_spawn_args(["x", "--no-pty"]))
    for enabled, flag in [(True, "--pty"), (False, "--no-pty")]:
        assert mcp._argv_spawn({"name": "x", "pty": enabled}) == ["x", "--detach", flag]
        assert mcp._BUILDERS["restart"]({"name": "x", "pty": enabled}) == ["restart", "x", flag]


@pytest.mark.parametrize("enabled", [True, False])
def test_pd_06_detached_relauncher_preserves_explicit_override(iso, monkeypatch, enabled):
    seen = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: seen.append(argv))
    lifecycle._spawn_detached_relauncher(iso.cfg, iso.name("self"), pty=enabled)
    assert ("--pty" if enabled else "--no-pty") in seen[0]
    got = []
    monkeypatch.setattr(lifecycle, "relaunch", lambda cfg, world, name, **kw: got.append(kw) or 0)
    assert cli._relaunch(iso.cfg, [iso.name("self"), "--pty" if enabled else "--no-pty"]) == 0
    assert got == [{"account": "", "pty": enabled}]


def test_pd_07_detached_race_and_kill_timeout_refuse(iso, monkeypatch):
    from cct import monitor

    name = iso.name("race")
    m = {"uuid": "11111111-1111-4111-8111-111111111111"}
    world = SimpleNamespace(
        cfg=iso.cfg,
        live_names=list,
        mapping=lambda n: m,
        tmux=SimpleNamespace(has_session=lambda n: True, pane_dead=lambda n: False),
    )
    monkeypatch.setattr(
        lifecycle, "_kill_and_wait", lambda *a, **k: pytest.fail("must not kill cooking turn")
    )
    for state in ("cooking", "dead-pane", "booting", "blocked", "input_busy"):
        monkeypatch.setattr(monitor, "classify", lambda *a, state=state: state)
        with pytest.raises(CctError, match=state):
            lifecycle.relaunch(iso.cfg, world, name, pty=True)
    monkeypatch.setattr(lifecycle, "_kill_and_wait", lambda *a, **k: False)
    monkeypatch.setattr(lifecycle, "self_session_id", lambda *a: ("", lifecycle.SELF_BARE))
    with pytest.raises(CctError, match="second conversation writer"):
        lifecycle.restart(iso.cfg, world, name)


@pytest.mark.parametrize("enabled", [True, False])
def test_pd_08_self_restart_converts_and_forwards_the_flag(iso, enabled):
    name = iso.name("self-convert")
    iso.run(name, "--detach", "--pty" if not enabled else "--no-pty", check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler finished")
    uuid = iso.read_mapping(name)["uuid"]
    old_pid = iso.dummy_launch(uuid)["pid"]
    iso.run_in(name, "restart", name, "--pty" if enabled else "--no-pty", check=0)
    wait_for(
        lambda: (r := iso.dummy_launch(uuid)) and r["pid"] != old_pid and r["resumed"],
        desc="detached conversion resumed same uuid",
    )
    iso.wait_ready(name)
    assert bool(iso.read_mapping(name).get("pty")) == enabled
    if enabled:
        _pen(iso, name)


@pytest.mark.parametrize("flag", [[], ["--no-pty"], ["--pty"]])
def test_pd_09_fork_and_fleet_launches_follow_the_same_default(iso, flag):
    _default(iso)
    project = iso.name("project")
    iso.repo("project")
    iso.run("up", project, "dev", *flag, check=0)
    parent = project + "-dev"
    iso.wait_ready(parent)
    assert bool(iso.read_mapping(parent).get("pty")) == (flag != ["--no-pty"])
    child = iso.name("child")
    iso.run("branch", "topic", "--no-brief", "--from", parent, "--as", child, *flag, check=0)
    iso.wait_ready(child)
    assert bool(iso.read_mapping(child).get("pty")) == (flag != ["--no-pty"])
    assert iso.read_mapping(child)["uuid"] != iso.read_mapping(parent)["uuid"]
    if flag != ["--no-pty"]:
        _pen(iso, child)


def test_pd_10_flag_forwarding_and_bad_args(iso, monkeypatch):
    from cct import remote

    calls = []
    monkeypatch.setattr(remote, "spawn_hop", lambda cfg, host, args: calls.append(args) or 0)
    for flag in ("--pty", "--no-pty"):
        assert cli.cmd_up(iso.cfg, ["p", "dev", "--host", "peer", flag]) == 0
        assert calls[-1] == ["up", "p", "dev", flag]
    assert iso.run("restart", "--bad").returncode == 1
    assert iso.run("restart", "--pty").returncode == 1
    for value, flag in [(True, "--pty"), (False, "--no-pty")]:
        assert mcp._BUILDERS["branch"]({"topic": "t", "pty": value}) == ["branch", "t", flag]


def test_pd_11_flag_shaped_brief_is_not_a_pty_override(iso, monkeypatch):
    from cct import fleet

    seen = []
    monkeypatch.setattr(fleet, "up", lambda *args, **kwargs: seen.append(kwargs) or 0)
    assert cli.cmd_up(iso.cfg, ["p", "dev", "--brief", "--no-pty"]) == 0
    assert seen[0]["brief"] == "--no-pty" and seen[0]["pty"] is None
