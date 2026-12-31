#!/usr/bin/env python3
"""The measurement behind DESIGN.md §12 ruling 4: `auto` = pty > ipc > keystrokes, or not.

usage: pty_vs_ipc_bench.py [--n 8] [--busy 3] [--out FILE.md]

A derived default needs its inputs (PR-3 gate). The three send carriers are driven
against the SAME dummy engine in a throwaway sandbox (the test harness's `Iso`, so nothing here
can touch a real ~/.claude or a real tmux server) and the figures that pick the order are
printed as one markdown table:

  * wall latency of `cct send` to its rc, idle target and BUSY target (mid-turn), median + p90;
  * delivery latency: the engine's own arrival stamp minus the send's start (what the target
    saw, independent of how long the verify took);
  * confirmation grade: the rc histogram (0 turn-confirmed / 5 unconfirmed / 3 refused / 8 held)
    and the bus `confirm` values, plus whether a byte-level receipt rode the row;
  * the two properties latency cannot show: a target whose harness HOLDS cross-session inbound
    (#129: `DUMMY_IPC_HOLD`), and a human ATTACHED with a draft parked (HTY R1).

Every cell runs under one send env (settle 8 s, so a 3 s turn is waited out; throttle 0, so the
per-pane gap does not dominate a serial loop). Idle sends reuse one target per carrier; each busy
send gets a FRESH target mid-turn (the dummy is busy only right after boot), so busy cells cost
~`--busy` seconds each and `--n` is halved for them. Numbers are box-dependent and only the
RELATIVE shape matters: read them next to the table in DESIGN.md §12, not instead of it.

NOT a test and NOT gate-measured: `_scripts/` is ruff-linted only. Run it on a quiet box; a
concurrent pytest session shares the tmux binary but not the server or the sandbox.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import time
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "test"))
sys.path.insert(0, REPO)

import conftest  # noqa: E402 — the harness's sandbox, stood up by hand below

SEND_ENV = {
    "CCT_SEND_SETTLE_TIMEOUT": "8",
    "CCT_SEND_TOTAL_TIMEOUT": "12",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_MAX_ATTEMPTS": "2",
    "CCT_SEND_THROTTLE": "0",
}
CARRIERS = ("keys", "ipc", "pty")


def _ipc_dir(iso: Any, tag: str) -> str:
    d = os.path.join(iso.state_dir, f"ipc-{tag}")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _spawn(iso: Any, carrier: str, tag: str, **engine_env: str) -> tuple[str, str, dict[str, str]]:
    """A ready, titled dummy for `carrier`; (name, uuid, the send env that selects the carrier)."""
    name = iso.name(f"bench-{carrier}-{tag}")
    env = dict(engine_env)
    send_env: dict[str, str] = dict(SEND_ENV)
    flags: list[str] = []
    if carrier == "keys":
        send_env["CCT_SEND_TRANSPORT"] = "scrape"
    elif carrier == "ipc":
        env["CCT_IPC_SOCK_DIR"] = send_env["CCT_IPC_SOCK_DIR"] = _ipc_dir(iso, tag)
    else:
        flags.append("--pty")
        # the pen is taken under `auto` even when the engine ALSO binds a socket: the point
        # of the order. Give it one so the comparison is pen-vs-socket on one target shape.
        env["CCT_IPC_SOCK_DIR"] = send_env["CCT_IPC_SOCK_DIR"] = _ipc_dir(iso, tag)
    iso.run(name, "--new", "--detach", *flags, env=env, check=0)  # --new: skip the near-name guard
    if "BUSY_SECONDS" in engine_env:
        conftest.wait_for(
            lambda: "esc to interrupt" in iso.pane_text(name), desc="busy", timeout=20
        )
    else:
        iso.wait_ready(name)
        conftest.wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titled", timeout=20)
    return name, iso.read_mapping(name)["uuid"], send_env


def _row_for(iso: Any, payload: str) -> dict[str, Any]:
    rows = [json.loads(ln) for ln in iso.bus_lines() if '"kind": "send"' in ln]
    ours = [r for r in rows if r.get("text") == payload]
    return ours[-1] if ours else {}


def _arrival(iso: Any, uuid: str, payload: str, t0: float) -> float | None:
    for _ in range(100):
        got = [r for r in iso.dummy_received(uuid) if payload in r.get("text", "")]
        if got:
            return float(got[0]["ts"]) - t0
        time.sleep(0.05)
    return None


def _one_send(iso: Any, name: str, uuid: str, send_env: dict[str, str], payload: str) -> dict:
    t0 = time.time()
    r = iso.run("send", name, payload, env=send_env, timeout=60, check=None)
    wall = time.time() - t0
    row = _row_for(iso, payload)
    return {
        "wall": wall,
        "rc": r.returncode,
        "confirm": row.get("confirm", "-") if row else "(no row)",
        "state": row.get("target_state", "-") if row else "-",
        "receipt": bool(row.get("receipt")) if row else False,
        "arrival": _arrival(iso, uuid, payload, t0) if r.returncode in (0, 5) else None,
        "err": (r.stderr or "").strip().splitlines()[-1:] if r.returncode not in (0, 5) else [],
    }


def _summarise(samples: list[dict]) -> dict[str, Any]:
    walls = sorted(s["wall"] for s in samples)
    arrivals = sorted(s["arrival"] for s in samples if s["arrival"] is not None)
    rcs: dict[int, int] = {}
    confirms: dict[str, int] = {}
    for s in samples:
        rcs[s["rc"]] = rcs.get(s["rc"], 0) + 1
        confirms[s["confirm"]] = confirms.get(s["confirm"], 0) + 1

    def p(v: list[float], q: float) -> float | None:
        if not v:
            return None
        return v[min(len(v) - 1, round(q * (len(v) - 1)))]

    return {
        "n": len(samples),
        "wall_med": statistics.median(walls) if walls else None,
        "wall_p90": p(walls, 0.9),
        "arr_med": statistics.median(arrivals) if arrivals else None,
        "rcs": rcs,
        "confirms": confirms,
        "receipts": sum(1 for s in samples if s["receipt"]),
        "states": sorted({s["state"] for s in samples}),
    }


def _fmt(v: float | None) -> str:
    return "-" if v is None else f"{v:.2f}"


def _hist(d: dict[Any, int]) -> str:
    return " ".join(f"{k}x{v}" for k, v in sorted(d.items(), key=lambda kv: str(kv[0])))


def run(n: int, busy: float) -> tuple[str, dict[str, Any]]:
    """Drive every cell; return (markdown, raw)."""
    conftest.X07 = conftest.X07State()
    iso = conftest.Iso()
    raw: dict[str, Any] = {"n": n, "busy": busy, "cells": {}, "hold": {}, "draft": {}}
    try:
        # ── idle ──
        for c in CARRIERS:
            name, uuid, env = _spawn(iso, c, "idle")
            samples = [_one_send(iso, name, uuid, env, f"idle {c} {i}") for i in range(n)]
            raw["cells"][f"{c}/idle"] = {"summary": _summarise(samples), "samples": samples}
        # ── busy: a fresh mid-turn target per send ──
        nb = max(2, n // 2)
        for c in CARRIERS:
            samples = []
            for i in range(nb):
                name, uuid, env = _spawn(iso, c, f"busy{i}", BUSY_SECONDS=str(busy))
                samples.append(_one_send(iso, name, uuid, env, f"busy {c} {i}"))
                iso.tmux("kill-session", "-t", f"={name}:")
            raw["cells"][f"{c}/busy"] = {"summary": _summarise(samples), "samples": samples}
    finally:
        iso.kill_server()
    # ── hold: the target's harness holds cross-session inbound (#129) ──
    # A FRESH sandbox (own tmux server) per carrier: tmux fixes a server's environment at its
    # first spawn and `DUMMY_IPC_HOLD` is not in cct's passthrough list, so on a reused server
    # the dummy never sees the knob and nothing is held (measured: rc 0 on every carrier).
    for c in CARRIERS:
        iso = conftest.Iso()
        try:
            name, uuid, env = _spawn(iso, c, "hold", DUMMY_IPC_HOLD="1")
            raw["hold"][c] = _one_send(iso, name, uuid, env, f"hold {c}")
        finally:
            iso.kill_server()
    iso = conftest.Iso()
    try:
        # ── attached human draft (HTY R1) ──
        draft = "half a thought the human is still typing"
        for c in CARRIERS:
            name, uuid, env = _spawn(iso, c, "draft")
            iso.tmux("send-keys", "-t", f"={name}:", "-l", "--", draft)
            conftest.wait_for(lambda name=name: draft in iso.pane_text(name), desc="draft visible")
            with conftest.attached(iso, name):
                s = _one_send(iso, name, uuid, env, f"draft {c}")
                s["draft_intact"] = draft in iso.pane_text(name)
            raw["draft"][c] = s
    finally:
        iso.kill_server()
    shutil.rmtree(conftest.X07.sandbox, ignore_errors=True)

    lines = [
        "| carrier / target | n | wall med s | wall p90 s | arrival med s | rc | confirm | "
        "receipt | row state |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for key, cell in raw["cells"].items():
        s = cell["summary"]
        lines.append(
            f"| {key} | {s['n']} | {_fmt(s['wall_med'])} | {_fmt(s['wall_p90'])} | "
            f"{_fmt(s['arr_med'])} | {_hist(s['rcs'])} | {_hist(s['confirms'])} | "
            f"{s['receipts']}/{s['n']} | {','.join(s['states'])} |"
        )
    lines += ["", "| property | keys | ipc | pty |", "|---|---|---|---|"]
    hold = raw["hold"]
    lines.append(
        "| harness HOLDS cross-session inbound (#129) | "
        + " | ".join(f"rc {hold[c]['rc']} ({hold[c]['confirm']})" for c in CARRIERS)
        + " |"
    )
    dr = raw["draft"]
    lines.append(
        "| human ATTACHED with a draft parked | "
        + " | ".join(
            f"rc {dr[c]['rc']}, draft {'intact' if dr[c]['draft_intact'] else 'CLOBBERED'}"
            for c in CARRIERS
        )
        + " |"
    )
    return "\n".join(lines), raw


def main(argv: list[str] | None = None) -> int:
    """CLI."""
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--n", type=int, default=8, help="idle sends per carrier (busy: n//2)")
    ap.add_argument("--busy", type=float, default=3.0, help="BUSY_SECONDS for the mid-turn targets")
    ap.add_argument("--out", help="write the markdown table (and <out>.json raw) here too")
    a = ap.parse_args(argv)
    md, raw = run(a.n, a.busy)
    print(md)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(md + "\n")
        with open(a.out + ".json", "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=1, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
