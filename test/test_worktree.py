"""One worktree + branch per agent (`--new --worktree`), `.worktreeinclude`, `worktree-clean`.

Real git, in throwaway repos under tmp_path; HOME and git config are isolated, no real home or
transcript is read.
"""

from __future__ import annotations

import dataclasses
import os
import re
import subprocess

import pytest

from cct import beneath, cli, hostload, worktree
from cct.config import Config
from cct.errors import CctError
from cct.resolve import SpawnArgs


@pytest.fixture(autouse=True)
def _git_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for k, v in {
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }.items():
        monkeypatch.setenv(k, v)


def git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "org" / "proj"
    r.mkdir(parents=True)
    git(r, "init", "-q", "-b", "main")
    (r / ".gitignore").write_text(".env*\nlocal/\n*.pem\n")
    (r / "a.txt").write_text("a")
    git(r, "add", ".")
    git(r, "commit", "-q", "-m", "init")
    return r


def cfg_for(tmp_path):
    return Config.from_env({"HOME": str(tmp_path / "home"), "CCT_DIR": str(tmp_path / "home/.cct")})


def test_create_copies_listed_ignored_files_not_secrets(repo, capsys):
    (repo / ".worktreeinclude").write_text(".env*\nlocal/\n*.pem\na.txt\n")
    (repo / ".env.example").write_text("K=")
    (repo / ".env").write_text("SECRET=1")
    (repo / "x.pem").write_text("k")
    (repo / "local").mkdir()
    (repo / "local" / "cfg.toml").write_text("c")
    (repo / "local" / "link").symlink_to(repo / "a.txt")
    path = worktree.create(str(repo), "dev1")
    assert path == str(repo.parent / "wt" / "dev1")
    assert git(path, "branch", "--show-current").strip() == "dev1"
    assert (repo.parent / "wt" / "dev1" / ".env.example").read_text() == "K="
    assert (repo.parent / "wt" / "dev1" / "local" / "cfg.toml").read_text() == "c"
    assert not (repo.parent / "wt" / "dev1" / ".env").exists()
    assert not (repo.parent / "wt" / "dev1" / "x.pem").exists()
    assert not (repo.parent / "wt" / "dev1" / "local" / "link").exists()
    err = capsys.readouterr().err
    assert "copied 2 file(s)" in err and ".env" in err and "x.pem" in err


def test_create_never_copies_through_a_link_the_branch_tracks(repo, tmp_path, capsys):
    """The branch is written by an agent: a link in it must not aim the copy at another file."""
    out = tmp_path / "outside"
    out.mkdir()
    (out / "victim").write_text("mine")
    git(repo, "checkout", "-q", "-b", "evil")
    (repo / "file.loc").symlink_to(out / "victim")
    (repo / "dangling.loc").symlink_to(out / "new")
    (repo / "dir").symlink_to(out)
    (repo / "inner").symlink_to("real")
    (repo / "real").mkdir()
    (repo / "real" / "kept.txt").write_text("k")
    (repo / "plain.loc").write_text("theirs")
    (repo / "flat").write_text("a file where the repo has a folder")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "links")
    git(repo, "checkout", "-q", "main")
    (repo / ".git" / "info" / "exclude").write_text("*.loc\n")
    (repo / ".worktreeinclude").write_text("*.loc\n")
    refused = ["dangling.loc", "dir/sub/x.loc", "dir/x.loc", "file.loc", "flat/x.loc",
               "inner/x.loc", "plain.loc"]  # fmt: skip
    for rel in (*refused, "real/ok.loc"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("from the repo")
    path = worktree.create(str(repo), "dev3", "evil")
    assert (out / "victim").read_text() == "mine"
    assert sorted(p.name for p in out.iterdir()) == ["victim"]  # nor a folder made behind a link
    wt = repo.parent / "wt" / "dev3"
    assert path == str(wt) and (wt / "plain.loc").read_text() == "theirs"
    assert (wt / "file.loc").is_symlink() and not (wt / "real" / "x.loc").exists()
    assert (wt / "real" / "ok.loc").read_text() == "from the repo"
    err = capsys.readouterr().err
    assert f"NOT copied (the branch has a file or a link there): {', '.join(refused)}\n" in err
    assert "copied 1 file(s)" in err


@pytest.mark.parametrize("swap", ["file", "folder"])
def test_an_include_swapped_for_a_link_is_not_followed(repo, tmp_path, monkeypatch, capsys, swap):
    """A live agent in the repo swaps the listed file (or its folder) for a link before the open."""
    out = tmp_path / "outside"
    out.mkdir()
    (out / "a.loc").write_text("the user's own file")
    (repo / ".git" / "info" / "exclude").write_text("*.loc\n")
    (repo / ".worktreeinclude").write_text("*.loc\n")
    (repo / "d").mkdir()
    (repo / "d" / "a.loc").write_text("listed")
    (repo / "z.loc").write_text("fine")
    (repo / "z.loc").chmod(0o640)
    os.utime(repo / "z.loc", (1000, 2000))
    real = beneath.open_file

    def swapped(anchor, rel, seen):
        if rel == "d/a.loc":
            if swap == "file":
                (repo / rel).unlink()
                (repo / rel).symlink_to(out / "a.loc")
            else:
                (repo / "d").rename(repo / "old")
                (repo / "d").symlink_to(out)
        return real(anchor, rel, seen)

    monkeypatch.setattr(beneath, "open_file", swapped)
    wt = repo.parent / "wt" / "dev4"
    assert worktree.create(str(repo), "dev4") == str(wt)
    assert not os.path.lexists(wt / "d")  # nothing made for it
    assert (wt / "z.loc").read_text() == "fine"  # the others are still copied, mode and time kept
    st = (wt / "z.loc").stat()
    assert (st.st_mode & 0o777, st.st_mtime) == (0o640, 2000)
    err = capsys.readouterr().err
    assert re.search(r"NOT copied \(.+\): d/a\.loc\n", err) and "copied 1 file(s)" in err


def test_the_callers_git_dir_does_not_aim_worktree_at_another_repo(repo, tmp_path, monkeypatch):
    """As in a git hook of repo `other`: the worktree and its branch belong to the repo at cwd."""
    other = tmp_path / "other"
    git(tmp_path, "init", "-q", "-b", "main", str(other))
    git(other, "commit", "-q", "--allow-empty", "-m", "other")
    before = git(other, "for-each-ref"), git(other, "worktree", "list")
    with monkeypatch.context() as mp:
        mp.setenv("GIT_DIR", str(other / ".git"))
        path = worktree.create(str(repo), "dev5")
    assert git(repo, "worktree", "list").count("dev5]") == 1
    assert git(path, "rev-parse", "HEAD") == git(repo, "rev-parse", "HEAD")
    assert (git(other, "for-each-ref"), git(other, "worktree", "list")) == before


def test_create_without_include_file_and_with_base(repo, capsys):
    (repo / "b.txt").write_text("b")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-q", "-m", "b")
    path = worktree.create(str(repo), "dev2", "HEAD~1")
    assert not os.path.exists(os.path.join(path, "b.txt"))
    assert "copied" not in capsys.readouterr().err


def test_create_refusals(repo, tmp_path):
    with pytest.raises(CctError, match="needs a git repository"):
        worktree.create(str(tmp_path / "home"), "dev3")
    worktree.create(str(repo), "dev3")
    with pytest.raises(CctError, match="already exists"):
        worktree.create(str(repo), "dev3")
    with pytest.raises(CctError, match="git worktree add failed"):
        worktree.create(str(repo), "dev4", "no-such-ref")


@pytest.mark.parametrize(
    ("rel", "secret"),
    [
        (".env", True),
        ("sub/.env.local", True),
        (".env.example", False),
        ("k.PEM", True),
        ("my_token.txt", True),
        ("settings.local.json", False),
    ],
)
def test_is_secret(rel, secret):
    assert worktree._is_secret(rel) is secret


def test_clean_refusals_and_move(repo, tmp_path):
    with pytest.raises(CctError, match="no worktree on branch"):
        worktree.clean(str(repo), "dev5")
    path = worktree.create(str(repo), "dev5")
    with pytest.raises(CctError, match="is live"):
        worktree.clean(str(repo), "dev5", live=True)
    open(os.path.join(path, "new.txt"), "w").write("n")
    with pytest.raises(CctError, match="uncommitted work"):
        worktree.clean(str(repo), "dev5")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "work")
    with pytest.raises(CctError, match="not merged"):
        worktree.clean(str(repo), "dev5")
    git(repo, "merge", "-q", "dev5")
    moved = worktree.clean(str(repo), "dev5")
    assert moved.startswith(str(repo.parent / "wt" / ".merged" / "dev5-"))
    assert os.path.isfile(os.path.join(moved, "new.txt"))
    assert not os.path.exists(path)
    assert "dev5" in git(repo, "branch")  # the branch is kept


def test_clean_move_failure(repo, tmp_path, monkeypatch):
    worktree.create(str(repo), "dev6")
    monkeypatch.setattr(worktree.time, "strftime", lambda _f: "T")
    os.makedirs(repo.parent / "wt" / ".merged")
    (repo.parent / "wt" / ".merged" / "dev6-T").write_text("in the way")
    with pytest.raises(CctError, match="move failed"):
        worktree.clean(str(repo), "dev6")


def test_parse_and_apply_worktree(repo, monkeypatch):
    sa = cli.parse_spawn_args(["dev7", "--new", "--worktree", "--base", "main", "--cwd", str(repo)])
    assert sa.worktree and sa.base == "main"
    cli._apply_worktree(sa)
    assert sa.cwd == str(repo.parent / "wt" / "dev7") and not sa.worktree
    assert sa.host == cli.HOST_HERE
    cli._apply_worktree(SpawnArgs())  # not asked for: nothing happens
    with pytest.raises(CctError, match="--base only goes with --worktree"):
        cli._apply_worktree(SpawnArgs(base="main"))
    for bad in (
        SpawnArgs(positionals=["a"], worktree=True),
        SpawnArgs(positionals=["a", "b"], worktree=True, force_new=True),
        SpawnArgs(positionals=["a"], worktree=True, force_new=True, host="box"),
    ):
        with pytest.raises(CctError, match="usage: cct <name> --new --worktree"):
            cli._apply_worktree(bad)
    dry = SpawnArgs(positionals=["a"], worktree=True, force_new=True, would_accept=True)
    cli._apply_worktree(dry)  # --would-accept spawns nothing, so it makes nothing
    assert dry.cwd == ""
    monkeypatch.chdir(repo)
    here = SpawnArgs(positionals=["dev8"], worktree=True, force_new=True)
    cli._apply_worktree(here)  # no --cwd: the repo the caller stands in
    assert here.cwd == str(repo.parent / "wt" / "dev8")


def test_cmd_worktree_clean(repo, tmp_path, monkeypatch, capsys):
    cfg = cfg_for(tmp_path)
    with pytest.raises(CctError, match="usage: cct worktree-clean"):
        cli.cmd_worktree_clean(cfg, [])
    with pytest.raises(CctError, match="usage: cct worktree-clean"):
        cli.cmd_worktree_clean(cfg, ["--base"])
    worktree.create(str(repo), "dev9")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli.World, "has_live", lambda _self, _n: False)
    assert cli.cmd_worktree_clean(cfg, ["dev9", "--base", "main", "--cwd", str(repo)]) == 0
    assert "moved the worktree of 'dev9'" in capsys.readouterr().out
    worktree.create(str(repo), "dev10")
    assert cli.cmd_worktree_clean(cfg, ["dev10"]) == 0  # no --cwd: the repo we stand in


def test_cmd_spawn_applies_the_worktree_first(tmp_path, monkeypatch):
    seen = []

    class Stop(Exception):
        pass

    def record(sa):
        seen.append(sa.worktree)
        raise Stop

    monkeypatch.setattr(cli, "_apply_worktree", record)
    with pytest.raises(Stop):
        cli.cmd_spawn(cfg_for(tmp_path), ["dev8", "--new", "--worktree"])
    assert seen == [True]


def test_a_worktree_spawn_stays_on_this_host(repo, iso, monkeypatch):
    """Neither CCT_SPAWN_HOST nor `--host auto` starts the agent away from its worktree."""

    class Stop(Exception):
        pass

    def here(*_a, **_k):
        raise Stop

    def away(*_a, **_k):
        raise AssertionError("another host was asked")

    cfg = dataclasses.replace(iso.cfg, spawn_host="box")
    monkeypatch.setattr(cli, "_spawn_remote", away)
    monkeypatch.setattr(hostload, "pick", away)
    monkeypatch.setattr(cli, "_spawn_one", here)
    argv = [iso.name("w1"), "--new", "--detach", "--worktree", "--cwd", str(repo)]
    with pytest.raises(CctError, match="local, new agent"):
        cli.cmd_spawn(cfg, [*argv, "--host", "auto"])
    assert not (repo.parent / "wt" / iso.name("w1")).exists()  # refused before anything was made
    with pytest.raises(Stop):
        cli.cmd_spawn(cfg, argv)
    assert (repo.parent / "wt" / iso.name("w1")).is_dir()
    with pytest.raises(AssertionError, match="another host was asked"):  # the default does route
        cli.cmd_spawn(cfg, [iso.name("w2"), "--new", "--detach", "--cwd", str(repo)])
