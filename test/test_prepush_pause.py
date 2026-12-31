"""make prepush reads the guard file (.gate-pause) and pins itself while it is in the future."""

import os
import subprocess
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "_scripts", "prepush.sh")


def _run(tmp_path, pause_text, n=0):
    """prepush in a throwaway repo with a dirty tracked file: it stops (rc 2) at that point."""
    repo = tmp_path / f"r{n}"
    repo.mkdir()
    ident = {
        f"GIT_{k}_{f}": v
        for k in ("AUTHOR", "COMMITTER")
        for f, v in (("NAME", "t"), ("EMAIL", "t@t"))
    }
    env = {**os.environ, **ident, "PREPUSH_STAMP_DIR": str(tmp_path / "stamps")}
    env.pop("PREPUSH_PINNED", None)
    pause = tmp_path / "pause"
    if pause_text is None:
        env["PREPUSH_PAUSE_FILE"] = str(tmp_path / "no-such-file")
    else:
        pause.write_text(pause_text + "\n")
        env["PREPUSH_PAUSE_FILE"] = str(pause)
    for cmd in (["init", "-q"], ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", *cmd], cwd=repo, env=env, check=True)
    (repo / "f").write_text("a")
    subprocess.run(["git", "add", "f"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "x"], cwd=repo, env=env, check=True)
    (repo / "f").write_text("b")  # tracked change: prepush stops at "commit first" (rc 2)
    r = subprocess.run(
        ["bash", SCRIPT], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    return r.returncode, r.stdout + r.stderr


def _stamp(seconds):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + seconds))


def test_prepush_pins_itself_while_the_gate_pause_is_in_the_future(tmp_path):
    rc, out = _run(tmp_path, _stamp(7200))
    assert rc == 2 and "commit first" in out
    assert out.count("running pinned") == 1  # one line, and the re-exec does not loop


def test_prepush_runs_as_before_when_the_pause_is_over_or_absent_or_garbage(tmp_path):
    for n, text in enumerate((_stamp(-7200), None, "not a time")):
        rc, out = _run(tmp_path, text, n)
        assert rc == 2 and "commit first" in out and "running pinned" not in out
