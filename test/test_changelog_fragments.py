"""changelog.d fragments: validation, assembly into the top block, and the direct-edit guard."""

import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import changelog_assemble as ca  # noqa: E402
import changelog_guard as cg  # noqa: E402

HISTORY = (
    "## [1.1.0] - 2026-07-12\n### Added\n- old thing\n\n"
    "### Fixed\n- old fix  \n  keeps   odd  spacing\n\n"
    "## [1.0.0] - 2026-07-11\n### Added\n- first\n"
)
TOP = (
    "# Changelog\n\nintro\n\n## [Unreleased]\n### Added\n- a1\n### Fixed\n- f1\n### Fixed\n- f2\n\n"
)


def _tree(tmp_path, top=TOP, frags=None):
    (tmp_path / "CHANGELOG.md").write_text(top + HISTORY)
    (tmp_path / "changelog.d").mkdir()
    for name, body in (frags or {}).items():
        (tmp_path / "changelog.d" / name).write_text(body)
    return tmp_path


def _hist(text):
    return text[text.index("## [1.1.0]") :]


def test_assemble_sections_ordering_and_history_untouched(tmp_path, capsys):
    root = _tree(
        tmp_path,
        frags={
            "b.md": "section: Fixed\n- b-fix\n  more\n",
            "a.md": "\n\nsection: Fixed\n\n- a-fix\n\n",
            "c.md": "section: Security\n- sec\n",
            "d.md": "section: Added\n- a2\n",
        },
    )
    before = (root / "CHANGELOG.md").read_text()
    assert ca.main([], root) == 0
    after = (root / "CHANGELOG.md").read_text()
    assert _hist(after) == _hist(before)  # the history bytes are unchanged
    assert after.startswith(
        "# Changelog\n\nintro\n\n## [Unreleased]\n### Added\n- a1\n- a2\n"
        "### Fixed\n- f1\n- a-fix\n- b-fix\n  more\n### Fixed\n"
    )
    assert (
        "### Security\n- sec\n\n## [1.1.0]" in after
    )  # a missing section is added at the end of the block
    assert not list((root / "changelog.d").glob("*.md"))  # consumed
    assert "folded 4 fragment(s)" in capsys.readouterr().out


def test_assemble_is_idempotent_and_skips_present_bullets(tmp_path):
    root = _tree(tmp_path, frags={"a.md": "section: Fixed\n- a-fix\n"})
    assert ca.main([], root) == 0
    once = (root / "CHANGELOG.md").read_text()
    assert ca.main([], root) == 0  # nothing left to fold
    assert (root / "CHANGELOG.md").read_text() == once
    (root / "changelog.d" / "a.md").write_text(
        "section: Fixed\n- a-fix\n"
    )  # the same fragment again
    assert ca.main([], root) == 0
    assert (root / "CHANGELOG.md").read_text() == once


def test_release_cuts_a_version_block_and_keeps_history(tmp_path):
    root = _tree(tmp_path, frags={"a.md": "section: Fixed\n- a-fix\n"})
    assert ca.main(["--release", "1.2.0", "--date", "2026-12-16"], root) == 0
    after = (root / "CHANGELOG.md").read_text()
    assert "## [Unreleased]\n\n## [1.2.0] - 2026-12-16\n### Added\n" in after
    assert "- f1\n- a-fix\n" in after
    assert _hist(after) == HISTORY and after.count("## [Unreleased]") == 1
    assert ca.main(["--release", "1.3.0"], root) == 0  # default date: today, in UTC like the script
    utc_today = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).date()
    assert f"## [1.3.0] - {utc_today.isoformat()}" in (root / "CHANGELOG.md").read_text()


def test_release_needs_an_unreleased_top_block(tmp_path, capsys):
    root = _tree(tmp_path, top="# Changelog\n\n## [1.5.0] - 2026-01-01\n- x\n\n")
    assert ca.main(["--release", "1.6.0"], root) == 1
    assert "nothing to release" in capsys.readouterr().out
    (root / "CHANGELOG.md").write_text("# Changelog\nno blocks\n")
    assert ca.main([], root) == 1
    assert "no '## [' block" in capsys.readouterr().out


def test_dry_run_and_check_change_nothing(tmp_path, capsys):
    root = _tree(tmp_path, frags={"a.md": "section: Added\n- a-new\n"})
    before = (root / "CHANGELOG.md").read_text()
    assert ca.main(["--dry-run"], root) == 0
    out = capsys.readouterr().out
    assert (
        "- a-new" in out
        and "## [Unreleased]" in out
        and "## [1.1.0]" not in out
        and "would consume 1" in out
    )
    assert ca.main(["--dry-run", "--release", "2.0.0", "--date", "2026-01-02"], root) == 0
    assert "## [2.0.0] - 2026-01-02" in capsys.readouterr().out
    assert ca.main(["--check"], root) == 0
    assert "1 fragment(s) valid" in capsys.readouterr().out
    assert (root / "CHANGELOG.md").read_text() == before and (
        root / "changelog.d" / "a.md"
    ).exists()


def test_dry_run_with_a_single_block_prints_to_the_end(tmp_path, capsys):
    root = _tree(tmp_path, top="## [Unreleased]\n### Added\n- x\n")
    (root / "CHANGELOG.md").write_text("## [Unreleased]\n### Added\n- x\n")
    assert ca.main(["--dry-run"], root) == 0
    assert "- x" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("name", "body", "needle"),
    [
        ("Bad Name.md", "section: Added\n- x\n", "file name"),
        ("a.md", "", "first line"),
        ("a.md", "- x\n", "first line"),
        ("a.md", "section: Nope\n- x\n", "unknown section 'Nope'"),
        ("a.md", "section: Added\n", "empty"),
        ("a.md", "section: Added\n\n\n", "empty"),
        ("a.md", "section: Added\nplain text\n", "must start with a '- ' bullet"),
        ("a.md", "section: Added\n- \n", "must start with a '- ' bullet"),
        ("a.md", "section: Added\n- ok\nstray\n", "neither a '- ' bullet nor indented"),
    ],
)
def test_invalid_fragments_are_reported(tmp_path, capsys, name, body, needle):
    root = _tree(tmp_path, frags={name: body})
    assert ca.main(["--check"], root) == 1
    assert needle in capsys.readouterr().out
    assert ca.main([], root) == 1  # an invalid fragment blocks the assembly too
    assert (root / "changelog.d" / name).exists()


def test_valid_shapes_and_readme_is_not_a_fragment(tmp_path):
    root = _tree(
        tmp_path,
        frags={
            "README.md": "docs, not a fragment",
            "ok.md": "section: Behaviour changes\n- x\n\n  y\n- z\n",
        },
    )
    assert [f.name for f in ca.fragment_files(root)] == ["ok.md"]
    assert ca.validate(root) == []
    assert ca.fragment_files(tmp_path / "nowhere") == []


def test_every_real_section_of_the_changelog_is_known():
    heads = {
        ln[4:] for ln in (REPO / "CHANGELOG.md").read_text().splitlines() if ln.startswith("### ")
    }
    assert heads <= set(ca.SECTIONS)


def _git(root, *a):
    return subprocess.run(
        ["git", "-C", str(root), *a], capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    _tree(tmp_path)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(tmp_path, "checkout", "-q", "-b", "topic")
    return tmp_path


def test_guard_accepts_a_fragment_and_other_files(repo, capsys):
    (repo / "changelog.d" / "x.md").write_text("section: Added\n- x\n")
    (repo / "other.txt").write_text("o")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feat")
    assert cg.main([], repo) == 0
    assert capsys.readouterr().out == ""


def test_guard_refuses_a_direct_edit_with_one_line(repo, capsys):
    (repo / "CHANGELOG.md").write_text((repo / "CHANGELOG.md").read_text() + "\n- direct\n")
    _git(repo, "commit", "-q", "-am", "edit changelog")
    assert cg.main(["--base", "origin/main"], repo) == 1
    out = capsys.readouterr().out.strip().splitlines()
    assert out == [cg.REFUSAL] and "add changelog.d/<slug>.md instead" in out[0]


def test_guard_accepts_the_assemble_release_commit(repo, capsys):
    (repo / "changelog.d" / "x.md").write_text("section: Added\n- x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "frag")
    assert ca.main(["--release", "1.2.0", "--date", "2026-12-16", "--commit"], repo) == 0
    assert not (repo / "changelog.d" / "x.md").exists()  # git rm'd inside the release commit
    assert _git(repo, "status", "--porcelain") == ""
    assert ca.MARKER in _git(repo, "log", "-1", "--format=%B")
    capsys.readouterr()
    assert cg.main([], repo) == 0
    assert capsys.readouterr().out == ""
    (repo / "CHANGELOG.md").write_text((repo / "CHANGELOG.md").read_text() + "\n- late hand edit\n")
    _git(repo, "commit", "-q", "-am", "hand edit after the release")
    assert cg.main([], repo) == 1  # the marker commit does not excuse a later direct edit


def test_guard_rejects_an_invalid_fragment_and_a_missing_base(repo, capsys):
    (repo / "changelog.d" / "bad.md").write_text("section: Nope\n- x\n")
    assert cg.main([], repo) == 1
    assert "unknown section" in capsys.readouterr().out
    assert cg.main(["--base", "origin/missing"], repo) == 2
    assert "no merge-base" in capsys.readouterr().out


def test_assemble_commit_failure_is_reported(repo, capsys, monkeypatch):
    (repo / "changelog.d" / "x.md").write_text("section: Added\n- x\n")
    monkeypatch.setattr(ca, "MARKER", "Changelog-Assemble: yes")
    _git(repo, "config", "core.hooksPath", str(repo / "nohooks"))
    hook = repo / "nohooks"
    hook.mkdir()
    (hook / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (hook / "pre-commit").chmod(0o755)
    assert ca.main(["--commit"], repo) == 1  # no --release: the plain subject
    assert "git commit failed" in capsys.readouterr().out


def test_scripts_run_as_programs(tmp_path):
    root = _tree(tmp_path, frags={"a.md": "section: Added\n- x\n"})
    r = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "changelog_assemble.py"), "--check"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0 and "valid" in r.stdout
    r = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "changelog_guard.py"), "--base", "nope"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode in (1, 2)


def test_a_bullet_inside_a_longer_one_is_still_added():
    text = "## [Unreleased]\n\n### Fixed\n- a thing, twice.\n"
    out = ca.assemble(text, [("Fixed", "- a thing")])
    assert "- a thing, twice.\n- a thing\n" in out


def test_release_refuses_a_non_version_and_bumps_both_files(repo, capsys):
    assert ca.main(["--release", "banana"], root=repo) == 2
    (repo / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n')
    (repo / "cct").mkdir()
    (repo / "cct" / "__init__.py").write_text("x = 1\n")
    (repo / "changelog.d" / "x.md").write_text("section: Fixed\n- x\n")
    (repo / "loose.md").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "frag")
    (repo / "staged.txt").write_text("not part of the release\n")
    _git(repo, "add", "staged.txt")
    assert ca.main(["--release", "1.2.0", "--commit"], root=repo) == 0
    assert 'version = "1.2.0"' in (repo / "pyproject.toml").read_text()
    assert _git(repo, "status", "--porcelain") == "A  staged.txt\n"


def test_a_refused_git_step_is_reported(repo, capsys, monkeypatch):
    (repo / "changelog.d" / "x.md").write_text("section: Fixed\n- x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "frag")
    real = ca.git_run

    def failing(verb):
        def run(root, *args):
            if args[0] == verb:
                return subprocess.CompletedProcess(args, 1, "", "nope")
            return real(root, *args)

        return run

    monkeypatch.setattr(ca, "git_run", failing("rm"))
    assert ca.main([], root=repo) == 1
    _git(repo, "checkout", "-q", "--", ".")
    monkeypatch.setattr(ca, "git_run", failing("add"))
    assert ca.main(["--commit"], root=repo) == 1
    assert "git add failed" in capsys.readouterr().out
