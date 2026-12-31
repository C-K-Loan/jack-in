"""RESOURCE ISOLATION PR 1: the runner seam, the scope wrap, the flag (OFF by default)."""

import os
import shlex

import pytest
from conftest import wait_for

from cct import runner
from cct.config import Config
from cct.errors import EXIT_FAILED, CctError


def test_run_01_unit_names_escape_dashes_so_orgs_do_not_nest():
    assert runner.unit_part("user-rng") == "user_rng"
    assert runner.slice_name("user-rng") == "cct-user_rng.slice"
    assert runner.slice_name("Acme", "acme-web-app") == "cct-acme-acme_web_app.slice"
    assert runner.slice_name("") == "cct-unassigned.slice"
    assert runner.unit_part("a b/c;d") == "a_b_c_d"
    assert runner.scope_unit("my-agent", "abc123") == "cct-a-my_agent-abc123.scope"


def test_run_02_null_runner_returns_argv_untouched():
    argv = ["claude", "--x"]
    assert runner.NullRunner().wrap(argv, "n", "org", "fleet") is argv


def test_run_03_scope_runner_wraps_in_the_org_slice_with_oom_policy_kill(iso):
    cfg = Config.from_env({**iso.env})
    r = runner.SystemdScopeRunner("/usr/bin/systemd-run", cfg)
    out = r.wrap(["claude", "--resume", "u"], "my-agent", "user-rng", "f1")
    assert out[:4] == ["/usr/bin/systemd-run", "--user", "--scope", "--quiet"]
    assert "--slice=cct-user_rng.slice" in out
    unit = next(a for a in out if a.startswith("--unit="))
    assert unit.startswith("--unit=cct-a-my_agent-") and unit.endswith(".scope")
    assert out[out.index("-p") + 1] == "OOMPolicy=kill"
    assert out[out.index("--") + 1 :] == ["claude", "--resume", "u"]
    assert (
        r.wrap(["x"], "my-agent", "o", "")[out.index(unit) - len(out)] != unit
    )  # new id each launch


def test_run_04_flag_default_off_is_the_null_runner(iso):
    cfg = Config.from_env({**iso.env})
    assert cfg.cgroup_enabled is False
    assert isinstance(runner.get_runner(cfg), runner.NullRunner)


def _fake_systemd_run(tmp_path, ok=True):
    log = tmp_path / "scope.log"
    f = tmp_path / "bin" / "systemd-run"
    f.parent.mkdir(exist_ok=True)
    # records argv, then (like `systemd-run --scope`) execs the command after `--`
    f.write_text(
        "#!/bin/sh\n"
        f'[ "$1 $2 $3 $4 $5" = "--user --scope --quiet -- true" ] && echo PROBE >> {log} '
        f"&& exit {0 if ok else 1}\n"
        f'echo "$*" >> {log}\n'
        'while [ "$1" != "--" ]; do shift; done; shift\n'
        'exec "$@"\n'
    )
    f.chmod(0o755)
    return f, log


def fake_systemctl(tmp_path, fail=False):
    """A `systemctl` that only logs its argv (the real user manager is never reached)."""
    log = tmp_path / "ctl.log"
    f = tmp_path / "bin" / "systemctl"
    f.parent.mkdir(exist_ok=True)
    f.write_text(f'#!/bin/sh\necho "$*" >> {log}\nexit {1 if fail else 0}\n')
    f.chmod(0o755)
    return f, log


def _cfg_on(iso, tmp_path, ok=True):
    f, log = _fake_systemd_run(tmp_path, ok)
    ctl, _ctl_log = fake_systemctl(tmp_path)
    env = {
        **iso.env,
        "CCT_CGROUP": "on",
        "PATH": f"{f.parent}:{iso.env['PATH']}",
        "CCT_TEST_SYSTEMD_RUN": str(f),
        "CCT_TEST_SYSTEMCTL": str(ctl),
    }
    return Config.from_env(env), f, log, env


def test_run_05_flag_on_with_a_working_systemd_gets_the_scope_runner(iso, tmp_path):
    cfg, f, log, _env = _cfg_on(iso, tmp_path)
    got = runner.get_runner(cfg)
    assert isinstance(got, runner.SystemdScopeRunner) and got.systemd_run == str(f)
    runner.get_runner(cfg)  # cached: the probe ran ONCE
    assert log.read_text().splitlines().count("PROBE") == 1


def test_run_06_flag_on_but_systemd_unusable_or_absent_refuses(iso, tmp_path):
    """SWEEP-FAIL-OPEN P1-2: this used to be the NullRunner, an agent with no limit at all."""
    cfg, _f, _log, _env = _cfg_on(iso, tmp_path, ok=False)
    with pytest.raises(CctError, match="started no scope: refusing to start an agent") as ei:
        runner.get_runner(cfg)
    assert ei.value.exit_code == EXIT_FAILED
    bare = Config.from_env({**iso.env, "CCT_CGROUP": "on", "PATH": "/nonexistent"})
    with pytest.raises(CctError):
        runner.get_runner(bare)
    home = tmp_path / "h"
    home.mkdir()
    real = Config.from_env({"HOME": str(home), "PATH": "/nonexistent", "CCT_CGROUP": "on"})
    with pytest.raises(CctError, match="systemd-run is not on PATH: refusing"):
        runner.get_runner(real)


@pytest.mark.integration
def test_run_07_a_spawn_with_the_flag_on_runs_the_agent_inside_a_scope(iso, tmp_path):
    cfg, _f, log, env = _cfg_on(iso, tmp_path)
    name = iso.name("scoped")
    r = iso.run(
        name,
        "--detach",
        "--new",
        env={
            k: env[k] for k in ("CCT_CGROUP", "PATH", "CCT_TEST_SYSTEMD_RUN", "CCT_TEST_SYSTEMCTL")
        },
    )
    assert r.returncode == 0, r.stderr
    iso.wait_ready(name)  # the dummy engine came up THROUGH the (fake) systemd-run
    lines = [ln for ln in log.read_text().splitlines() if ln != "PROBE"]
    # a fresh server start is ALSO scoped (cct-tmux-*, tmuxscope); the agent line is the other
    assert sum("--unit=cct-tmux-" in ln for ln in lines) <= 1, lines
    lines = [ln for ln in lines if "--unit=cct-tmux-" not in ln]
    assert len(lines) == 1, lines
    argv = shlex.split(lines[0])
    assert "--scope" in argv and "--slice=cct-unassigned.slice" in argv
    assert any(a.startswith(f"--unit=cct-a-{runner.unit_part(name)}-") for a in argv)
    assert "OOMPolicy=kill" in argv
    # the slices were made and limited BEFORE the agent joined (a fake systemctl, never the real)
    ctl = [ln.split() for ln in (tmp_path / "ctl.log").read_text().splitlines()]
    assert ["--user", "start", "cct-unassigned.slice"] in ctl
    assert any(c[:3] == ["--user", "set-property", "cct-unassigned.slice"] for c in ctl)


@pytest.mark.integration
def test_run_08_a_spawn_with_the_flag_off_never_touches_systemd_run(iso, tmp_path):
    f, log = _fake_systemd_run(tmp_path)
    name = iso.name("unscoped")
    r = iso.run(name, "--detach", "--new", env={"PATH": f"{f.parent}:{iso.env['PATH']}"})
    assert r.returncode == 0, r.stderr
    iso.wait_ready(name)
    wait_for(lambda: True)
    assert not os.path.exists(log)


def test_run_09_a_no_is_never_cached_and_a_planted_no_is_not_believed(iso, tmp_path, monkeypatch):
    import subprocess

    cfg, _f, log, _env = _cfg_on(iso, tmp_path)
    stamp = os.path.join(cfg.cct_dir, "cache", "cgroup-probe")
    os.makedirs(os.path.dirname(stamp), exist_ok=True)
    with open(stamp, "w") as fh:
        fh.write("no")  # any process of the user can write this file
    assert isinstance(runner.get_runner(cfg), runner.SystemdScopeRunner)
    assert log.read_text().splitlines().count("PROBE") == 1
    with open(stamp) as fh:
        assert fh.read() == "ok"
    os.utime(stamp, (1, 1))  # an old yes is probed again
    calls = []

    def boom(*a, **k):
        calls.append(a)
        raise subprocess.TimeoutExpired("systemd-run", 15)

    monkeypatch.setattr(runner.subprocess, "run", boom)
    for n in (1, 2):
        with pytest.raises(CctError, match="started no scope"):
            runner.get_runner(cfg)
        assert len(calls) == n  # asked again each time: a slow answer refuses one launch only


def test_run_20_the_launch_gate_refuses_before_anything_is_stopped(iso, tmp_path, monkeypatch):
    from cct import containerrunner, lifecycle, limits

    monkeypatch.setattr(limits, "delegated_controllers", lambda *a: limits.REQUIRED)
    cfg, _f, _log, _env = _cfg_on(iso, tmp_path)
    assert lifecycle._container_gate(cfg, "claude", "", True) is True
    assert "set-property cct-unassigned.slice" in (tmp_path / "ctl.log").read_text()
    fake_systemctl(tmp_path, fail=True)
    with pytest.raises(CctError, match=r"did not take the limits of cct\.slice"):
        lifecycle._container_gate(cfg, "claude", "", True)
    # a contained agent is bounded by its container, never by this runner
    monkeypatch.setattr(containerrunner, "wanted", lambda *a: True)
    assert lifecycle._container_gate(cfg, "claude", "", True) is False


@pytest.mark.parametrize("fake", [{}, {"CCT_TEST_SYSTEMD_RUN": ""}])
def test_run_21_test_mode_with_no_fake_named_refuses_instead_of_dropping_the_cgroup(iso, fake):
    cfg = Config.from_env({**iso.env, "CCT_CGROUP": "on", **fake})
    with pytest.raises(CctError, match="CCT_TEST_SYSTEMD_RUN") as ei:
        runner.get_runner(cfg)
    assert ei.value.exit_code == EXIT_FAILED


def test_run_22_the_launch_gate_asks_before_anything_is_stopped(iso, tmp_path, monkeypatch):
    from cct import containerrunner, lifecycle, limits

    monkeypatch.setattr(limits, "delegated_controllers", lambda *a: limits.REQUIRED)
    bare = Config.from_env({**iso.env, "CCT_CGROUP": "on"})
    with pytest.raises(CctError, match="outside its cgroup"):
        lifecycle._container_gate(bare, "claude", "", True)
    named, _f, _log, _env = _cfg_on(iso, tmp_path)
    assert lifecycle._container_gate(named, "claude", "", True) is True
    # a contained agent is bounded by its container, never by this runner
    monkeypatch.setattr(containerrunner, "wanted", lambda *a: True)
    assert lifecycle._container_gate(bare, "claude", "", True) is False
