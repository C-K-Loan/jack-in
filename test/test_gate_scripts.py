"""The gate runner's remote scripts and prepush's stamp, run for real against throwaway directories.

gate.sh is never run here: its two heredocs (PREP, LEG) are cut out and fed to bash with HOME and
GATE_TMP under tmp_path, so no real gate clone, lock or /tmp sandbox is in reach.
"""

import os
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GATE_SH = (REPO / "_scripts" / "gate.sh").read_text()


def _heredoc(tag):
    return GATE_SH.split(f"cat <<'{tag}'\n", 1)[1].split(f"\n{tag}\n", 1)[0]


def _env(home, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "MAKE", "MFLAGS"))}
    ident = {f"GIT_{k}_{f}": "t@t" for k in ("AUTHOR", "COMMITTER") for f in ("NAME", "EMAIL")}
    return {**env, **ident, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1", **extra}


def _dirs(tmp_path):
    home, tmp = tmp_path / "home", tmp_path / "t"
    libs = home / ".cct-gate" / "pylibs"
    libs.mkdir(parents=True)
    tmp.mkdir()
    (libs / ".pinhash").write_text("h")
    return home, tmp


def _prep(home, tmp, runtag, **extra):
    env = _env(home, GATE_TMP=str(tmp), SHA="a" * 40, PINS="x==1", PINHASH="h", NWORK="0")
    env.update(FORCE_LOAD="1", RUNTAG=runtag, REAP_MIN_AGE="60", LOCK_STALE_SECS="1800", **extra)
    return subprocess.Popen(
        ["bash", "-c", _heredoc("PREP")],
        cwd=home,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _finish(proc):
    out = proc.communicate(timeout=60)[0]
    return proc.returncode, out


def _old(path):
    os.utime(path, (1, 1), follow_symlinks=False)


def test_reaper_removes_only_sandboxes_it_validated(tmp_path):
    home, tmp = _dirs(tmp_path)
    (home / "Documents").mkdir()
    (home / "Documents" / "keep").write_text("k")
    stale = tmp / "cctt-sandbox-abc123-x_1"
    young = tmp / "cctt-sandbox-young"
    spaced = tmp / "cctt-sandbox-x Documents"  # unquoted, this deleted ~/Documents
    newline = tmp / "cctt-sandbox-y\nDocuments"
    outside = tmp_path / "elsewhere"
    link = tmp / "cctt-sandbox-link"
    for d in (stale, young, spaced, newline, outside):
        d.mkdir()
        (d / "f").write_text("f")
    link.symlink_to(outside)
    for p in (stale, spaced, newline, outside, link):
        _old(p)
    canary = home / "Agent-cct-test" / ".x07-canary-1"
    canary.parent.mkdir()
    canary.write_text("c")
    rc, out = _finish(_prep(home, tmp, "r.1"))
    assert rc == 0, out
    assert not stale.exists() and not canary.exists() and "removed=1 " in out
    for kept in (young, spaced, newline, outside, home / "Documents"):
        assert len(list(kept.iterdir())) == 1, kept
    assert link.is_symlink()


def test_runner_lock_admits_exactly_one_of_many_starting_together(tmp_path):
    home, tmp = _dirs(tmp_path)
    procs = [_prep(home, tmp, f"r.{n}") for n in range(6)]
    results = [_finish(p) for p in procs]
    assert sorted(rc for rc, _ in results) == [0, 2, 2, 2, 2, 2], results
    assert len(list((home / ".cct-gate" / "active").iterdir())) == 1


def test_runner_lock_blocks_on_a_renewed_marker_and_removes_an_abandoned_one(tmp_path):
    home, tmp = _dirs(tmp_path)
    marker = home / ".cct-gate" / "active" / "old.1"
    marker.parent.mkdir()
    marker.write_text("sha=x\n")
    rc, out = _finish(_prep(home, tmp, "r.1"))
    assert rc == 2 and "already active" in out
    _old(marker)
    rc, out = _finish(_prep(home, tmp, "r.2"))
    assert rc == 0, out
    assert not marker.exists()


def test_a_bumped_pin_replaces_the_old_tooling(tmp_path):
    home, tmp = _dirs(tmp_path)
    fake = tmp_path / "bin" / "python3"  # stands in for pip: creates the --target dir
    fake.parent.mkdir()
    fake.write_text(
        '#!/bin/sh\nfor a; do case "$a" in --target=*) mkdir -p "${a#*=}";; esac; done\n'
    )
    fake.chmod(0o755)
    path = f"{fake.parent}:{os.environ['PATH']}"
    libs = home / ".cct-gate" / "pylibs"
    (libs / ".pinhash").write_text("stale")
    (libs / "old.py").write_text("")
    proc = _prep(home, tmp, "r.1", PATH=path)
    rc, out = _finish(proc)
    assert rc == 0, out
    assert (libs / ".pinhash").read_text() == "h" and not (libs / "old.py").exists()


def _git(cwd, env, *args):
    r = subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True)
    return r.stdout.strip()


def _commit(repo, env, files):
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-qm", "x")
    return _git(repo, env, "rev-parse", "HEAD")


def _leg(tmp_path, leg, base_files, change=None, **extra):
    """One LEG heredoc over a throwaway mirror; python3 is a fake that logs its argv."""
    home, tmp = _dirs(tmp_path)
    env = _env(home)
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, env, "init", "-q")
    base = _commit(repo, env, base_files)
    for name in change or ():
        (repo / name).unlink()
    sha = _commit(repo, env, {"marker.txt": "2"})
    mirror = home / ".cct-gate" / "repo.git"
    _git(tmp_path, env, "init", "-q", "--bare", str(mirror))
    _git(repo, env, "push", "-q", str(mirror), f"{sha}:refs/heads/gate/{sha}")
    fake = home / ".cct-gate" / "pylibs" / "bin" / "python3"
    fake.parent.mkdir()
    fake.write_text(
        '#!/bin/sh\nfor a; do printf "[%s]" "$a"; done >> "$ARGLOG"; echo >> "$ARGLOG"\n'
    )
    fake.chmod(0o755)
    env.update(GATE_TMP=str(tmp), SHA=sha, BASE=base, LEG=leg, NWORK="1", KEEP="0", FLAKEN="1")
    env.update(FLAKEWORKERS="1", MUTMODE="none", RUNTAG="r.1", ARGLOG=str(tmp_path / "args"))
    env.update(extra)
    r = subprocess.run(
        ["bash", "-c", _heredoc("LEG")],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    args = tmp_path / "args"
    return r, args.read_text() if args.exists() else ""


TESTS = {"test/test_gone.py": "a\n", "test/test_stays.py": "b\n" * 9}


def test_flake_leg_skips_a_deleted_test_file(tmp_path):
    r, args = _leg(tmp_path, "flake", TESTS, change=["test/test_gone.py"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "NOTHING MEASURED" in r.stdout and "[pytest]" not in args


QUARANTINE = """# comment

test/test_a.py::test_p[two words]   # 2026-01-01 owner why [x]
test/test_a.py::test_q[it's $HOME # 1]  # no date here
  test/test_a.py::test_r
"""
IDS = [
    "test/test_a.py::test_p[two words]",
    "test/test_a.py::test_q[it's $HOME # 1]",
    "test/test_a.py::test_r",
]


def test_flake_leg_deselects_whole_quarantine_lines(tmp_path):
    r, args = _leg(tmp_path, "flakefull", {"test/quarantine.txt": QUARANTINE})
    assert r.returncode == 0, r.stdout + r.stderr
    run = [line for line in args.splitlines() if "[pytest]" in line][0]
    assert "".join(f"[--deselect][{i}]" for i in IDS) in run


def test_suite_leg_passes_whole_ids_through_make_and_renews_the_lease(tmp_path):
    marker = tmp_path / "home" / ".cct-gate" / "active" / "r.1"
    makefile = (
        f".PHONY: test\ntest:\n\t@touch -d @1 {marker}\n"
        f"\t@timeout 30 sh -c 'until [ -n \"$$(find {marker} -mmin -5)\" ]; do sleep 0.05; done'\n"
        '\t@printf "%s\\n" $(PYTEST_EXTRA) > "$$ARGLOG.make"\n'
    )
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    files = {"test/quarantine.txt": QUARANTINE, "Makefile": makefile}
    r, _ = _leg(tmp_path, "suite", files, GATE_BEAT_SECS="0.05")
    assert r.returncode == 0, r.stdout + r.stderr
    made = (tmp_path / "args.make").read_text().splitlines()
    assert made == [x for i in IDS for x in ("--deselect", i)]


def test_dash_cov_dir_is_fixed_for_one_make_run(tmp_path):
    shutil.copy(REPO / "Makefile", tmp_path / "Makefile")
    # two separate recipes, over a second apart: a recursive variable gives two folders
    (tmp_path / "probe.mk").write_text(
        "include Makefile\nfirst:\n\t@echo $(DASH_COV_DIR)\n\t@sleep 1.1\n"
        "second: first\n\t@echo $(DASH_COV_DIR)\n"
    )
    out = subprocess.run(
        ["make", "-s", "--no-print-directory", "-f", "probe.mk", "second"],
        cwd=tmp_path,
        env=_env(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert len(out) == 2 and out[0] == out[1]


FAKE_PY = """#!/bin/sh
case "$*" in
  "-c "*) echo 3.10 ;;
  "-m pytest"*) eval "$DURING" ;;
esac
"""


def _prepush(tmp_path, during=":", untracked=None):
    """prepush.sh over a throwaway repo; every tool is a stub and DURING runs as the 'tests'."""
    home, repo, bindir = tmp_path / "home", tmp_path / "r", tmp_path / "bin"
    for d in (home, repo, bindir):
        d.mkdir()
    for name, text in (("python3", FAKE_PY), ("ruff", "#!/bin/sh\n"), ("mypy", "#!/bin/sh\n")):
        (bindir / name).write_text(text)
        (bindir / name).chmod(0o755)
    (bindir / "dmypy").symlink_to(bindir / "mypy")
    env = _env(home, PATH=f"{bindir}:{os.environ['PATH']}", DURING=during, PREPUSH_BASE="HEAD")
    env.update(PREPUSH_STAMP_DIR=str(tmp_path / "stamps"), PREPUSH_PYTHON_FLOOR="3.10")
    env["PREPUSH_PAUSE_FILE"] = str(tmp_path / "no-pause")
    _git(repo, env, "init", "-q")
    head = _commit(repo, env, {"test/test_x.py": "pytestmark = 1\n"})
    for name in untracked or ():
        (repo / name).write_text("x")
    r = subprocess.run(
        ["bash", str(REPO / "_scripts" / "prepush.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    stamps = tmp_path / "stamps"
    return r.returncode, r.stdout, head, sorted(os.listdir(stamps)) if stamps.exists() else []


def test_prepush_stamps_the_tested_sha_with_a_stray_note_present(tmp_path):
    rc, out, head, stamps = _prepush(tmp_path, untracked=["notes.txt"])
    assert (rc, stamps) == (0, [head]), out


def test_prepush_refuses_an_untracked_source_file(tmp_path):
    rc, out, _, stamps = _prepush(tmp_path, untracked=["test/helper.py"])
    assert (rc, stamps) == (2, []) and "untracked source" in out


def test_prepush_does_not_stamp_when_head_moved_during_the_run(tmp_path):
    rc, out, _, stamps = _prepush(tmp_path, during="git commit -q --allow-empty -m moved")
    assert (rc, stamps) == (2, []) and "HEAD moved" in out


def test_prepush_does_not_stamp_a_tree_that_became_dirty(tmp_path):
    rc, out, _, stamps = _prepush(tmp_path, during="echo y >> test/test_x.py")
    assert (rc, stamps) == (2, []) and "became dirty" in out
