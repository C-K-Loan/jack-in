"""Property tests never run in the PR gate by accident: `deep` is deselected, and no gate command
selects it (WO-0). No hypothesis needed here: it reads the configuration only."""

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel)) as fh:
        return fh.read()


def test_deep_is_deselected_by_default_everywhere():
    assert re.search(r"""addopts\s*=\s*"[^"]*-m 'not deep'""", _read("pyproject.toml"))


def test_no_gate_command_selects_the_deep_marker():
    for rel in ("Makefile", "_scripts/gate.sh", "_scripts/prepush.sh"):
        assert not re.search(r"-m\s+['\"]?deep|-m\s+['\"]?not\s+not", _read(rel)), rel


def test_prop_replay_child_env_drops_the_coverage_hooks(monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "prop_replay", os.path.join(ROOT, "_scripts", "prop_replay.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for k in ("COVERAGE_PROCESS_START", "COVERAGE_FILE", "COV_CORE_SOURCE", "COV_CORE_CONFIG"):
        monkeypatch.setenv(k, "/x")
    monkeypatch.setenv("KEEP_ME", "1")
    env = mod.child_env("deep")
    assert not [k for k in env if k.startswith(("COVERAGE_", "COV_CORE_"))]
    assert env["KEEP_ME"] == "1" and env["CCT_PROP_PROFILE"] == "deep"


def test_prop_replay_kills_a_defect_the_test_catches_and_restores_the_source(tmp_path, capsys):
    import importlib.util
    import json

    spec = importlib.util.spec_from_file_location(
        "prop_replay", os.path.join(ROOT, "_scripts", "prop_replay.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    (tmp_path / "cct").mkdir()
    (tmp_path / "test" / "mutations").mkdir(parents=True)
    src = "def double(x):\n    return x * 2\n"
    (tmp_path / "cct" / "m.py").write_text(src)
    (tmp_path / "test" / "t.py").write_text(
        "import sys\nsys.path.insert(0, 'cct')\nimport m\n\n"
        "def test_it():\n    assert m.double(3) == 6\n"
    )
    arm = {"id": "arm-kill", "file": "cct/m.py", "old": "x * 2", "new": "x + 2"}
    stale = {"id": "arm-stale", "file": "cct/m.py", "old": "gone", "new": "x"}
    ok = {"id": "arm-same", "file": "cct/m.py", "old": "x * 2", "new": "2 * x"}
    for a in (arm, stale, ok):
        (tmp_path / "test" / "mutations" / f"{a['id']}.json").write_text(json.dumps(a))
    assert mod.main([str(tmp_path), "test/t.py", "cct/m.py"]) == 0
    out = capsys.readouterr().out
    assert "KILLED  arm-kill" in out and "STALE   arm-stale" in out and "survive arm-same" in out
    assert "killed 1 of 3 stored defects" in out
    assert (tmp_path / "cct" / "m.py").read_text() == src  # restored, whatever happened
