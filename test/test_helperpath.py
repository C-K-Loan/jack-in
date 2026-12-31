"""HELPER-PATH: detached helper children never bake the install or venv path.

Follow-up to #1100 (panes). A dbq drainer, heartbeat, async send, titler... started as
`<venv python> <install>/bin/cct ...` dies when the install dir moves while it is in flight. They
now run through the stable ~/.local/bin/cct entry (python is resolved from it at spawn time).
"""

import re
import shlex
import subprocess
import sys
from pathlib import Path

from conftest import REPO
from test_facepath import _home_with_link as _link

from cct import dbq, lifecycle, sendasync


def test_hp_01_helper_argv_is_the_stable_link_when_present(tmp_path, monkeypatch):
    link = _link(tmp_path, monkeypatch, lifecycle.cct_bin())
    assert lifecycle.helper_argv() == [str(link)]


def test_hp_02_without_the_link_it_is_this_trees_python_and_launcher(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "empty"))
    assert lifecycle.helper_argv() == [sys.executable, lifecycle.cct_bin()]


def test_hp_03_spawned_helpers_carry_no_install_or_python_path(tmp_path, monkeypatch, iso):
    link = _link(tmp_path, monkeypatch, lifecycle.cct_bin())
    seen = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: seen.append(argv))
    dbq.write_queued(iso.cfg, [])
    sendasync.launch(iso.cfg, ["somebody", "hi"])
    assert [a[0] for a in seen] == [str(link), str(link)]
    cmd = shlex.join(x for a in seen for x in a)
    assert sys.executable not in cmd
    assert lifecycle.cct_bin() not in cmd


def test_hp_04_helper_command_survives_install_move(tmp_path, monkeypatch):
    old = tmp_path / "install-old"
    old.mkdir()
    (old / "cct").write_text('#!/bin/sh\necho "ran $@"\n')
    (old / "cct").chmod(0o755)
    link = _link(tmp_path, monkeypatch, old / "cct")
    cmd = shlex.join([*lifecycle.helper_argv(), "_dbq-drain"])
    assert str(old) not in cmd
    new = tmp_path / "install-new"
    old.rename(new)
    link.unlink()
    link.symlink_to(new / "cct")
    r = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=False)
    assert r.returncode == 0 and r.stdout == "ran _dbq-drain\n"


def test_hp_05_no_helper_spawn_site_pairs_python_with_the_install_launcher():
    """Static guard: a new `sys.executable, cct_bin()` helper command fails here."""
    pat = re.compile(r"sys\.executable,\s*(?:lifecycle\.)?_?cct_bin\(\)")
    allowed = (
        "return [sys.executable, cct_bin()]",
        "[sys.executable, cct_bin(), *argv]",
        "[sys.executable, cct_bin(), *args]",
    )
    # the allowed pairs: helper_argv's own no-link fallback, and the SYNCHRONOUS children
    # (mcp._run_cct, transcriptstore.Store): they run this tree's code, not the installed one

    def clean(p):
        return re.sub("|".join(map(re.escape, allowed)), "", p.read_text(encoding="utf-8"))

    bad = [p.name for p in sorted(Path(REPO, "cct").glob("*.py")) if pat.search(clean(p))]
    assert not bad, bad


def _stub_spawn(monkeypatch, link):
    seen = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: seen.append(argv))
    return seen


def test_hp_06_every_detached_site_starts_with_the_stable_link(tmp_path, monkeypatch, iso):
    """Each helper spawn site (drain orphan, index build, relaunch, db pull) leads with the link."""
    from cct import fleet, remotels

    link = _link(tmp_path, monkeypatch, lifecycle.cct_bin())
    seen = _stub_spawn(monkeypatch, link)
    cfg = iso.cfg
    dbq._orphan(cfg, [])
    monkeypatch.setattr(fleet.transcripts, "builder_running", lambda c: False)
    monkeypatch.setattr(fleet, "_spawn_detached", lambda argv, env: seen.append(argv))
    fleet._index_note(cfg, {"pending": 1, "total": 2})
    lifecycle._spawn_detached_relauncher(cfg, "x")
    monkeypatch.setattr(remotels, "_stale", lambda c: True)
    assert remotels.kick_pull(cfg)
    heads = [a[:2] for a in seen]
    assert heads == [[str(link), "_dbq-drain"], [str(link), "_index-build"],
                     [str(link), "_relaunch"], [str(link), "db"]]  # fmt: skip


def test_hp_08_branch_titler_child_runs_through_the_link(tmp_path, monkeypatch, iso):
    from cct import branch as branch_mod
    from cct.resolve import World

    parent = iso.name("hp8")
    iso.run(parent, "--detach", "--new", check=0)
    iso.wait_ready(parent)
    link = _link(tmp_path, monkeypatch, lifecycle.cct_bin())
    seen = _stub_spawn(monkeypatch, link)
    branch_mod.branch(iso.cfg, World(iso.cfg), "topic", "q?", parent=parent)
    assert seen[-1][:2] == [str(link), "_rename-when-ready"]
    branch_mod.branch(iso.cfg, World(iso.cfg), "bare", "", parent=parent, no_brief=True)
    assert seen[-1][:2] == [str(link), "_rename-when-ready"]  # --no-brief skips the brief only
