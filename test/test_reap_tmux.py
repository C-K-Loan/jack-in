"""_scripts/reap-test-tmux.sh: orphans by ppid 1, age and idle sandbox; dirs are only listed."""

import os
import subprocess
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "_scripts" / "reap-test-tmux.sh"


def _run(tmp_path, rows, *args):
    """Run the script against a fake `ps` (rows) and a fake /tmp (tmp_path)."""
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    (bin_ / "ps").write_text("#!/bin/sh\ncat <<'EOF2'\n" + "\n".join(rows) + "\nEOF2\n")
    (bin_ / "ps").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "REAP_TMPDIR": str(tmp_path)}
    return subprocess.run(
        [str(SCRIPT), *args], capture_output=True, text=True, env=env, check=False
    )


def _sandbox(tmp_path, run, idle):
    d = tmp_path / f"cctt-sandbox-{run}-abc"
    d.mkdir()
    if idle:
        old = time.time() - 10 * 3600
        os.utime(d, (old, old))
    return d


def test_rtm_01_only_an_old_parentless_server_with_an_idle_sandbox_is_an_orphan(tmp_path):
    _sandbox(tmp_path, "aaaaaa", idle=True)  # dead run
    _sandbox(tmp_path, "bbbbbb", idle=False)  # live run: sandbox just written
    sleeper = subprocess.Popen(["sleep", "30"])
    try:
        rows = [
            f"{sleeper.pid} 1 99999 tmux -L cct-test-aaaaaa-5 new-session -d -s x",
            "4002 1 99999 /usr/bin/tmux -L cct-test-bbbbbb-7 new-session -d -s y",
            "4003 77 99999 tmux -L cct-test-aaaaaa-9 new-session -d -s z",
            "4004 1 60 tmux -L cct-test-aaaaaa-11 new-session -d -s w",
            "4005 1 99999 tmux -L someone-elses new-session -d",
        ]
        dry = _run(tmp_path, rows)
        assert f"WOULD KILL {sleeper.pid} cct-test-aaaaaa-5" in dry.stdout, dry.stdout
        assert "keep  4002" in dry.stdout and "run alive" in dry.stdout
        assert (
            "keep  4003" in dry.stdout and "keep  4004" in dry.stdout and "4005" not in dry.stdout
        )
        assert "1 orphan server(s), 0 killed" in dry.stdout
        assert sleeper.poll() is None  # a dry run signals nothing
        real = _run(tmp_path, rows, "--kill")
        assert f"KILLED {sleeper.pid} cct-test-aaaaaa-5" in real.stdout, real.stdout
        assert sleeper.wait(timeout=10) != 0  # SIGTERM, by pid
    finally:
        sleeper.kill()


def test_rtm_02_leftover_sandbox_dirs_are_listed_never_deleted_and_bad_usage_is_2(tmp_path):
    dead = _sandbox(tmp_path, "cccccc", idle=True)
    live = _sandbox(tmp_path, "dddddd", idle=False)
    out = _run(tmp_path, ["1 0 1 init"]).stdout
    assert str(dead) in out and str(live) not in out and "1 leftover sandbox dir(s)" in out
    assert dead.is_dir() and live.is_dir()  # listed only
    bad = _run(tmp_path, [], "--rm")
    assert bad.returncode == 2
