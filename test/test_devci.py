"""_scripts/devci.py against a fake repo and a fake make/python: what the fake tools report is a
committed plan.json, so main and each PR head behave as their own tree says."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "_scripts" / "devci.py"
spec = importlib.util.spec_from_file_location("devci_under_test", SCRIPT)
devci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(devci)

T = "test/test_a.py::test_one"

FAKE_MAKE = """
import json, sys
plan = json.load(open("plan.json"))
full = "check" in sys.argv
bad = plan.get("full_steps" if full else "fast_steps", [])
ids = plan.get("full_fail", []) if full else []
if ids:
    print("=== short test summary info ===")
    print("".join(f"FAILED {i} - boom\\n" for i in ids))
    bad = [*bad, "cov"]
for name in bad:
    print(f"make: *** [Makefile:1: {name}] Error {plan.get('make_code', 1)}")
noise = plan.get("make_noise", "") or (plan.get("full_noise", "") if full else "")
print(noise)
sys.exit(2 if bad or noise else 0)
"""

FAKE_PYTHON = """
import json, sys
plan = json.load(open("plan.json"))
args = sys.argv[1:]
if args[0].endswith("cov_canary.py"):
    sys.exit(plan.get("canary", 0))
if args[0] == "-c" and "DEVCI-ARMS" in args[1]:
    print(plan.get("arms", "DEVCI-ARMS " + json.dumps({"ran": len(args[2:]), "survived": []})))
    sys.exit(0)
if args[0] == "-c":
    sys.exit(1 if plan.get("no_tool") else 0)
if args[1] == "coverage":
    if plan.get("no_data"):
        sys.exit("No data to report.")
    json.dump({"files": plan.get("missing", {})}, open(args[-1], "w"))
    sys.exit(0)
if "0" in args:  # one test re-run alone
    sys.exit(0 if args[-1] in plan.get("flaky", []) else 1)
fail = plan.get("fast_fail", [])
if fail:
    print("=== short test summary info ===")
    print("".join(f"FAILED {i} - boom\\n" for i in fail))
sys.exit(plan.get("pytest_rc", 1 if fail else 0))
"""


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class Fake:
    def __init__(self, tmp):
        self.tmp, self.src = tmp, tmp / "src"
        self.src.mkdir()
        git(self.src, "init", "-q", "-b", "main")
        for name, body in (("make", FAKE_MAKE), ("python", FAKE_PYTHON)):
            tool = tmp / name
            tool.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
            tool.chmod(0o755)
        self.commit(
            {
                "plan.json": "{}",
                "cct/mod.py": "A = 1\n",
                "test/test_a.py": "from cct import mod\n",
                "test/test_scan.py": "pytestmark = pytest.mark.srcscan\n",
            }
        )

    def commit(self, files):
        for name, body in files.items():
            path = self.src / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-q", "-m", "c")

    def pr(self, number, files, plan=None):
        git(self.src, "checkout", "-q", "-B", f"pr{number}", "main")
        self.commit({**files, **({"plan.json": json.dumps(plan)} if plan is not None else {})})
        git(self.src, "update-ref", f"refs/pull/{number}/head", "HEAD")
        git(self.src, "checkout", "-q", "main")

    def args(self, *cmd, **over):
        opts = {
            "cpus": "",
            "clone": self.tmp / "clone",
            "url": self.src,
            "make": self.tmp / "make",
            "python": self.tmp / "python",
            **over,
        }
        return [*cmd, *(x for k, v in opts.items() for x in (f"--{k}", str(v)))]

    def run(self, number=1, *extra, **over):
        rc = devci.main(self.args("run", "--pr", str(number), *extra, **over))
        out = json.loads((self.tmp / "clone-results" / f"pr-{number}.json").read_text())
        assert rc == devci.CODES[out["verdict"]]
        return out


@pytest.fixture
def fake(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))  # no caller git config, devci drops GIT_* itself
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.com")
    monkeypatch.setattr(os, "nice", lambda n: 0)
    monkeypatch.setattr(os, "sched_setaffinity", lambda pid, cpus: None)
    return Fake(tmp_path)


def test_green_writes_one_record_and_refreshes_the_baseline(fake):
    fake.pr(1, {"cct/mod.py": "A = 2\n"})
    out = fake.run()
    assert (out["verdict"], out["stage"]) == ("GREEN", "full")
    assert out["baseline_main"] == out["main"]
    assert len(out["head"]) == len(out["tree"]) == 40
    assert Path(out["log"]).read_text(encoding="utf-8")


def test_conflict_is_a_verdict_without_any_test_run(fake):
    fake.pr(1, {"cct/mod.py": "A = 2\n"})
    fake.commit({"cct/mod.py": "A = 3\n"})
    out = fake.run()
    assert (out["verdict"], out["conflicts"], out["tree"]) == ("CONFLICT", ["cct/mod.py"], None)
    assert not (fake.tmp / "clone-results" / "baseline.json").exists()


def test_red_fast_stage_stops_there(fake):
    missing = {"cct/mod.py": {"missing_lines": [1, 2], "missing_branches": [[2, 3], [9, 10]]}}
    plan = {"fast_fail": [T], "fast_steps": ["type"], "missing": missing}
    fake.pr(1, {"cct/mod.py": "A = 1\nB = 2\n"}, plan)
    out = fake.run()
    assert (out["verdict"], out["stage"]) == ("RED", "fast")
    assert out["failed_tests"] == [T]
    assert out["failed_steps"] == ["type"]
    assert out["uncovered"] == ["cct/mod.py:2", "cct/mod.py:2->3"]


def test_red_full_stage_and_newly_uncovered_file(fake):
    other = {"missing_lines": [7], "executed_lines": [1, 2]}
    missing = {"cct/other.py": other, "../out.py": {"missing_lines": [1]}}
    fake.pr(1, {"cct/mod.py": "A = 2\n"}, {"full_fail": [T], "missing": missing})
    out = fake.run()
    assert (out["verdict"], out["stage"]) == ("RED", "full")
    assert out["failed_tests"] == [T]
    assert out["uncovered"] == ["cct/other.py:7"]
    assert out["failed_steps"] == []  # cov failed because of the test


def test_the_baseline_keeps_only_what_is_unrun(fake, capsys):
    full = {"missing_lines": [2], "executed_lines": [1], "summary": {"covered_lines": 1}}
    fake.commit({"plan.json": json.dumps({"missing": {"cct/mod.py": full}})})
    assert devci.main(fake.args("baseline")) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["uncovered"] == {"cct/mod.py": {"missing_lines": [2], "missing_branches": []}}


def test_flake_is_listed_and_not_red(fake):
    plan = {"fast_fail": [T], "full_fail": [T], "flaky": [T]}
    fake.pr(1, {"cct/mod.py": "A = 2\n"}, plan)
    out = fake.run()
    assert (out["verdict"], out["flakes"], out["failed_tests"]) == ("GREEN", [T], [])


def test_what_fails_on_plain_main_is_not_judged(fake):
    missing = {"cct/mod.py": {"missing_lines": [1]}}
    plan = {"full_fail": [T], "full_steps": ["pyz-check"], "fast_steps": ["pyz-check"]}
    fake.commit({"plan.json": json.dumps({**plan, "missing": missing})})
    fake.pr(1, {"docs.md": "x\n"}, {**plan, "fast_fail": [T], "missing": missing})
    out = fake.run()
    assert out["verdict"] == "GREEN", out
    assert out["not_judged"] == ["step:pyz-check", T]


def test_a_newer_head_replaces_the_older_record(fake):
    fake.pr(1, {"cct/mod.py": "A = 2\n"}, {"fast_fail": [T]})
    first = fake.run()
    fake.pr(1, {"cct/mod.py": "A = 3\n"}, {})
    second = fake.run()
    assert (first["verdict"], second["verdict"]) == ("RED", "GREEN")
    assert first["head"] != second["head"]
    assert len(list((fake.tmp / "clone-results").glob("pr-*.json"))) == 1


def test_stale_ok_keeps_the_old_baseline(fake):
    fake.pr(1, {"cct/mod.py": "A = 2\n"})
    old = fake.run()["main"]
    fake.commit({"new.txt": "x\n"})
    out = fake.run(1, "--stale-ok")
    assert (out["verdict"], out["baseline_main"]) == ("GREEN", old)
    assert out["main"] != old


@pytest.mark.parametrize(
    ("plan", "word"),
    [
        ({"no_tool": True}, "tool missing"),
        ({"make_noise": "make: *** No rule to make target"}, "make could not run"),
        ({"fast_steps": ["type"], "make_code": 127}, "make could not run"),
        ({"pytest_rc": 3}, "pytest crashed"),
        ({"no_data": True}, "no coverage data"),
    ],
)
def test_error_when_the_run_cannot_judge(fake, plan, word):
    fake.pr(1, {"cct/mod.py": "A = 2\n"}, plan)
    out = fake.run()
    assert out["verdict"] == "ERROR"
    assert word in out["error"]


def test_error_on_a_missing_tool_a_timeout_and_a_bad_pr(fake, monkeypatch):
    fake.pr(1, {"cct/mod.py": "A = 2\n"})
    assert "tool missing" in fake.run(make=fake.tmp / "nothing")["error"]
    assert "git fetch failed" in fake.run(9)["error"]
    fake.tmp.joinpath("python").write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    monkeypatch.setattr(devci, "TIMEOUT", 0.5)
    assert "timeout" in fake.run()["error"]


def test_it_resets_only_a_clone_it_made(fake):
    other = fake.tmp / "mine"
    git(fake.tmp, "clone", "-q", str(fake.src), str(other))
    (other / "work.txt").write_text("keep me", encoding="utf-8")
    assert devci.main(fake.args("baseline", clone=other)) == devci.CODES["ERROR"]
    assert (other / "work.txt").exists()
    fake.pr(1, {"cct/mod.py": "A = 2\n"})
    assert "no clone yet" in fake_no_url(fake)
    assert "git clone failed" in fake.run(url=fake.tmp / "no-such-repo")["error"]


def runner(fake, clone="none"):
    args = devci.argparse.Namespace(
        clone=str(fake.tmp / clone),
        results=None,
        url="",
        make="make",
        python="p",
        jobs=1,
        mutations="none",
    )
    return devci.Runner(args)


def fake_no_url(fake):
    with pytest.raises(devci.DevciError) as exc:
        runner(fake).prepare()
    return str(exc.value)


def test_a_merge_that_fails_without_a_conflict_is_an_error(fake):
    git(fake.src, "checkout", "-q", "--orphan", "alien")
    fake.commit({"z.txt": "z\n"})
    git(fake.src, "update-ref", "refs/pull/1/head", "HEAD")
    git(fake.src, "checkout", "-q", "main")
    out = fake.run()
    assert out["verdict"] == "ERROR"
    assert "git -c failed" in out["error"] or "failed" in out["error"]


def test_baseline_command_records_main(fake, capsys):
    fake.commit({"plan.json": json.dumps({"full_fail": [T], "full_steps": ["lint"]})})
    assert devci.main(fake.args("baseline")) == 0
    got = json.loads(capsys.readouterr().out)
    assert (got["failed"], got["steps"]) == ([T], ["lint"])


def test_too_many_failures_are_not_rerun(fake, monkeypatch):
    monkeypatch.setattr(devci, "RERUN_CAP", 0)
    fake.pr(1, {"cct/mod.py": "A = 2\n"}, {"fast_fail": [T], "flaky": [T]})
    assert fake.run()["failed_tests"] == [T]


def test_the_pr_code_gets_an_allowlisted_environment(fake, monkeypatch):
    for name in ("GH_TOKEN", "CCT_SESSION", "SSH_AUTH_SOCK", "GIT_DIR", "SOME_API_KEY"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/0")
    env = runner(fake).env()
    assert env["XDG_RUNTIME_DIR"] == "/run/user/0"
    assert set(env) <= devci.KEEP_ENV | {
        "COVERAGE_FILE",
        "COV_PLUGINS_ROOT",
        "PYTHONPATH",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "SPT_NOENV",
    }
    assert {"PATH", "HOME"} <= set(env)


def test_git_calls_ignore_a_callers_git_dir(fake, monkeypatch):
    victim = fake.tmp / "victim"
    git(fake.tmp, "clone", "-q", str(fake.src), str(victim))
    (victim / "cct" / "mod.py").write_text("unsaved\n", encoding="utf-8")
    fake.pr(1, {"cct/mod.py": "A = 2\n"})
    monkeypatch.setenv("GIT_DIR", str(victim / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(victim))
    monkeypatch.setenv("GIT_INDEX_FILE", str(victim / ".git" / "index"))
    rc = devci.main(fake.args("run", "--pr", "1"))
    assert rc == 0
    assert (victim / "cct" / "mod.py").read_text(encoding="utf-8") == "unsaved\n"


@pytest.mark.parametrize(
    ("plan", "steps"),
    [
        ({"full_steps": ["cov"]}, ["cov"]),  # red with nothing to show for it
        ({"full_steps": ["cov"], "missing": {"cct/mod.py": {"missing_lines": [9]}}}, ["cov"]),
        ({"full_fail": [T], "make_code": 2, "flaky": [T]}, ["cov"]),  # pytest interrupted
        ({"full_fail": [T], "flaky": [T], "canary": 1}, ["cov-canary"]),
    ],
)
def test_a_red_cov_step_needs_a_matching_reason(fake, plan, steps):
    fake.commit({"plan.json": json.dumps({"missing": plan.get("missing", {})})})
    fake.pr(1, {"cct/mod.py": "A = 2\n"}, plan)
    out = fake.run()
    assert (out["verdict"], out["failed_steps"]) == ("RED", steps), out


def test_a_coverage_shortfall_alone_is_judged_line_by_line(fake):
    plan = {
        "full_steps": ["cov"],
        "full_noise": "Coverage failure: total of 99 is less than fail-under=100",
        "missing": {"cct/mod.py": {"missing_lines": [1]}},
    }
    fake.commit({"plan.json": json.dumps(plan)})
    fake.pr(1, {"docs.md": "x\n"}, {**plan, "note": 1})
    out = fake.run()
    assert (out["verdict"], out["failed_steps"], out["uncovered"]) == ("GREEN", [], []), out


def test_newly_unrun_lines_count_in_a_file_main_already_leaves_uncovered(fake):
    body = "A = 1\nB = 2\nC = 3\n"
    before = {"cct/mod.py": {"missing_lines": [2], "missing_branches": [[2, 3], [3, -1]]}}
    fake.commit({"cct/mod.py": body, "plan.json": json.dumps({"missing": before})})
    # one line put on top: main's 2, 2->3 and 3->exit moved down by one; 4 is newly unrun
    after = {
        "cct/mod.py": {"missing_lines": [3, 4], "missing_branches": [[3, 4], [4, -2], [4, -9]]}
    }
    fake.pr(1, {"cct/mod.py": "Z = 0\n" + body}, {"missing": after})
    out = fake.run()
    assert out["verdict"] == "RED", out
    assert out["uncovered"] == ["cct/mod.py:4", "cct/mod.py:4->-9"]


def test_old_line_maps_through_additions_and_deletions():
    hunks = [(-2, 1, 2), (3, 6, 0)]  # two lines added at the top, three removed after line 6
    assert [devci.old_line(hunks, n) for n in (1, 3, 6, 7)] == [None, 1, 4, 8]


@pytest.mark.parametrize("why", ["Killed", "Terminated", "Segmentation fault (core dumped)"])
def test_a_step_killed_by_a_signal_is_not_missed(fake, why):
    noise = f"make: *** [Makefile:5: pragma] {why}"
    ignored = "make: *** [Makefile:6: x] Error 1 (ignored)"
    fake.pr(
        1, {"cct/mod.py": "A = 2\n"}, {"fast_steps": ["lint"], "make_noise": f"{noise}\n{ignored}"}
    )
    out = fake.run()
    assert out["verdict"] == "ERROR"
    assert f"pragma ({why})" in out["error"]


def test_pytest_exit_1_without_an_id_is_red(fake):
    fake.pr(1, {"cct/mod.py": "A = 2\n"}, {"pytest_rc": 1})
    out = fake.run()
    assert (out["verdict"], out["failed_steps"]) == ("RED", ["pytest"])


def test_a_crash_replaces_an_older_green_with_error(fake, capsys):
    fake.pr(1, {"cct/mod.py": "A = 2\n"})
    assert fake.run()["verdict"] == "GREEN"
    results = fake.tmp / "clone-results"
    results.joinpath("baseline.json").write_text('{"main": ', encoding="utf-8")
    out = fake.run()
    assert (out["verdict"], len(out["head"])) == ("ERROR", 40)
    assert "JSONDecodeError" in out["error"]
    (results / "logs" / "baseline.log").unlink()
    (results / "logs" / "baseline.log").mkdir()
    assert devci.main(fake.args("baseline")) == devci.CODES["ERROR"]
    assert "IsADirectoryError" in capsys.readouterr().err


def test_a_killed_run_leaves_an_error_record(fake, monkeypatch):
    fake.pr(1, {"cct/mod.py": "A = 2\n"})
    assert fake.run()["verdict"] == "GREEN"

    def stop(*a):
        raise KeyboardInterrupt

    monkeypatch.setattr(devci.Runner, "judge", stop)
    with pytest.raises(KeyboardInterrupt):
        devci.main(fake.args("run", "--pr", "1"))
    out = json.loads((fake.tmp / "clone-results" / "pr-1.json").read_text(encoding="utf-8"))
    assert (out["verdict"], out["error"], len(out["head"])) == ("ERROR", "run did not finish", 40)


def test_mutations_are_listed_on_request_only(fake):
    fake.pr(1, {"cct/mod.py": "A = 2\n"})
    assert "mutations" not in fake.run()
    assert fake.run(1, "--mutations", "diff")["mutations"] == {"ran": 1, "survived": []}
    fake.pr(1, {"cct/mod.py": "A = 3\n"}, {"arms": "Traceback"})
    out = fake.run(1, "--mutations", "diff")
    assert out["verdict"] == "ERROR"
    assert "mutation stage failed" in out["error"]


def test_cpus_has_no_default(fake):
    with pytest.raises(SystemExit):
        devci.main(["baseline"])


def test_cpu_list_and_the_default_remote(monkeypatch, tmp_path):
    assert devci.cpu_set("0-2,6") == {0, 1, 2, 6}
    monkeypatch.setattr(devci, "HERE", tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert devci.default_url() == ""
    git(tmp_path, "init", "-q")
    git(tmp_path, "remote", "add", "origin", "https://example.com/r.git")
    assert devci.default_url() == "https://example.com/r.git"


def test_a_killed_step_is_seen_after_output_without_a_newline(fake):
    fake.commit({"plan.json": json.dumps({"full_fail": [T]})})
    noise = "half a linemake: *** [Makefile:5: pragma] Killed"
    fake.pr(1, {"docs.md": "x\n"}, {"full_fail": [T], "full_noise": noise})
    out = fake.run()
    assert out["verdict"] == "ERROR", out
    assert "pragma (Killed)" in out["error"]
