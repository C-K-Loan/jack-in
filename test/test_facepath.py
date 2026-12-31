"""FACE-PATH: a pane start/respawn command never bakes the install or venv path.

2026-12-15 two agents' panes died when the install dir moved: their
command carried `<venv python> <install>/bin/cct`. The commands now go through ~/.local/bin/cct.
"""

import os
import shlex
import subprocess
import sys

from cct import fleetview, ptyhost


def _home_with_link(tmp_path, monkeypatch, target):
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    link = home / ".local" / "bin" / "cct"
    link.symlink_to(target)
    monkeypatch.setenv("HOME", str(home))
    return link


def test_fp_01_wrap_argv_uses_stable_entry_not_install_or_venv(tmp_path, monkeypatch):
    link = _home_with_link(tmp_path, monkeypatch, ptyhost.cct_bin())
    argv = ptyhost.wrap_argv("id", "tok", ["engine", "--x"])
    assert argv[0] == str(link)
    assert argv[1:] == ["pty-host", "--ident", "id", "--launch", "tok", "--", "engine", "--x"]
    cmd = shlex.join(argv)
    assert sys.executable not in cmd
    assert os.path.dirname(os.path.dirname(ptyhost.cct_bin())) not in cmd


def test_fp_02_fleetview_snippets_use_stable_entry(tmp_path, monkeypatch):
    link = _home_with_link(tmp_path, monkeypatch, ptyhost.cct_bin())
    snip = fleetview.keys_snippet()
    assert str(link) in snip
    assert sys.executable not in snip
    assert ptyhost.cct_bin() not in snip


def test_fp_03_no_link_falls_back_to_this_tree(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "empty"))
    assert ptyhost.stable_entry() == [ptyhost.cct_bin()]


def test_fp_04_pane_command_survives_install_move(tmp_path, monkeypatch):
    old = tmp_path / "install-old"
    old.mkdir()
    (old / "cct").write_text('#!/bin/sh\necho "ran $@"\n')
    (old / "cct").chmod(0o755)
    link = _home_with_link(tmp_path, monkeypatch, old / "cct")
    cmd = shlex.join(ptyhost.wrap_argv("id", "tok", ["e"]))
    assert str(old) not in cmd
    new = tmp_path / "install-new"
    old.rename(new)  # the install moves; the operator re-points the one link
    link.unlink()
    link.symlink_to(new / "cct")
    r = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True)  # the respawn
    assert r.returncode == 0 and r.stdout.startswith("ran pty-host --ident id")
