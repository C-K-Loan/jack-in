"""scripts/quarantine.py and the dash runner's side of test/quarantine.txt."""

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


Q = _load("cct_quarantine", "scripts/quarantine.py")

SUITE = """
import lib

def test_listed():
    lib.only_listed()
    assert MODE != "listed-red"

def test_other():
    assert MODE != "other-red"
"""
LIB = """
def only_listed():
    return 1
"""
ID = "test_x.py::test_listed"


def _project(tmp_path, mode="green"):
    (tmp_path / "test_x.py").write_text(f"MODE = {mode!r}\n" + SUITE)
    (tmp_path / "lib.py").write_text(LIB)
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -q\n")


def _pytest_cmd(*extra):
    plugins = ["-p", "pytest_cov.plugin", "-p", "no:cacheprovider"]
    return [sys.executable, "-m", "pytest", *plugins, *extra]


@pytest.fixture
def proj(tmp_path, monkeypatch):
    """A tiny project of its own; the outer run's coverage and pytest settings are removed."""
    for name in list(os.environ):
        if name.startswith(("COV", "PYTEST_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_entries_reads_both_comment_shapes_and_a_missing_file(tmp_path):
    f = tmp_path / "q.txt"
    f.write_text(
        "# head\n\n"
        "test/a.py::t[x # y]   # 2026-01-01  lanes: a  why\n"
        "dash/tests/test_b.py # no date\n"
        "test/c.py::t\n"
    )
    assert Q.entries(f) == ["test/a.py::t[x # y]", "dash/tests/test_b.py", "test/c.py::t"]
    assert Q.entries(tmp_path / "none") == []


def test_the_real_list_names_live_tests_with_a_row_each():
    listed = Q.entries()
    assert listed and len(listed) == len(set(listed))
    rows = [ln for ln in Q.LIST.read_text().splitlines() if ln and not ln.startswith("#")]
    assert all(" lanes: " in ln and " q-" in ln for ln in rows)


def test_failed_ids_matches_listed_ids_only():
    out = "FAILED a::t - boom\nERROR a::u[1]\nFAILED a::tt\nnoise\n"
    assert Q.failed_ids(out, ["a::t", "a::u"]) == (["a::t", "a::u"], ["FAILED a::tt"])


def test_ran_count_and_why_dead():
    assert Q.ran_count("x\n== 2 passed, 1 failed, 3 deselected, 1 warning in 1.5s ==\n") == 3
    assert Q.ran_count("nothing") is None
    ok = "1 passed in 0.1s"
    assert Q.why_dead(0, ok, [], []) == ""
    assert Q.why_dead(1, ok, ["a"], []) == ""
    assert Q.why_dead(2, ok, [], []) == "exit code 2"
    assert Q.why_dead(1, "boom", ["a"], []) == "no result line"
    assert "guard" in Q.why_dead(1, "test wrote the real account\n" + ok, ["a"], [])
    assert "not a listed" in Q.why_dead(1, ok, [], [])
    assert "not a listed" in Q.why_dead(1, ok, ["a"], ["FAILED b"])


@pytest.mark.parametrize(
    ("mode", "rc", "failed"), [("green", 0, 0), ("listed-red", 0, 1), ("other-red", 1, 0)]
)
def test_run_reports_a_listed_failure_and_keeps_other_reds(proj, capfd, mode, rc, failed):
    _project(proj, mode)
    assert Q.run(_pytest_cmd("--cov=lib", "--cov-report="), [ID, "dash/tests/test_z.py"]) == rc
    out = capfd.readouterr().out
    assert f"QUARANTINED: failed={failed} run=1" in out
    assert (f"QUARANTINED FAIL {ID}" in out) == bool(failed)
    assert "DIED" not in out
    # nothing the gate's greps would take for a result of the blocking run
    tail = out[out.index("QUARANTINED") :]
    assert not re.search(r"[0-9]+ (failed|errors?)\b", tail)
    assert not [ln for ln in tail.splitlines() if ln[:6] in ("FAILED", "ERROR ")]
    # the listed test's line is in the combined data although the first step deselected it
    seen = subprocess.run(
        [sys.executable, "-m", "coverage", "report", "-m", "--include=lib.py"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "100%" in seen


def test_the_listed_step_leaves_the_junit_report_of_the_main_step(proj, capfd):
    _project(proj)
    report = proj / "red.xml"
    assert Q.run(_pytest_cmd(f"--junit-xml={report}"), [ID]) == 0
    text = report.read_text()
    assert "test_other" in text and "test_listed" not in text


def test_run_is_red_when_the_step_dies(proj, capfd):
    _project(proj)
    (proj / "test_x.py").write_text("import os\ndef test_listed():\n    os._exit(1)\n")
    assert Q.run(_pytest_cmd(), [ID]) == 5  # first step: nothing left to run
    assert "QUARANTINED" not in capfd.readouterr().out
    (proj / "test_x.py").write_text(
        "import os\ndef test_listed():\n    os._exit(1)\ndef test_other():\n    pass\n"
    )
    assert Q.run(_pytest_cmd(), [ID]) == 1
    assert "QUARANTINE STEP DIED (no result line)" in capfd.readouterr().out


def test_run_is_red_when_no_coverage_was_written(proj, capfd):
    fake = proj / "fake.py"
    fake.write_text("print('1 passed in 0.1s')\n")
    assert Q.run([sys.executable, str(fake), "--cov=x"], [ID]) == 1
    assert "it wrote no coverage data" in capfd.readouterr().out


def test_run_without_entries_is_one_plain_run(proj, capfd):
    assert Q.run([sys.executable, "-c", "raise SystemExit(3)"], []) == 3
    assert "QUARANTINED: failed=0 run=0" in capfd.readouterr().out


def test_flake_prints_a_pass_rate_per_entry(proj, capfd, monkeypatch):
    _project(proj, "listed-red")
    monkeypatch.setattr(Q, "_can_import_playwright", lambda python: False)
    assert Q.flake(_pytest_cmd(), [ID, "dash/tests/test_z.py"], 2, "py") == 0
    out = capfd.readouterr().out
    assert f"QUARANTINE RATE {ID}: 0/2" in out and "not measured" in out
    assert Q.flake([sys.executable, "-c", ""], [ID], 2, "py") == 1
    assert "2 of 2 python runs died" in capfd.readouterr().out


def test_flake_counts_dash_files_and_treats_a_silent_runner_as_failed(proj, capfd):
    (proj / "dash" / "tests").mkdir(parents=True)
    runner = proj / "dash" / "tests" / "run_sharded.py"
    runner.write_text(
        "import os\nassert os.environ['CCT_QUARANTINE_STRICT']\nprint('ok    tests/a.py')\n"
    )
    assert not Q._can_import_playwright(shutil.which("false"))
    listed = ["dash/tests/a.py", "dash/tests/b.py"]
    probe, Q._can_import_playwright = Q._can_import_playwright, lambda python: True
    try:
        assert Q.flake([], listed, 2, sys.executable) == 0
    finally:
        Q._can_import_playwright = probe
    out = capfd.readouterr().out
    assert "dash/tests/a.py: 2/2" in out and "dash/tests/b.py: 0/2" in out


def test_main(monkeypatch, capsys):
    got = []
    monkeypatch.setattr(Q, "entries", lambda: ["e"])
    monkeypatch.setattr(Q, "run", lambda *a: got.append(a) or 0)
    monkeypatch.setattr(Q, "flake", lambda *a: got.append(a) or 0)
    assert Q.main(["nonsense"]) == 2 and Q.main(["what", "--", "c"]) == 2
    assert "quarantine.py run" in capsys.readouterr().err
    assert Q.main(["run", "--", "c"]) == 0 and Q.main(["flake", "--runs", "3", "--", "c"]) == 0
    assert got == [(["c"], ["e"]), (["c"], ["e"], 3, sys.executable)]


def test_dash_runner_holds_a_listed_failure(tmp_path, capfd, monkeypatch):
    tests = tmp_path / "dash" / "tests"
    tests.mkdir(parents=True)
    (tmp_path / "test").mkdir()
    for helper in ("run_sharded.py", "_homeaudit.py"):  # the runner imports and wraps files in it
        shutil.copy(REPO / "dash" / "tests" / helper, tests)
    (tests / "test_bad.py").write_text("print('FAIL  tests/test_bad.py')\nraise SystemExit(1)\n")
    (tests / "test_ok.py").write_text("pass\n")
    listing = tmp_path / "test" / "quarantine.txt"
    listing.write_text("dash/tests/test_bad.py  # 2026-01-01 lanes: dash q-1\n\n# c\n")
    monkeypatch.delenv("CCT_QUARANTINE_STRICT", raising=False)

    def go(**env):
        return subprocess.run(
            [sys.executable, "tests/run_sharded.py"],
            cwd=tmp_path / "dash",
            # no coverage in the children: its data file would land in the real home (audited)
            env={
                **{k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")},
                "CCT_DASH_FAIL_DIR": "",
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
        )

    got = go()
    assert got.returncode == 0 and "ALL GREEN" in got.stdout, got.stdout
    assert "QUARANTINED FAIL tests/test_bad.py" in got.stdout
    assert "QUARANTINED: failed=1 run=1" in got.stdout
    assert not [ln for ln in got.stdout.splitlines() if ln.startswith("FAIL")]
    strict = go(CCT_QUARANTINE_STRICT="1")
    assert strict.returncode == 1 and "FAIL  tests/test_bad.py" in strict.stdout
    listing.unlink()
    assert go().returncode == 1
