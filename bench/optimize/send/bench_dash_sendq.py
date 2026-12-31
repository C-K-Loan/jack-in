#!/usr/bin/env python3
"""OPTIMIZE tier (weekly / deep perf work, NOT a gate): the dashboard's own share of a send.

What it measures (nothing else in the repo does): the cost the dashboard adds between the browser's POST /api/send and the `cct send`
process, and how that cost behaves under bursts. `dash/tools/bench_send.py` covers one message at a time over HTTP; this one covers
the queue (M18), its persistence, the retry job and the host-down probe.

  A  accept      latency of send_message(asyncmode=True) (the 202) for 300 messages over 30 targets, and the drain rate
  B  burst       30 messages to ONE target: dashboard overhead per message on top of the modeled send, order kept, each sent once
  C  fan-out     40 targets at once with a 0.5 s send: wall time (ideal 0.5 s) and send_status latency while they run
  D  persistence enqueue latency with a deep queue of large bodies (the queue file is rewritten whole, under the send lock, on every
                 enqueue and every state change): first 20 vs last 20 enqueues, and the size of the file
  E  retry cost  how many `cct` processes ONE refused human send (rc 3) starts in 10 s (the retry job polls every 1 s for a minute)
  F  dead host   wall time of host_down() for a black-holed host (TEST-NET-1 192.0.2.1: packets vanish, like a powered-off machine),
                 first call (real ssh, real ConnectTimeout) and the cached second call. Skipped with --no-net.

How: the real dash/app.py functions in this process, every store in a temp sandbox (tests/_bootstrap.py plus the stores it does not
cover), and `cct` replaced by a real executable first on PATH that logs its argv, sleeps and exits with the rc under test. So the fork
and exec the dashboard pays per send are real; the agent is not. It touches no agent, no tmux server and no live store, and calls no
model. Runtime about 45 s (about 40 s with --no-net). Run it alone on a quiet box: `nice python3 bench/optimize/send/bench_dash_sendq.py`.

Exit status is 0 unless a CORRECTNESS check fails (order, exactly-once); timings are printed next to a soft budget and never fail the
run, because they depend on the box. `--json FILE` writes the raw numbers for a week-over-week diff."""

import argparse
import json
import os
import shutil
import stat
import statistics
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path.insert(0, os.path.join(REPO, "dash", "tests"))
sys.path.insert(0, os.path.join(REPO, "dash"))

import _bootstrap  # noqa: E402, F401  the test sandbox: DB off, send log, dock and favs in a temp dir, ssh mux off

TMP = tempfile.mkdtemp(prefix="bench-sendq-")
FAKEBIN = os.path.join(TMP, "bin")
LOG = os.path.join(TMP, "cct-calls.log")
os.makedirs(FAKEBIN)
with open(os.path.join(FAKEBIN, "cct"), "w") as fh:
    # argv on one line (one short write: atomic under concurrency), then the modeled send
    fh.write('#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$FAKE_CCT_LOG"\nsleep "$(cat "$FAKE_CCT_CTL/sleep" 2>/dev/null || echo 0)"\nexit "$(cat "$FAKE_CCT_CTL/rc" 2>/dev/null || echo 0)"\n')
os.chmod(os.path.join(FAKEBIN, "cct"), stat.S_IRWXU)
os.environ.update(
    PATH=FAKEBIN + os.pathsep + os.environ.get("PATH", ""),
    FAKE_CCT_LOG=LOG,
    FAKE_CCT_CTL=TMP,
    CCT_DASH_PORT="18765",  # not 8765: the nudger of a test instance stays off
    CCT_DASH_SENDQ=os.path.join(TMP, "sendq.json"),
    CCT_DASH_FAILED_SENDS=os.path.join(TMP, "failed-sends.jsonl"),
    CCT_DASH_WAKE_LOG=os.path.join(TMP, "wakes.jsonl"),
    CCT_DASH_NOREVIVE=os.path.join(TMP, "norevive.json"),
    CCT_DASH_NUDGE_LOG=os.path.join(TMP, "nudges.jsonl"),
    CCT_DASH_VOICE_DIR=os.path.join(TMP, "voice"),
    CCT_DASH_VOICE_NOTES_DIR=os.path.join(TMP, "voice-notes"),
    CCT_DASH_NUDGE="0",
    CCT_DASH_FS_RETRY_DELAYS=",".join(["1"] * 60),
)

import app  # noqa: E402

# app.py puts ~/.local/bin (the deployed cct) FIRST on PATH when it is imported: put the fake back in front, and refuse to run without it
os.environ["PATH"] = FAKEBIN + os.pathsep + os.environ["PATH"]
if shutil.which("cct") != os.path.join(FAKEBIN, "cct"):
    sys.exit("bench: the fake cct is not first on PATH; refusing to run against the real one")

TARGETS = [f"bench-t{i:02d}" for i in range(40)]
DEAD = "192.0.2.1"  # TEST-NET-1 (RFC 5737): never routed, so a connect is black-holed exactly like a powered-off host
app.known_rows = lambda: {n: {"name": n, "engine": "claude"} for n in TARGETS}
app.tmux_sessions = lambda: {n: {"pid": 1} for n in TARGETS}
app.read_draft = lambda name: None
app.DUP_WINDOW_S = 0
FAIL = []


def ctl(sleep=0.0, rc=0):
    for k, v in (("sleep", sleep), ("rc", rc)):
        with open(os.path.join(TMP, k + ".tmp"), "w") as fh:
            fh.write(str(v))
        os.replace(os.path.join(TMP, k + ".tmp"), os.path.join(TMP, k))


def calls():
    try:
        with open(LOG) as fh:
            return fh.read().splitlines()
    except OSError:
        return []


def reset():
    try:
        os.unlink(LOG)
    except OSError:
        pass


def wait_done(sids, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if all(app.send_status(s)[1].get("state") == "done" for s in sids):
            return True
        time.sleep(0.01)
    return False


def pct(v, q):
    v = sorted(v)
    return v[min(len(v) - 1, round(q * (len(v) - 1)))] if v else float("nan")


def ms(x):
    return f"{x * 1000:.1f} ms"


ROWS = []
RAW = {}


def row(key, what, value, budget, raw):
    ROWS.append((key, what, value, budget))
    RAW[key] = raw


def check(label, ok, detail=""):
    if not ok:
        FAIL.append(f"{label}: {detail}")


def enqueue(name, text, human=False):
    t = time.perf_counter()
    code, res = app.send_message(name, text, human=human, asyncmode=True)
    return time.perf_counter() - t, code, res


def bench_accept():
    reset()
    ctl(0, 0)
    lat, sids = [], []
    t0 = time.perf_counter()
    for i in range(300):
        d, code, res = enqueue(TARGETS[i % 30], f"A {i} " + "x" * 200)
        lat.append(d)
        check("A accepted", code == 202, (code, res))
        sids.append(res.get("send_id"))
    ok = wait_done(sids, 120)
    wall = time.perf_counter() - t0
    check("A all 300 done", ok)
    check("A each sent once", len(calls()) == 300, len(calls()))
    row("A.accept_p50", "accept (202) latency, 300 msgs / 30 targets, p50", ms(statistics.median(lat)), "< 5 ms", statistics.median(lat))
    row("A.accept_p95", "... p95", ms(pct(lat, 0.95)), "< 20 ms", pct(lat, 0.95))
    row("A.accept_max", "... max", ms(max(lat)), "< 100 ms", max(lat))
    row("A.drain_rate", "drain rate with a 0 s send (dashboard + fork/exec only)", f"{300 / wall:.0f} msg/s", "> 50 msg/s", 300 / wall)


def bench_burst():
    reset()
    ctl(0.05, 0)
    n, tgt = 30, TARGETS[0]
    t0 = time.perf_counter()
    sids = [enqueue(tgt, f"B-{i:03d}")[2].get("send_id") for i in range(n)]
    ok = wait_done(sids, 120)
    wall = time.perf_counter() - t0
    got = [ln.rsplit(" ", 1)[-1] for ln in calls()]
    check("B all done", ok)
    check("B order kept, each once", got == [f"B-{i:03d}" for i in range(n)], got[:6])
    over = wall / n - 0.05
    row("B.overhead", "one target, 30 queued msgs: dashboard overhead per message (on top of a 50 ms send)", ms(over), "< 30 ms", over)


def bench_fanout():
    reset()
    ctl(0.5, 0)
    lat, stop = [], threading.Event()
    t0 = time.perf_counter()
    sids = [enqueue(t, "C fan-out")[2].get("send_id") for t in TARGETS]

    def poll():
        while not stop.is_set():
            for s in sids[:10]:
                t = time.perf_counter()
                app.send_status(s)
                lat.append(time.perf_counter() - t)
            time.sleep(0.02)

    th = threading.Thread(target=poll, daemon=True)
    th.start()
    ok = wait_done(sids, 60)
    wall = time.perf_counter() - t0
    stop.set()
    th.join()
    check("C all done", ok)
    check("C each sent once", len(calls()) == len(TARGETS), len(calls()))
    row("C.wall", "40 targets at once, 0.5 s send each: wall time (ideal 0.5 s; more = targets wait on each other)", f"{wall:.2f} s", "< 1.5 s", wall)
    row("C.status_p95", "send_status latency while 40 sends run, p95", ms(pct(lat, 0.95)), "< 5 ms", pct(lat, 0.95))
    row("C.status_max", "... max", ms(max(lat) if lat else float("nan")), "< 50 ms", max(lat) if lat else None)


def bench_persist():
    reset()
    ctl(3.0, 0)  # the first message of each target stays "sending": everything behind it stays queued, and the file stays big
    body = "y" * 8000
    lat = []
    for i in range(20 * 40):
        d, code, res = enqueue(TARGETS[i % 20], f"D {i} {body}")
        lat.append(d)
        check("D accepted", code == 202, (code, res.get("error")))
    try:
        size = os.path.getsize(app.SENDQ_FILE)
    except OSError:
        size = 0
    st = []
    for s in list(app._SENDJOBS)[:50]:
        t = time.perf_counter()
        app.send_status(s)
        st.append(time.perf_counter() - t)
    first, last = statistics.median(lat[:20]), statistics.median(lat[-20:])
    row("D.enq_first", "enqueue latency, 8 KB bodies, EMPTY queue (median of first 20)", ms(first), "< 5 ms", first)
    row("D.enq_last", f"... with ~800 queued, queue file {size / 1e6:.1f} MB (median of last 20)", ms(last), "< 20 ms (flat = not O(queue))", last)
    row("D.enq_max", "... worst enqueue", ms(max(lat)), "< 100 ms", max(lat))
    row("D.total", "time to accept all 800", f"{sum(lat):.2f} s", "< 4 s", sum(lat))
    # leave fast: drop what is queued (in-memory only; the sandbox is removed with the process) so the drain threads end
    with app._SEND_LOCK:
        for q in app._SENDQ.values():
            q.clear()
    ctl(0, 0)
    time.sleep(3.2)


def bench_retry():
    reset()
    ctl(0, 3)  # every send is refused "busy": nothing typed, the dashboard keeps the text and retries
    t0 = time.perf_counter()
    d, code, res = enqueue(TARGETS[39], "E refused once", human=True)
    time.sleep(10 - (time.perf_counter() - t0))
    n = len([c for c in calls() if c.startswith("send ")])
    # stop the retry job: a record that is no longer `retrying` ends its loop
    app.fs_update(match=lambda r: True, state="superseded")
    row("E.retry_procs", "`cct send` processes started in 10 s by ONE refused (rc 3) human send", f"{n}", "<= 4 (back-off, not 1/s)", n)


def bench_dead_host():
    name = f"{DEAD}:x"
    app._remote_hosts = lambda: [DEAD]
    app.known_rows = lambda: {}
    with app._REMOTE_LOCK:
        app._REMOTE["rows"] = []
        app._REMOTE["host_t"] = {DEAD: time.time() - app.REMOTE_STALE_S - 60}  # a poll that is old: the send asks the host itself
        app._REMOTE["t"] = time.time() - app.REMOTE_STALE_S - 60
    app.known_rows = lambda: {r["name"]: r for r in app._REMOTE["rows"]}
    t = time.perf_counter()
    why = app.host_down(name)
    first = time.perf_counter() - t
    t = time.perf_counter()
    why2 = app.host_down(name)
    second = time.perf_counter() - t
    check("F black-holed host is called down", bool(why) and bool(why2), (why, why2))
    row("F.first", "host_down() for a black-holed host, stale poll: how long the POST /api/send hangs before its 409", f"{first:.2f} s", "< 5 s", first)
    row("F.cached", "... the next send to that host (verdict cached)", ms(second), "< 5 ms", second)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--no-net", action="store_true", help="skip F (the only part that starts a real ssh, to a black-holed TEST-NET address)")
    ap.add_argument("--json", help="write the raw numbers to this file")
    ap.add_argument("--only", help="comma list of parts to run, e.g. A,B")
    a = ap.parse_args()
    parts = [("A", bench_accept), ("B", bench_burst), ("C", bench_fanout), ("D", bench_persist), ("E", bench_retry), ("F", bench_dead_host)]
    want = set((a.only or "A,B,C,D,E,F").upper().split(","))
    t0 = time.time()
    for key, fn in parts:
        if key not in want or (key == "F" and a.no_net):
            continue
        fn()
    load = os.getloadavg()[0]
    print(f"\ndashboard send queue bench ({time.time() - t0:.0f} s, load {load:.1f}; timings are box-dependent, compare week over week)\n")
    print("| key | what | measured | soft budget |")
    print("|---|---|---|---|")
    for key, what, value, budget in ROWS:
        print(f"| {key} | {what} | {value} | {budget} |")
    if a.json:
        with open(a.json, "w") as fh:
            json.dump({"ts": int(time.time()), "load": load, "raw": RAW, "failed": FAIL}, fh, indent=1)
    if FAIL:
        print("\nCORRECTNESS FAILURES:")
        for f in FAIL:
            print("  " + f)
    sys.stdout.flush()
    shutil.rmtree(TMP, ignore_errors=True)
    os._exit(1 if FAIL else 0)  # daemon drain / retry threads may still sleep: leave now


if __name__ == "__main__":
    main()
