"""Kernel-truth probes for the pane state graph (#77, docs/STATE-GRAPH.md).

Each probe reads something the engine cannot paint: the process table and the socket tables.
Every function returns a value or ``None`` (UNKNOWN) and NEVER raises: a probe that cannot answer
says so, and the state machine turns that into an explicit UNKNOWN state instead of a guess.

Linux only in slice 1 (``/proc``); elsewhere every probe answers None. The proc root is a
parameter so tests build a fake tree.
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field

__all__ = ["Snapshot", "net_open", "snapshot", "tree", "work_of"]

_WORK_TICKS = 3  # a baseline child must burn >= 30 ms of CPU between ticks to count as working
_ESTABLISHED = "01"


@dataclass
class Snapshot:
    """One read of the process table (+ lazily the socket table), shared by a whole sweep."""

    root: str = "/proc"
    procs: dict[int, tuple[int, int]] = field(default_factory=dict)  # pid -> (ppid, cpu ticks)
    sockets: dict[str, bool] | None = None  # cache: socket inode -> ESTABLISHED to an external peer

    def children(self) -> dict[int, list[int]]:
        """Each parent pid mapped to its direct children."""
        out: dict[int, list[int]] = {}
        for pid, (ppid, _cpu) in self.procs.items():
            out.setdefault(ppid, []).append(pid)
        return out


def _stat(root: str, pid: str) -> tuple[int, int] | None:
    """``(ppid, utime+stime)`` of one process from /proc/<pid>/stat, or None."""
    try:
        with open(os.path.join(root, pid, "stat"), "rb") as fh:
            raw = fh.read()
        # `pid (comm) state ppid ...`: comm may hold spaces and parens: split after the LAST ")"
        rest = raw.rsplit(b")", 1)[1].split()
        return int(rest[1]), int(rest[11]) + int(rest[12])
    except (OSError, ValueError, IndexError):
        return None


def snapshot(root: str = "/proc") -> Snapshot:
    """Read every process's (ppid, cpu) once. An unreadable /proc gives an EMPTY snapshot."""
    snap = Snapshot(root=root)
    try:
        names = os.listdir(root)
    except OSError:
        return snap
    for name in names:
        if name.isdigit():
            st = _stat(root, name)
            if st is not None:
                snap.procs[int(name)] = st
    return snap


def tree(snap: Snapshot, pid: int) -> list[int] | None:
    """`pid` and all its descendants (pid first), or None when `pid` is not in the snapshot."""
    if pid not in snap.procs:
        return None
    kids = snap.children()
    out, todo = [], [pid]
    while todo:
        cur = todo.pop()
        out.append(cur)
        todo.extend(kids.get(cur, ()))
    return out


def work_of(
    snap: Snapshot,
    pids: list[int],
    baseline: set[int] | None,
    prev_cpu: dict[int, int],
) -> bool | None:
    """Is anything under the pane doing work this tick? None until a baseline exists.

    `pids[0]` is the pane's root (the shell or the engine itself) and is not counted: its own
    redraw CPU is not "work". A pid ABSENT from the baseline (taken at the last READY) is a
    transient child (a shell command, a test run); a baseline child counts only when its CPU
    time grew by >= `_WORK_TICKS` since the previous tick (an MCP server serving a call).
    """
    if baseline is None:
        return None
    for pid in pids[1:]:
        if pid not in baseline:
            return True
        cpu = snap.procs.get(pid, (0, 0))[1]
        if cpu - prev_cpu.get(pid, cpu) >= _WORK_TICKS:
            return True
    return False


def _external(addr_hex: str, *, loopback: bool) -> bool:
    """Is a /proc/net/tcp hex address a peer worth calling "the network"?"""
    try:
        raw = bytes.fromhex(addr_hex)
        if len(raw) == 4:  # v4: one little-endian word
            ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.IPv4Address(raw[::-1])
        else:  # v6: four little-endian words
            ip = ipaddress.IPv6Address(b"".join(raw[i : i + 4][::-1] for i in range(0, 16, 4)))
            ip = ip.ipv4_mapped or ip
    except ValueError:
        return False
    if ip.is_unspecified:
        return False
    return loopback or not ip.is_loopback


def _sockets(snap: Snapshot, *, loopback: bool) -> dict[str, bool] | None:
    """Inode -> True for ESTABLISHED sockets to an external peer; None if no table is readable."""
    if snap.sockets is not None:
        return snap.sockets
    table: dict[str, bool] = {}
    readable = False
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(snap.root, "net", name), encoding="ascii") as fh:
                lines = fh.read().splitlines()[1:]
        except (OSError, UnicodeDecodeError):
            continue
        readable = True
        for ln in lines:
            cols = ln.split()
            if len(cols) > 9 and cols[3] == _ESTABLISHED:
                table[cols[9]] = _external(cols[2].split(":")[0], loopback=loopback)
    snap.sockets = table if readable else None
    return snap.sockets


def net_open(snap: Snapshot, pids: list[int], *, loopback: bool = False) -> bool | None:
    """Does any process in `pids` hold an ESTABLISHED socket to a non-local peer?

    `loopback=True` counts local peers too (tests, and a model behind a local proxy).
    None when the socket table is unreadable (no /proc, e.g. macOS).
    """
    table = _sockets(snap, loopback=loopback)
    if table is None:
        return None
    for pid in pids:
        fd_dir = os.path.join(snap.root, str(pid), "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue  # the process exited between the snapshot and now: not a socket holder
        for fd in fds:
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
            except OSError:
                continue
            if target.startswith("socket:[") and table.get(target[8:-1]):
                return True
    return False
