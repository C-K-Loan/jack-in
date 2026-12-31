"""cct's own git calls run nothing a repo's config, attributes or hooks name (real git, no fakes).

`_plant` arms every knob it can with a command that appends its name to a marker file. Each test
first shows that plain git DOES set markers off in that repo, so an empty file means something.
"""

from __future__ import annotations

import ast
import os
import pathlib
import subprocess

import pytest

from cct import gitsafe, inbound, prverb, version, worktree
from cct import move as M
from cct.config import Config

WHO = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")


@pytest.fixture(autouse=True)
def _own_git_world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    # a caller's GIT_DIR or GIT_CONFIG_* would point git elsewhere: clear them all; plant one
    # first so the clearing runs on every host, also one whose environment has none
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "not-this-repo"))
    for k in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("TMPDIR", str(tmp_path))


def _git(cwd, *a, check=True):
    return subprocess.run(
        ["git", *WHO, "-C", str(cwd), *a], capture_output=True, text=True, check=check
    ).stdout.strip()


def _repo(path, origin=None):
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("a\n")
    (path / ".gitattributes").write_text("*.txt filter=x=y diff=evil merge=evil\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "one")
    if origin:
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        _git(path, "remote", "add", "origin", str(origin))
        _git(path, "push", "-q", "-u", "origin", "main")
    return path


def _plant(repo, marker):
    """Arm the repo: each command appends its own name to `marker`."""

    def cmd(name, then="cat"):
        return f"echo {name} >> {marker}; {then}"

    gitdir = _git(repo, "rev-parse", "--absolute-git-dir")
    conf = {
        "core.fsmonitor": cmd("fsmonitor", "false"),
        "core.sshCommand": cmd("sshCommand", "false"),
        "core.gitProxy": cmd("gitProxy", "false"),
        "core.askPass": cmd("askPass", "false"),
        "core.alternateRefsCommand": cmd("alternateRefs", "true"),
        "core.pager": cmd("pager"),
        "core.editor": cmd("editor", "true"),
        "credential.helper": "!" + cmd("credential", "true"),
        "diff.external": cmd("diffExternal", "true"),
        "diff.evil.textconv": cmd("textconv", "true"),
        "merge.evil.driver": cmd("mergeDriver", "true"),
        "gpg.program": cmd("gpg", "false"),
        "log.showSignature": "true",
        "remote.origin.uploadpack": cmd("uploadpack", "git-upload-pack"),
        "protocol.ext.allow": "always",
        "core.hooksPath": f"{gitdir}/evil-hooks",
        "filter.x=y.clean": cmd("clean"),
        "filter.x=y.smudge": cmd("smudge"),
        "filter.x=y.required": "true",
    }
    included = os.path.join(gitdir, "included")
    for k, v in conf.items():
        _git(repo, "config", k, v)
    _git(repo, "config", "--file", included, "filter.inc.clean", cmd("includedClean"))
    _git(repo, "config", "include.path", included)
    os.makedirs(os.path.join(gitdir, "info"), exist_ok=True)
    with open(os.path.join(gitdir, "info", "attributes"), "w") as fh:
        fh.write("*.dat filter=inc\n")
    for d in ("hooks", "evil-hooks"):
        os.makedirs(os.path.join(gitdir, d), exist_ok=True)
        for h in ("post-checkout", "post-merge", "reference-transaction", "post-index-change"):
            path = os.path.join(gitdir, d, h)
            with open(path, "w") as fh:
                fh.write(f"#!/bin/sh\necho hook-{h} >> {marker}\n")
            os.chmod(path, 0o755)


def _touch(repo, name="a.txt"):
    """Same content, new mtime: git has to run the clean filter to compare it."""
    os.utime(repo / name, (1, 1))


def _fired(marker):
    got = set(marker.read_text().split()) if marker.exists() else set()
    marker.unlink(missing_ok=True)
    return got


@pytest.fixture
def armed(tmp_path):
    repo, marker = _repo(tmp_path / "r", tmp_path / "o.git"), tmp_path / "marker"
    _plant(repo, marker)
    _touch(repo)
    _git(repo, "status", "--porcelain", check=False)
    assert {"clean", "fsmonitor"} <= _fired(marker)  # the traps work
    _touch(repo)
    return repo, marker


@pytest.fixture
def local_sh(monkeypatch):
    def sh(cfg, host, script, timeout=120):
        return subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)

    monkeypatch.setattr(M, "_sh", sh)


def test_every_local_git_call_of_move_and_inbound_runs_nothing(armed, tmp_path):
    repo, marker = armed
    d = str(repo)
    head = _git(repo, "rev-parse", "HEAD")
    _fired(marker)
    _touch(repo)
    assert M._git_head(d) == head
    assert M._git_dirty(d) == []
    assert M._git_transfer(d) == {"url": str(tmp_path / "o.git"), "branch": "main", "head": head}
    assert M._tracked_kept(d) == ()
    assert M._git_stays_warnings(d) == []
    assert M._linked_worktrees(d) == []
    assert inbound._local_root(d, "/") == d
    (repo / "new.dat").write_text("x")
    (repo / "a.txt").write_text("changed\n")
    assert sorted(M._git_dirty(d)) == [" M a.txt", "?? new.dat"]
    assert _fired(marker) == set()
    assert not list(tmp_path.glob("cct-git-*"))  # the shadow is gone again


def test_target_probe_runs_nothing(armed, local_sh):
    repo, marker = armed
    got = M._probe_target_cwd(None, "h", str(repo))
    assert (got["git"], got["dirty"]) == (True, 0)
    (repo / "a.txt").write_text("changed\n")
    assert M._probe_target_cwd(None, "h", str(repo))["dirty"] == 1
    assert _fired(marker) == set()


def test_target_fetch_checkout_and_merge_run_nothing(armed, tmp_path, local_sh):
    repo, marker = armed
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(tmp_path / "o.git"), str(other))
    (other / "a.txt").write_text("two\n")
    _git(other, "commit", "-q", "-am", "two")
    _git(other, "push", "-q", "origin", "main")
    _git(other, "checkout", "-q", "-b", "feat")
    (other / "a.txt").write_text("three\n")
    _git(other, "commit", "-q", "-am", "three")
    _git(other, "push", "-q", "origin", "feat")
    for branch, text in (("main", "two\n"), ("feat", "three\n")):
        g = {
            "url": str(tmp_path / "o.git"),
            "branch": branch,
            "head": _git(other, "rev-parse", branch),
        }
        assert M._git_clone(None, "h", {"git": g, "tcwd": str(repo)}) is True
        assert (repo / "a.txt").read_text() == text
        assert _fired(marker) == set()
    # the branch the checkout made has its upstream in the repo's real config
    assert _git(repo, "config", "branch.feat.merge") == "refs/heads/feat"
    assert _git(repo, "config", "branch.feat.remote") == "origin"


def test_target_fetch_over_ssh_uses_the_hosts_ssh_not_the_repos(armed, tmp_path, local_sh):
    repo, marker = armed
    hosts = tmp_path / "host-ssh"
    _git(repo, "config", "--global", "core.sshCommand", f"echo >> {hosts}; false")
    _git(repo, "config", "remote.origin.url", "ssh://git@host.invalid/o/r")
    _git(repo, "fetch", check=False)
    assert "sshCommand" in _fired(marker) and not hosts.exists()
    g = {"url": "x", "branch": "main", "head": "f" * 40}
    assert M._git_clone(None, "h", {"git": g, "tcwd": str(repo)}) is False
    assert _fired(marker) == set() and hosts.exists()


def test_ext_urls_and_dashed_names_never_run_on_the_target(armed, tmp_path, local_sh):
    repo, marker = armed
    script = tmp_path / "ext.sh"  # ext:: splits on spaces and knows no shell quotes
    script.write_text(f"echo ext >> {marker}\n")
    ext = f"ext::sh {script}"
    _git(repo, "config", "remote.origin.url", ext)
    _git(repo, "fetch", check=False)
    assert "ext" in _fired(marker)
    g = {"url": ext, "branch": "main", "head": "f" * 40}
    assert M._git_clone(None, "h", {"git": g, "tcwd": str(repo)}) is False  # existing checkout
    assert M._git_clone(None, "h", {"git": g, "tcwd": str(tmp_path / "t")}) is False  # fresh clone
    _touch(repo)
    _git(repo, "config", "remote.origin.url", f"--upload-pack=echo opt >> {marker}")
    _fired(marker)
    assert M._git_transfer(str(repo)) is None
    assert _fired(marker) == set()


def test_worktree_move_repair_and_prune_run_nothing(armed, tmp_path, local_sh):
    repo, marker = armed
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    _fired(marker)
    assert M._linked_worktrees(str(repo)) == [str(wt)]
    M._move_aside(None, "h", {"tcwd": str(wt), "aside": str(tmp_path / "wt2")})
    M._move_aside(None, "h", {"tcwd": str(repo), "aside": str(tmp_path / "r2")})
    prune = f"{M._GIT} -C {tmp_path / 'r2'} worktree prune"
    assert M._sh(None, "h", prune).returncode == 0
    assert _fired(marker) == set()
    moved = tmp_path / "wt2"
    _touch(moved)
    assert M._git_dirty(str(moved)) == []  # a linked worktree works under the shadow too
    assert M._probe_target_cwd(None, "h", str(moved))["dirty"] == 0
    assert _fired(marker) == set()


def test_a_worktree_per_agent_runs_nothing(armed, tmp_path):
    repo, marker = armed
    (repo / ".git/info/exclude").write_text("*.loc\n")
    (repo / ".worktreeinclude").write_text("*.loc\n")
    (repo / "x.loc").write_text("x")
    _fired(marker)
    path = worktree.create(str(repo), "side")  # the repo's FIRST worktree
    assert _fired(marker) == set()
    assert (tmp_path / "wt/side/a.txt").read_text() == "a\n"
    assert (tmp_path / "wt/side/x.loc").read_text() == "x"
    assert worktree._find(str(repo), "side") == path
    assert worktree._find(str(repo), "main") == ""  # the main checkout is never a hit
    _touch(tmp_path / "wt/side")
    moved = worktree.clean(str(repo), "side")
    assert _fired(marker) == set()
    assert os.path.isfile(os.path.join(moved, "a.txt"))
    assert not list(tmp_path.glob("cct-git-*"))


def test_a_submodules_config_runs_nothing_and_its_changes_still_count(tmp_path, local_sh):
    lib, top, marker = _repo(tmp_path / "lib"), _repo(tmp_path / "top"), tmp_path / "marker"
    _git(top, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "sub")
    _git(top, "commit", "-q", "-m", "sub")
    sub = top / "sub"
    _plant(sub, marker)
    _touch(sub)
    _git(top, "status", "--porcelain", check=False)
    assert "clean" in _fired(marker)
    _touch(sub)
    assert gitsafe.dirty(str(top)) == []
    assert M._probe_target_cwd(None, "h", str(top))["dirty"] == 0
    with gitsafe.shadow(str(top)) as env:  # a git that a child such as gh starts
        subprocess.run(["git", "status"], cwd=top, env=env, check=True, capture_output=True)
    assert gitsafe.dirty(str(top), 0) == [" M sub"]  # too deep to look: counts as changed
    (sub / "a.txt").write_text("work\n")
    assert gitsafe.dirty(str(top)) == [" M sub"]
    assert M._probe_target_cwd(None, "h", str(top))["dirty"] == 1
    assert _fired(marker) == set()


def test_cct_pr_and_the_git_that_gh_starts_run_nothing(armed, tmp_path, monkeypatch):
    repo, marker = armed
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\ngit status --porcelain && git log -1 >/dev/null && git remote get-url origin "
        f"> {tmp_path}/seen\necho https://github.com/acme/widgets/pull/12\n"
    )
    gh.chmod(0o755)
    body = tmp_path / "body.md"
    body.write_text("why\n")
    monkeypatch.chdir(repo)
    cfg = Config.from_env(
        {"HOME": str(tmp_path / "home"), "CCT_DIR": str(tmp_path / "cct"), "CCT_GH": str(gh)}
    )
    assert prverb.open_pr(cfg, body_file=str(body)).endswith("/pull/12")
    assert (tmp_path / "seen").read_text().strip() == str(tmp_path / "o.git")
    assert _fired(marker) == set()


def test_only_inert_values_reach_the_shadow_config(armed):
    repo, _ = armed
    odd = 'we"ird\\na me'
    _git(repo, "config", f"branch.{odd}.merge", 'v"1\\\n[core]\n\tsshCommand = evil')
    with open(repo / ".git" / "config", "a") as fh:
        fh.write("[core]\n\tignorecase\n")  # a key without a value means true
    _git(repo, "config", "extensions.worktreeConfig", "true")
    _git(repo, "config", "--worktree", "core.sparseCheckout", "false")
    with gitsafe.shadow(str(repo)) as env:
        path = os.path.join(env["GIT_COMMON_DIR"], "config")
        raw = subprocess.run(
            ["git", "config", "--file", path, "--list", "-z"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    got = dict(item.split("\n", 1) for item in raw.split("\0") if item)
    assert got.pop(f"branch.{odd}.merge") == 'v"1\\\n[core]\n\tsshCommand = evil'
    assert got["core.ignorecase"] == "true" and got["core.sparsecheckout"] == "false"
    fixed = {
        "core.bare": "false", "core.fsmonitor": "false", "core.hookspath": "/dev/null",
        "protocol.ext.allow": "never", "submodule.recurse": "false",
        "fetch.recursesubmodules": "false", "gc.auto": "0", "maintenance.auto": "false",
    }  # fmt: skip
    assert {k: got.pop(k) for k in fixed} == fixed
    assert all(gitsafe.INERT.fullmatch(k) for k in got)


def test_no_repo_or_no_git_is_a_failure_not_a_plain_git(tmp_path, monkeypatch):
    assert gitsafe.run(str(tmp_path), "status").returncode == 128
    assert gitsafe.dirty(str(tmp_path)) is None
    monkeypatch.setenv("PATH", str(tmp_path))
    with gitsafe.shadow(str(tmp_path)) as env:
        assert env is None


# ── the caller's GIT_* variables ─────────────────────────────────────────────

ELSEWHERE = {  # ways the environment points git at repo {b}
    "dir": {"GIT_DIR": "{b}/.git"},
    "dir+tree": {"GIT_DIR": "{b}/.git", "GIT_WORK_TREE": "{b}"},
    "tree": {"GIT_WORK_TREE": "{b}"},
    "index": {"GIT_INDEX_FILE": "{b}/.git/index"},
    "objects": {"GIT_OBJECT_DIRECTORY": "{b}/.git/objects"},
    "parameters": {"GIT_CONFIG_PARAMETERS": "'core.worktree={b}'"},
    "count": {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.worktree",
        "GIT_CONFIG_VALUE_0": "{b}",
    },
}


@pytest.fixture(params=sorted(ELSEWHERE))
def two(request, tmp_path, monkeypatch):
    """(a, a's first commit, b, a call that points the environment at b): two clean repos, two
    commits each, with an origin."""
    repos = {}
    for name in "ab":
        repo = _repo(tmp_path / name, tmp_path / f"{name}.git")
        (repo / f"{name}-only").write_text("x")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", f"two-{name}")
        _git(repo, "push", "-q")
        repos[name] = repo

    def point():
        for k, v in ELSEWHERE[request.param].items():
            monkeypatch.setenv(k, v.replace("{b}", str(repos["b"])))

    return repos["a"], _git(repos["a"], "rev-parse", "HEAD~1"), repos["b"], point


def _state(repo):
    """What git says of `repo` when nothing points it elsewhere."""

    def out(*a):
        return subprocess.run(
            ["git", "-C", str(repo), *a],
            env=gitsafe.clean_env(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    return out("rev-parse", "HEAD"), out("status", "--porcelain"), out("worktree", "list")


def test_run_acts_on_the_named_repo_whatever_the_environment_says(two):
    a, first, b, point = two
    (b / "a.txt").write_text("unsaved work in b\n")
    before = _state(b)
    point()
    assert gitsafe.run(str(a), "log", "-1", "--format=%s").stdout == "two-a\n"
    assert "a-only" in gitsafe.run(str(a), "ls-files").stdout.split()
    assert gitsafe.dirty(str(a)) == []
    assert gitsafe.run(str(a), "reset", "-q", "--hard", first).returncode == 0
    assert not (a / "a-only").exists() and _state(a)[0].strip() == first
    assert _state(b) == before and (b / "a.txt").read_text() == "unsaved work in b\n"


def test_a_new_worktree_of_a_leaves_what_is_staged_in_b(two, tmp_path):
    """`worktree add --no-checkout`, then `reset --hard` under the shadow: with GIT_DIR naming b
    the reset ran on b (its staged work was gone) and put b's files on a's new branch."""
    a, _, b, point = two
    (b / "staged.txt").write_text("only staged\n")
    _git(b, "add", "staged.txt")
    before, wt = _state(b), tmp_path / "wt"
    point()
    subprocess.run(
        ["git", *gitsafe.GIT_SAFE, "-C", str(a), "worktree", "add", "--no-checkout"]
        + ["-b", "side", str(wt), "HEAD"],
        env=gitsafe.clean_env(),
        capture_output=True,
        check=True,
    )
    assert gitsafe.run(str(wt), "reset", "-q", "--hard").returncode == 0
    assert (wt / "a-only").exists() and not (wt / "b-only").exists()
    assert _state(wt)[:2] == (_state(a)[0], "")
    assert _state(b) == before and before[1] == "A  staged.txt\n"
    assert (b / "staged.txt").read_text() == "only staged\n"


def test_the_other_local_git_calls_act_on_the_named_repo(two, monkeypatch):
    a, _, _, point = two
    head, short = _git(a, "rev-parse", "HEAD"), _git(a, "rev-parse", "--short", "HEAD")
    monkeypatch.chdir(a)
    point()
    assert M._git_head(str(a)) == head
    assert M._git_transfer(str(a))["url"] == f"{a}.git"
    assert prverb._git("rev-parse", "HEAD") == head
    assert inbound._local_root(str(a), "/") == str(a)
    assert version._commit(str(a)) == short


def test_the_target_scripts_act_on_the_named_repo(two, tmp_path, local_sh):
    a, first, b, point = two
    head, before = _git(a, "rev-parse", "HEAD"), _state(b)
    _git(a, "reset", "-q", "--hard", first)
    _git(a, "worktree", "add", "-q", "-b", "side", str(tmp_path / "wt"))
    point()
    got = M._probe_target_cwd(None, "h", str(a))
    assert (got["git"], got["head"], got["dirty"]) == (True, first, 0)
    g = {"url": f"{a}.git", "branch": "main", "head": head}
    assert M._git_clone(None, "h", {"git": g, "tcwd": str(a)}) is True  # fast-forwards a
    assert M._git_clone(None, "h", {"git": g, "tcwd": str(tmp_path / "new")}) is True
    M._move_aside(None, "h", {"tcwd": str(tmp_path / "wt"), "aside": str(tmp_path / "wt2")})
    assert _state(a)[0].strip() == head == _state(tmp_path / "new")[0].strip()
    assert str(tmp_path / "wt2") in _state(a)[2]  # git moved the worktree, not a plain mv
    # a main repo is renamed, and its worktree has to find it at the new place
    M._move_aside(None, "h", {"tcwd": str(a), "aside": str(tmp_path / "a2")})
    assert _state(tmp_path / "wt2")[0].strip() == first
    assert _state(b) == before


def test_gh_gets_no_git_variable_but_the_repos_own(tmp_path, monkeypatch):
    gh = tmp_path / "gh"
    gh.write_text(f"#!/bin/sh\nenv | grep ^GIT_ > {tmp_path}/seen\n")
    gh.chmod(0o755)
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_GH": str(gh)})
    monkeypatch.setenv("GIT_WORK_TREE", "/elsewhere")
    monkeypatch.chdir(tmp_path)  # no repo here
    assert prverb._Gh(cfg).run([], 10)[0]
    assert (tmp_path / "seen").read_text() == "GIT_DIR=/dev/null\n"


def test_a_git_variable_reaches_git_only_as_an_argument(tmp_path, monkeypatch):
    repo = str(_repo(tmp_path / "r"))
    for k in ("NAME", "EMAIL"):
        monkeypatch.setenv(f"GIT_AUTHOR_{k}", "ambient")
    named = {"GIT_AUTHOR_NAME": "given", "GIT_AUTHOR_EMAIL": "given@example.invalid"}
    ident = gitsafe.run(repo, "var", "GIT_AUTHOR_IDENT", env=named).stdout
    assert ident.startswith("given <given@example.invalid>")
    assert "ambient" not in gitsafe.run(repo, "var", "GIT_AUTHOR_IDENT").stdout


def test_every_git_started_in_cct_names_its_environment():
    """A subprocess call with a literal `git` argv and no env= inherits the caller's GIT_*."""
    seen, bare = 0, []
    for path in sorted(pathlib.Path(gitsafe.__file__).parent.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            argv = node.args[0] if isinstance(node, ast.Call) and node.args else None
            if (
                isinstance(argv, ast.List)
                and argv.elts
                and getattr(argv.elts[0], "value", None) == "git"
                and ast.unparse(node.func).startswith("subprocess.")
            ):
                seen += 1
                bare += [path.name] * ("env" not in {k.arg for k in node.keywords})
    assert seen >= 3 and bare == []
