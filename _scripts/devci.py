#!/usr/bin/env python3
"""One-shot, SHADOW-ONLY CI for one PR head: it reports, it never posts, merges or schedules.

    devci.py baseline --cpus SPEC          record what fails on plain main on this host
    devci.py run --pr N --cpus SPEC        merge PR N's head onto main and judge it
    (--cpus '' keeps the affinity; --mutations diff also runs the arms of the changed files)

Fast stage: ruff, mypy, the contract set, the source-scan + touched + module-mapped tests and diff
coverage; RED stops there. Full stage: `make check`. A failed test is re-run alone once (passes =
flake); what also fails on plain main is "not judged". One JSON per PR in --results (a newer head
replaces it). Exit 0 GREEN, 1 RED, 2 ERROR, 3 CONFLICT. It works only in a clone it made itself.
The PR's code gets only the variables in KEEP_ENV plus the test settings: no token or agent
identity is handed down. It is NOT a sandbox: HOME is the caller's and readable.
"""

from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MARKER = "devci-clone"
FAST_STEPS = ("lint", "format-check", "type", "apps-contracts")
PLUGINS = ("-p", "xdist.plugin", "-p", "xdist.looponfail", "-p", "pytest_cov.plugin")
COV = ("--cov=cct", "--cov=test", "--cov=scripts", "--cov=plugins", "--cov-branch",
       "--cov-report=", "--cov-fail-under=0")  # fmt: skip
TIMEOUT = 3600
KEEP_ENV = frozenset(
    (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "TMPDIR",
        "TZ",
        # the real-systemd-unit tests: without it one fails and one skips
        "XDG_RUNTIME_DIR",
    )
)
# runs in the clone, under the PR's environment: the arms of the files the PR changed
ARMS = """
import json, sys
sys.path.insert(0, "_scripts")
import mutate
arms = [a for a in mutate.load_arms() if a["file"] in sys.argv[1:]]
got = [mutate.score_arm(a, 0, False) for a in arms]
bad = [f"{r['id']}: {r['verdict']}" for r in got if r["verdict"] != "KILLED"]
print("DEVCI-ARMS " + json.dumps({"ran": len(got), "survived": bad}))
"""
RERUN_CAP = 50  # past this many failures it is breakage, not flakiness: no more re-runs
CODES = {"GREEN": 0, "RED": 1, "ERROR": 2, "CONFLICT": 3}


class DevciError(Exception):
    """The run could not judge the head (tool missing, git failure, timeout, crash)."""


class Runner:
    """One clone, one log, the commands run in them."""

    def __init__(self, a: argparse.Namespace) -> None:
        """Paths and tools from the parsed options."""
        self.clone = Path(a.clone).expanduser().resolve()
        self.results = Path(a.results or f"{self.clone}-results").expanduser().resolve()
        self.url, self.make, self.python, self.jobs = a.url, a.make, a.python, a.jobs
        self.log = self.results / "logs" / "baseline.log"
        self.mutations = a.mutations

    def env(self) -> dict[str, str]:
        """The environment the PR's code runs in: the allowlist and the test settings."""
        e = {k: v for k, v in os.environ.items() if k in KEEP_ENV}
        e.update(
            COVERAGE_FILE=f"{self.clone}/.coverage",
            COV_PLUGINS_ROOT=str(self.clone),
            PYTHONPATH=str(self.clone),
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            SPT_NOENV="1",
        )
        return e

    def sh(self, *cmd: str, env: dict[str, str] | None = None) -> tuple[int, str]:
        """Run in the clone, append to the log, return (rc, output)."""
        try:
            p = subprocess.Popen(
                cmd,
                cwd=self.clone,
                env=env or self.env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            msg = f"tool missing: {cmd[0]} ({exc.strerror})"
            raise DevciError(msg) from exc
        try:
            out = p.communicate(timeout=TIMEOUT)[0]
        except subprocess.TimeoutExpired as exc:
            os.killpg(p.pid, signal.SIGKILL)  # our own child's process group
            p.communicate()
            msg = f"timeout after {TIMEOUT}s: {' '.join(cmd[:4])}"
            raise DevciError(msg) from exc
        with self.log.open("a", encoding="utf-8") as f:
            f.write(f"$ {' '.join(cmd)}\n{out}[rc {p.returncode}]\n")
        return p.returncode, out

    def git(self, *args: str) -> str:
        """Git in the clone; its output, or DevciError."""
        cmd = ("git", "-c", "core.hooksPath=/dev/null", *args)
        rc, out = self.sh(*cmd, env=git_env())  # fetch needs the credential variables
        if rc:
            msg = f"git {args[0]} failed: {out.strip()[-300:]}"
            raise DevciError(msg)
        return out.strip()

    def prepare(self) -> str:
        """Own clone, on fresh main; returns main's sha."""
        if not self.clone.exists():
            if not self.url:
                msg = "no clone yet and no --url"
                raise DevciError(msg)
            self.clone.parent.mkdir(parents=True, exist_ok=True)
            p = subprocess.run(
                ["git", "clone", "-q", self.url, str(self.clone)],
                capture_output=True, text=True, check=False, env=git_env(),
            )  # fmt: skip
            if p.returncode:
                msg = f"git clone failed: {p.stderr.strip()[-300:]}"
                raise DevciError(msg)
            (self.clone / ".git" / MARKER).touch()
        if not (self.clone / ".git" / MARKER).exists():
            msg = f"{self.clone} is not a devci clone: refusing to reset it"
            raise DevciError(msg)
        self.git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
        self.checkout("origin/main")
        return self.git("rev-parse", "HEAD")

    def checkout(self, ref: str) -> None:
        """A clean tree at `ref` (tool caches kept)."""
        self.git("reset", "-q", "--hard")
        self.git("checkout", "-q", "-f", "--detach", ref)
        self.git("clean", "-q", "-fdx", "-e", ".mypy_cache", "-e", ".ruff_cache")

    def preflight(self) -> None:
        """Every python tool is importable, else ERROR."""
        rc, out = self.sh(
            self.python, "-c", "import coverage, mypy, pytest, pytest_cov, ruff, xdist"
        )
        if rc:
            msg = f"tool missing: {out.strip().splitlines()[-1:]}"
            raise DevciError(msg)

    def steps(self, *targets: str) -> tuple[list[str], str]:
        """`make -k`: the names of the targets that failed, and the output."""
        rc, out = self.sh(self.make, "-k", *targets, f"N={self.jobs}", f"PY={self.python}")
        # not anchored: make's line can follow output that did not end in a newline
        bad = re.findall(
            r"make(?:\[\d+\])?: \*\*\* \[(?:[^\]]*: )?([\w-]+)\] (.+)$", out, re.MULTILINE
        )
        bad = [(name, why) for name, why in bad if "(ignored)" not in why]
        killed = [f"{name} ({why})" for name, why in bad if not why.startswith("Error ")]
        if killed:
            msg = f"make step killed: {', '.join(killed)}"
            raise DevciError(msg)
        if rc and (not bad or any(why == "Error 127" for _, why in bad)):
            msg = f"make could not run {' '.join(targets)} (rc {rc})"
            raise DevciError(msg)
        return sorted({name for name, _ in bad}), out

    def pytest(self, *args: str) -> tuple[int, list[str]]:
        """Run pytest; (rc, failed test ids)."""
        # only the tests are traced: lint and mypy under coverage would crawl
        env = {**self.env(), "COVERAGE_PROCESS_START": f"{self.clone}/pyproject.toml"}
        rc, out = self.sh(self.python, "-m", "pytest", *PLUGINS, *args, env=env)
        return rc, failed_ids(out)

    def alone(self, failed: list[str], known: set[str]) -> tuple[list[str], list[str], list[str]]:
        """(really failed, flakes, not judged)."""
        real, flakes, skipped = [], [], []
        for n, test in enumerate(failed):
            if test in known:
                skipped.append(test)
            elif n < RERUN_CAP and self.pytest("-n", "0", *COV, "--cov-append", test)[0] == 0:
                flakes.append(test)
            else:
                real.append(test)
        return real, flakes, skipped

    def missing(self) -> dict[str, dict[str, list[Any]]]:
        """Files with unrun lines or branches, from the coverage data."""
        out = self.clone / ".devci-coverage.json"
        rc, text = self.sh(self.python, "-m", "coverage", "json", "--fail-under=0", "-o", str(out))
        if rc:
            msg = f"no coverage data: {text.strip()[-300:]}"
            raise DevciError(msg)
        files = json.loads(out.read_text(encoding="utf-8"))["files"]
        rel = {os.path.relpath(self.clone / name, self.clone): d for name, d in files.items()}
        return {
            name: {k: d.get(k, []) for k in ("missing_lines", "missing_branches")}
            for name, d in rel.items()
            # outside the tree: a `scripts/` folder of the cwd of some child, not our code
            if not name.startswith("..") and (d.get("missing_lines") or d.get("missing_branches"))
        }

    def hunks(self, base: str) -> dict[str, list[tuple[int, int, int]]]:
        """File -> (old lines - new lines, first new line, new line count) per hunk since `base`."""
        out: dict[str, list[tuple[int, int, int]]] = {}
        path = ""
        diff = self.git("diff", "-U0", "--no-color", "--no-renames", base, "HEAD")
        for line in diff.splitlines():
            if line.startswith("+++ "):
                path = line[6:]
            elif m := re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line):
                old, start, new = int(m[1] or 1), int(m[2]), int(m[3] or 1)
                out.setdefault(path, []).append((old - new, start, new))
        return out

    def fast_tests(self, base: str) -> list[str]:
        """Source-scan files, touched tests and the tests that name a changed cct module."""
        changed = self.git("diff", "--name-only", "--diff-filter=d", base, "HEAD").split()
        spec = importlib.util.spec_from_file_location("devci_select", HERE / "select_tests.py")
        select = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        spec.loader.exec_module(select)  # type: ignore[union-attr]
        by_mod = select.module_tests(self.clone)
        tests = {f for f in changed if re.match(r"test/test_\w+\.py$", f)}
        for f in changed:
            if m := re.match(r"cct/(\w+)\.py$", f):
                tests |= by_mod.get(m[1], set())
        for t in (self.clone / "test").glob("test_*.py"):
            text = t.read_text(encoding="utf-8", errors="replace")
            if re.search(r"^pytestmark = pytest\.mark\.srcscan", text, re.MULTILINE):
                tests.add(f"test/{t.name}")
        return sorted(tests)

    def suite(self, base: dict[str, Any]) -> dict[str, Any]:
        """`make check`, re-runs and baseline filtering, without the diff."""
        steps, out = self.steps("check")
        ids = failed_ids(out)
        real, flakes, skipped = self.alone(ids, set(base.get("failed", [])))
        miss = self.missing()
        if "cov" in steps:
            if ids and re.search(r"\bcov\] Error 1$", out, re.MULTILINE):
                # the recipe stopped at pytest: the tests explain it, but the canary never ran
                steps.remove("cov")
                if self.sh(self.python, "scripts/cov_canary.py")[0]:
                    steps.append("cov-canary")
            elif not ids and miss and "Coverage failure:" in out:
                steps.remove("cov")  # below 100 %: judged line by line
        return {"failed": real, "flakes": flakes, "not_judged": skipped,
                "steps": steps, "miss": miss}  # fmt: skip

    def judge(self, main: str, base: dict[str, Any], res: dict[str, Any]) -> None:
        """Fill `res` for the merged tree at HEAD: fast stage, then full."""
        added = self.hunks(main)
        old_steps = set(base.get("steps", []))
        steps = self.steps(*FAST_STEPS)[0]
        tests = self.fast_tests(main)
        failed: list[str] = []
        miss: dict[str, Any] = {}
        if tests:
            rc, failed = self.pytest("-n", str(self.jobs), *COV, *tests)
            if rc not in (0, 1) and not failed:
                msg = f"pytest crashed (rc {rc})"
                raise DevciError(msg)
            miss = self.missing()
            if rc == 1 and not failed:
                steps.append("pytest")
        real, flakes, skipped = self.alone(failed, set(base.get("failed", [])))
        res.update(
            stage="fast", failed_tests=real, flakes=flakes, not_judged=skipped,
            uncovered=uncovered(miss, added),
            failed_steps=[s for s in steps if s not in old_steps],
        )  # fmt: skip
        res["not_judged"] += [f"step:{s}" for s in steps if s in old_steps]
        if res["failed_tests"] or res["uncovered"] or res["failed_steps"]:
            return
        full = self.suite(base)
        since = self.hunks(base["main"]) if base else {}
        res.update(
            stage="full",
            failed_tests=full["failed"],
            flakes=sorted({*res["flakes"], *full["flakes"]}),
            uncovered=sorted(
                {
                    *uncovered(full["miss"], added),
                    *newly_unrun(full["miss"], base.get("uncovered", {}), since),
                }
            ),
            failed_steps=[s for s in full["steps"] if s not in old_steps],
        )
        res["not_judged"] = sorted(
            {*res["not_judged"], *full["not_judged"],
             *(f"step:{s}" for s in full["steps"] if s in old_steps)}
        )  # fmt: skip

    def arms(self, main: str) -> dict[str, Any]:
        """Run the mutation arms of the changed files; the survivors do not change the verdict."""
        changed = self.git("diff", "--name-only", "--diff-filter=d", main, "HEAD").split()
        rc, out = self.sh(self.python, "-c", ARMS, *changed)
        found = re.search(r"^DEVCI-ARMS (.*)$", out, re.MULTILINE)
        if rc or not found:
            msg = f"mutation stage failed (rc {rc}): {out.strip()[-300:]}"
            raise DevciError(msg)
        return json.loads(found[1])

    def merge(self, pr: int, head: str) -> list[str]:
        """Merge the head into the checked-out main; the conflicting files, [] when clean."""
        try:
            who = ("-c", "user.name=devci", "-c", "user.email=devci@localhost")
            opts = ("-c", "commit.gpgsign=false", "merge", "-q", "--no-ff")
            self.git(*who, *opts, "-m", f"devci: PR {pr}", head)
        except DevciError:
            conflicts = self.git("diff", "--name-only", "--diff-filter=U").split()
            if not conflicts:
                raise
            return conflicts
        return []

    def write(self, name: str, data: dict[str, Any]) -> None:
        """Atomically replace a result file."""
        tmp = self.results / f".{name}.tmp"
        tmp.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
        tmp.replace(self.results / name)

    def baseline(self, main: str) -> dict[str, Any]:
        """What fails on plain main (the clone is at it) on this host."""
        t0 = time.time()
        self.log = self.results / "logs" / "baseline.log"
        self.log.write_text("", encoding="utf-8")
        self.preflight()
        got = self.suite({})
        data = {"main": main, "failed": got["failed"], "flakes": got["flakes"],
                "steps": got["steps"], "uncovered": got["miss"],
                "seconds": round(time.time() - t0), "log": str(self.log)}  # fmt: skip
        self.write("baseline.json", data)
        return data

    def run(self, pr: int, stale_ok: bool) -> dict[str, Any]:
        """Judge one PR head and write its record."""
        t0 = time.time()
        log = self.results / "logs" / f"pr-{pr}.log"
        res: dict[str, Any] = {
            "pr": pr, "head": None, "main": None, "tree": None, "verdict": "ERROR",
            "failed_tests": [], "flakes": [], "not_judged": [], "uncovered": [],
            "failed_steps": [], "log": str(log),
        }  # fmt: skip
        self.log = log
        record = f"pr-{pr}.json"
        # replaces the older verdict at once: a killed run must not leave a GREEN behind
        self.write(record, {**res, "error": "run did not finish"})
        try:
            log.write_text("", encoding="utf-8")
            res["main"] = main = self.prepare()
            self.git("fetch", "-q", "origin", f"+refs/pull/{pr}/head:refs/devci/pr")
            res["head"] = head = self.git("rev-parse", "refs/devci/pr")
            self.write(record, {**res, "error": "run did not finish"})
            if conflicts := self.merge(pr, head):
                res.update(verdict="CONFLICT", conflicts=conflicts)
            else:
                res["tree"] = self.git("rev-parse", "HEAD^{tree}")
                old = self.results / "baseline.json"
                base = json.loads(old.read_text(encoding="utf-8")) if old.exists() else {}
                if (base.get("main") != main or "uncovered" not in base) and not stale_ok:
                    self.checkout(main)
                    base = self.baseline(main)
                    self.log = log
                    self.checkout(main)
                    self.merge(pr, head)
                res["baseline_main"] = base.get("main")
                self.preflight()
                self.judge(main, base, res)
                red = res["failed_tests"] or res["uncovered"] or res["failed_steps"]
                if self.mutations == "diff":
                    res["mutations"] = self.arms(main)
                res["verdict"] = "RED" if red else "GREEN"
        except Exception as exc:  # noqa: BLE001 - whatever broke, the record says ERROR
            res["error"] = f"{type(exc).__name__}: {exc}"
        res["seconds"] = round(time.time() - t0)
        self.write(record, res)
        return res


def unrun(d: dict[str, list[Any]]) -> list[tuple[int, int | None]]:
    """(line, None) per unrun line and (from, to) per unrun branch of one file."""
    lines = [(n, None) for n in d.get("missing_lines", [])]
    return lines + [(a, b) for a, b in d.get("missing_branches", [])]


def label(name: str, a: int, b: int | None) -> str:
    """name:line or name:from->to."""
    return f"{name}:{a}" if b is None else f"{name}:{a}->{b}"


def uncovered(miss: dict[str, Any], added: dict[str, list[tuple[int, int, int]]]) -> list[str]:
    """Unrun lines and branches that start on a line the PR added (diff coverage)."""
    out = []
    for name, d in sorted(miss.items()):
        hunks = added.get(name, [])
        out += [label(name, a, b) for a, b in unrun(d) if old_line(hunks, a) is None]
    return out


def old_line(hunks: list[tuple[int, int, int]], n: int) -> int | None:
    """Where line `n` of the new file was in the old one; None when the diff added it."""
    shift = 0
    for delta, start, count in hunks:
        if start <= n < start + count:
            return None
        if n > start + max(count - 1, 0):
            shift += delta
    return n + shift


def newly_unrun(
    miss: dict[str, Any], before: dict[str, Any], since: dict[str, list[tuple[int, int, int]]]
) -> list[str]:
    """Everything unrun now that ran (or did not exist) on main, in any file."""
    out = []
    for name, d in sorted(miss.items()):
        hunks = since.get(name, [])
        had = set(unrun(before.get(name, {})))
        for a, b in unrun(d):
            was = old_line(hunks, a)
            to = b  # a branch may leave the block (negative: the block's first line)
            if b is not None and (end := old_line(hunks, abs(b))) is not None:
                to = end if b >= 0 else -end
            if was is None or (was, to) not in had:
                out.append(label(name, a, b))
    return out


def failed_ids(out: str) -> list[str]:
    """Test ids from pytest's short summary (FAILED and ERROR lines)."""
    marker = "short test summary info"
    summary = out.rpartition(marker)[2] if marker in out else ""  # nested output comes first
    ids = re.findall(r"^(?:FAILED|ERROR) (\S+\.py(?:::[^\n]*?)?)(?: - .*)?$", summary, re.MULTILINE)
    return sorted(set(ids))


def git_env() -> dict[str, str]:
    """The caller's environment without GIT_*: a GIT_DIR from a hook would aim us elsewhere."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def default_url() -> str:
    """The URL of this repo's GitHub remote, '' when there is none."""
    for remote in ("github", "origin"):
        p = subprocess.run(
            ["git", "-C", str(HERE), "remote", "get-url", remote],
            capture_output=True, text=True, check=False, env=git_env(),
        )  # fmt: skip
        if p.returncode == 0:
            return p.stdout.strip()
    return ""


def cpu_set(spec: str) -> set[int]:
    """'0-3,6' -> {0,1,2,3,6}."""
    out: set[int] = set()
    for part in spec.split(","):
        lo, _, hi = part.partition("-")
        out.update(range(int(lo), int(hi or lo) + 1))
    return out


def main(argv: list[str]) -> int:
    """CLI entry; see the module docstring."""
    ap = argparse.ArgumentParser(prog="devci", description="one-shot shadow CI")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--clone", default="~/Agent/cct/cct-devci")
    common.add_argument("--results", help="default: <clone>-results")
    common.add_argument("--url", default=None, help="default: this repo's GitHub remote")
    common.add_argument(
        "--cpus", required=True, help="e.g. 0-3; '' = keep the affinity (no default: hosts differ)"
    )
    common.add_argument("--nice", type=int, default=15)
    common.add_argument("--jobs", type=int, default=6)
    common.add_argument("--make", default="make")
    common.add_argument("--python", default="python3")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("baseline", parents=[common]).set_defaults(mutations="none")
    r = sub.add_parser("run", parents=[common])
    r.add_argument("--pr", type=int, required=True)
    r.add_argument("--mutations", choices=("none", "diff"), default="none")
    r.add_argument("--stale-ok", action="store_true", help="do not refresh a stale baseline")
    a = ap.parse_args(argv)
    try:
        return dispatch(a)
    except Exception as exc:  # noqa: BLE001 - a crash must not exit with RED's code
        print(f"devci: {type(exc).__name__}: {exc}", file=sys.stderr)
        return CODES["ERROR"]


def dispatch(a: argparse.Namespace) -> int:
    """Limit ourselves, take the results lock, run the command."""
    a.url = a.url or default_url()
    if a.cpus and (cpus := cpu_set(a.cpus) & os.sched_getaffinity(0)):
        os.sched_setaffinity(0, cpus)
    os.nice(max(0, a.nice - os.nice(0)))
    runner = Runner(a)
    (runner.results / "logs").mkdir(parents=True, exist_ok=True)
    with (runner.results / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if a.cmd == "run":
            res = runner.run(a.pr, a.stale_ok)
            print(json.dumps(res, indent=1))
            return CODES[res["verdict"]]
        runner.log.write_text("", encoding="utf-8")
        print(json.dumps(runner.baseline(runner.prepare()), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
