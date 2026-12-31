#!/usr/bin/env python3
"""OPTIMIZE tier (weekly / deep perf work, NOT a gate): the real `cct send` in the states nobody times today.

`_scripts/pty_vs_ipc_bench.py` compares the three carriers on an idle and a busy target. This one keeps the DEFAULT carrier and the
DEFAULT send knobs (what every agent and the dashboard really run) and times the states around it:

  idle        wall time to the rc and time until the engine saw the text, small transcript
  big         the same send when the target's transcript is large (default 50 MB): the first verify look reads the whole file
              three times in a fresh process (payload_ran, queue_events, held_events), so the rc gets slower as an agent gets older
  wake        a send to a DORMANT agent (default send resumes it): wall to rc, time until the engine saw the text
  wake x2     two sends at the same moment to one dormant agent: both must end rc 0/5 and the engine must get each text once
              (today the loser of the resume race can come back rc 3 for an agent that did wake)
  5 senders   five sends at the same moment to one idle agent: total wall, rc histogram, each text seen once
  dead host   `cct send <black-holed host>:x`: wall time to the rc (expected 9, queued). The host is TEST-NET-1 192.0.2.1
              (RFC 5737, never routed), so the connect is swallowed exactly like a powered-off machine: no stub exits 255 at once
              the way every "host down" test in the suite does. Skipped with --no-net.

How: the test harness's `Iso` sandbox (own tmux server, own state dirs, the dummy engine), stood up by hand like the other bench.
It touches no real agent, no real ~/.claude and no live store, and calls no model. Background queue retriers stay off
(CCT_OUTBOX_RETRY=0, the harness default), so nothing keeps running after it. Runtime about 60 to 90 s on a quiet box
(`--big-mb 0` skips the large transcript). Run it alone: `nice python3 bench/optimize/send/bench_core_send.py`.

Exit status is 0 unless a CORRECTNESS check fails; a known open defect is reported as KNOWN and does not fail the run until
`--strict`. Timings are printed next to a soft budget and never fail the run. `--json FILE` writes the raw numbers."""

from __future__ import annotations

import argparse
import glob
import json
import os
import statistics
import sys
import threading
import time
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path.insert(0, os.path.join(REPO, "test"))
sys.path.insert(0, REPO)

import conftest  # noqa: E402  the harness's sandbox

DEAD = "192.0.2.1"
ROWS: list[tuple[str, str, str, str]] = []
RAW: dict[str, Any] = {}
FAIL: list[str] = []
KNOWN: list[str] = []


def row(key: str, what: str, value: str, budget: str, raw: Any) -> None:
    ROWS.append((key, what, value, budget))
    RAW[key] = raw


def spawn(iso: Any, tag: str) -> tuple[str, str]:
    name = iso.name(f"bsend-{tag}")
    iso.run(name, "--new", "--detach", check=0)
    iso.wait_ready(name)
    conftest.wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titled", timeout=20)
    return name, iso.read_mapping(name)["uuid"]


def arrival(iso: Any, uuid: str, payload: str, t0: float, wait: float = 8.0) -> float | None:
    end = time.time() + wait
    while time.time() < end:
        got = [r for r in iso.dummy_received(uuid) if payload in r.get("text", "")]
        if got:
            return float(got[0]["ts"]) - t0
        time.sleep(0.05)
    return None


def seen_count(iso: Any, uuid: str, payload: str) -> int:
    return len([r for r in iso.dummy_received(uuid) if payload in r.get("text", "")])


def one(iso: Any, name: str, uuid: str, payload: str, timeout: int = 200) -> dict[str, Any]:
    t0 = time.time()
    r = iso.run("send", name, payload, timeout=timeout, check=None)
    wall = time.time() - t0
    return {
        "wall": wall,
        "rc": r.returncode,
        "arrival": arrival(iso, uuid, payload, t0) if r.returncode in (0, 5) else None,
        "err": (r.stderr or "").strip().splitlines()[-1:],
    }


def med(v: list[float | None]) -> float | None:
    v2 = [x for x in v if x is not None]
    return statistics.median(v2) if v2 else None


def fmt(x: float | None) -> str:
    return "-" if x is None else f"{x:.2f} s"


def hist(rcs: list[int]) -> str:
    return " ".join(f"rc{k}x{rcs.count(k)}" for k in sorted(set(rcs)))


def bench_idle(iso: Any, n: int) -> tuple[str, str, float | None]:
    name, uuid = spawn(iso, "idle")
    s = [one(iso, name, uuid, f"idle msg {i}") for i in range(n)]
    base = med([x["wall"] for x in s])
    row("idle.wall", f"idle agent, small transcript: `cct send` wall to rc, median of {n} ({hist([x['rc'] for x in s])})", fmt(base), "< 1.5 s", s)
    row("idle.arrival", "... until the engine saw the text", fmt(med([x["arrival"] for x in s])), "< 1.0 s", None)
    row("idle.worst", "... slowest of them", fmt(max(x["wall"] for x in s)), "< 3 s", None)
    if any(x["rc"] != 0 for x in s):
        FAIL.append(f"idle: an idle send did not end rc 0: {[(x['rc'], x['err']) for x in s]}")
    return name, uuid, base


def bench_big(iso: Any, name: str, uuid: str, base: float | None, n: int, mb: int) -> None:
    paths = glob.glob(os.path.join(iso.projects_dir, "*", uuid + ".jsonl"))
    if not paths:
        KNOWN.append("big: transcript of the idle target not found, cell skipped")
        return
    line = json.dumps({"type": "assistant", "timestamp": "2020-01-01T00:00:00.000Z", "sessionId": uuid, "message": {"role": "assistant", "content": [{"type": "text", "text": "x" * 900}]}}) + "\n"
    with open(paths[0], "a") as fh:
        for _ in range(mb):
            fh.write(line * (1_000_000 // len(line)))
    time.sleep(1.0)
    s = [one(iso, name, uuid, f"big msg {i}") for i in range(n)]
    wall = med([x["wall"] for x in s])
    extra = None if wall is None or base is None else wall - base
    row("big.wall", f"same agent, transcript grown to {mb} MB: wall to rc, median of {n} ({hist([x['rc'] for x in s])})", fmt(wall), "idle.wall + 0.2 s", s)
    row("big.extra", "... cost of the transcript size alone", fmt(extra), "< 0.2 s", extra)
    if any(x["rc"] not in (0, 5) for x in s):
        FAIL.append(f"big: a send to a large-transcript agent failed: {[(x['rc'], x['err']) for x in s]}")


def dormant(iso: Any, tag: str) -> tuple[str, str]:
    repo = iso.repo(f"bsend-{tag}")
    uuid, _ = iso.seed_transcript(repo)
    name = iso.name(f"bsend-{tag}")
    iso.write_mapping(name, uuid=uuid, cwd=repo)
    return name, uuid


def bench_wake(iso: Any, n: int) -> None:
    s = []
    for i in range(n):
        name, uuid = dormant(iso, f"wake{i}")
        s.append(one(iso, name, uuid, f"wake msg {i}"))
        iso.tmux("kill-session", "-t", f"={name}:")
    row("wake.wall", f"DORMANT agent, send wakes it: wall to rc, median of {n} ({hist([x['rc'] for x in s])})", fmt(med([x["wall"] for x in s])), "< 6 s", s)
    row("wake.arrival", "... until the engine saw the text", fmt(med([x["arrival"] for x in s])), "< 5 s", None)
    if any(x["rc"] not in (0, 5) for x in s):
        FAIL.append(f"wake: a send to a dormant agent was not delivered: {[(x['rc'], x['err']) for x in s]}")


def parallel(iso: Any, name: str, uuid: str, payloads: list[str]) -> tuple[float, list[dict[str, Any]]]:
    out: list[dict[str, Any]] = [{} for _ in payloads]

    def go(i: int) -> None:
        out[i] = one(iso, name, uuid, payloads[i])

    th = [threading.Thread(target=go, args=(i,)) for i in range(len(payloads))]
    t0 = time.time()
    for t in th:
        t.start()
    for t in th:
        t.join()
    return time.time() - t0, out


def bench_wake_race(iso: Any) -> None:
    name, uuid = dormant(iso, "race")
    pay = ["race msg alpha", "race msg bravo"]
    wall, s = parallel(iso, name, uuid, pay)
    time.sleep(1.0)
    counts = [seen_count(iso, uuid, p) for p in pay]
    rcs = [x["rc"] for x in s]
    row("wake2.result", "two sends at once to ONE dormant agent: rcs / times each text reached the engine", f"{hist(rcs)} / {counts}", "rc0x2 / [1, 1]", {"wall": wall, "sends": s, "seen": counts})
    row("wake2.wall", "... wall until both returned", fmt(wall), "< 10 s", wall)
    if any(c > 1 for c in counts):
        FAIL.append(f"wake x2: a text reached the engine more than once: {counts}")
    if any(rc not in (0, 5) for rc in rcs) or any(c == 0 for c in counts):
        KNOWN.append(f"wake x2: rcs {rcs}, seen {counts}, errors {[x['err'] for x in s if x['rc'] not in (0, 5)]} (the resume is not serialised per target: the loser is refused)")
    iso.tmux("kill-session", "-t", f"={name}:")


def bench_senders(iso: Any, k: int) -> None:
    name, uuid = spawn(iso, "many")
    pay = [f"sender {i} of {k} says hi" for i in range(k)]
    wall, s = parallel(iso, name, uuid, pay)
    time.sleep(1.0)
    counts = [seen_count(iso, uuid, p) for p in pay]
    rcs = [x["rc"] for x in s]
    row("many.wall", f"{k} sends at once to ONE idle agent: wall until all returned ({hist(rcs)})", fmt(wall), f"< {k} x idle.wall + 1 s", {"wall": wall, "sends": s, "seen": counts})
    row("many.slowest", "... the slowest sender's own wall", fmt(max(x["wall"] for x in s)), "", None)
    if any(c > 1 for c in counts):
        FAIL.append(f"{k} senders: a text reached the engine more than once: {counts}")
    if any(c == 0 for c, x in zip(counts, s) if x["rc"] == 0):
        FAIL.append(f"{k} senders: rc 0 for a text the engine never saw: {list(zip(rcs, counts))}")


def bench_dead_host(iso: Any) -> None:
    s = []
    for i in range(2):
        t0 = time.time()
        r = iso.run("send", f"{DEAD}:nobody", f"dead host msg {i}", env={"CCT_SSH": "ssh"}, timeout=240, check=None)
        s.append({"wall": time.time() - t0, "rc": r.returncode, "err": ((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-1:]})
    row("dead.first", f"send to a BLACK-HOLED host (powered off): wall to rc ({hist([x['rc'] for x in s])})", fmt(s[0]["wall"]), "< 4 s", s)
    row("dead.second", "... the next send to the same host (is the verdict remembered?)", fmt(s[1]["wall"]), "< 1 s", None)
    if any(x["rc"] != 9 for x in s):
        KNOWN.append(f"dead host: expected rc 9 (queued), got {[(x['rc'], x['err']) for x in s]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--n", type=int, default=5, help="sends per timing cell")
    ap.add_argument("--big-mb", type=int, default=50, help="size the transcript is grown to for the `big` cell (0 = skip)")
    ap.add_argument("--senders", type=int, default=5)
    ap.add_argument("--no-net", action="store_true", help="skip the dead-host cell (the only real ssh, to a TEST-NET address)")
    ap.add_argument("--strict", action="store_true", help="a KNOWN defect also fails the run")
    ap.add_argument("--json", help="write the raw numbers to this file")
    a = ap.parse_args()
    t0 = time.time()
    conftest.X07 = conftest.X07State()
    iso = conftest.Iso()
    try:
        name, uuid, base = bench_idle(iso, a.n)
        if a.big_mb > 0:
            bench_big(iso, name, uuid, base, max(2, a.n // 2), a.big_mb)
        bench_wake(iso, max(2, a.n // 2))
        bench_wake_race(iso)
        bench_senders(iso, a.senders)
        if not a.no_net:
            bench_dead_host(iso)
    finally:
        iso.kill_server()
    load = os.getloadavg()[0]
    print(f"\ncore send bench ({time.time() - t0:.0f} s, load {load:.1f}; timings are box-dependent, compare week over week)\n")
    print("| key | what | measured | soft budget |")
    print("|---|---|---|---|")
    for key, what, value, budget in ROWS:
        print(f"| {key} | {what} | {value} | {budget} |")
    for title, items in (("KNOWN DEFECTS SEEN", KNOWN), ("CORRECTNESS FAILURES", FAIL)):
        if items:
            print(f"\n{title}:")
            for f in items:
                print("  " + f)
    if a.json:
        with open(a.json, "w") as fh:
            json.dump({"ts": int(time.time()), "load": load, "raw": RAW, "known": KNOWN, "failed": FAIL}, fh, indent=1, default=str)
    sys.exit(1 if FAIL or (a.strict and KNOWN) else 0)


if __name__ == "__main__":
    main()
