"""srv.machines: the Machines tab, one row per host: up or asleep, load, free memory, agents running.

Nothing here talks to a host on a page load. The page reads `table()`, which joins what the dash already
holds: the rows every host answered in the last `cct top --json` round (`_REMOTE["rows"]`, an
`(unreachable)` row = asleep) and the small load/memory sample `collect()` takes in that same round, over
the host's live sshmux connection. A host with no sample yet shows dashes; a sleeping host keeps its
last sample, greyed. The dash imports nothing from cct, so the /proc parse is restated here
(cct/hostload.py has the CLI side).
"""

import os
import subprocess
import time

import sshmux

STATS_CMD = "echo L; cat /proc/loadavg; echo N; nproc; echo M; cat /proc/meminfo"
_STATS: dict = {}  # host alias -> {"t": when sampled, "load1", "ncpu", "free_mb", "total_mb"}


def _num(raw, kind):
    try:
        return kind(raw)
    except ValueError:
        return None


def parse(text):
    """The STATS_CMD answer -> {"load1", "ncpu", "free_mb", "total_mb"}; a part it cannot read is None."""
    out = {"load1": None, "ncpu": None, "free_mb": None, "total_mb": None}
    section = ""
    for line in (text or "").splitlines():
        word = line.strip()
        if word in ("L", "N", "M"):
            section = word
        elif section == "L" and out["load1"] is None:
            out["load1"] = _num(word.split(" ", 1)[0], float)
        elif section == "N" and out["ncpu"] is None:
            out["ncpu"] = _num(word, int)
        elif section == "M":
            key, _, rest = word.partition(":")
            kb = _num(rest.split()[0], int) if rest.split() else None
            if key in ("MemTotal", "MemAvailable") and kb is not None:
                out["total_mb" if key == "MemTotal" else "free_mb"] = kb // 1024
    return out


def collect(h, now=None, run=sshmux.run):
    """Sample host h once (one short command over its live ssh connection) and keep it. A host that does not answer keeps its last sample.
    The 3 s cap is deliberate: this runs inside the remote poll round, so a slow host would stretch the round and delay every other host's rows; a missed sample only means the old one stays."""
    try:
        r = run(h, STATS_CMD, subprocess.run, capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    got = parse(r.stdout)
    _STATS[h] = {**got, "t": time.time() if now is None else now}
    return _STATS[h]


def local_sample(proc="/proc", ncpu=None):
    """This machine, read straight from /proc."""
    parts = []
    for marker, name in (("L", "loadavg"), ("M", "meminfo")):
        try:
            with open(os.path.join(proc, name), encoding="utf-8") as fh:
                parts.append(f"{marker}\n{fh.read()}")
        except OSError:
            parts.append(marker)
    cpus = ncpu if ncpu is not None else os.cpu_count()
    return parse("\n".join(parts) + f"\nN\n{cpus or ''}\n")


def _row(name, loc, state, agents, sample, now):
    s = sample or {}
    return {
        "host": name,
        "loc": loc,
        "state": state,
        "load1": s.get("load1"),
        "ncpu": s.get("ncpu"),
        "free_mb": s.get("free_mb"),
        "total_mb": s.get("total_mb"),
        "sample_age_s": round(now - s["t"]) if s.get("t") is not None else None,
        "agents": agents,
    }


def table(local_name, local_loc, local_agents, hosts, rows, host_t, loc_of, now=None, local=None, stats=None):
    """One row per machine, this one first. `rows` are the dash's remote rows, `host_t` the hosts that have answered a round (alias -> when), `hosts` the polled aliases, `loc_of(alias)` its
    `os/machine` label. A host is `up` when its last round brought rows (even none), `asleep` when it brought the one `(unreachable)` row, `unknown` before its first round. Pure over its inputs."""
    now = time.time() if now is None else now
    stats = _STATS if stats is None else stats
    out = [_row(local_name, local_loc, "up", local_agents, {**(local or local_sample()), "t": now}, now)]
    for h in hosts:
        mine = [r for r in rows if r["name"].startswith(h + ":")]
        down = any("(unreachable)" in r["name"] for r in mine)
        live = sum(1 for r in mine if r.get("state") == "live" and not r.get("asleep"))
        state = "unknown" if h not in host_t else "asleep" if down else "up"
        out.append(_row(h, loc_of(h), state, live, stats.get(h), now))
    return {"t": now, "hosts": out}
