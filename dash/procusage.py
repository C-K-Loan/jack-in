#!/usr/bin/env python3
"""CPU and RAM per org, from /proc only (stdlib, no ps/top, no deps). One pass reads each process's stat (ticks, rss, ppid, start time) and its cwd link.
A process belongs to an org by (1) its cwd under <agent_root>/<folder>/, else (2) the nearest ancestor that is a tmux pane process of a known agent session
(agents often cd to /tmp), else (3) the nearest ancestor whose cwd is in an org, else "other". CPU % is a delta of ticks between two passes (percent of ONE core),
keyed by (pid, start time) so a reused pid never counts. RAM is summed RSS (shared pages are counted once per process, so it is an upper bound)."""
import os, time

CLK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
OTHER = "other"
SHARED = "shared"  # infrastructure that serves every org (the tmux server): never in an org
TMUX_SERVER = "tmux: server"


def snapshot(proc="/proc"):
    """-> {pid: {ppid, ticks, rss, start, cwd}}; a process that vanishes mid-read or hides its cwd just lacks that field."""
    out = {}
    try:
        names = os.listdir(proc)
    except OSError:
        return out
    for n in names:
        if not n.isdigit():
            continue
        try:
            with open(f"{proc}/{n}/stat", "rb") as fh:
                raw = fh.read().decode("utf-8", "replace")
            comm = raw[raw.index("(") + 1:raw.rindex(")")][:40]
            f = raw[raw.rindex(")") + 2:].split()  # after "pid (comm) ": state is f[0]; comm can hold spaces and parentheses
            row = {"ppid": int(f[1]), "ticks": int(f[11]) + int(f[12]), "start": int(f[19]), "rss": int(f[21]) * PAGE, "cwd": "", "comm": comm}
        except (OSError, ValueError, IndexError):
            continue
        try:
            row["cwd"] = os.readlink(f"{proc}/{n}/cwd")
        except OSError:
            pass
        out[int(n)] = row
    return out


def attribute(snap, agent_root, folder_org, pane_org):
    """-> {pid: org}. folder_org maps a ~/Agent folder to an org name; pane_org maps a tmux pane pid to its agent's org."""
    pre = agent_root.rstrip("/") + "/"
    memo = {}

    def by_cwd(p):
        c = snap[p]["cwd"]
        if c.startswith(pre):
            folder = c[len(pre):].split("/", 1)[0]
            if folder:
                return folder_org.get(folder, folder)
        return None

    def walk(p):
        """Pane ancestry is the truth; the cwd (own, then the nearest ancestor's) is only the fallback for a process under no agent pane."""
        if snap[p].get("comm") == TMUX_SERVER:  # one daemon serves every org; its cwd is only where the first session started
            return SHARED
        chain, cur = [], p
        while cur in snap and len(chain) < 64:
            chain.append(cur)
            if cur in pane_org:
                return pane_org[cur]
            cur = snap[cur]["ppid"]
        for c in chain:
            o = by_cwd(c)
            if o is not None:
                return o
        return OTHER

    return {p: walk(p) for p in snap}


def rollup(per, who, snap=None, top=5):
    """per: {pid: {cpu, rss}} + who: {pid: group} -> {group: {cpu, rss, procs}}; cpu is None while there is no baseline. With `snap`, the OTHER group also lists its `top`
    process NAMES (comm, summed over every process of that name; never a pid), biggest CPU then RAM first, so 'other' is not one opaque number."""
    out, names = {}, {}
    for p, r in per.items():
        g = who.get(p, OTHER)
        o = out.setdefault(g, {"cpu": 0.0, "rss": 0, "procs": 0})
        o["rss"] += r["rss"]
        o["procs"] += 1
        if r["cpu"] is None or o["cpu"] is None:
            o["cpu"] = None
        else:
            o["cpu"] += r["cpu"]
        if snap is not None and g in (OTHER, SHARED) and p in snap:
            c = names.setdefault(g, {}).setdefault(snap[p].get("comm") or "?", {"comm": snap[p].get("comm") or "?", "cpu": 0.0, "rss": 0, "procs": 0})
            c["rss"] += r["rss"]
            c["procs"] += 1
            if r["cpu"] is not None:
                c["cpu"] += r["cpu"]
    for o in out.values():
        if o["cpu"] is not None:
            o["cpu"] = round(o["cpu"], 2)
    if snap is not None:
        for g, nm in names.items():
            out[g]["top"] = [{**c, "cpu": round(c["cpu"], 2)} for c in sorted(nm.values(), key=lambda c: (-c["cpu"], -c["rss"], c["comm"]))[:top]]
    return out


class Sampler:
    """Keeps the previous pass so the next one can turn tick deltas into CPU % (percent of one core). sample() -> (snap, per-pid {cpu, rss}); the first pass has cpu None."""

    def __init__(self, proc="/proc", clock=time.monotonic):
        self.proc, self.clock, self.prev, self.t = proc, clock, {}, None

    def sample(self):
        snap = snapshot(self.proc)
        return snap, self.feed(snap, self.clock())

    def feed(self, snap, now, clk=CLK):
        """per-pid {cpu, rss} for a snapshot taken at `now` (any monotonic clock, in seconds; `clk` = that host's ticks per second). A remote host's snapshot arrives over ssh and is fed here."""
        dt = None if self.t is None else now - self.t
        per = {}
        for p, r in snap.items():
            old = self.prev.get(p)
            cpu = None
            if dt and dt > 0:
                cpu = 0.0
                if old and old[0] == r["start"] and r["ticks"] >= old[1]:  # same pid AND same start time, or it is a different process
                    cpu = 100.0 * (r["ticks"] - old[1]) / clk / dt
            per[p] = {"cpu": cpu, "rss": r["rss"]}
        self.prev = {p: (r["start"], r["ticks"]) for p, r in snap.items()}
        self.t = now
        return per
