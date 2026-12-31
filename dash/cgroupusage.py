#!/usr/bin/env python3
"""Per-org usage straight from the cgroup files (stdlib only), for the cgroup runner (cct/runner.py).

Each org runs under `cct-<org>.slice` of the user manager (`<root>/cct.slice/cct-<org>.slice`), so
memory.current / pids.current / cpu.stat are the slice's OWN exact numbers (not a /proc RSS sum that
counts shared pages once per process). A slice that does not exist (flag off, org never spawned)
simply is not in the result: everything here degrades to "no data", never an error.
"""
import os
import re

NEAR = 0.85  # a slice at or above this share of its throttle point (else its hard cap) is "near"


def unit_part(raw):
    """Same rule as cct/runner.py unit_part: lowercase [a-z0-9_] ('-' would nest slices)."""
    return re.sub(r"[^a-z0-9_]+", "_", (raw or "").lower()).strip("_") or "unassigned"


def user_root(uid=None, base="/sys/fs/cgroup"):
    uid = os.getuid() if uid is None else uid
    return f"{base}/user.slice/user-{uid}.slice/user@{uid}.service/cct.slice"


def _num(path):
    """An int from a cgroup file; None for 'max', a missing file or garbage."""
    try:
        with open(path) as fh:
            t = fh.read().strip()
    except OSError:
        return None
    return int(t) if t.isdigit() else None


def _kv(path):
    out = {}
    try:
        with open(path) as fh:
            for line in fh:
                k, _, v = line.partition(" ")
                if v.strip().isdigit():
                    out[k] = int(v)
    except OSError:
        pass
    return out


def read_slice(path):
    """-> {mem, mem_high, mem_max, pids, pids_max, cpu_usec, oom_kill, high, max} or None when absent."""
    if not os.path.isdir(path):
        return None
    ev = _kv(f"{path}/memory.events")
    return {
        "mem": _num(f"{path}/memory.current"), "mem_high": _num(f"{path}/memory.high"),
        "mem_max": _num(f"{path}/memory.max"), "pids": _num(f"{path}/pids.current"),
        "pids_max": _num(f"{path}/pids.max"), "cpu_usec": _kv(f"{path}/cpu.stat").get("usage_usec"),
        "oom_kill": ev.get("oom_kill", 0), "high": ev.get("high", 0), "max": ev.get("max", 0),
    }


def snapshot(org_names, root=None):
    """-> {"host": slice-dict|None, "orgs": {org name: slice-dict}} for the orgs whose slice exists."""
    root = user_root() if root is None else root
    out = {"host": read_slice(root), "orgs": {}}
    for o in org_names:
        s = read_slice(f"{root}/cct-{unit_part(o)}.slice")
        if s is not None:
            out["orgs"][o] = s
    return out


def near_limit(s):
    """True when memory or pids sit at NEAR of their throttle point (else hard cap)."""
    if not s:
        return False
    for cur, hi, mx in ((s.get("mem"), s.get("mem_high"), s.get("mem_max")), (s.get("pids"), None, s.get("pids_max"))):
        cap = hi or mx
        if cur is not None and cap and cur >= NEAR * cap:
            return True
    return False


def cpu_pct(prev, cur, dt):
    """Percent of ONE core between two slice dicts `dt` seconds apart; None without a baseline or cpu data."""
    if not prev or not cur or not dt or dt <= 0:
        return None
    a, b = prev.get("cpu_usec"), cur.get("cpu_usec")
    if a is None or b is None or b < a:
        return None
    return round(100.0 * (b - a) / 1e6 / dt, 1)


def new_oom_kills(prev, cur):
    """-> {org: kills since `prev`}; an org with no baseline, or whose counter went backwards, is skipped."""
    out = {}
    for o, s in (cur or {}).items():
        p = (prev or {}).get(o)
        if p is not None and s["oom_kill"] > p["oom_kill"]:
            out[o] = s["oom_kill"] - p["oom_kill"]
    return out
