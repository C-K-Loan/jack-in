"""RMT real-conditions lane (architect standing fix — the 3rd 'stub != real' find).

RMT-07's Layer-B ssh'd to LOCALHOST, where the user has no ControlPersist config and a loopback
master exits instantly, so the certified relay's ssh-multiplexing HANG never manifested. This lane
drives cct's remote.run through a fake ssh that SIMULATES a ControlPersist master: unless cct passed
ControlPath=none it backgrounds a process which INHERITS run()'s captured stdout/stderr pipe, so a
capturing parent blocks in communicate() on a pipe-EOF the persistent master never releases — the
live RMT-07 relay hang. The fix: _ssh_base injects ControlMaster=no + ControlPath=none so cct opts
OUT of multiplexing entirely (no master -> the pipe closes -> run() returns), plus stdin=DEVNULL on
the non-interactive path. This lane re-derives the relay against NON-localhost behavior.
"""

import os
import subprocess
import threading

import pytest

from cct import remote
from cct.config import Config

pytestmark = pytest.mark.integration

# Models a real remote whose user ~/.ssh/config has ControlMaster=auto + ControlPersist=yes:
# multiplexing is ON by default, so a persistent master forks and inherits the caller's fd1/fd2 —
# UNLESS the client injects ControlPath=none / ControlMaster=no (the only ways real ssh suppresses
# it). The backgrounded `sleep` IS that persistent master holding the captured pipe open, which is
# what blocks a capturing subprocess.run on pipe-EOF (the RMT-07 hang). This turns multiplexing ON
# to reproduce the exact TRIGGER — not merely a 2nd host.
_PERSIST_FAKE = """#!/usr/bin/env bash
mux=1  # ControlMaster=auto + ControlPersist is ON in the modeled ~/.ssh/config
for a in "$@"; do case "$a" in ControlPath=none|ControlMaster=no) mux=0;; esac; done
echo "relayed-ok"
if [ "$mux" = 1 ]; then sleep 6 & fi   # the persistent master, holding fd1/fd2 open
exit 0
"""

_CERT_BASE = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=3"]  # pre-fix _ssh_base (RMT-04 only)
_OPTOUT = ["-o", "ControlMaster=no", "-o", "ControlPath=none"]  # the fix


def _completes(argv, timeout):
    """Run argv (capturing, like remote.run) in a thread; True iff it finished within timeout."""
    done: dict = {}

    def go():
        done["r"] = subprocess.run(
            argv + ["relayhost", "cct dm projects hi"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )

    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(timeout=timeout)
    return (not t.is_alive()), done


def _persist_ssh(iso):
    p = os.path.join(iso.state_dir, "ssh-persist")
    with open(p, "w") as fh:
        fh.write(_PERSIST_FAKE)
    os.chmod(p, 0o755)
    return p


def _cfg_with_ssh(iso, ssh):
    env = dict(iso.env)
    env["CCT_SSH"] = ssh
    return Config.from_env(env)


# ── fix-revert 1a (structural): the multiplexing opt-out is on every ssh argv ─
def test_ssh_argv_opts_out_of_multiplexing(iso):
    # reverting either -o from _ssh_base flips this RED (deterministic, no timing).
    argv = remote.ssh_argv(iso.cfg, "host", ["dm", "projects", "hi"])
    assert "ControlPath=none" in argv and "ControlMaster=no" in argv


# ── fix-revert 1b (structural): run() gives ssh DEVNULL stdin (non-interactive) ─
def test_run_passes_devnull_stdin(iso, monkeypatch):
    seen = {}

    def spy(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote.subprocess, "run", spy)
    remote.run(iso.cfg, "host", ["--version"])
    assert seen.get("stdin") is subprocess.DEVNULL  # revert (drop stdin=) -> None -> RED


# ── fix-revert 2 (behavioral, self-contained): the opt-out is LOAD-BEARING ────
def test_controlpersist_hang_is_cured_by_the_optout(iso):
    """The architect's load-bearing proof: against the SAME ControlPersist-ON sim, the PRE-FIX
    _ssh_base arg set (BatchMode+ConnectTimeout only) HANGS past the timeout, and adding
    ControlMaster=no+ControlPath=none makes it COMPLETE fast. No code edit needed — it exercises
    both option sets directly, so it proves the opt-out (not something else) cures the hang."""
    ssh = _persist_ssh(iso)
    pre_ok, _pre = _completes([ssh, *_CERT_BASE], timeout=2)
    assert not pre_ok, "PRE-FIX did NOT hang — the sim isn't reproducing the ControlPersist trigger"
    fix_ok, res = _completes([ssh, *_CERT_BASE, *_OPTOUT], timeout=2)
    assert fix_ok, "the ControlMaster=no+ControlPath=none opt-out did NOT cure the hang"
    assert "relayed-ok" in res["r"].stdout  # and the relay actually landed its output


# ── e2e: cct's real remote.run (current _ssh_base) is cured through the sim ────
def test_cct_remote_run_completes_under_controlpersist(iso):
    # cct's actual remote.run path (its _ssh_base now carries the opt-out) must COMPLETE, not hang,
    # against the ControlPersist sim — the end-to-end confirmation the fix lands in the real call.
    cfg = _cfg_with_ssh(iso, _persist_ssh(iso))
    result: dict = {}

    def go():
        result["r"] = remote.run(cfg, "relayhost", ["dm", "projects", "hi"])

    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(timeout=3)
    assert not t.is_alive(), "cct remote.run HUNG under ControlPersist — the opt-out regressed"
    assert result["r"].returncode == 0 and "relayed-ok" in result["r"].stdout
