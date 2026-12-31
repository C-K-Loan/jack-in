"""The release file: built from a clean commit only, with a checksum `sha256sum -c` accepts."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from conftest import REPO
from test_release_build import _commit, _git, _pkg

sys.path.insert(0, os.path.join(REPO, "scripts"))
import build_pyz
import release_file

CLI = """\
def main(argv):
    from cct import version

    print('{"version": "9.9.9", "commit": "%s"}' % version._EMBEDDED_COMMIT)
    return 0
"""


def _repo(root, cli=CLI):
    _pkg(root, cli)
    (root / ".gitignore").write_text("dist/\n")
    _git(root, "init", "-q")
    _commit(root)
    return root


def _check(out):
    return subprocess.run(
        ["sha256sum", "-c", "SHA256SUMS"], cwd=out, capture_output=True, text=True
    )


def test_a_clean_commit_gives_a_file_that_sha256sum_accepts(tmp_path, capsys):
    root = _repo(tmp_path / "src")
    out = root / "dist" / "release"
    assert release_file.main([str(out), "--root", str(root)]) == 0
    assert "  cct.pyz\n" in capsys.readouterr().out
    assert _check(out).returncode == 0
    digest = (out / "SHA256SUMS").read_text().split()[0]
    assert (out / "RELEASE-NOTES.md").read_text() == f"cct.pyz sha256 {digest}\n"
    (out / "cct.pyz").write_bytes((out / "cct.pyz").read_bytes() + b"x")
    assert _check(out).returncode != 0


@pytest.mark.parametrize("change", ["edit", "untracked"])
def test_a_tree_that_is_not_the_commit_is_refused(tmp_path, capsys, change):
    root = _repo(tmp_path / "src")
    name = "cli.py" if change == "edit" else "new.py"
    (root / "cct" / name).write_text("x = 2\n")
    assert release_file.main([str(tmp_path / "out"), "--root", str(root)]) == 2
    assert name in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_no_commit_is_refused(tmp_path, capsys):
    _pkg(tmp_path)
    assert release_file.main([str(tmp_path / "out"), "--root", str(tmp_path)]) == 2
    assert "built from a commit" in capsys.readouterr().err


def test_git_that_cannot_report_status_is_not_clean(tmp_path, monkeypatch):
    root = _repo(tmp_path / "src")
    real = build_pyz._git
    monkeypatch.setattr(
        build_pyz, "_git", lambda cwd, *a: "" if a[0] == "status" else real(cwd, *a)
    )
    with pytest.raises(ValueError, match="cannot say"):
        release_file.release(root, tmp_path / "out")


def test_a_failed_build_leaves_no_checksum(tmp_path, capsys):
    root = _repo(tmp_path / "src", cli="def main(argv):\n    return 3\n")
    out = tmp_path / "out"
    out.mkdir()
    (out / "SHA256SUMS").write_text("stale\n")
    assert release_file.main([str(out), "--root", str(root)]) == 2
    assert "no release file" in capsys.readouterr().err
    assert not (out / "SHA256SUMS").exists() and not (out / "cct.pyz").exists()


def test_a_tree_with_the_private_old_names_is_refused_and_one_without_builds(tmp_path, capsys):
    root = _repo(tmp_path / "src")
    (root / "cct" / "legacy-names.json").write_text("{}\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "names")
    assert release_file.main([str(tmp_path / "out"), "--root", str(root)]) == 2
    assert "build the release from the public export" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
    _git(root, "rm", "-q", "cct/legacy-names.json")
    _git(root, "commit", "-q", "-m", "no names")
    assert release_file.main([str(tmp_path / "out"), "--root", str(root)]) == 0


def test_a_marked_tree_is_no_release_and_a_check_build_says_so(tmp_path, capsys):
    root = _repo(tmp_path)
    (root / release_file.MARK).write_text("placeholders left: 1\n")
    _commit(root)
    out = tmp_path / "out"
    assert release_file.main([str(out), "--root", str(root)]) == 2
    assert release_file.MARK in capsys.readouterr().err and not out.exists()
    assert release_file.main([str(out), "--root", str(root), "--allow-placeholders"]) == 0
    assert (out / release_file.MARKED_NAME).is_file() and not (out / release_file.NAME).exists()
    assert release_file.MARKED_NAME in (out / "SHA256SUMS").read_text()
