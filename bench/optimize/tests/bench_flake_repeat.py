#!/usr/bin/env python3
# optimize: timeout=3600 needs=browser
"""Flake repeat (tests): pass rate and wall-time spread of the dash test files that go red under load.

The gate runs every dash file once, four at a time, next to the core leg. A file that is green alone
and red in the gate costs a whole rerun (13 min), and today the only record of it is a memory note.
The core suite has a 20x flake leg in `_scripts/gate.sh` (lanes review and nightly); the dash suite
has nothing. This bench is that leg for dash.

What it does: each file runs N times (default 5), ALONE and serial, exactly as the gate starts it
(`python3 tests/<file>`). Then the same files run N times with `--stress K` busy processes beside
them (default K = half the cores, capped at 8) to imitate the gate's own load. Per file it prints

  alone   passes / runs, wall min / median / max
  loaded  passes / runs, wall min / median / max, and the last line of a failing run

A file that fails ALONE is a broken test. A file that fails only LOADED has a timing assumption: the
fix is a condition wait instead of a fixed one, never a rerun. `spread` (max / min) over 2 alone also
marks a file that waits on a timer instead of a condition.

Default files: the ones seen red in stored gate logs and in the fleet notes (voice, prompts, ui suite,
cells, hotkeys, chat compact, report actions). `--files a,b` picks others, `--all-browser` takes every
file that uses Playwright (hours: deep work only).

It starts fixture-mode dashboards on loopback only, no agent, no cct send, no model. The busy
processes are this script's own children (pure Python loops, nice 19) and are killed by pid at the end.
Runtime: about 25 min for the default set at N=5 (2 x 5 x about 150 s). Exit 0 when it measured;
`--strict` exits 1 when any file failed alone.

    nice python3 bench/optimize/tests/bench_flake_repeat.py [--n 5] [--stress 8] [--files test_a.py,test_b.py] [--no-loaded] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import statistics
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
DASH = os.path.join(REPO, "dash")
FILE_TIMEOUT = 300.0
DEFAULT_FILES = (
    "test_voice_fire_forget.py",
    "test_voice_live.py",
    "test_prompts_ui.py",
    "test_ui_suite.py",
    "test_cells.py",
    "test_hotkeys_mac.py",
    "test_chat_compact.py",
    "test_report_actions.py",
)
BURN = "import os\nos.nice(19)\nwhile True:\n    sum(i * i for i in range(20000))\n"


def once(name: str, tmp: str) -> tuple[bool, float, str]:
    """(passed, seconds, last output line) for one run of one file, started like the gate starts it."""
    t0 = time.monotonic()
    p = subprocess.Popen([sys.executable, f"tests/{name}"], cwd=DASH, env=dict(os.environ, TMPDIR=tmp), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=FILE_TIMEOUT)
        ok = p.returncode == 0
    except subprocess.TimeoutExpired:
        ok, out = False, f"TIMEOUT {FILE_TIMEOUT:g}s"
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)  # the file's own group: its server and browser
        except (ProcessLookupError, PermissionError):
            pass
        if p.poll() is None:
            p.communicate()
    lines = [ln for ln in (out or "").splitlines() if ln.strip()]
    return ok, time.monotonic() - t0, (lines[-1][:200] if lines else "")


def series(name: str, n: int, tmp: str) -> dict:
    runs = [once(name, tmp) for _ in range(n)]
    walls = [r[1] for r in runs]
    fails = [r[2] for r in runs if not r[0]]
    return {
        "passes": sum(r[0] for r in runs),
        "runs": n,
        "min": round(min(walls), 1),
        "median": round(statistics.median(walls), 1),
        "max": round(max(walls), 1),
        "spread": round(max(walls) / max(min(walls), 0.1), 2),
        "fail_tail": fails[-1] if fails else "",
        "skipped": any("skip" in r[2].lower() for r in runs if r[0]),
    }


def show(tag: str, name: str, s: dict) -> None:
    mark = "" if s["passes"] == s["runs"] else "  <-- RED"
    print(f"{tag:6} {name:34} {s['passes']}/{s['runs']}  wall {s['min']:g} / {s['median']:g} / {s['max']:g} s  spread {s['spread']:g}{mark}", flush=True)
    if s["fail_tail"]:
        print(f"       last failing line: {s['fail_tail']}")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--n", type=int, default=5, help="runs per file and per mode (default 5)")
    ap.add_argument("--stress", type=int, default=min(8, max(1, (os.cpu_count() or 2) // 2)), help="busy processes during the loaded pass")
    ap.add_argument("--files", default="", help="comma list of dash test files")
    ap.add_argument("--all-browser", action="store_true", help="every dash file that uses Playwright (hours)")
    ap.add_argument("--no-loaded", action="store_true", help="only the alone pass")
    ap.add_argument("--strict", action="store_true", help="exit 1 when a file failed alone")
    ap.add_argument("--json", help="write the numbers to this file")
    a = ap.parse_args(argv)
    tests = os.path.join(DASH, "tests")
    if a.files:
        names = [os.path.basename(f) for f in a.files.split(",") if f]
    elif a.all_browser:
        names = sorted(f for f in os.listdir(tests) if f.startswith("test_") and f.endswith(".py") and "playwright" in open(os.path.join(tests, f), encoding="utf-8", errors="replace").read())
    else:
        names = [f for f in DEFAULT_FILES if os.path.isfile(os.path.join(tests, f))]
    missing = [f for f in names if not os.path.isfile(os.path.join(tests, f))]
    if missing or not names or a.n < 1:
        print(f"flake repeat: nothing to run or unknown files: {' '.join(missing)}", file=sys.stderr)
        return 2
    result: dict = {"ts": int(time.time()), "n": a.n, "stress": a.stress, "load_start": os.getloadavg()[0], "alone": {}, "loaded": {}}
    with tempfile.TemporaryDirectory(prefix="cct-flake-") as tmp:
        for name in names:
            result["alone"][name] = series(name, a.n, tmp)
            show("alone", name, result["alone"][name])
        if not a.no_loaded:
            burners = [subprocess.Popen([sys.executable, "-c", BURN], stdin=subprocess.DEVNULL) for _ in range(a.stress)]
            try:
                for name in names:
                    result["loaded"][name] = series(name, a.n, tmp)
                    show("loaded", name, result["loaded"][name])
            finally:
                for b in burners:  # by pid, our own children only
                    b.kill()
                for b in burners:
                    b.wait()
    result["load_end"] = os.getloadavg()[0]
    red_alone = [k for k, v in result["alone"].items() if v["passes"] < v["runs"]]
    red_loaded = [k for k, v in result["loaded"].items() if v["passes"] < v["runs"] and k not in red_alone]
    skipped = [k for k, v in result["alone"].items() if v["skipped"]]
    if skipped:
        print(f"note: {len(skipped)} file(s) printed a skip line (no Playwright here?), so nothing was measured for them: {' '.join(skipped)}")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=1)
            fh.write("\n")
    print(f"flake repeat: {len(names)} files x {a.n}: {len(red_alone)} red alone ({' '.join(red_alone) or 'none'}), {len(red_loaded)} red only under load ({' '.join(red_loaded) or 'none'})")
    return 1 if red_alone and a.strict else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
