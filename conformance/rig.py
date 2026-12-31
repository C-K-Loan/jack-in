#!/usr/bin/env python3
"""The channel conformance rig: every engine x channel runs the same cases against the fake model.

    python3 conformance/rig.py <out_dir> --engines claude,codex,opencode --n 20 [--smoke]

No keys, no network beyond 127.0.0.1. Writes into <out_dir>:
  channel.jsonl  one line per send: engine, channel, run, i, ack_ms, turn_start_ms, turn_done_ms,
                 false_idle, false_busy, fallback, ok, err (+ kind: instant | slow)
  cases.jsonl    one line per conformance case: engine, channel, case, ok, err
  result.json    {section: channel, build, date, load1: [min, max], rows: [...]} for the M25 tooling
Exit 0 = the rig ran (verdicts are in the rows); non-zero = the rig itself failed.
`--smoke` runs only the quick cases and no 8 s SLOW sends (the PR-gate variant, a few seconds).
An engine with no adapter yet gets one row `channel_<engine>_none_missing` = 1, never a crash.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT, HERE]

import cases  # noqa: E402

from cct import channels  # noqa: E402

SLOW_TRUTH_S = (0.5, 7.0)  # a SLOW turn is busy for ~8 s: any idle reading inside this is false
POLL = 0.005


def harnesses() -> dict:
    """engine name -> harness class. Adapters register here as they land."""
    import opencode_harness
    import reference

    found = {"reference": reference.ReferenceHarness}
    if opencode_harness.available():
        found["opencode"] = opencode_harness.OpencodeHarness
    return found


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _fake(workdir: str):
    port = _free_port()
    log = os.path.join(workdir, "fake.log")
    open(log, "w").close()
    proc = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "fakellm.py"), str(port), log],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            return proc, f"http://127.0.0.1:{port}", log
        except OSError:
            time.sleep(0.05)
    proc.kill()
    raise RuntimeError("the fake model did not start")


def measure(ctx: cases.Ctx, text: str, slow: bool) -> dict:
    """One send, timed from the caller's side; the model's own request log is the truth."""
    row = {"ack_ms": None, "turn_start_ms": None, "turn_done_ms": None}
    row |= {"false_idle": 0, "false_busy": 0, "fallback": 0, "ok": True, "err": ""}
    t0 = time.monotonic()
    wall0 = time.time()
    try:
        receipt, why = channels.attempt(ctx.ch, text)
    except channels.WriteUnknownError as e:
        row |= {"ok": False, "err": f"write-unknown: {e}"}
        return row
    if receipt is None:
        row |= {"ok": False, "fallback": 1, "err": why}
        return row
    row["ack_ms"] = round((time.monotonic() - t0) * 1000, 1)
    start = ctx.until(lambda: ctx.seen(text), 10)
    if start is None:
        return row | {"ok": False, "err": "the model never saw the message"}
    t_start = time.monotonic() - start
    reqs = [r for r in ctx.requests() if text in r["last_user"]]
    row["turn_start_ms"] = round((reqs[0]["t"] - wall0) * 1000, 1)
    if slow:
        lo, hi = SLOW_TRUTH_S
        while time.monotonic() - t_start < hi:
            if time.monotonic() - t_start >= lo and ctx.kind() == "idle":
                row["false_idle"] = 1
            time.sleep(0.05)
    else:
        deadline = t_start + 1.5
        while time.monotonic() < deadline and ctx.kind() != "idle":
            time.sleep(POLL)
        row["false_busy"] = int(ctx.kind() == "busy")
    done = ctx.until(lambda: ctx.kind() == "idle", 15)
    if done is None:
        return row | {"ok": False, "err": "never idle after the turn"}
    row["turn_done_ms"] = round((time.monotonic() - t0) * 1000, 1)
    return row


def run_engine(
    name: str,
    n: int,
    smoke: bool,
    out: str,
    run_id: str,
    only: set[str] | None = None,
    patience: float = 1.0,
) -> tuple[list, list]:
    """Run the sends and the cases for one engine; returns (send rows, case rows)."""
    sends, case_rows = [], []
    cls = harnesses().get(name)
    if cls is None:
        return [
            {"engine": name, "channel": "none", "run": run_id, "ok": False, "err": "no adapter yet"}
        ], []
    h = cls()
    channels.register(h.channel, h.factory)
    with tempfile.TemporaryDirectory(prefix="rig-") as work:
        fake, url, log = _fake(work)
        try:
            ch = h.start(url, work)
            ctx = cases.Ctx(h, ch, log, patience * getattr(h, "patience", 1.0))
            todo = [(f"msg-{run_id}-{i}", False) for i in range(n)]
            if not smoke:
                todo += [(f"SLOW msg-{run_id}-s{i}", True) for i in range(max(1, n // 10))]
            for i, (text, slow) in enumerate(todo):
                row = measure(ctx, text, slow)
                sends.append({"engine": name, "channel": h.channel, "run": run_id, "i": i, **row})
                ctx.idle()
            for fn in cases.QUICK + ([] if smoke else cases.DEEP):
                if only and fn.__name__[5:] not in only:
                    continue
                ok, err = True, ""
                try:
                    fn(ctx)
                except AssertionError as e:
                    ok, err = False, str(e)
                except (
                    channels.ChannelError,
                    OSError,
                ) as e:  # a channel that raises fails the case
                    ok, err = False, f"{type(e).__name__}: {e}"
                case_rows.append(
                    {
                        "engine": name,
                        "channel": h.channel,
                        "case": fn.__name__[5:],
                        "ok": ok,
                        "err": err,
                    }
                )
                ctx.idle(10)
        finally:
            h.stop()
            fake.kill()
    return sends, case_rows


def _pct(vals: list, q: float) -> float:
    vals = sorted(vals)
    return round(vals[min(len(vals) - 1, int(q * len(vals)))], 1)


def summarise(sends: list, case_rows: list, load: list, build: str) -> dict:
    """The result.json the M25 tooling reads."""
    rows = []
    for eng, chn in sorted({(r["engine"], r["channel"]) for r in sends}):
        mine = [r for r in sends if (r["engine"], r["channel"]) == (eng, chn)]
        if chn == "none":
            rows.append(
                _row(f"channel_{eng}_none_missing", 1, "count", "lower", 1, "no adapter yet")
            )
            continue
        for key in ("ack", "turn_start", "turn_done"):
            vals = [r[f"{key}_ms"] for r in mine if r.get(f"{key}_ms") is not None]
            if vals:
                for q, label in ((0.5, "p50"), (0.9, "p90")):
                    rows.append(
                        _row(
                            f"channel_{eng}_{chn}_{key}_{label}_ms",
                            _pct(vals, q),
                            "ms",
                            "lower",
                            len(vals),
                            "",
                        )
                    )
        for key in ("false_idle", "false_busy", "fallback"):
            rows.append(
                _row(
                    f"channel_{eng}_{chn}_{key}",
                    sum(r.get(key, 0) for r in mine),
                    "count",
                    "lower",
                    len(mine),
                    "",
                )
            )
        failed = [c for c in case_rows if (c["engine"], c["channel"]) == (eng, chn) and not c["ok"]]
        rows.append(
            _row(
                f"channel_{eng}_{chn}_cases_failed",
                len(failed),
                "count",
                "lower",
                len([c for c in case_rows if c["engine"] == eng]),
                ",".join(c["case"] for c in failed),
            )
        )
    return {
        "section": "channel",
        "build": build,
        "date": datetime.datetime.now(datetime.timezone.utc).date().isoformat(),
        "load1": load,
        "rows": rows,
    }


def _row(metric, value, unit, better, n, note) -> dict:
    return {"metric": metric, "value": value, "unit": unit, "better": better, "n": n, "note": note}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("out_dir")
    ap.add_argument("--engines", default="reference")
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--smoke", action="store_true")
    a = ap.parse_args(argv)
    os.makedirs(a.out_dir, exist_ok=True)
    load = [os.getloadavg()[0]]
    run_id = time.strftime("%H%M%S")
    sends, case_rows = [], []
    for name in [e for e in a.engines.split(",") if e]:
        s, c = run_engine(name, a.n, a.smoke, a.out_dir, run_id)
        sends += s
        case_rows += c
    load.append(os.getloadavg()[0])
    try:
        build = (
            subprocess.run(
                ["git", "-C", ROOT, "rev-parse", "--short=8", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
            or "unknown"
        )
    except OSError:
        build = "unknown"
    for fname, rows in (("channel.jsonl", sends), ("cases.jsonl", case_rows)):
        with open(os.path.join(a.out_dir, fname), "w") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in rows)
    result = summarise(sends, case_rows, [round(min(load), 2), round(max(load), 2)], build)
    with open(os.path.join(a.out_dir, "result.json"), "w") as fh:
        json.dump(result, fh, indent=1)
    print(
        f"rig: {len(sends)} sends, {len(case_rows)} cases, "
        f"{sum(not c['ok'] for c in case_rows)} case failures -> {a.out_dir}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
