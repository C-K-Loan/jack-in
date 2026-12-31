"""A release build: committed bytes only, checked by running it, the same on every machine."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import zipfile

import pytest
from conftest import REPO

sys.path.insert(0, os.path.join(REPO, "scripts"))
import build_pyz
import changelog_assemble as ca

FAKE_CLI = """\
def main(argv):
    print('{"version": "9.9.9", "commit": "%s"}' % COMMIT)
    return 0
"""


def _git(root, *args):
    base = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.test"]
    r = subprocess.run(
        [*base, "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True
    )
    return r.stdout


def _commit(root):
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "c")


def _pkg(src, cli="x = 1\n"):
    pkg = src / "cct"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "9.9.9"\n')
    (pkg / "cli.py").write_text(cli)
    (pkg / "version.py").write_text('_EMBEDDED_COMMIT = ""\n')
    return pkg


def _read(path, name):
    with zipfile.ZipFile(path) as zf:
        return zf.read(name).decode()


def test_members_are_the_committed_bytes_not_the_working_tree(tmp_path, capsys):
    pkg = _pkg(tmp_path)
    (pkg / "sub").mkdir()
    (pkg / "sub" / "a.py").write_text("a = 1\n")
    (pkg / "w.schema.json").write_text("{}\n")
    (pkg / "swapped.py").write_text("s = 1\n")
    (pkg / "notes.txt").write_text("committed, but no python\n")
    _git(tmp_path, "init", "-q")
    _commit(tmp_path)
    (pkg / "cli.py").write_text("unfinished edit\n")
    (pkg / "swapped.py").unlink()
    (pkg / "swapped.py").symlink_to("/etc/hostname")
    (pkg / "staged.py").write_text("y = 1\n")
    _git(tmp_path, "add", "cct/staged.py")
    (pkg / "__init__.py").write_text('__version__ = "0.0.1"\n')
    pyz = build_pyz.build(pkg, tmp_path / "a.pyz")
    with zipfile.ZipFile(pyz) as zf:
        assert "cct/staged.py" not in zf.namelist()
        assert {"cct/sub/a.py", "cct/w.schema.json"} <= set(zf.namelist())
    assert _read(pyz, "cct/cli.py") == "x = 1\n"
    assert _read(pyz, "cct/swapped.py") == "s = 1\n"
    assert build_pyz._version(pkg) == "9.9.9"
    err = capsys.readouterr().err
    assert "left out (not committed)" in err and "staged.py" in err
    assert err.count("differs from HEAD") == 3


def test_symlinks_are_refused_wherever_they_sit(tmp_path):
    pkg = _pkg(tmp_path / "src")
    (pkg / "linked.py").symlink_to("cli.py")
    _git(tmp_path / "src", "init", "-q")
    _commit(tmp_path / "src")
    with pytest.raises(ValueError, match="symlink"):
        build_pyz.build(pkg, tmp_path / "a.pyz")
    (tmp_path / "alias").symlink_to(pkg)
    with pytest.raises(ValueError, match="symlink"):
        build_pyz.iter_sources(tmp_path / "alias")


def test_a_plain_tree_skips_dot_files(tmp_path):
    pkg = _pkg(tmp_path)
    (pkg / ".cache").symlink_to("cli.py")  # dot files never go in, so this one is not refused
    assert [n for n, _ in build_pyz.iter_sources(pkg)] == [
        "cct/__init__.py",
        "cct/cli.py",
        "cct/version.py",
    ]


def test_a_checkout_without_a_commit_is_refused(tmp_path):
    pkg = _pkg(tmp_path)
    _git(tmp_path, "init", "-q")
    with pytest.raises(ValueError, match="nothing committed"):
        build_pyz.iter_sources(pkg)


def test_a_checkout_that_git_will_not_read_is_refused(tmp_path, monkeypatch):
    pkg = _pkg(tmp_path)
    _git(tmp_path, "init", "-q")
    _commit(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))  # no git to ask
    with pytest.raises(ValueError, match="nothing committed"):
        build_pyz.build(pkg, tmp_path / "a.pyz")


def test_a_source_unpacked_inside_another_checkout_is_refused(tmp_path):
    (tmp_path / "other").write_text("x\n")
    _git(tmp_path, "init", "-q")
    _commit(tmp_path)
    pkg = _pkg(tmp_path / "unpacked")
    with pytest.raises(ValueError, match="nothing committed"):
        build_pyz.build(pkg, tmp_path / "a.pyz")


def test_all_plugins_are_the_ones_head_holds(tmp_path, capsys):
    plugins = tmp_path / "src" / "plugins"
    for name in ("held", "draft"):
        (plugins / name).mkdir(parents=True)
    (plugins / "held" / "__init__.py").write_text("")
    _git(tmp_path / "src", "init", "-q")
    _commit(tmp_path / "src")
    (plugins / "draft" / "__init__.py").write_text("")
    out = tmp_path / "out"
    assert build_pyz.main(["--plugin", "all", str(out), "--plugins-root", str(plugins)]) == 0
    assert [p.name for p in out.iterdir()] == ["held.zip"]
    assert f"left out (not committed): {plugins / 'draft'}" in capsys.readouterr().err
    with pytest.raises(ValueError, match="no plugin 'draft'"):
        build_pyz.build_plugin(plugins, "draft", tmp_path / "draft.zip")


def test_a_submodule_is_refused(tmp_path):
    pkg = _pkg(tmp_path)
    _git(tmp_path, "init", "-q")
    _commit(tmp_path)
    head = _git(tmp_path, "rev-parse", "HEAD").strip()
    _git(tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{head},cct/vendor.py")
    _git(tmp_path, "commit", "-qm", "submodule")
    with pytest.raises(ValueError, match="submodule"):
        build_pyz.iter_sources(pkg)


def test_the_id_and_the_bytes_are_those_of_this_checkout(tmp_path, monkeypatch):
    other = tmp_path / "other"
    _pkg(other, "not this one\n")
    _git(other, "init", "-q")
    _commit(other)
    src = tmp_path / "src"
    pkg = _pkg(src)
    _git(src, "init", "-q")
    _commit(src)
    full = _git(src, "rev-parse", "HEAD").strip()
    blob = _git(src, "rev-parse", "HEAD:cct/cli.py").strip()
    (tmp_path / "planted").write_text("replaced\n")
    planted = _git(src, "hash-object", "-w", str(tmp_path / "planted")).strip()
    _git(src, "replace", blob, planted)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))  # what a git hook hands down
    assert build_pyz.head_commit(pkg) == full[:8]
    assert dict(build_pyz.iter_sources(pkg))["cct/cli.py"] == b"x = 1\n"


def test_a_built_file_that_hangs_is_refused_and_removed(tmp_path, capsys, monkeypatch):
    pkg = _pkg(tmp_path / "src")
    real = subprocess.run

    def run(argv, *args, **kwargs):
        if argv[0] == sys.executable:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(build_pyz.subprocess, "run", run)
    assert build_pyz.main([str(tmp_path / "cct.pyz"), "--pkg-root", str(pkg)]) == 2
    assert "does not answer" in capsys.readouterr().err
    assert not list(tmp_path.glob("cct.pyz*"))


@pytest.mark.parametrize(
    ("cli", "why"),
    [
        ("def main(:\n", "does not compile"),
        ("def main(argv):\n    return 3\n", "rc 3"),
        ("def main(argv):\n    print('hello')\n    return 0\n", "hello"),
        ("def main(argv):\n    print('{}')\n    return 0\n", "does not run as cct 9.9.9"),
    ],
)
def test_the_command_line_refuses_an_artifact_that_does_not_run(tmp_path, capsys, cli, why):
    pkg = _pkg(tmp_path / "src", cli)
    dest = tmp_path / "cct.pyz"
    dest.write_bytes(b"the previous good build")
    assert build_pyz.main([str(dest), "--pkg-root", str(pkg)]) == 2
    assert why in capsys.readouterr().err
    assert dest.read_bytes() == b"the previous good build"
    assert not list(tmp_path.glob("*.part"))


def test_the_command_line_keeps_an_artifact_that_runs(tmp_path):
    pkg = _pkg(tmp_path / "src", FAKE_CLI.replace("COMMIT", "'unknown'"))
    dest = tmp_path / "out" / "cct.pyz"
    assert build_pyz.main([str(dest), "--pkg-root", str(pkg)]) == 0
    assert dest.is_file() and not list(dest.parent.glob("*.part"))


def test_the_command_line_refuses_a_broken_plugin_and_a_folder_as_output(tmp_path, capsys):
    plugin = tmp_path / "plugins" / "demo"
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_text("def (:\n")
    argv = ["--plugin", "demo", str(tmp_path / "out"), "--plugins-root", str(tmp_path / "plugins")]
    assert build_pyz.main(argv) == 2
    assert not list((tmp_path / "out").iterdir())
    pkg = _pkg(tmp_path / "src", FAKE_CLI.replace("COMMIT", "'unknown'"))
    (tmp_path / "isdir").mkdir()
    assert build_pyz.main([str(tmp_path / "isdir"), "--pkg-root", str(pkg)]) == 2
    assert "build_pyz:" in capsys.readouterr().err


def test_the_version_of_a_missing_package_is_unknown(tmp_path):
    assert build_pyz._version(tmp_path / "none") == "unknown"


def _build_elsewhere(tmp_path, name, umask, env):
    """Clone this checkout to its own path and build from it in its own environment."""
    clone = tmp_path / name / "tree"
    clone.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--shared", "--no-checkout", REPO, str(clone))
    _git(clone, "config", "core.autocrlf", env.pop("autocrlf"))
    _git(clone, "checkout", "-q", "HEAD", "--", "cct", "plugins")
    tmp = tmp_path / name / "tmp"
    tmp.mkdir()
    out = tmp_path / name / "out"
    script = os.path.join(REPO, "scripts", "build_pyz.py")
    for argv in ([str(out / "cct.pyz")], ["--plugin", "all", str(out)]):
        subprocess.run(
            [sys.executable, script, *argv],
            cwd=clone,
            env={**os.environ, "TMPDIR": str(tmp), **env},
            umask=umask,
            check=True,
            capture_output=True,
            timeout=120,
        )
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(out.iterdir())}


def test_two_machines_build_the_same_bytes(tmp_path):
    one = _build_elsewhere(
        tmp_path,
        "a",
        0o022,
        {"LANG": "C", "LC_ALL": "C", "TZ": "UTC", "PYTHONHASHSEED": "1", "autocrlf": "false"},
    )
    two = _build_elsewhere(
        tmp_path,
        "a-much-longer-checkout-path",
        0o077,
        {
            "LANG": "de_DE.UTF-8",
            "LC_ALL": "de_DE.UTF-8",
            "TZ": "Pacific/Kiritimati",
            "PYTHONHASHSEED": "2",
            "autocrlf": "true",
        },
    )
    assert "cct.pyz" in one and len(one) > 1
    assert one == two


# ---------------------------------------------------------------- changelog assembly

HEAD = "## [Unreleased]\n\n### Added\n- same words\n\n### Fixed\n- a\n  and more\n"


def test_only_the_same_bullet_in_the_same_section_counts_as_present():
    out = ca.assemble(
        HEAD,
        [("Fixed", "- a"), ("Fixed", "- same words"), ("Added", "- same words\n- new\n\n  para")],
    )
    assert "### Fixed\n- a\n  and more\n- a\n- same words\n" in out
    assert out.count("- same words") == 2
    assert "- new\n\n  para\n" in out
    assert ca.split_bullets(["- x", "stray", "  orphan"]) == ["- x"]


def _repo(tmp_path, top="## [Unreleased]\n"):
    (tmp_path / "CHANGELOG.md").write_text(top + "\n## [1.0.0] - 2026-07-11\n- first\n")
    (tmp_path / "changelog.d").mkdir()
    (tmp_path / "changelog.d" / "x.md").write_text("section: Fixed\n- x\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "user.email", "t@example.test")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    _commit(tmp_path)
    return tmp_path


def test_a_fragment_that_cannot_be_placed_is_an_error(tmp_path, capsys):
    root = _repo(tmp_path, top="## [1.1.0] - 2026-07-12\n")
    before = (root / "CHANGELOG.md").read_text()
    assert ca.main([], root) == 1
    assert "not '## [Unreleased]'" in capsys.readouterr().out
    (root / "changelog.d" / "nested").mkdir()
    (root / "changelog.d" / "link.md").symlink_to("x.md")
    assert ca.main([], root) == 1
    out = capsys.readouterr().out
    assert "nested: not a plain file" in out and "link.md: not a plain file" in out
    assert (root / "CHANGELOG.md").read_text() == before
    assert (root / "changelog.d" / "x.md").exists()


def test_commit_refuses_edits_it_did_not_write(tmp_path, capsys):
    root = _repo(tmp_path)
    log = root / "CHANGELOG.md"
    log.write_text(log.read_text() + "hand edit\n")
    edited = log.read_text()
    assert ca.main(["--commit"], root) == 1
    assert "did not write" in capsys.readouterr().out
    assert log.read_text() == edited and (root / "changelog.d" / "x.md").exists()
    assert _git(root, "log", "--oneline").count("\n") == 1


def test_commit_takes_a_fragment_that_was_only_staged(tmp_path):
    root = _repo(tmp_path)
    (root / "changelog.d" / "y.md").write_text("section: Fixed\n- y\n")
    _git(root, "add", "changelog.d/y.md")
    assert ca.main(["--commit"], root) == 0
    assert _git(root, "status", "--porcelain") == ""
    assert "- x\n- y\n" in (root / "CHANGELOG.md").read_text()
