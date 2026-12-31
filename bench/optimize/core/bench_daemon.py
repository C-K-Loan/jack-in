#!/usr/bin/env python3
"""OPTIMIZE bench (core): the poll helper (`cct _daemon`) as its pollers see it.

Starts a PRIVATE daemon in a sandbox (its own HOME, CCT_DIR and tmux socket dir; the live
`~/.cct/cctd.sock` is never touched) and measures, with the real `bin/cct` client:

  saved          wall time of `cct ls --json` in-process versus through the daemon (what the
                 daemon exists to save: the interpreter start and the import of the package)
  serial queue   K clients at once: the daemon answers ONE request at a time, so the slowest of
                 K waits about K times a single answer. `queue_factor` near K = fully serial; a
                 poller behind one slow request (a remote hop to a host that is off) waits for it,
                 up to the client's 30 s reply timeout, then runs in-process anyway
  empty answer   `cct ls --names` when the roster is legitimately empty: the client distrusts an
                 empty reply and runs the verb AGAIN in-process, so that poll costs MORE than with
                 no daemon (`double_run_notes` counts the client's own log lines)
  memory         the daemon's RSS after the run (it exits and restarts past CCT_DAEMON_MAX_RSS_MB)

Why it is not measured today: test_daemon pins the safety rules with in-process fakes; nothing
measures the round trip, the queueing, or the double run with the real client and socket.

Runtime: ~25 s. Tier: OPTIMIZE (weekly / deep perf work).
    python3 bench/optimize/core/bench_daemon.py [--n 30] [--parallel 8] [--out result.json]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import subprocess
import sys
import time

import _sandbox as S

CCT = os.path.join(S.REPO, "bin", "cct")


def _env(base: str) -> dict[str, str]:
    env = S.env_for(base, "host")
    for k in ("CCT_NO_DAEMON", "CCT_DB", "CCT_DB_PRIMARY", "CCT_DB_STORES"):
        env.pop(k)
    os.makedirs(os.path.join(base, "tmux"), exist_ok=True)
    env["TMUX_TMPDIR"] = os.path.join(base, "tmux")  # never the operator's tmux server
    return env


def _call(env: dict[str, str], argv: list[str], *, daemon: bool) -> tuple[float, int, int]:
    e = dict(env) if daemon else {**env, "CCT_NO_DAEMON": "1"}
    t = time.perf_counter()
    r = subprocess.run([sys.executable, CCT, *argv], env=e, capture_output=True, check=False)
    return time.perf_counter() - t, r.returncode, len(r.stdout)


def _rss_mb(pid: int) -> float | None:
    try:
        with open(f"/proc/{pid}/statm", encoding="ascii") as fh:
            return round(int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / (1 << 20), 1)
    except (OSError, ValueError, IndexError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--n", type=int, default=30, help="calls per measurement")
    ap.add_argument("--parallel", type=int, default=8, help="clients at once for the queue test")
    ap.add_argument("--out", help="also write the JSON result here")
    ap.add_argument("--keep", action="store_true", help="keep the sandbox")
    a = ap.parse_args()
    base = S.sandbox("daemon")
    env = _env(base)
    sock = os.path.join(env["CCT_DIR"], "cctd.sock")
    proc = subprocess.Popen(  # ttl 0: every answer is computed, never served from the cache
        [sys.executable, CCT, "_daemon", "--ttl", "0"], env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )  # fmt: skip
    try:
        for _ in range(100):
            if os.path.exists(sock) or proc.poll() is not None:
                break
            time.sleep(0.1)
        if not os.path.exists(sock):
            err = (
                proc.stderr.read().decode()[-300:]
                if proc.stderr and proc.poll() is not None
                else ""
            )
            raise SystemExit(f"bench_daemon: the sandbox daemon did not come up: {err}")
        verb = ["ls", "--json"]
        direct = [_call(env, verb, daemon=False)[0] for _ in range(a.n)]
        served = [_call(env, verb, daemon=True)[0] for _ in range(a.n)]
        with concurrent.futures.ThreadPoolExecutor(a.parallel) as ex:
            burst = [f.result()[0] for f in [ex.submit(_call, env, ["top", "--json"], daemon=True)
                                             for _ in range(a.parallel)]]  # fmt: skip
        solo = [_call(env, ["top", "--json"], daemon=True)[0] for _ in range(a.n)]
        empty_d = [_call(env, ["ls", "--names"], daemon=True)[0] for _ in range(a.n)]
        empty_i = [_call(env, ["ls", "--names"], daemon=False)[0] for _ in range(a.n)]
        try:
            with open(os.path.join(env["CCT_DIR"], "cctd-client.log"), encoding="utf-8") as fh:
                notes = sum(1 for ln in fh if "empty reply" in ln)
        except OSError:
            notes = 0
        d, s = S.pcts(direct), S.pcts(served)
        res = {
            "ls_json_in_process": d,
            "ls_json_via_daemon": s,
            "saved_ms_p50": round(d["p50_ms"] - s["p50_ms"], 1),
            "top_json_solo_via_daemon": S.pcts(solo),
            "top_json_burst": {"clients": a.parallel, **S.pcts(burst)},
            "queue_factor": round(max(burst) / max(S.pcts(solo)["p50_ms"] / 1000, 1e-9), 1),
            "empty_roster_ls_names_via_daemon": S.pcts(empty_d),
            "empty_roster_ls_names_in_process": S.pcts(empty_i),
            "double_run_notes": notes,
            "daemon_alive": proc.poll() is None,
            "daemon_rss_mb": _rss_mb(proc.pid),
        }
        S.report("core/daemon", res, a.out)
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
        S.cleanup(base, a.keep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
