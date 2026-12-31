"""`cct <name> --new --host auto`: place a NEW agent on the awake host with the most headroom.

Opt-in only: nothing here runs unless the caller wrote `--host auto`. Candidates are THIS host plus
every alias in the hosts registry (`<CCT_DIR>/hosts`, the same list `cct hosts check` walks). Each
remote host is asked once over ssh (one short shell script that reads /proc); a host that does not
answer is ASLEEP or unreachable and is skipped. Nothing here ever wakes a host: cct core has no wake
path (the dash's wake hook is a separate, human-pressed button). A host named in
CCT_HOST_AUTO_EXCLUDE (comma list of aliases; this host too) is off limits: never probed, never
picked. An explicit `--host <alias>` is not affected.

Headroom is the smaller of the free CPU share (1 - load1/cpus) and the free memory share
(MemAvailable/MemTotal). A host that reports no numbers (no /proc) has unknown headroom and is never
chosen; one under `MIN_FREE_MB` of free memory is skipped. Ties go to the host running fewer agents,
then to the lower name, so the answer is deterministic.
"""

from __future__ import annotations

import os
import sys
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, TextIO

from . import machines, remote
from .errors import CctError, failed

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

__all__ = ["HERE", "MIN_FREE_MB", "HostStat", "candidates", "headroom", "pick", "plan"]

HERE = "here"  # what pick() returns when THIS host wins (the spawn flag value that pins it)
PROBE_DEADLINE = 5.0  # seconds for ALL probes together; a host silent by then counts as asleep
MIN_FREE_MB = 1024  # a host with less free memory than this is not offered a new agent
PROBE_SCRIPT = "echo L; cat /proc/loadavg; echo N; nproc; echo M; cat /proc/meminfo"


@dataclass(frozen=True)
class HostStat:
    """What one candidate host looked like when asked."""

    host: str
    up: bool
    load1: float | None = None
    ncpu: int | None = None
    mem_free_mb: int | None = None
    mem_total_mb: int | None = None
    agents: int = 0
    note: str = ""


def parse_probe(text: str) -> tuple[float | None, int | None, int | None, int | None]:
    """PROBE_SCRIPT output -> (load1, ncpu, mem_free_mb, mem_total_mb); None for what is missing."""
    section = ""
    load: float | None = None
    ncpu: int | None = None
    total = free = None
    for line in (text or "").splitlines():
        word = line.strip()
        if word in ("L", "N", "M"):
            section = word
        elif section == "L" and load is None:
            load = _flt(word.split(" ", 1)[0])
        elif section == "N" and ncpu is None:
            ncpu = _int(word)
        elif section == "M":
            key, _, rest = word.partition(":")
            kb = _int(rest.split()[0]) if rest.split() else None
            if key == "MemTotal":
                total = kb
            elif key == "MemAvailable":
                free = kb
    return load, ncpu, _mb(free), _mb(total)


def _flt(raw: str) -> float | None:
    try:
        return float(raw)
    except ValueError:
        return None


def _int(raw: str) -> int | None:
    try:
        return int(raw)
    except ValueError:
        return None


def _mb(kb: float | None) -> int | None:
    return None if kb is None else int(kb) // 1024


def _slurp(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def local_stat(host: str, proc: str = "/proc", ncpu: int | None = None) -> HostStat:
    """THIS host, read straight from /proc (no ssh)."""
    text = f"L\n{_slurp(os.path.join(proc, 'loadavg'))}\nM\n{_slurp(os.path.join(proc, 'meminfo'))}"
    cpus = ncpu if ncpu is not None else os.cpu_count()
    load, _n, free, total = parse_probe(text + f"\nN\n{cpus or ''}\n")
    return HostStat(host, True, load, cpus, free, total)


def probe_remote(cfg: Config, host: str) -> HostStat:
    """Ask `host` once. No answer (ssh 255, or the probe deadline) = asleep or unreachable."""
    try:
        r = remote.run(cfg, host, [], script=PROBE_SCRIPT)
    except CctError as e:
        return HostStat(host, False, note=f"no answer in time ({e})")
    if r.returncode == 255:
        return HostStat(host, False, note="asleep or unreachable")
    if r.returncode != 0:
        return HostStat(host, True, note=f"probe failed (rc {r.returncode})")
    load, ncpu, free, total = parse_probe(r.stdout or "")
    return HostStat(host, True, load, ncpu, free, total)


def headroom(s: HostStat) -> float | None:
    """0.0 (full) .. 1.0 (idle): the smaller free CPU or memory share; None = unknown."""
    shares = []
    if s.load1 is not None and s.ncpu:
        shares.append(max(0.0, 1.0 - s.load1 / s.ncpu))
    if s.mem_free_mb is not None and s.mem_total_mb:
        shares.append(min(1.0, s.mem_free_mb / s.mem_total_mb))
    return min(shares) if shares else None


def candidates(cfg: Config) -> list[str]:
    """The hosts a placement may use: the hosts registry, minus this host's own aliases."""
    own = remote.self_labels(cfg)
    return [h for h in remote.list_hosts(cfg) if h not in own]


def excluded_hosts(cfg: Config) -> set[str]:
    """The CCT_HOST_AUTO_EXCLUDE aliases, casefolded."""
    raw = cfg.env.get("CCT_HOST_AUTO_EXCLUDE") or ""
    return {h.strip().casefold() for h in raw.split(",") if h.strip()}


def _detail(s: HostStat) -> str:
    bits = []
    if s.load1 is not None:
        bits.append(f"load {s.load1:.1f}" + (f"/{s.ncpu} cpu" if s.ncpu else ""))
    if s.mem_free_mb is not None:
        bits.append(f"{s.mem_free_mb / 1024:.1f} GB free")
    bits.append(f"{s.agents} agent{'' if s.agents == 1 else 's'}")
    return ", ".join(bits)


def _verdict(s: HostStat) -> tuple[str, float | None]:
    """(why it is not eligible, or '') and its headroom."""
    if not s.up:
        return f"{s.note} (skipped; never woken)", None
    if s.note:
        return f"{s.note} (skipped)", None
    h = headroom(s)
    if h is None:
        return "no load data (skipped)", None
    if s.mem_free_mb is not None and s.mem_free_mb < MIN_FREE_MB:
        return f"under {MIN_FREE_MB} MB free (skipped)", h
    return "", h


def plan(stats: list[HostStat]) -> tuple[HostStat | None, list[str]]:
    """Pick the winner among `stats` and describe every host (pure: tests feed a fake table)."""
    rows = [(s, *_verdict(s)) for s in stats]
    ok = sorted(
        ((s, h) for s, why, h in rows if not why and h is not None),
        key=lambda t: (-round(t[1], 3), t[0].agents, t[0].host),
    )
    best = ok[0][0] if ok else None
    lines = []
    for s, why, h in rows:
        tail = why or f"headroom {round((h or 0) * 100)}%" + ("  <- chosen" if s is best else "")
        state = "up    " if s.up else "asleep"
        lines.append(f"  {s.host:<14} {state}  {_detail(s) if s.up else '':<34} {tail}")
    return best, lines


def pick(
    cfg: Config,
    *,
    out: TextIO | None = None,
    probe: Callable[[Config, str], HostStat] = probe_remote,
    local: Callable[[str], HostStat] = local_stat,
    agents: dict[str, int] | None = None,
    deadline: float = PROBE_DEADLINE,
) -> str:
    """The `--host` value for a NEW agent: a hosts alias, or `HERE`. Prints which and why."""
    out = sys.stderr if out is None else out
    counts = agents if agents is not None else _agent_counts(cfg)
    here = cfg.host_label
    off = excluded_hosts(cfg)
    here_off = any(label.casefold() in off for label in remote.self_labels(cfg) | {here})
    found = candidates(cfg)
    out_of_bounds = [here] if here_off else []
    out_of_bounds += [h for h in found if h.casefold() in off]
    stats = [] if here_off else [local(here)]
    stats += _probe_all(cfg, [h for h in found if h.casefold() not in off], probe, deadline)
    stats = [replace(s, agents=counts.get(s.host, 0)) for s in stats]
    best, lines = plan(stats)
    print(f"cct: --host auto: {len(stats)} host{'' if len(stats) == 1 else 's'} checked", file=out)
    lines += [f"  {h:<14} excluded (CCT_HOST_AUTO_EXCLUDE)" for h in out_of_bounds]
    for line in lines:
        print(f"cct:{line}", file=out)
    if best is None:
        raise failed(
            "cct: --host auto: no awake host with load data and enough free memory; name one with "
            "--host <alias> (cct hosts check shows which are up)"
        )
    print(
        f"cct: --host auto picks {machines.friendly(cfg, best.host)}: the most headroom "
        "among the awake hosts (none was woken)",
        file=out,
    )
    return HERE if best.host == here else best.host


def _probe_all(
    cfg: Config, hosts: list[str], probe: Callable[[Config, str], HostStat], deadline: float
) -> list[HostStat]:
    """Probe every host side by side under ONE overall deadline; a silent host counts as asleep."""
    if not hosts:
        return []
    ex = ThreadPoolExecutor(max_workers=min(len(hosts), 8), thread_name_prefix="host-auto")
    futs = {h: ex.submit(probe, cfg, h) for h in hosts}
    wait(futs.values(), timeout=deadline)
    ex.shutdown(wait=False, cancel_futures=True)  # never wait for a stuck ssh
    note = f"no answer in {deadline:g} s (asleep or unreachable)"
    return [
        f.result() if f.done() and f.exception() is None else HostStat(h, False, note=note)
        for h, f in futs.items()
    ]


def _agent_counts(cfg: Config) -> dict[str, int]:
    """Agents per host from the replicated mappings (no ssh); {} when the DB is off."""
    from . import remotels

    counts: dict[str, int] = {}
    for row in remotels.remote_agents(cfg, all_hosts=True):
        counts[row["host"]] = counts.get(row["host"], 0) + 1
    return counts
