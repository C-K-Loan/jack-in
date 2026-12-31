"""make prepush refuses an interpreter that is not the floor of pyproject requires-python."""

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "_scripts", "prepush.sh")
HAVE = "%d.%d" % sys.version_info[:2]


def _run(tmp_path, requires, floor_env=None):
    """prepush in a throwaway repo (dirty file: past the floor check it stops at commit first)."""
    repo = tmp_path / "r"
    repo.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)  # the interpreter prepush will see
    (bindir / "mypy").write_text("#!/bin/sh\nexit 0\n")  # present, so the venv search is skipped
    (bindir / "mypy").chmod(0o755)
    ident = {
        f"GIT_{k}_{f}": v
        for k in ("AUTHOR", "COMMITTER")
        for f, v in (("NAME", "t"), ("EMAIL", "t@t"))
    }
    env = {**os.environ, **ident, "PATH": f"{bindir}:{os.environ['PATH']}"}
    env["PREPUSH_PAUSE_FILE"] = str(tmp_path / "no-pause")
    env["PREPUSH_STAMP_DIR"] = str(tmp_path / "stamps")
    env.pop("PREPUSH_PYTHON_FLOOR", None)
    if floor_env:
        env["PREPUSH_PYTHON_FLOOR"] = floor_env
    for cmd in (["init", "-q"], ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", *cmd], cwd=repo, env=env, check=True)
    (repo / "f").write_text("a")
    if requires:
        (repo / "pyproject.toml").write_text(f'[project]\nrequires-python = "{requires}"\n')
    subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "x"], cwd=repo, env=env, check=True)
    (repo / "f").write_text("b")
    r = subprocess.run(
        ["bash", SCRIPT], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    return r.returncode, r.stdout + r.stderr


def test_prepush_refuses_an_interpreter_that_is_not_the_floor(tmp_path):
    rc, out = _run(tmp_path, ">=3.99")
    assert rc == 2 and f"python3 is {HAVE}, not the floor 3.99" in out
    assert "cct-gate310/bin" in out and "commit first" not in out  # one clear line, nothing ran


def test_prepush_goes_on_when_the_interpreter_is_the_floor(tmp_path):
    rc, out = _run(tmp_path, f">={HAVE}")
    assert rc == 2 and "commit first" in out and "not the floor" not in out


def test_prepush_floor_env_overrides_pyproject_and_no_pyproject_means_no_check(tmp_path):
    rc, out = _run(tmp_path, ">=3.99", floor_env=HAVE)
    assert "commit first" in out and "not the floor" not in out
    (tmp_path / "x").mkdir()
    rc, out = _run(tmp_path / "x", None)
    assert "commit first" in out and "not the floor" not in out
