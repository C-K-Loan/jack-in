#!/usr/bin/env python3
"""The whole dash suite, sharded across N worker processes. Same contract as run_all.sh.

One line per test file, the format the gate scripts grep (reviews/waitgate.sh, fastbatch.sh,
the gate script): `ok    tests/test_x.py` or `FAIL  tests/test_x.py` followed by the last 8 lines of its
output, then `ALL GREEN` or `SOME FAILED`, and exit 0 / 1 (2 = no tests / bad usage). Lines come
in COMPLETION order, each file's line and failure tail printed together, never interleaved.

Scheduling: files are handed out longest-first from a shared queue (greedy, so the workers end
together without a precomputed plan). Durations come from tests/durations.json (seconds per file,
seeded from a measured run); a file not in it counts as DEFAULT_COST so a new test starts early.
`--record PATH` (or CCT_DASH_DURATIONS_OUT) writes this run's durations back, merged over the old.

Skips are counted, never silent: a file that prints a line starting with `skip` (no Playwright, no
tailscale, ...) exits 0 and still gets its `ok` line, so a box without Playwright used to print
ALL GREEN having run no browser test at all. The summary now ends with one `# skipped:` line naming
those files. ANY skip line (starts with `skip`, or says `skipped` outside an ok / FAIL result) makes its file a FAIL unless it is in ALLOWED_SKIPS (that file, that reason), or it is a
missing-Playwright skip and the host opts in with CCT_DASH_ALLOW_NO_BROWSER=1; each allowed skip prints `skip  tests/x.py: <reason>`.

Quarantine: a whole file listed in test/quarantine.txt (`dash/tests/test_x.py  # date owner why`) still
runs, but its failure prints `QUARANTINED FAIL tests/x.py` and does not turn the run red; a count line
`QUARANTINED: failed=M run=N` follows. CCT_QUARANTINE_STRICT=1 (the nightly's 20x) makes it block again.

Home audit: each file runs under tests/_homeaudit.py and FAILS if it reads the real home folder.

Isolation: every test file already gets its own sandbox (CCT_DIR, profile, db, dock, favs from
_bootstrap.py) and its own port (_port.free_port). Each worker also gets a private TMPDIR so
tempfile-based paths never meet. Jobs: --jobs N, CCT_DASH_JOBS, default 4 (1 = the old serial loop).

    python3 tests/run_sharded.py [--jobs N] [--record PATH] [tests/test_x.py ...]
"""

from __future__ import annotations

import datetime
import fnmatch
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

import _homeaudit

HERE = os.path.dirname(os.path.abspath(__file__))
DASH = os.path.dirname(HERE)
TIMEOUT = float(os.environ.get("CCT_DASH_FILE_TIMEOUT", "300"))  # per file, as the serial loop had
DEFAULT_COST = 20.0
DEFAULT_JOBS = 4
TAIL = 8
ALLOW_NO_BROWSER = os.environ.get("CCT_DASH_ALLOW_NO_BROWSER", "") == "1"
NO_PLAYWRIGHT = ("no playwright", "playwright not installed")  # what a test prints when the import failed
# (file, start of its skip line): skips that are a known property of a host, not a hole. Add here only with the reason.
ALLOWED_SKIPS = (
    ("tests/test_page_assets.py", "skip node --check of the real script: this node is older than 14"),  # gate lane 2 has node 12
    ("tests/test_plugins_dash.py", "dash: plugin "),  # that file loads broken plugins on purpose: the loader's "... skipped: <why>" lines
)


def skip_lines(out: str) -> list[str]:
    """The lines a test printed to say it skipped something: they start with `skip`, or say `skipped` and are not an `ok` / `FAIL` result."""
    lines = (ln.strip() for ln in (out or "").splitlines())
    return [ln for ln in lines if ln.lower().startswith("skip") or (re.search(r"\bskipped\b", ln, re.I) and not re.match(r"(ok|FAIL)\b", ln))]


def skip_allowed(test: str, line: str) -> bool:
    if ALLOW_NO_BROWSER and any(w in line.lower() for w in NO_PLAYWRIGHT):
        return True
    return any(test == t and line.startswith(start) for t, start in ALLOWED_SKIPS)


def discover(args: list[str]) -> list[str]:
    """`tests/test_x.py` names relative to dash/ (the form the gate greps), sorted."""
    if args:
        return [a if a.startswith("tests/") else f"tests/{os.path.basename(a)}" for a in args]
    return sorted(f"tests/{f}" for f in os.listdir(HERE) if f.startswith("test_") and f.endswith(".py"))


def load_costs(path: str) -> dict[str, float]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {k: float(v) for k, v in data.items() if isinstance(v, (int, float))}


def order(tests: list[str], costs: dict[str, float]) -> list[str]:
    """Longest first (unknown files count DEFAULT_COST), ties by name: a stable plan."""
    return sorted(tests, key=lambda t: (-costs.get(t, DEFAULT_COST), t))


_SIGS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
_live: set[subprocess.Popen] = set()
_live_lock = threading.Lock()


def _unblock() -> None:
    """Runs in the child: the runner blocks the stop signals (to receive them by sigwaitinfo), and a
    mask survives exec, so a test would otherwise be unable to SIGTERM its own server."""
    signal.pthread_sigmask(signal.SIG_UNBLOCK, _SIGS)


def _kill_group(p: subprocess.Popen) -> None:
    """Stop one test file and what it started (its own session = its own process group)."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _watch_signals(root: str) -> None:
    """Name who stopped us, then stop ONLY our own test processes (never by pattern) and exit 128+sig.

    A bare `EXIT=143` in a gate log says nothing about the sender; si_pid does."""
    info = signal.sigwaitinfo(_SIGS)
    who = f"pid {info.si_pid} uid {info.si_uid}"
    try:
        with open(f"/proc/{info.si_pid}/cmdline", "rb") as fh:
            who += " " + fh.read().replace(b"\0", b" ").decode(errors="replace").strip()[:200]
    except OSError:
        who += " (gone)"
    print(f"run_sharded: {signal.Signals(info.si_signo).name} from {who}; stopping own workers", flush=True)
    with _live_lock:
        for p in list(_live):
            _kill_group(p)
    shutil.rmtree(root, ignore_errors=True)  # os._exit skips every other cleanup
    os._exit(128 + info.si_signo)


def flaky_active(test: str, today: "datetime.date | None" = None) -> bool:
    """G8: True when `tests/x.py` matches an UNEXPIRED entry of tests/flaky.json (one rerun)."""
    today = today or datetime.date.today()
    try:
        with open(os.path.join(HERE, "flaky.json"), encoding="utf-8") as fh:
            entries = json.load(fh)
    except (OSError, ValueError):
        return False
    return any(
        fnmatch.fnmatchcase(test, e["test"]) and datetime.date.fromisoformat(e["expires"]) >= today
        for e in entries
    )


def quarantined() -> set[str]:
    """`tests/x.py` names test/quarantine.txt lists for dash, empty under CCT_QUARANTINE_STRICT=1."""
    if os.environ.get("CCT_QUARANTINE_STRICT") == "1":
        return set()
    try:
        with open(os.path.join(os.path.dirname(DASH), "test", "quarantine.txt"), encoding="utf-8") as fh:
            words = [ln.split() for ln in fh]
    except OSError:
        return set()
    return {w[0][len("dash/") :] for w in words if w and w[0].startswith("dash/tests/")}


def keep_failed_output(test: str, out: str | None) -> None:
    """CCT_DASH_FAIL_DIR: keep the FULL output of every failing attempt (the printed tail is only the last TAIL lines), flaky first
    attempts included, so a flake can be diagnosed after the run. One file per attempt; never fatal."""
    d = os.environ.get("CCT_DASH_FAIL_DIR", "")
    if not d:
        return
    try:
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"{test.replace('/', '_')}.{time.time_ns()}.log"), "w", encoding="utf-8") as f:
            f.write(out or "")
    except OSError:
        pass


def run_one(test: str, tmpdir: str) -> tuple[bool, str, float, list[str]]:
    """(passed, output tail, seconds, skip lines) for one file, run exactly like the serial gate loop."""
    t0 = time.monotonic()
    report = os.path.join(tmpdir, "home-reads")
    if os.path.exists(report):
        os.remove(report)
    env = dict(os.environ, TMPDIR=tmpdir, **{_homeaudit.REPORT_ENV: report})
    p = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "_homeaudit.py"), test],
        cwd=DASH,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
        preexec_fn=_unblock,
    )
    with _live_lock:
        _live.add(p)
    try:
        out, _ = p.communicate(timeout=TIMEOUT)
        ok = p.returncode == 0
    except subprocess.TimeoutExpired:
        _kill_group(p)
        got, _ = p.communicate()
        ok, out = False, (got or "") + f"\nTIMEOUT {TIMEOUT:g}s"
    finally:
        with _live_lock:
            _live.discard(p)
        _kill_group(p)  # servers a finished file leaked
    skips = skip_lines(out)
    refused = [s for s in skips if not skip_allowed(test, s)]
    if ok and refused:
        why = "skip not allowed (ALLOWED_SKIPS in run_sharded.py; CCT_DASH_ALLOW_NO_BROWSER=1 allows a missing browser on a host)"
        ok, out = False, (out or "") + f"\n{why}: {'; '.join(refused)}"
    hits = []
    if os.path.exists(report):
        with open(report, encoding="utf-8", errors="replace") as fh:
            hits = fh.read().splitlines()
    for why in _homeaudit.judge(test, hits, _homeaudit.homes()):
        ok, out = False, (out or "") + f"\n{why}"
    if not ok:
        keep_failed_output(test, out)
    return ok, "\n".join((out or "").rstrip().splitlines()[-TAIL:]), time.monotonic() - t0, skips


def main(argv: list[str]) -> int:
    jobs = int(os.environ.get("CCT_DASH_JOBS", DEFAULT_JOBS))
    record = os.environ.get("CCT_DASH_DURATIONS_OUT", "")
    red = ""
    files: list[str] = []
    it = iter(argv)
    for a in it:
        if a == "--jobs":
            jobs = int(next(it, "0"))
        elif a == "--record":
            record = next(it, "")
        elif a == "--red":  # a JSON list of the red files, written when all have run
            red = next(it, "")
        elif a.startswith("-"):
            print(f"run_sharded: unknown option {a}", file=sys.stderr)
            return 2
        else:
            files.append(a)
    tests = discover(files)
    if not tests or jobs < 1:
        print("run_sharded: nothing to run (or --jobs < 1)", file=sys.stderr)
        return 2
    seed = os.path.join(HERE, "durations.json")
    costs = load_costs(seed)
    todo: queue.Queue[str] = queue.Queue()
    for t in order(tests, costs):
        todo.put(t)
    root = tempfile.mkdtemp(prefix="cctdash-shard-")
    signal.pthread_sigmask(signal.SIG_BLOCK, _SIGS)  # before any thread exists, so all inherit it
    threading.Thread(target=_watch_signals, args=(root,), daemon=True).start()
    lock = threading.Lock()
    failed: list[str] = []
    listed = quarantined() & set(tests)
    held: list[str] = []
    took: dict[str, float] = {}
    skipped: dict[str, str] = {}

    def worker(n: int) -> None:
        tmp = os.path.join(root, f"w{n}")
        os.makedirs(tmp)
        while True:
            try:
                t = todo.get_nowait()
            except queue.Empty:
                return
            ok, tail, secs, skips = run_one(t, tmp)
            flake = False
            if not ok and flaky_active(t):  # G8: the listed load-sensitive files get ONE rerun
                ok, tail, again, skips = run_one(t, tmp)
                secs += again
                flake = ok
            with lock:
                if skips:
                    skipped[t] = "; ".join(skips)
                took[t] = max(0.1, round(secs, 1))
                apart = not ok and t in listed  # no `FAIL ` line and no tail: the gate greps both
                print(f"QUARANTINED FAIL {t}" if apart else f"{'ok   ' if ok else 'FAIL '} {t}", flush=True)
                if ok and skips:
                    print(f"skip  {t}: {skipped[t]}", flush=True)
                if flake:  # the line the gate greps stays `ok`; this one reports it
                    print(f"FLAKE {t}: failed once, passed on the rerun", flush=True)
                if apart:
                    held.append(t)
                elif not ok:
                    failed.append(t)
                    print(tail, flush=True)

    t0 = time.monotonic()
    threads = [threading.Thread(target=worker, args=(n,)) for n in range(min(jobs, len(tests)))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    shutil.rmtree(root, ignore_errors=True)
    if record:
        merged = {**costs, **took}
        with open(record, "w", encoding="utf-8") as fh:
            json.dump(dict(sorted(merged.items())), fh, indent=1)
            fh.write("\n")
    print(f"# {len(tests)} files, {jobs} workers, {time.monotonic() - t0:.0f}s", flush=True)
    if skipped:
        nopw = sum("playwright" in v.lower() for v in skipped.values())
        names = " ".join(sorted(skipped))
        print(f"# skipped: {len(skipped)} of {len(tests)} files printed a skip line ({nopw} for missing Playwright): {names}", flush=True)
    if listed:
        print(f"QUARANTINED: failed={len(held)} run={len(listed)}", flush=True)
    if red:
        with open(red, "w", encoding="utf-8") as fh:
            json.dump(sorted(failed), fh)
    print("SOME FAILED" if failed else "ALL GREEN", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
