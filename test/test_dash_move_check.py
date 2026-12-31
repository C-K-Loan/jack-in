"""scripts/dash_move_check.py: AST-equal proof that a refactor slice only moved code."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))  # scripts/ importable (module imported once)

import dash_move_check as dmc  # noqa: E402

BASE = '''
"""doc"""
import os
X = 1
A = B = 2
C: int = 3
D.attr = 4
(E, F) = 5, 6


def f(a):
    # comment
    return a + 1


async def g():
    return X


class K:
    y = 1


@deco
def h():
    pass
'''


def test_defs_names_every_def_class_and_simple_assignment():
    d = dmc.defs(BASE)
    assert sorted(d) == ["A", "B", "C", "K", "X", "f", "g", "h"]
    assert d["A"] == d["B"]


def test_a_moved_name_with_equal_ast_is_moved_even_if_comments_and_layout_differ():
    srv = {"dash/srv/m.py": "def f(a):\n    return a+1\n\n\nX = 1\n"}
    head = BASE.replace("def f(a):\n    # comment\n    return a + 1\n", "")
    head = head.replace("X = 1\n", "")
    moved, changed, lost = dmc.compare(BASE, head, srv)
    assert sorted(moved) == ["X", "f"]
    assert changed == []
    assert lost == []


def test_a_moved_name_that_differs_is_changed_and_a_vanished_one_is_lost():
    head = BASE.replace("def f(a):\n    # comment\n    return a + 1\n", "")
    moved, changed, lost = dmc.compare(BASE, head, {"dash/srv/m.py": "def f(a):\n    return a\n"})
    assert (moved, changed) == ([], ["f"])
    assert lost == []


def test_a_name_still_in_app_is_not_checked_and_two_srv_modules_are_pooled():
    head = BASE.replace("X = 1\n", "")
    srv = {"dash/srv/a.py": "X = 1\n", "dash/srv/b.py": "X = 1\n"}
    assert dmc.compare(BASE, head, srv) == ([], ["X"], [])
    assert dmc.compare(BASE, BASE, {}) == ([], [], [])


def _git(cwd: Path, *a: str) -> None:
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "dash" / "srv").mkdir(parents=True)
    (tmp_path / "dash" / "app.py").write_text("X = 1\n\n\ndef f():\n    return X\n")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_main_ok_when_the_moved_code_is_identical(repo, capsys):
    (repo / "dash" / "app.py").write_text("X = 1\n")
    (repo / "dash" / "srv" / "m.py").write_text("def f():\n    return X\n")
    assert dmc.main(["--base", "main"]) == 0
    out = capsys.readouterr().out
    assert "1 srv modules" in out
    assert "moved, AST-equal: 1\n  f" in out
    assert out.rstrip().endswith("dash_move_check: OK")


def test_main_fails_on_a_changed_and_on_a_lost_name(repo, capsys):
    (repo / "dash" / "app.py").write_text("")
    (repo / "dash" / "srv" / "m.py").write_text("def f():\n    return 2\n")
    assert dmc.main(["--base", "main"]) == 1
    out = capsys.readouterr().out
    assert "CHANGED: f" in out
    assert "LOST: X" in out
    assert out.rstrip().endswith("dash_move_check: FAIL")
