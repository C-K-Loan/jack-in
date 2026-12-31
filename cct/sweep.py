"""`cct sweep`: reap the process leftovers that test runs and mypy daemons leave on this host.

The idle-session reaper (`reaper.py`) suspends agents; this module cleans the OTHER leftovers that
ate a host's RAM and swap: killed gate runs strand their tmux servers, dummy engines and pty
holders (ppid 1, days old), and every worktree's `dmypy` daemon stays up forever. Classes:

    dmypy   a mypy daemon idle for DMYPY_AGE whose cwd is not a prod/train checkout
    orphan  a dummy engine, or a test pty holder (`python [-S -I] -c <ptyholder boot>` run against a
            `cctt-sandbox-*` dir), older than ORPHAN_AGE whose parent is gone (ppid 1, user systemd)
    tmux    a `tmux -L cct-test-*` / `rmt-<runid>` server older than TMUX_AGE: `kill-server`, then
            the socket file in /tmp/tmux-<uid>/ is MOVED to <cct_dir>/trash/ (no deletes)

Safety, in this order: own uid only; exact pids from /proc, never a pattern kill; each class matches
an exact cmdline shape (never a bare `python`); anything in the live-session pty registry (holder,
engine, face pid, or a descendant of one) is untouchable; the default tmux server and any socket
without a test prefix are never named. DRY RUN unless `apply`; every action taken is appended to
<cct_dir>/reaper.log as `ts | class | pid | age | cmdline head`. SIGTERM only, after the pid's
start time is re-read (a recycled pid is skipped). A test tmux server whose socket file is gone
(test teardown deleted it, the server lingers) cannot be reached by `kill-server`: it gets SIGTERM
by exact pid after the argv / `-L` prefix / age re-check, logged `killed (socket gone)`.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import killguard, privdirs
from .jsonio import read_json
from .ptyholder import tmux_bin

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

__all__ = [
    "DMYPY_AGE",
    "ORPHAN_AGE",
    "TMUX_AGE",
    "Proc",
    "Row",
    "apply",
    "plan",
    "scan",
]

DMYPY_AGE = 7200.0  # idle/older than 2 h
ORPHAN_AGE = 3600.0  # 1 h
TMUX_AGE = 7200.0  # 2 h
LOG_HEAD = 120  # cmdline characters kept in the log

_BOOT_HEAD = "import sys;sys.path.insert(0,sys.argv[1]);from cct.ptyholder import main"
_TEST_SOCK = re.compile(r"^(cct-test-.+|rmt-[0-9a-f]{6})$")  # conftest: Iso.socket / RUNID remote
_PROTECTED_DIRS = re.compile(r"^(cct-prod|cct-train\d*|cct-clean-gate.*|cct-gate-lane-train.*)$")


@dataclass
class Proc:
    """One own-uid process as read from /proc."""

    pid: int
    ppid: int
    start: int  # clock ticks since boot (the pid's identity together with the pid)
    age: float
    argv: list[str]
    cwd: str = ""


@dataclass
class Row:
    """One planned action: what class, which pid (or socket), why it is shown."""

    cls: str  # dmypy | orphan | tmux
    pid: int
    age: float
    head: str
    sock: str = ""  # tmux only
    start: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


def scan(proc_root: str = "/proc", uid: int | None = None, now: float | None = None) -> list[Proc]:
    """Every process of `uid` (default: ours) as a `Proc`; foreign pids are dropped."""
    uid = os.getuid() if uid is None else uid
    tck = os.sysconf("SC_CLK_TCK")
    boot = 0.0
    try:
        with open(os.path.join(proc_root, "stat")) as fh:
            for line in fh:
                if line.startswith("btime "):
                    boot = float(line.split()[1])
    except (OSError, ValueError):
        return []
    now = time.time() if now is None else now
    out: list[Proc] = []
    for name in os.listdir(proc_root):
        if not name.isdigit():
            continue
        d = os.path.join(proc_root, name)
        try:
            if os.stat(d).st_uid != uid:
                continue
            with open(os.path.join(d, "stat")) as fh:
                rest = fh.read().rsplit(")", 1)[1].split()
            with open(os.path.join(d, "cmdline"), "rb") as fh:
                argv = [a.decode("utf-8", "replace") for a in fh.read().split(b"\0") if a]
            ppid, start = int(rest[1]), int(rest[19])
            if not argv:
                continue  # kernel thread / zombie: nothing to match
        except (OSError, IndexError, ValueError):
            continue
        try:
            cwd = os.readlink(os.path.join(d, "cwd"))
        except OSError:
            cwd = ""
        out.append(Proc(int(name), ppid, start, now - (boot + start / tck), argv, cwd))
    return out


def _head(p: Proc) -> str:
    return " ".join(p.argv)[:LOG_HEAD]


def protected(cfg: Config, procs: list[Proc]) -> set[int]:
    """Pids of live cct sessions (pty registry: holder, engine, face) and their descendants."""
    roots: set[int] = set()
    try:
        names = os.listdir(cfg.pty_dir)
    except OSError:
        names = []
    for n in names:
        if not n.endswith(".json") or n.endswith(".modes.json"):
            continue
        rec = read_json(os.path.join(cfg.pty_dir, n), {})
        if isinstance(rec, dict):
            roots.update(
                v
                for k in ("holder_pid", "engine_pid", "face_pid")
                if isinstance(v := rec.get(k), int)
            )
    kids: dict[int, list[int]] = {}
    for p in procs:
        kids.setdefault(p.ppid, []).append(p.pid)
    out, todo = set(), list(roots)
    while todo:
        pid = todo.pop()
        out.add(pid)  # a process tree has no cycles and `roots` is a set: no pid is queued twice
        todo.extend(kids.get(pid, []))
    return out


def _orphaned(p: Proc, by_pid: dict[int, Proc]) -> bool:
    """Parent gone: ppid 1, a missing parent, or a `systemd --user` manager."""
    if p.ppid == 1:
        return True
    par = by_pid.get(p.ppid)
    if par is None:
        return True
    return os.path.basename(par.argv[0]) == "systemd" and "--user" in par.argv[1:]


def _flag(argv: list[str], name: str) -> str:
    i = argv.index(name) if name in argv else -1
    return argv[i + 1] if 0 <= i < len(argv) - 1 else ""


def _is_dmypy(p: Proc) -> bool:
    # `<venv>/python <venv>/bin/dmypy --status-file F run|daemon ...` (the daemon forks, no exec)
    return len(p.argv) >= 2 and os.path.basename(p.argv[1]) == "dmypy"


def _is_dummy(p: Proc) -> bool:
    # `python3 <checkout>/test/dummy-engine/dummy-engine --session-id|--resume <uuid> ...`
    return (
        len(p.argv) >= 2
        and os.path.basename(p.argv[1]) == "dummy-engine"
        and ("--session-id" in p.argv or "--resume" in p.argv)
    )


def _is_test_holder(p: Proc) -> bool:
    # `python [-S -I] -c <ptyholder boot> <root> --cct-dir <a cctt-sandbox-* dir> ...`
    a = p.argv
    if "-c" not in a:
        return False
    i = a.index("-c")
    return (
        os.path.basename(a[0]).startswith("python")
        and all(x in ("-S", "-I") for x in a[1:i])
        and i + 1 < len(a)
        and a[i + 1].startswith(_BOOT_HEAD)
        and "/cctt-sandbox-" in _flag(a, "--cct-dir")
    )


def _last_touch(cwd: str) -> float:
    """Newest mtime of the status file and mypy cache dir in the checkout (0 if neither)."""
    times = [0.0]
    for n in (".dmypy.json", ".mypy_cache"):
        with contextlib.suppress(OSError):
            times.append(os.stat(os.path.join(cwd, n)).st_mtime)
    return max(times)


def _prod_dir(cwd: str) -> bool:
    """True when `cwd` is (inside) a prod or train checkout, by directory name."""
    return any(_PROTECTED_DIRS.fullmatch(part) for part in cwd.split("/"))


def _classify(p: Proc, by_pid: dict[int, Proc], now: float) -> Row | None:
    """The sweep row for one process, or None. tmux servers are handled by the caller."""
    if _is_dmypy(p):
        touched = _last_touch(p.cwd)
        idle = now - touched if touched else p.age
        due = p.age >= DMYPY_AGE and idle >= DMYPY_AGE and p.cwd and not _prod_dir(p.cwd)
        return (
            Row("dmypy", p.pid, p.age, _head(p), start=p.start)
            if due and _orphaned(p, by_pid)
            else None
        )
    if (_is_dummy(p) or _is_test_holder(p)) and p.age >= ORPHAN_AGE and _orphaned(p, by_pid):
        return Row("orphan", p.pid, p.age, _head(p), start=p.start)
    return None


def _dead_sockets(
    sockdir: str, now: float, live: set[str], alive: Callable[[str], bool]
) -> list[Row]:
    """Old test socket files in `sockdir` that no server process holds and nothing answers on."""
    try:
        names = sorted(os.listdir(sockdir))
    except OSError:
        return []
    rows = []
    for n in names:
        try:
            age = now - os.lstat(os.path.join(sockdir, n)).st_mtime
        except OSError:
            continue
        if _TEST_SOCK.fullmatch(n) and n not in live and age >= TMUX_AGE and not alive(n):
            rows.append(Row("socket", 0, age, n, n))
    return rows


def plan(
    cfg: Config,
    procs: list[Proc],
    now: float,
    *,
    sockdir: str | None = None,
    tmux_alive: Callable[[str], bool] | None = None,
) -> list[Row]:
    """The rows a sweep would act on. Pure over `procs`; touches only mtimes and `sockdir`."""
    by_pid = {p.pid: p for p in procs}
    keep = protected(cfg, procs) | {os.getpid()}
    rows: list[Row] = []
    live_socks: set[str] = set()
    for p in procs:
        if p.pid in keep:
            continue
        if os.path.basename(p.argv[0]) == "tmux" and "-L" in p.argv:
            sock = _flag(p.argv, "-L")
            live_socks.add(sock)
            if _TEST_SOCK.fullmatch(sock) and p.age >= TMUX_AGE:
                rows.append(Row("tmux", p.pid, p.age, _head(p), sock, p.start))
        elif row := _classify(p, by_pid, now):
            rows.append(row)
    if sockdir and tmux_alive:
        rows += _dead_sockets(sockdir, now, live_socks, tmux_alive)
    return rows


def tmux_alive(sock: str) -> bool:
    """True when a tmux server answers on the named test socket."""
    return _tmux_run(["-L", sock, "list-sessions"]) == 0


def _log(cfg: Config, row: Row, what: str, now: float) -> None:
    path = os.path.join(cfg.cct_dir, "reaper.log")
    privdirs.makedirs(cfg.cct_dir)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))
    with open(path, "a") as fh:
        fh.write(
            f"{stamp} | {what} | {row.cls} | pid {row.pid} | age {int(row.age)}s | {row.head}\n"
        )


def _tmux_run(args: list[str]) -> int:
    try:
        return subprocess.run(
            [tmux_bin(), *args], capture_output=True, timeout=10, check=False
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return 1


def _move_socket(cfg: Config, sockdir: str, sock: str, now: float) -> bool:
    src = os.path.join(sockdir, sock)
    dest_dir = os.path.join(
        cfg.cct_dir, "trash", time.strftime("sweep-%Y%m%d", time.localtime(now))
    )
    try:
        privdirs.makedirs(dest_dir)
        shutil.move(src, os.path.join(dest_dir, sock))
    except OSError:
        return False
    return True


def _kill_socketless(r: Row, p: Proc, kill: Callable[[int, int], None]) -> str:
    """SIGTERM a test tmux server `kill-server` cannot reach (socket file deleted, server lingers).

    Re-checks the live process first: tmux argv[0], the same test `-L` value, old enough.
    """
    if (
        os.path.basename(p.argv[0]) != "tmux"
        or _flag(p.argv, "-L") != r.sock
        or not _TEST_SOCK.fullmatch(r.sock)
        or p.age < TMUX_AGE
    ):
        return "skipped"
    try:
        kill(p.pid, signal.SIGTERM)
    except OSError:
        return "failed"
    return "killed (socket gone)"


def apply(
    cfg: Config,
    rows: list[Row],
    now: float,
    *,
    proc_root: str = "/proc",
    sockdir: str | None = None,
    kill: Callable[[int, int], None] = os.kill,
    tmux: Callable[[list[str]], int] = _tmux_run,
    guard: Callable[[int, list[str]], str | None] | None = None,
) -> list[tuple[Row, str]]:
    """Act on `rows`; returns (row, outcome) with outcome killed|moved|gone|failed|skipped.

    A pid is only signalled when /proc still shows the SAME start time (no recycled pids),
    and never when the killguard says it is a process the fleet stands on (pid 1, the
    systemd --user manager, a non-test tmux server, cct-daemon, the dash) — a stale row
    pointing at one is skipped and logged, never signalled.
    """
    if guard is None:

        def _guard(pid: int, argv: list[str]) -> str | None:
            return killguard.guard_reason(
                pid, argv=argv, include_test_tmux=False, proc_root=proc_root
            )

        guard = _guard
    out: list[tuple[Row, str]] = []
    now_procs = {p.pid: p for p in scan(proc_root, now=now)} if any(r.pid for r in rows) else {}
    for r in rows:
        if r.cls == "socket":
            ok = bool(sockdir) and _move_socket(cfg, sockdir or "", r.sock, now)
            res = "moved" if ok else "failed"
        elif r.pid not in now_procs or now_procs[r.pid].start != r.start:
            res = "gone"
        elif reason := guard(r.pid, now_procs[r.pid].argv):
            res = f"skipped (killguard: {reason})"
        elif r.cls == "tmux":
            gone = bool(sockdir) and not os.path.exists(os.path.join(sockdir or "", r.sock))
            if not gone and tmux(["-L", r.sock, "kill-server"]) == 0:
                res = "killed"
                if sockdir:
                    _move_socket(cfg, sockdir, r.sock, now)
            else:
                res = _kill_socketless(r, now_procs[r.pid], kill)
        else:
            try:
                kill(r.pid, signal.SIGTERM)
                res = "killed"
            except OSError:
                res = "failed"
        if res != "gone":
            _log(cfg, r, res, now)
        out.append((r, res))
    return out
