"""prepush's dmypy daemon exits when idle and is stopped at the end when the run started it."""

import os
import signal
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HELPER = os.path.join(ROOT, "_scripts", "prepush_dmypy.sh")
SCRIPT = os.path.join(ROOT, "_scripts", "prepush.sh")

FAKE = """#!/bin/sh
echo "$*" >> "$FAKE_LOG"
case "$*" in *" status") exit "${FAKE_STATUS_RC:-1}";; esac
exit "${FAKE_RUN_RC:-0}"
"""


def _drive(tmp_path, body, status_rc, env_extra=None, fake=True):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    if fake:
        (bindir / "dmypy").write_text(FAKE)
        (bindir / "dmypy").chmod(0o755)
    log = tmp_path / "calls.log"
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "FAKE_STATUS_RC": str(status_rc),
        **(env_extra or {}),
    }
    script = f'. "{HELPER}"; {body}'
    r = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        # A background job inherits SIGINT as ignored and bash cannot trap a signal ignored at
        # entry (the gate case): restore the default so the trap is what is under test.
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return r, calls


def test_run_gets_an_idle_timeout_and_is_stopped_at_exit_when_we_started_it(tmp_path):
    r, calls = _drive(tmp_path, 'prepush_mypy "$0.out"; exit 0', status_rc=1)
    assert r.returncode == 0
    assert calls[1] == "--status-file .dmypy.json run --timeout 1800 --"
    assert calls[-1] == "--status-file .dmypy.json stop"


def test_stopped_even_when_mypy_fails_and_rc_is_kept(tmp_path):
    body = 'prepush_mypy "$0.out"; rc=$?; exit $rc'
    r, calls = _drive(tmp_path, body, status_rc=1, env_extra={"FAKE_RUN_RC": "3"})
    assert r.returncode == 3
    assert calls[-1].endswith("stop")


def test_a_daemon_that_was_already_running_is_left_alone(tmp_path):
    r, calls = _drive(tmp_path, 'prepush_mypy "$0.out"', status_rc=0)
    assert r.returncode == 0
    assert not any(c.endswith("stop") for c in calls)


def test_keep_env_and_custom_timeout(tmp_path):
    env = {"PREPUSH_KEEP_DMYPY": "1", "PREPUSH_DMYPY_TIMEOUT": "60"}
    r, calls = _drive(tmp_path, 'prepush_mypy "$0.out"', status_rc=1, env_extra=env)
    assert r.returncode == 0
    assert "run --timeout 60 --" in calls[1]
    assert not any(c.endswith("stop") for c in calls)


def test_signals_run_the_exit_trap(tmp_path):
    r, calls = _drive(
        tmp_path, 'prepush_mypy "$0.out"; kill -TERM $$; echo not-reached', status_rc=1
    )
    assert r.returncode == 143
    assert calls[-1].endswith("stop")
    r, calls = _drive(
        tmp_path, 'prepush_mypy "$0.out"; kill -INT $$; echo not-reached', status_rc=1
    )
    assert r.returncode == 130 and "not-reached" not in r.stdout
    assert calls[-1].endswith("stop")


def test_without_dmypy_plain_mypy_is_used(tmp_path):
    env = {"PATH": "/usr/bin:/bin"}
    r, calls = _drive(
        tmp_path, 'prepush_mypy "$0.out"; echo done', status_rc=1, env_extra=env, fake=False
    )
    assert "done" in r.stdout
    assert calls == []


def test_prepush_sources_the_helper_and_no_bare_dmypy_run_is_left():
    text = open(SCRIPT).read()
    assert "prepush_dmypy.sh" in text and "prepush_mypy " in text
    assert "dmypy --status-file" not in text
    helper = open(HELPER).read()
    assert "--timeout" in helper and "trap prepush_dmypy_stop EXIT" in helper
