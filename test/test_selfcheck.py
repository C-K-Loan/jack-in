"""`cct selfcheck`: the fake-agent round trip, green, red, and always inside its own folder."""

from __future__ import annotations

import io
import os
import signal
import subprocess
import sys

import pytest
from conftest import REPO, wait_for

from cct import cli, commands, secretprov, selfcheck
from cct.config import Config
from cct.errors import CctError


def _cfg(tmp_path, **env):
    keep = {k: os.environ[k] for k in ("PATH", "USER") if k in os.environ}
    return Config.from_env(
        {**keep, "HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "state"), **env}
    )


def test_the_word_is_a_verb_and_never_an_agent_name():
    assert cli._DISPATCH["selfcheck"] == "cmd_selfcheck"
    assert "selfcheck" in {c.name for c in commands.COMMANDS}


def test_the_verb_refuses_arguments_instead_of_starting_anything(tmp_path, capsys):
    with pytest.raises(CctError, match="usage: cct selfcheck"):
        cli.cmd_selfcheck(_cfg(tmp_path), ["--yolo"])


def test_green_round_trip_leaves_nothing_behind_and_the_users_folders_alone(tmp_path, monkeypatch):
    boxes = []
    real = selfcheck.tempfile.mkdtemp

    def mkdtemp(**kw):
        boxes.append(real(**kw))
        return boxes[-1]

    monkeypatch.setattr(selfcheck.tempfile, "mkdtemp", mkdtemp)
    cfg = _cfg(tmp_path, CCT_HUMAN="someone")
    out = io.StringIO()
    assert selfcheck.selfcheck(cfg, [], out) == 0, out.getvalue()
    said = out.getvalue()
    for step in ("spawn", "send", "kill", "cleanup"):
        assert f"ok   {step}" in said
    assert said.rstrip().splitlines()[-1].startswith("GREEN:")
    assert not os.path.exists(boxes[0])
    assert not (tmp_path / "state").exists() and not (tmp_path / ".claude").exists()


def test_no_setting_of_the_user_picks_another_engine(tmp_path):
    marker = tmp_path / "an-engine-ran"
    trap = tmp_path / "bin" / "claude"
    trap.parent.mkdir()
    trap.write_text(f"#!/bin/sh\necho ran >> {marker}\n", encoding="utf-8")
    trap.chmod(0o755)
    profile = tmp_path / "profile"
    profile.write_text(f"CCT_ENGINE=claude\nCCT_ENGINE_CMD_DUMMY={trap}\n", encoding="utf-8")
    cfg = _cfg(
        tmp_path,
        PATH=f"{trap.parent}{os.pathsep}{os.environ['PATH']}",
        CCT_PROFILE=str(profile),
        CCT_ENGINE="claude",
        CCT_ENGINE_CMD_CLAUDE=str(trap),
        CCT_ENGINE_CMD_DUMMY=str(trap),
    )
    out = io.StringIO()
    assert selfcheck.selfcheck(cfg, [], out) == 0, out.getvalue()
    assert not marker.exists()


def test_the_round_trip_environment_holds_no_real_setting(tmp_path):
    cfg = _cfg(tmp_path, CCT_HUMAN="x", TMUX="/s,1,0", CLAUDE_CONFIG_DIR="/c", CCT_TMUX_BIN="/t")
    env = selfcheck._sandbox_env(cfg, str(tmp_path / "box"))
    assert "CCT_HUMAN" not in env and "TMUX" not in env and "CLAUDE_CONFIG_DIR" not in env
    assert env["CCT_TMUX_BIN"] == "/t"
    for key in ("HOME", "CCT_DIR", "CCT_PROFILE", "CCT_CLAUDE_DIR", "CCT_ROOT", "TMUX_TMPDIR"):
        assert env[key].startswith(str(tmp_path / "box")), key


BUS = {"XDG_RUNTIME_DIR": "/run/user/7", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/7/bus"}


def _child_envs(tmp_path, monkeypatch, account, caller, **env):
    """What each command of the round trip got, with these two profiles."""
    home = tmp_path / "account"
    (home / ".cct").mkdir(parents=True)
    (home / ".cct" / "config").write_text(account, encoding="utf-8")
    profile = tmp_path / "caller-profile"
    profile.write_text(caller, encoding="utf-8")
    monkeypatch.setattr(secretprov, "own_home", lambda: str(home))
    monkeypatch.setattr(selfcheck.initcmd, "checks", lambda cfg: [("tmux", True, "ok", True)])
    got = []
    monkeypatch.setattr(selfcheck, "_run", lambda argv, env, cwd: got.append(env) or (0, ""))
    cfg = _cfg(tmp_path, CCT_PROFILE=str(profile), **env)
    assert selfcheck.selfcheck(cfg, [], io.StringIO()) == 0
    assert len(got) == 4  # spawn, send, kill, and the tmux server's end
    return got


@pytest.mark.parametrize("bus", [BUS, {"XDG_RUNTIME_DIR": "/run/user/7"}, {}])
def test_where_the_account_sets_limits_the_fake_agent_can_reach_the_service_manager(
    tmp_path, monkeypatch, bus
):
    for env in _child_envs(tmp_path, monkeypatch, "CCT_CGROUP=On\n", "CCT_CGROUP=off\n", **bus):
        assert {k: env[k] for k in BUS if k in env} == bus  # only what the caller has
        assert "CCT_CGROUP" not in env  # no word about the limits themselves


@pytest.mark.parametrize("account", ["", "CCT_CGROUP=off\n"])
def test_without_the_accounts_word_the_service_manager_stays_out(tmp_path, monkeypatch, account):
    envs = _child_envs(tmp_path, monkeypatch, account, "CCT_CGROUP=on\n", CCT_CGROUP="on", **BUS)
    assert not [k for env in envs for k in BUS if k in env]


def test_a_uid_without_an_account_row_keeps_the_service_manager_out(tmp_path, monkeypatch):
    def nobody():
        raise KeyError("uid not found")

    monkeypatch.setattr(secretprov, "own_home", nobody)
    env = selfcheck._sandbox_env(_cfg(tmp_path, **BUS), str(tmp_path / "box"))
    assert not set(BUS) & set(env)


def test_an_unconfirmed_send_is_red_and_the_folder_still_goes(tmp_path, monkeypatch):
    ran = []

    def run(argv, env, cwd):
        ran.append(argv)
        return (5, "DELIVERED-UNCONFIRMED") if "send" in argv else (0, "")

    monkeypatch.setattr(selfcheck, "_run", run)
    out = io.StringIO()
    assert selfcheck.selfcheck(_cfg(tmp_path), [], out) == 1
    assert "FAIL send        rc 5: DELIVERED-UNCONFIRMED" in out.getvalue()
    assert "RED: the fake agent round trip" in out.getvalue()
    assert ran[-1][-1] == "kill-server" and not any("kill" in a for a in ran[:-1])


def test_a_folder_that_will_not_go_is_red(tmp_path, monkeypatch):
    monkeypatch.setattr(selfcheck, "_run", lambda *a: (0, ""))
    monkeypatch.setattr(selfcheck.shutil, "rmtree", lambda *a, **k: None)
    monkeypatch.setattr(selfcheck.tempfile, "mkdtemp", lambda **k: str(tmp_path / "box"))
    out = io.StringIO()
    assert selfcheck.selfcheck(_cfg(tmp_path), [], out) == 1
    assert "FAIL cleanup     could not remove" in out.getvalue()


def test_a_failed_required_check_is_red_before_anything_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(selfcheck.initcmd, "checks", lambda cfg: [("tmux", False, "no", True)])
    started = []
    monkeypatch.setattr(selfcheck, "_run", lambda *a: started.append(a))
    out = io.StringIO()
    assert selfcheck.selfcheck(_cfg(tmp_path), [], out) == 1
    assert "RED: a required check failed" in out.getvalue() and not started


def test_a_hanging_or_missing_command_is_a_failed_step(tmp_path, monkeypatch):
    rc, said = selfcheck._run([str(tmp_path / "nothing")], {}, str(tmp_path))
    assert rc == 127 and said

    def hang(*a, **k):
        raise subprocess.TimeoutExpired(a[0], k["timeout"])

    monkeypatch.setattr(selfcheck.subprocess, "run", hang)
    assert selfcheck._run(["x"], {}, str(tmp_path)) == (124, "no answer after 120 s")


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_signal_mid_run_exits_after_the_cleanup_and_the_old_handlers_return(
    tmp_path, monkeypatch, signum
):
    box, ran = tmp_path / "box", []
    old = signal.signal(signum, signal.SIG_DFL)  # a gate under nohup hands SIGHUP down ignored

    def run(argv, env, cwd):
        ran.append(argv[-1])
        signal.raise_signal(signum)  # the second one, in the cleanup, is ignored
        return 0, ""

    monkeypatch.setattr(selfcheck, "_run", run)
    monkeypatch.setattr(selfcheck.tempfile, "mkdtemp", lambda **k: str(box))
    try:
        with pytest.raises(SystemExit) as stopped:
            selfcheck.selfcheck(_cfg(tmp_path), [], io.StringIO())
        assert stopped.value.code == 128 + signum
        assert ran[-1] == "kill-server" and len(ran) == 2
        assert not box.exists()
        assert signal.getsignal(signum) == signal.SIG_DFL
    finally:
        signal.signal(signum, old)


def test_an_ignored_signal_stays_ignored():
    old = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with selfcheck._signals_exit():
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, old)


def _ps(*args: str) -> list[str]:
    return subprocess.run(["ps", "-ww", *args], capture_output=True, text=True).stdout.splitlines()


# Runs selfcheck for real, but stops for good in front of the send: the agent is up by then.
_HELD = """
import pathlib, signal, sys, time
from cct import selfcheck
from cct.config import Config

signal.signal(int(sys.argv[2]), signal.SIG_DFL)  # nohup at the gate hands SIGHUP down ignored
real = selfcheck._run

def run(argv, env, cwd):
    if "send" in argv:
        ready = pathlib.Path(sys.argv[1])
        ready.with_suffix(".tmp").write_text(env["TMUX_TMPDIR"])
        ready.with_suffix(".tmp").rename(ready)
        time.sleep(120)
    return real(argv, env, cwd)

selfcheck._run = run
sys.exit(selfcheck.selfcheck(Config.from_env(), []))
"""


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_killed_selfcheck_takes_its_tmux_server_and_fake_agent_along(tmp_path, signum):
    cfg = _cfg(tmp_path)
    ready = tmp_path / "ready"
    child = subprocess.Popen(
        [sys.executable, "-c", _HELD, str(ready), str(int(signum))],
        env={**cfg.env, "PYTHONPATH": str(REPO)},
        stdout=subprocess.DEVNULL,
    )
    tmux = []
    try:
        wait_for(ready.exists, timeout=60, desc="the fake agent to be up")
        box = ready.read_text()
        sock = os.path.join(box, f"tmux-{os.getuid()}", "cct-selfcheck")
        tmux = [cfg.tmux_bin, "-S", sock]  # by path: only ever the box's own server
        said = subprocess.run(
            [*tmux, "list-panes", "-a", "-F", "#{pid} #{pane_pid}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        server, pane = (int(n) for n in said.split())
        # the pane's own process tree: the pty host and the fake agent it holds
        pids, rows = [server, pane], []
        for pid in pids[1:]:  # grows while it is walked
            for row in _ps("-o", "pid=,args=", "--ppid", str(pid)) + _ps("-o", "args=", str(pid)):
                rows.append(row)
                if row.split()[0].isdigit():
                    pids.append(int(row.split()[0]))
        assert any("_fake-engine" in row for row in rows), rows
        child.send_signal(signum)
        assert child.wait(timeout=60) == 128 + signum
        wait_for(lambda: all(map(_gone, pids)), desc="the server and the agent to end")
        assert not os.path.exists(box)
    finally:
        child.kill()
        child.wait()
        subprocess.run(
            [*tmux, "kill-server"] if tmux else ["true"], capture_output=True, check=False
        )
