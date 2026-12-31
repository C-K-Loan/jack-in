"""MOVE when the target host stalls: a failure after the kill still restores the source.

Fable review 2026-12-08 (core): `_sh` let a raw `subprocess.TimeoutExpired` escape, which skipped
every `except CctError` arm of the move (the source stayed stopped, a --fleet move aborted with a
traceback), and the --dormant proof matched the agent's name as a SUBSTRING of `ls --names`.
"""

# ruff: noqa: F811 -- every test takes the `env` fixture imported from test_move
import os

import pytest
from test_move import CP, W, env  # noqa: F401 -- `env` is the shared move fixture

from cct import move as M
from cct.config import Config
from cct.errors import EXIT_FAILED, CctError

_REAL_SH = M._sh  # the real wrapper (the `env` fixture replaces the module attribute per test)


def _stalling_cfg(iso, tmp_path):
    """A config whose `ssh` accepts the call and never answers."""
    ssh = tmp_path / "ssh-stall"
    ssh.write_text("#!/bin/sh\nexec sleep 30\n")
    os.chmod(ssh, 0o755)
    return Config.from_env({**iso.env, "CCT_SSH": str(ssh)})


def test_mvh_01_a_stalled_target_after_the_kill_restores_the_source(
    env,
    iso,
    tmp_path,
    monkeypatch,
):
    fake, stall = M._sh, _stalling_cfg(iso, tmp_path)

    def sh(cfg_, host, cmd, timeout=120):
        if cmd.startswith("sha256sum"):  # the first target command AFTER the kill
            return _REAL_SH(stall, host, cmd, timeout=0.3)
        return fake(cfg_, host, cmd, timeout=timeout)

    monkeypatch.setattr(M, "_sh", sh)
    assert env.run(W(live=True), apply=True) == EXIT_FAILED  # a refusal, not a traceback
    assert env.log.kills == [env.name] and env.log.resumed == [env.name]  # stopped, then restored
    assert "RESTORED here" in env.out.getvalue() and env.log.arch == []  # and never archived


def test_mvh_02_sh_turns_a_timeout_or_a_missing_ssh_into_a_refusal(iso, tmp_path):
    with pytest.raises(CctError) as e:
        _REAL_SH(_stalling_cfg(iso, tmp_path), "host-b", "true", timeout=0.3)
    assert e.value.exit_code == EXIT_FAILED and "'host-b' gave no answer within 0.3s" in str(
        e.value
    )
    gone = Config.from_env({**iso.env, "CCT_SSH": str(tmp_path / "no-such-ssh")})
    with pytest.raises(CctError) as e:
        _REAL_SH(gone, "host-b", "true")
    assert e.value.exit_code == EXIT_FAILED and "host-b" in str(e.value)


def test_mvh_03_dormant_proof_needs_the_exact_name_not_a_longer_one(env, monkeypatch):
    real = M.remote.run

    def rrun(cfg_, host, args, **kw):
        if args == ["ls", "--names"]:
            return CP([], 0, env.name + "-old\n", "")  # only a LONGER name is mapped there
        return real(cfg_, host, args, **kw)

    monkeypatch.setattr(M.remote, "run", rrun)
    assert env.run(W(), apply=True, dormant=True) == EXIT_FAILED
    assert env.log.arch[-1] == ([env.name], True, None)  # not "moved": the claim went back
