"""dash bug-class ruff gate: new findings fail, baselined and fewer ones pass."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import dash_ruff_gate as g  # noqa: E402


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "dash").mkdir()
    (tmp_path / "dash" / "a.py").write_text("import os\nimport sys\n\nprint(sys)\n")  # F401 x1
    return tmp_path, tmp_path / "base.json"


def test_update_then_check_is_green_and_new_finding_fails(tree, capsys):
    root, base = tree
    assert g.main(["--update"], root, base) == 0
    assert json.loads(base.read_text()) == {"dash/a.py": {"F401": 1}}
    assert g.main([], root, base) == 0
    assert "no new findings" in capsys.readouterr().out
    (root / "dash" / "a.py").write_text("import os\nimport re\nimport sys\n\nprint(sys)\n")
    (root / "dash" / "b.py").write_text("x = 1\ndef f():\n    return y\n")  # F821, new file
    assert g.main([], root, base) == 1
    out = capsys.readouterr().out
    assert "dash/a.py:" in out and "dash/b.py:3: F821" in out and "FAIL" in out


def test_fewer_findings_pass_and_hint_to_ratchet(tree, capsys):
    root, base = tree
    g.main(["--update"], root, base)
    (root / "dash" / "a.py").write_text("print(1)\n")
    assert g.main([], root, base) == 0
    assert "improved" in capsys.readouterr().out


def test_ruff_breakage_is_an_error_not_a_pass(tree, monkeypatch):
    root, base = tree
    broken = subprocess.CompletedProcess([], 2, "", "boom")
    monkeypatch.setattr(g.subprocess, "run", lambda *a, **k: broken)
    with pytest.raises(RuntimeError, match="boom"):
        g.main(["--update"], root, base)


def test_syntax_error_is_a_finding(tree):
    root, base = tree
    (root / "dash" / "bad.py").write_text("def (:\n")
    g.main(["--update"], root, base)
    assert sum(json.loads(base.read_text())["dash/bad.py"].values()) >= 1


def test_file_gone_and_count_down_pass_but_up_and_new_pair_fail(tree, capsys):
    root, base = tree
    base.write_text(json.dumps({"dash/gone.py": {"F401": 2}, "dash/a.py": {"F401": 5}}))
    assert g.main([], root, base) == 0  # a.py 5 -> 1 and gone.py vanished: both improvements
    assert "--update" in capsys.readouterr().out
    base.write_text(json.dumps({"dash/a.py": {"F401": 0}}))
    assert g.main([], root, base) == 1  # count up
    base.write_text(json.dumps({"dash/a.py": {"F841": 9}}))
    assert g.main([], root, base) == 1  # new (file, rule) pair


# No test pins the committed baseline to the live tree: other dash PRs on a train move the counts.
# `make dash-ruff` (check / ci / prepush) is the ratchet; it only fails when a count goes UP.


def test_a_plugins_dash_side_is_scanned_like_dash_code(tree):
    root, base = tree
    g.main(["--update"], root, base)
    (root / "plugins" / "demo").mkdir(parents=True)
    (root / "plugins" / "demo" / "dash.py").write_text("import os\n")
    (root / "plugins" / "demo" / "other.py").write_text("import os\n")  # core rules, not here
    assert g.main([], root, base) == 1
    g.main(["--update"], root, base)
    assert sorted(json.loads(base.read_text())) == ["dash/a.py", "plugins/demo/dash.py"]
