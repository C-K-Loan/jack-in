"""Reviewer finding N1 (gate 1): tmux-layer failures exit 3 with a clean,
actionable message — never a raw traceback. Full UX-01/UX-05 sweep lands with
section 23; this is the regression pin."""

import os
import sys


def test_n1_missing_tmux_fails_cleanly(iso, tmp_path):
    # a PATH with python but WITHOUT tmux
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    for tool in ("python3", "env", "sh"):
        src = sys.executable if tool == "python3" else "/usr/bin/" + tool
        os.symlink(src, stub_bin / tool)
    r = iso.run(iso.name("no-tmux"), "--detach", env={"PATH": str(stub_bin)})
    assert r.returncode == 3
    assert "tmux not found" in r.stderr and "install tmux" in r.stderr
    assert "Traceback" not in r.stderr


def test_n1_tmux_error_fails_cleanly_mapping_survives(iso):
    # an unusable socket name makes every tmux call fail: spawn must exit 3
    # with the actionable message, and the F1 mapping stays on disk (resumable
    # by design — reviewer gate 1 note)
    name = iso.name("tmuxerr")
    blocker = os.path.join(iso.state_dir, "not-a-dir")
    open(blocker, "w").write("")  # TMUX_TMPDIR that can't work
    r = iso.run(name, "--detach", env={"TMUX_TMPDIR": blocker})
    assert r.returncode == 3
    assert "Traceback" not in r.stderr
    assert "tmux" in r.stderr and name in r.stderr
    assert os.path.isfile(iso.mapping_path(name))  # F1: mapping written first
