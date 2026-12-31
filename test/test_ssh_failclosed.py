"""The test sandbox refuses a real ssh unless a test opts in by name (conftest's `ssh` stub)."""

import subprocess


def _ssh(iso, *args, **env):
    return subprocess.run(
        ["ssh", *args],
        capture_output=True,
        text=True,
        env={**iso.env, **env},
        timeout=20,
        check=False,
    )


def test_ssh_01_a_bare_ssh_in_a_child_env_is_refused_with_the_way_out(iso):
    r = _ssh(iso, "-V")
    assert r.returncode == 255
    assert "real ssh refused" in r.stderr and "CCT_TEST_REAL_SSH=1" in r.stderr


def test_ssh_02_the_loopback_harness_opts_in_by_name_and_reaches_the_real_binary(iso):
    r = _ssh(iso, "-V", CCT_TEST_REAL_SSH="1")
    assert r.returncode == 0 and "OpenSSH" in (r.stdout + r.stderr)


def test_ssh_03_the_remote_harness_command_opts_in_to_real_ssh(rmt):
    # this is also what drives conftest's RmtHarness.__init__ (the opt-in line) from a NARROW run
    assert rmt.cct_ssh.startswith("env CCT_TEST_REAL_SSH=1 ssh -F ")
