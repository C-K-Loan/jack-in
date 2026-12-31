"""The OPTIMIZE suite runner (bench/optimize/run.py) and the static tier budget bench.

The weekly tier is only worth having if its runner cannot rot unseen: one bench at a time, a
timeout that kills the bench's own group, a model bench refused by default, a busy box reported as
BLOCKED and never as a failure, and a dated report that marks a regression against the last one.
Everything runs against a throwaway bench tree and a throwaway HOME: no real bench is started.
"""

import importlib.util
import json
import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.path.join(REPO, "bench", "optimize", "run.py")
BUDGET = os.path.join(REPO, "bench", "optimize", "tests", "bench_tier_budget.py")
FOREVER = 10**9  # a load limit no box reaches: the guard is tested on its own below


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _put(root, rel, body):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)


@pytest.fixture
def tree(tmp_path):
    root = str(tmp_path / "optimize")
    _put(
        root,
        "alpha/bench_ok.py",
        "# optimize: args='--word hello'\nimport sys\nprint('got', sys.argv[1:])\n",
    )
    _put(root, "alpha/bench_red.sh", "echo first line\necho the reason it is red\nexit 3\n")
    _put(root, "alpha/_helper.py", "raise SystemExit('a helper must never be run as a bench')\n")
    _put(root, "alpha/README.md", "not a bench\n")
    _put(root, "beta/bench_slow.py", "# optimize: timeout=1\nimport time\ntime.sleep(60)\n")
    _put(root, "beta/bench_model.py", "# optimize: needs=model\nraise SystemExit('spent tokens')\n")
    _put(root, "_private/bench_no.py", "raise SystemExit('a _dir is not a dimension')\n")
    return root


def _run(tree, tmp_path, *args):
    out = str(tmp_path / "reports")
    env = dict(os.environ, HOME=str(tmp_path / "home"), CCT_OPTIMIZE_PYTHON=sys.executable)
    cmd = [
        sys.executable,
        RUN,
        "--root",
        tree,
        "--out",
        out,
        "--max-load",
        str(FOREVER),
        "--wait",
        "0",
        *args,
    ]
    p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    reports = (
        sorted(d for d in os.listdir(out) if not d.startswith(".")) if os.path.isdir(out) else []
    )
    return p, out, reports


def test_opt_01_list_names_every_bench_and_runs_none(tree, tmp_path):
    p, _, reports = _run(tree, tmp_path, "--list")
    assert p.returncode == 0
    ids = [ln.split()[0] for ln in p.stdout.splitlines() if not ln.startswith("#")]
    assert ids == [
        "alpha/bench_ok.py",
        "alpha/bench_red.sh",
        "beta/bench_model.py",
        "beta/bench_slow.py",
    ]
    assert "timeout=1s" in p.stdout and "needs=model" in p.stdout and "# 4 benches" in p.stdout
    assert reports == []


def test_opt_02_one_run_one_dated_report_with_every_verdict(tree, tmp_path):
    p, out, reports = _run(tree, tmp_path)
    assert p.returncode == 1, p.stdout + p.stderr  # a FAIL and a TIMEOUT are in the tree
    assert len(reports) == 1
    with open(os.path.join(out, reports[0], "report.json"), encoding="utf-8") as fh:
        rows = {r["id"]: r for r in json.load(fh)["benches"]}
    assert {k: v["verdict"] for k, v in rows.items()} == {
        "alpha/bench_ok.py": "ok",
        "alpha/bench_red.sh": "FAIL",
        "beta/bench_model.py": "SKIP",
        "beta/bench_slow.py": "TIMEOUT",
    }
    assert rows["alpha/bench_red.sh"]["rc"] == 3
    assert (
        rows["beta/bench_slow.py"]["wall"] < 30
    )  # killed at its 1 s limit, not after its 60 s sleep
    with open(rows["alpha/bench_ok.py"]["log"], encoding="utf-8") as fh:
        assert fh.read().strip() == "got ['--word', 'hello']"  # the header args reached the bench
    with open(os.path.join(out, reports[0], "REPORT.md"), encoding="utf-8") as fh:
        md = fh.read()
    assert "| alpha/bench_ok.py | ok |" in md
    assert "needs=model: not run without --allow-model" in md
    assert "## alpha/bench_red.sh: FAIL (rc 3" in md and "the reason it is red" in md
    assert "1 FAIL, 1 SKIP, 1 TIMEOUT, 1 ok" in md


def test_opt_03_only_and_skip_select_and_a_green_selection_is_rc_0(tree, tmp_path):
    p, _, _ = _run(tree, tmp_path, "--only", "alpha", "--skip", "bench_red.sh")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "ok      alpha/bench_ok.py" in p.stdout and "bench_red" not in p.stdout
    p, _, _ = _run(tree, tmp_path, "--only", "nothing-by-this-name")
    assert p.returncode == 2 and "no bench matches" in p.stderr


def test_opt_04_a_busy_box_is_blocked_not_failed(tree, tmp_path):
    p, out, reports = _run(tree, tmp_path, "--only", "alpha/bench_ok.py", "--max-load", "0")
    assert p.returncode == 2  # nothing could be measured: not green, and not a regression either
    with open(os.path.join(out, reports[0], "report.json"), encoding="utf-8") as fh:
        row = json.load(fh)["benches"][0]
    assert row["verdict"] == "BLOCKED" and "is not under 0" in row["note"]


def test_opt_05_the_quiet_wait_polls_and_a_live_gate_marker_blocks(tmp_path):
    run = _load(RUN, "optimize_run")
    loads, slept, clock = [9.0, 9.0, 1.0], [], [0.0]

    def sleep(s):
        slept.append(s)
        clock[0] += s

    home = str(tmp_path)
    ok = run.wait_quiet(
        4.0, 100.0, home, sleep=sleep, clock=lambda: clock[0], load=lambda: loads.pop(0)
    )
    assert ok == (True, "") and slept == [15.0, 15.0]
    assert run.wait_quiet(4.0, 0.0, home, sleep=sleep, clock=lambda: 0.0, load=lambda: 9.0) == (
        False,
        "load 9.0 is not under 4",
    )
    marker = tmp_path / ".cct-gate" / "active" / "abc123.77"
    marker.parent.mkdir(parents=True)
    marker.write_text("sha=abc123\n")
    quiet, why = run.wait_quiet(4.0, 0.0, home, sleep=sleep, clock=lambda: 0.0, load=lambda: 0.0)
    assert (quiet, why) == (False, "gate run abc123.77 is active")
    old = marker.stat().st_mtime - run.GATE_LOCK_STALE - 5
    os.utime(marker, (old, old))  # a crashed gate's marker stops blocking, as in gate.sh
    assert run.wait_quiet(4.0, 0.0, home, sleep=sleep, clock=lambda: 0.0, load=lambda: 0.0) == (
        True,
        "",
    )


def test_opt_06_the_report_marks_a_regression_against_the_previous_one(tmp_path):
    run = _load(RUN, "optimize_run")
    assert run.versus({"verdict": "ok", "wall": 3.0}, None) == "new"
    assert (
        run.versus({"verdict": "FAIL", "wall": 3.0}, {"verdict": "ok", "wall": 3.0})
        == "was ok REGRESSED"
    )
    assert (
        run.versus({"verdict": "ok", "wall": 3.0}, {"verdict": "FAIL", "wall": 3.0}) == "was FAIL"
    )
    assert (
        run.versus({"verdict": "ok", "wall": 31.0}, {"verdict": "ok", "wall": 20.0})
        == "SLOWER 20s -> 31s"
    )
    assert run.versus({"verdict": "ok", "wall": 29.0}, {"verdict": "ok", "wall": 20.0}) == "same"
    assert (
        run.versus({"verdict": "ok", "wall": 4.0}, {"verdict": "ok", "wall": 1.0}) == "same"
    )  # too short to judge
    out = tmp_path / "reports"
    (out / "2026-12-01_0300").mkdir(parents=True)
    (out / "2026-12-01_0300" / "report.json").write_text(
        json.dumps({"benches": [{"id": "a/b.py", "verdict": "ok"}]})
    )
    (out / "2026-12-02_0300").mkdir()
    (out / "2026-12-02_0300" / "report.json").write_text("not json")
    assert run.previous(str(out), "2026-12-02_0300") == {
        "a/b.py": {"id": "a/b.py", "verdict": "ok"}
    }
    assert (
        run.previous(str(out), "2026-12-03_0300") == {}
    )  # an unreadable previous report is no previous report
    assert run.previous(str(out), "2026-12-01_0300") == {}
    assert run.previous(str(tmp_path / "absent"), "x") == {}


def test_opt_07_a_bad_header_is_a_failed_bench_never_a_silent_default(tmp_path):
    run = _load(RUN, "optimize_run")
    root = str(tmp_path / "optimize")
    _put(root, "alpha/bench_typo.py", "# optimize: timeuot=5\nprint('ran')\n")
    _put(root, "alpha/bench_fine.py", "# optimize: timeout=7 needs=browser,live\nprint('ran')\n")
    got = {b["name"]: b for b in run.discover(root)}
    assert got["bench_typo.py"]["bad"] == "header: unknown option 'timeuot=5'"
    fine = got["bench_fine.py"]
    assert (fine["timeout"], fine["needs"], fine["bad"]) == (7, ["browser", "live"], "")
    p, _, _ = _run(root, tmp_path, "--only", "bench_typo.py")
    assert p.returncode == 1 and "unreadable bench header" in p.stdout


def test_opt_08_tier_budget_counts_what_the_test_itself_waits(tmp_path):
    budget = _load(BUDGET, "tier_budget")
    repo = str(tmp_path)
    child = 'CHILD = """\\nimport time\\ntime.sleep(300)\\n"""\n'
    _put(
        repo,
        "test/test_core.py",
        child + "import time\ntime.sleep(2)\ntime.sleep(n)\n# time.sleep(50)\n",
    )
    _put(
        repo, "test/quarantine.txt", "# a comment\ntest/test_core.py::test_x  # 2026-12-08 me why\n"
    )
    _put(
        repo,
        "dash/tests/test_one.py",
        "pg.wait_for_timeout(1500)\ntime.sleep(0.5)\nprint('skip: no playwright')\n",
    )
    _put(repo, "dash/tests/test_two.py", "print('ok')\n")
    _put(repo, "dash/tests/test_broken.py", "def (:\n")
    _put(
        repo,
        "dash/tests/durations.json",
        json.dumps({"tests/test_one.py": 90.0, "tests/test_gone.py": 5.0}),
    )
    m = budget.measure(repo)
    assert (m["core_fixed_wait_s"], m["core_fixed_wait_sites"], m["core_quarantined"]) == (
        2.0,
        1,
        1,
    )
    assert (m["dash_files"], m["dash_fixed_wait_s"], m["dash_silent_skip_files"]) == (3, 2.0, 1)
    assert m["dash_unrecorded"] == ["tests/test_broken.py", "tests/test_two.py"]
    assert m["dash_stale_entries"] == ["tests/test_gone.py"]
    assert m["dash_over_cap"] == {"tests/test_one.py": 90.0}
    assert m["dash_projected_wall_s"] == 90.0  # the longest file is the floor of the leg
    over = budget.over_budget(m)
    assert (
        len(over) == 2
        and "no entry in tests/durations.json" in over[0]
        and "per-file cap" in over[1]
    )
    assert budget.main(["--repo", repo]) == 0  # a report, not a gate, until --strict
    assert budget.main(["--repo", repo, "--strict", "--json", str(tmp_path / "o.json")]) == 1
    assert json.loads((tmp_path / "o.json").read_text())["numbers"]["dash_files"] == 3
