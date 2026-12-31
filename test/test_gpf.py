"""GPF — scripts/gate_preflight.py (#58): the gate measures a commit that is still the tip."""

from __future__ import annotations

import importlib.util
import os
import subprocess

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "gate_preflight", os.path.join(_ROOT, "scripts", "gate_preflight.py")
)
assert _spec is not None and _spec.loader is not None
gpf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gpf)


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    d = str(tmp_path / "repo")
    os.makedirs(d)
    _git(d, "init", "-q", "-b", "main")
    _git(d, "config", "user.email", "t@example.com")
    _git(d, "config", "user.name", "t")
    (tmp_path / "repo" / "a.txt").write_text("one\n")
    _git(d, "add", "a.txt")
    _git(d, "commit", "-q", "-m", "one")
    return d


def test_gpf_01_a_pinned_sha_at_the_tip_of_a_clean_tree_is_ok_and_stamped(repo, tmp_path, capsys):
    sha = _git(repo, "rev-parse", "HEAD")
    log = str(tmp_path / "logs" / "preflight.log")
    assert gpf.main(["--sha", sha[:10], "--ref", "main", "--repo", repo, "--log", log]) == 0
    line = open(log).read().strip()
    assert (
        line.endswith(f"sha={sha} ref=main tip={sha} head={sha} dirty=0 untracked=0 expect=SKIP")
        and "preflight OK" in line
    )
    assert capsys.readouterr().out.splitlines()[0] == line  # the stamp is printed too
    # no --ref: only the sha and the tree are checked
    ok, reason, facts = gpf.preflight(sha, repo=repo)
    assert ok and reason == "" and facts["tip"] == "" and facts["dirty"] == "0"


def test_gpf_02_a_ref_that_moved_is_refused_naming_both(repo, tmp_path, capsys):
    old = _git(repo, "rev-parse", "HEAD")
    (tmp_path / "repo" / "a.txt").write_text("two\n")
    _git(repo, "commit", "-qam", "two")
    new = _git(repo, "rev-parse", "HEAD")
    assert gpf.main(["--sha", old, "--ref", "main", "--repo", repo]) == 2
    err = capsys.readouterr().err
    assert "moved" in err and new[:12] in err and old[:12] in err
    # the NEW tip passes; an unknown ref and an unknown sha are refused with their own words
    assert gpf.main(["--sha", new, "--ref", "main", "--repo", repo]) == 0
    assert gpf.preflight(new, ref="nope", repo=repo)[1].startswith("ref 'nope' does not resolve")
    assert gpf.preflight("0" * 40, repo=repo)[1].startswith("sha ")


def test_gpf_03_a_dirty_tree_at_the_gated_sha_is_refused_but_an_old_sha_is_not(repo, tmp_path):
    old = _git(repo, "rev-parse", "HEAD")
    (tmp_path / "repo" / "a.txt").write_text("two\n")
    _git(repo, "commit", "-qam", "two")
    (tmp_path / "repo" / "a.txt").write_text("dirty\n")
    ok, reason, facts = gpf.preflight(_git(repo, "rev-parse", "HEAD"), repo=repo)
    assert not ok and "uncommitted change" in reason and facts["dirty"] == "1"
    # gating an OLDER commit while the tree is dirty is fine: the gate clones that sha
    ok, reason, _f = gpf.preflight(old, repo=repo)
    assert ok and reason == ""


def test_gpf_04_bad_arguments_and_a_missing_git_are_clean_failures(tmp_path, capsys, monkeypatch):
    assert gpf.main(["--sha", "abc", "--repo", str(tmp_path / "none")]) == 1
    assert "no such directory" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        gpf.main([])  # argparse: --sha is required
    ok, reason, _f = gpf.preflight("abc", repo=str(tmp_path))  # a dir that is not a repo
    assert not ok and "does not resolve" in reason
    monkeypatch.setattr(
        gpf.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no git"))
    )
    ok, reason, _f = gpf.preflight("abc", repo=str(tmp_path))
    assert not ok and "no git" in reason


def test_gpf_05_a_failing_git_status_is_a_refusal_not_a_pass(repo, monkeypatch):
    real = gpf._git
    sha = real(repo, "rev-parse", "HEAD")[1]
    monkeypatch.setattr(
        gpf, "_git", lambda r, *a: (1, "status broke") if a[0] == "status" else real(r, *a)
    )
    ok, reason, _f = gpf.preflight(sha, repo=repo)
    assert not ok and "git status failed" in reason


def test_gpf_train73_untracked_files_do_not_dirty_the_tree_but_a_tracked_edit_does(
    repo, tmp_path, capsys
):
    sha = _git(repo, "rev-parse", "HEAD")
    (tmp_path / "repo" / "scratch.txt").write_text("untracked\n")
    assert gpf.main(["--sha", sha, "--ref", "main", "--repo", repo]) == 0
    out = capsys.readouterr().out
    assert "NOTE: 1 untracked path(s)" in out and "untracked=1" in out
    (tmp_path / "repo" / "a.txt").write_text("edited\n")
    assert gpf.main(["--sha", sha, "--ref", "main", "--repo", repo]) == 2
    assert "uncommitted change" in capsys.readouterr().err


def test_gpf_train73_expect_sha_compares_the_ref_tip_to_the_callers_declaration(repo, capsys):
    old = _git(repo, "rev-parse", "HEAD")
    assert gpf.main(["--sha", old, "--ref", "main", "--expect-sha", old[:9], "--repo", repo]) == 0
    out = capsys.readouterr().out
    assert f"expect={old[:9]}" in out and "SKIP" not in out
    (open(os.path.join(repo, "a.txt"), "w")).write("two\n")
    _git(repo, "commit", "-qam", "two")
    new = _git(repo, "rev-parse", "HEAD")
    # the gate derived its sha from the ref (so sha == tip): only the declaration can catch a move
    assert gpf.main(["--sha", new, "--ref", "main", "--expect-sha", old, "--repo", repo]) == 2
    err = capsys.readouterr().err
    assert "caller declared" in err and old[:12] in err and new[:12] in err
    assert gpf.main(["--sha", new, "--ref", "main", "--expect-sha", "nope", "--repo", repo]) == 2
    assert "does not resolve" in capsys.readouterr().err
    # without a ref, the sha itself is compared
    assert gpf.main(["--sha", new, "--expect-sha", new, "--repo", repo]) == 0
    capsys.readouterr()


def test_gpf_train73_unset_expect_sha_prints_an_explicit_skip(repo, capsys):
    sha = _git(repo, "rev-parse", "HEAD")
    assert gpf.main(["--sha", sha, "--ref", "main", "--repo", repo]) == 0
    assert "SKIP moved-ref check" in capsys.readouterr().out


def test_gpf_train73_gate_sh_passes_expect_sha_through_only_when_set():
    src = open(os.path.join(_ROOT, "_scripts", "gate.sh"), encoding="utf-8").read()
    assert '${EXPECT_SHA:+--expect-sha "$EXPECT_SHA"}' in src
