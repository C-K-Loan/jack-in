"""Shared helpers for the core OPTIMIZE benches: a throwaway cct home, timing, a JSON report.

Every bench here runs against a SANDBOX (`HOME` and `CCT_DIR` under a fresh temp dir, no site
profile), never against `~/.cct`. Nothing here calls a model, tmux or ssh.
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from typing import Any

REPO = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

STORES = "orgs,bus,agent_status,fleet_reports,transcripts,mappings"


def sandbox(prefix: str, root: str | None = None) -> str:
    """A fresh temp dir (under `root`, default the system temp dir); the caller removes it."""
    return tempfile.mkdtemp(prefix=f"cct-bench-{prefix}-", dir=root)


def env_for(base: str, role: str, *, primary: str = "local") -> dict[str, str]:
    """The environment of one sandboxed cct host (`role` is just a sub-folder name)."""
    home = os.path.join(base, role)
    os.makedirs(os.path.join(home, "cct"), exist_ok=True)
    return {
        "HOME": home,
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "CCT_DIR": os.path.join(home, "cct"),
        "CCT_PROFILE": os.path.join(home, "no-profile"),
        "CCT_DB": "on",
        "CCT_DB_PRIMARY": primary,
        "CCT_DB_STORES": STORES,
        "CCT_NO_DAEMON": "1",
        "CCT_SEND_ORIGIN": "bench",
    }


def cfg_for(base: str, role: str, *, primary: str = "local") -> Any:
    from cct.config import Config

    return Config.from_env(env_for(base, role, primary=primary))


def timed(fn: Any, *a: Any, **kw: Any) -> tuple[float, Any]:
    t = time.perf_counter()
    out = fn(*a, **kw)
    return time.perf_counter() - t, out


def pcts(samples: list[float]) -> dict[str, float]:
    """p50/p95/max in milliseconds."""
    s = sorted(samples)
    if not s:
        return {"n": 0}
    return {
        "n": len(s),
        "p50_ms": round(statistics.median(s) * 1000, 3),
        "p95_ms": round(s[min(len(s) - 1, int(len(s) * 0.95))] * 1000, 3),
        "max_ms": round(s[-1] * 1000, 3),
    }


def grow_primary(cfg: Any, target_mb: float, *, body_bytes: int = 1500) -> int:
    """Append bus rows to the sandbox primary until the file is about `target_mb`; return rows.

    Bus rows are what the live primary is mostly made of (an op + its projection row + five
    indexes), so the page mix is close to the real file. Batches of 256, one transaction each.
    """
    from cct import db, dbbus

    p = db.primary_path(cfg)
    n = 0
    while os.path.getsize(p) + _wal(p) < target_mb * (1 << 20):
        ops = []
        for _ in range(256):
            pad = os.urandom(body_bytes // 2).hex()  # about 2:1 under gzip, like real message text
            rec = {"ts": "2026-12-08T00:00:00Z", "from": "bench", "to": f"agent-{n % 200}",
                   "project": "bench", "priority": "normal", "kind": "send",
                   "text": f"{n} {pad}"}  # fmt: skip
            ops.append(dbbus.make_append(cfg, n, json.dumps(rec)))
            n += 1
        res = db.apply(cfg, ops)
        if res[0].get("outcome") != "applied":
            raise SystemExit(f"bench: the sandbox primary refused a bus row: {res[0]}")
    return n


def _wal(p: str) -> int:
    try:
        return os.path.getsize(p + "-wal")
    except OSError:
        return 0


def report(name: str, result: dict[str, Any], out: str | None) -> None:
    """Print the result as JSON (and write it to `out` when given)."""
    doc = {"bench": name, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "host": os.uname().nodename, "load1": os.getloadavg()[0], **result}  # fmt: skip
    text = json.dumps(doc, indent=2)
    print(text)
    if out:
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")


def cleanup(base: str, keep: bool) -> None:
    if keep:
        print(f"(kept sandbox {base})", file=sys.stderr)
    else:
        shutil.rmtree(base, ignore_errors=True)
