#!/usr/bin/env python3
"""The OPTIMIZE suite runner: every bench under bench/optimize/<dimension>/, ONE AT A TIME, one dated report.

    bench/optimize/run.sh                      # everything, nice'd, waits for a quiet box before each bench
    bench/optimize/run.sh --list               # what would run, with timeouts and needs; runs nothing
    bench/optimize/run.sh --only core,send     # some dimensions; --only tests/bench_tier_budget.py = one bench
    bench/optimize/run.sh --max-load 6 --wait 3600

This is the weekly / deep-perf tier. It is NOT a gate: nothing here blocks a merge (see README.md for
the tiers and the rule for what may go into the gate).

What is a bench: every `*.py` or `*.sh` directly inside `bench/optimize/<dimension>/` whose name does
not start with `_` (helpers) or `.`. No registration. A bench exits 0 when it could measure and its
correctness checks hold; timings never fail a bench unless the bench itself decides so (`--strict`).

Optional header, anywhere in the first 60 lines of the bench, read by this runner:

    # optimize: timeout=1800 needs=browser args="--n 5 --strict"

    timeout=<s>      wall limit for this bench (default 900); over it the whole process group is killed
    needs=browser    skipped (reported, never silent) when the interpreter cannot import playwright
    needs=model      calls a model: REFUSED unless --allow-model (ask the maintainer first)
    needs=live       reads live state (the real DB, the real dash): skipped with --no-live
    args="..."       extra arguments for the weekly run

Guards, because the numbers are worthless on a busy box and the box is shared:
  * one runner at a time (flock on <out>/.lock); a second one exits 2 at once;
  * before EVERY bench it waits until the 1-minute load is under --max-load (default: half the cores)
    and no gate run is active (~/.cct-gate/active), up to --wait seconds, else the bench is BLOCKED
    (reported, exit code untouched: a busy box is not a regression);
  * every bench runs under `nice -n 10` (and `ionice -c3` where present), in its own process group,
    and that group is killed when the bench ends or times out. Nothing is ever killed by pattern.

Report: <out>/<YYYY-MM-DD_HHMM>/REPORT.md, report.json and one log per bench; <out> defaults to
~/.cct/optimize-reports (CCT_OPTIMIZE_OUT). Each row is compared with the previous report: a bench that
went from ok to FAIL, or whose wall time grew by more than half, is marked.

Exit: 0 = every bench that ran is ok; 1 = a bench FAILED or TIMED OUT; 2 = nothing could run
(runner busy, bad usage, or every bench blocked). Stdlib only, python >= 3.10.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
DEFAULT_TIMEOUT = 900
GATE_LOCK_STALE = 1800  # the same ceiling _scripts/gate.sh uses for its own marker
SLOWER = 1.5  # wall time against the previous report that earns a mark
NEEDS = ("browser", "model", "live")


def discover(root: str) -> list[dict]:
    """Every bench under root/<dimension>/, sorted, with its header options."""
    out = []
    for dim in sorted(os.listdir(root)):
        d = os.path.join(root, dim)
        if dim.startswith(("_", ".")) or not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            path = os.path.join(d, name)
            if name.startswith(("_", ".")) or not name.endswith((".py", ".sh")) or not os.path.isfile(path):
                continue
            out.append({"id": f"{dim}/{name}", "dim": dim, "name": name, "path": path, **header(path)})
    return out


def header(path: str) -> dict:
    """timeout / needs / args from the `# optimize:` lines of one bench (see the module docstring)."""
    opt: dict = {"timeout": DEFAULT_TIMEOUT, "needs": [], "args": [], "bad": ""}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = [next(fh, "") for _ in range(60)]
    except OSError as e:
        opt["bad"] = str(e)
        return opt
    for line in lines:
        s = line.strip()
        if not s.startswith("#") or not s.lstrip("# ").startswith("optimize:"):
            continue
        try:
            words = shlex.split(s.split("optimize:", 1)[1])
        except ValueError as e:
            opt["bad"] = f"header: {e}"
            continue
        for w in words:
            k, _, v = w.partition("=")
            if k == "timeout" and v.isdigit() and int(v) > 0:
                opt["timeout"] = int(v)
            elif k == "needs" and v and all(n in NEEDS for n in v.split(",")):
                opt["needs"] += v.split(",")
            elif k == "args":
                opt["args"] += shlex.split(v)
            else:
                opt["bad"] = f"header: unknown option {w!r}"
    return opt


def selected(benches: list[dict], only: list[str], skip: list[str]) -> list[dict]:
    """--only / --skip take a dimension, `dim/file`, or a bare file name."""

    def hit(b: dict, pats: list[str]) -> bool:
        return any(p in (b["dim"], b["id"], b["name"]) for p in pats)

    return [b for b in benches if (not only or hit(b, only)) and not hit(b, skip)]


def load1() -> float:
    return os.getloadavg()[0]


def gate_active(home: str, now: float) -> str:
    """The marker of a gate run in flight on this box ('' when none): the two must not overlap."""
    d = os.path.join(home, ".cct-gate", "active")
    try:
        names = os.listdir(d)
    except OSError:
        return ""
    for n in sorted(names):
        try:
            if now - os.stat(os.path.join(d, n)).st_mtime < GATE_LOCK_STALE:
                return n
        except OSError:
            continue
    return ""


def wait_quiet(max_load: float, wait_s: float, home: str, sleep=time.sleep, clock=time.monotonic, load=load1) -> tuple[bool, str]:
    """(quiet, why not). Polls every 15 s until the load is under the limit and no gate is active."""
    end = clock() + wait_s
    while True:
        cur, gate = load(), gate_active(home, time.time())
        if cur < max_load and not gate:
            return True, ""
        why = f"gate run {gate} is active" if gate else f"load {cur:.1f} is not under {max_load:g}"
        if clock() >= end:
            return False, why
        sleep(min(15.0, max(0.0, end - clock())))


def has_playwright(python: str) -> bool:
    return subprocess.run([python, "-c", "import playwright"], capture_output=True, check=False).returncode == 0


def command(b: dict, python: str) -> list[str]:
    pre = ["nice", "-n", "10"]
    if shutil.which("ionice"):
        pre += ["ionice", "-c3"]
    return [*pre, *([python] if b["name"].endswith(".py") else ["bash"]), b["path"], *b["args"]]


def kill_group(p: subprocess.Popen, grace: float = 10.0) -> None:
    """Stop the bench and everything it started: its own process group, never a pattern."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        if sig == signal.SIGTERM:
            try:
                p.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass


def run_bench(b: dict, python: str, outdir: str) -> dict:
    """Run one bench to its end or its timeout; the log holds everything it printed."""
    logdir = os.path.join(outdir, b["dim"])
    os.makedirs(logdir, exist_ok=True)
    log = os.path.join(logdir, os.path.splitext(b["name"])[0] + ".log")
    env = dict(os.environ, CCT_OPTIMIZE="1", CCT_OPTIMIZE_OUT=logdir, PYTHONDONTWRITEBYTECODE="1")
    l0, t0 = load1(), time.monotonic()
    with open(log, "w", encoding="utf-8") as fh:
        p = subprocess.Popen(command(b, python), cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            rc = p.wait(timeout=b["timeout"])
            verdict = "ok" if rc == 0 else "FAIL"
        except subprocess.TimeoutExpired:
            rc, verdict = None, "TIMEOUT"
        finally:
            kill_group(p)
    return {"verdict": verdict, "rc": rc, "wall": round(time.monotonic() - t0, 1), "load_before": round(l0, 1), "load_after": round(load1(), 1), "log": log}


def tail(path: str, n: int) -> list[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return [ln.rstrip() for ln in fh.read().splitlines() if ln.strip()][-n:]
    except OSError:
        return []


def previous(out: str, stamp: str) -> dict:
    """bench id -> its row in the newest earlier report ({} when this is the first)."""
    try:
        older = sorted(d for d in os.listdir(out) if d < stamp and os.path.isfile(os.path.join(out, d, "report.json")))
    except OSError:
        return {}
    if not older:
        return {}
    try:
        with open(os.path.join(out, older[-1], "report.json"), encoding="utf-8") as fh:
            return {r["id"]: r for r in json.load(fh)["benches"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def versus(row: dict, old: dict | None) -> str:
    """One short phrase: how this row compares with the same bench in the previous report."""
    if not old:
        return "new"
    if old.get("verdict") != row["verdict"]:
        return f"was {old.get('verdict')}" + (" REGRESSED" if old.get("verdict") == "ok" and row["verdict"] in ("FAIL", "TIMEOUT") else "")
    ow = old.get("wall") or 0
    if row["verdict"] == "ok" and ow >= 5 and row["wall"] > ow * SLOWER:
        return f"SLOWER {ow:g}s -> {row['wall']:g}s"
    return "same"


def git_sha() -> str:
    r = subprocess.run(["git", "-C", REPO, "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True, check=False)
    return r.stdout.strip() or "unknown"


def write_report(outdir: str, meta: dict, rows: list[dict]) -> str:
    with open(os.path.join(outdir, "report.json"), "w", encoding="utf-8") as fh:
        json.dump({**meta, "benches": rows}, fh, indent=1)
        fh.write("\n")
    count: dict[str, int] = {}
    for r in rows:
        count[r["verdict"]] = count.get(r["verdict"], 0) + 1
    md = [
        f"# OPTIMIZE suite report {meta['stamp']}",
        "",
        f"commit `{meta['sha']}` on {meta['host']} ({meta['cores']} cores), load at start {meta['load_start']}, wall {meta['wall']} s.",
        "Result: " + ", ".join(f"{v} {k}" for k, v in sorted(count.items())) + ".",
        "",
        "| bench | verdict | wall s | load before -> after | vs previous | last line |",
        "|---|---|---:|---|---|---|",
    ]
    for r in rows:
        last = (r.get("note") or (tail(r["log"], 1) or [""])[0]).replace("|", "/")[:140]
        loads = f"{r['load_before']} -> {r['load_after']}" if "load_before" in r else ""
        md.append(f"| {r['id']} | {r['verdict']} | {r.get('wall', '')} | {loads} | {r['vs']} | {last} |")
    for r in rows:
        if r["verdict"] in ("FAIL", "TIMEOUT"):
            md += ["", f"## {r['id']}: {r['verdict']} (rc {r['rc']}, {r['wall']} s)", "", "```", *tail(r["log"], 25), "```"]
    md += ["", "Logs: one `<dimension>/<bench>.log` per bench next to this file. A run at a high load is an upper bound, not a number to compare."]
    path = os.path.join(outdir, "REPORT.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(md) + "\n")
    return path


def parse(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="bench/optimize/run.sh", description="Run the OPTIMIZE benches one at a time and write a dated report.")
    ap.add_argument("--list", action="store_true", help="print what would run and exit")
    ap.add_argument("--only", action="append", default=[], help="dimension, dim/file or file; comma list, repeatable")
    ap.add_argument("--skip", action="append", default=[], help="same forms as --only")
    ap.add_argument("--max-load", type=float, default=max(2.0, (os.cpu_count() or 4) / 2), help="start a bench only under this 1-minute load (default: half the cores)")
    ap.add_argument("--wait", type=float, default=1800.0, help="seconds to wait for a quiet box before each bench (default 1800)")
    ap.add_argument("--allow-model", action="store_true", help="also run benches marked needs=model (they spend tokens)")
    ap.add_argument("--no-live", action="store_true", help="skip benches marked needs=live")
    ap.add_argument("--out", default=os.environ.get("CCT_OPTIMIZE_OUT") or os.path.join(os.path.expanduser("~"), ".cct", "optimize-reports"))
    ap.add_argument("--root", default=HERE, help=argparse.SUPPRESS)  # the runner's own test points this at a throwaway tree
    a = ap.parse_args(argv)
    a.only = [x for v in a.only for x in v.split(",") if x]
    a.skip = [x for v in a.skip for x in v.split(",") if x]
    return a


def main(argv: list[str]) -> int:
    a = parse(argv)
    python = os.environ.get("CCT_OPTIMIZE_PYTHON") or sys.executable
    benches = selected(discover(a.root), a.only, a.skip)
    if a.list:
        for b in benches:
            print(f"{b['id']:48} timeout={b['timeout']}s needs={','.join(b['needs']) or '-'} args={shlex.join(b['args']) or '-'}" + (f"  BAD {b['bad']}" if b["bad"] else ""))
        print(f"# {len(benches)} benches")
        return 0
    if not benches:
        print("optimize: no bench matches", file=sys.stderr)
        return 2
    os.makedirs(a.out, exist_ok=True)
    lock = open(os.path.join(a.out, ".lock"), "w")  # noqa: SIM115  (held for the whole run)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("optimize: another optimize run holds the lock; one at a time", file=sys.stderr)
        return 2
    stamp = time.strftime("%Y-%m-%d_%H%M")
    outdir = os.path.join(a.out, stamp)
    os.makedirs(outdir, exist_ok=True)
    old = previous(a.out, stamp)
    home = os.path.expanduser("~")
    browser: bool | None = None
    meta = {"stamp": stamp, "sha": git_sha(), "host": socket.gethostname(), "cores": os.cpu_count(), "load_start": round(load1(), 1)}
    rows: list[dict] = []
    t0 = time.monotonic()
    for b in benches:
        row = {"id": b["id"], "rc": None}
        if b["bad"]:
            row.update(verdict="FAIL", wall=0, note=f"unreadable bench header: {b['bad']}", log="")
        elif "model" in b["needs"] and not a.allow_model:
            row.update(verdict="SKIP", note="needs=model: not run without --allow-model")
        elif "live" in b["needs"] and a.no_live:
            row.update(verdict="SKIP", note="needs=live: skipped by --no-live")
        else:
            if "browser" in b["needs"] and browser is None:
                browser = has_playwright(python)
            if "browser" in b["needs"] and not browser:
                row.update(verdict="SKIP", note=f"needs=browser: {python} cannot import playwright (set CCT_OPTIMIZE_PYTHON)")
            else:
                quiet, why = wait_quiet(a.max_load, a.wait, home)
                if quiet:
                    print(f"optimize: run   {b['id']} (timeout {b['timeout']} s, load {load1():.1f})", flush=True)
                    row.update(run_bench(b, python, outdir))
                else:
                    row.update(verdict="BLOCKED", note=f"box not quiet after {a.wait:g} s: {why}")
        row["vs"] = versus(row, old.get(b["id"])) if row["verdict"] in ("ok", "FAIL", "TIMEOUT") else ""
        rows.append(row)
        print(f"optimize: {row['verdict']:7} {b['id']} {row.get('wall', '')} {row.get('note', '')} {row['vs']}".rstrip(), flush=True)
    meta["wall"] = round(time.monotonic() - t0)
    print(f"optimize: report {write_report(outdir, meta, rows)}", flush=True)
    verdicts = {r["verdict"] for r in rows}
    if verdicts & {"FAIL", "TIMEOUT"}:
        return 1
    return 0 if "ok" in verdicts else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
