"""Native Ctrl+V image paste into remote panes (#83): a clipboard-tool shim + its source side.

THE MECHANISM, MEASURED rather than assumed (claude 2.1.316/2.1.319, Linux). Ctrl+V runs two
`/bin/sh -c` strings that inherit the session's PATH and never look at DISPLAY first:

  check: xclip -selection clipboard -t TARGETS -o | grep -E "image/(png|...)"
         || wl-paste -l | grep -E "image/(png|...)"
  save:  xclip -selection clipboard -t image/png -o > F || wl-paste --type image/png > F
         || xclip ... -t image/bmp -o > F || wl-paste --type image/bmp > F

So a PATH shim named `xclip` / `wl-paste` drives claude's OWN paste: no keybinding, no custom
command. cct puts `libexec/clipshim` first in PATH for the panes it spawns (lifecycle).

WHO PRESSED Ctrl+V. The shim asks tmux for the most recently active client (a keypress is
client activity), reads that client process's SSH_CONNECTION, and maps the origin IP to a
host in the cct hosts registry (`ssh -G <alias>`). That host is the workstation whose
clipboard the human means; `cct _clip-read` runs THERE over ssh and streams the image back.

PULL, NOT PUSH, so there is no staleness: every paste reads the live clipboard at that moment.
Nothing is cached, nothing is written to disk here, image bytes are never logged.

IMAGES ONLY. Text paste reaches claude as a bracketed paste from the terminal, not through
these tools; a text request on the remote path is REFUSED (exit 1), never served, so clipboard
text cannot leak across hosts through this path. A request the shim does not own (a local
client, a copy, a primary-selection read) is handed to the real tool unchanged, or exits 1
when there is none, which is exactly what claude would have seen without the shim.
"""

from __future__ import annotations

import collections
import contextlib
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import errlog, privdirs
from .jsonio import locked, read_json, write_json_atomic
from .ptyholder import tmux_bin

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, MutableMapping, Sequence
    from typing import BinaryIO

    from .config import Config


def _remote() -> Any:
    """`cct.remote`, imported on first use (it drags netoutbox/outbox in).

    A shim lookup on a plain local command never needs it; import cost is paid by EVERY command.
    """
    from . import remote

    return remote


__all__ = [
    "IMAGE_TYPES",
    "SHIM_TOOLS",
    "Origin",
    "Request",
    "clip_read",
    "clip_shim",
    "find_origin_host",
    "install_user_shims",
    "parse_request",
    "shim_dir",
    "shim_path",
]

SHIM_TOOLS = ("xclip", "wl-paste")
# The only types that cross hosts. claude's own grep accepts exactly these; anything else
# (text above all) is refused on the remote path.
IMAGE_TYPES = frozenset(
    ("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp", "image/bmp")
)
TARGETS = "TARGETS"
# Ctrl+V is interactive: a wedged host must turn into claude's "No image found", fast.
FETCH_TIMEOUT = 10.0
LOCAL_TIMEOUT = 5.0
# Of FETCH_TIMEOUT, the most that tmux + ssh -G + DNS may spend before the fetch starts.
RESOLVE_BUDGET = 3.0
# A paste keystroke is client activity; a client idle longer than this did not press Ctrl+V.
INTENT_WINDOW = 5
_CACHE_MAX = 16

Runner = Callable[..., "subprocess.CompletedProcess[bytes]"]


@dataclass(frozen=True)
class Request:
    """What one shim invocation asks for: `kind` is 'targets', 'image', or 'other'."""

    kind: str
    mime: str = ""


def parse_request(tool: str, args: Sequence[str]) -> Request:
    """Classify an xclip / wl-paste argv. Anything not a clipboard READ is 'other'."""
    if tool == "xclip":
        return _parse_xclip(list(args))
    return _parse_wl_paste(list(args))


def _parse_xclip(args: list[str]) -> Request:
    out = False
    selection = "primary"  # xclip's own default
    target = ""
    i = 0
    while i < len(args):
        a = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if a in ("-o", "-out"):
            out = True
        elif a in ("-selection", "-sel"):
            selection, i = nxt, i + 1
        elif a in ("-t", "-target"):
            target, i = nxt, i + 1
        i += 1
    if not out or not "clipboard".startswith(selection or "-"):
        return Request("other")
    return _classify(target)


def _parse_wl_paste(args: list[str]) -> Request:
    target = ""
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-l", "--list-types"):
            return Request("targets")
        if a in ("-p", "--primary"):
            return Request("other")
        if a in ("-t", "--type"):
            target = args[i + 1] if i + 1 < len(args) else ""
            i += 1
        elif a.startswith("--type="):
            target = a.split("=", 1)[1]
        i += 1
    return _classify(target)


def _classify(target: str) -> Request:
    if target == TARGETS:
        return Request("targets")
    if target in IMAGE_TYPES:
        return Request("image", target)
    return Request("other")


# ── where the shim lives ──────────────────────────────────────────────────────
def shim_dir() -> str:
    """Absolute path of libexec/clipshim in THIS cct tree (next to bin/cct)."""
    pkg = os.path.dirname(os.path.realpath(__file__))
    return os.path.join(os.path.dirname(pkg), "libexec", "clipshim")


def shim_path(path: str) -> str:
    """`path` with the shim dir FIRST and exactly once (a respawn must not stack copies)."""
    d = shim_dir()
    rest = [p for p in path.split(os.pathsep) if p and os.path.realpath(p) != d]
    return os.pathsep.join([d, *rest])


def install_user_shims(cfg: Config) -> list[str]:
    """Link the shim into ~/.local/bin for each tool this host lacks; the names made.

    A pane's PATH is fixed when its process starts, so panes spawned BEFORE the shim existed
    (every long-lived session) never see libexec/clipshim and their Ctrl+V finds no image.
    ~/.local/bin is on the default login PATH of those panes, so a link there reaches them
    without a restart. Only a tool with no real binary on this host is linked: the shim never
    shadows a working xclip / wl-paste (a workstation keeps its own). Idempotent.
    """
    home = cfg.env.get("HOME", "")
    d = shim_dir()
    if not home or not os.path.isdir(d):
        return []
    made = []
    for tool in SHIM_TOOLS:
        link = os.path.join(home, ".local", "bin", tool)
        if _real_tool(tool, cfg.env.get("PATH", os.defpath)) or os.path.lexists(link):
            continue
        privdirs.makedirs(os.path.dirname(link))
        os.symlink(os.path.join(d, tool), link)
        made.append(tool)
    return made


def _real_tool(tool: str, path: str) -> str:
    """The first `tool` on PATH that is not the shim itself; '' if none."""
    d = shim_dir()
    for p in path.split(os.pathsep):
        if not p or os.path.realpath(p) == d:
            continue
        cand = os.path.join(p, tool)
        if os.path.dirname(os.path.realpath(cand)) == d:  # a link to the shim is not the tool
            continue
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


# ── who pressed Ctrl+V ─────────────────────────────────────────────────────────
def _read_environ(pid: int, needle: bytes = b"") -> dict[str, str]:
    """A process's environment from /proc; {} when unreadable (or not Linux).

    `needle` is a cheap pre-filter for a caller that only wants processes carrying one variable:
    when the raw bytes do not contain it the (costly) split-and-decode is skipped and {} comes
    back, which such a caller already treats as "not this process". Default b"" filters nothing.
    """
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            raw = fh.read()
    except OSError:
        return {}
    if needle not in raw:
        return {}
    out = {}
    for item in raw.split(b"\0"):
        k, sep, v = item.partition(b"=")
        if sep:
            out[k.decode(errors="replace")] = v.decode(errors="replace")
    return out


def _ancestor_pids(pid: int | None = None) -> list[int]:
    """This process and its ancestors (nearest first) from /proc; stops at 1 or when unreadable."""
    out: list[int] = []
    cur = os.getpid() if pid is None else pid
    while cur > 1 and cur not in out:
        out.append(cur)
        try:
            with open(f"/proc/{cur}/stat", "rb") as fh:
                # `pid (comm) state ppid ...`: comm may hold spaces/parens: split after the LAST ")"
                cur = int(fh.read().rsplit(b")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return out


def _pane_of_ancestry(
    run: Runner, ancestors: Sequence[int], timeout: float, cfg: Config | None = None
) -> str:
    """The tmux pane id whose root process is one of `ancestors`; '' when none is.

    A pty-mode engine is NOT below its pane's root: its holder is setsid'd and reparented to 1,
    the pane root being the pty-host face. So an ancestor that is a live pty HOLDER (its record
    in <pty_dir>, same /proc start ticks) names the pane it serves -- accepted only when tmux
    still lists that pane, and the caller still requires it to equal TMUX_PANE (#88 / #85).
    """
    mine = set(ancestors)
    panes = {}
    for line in _tmux(
        run, ["list-panes", "-a", "-F", "#{pane_id} #{pane_pid}"], timeout
    ).splitlines():
        pane, _, pid = line.partition(" ")
        if pane and pid.isdigit():
            if int(pid) in mine:
                return pane
            panes[pane] = int(pid)
    return _pane_of_holder(cfg, mine, panes) if cfg is not None else ""


def _pane_of_holder(cfg: Config, mine: set[int], panes: dict[str, int]) -> str:
    """The pane of a pty holder among `mine`, if tmux still lists it; '' otherwise."""
    from . import ptyhost

    try:
        names = sorted(os.listdir(cfg.pty_dir))
    except OSError:
        return ""
    for name in names:
        rec = read_json(os.path.join(cfg.pty_dir, name), None) if name.endswith(".json") else None
        if not isinstance(rec, dict) or rec.get("holder_pid") not in mine:
            continue
        pid = rec["holder_pid"]
        start = ptyhost._proc_start(pid)  # noqa: SLF001
        if start and rec.get("holder_start") == start and rec.get("pane_id") in panes:
            return str(rec["pane_id"])
    return ""


def _tmux(run: Runner, args: list[str], timeout: float) -> str:
    """One bounded tmux query on this pane's server; '' on any failure."""
    try:
        r = run([tmux_bin(), *args], capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return ""
    return r.stdout.decode(errors="replace") if r.returncode == 0 else ""


def _attached_client(run: Runner, session: str, timeout: float) -> tuple[int, int]:
    """(activity, pid) of the most recently active client viewing `session`; (0, 0) if none."""
    fmt = "#{client_activity} #{client_pid} #{client_session}"
    best = (0, 0)
    for line in _tmux(run, ["list-clients", "-F", fmt], timeout).splitlines():
        parts = line.split(" ", 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit() and parts[2] == session:
            best = max(best, (int(parts[0]), int(parts[1])))
    return best


def _ssh_hostname(cfg: Config, alias: str, run: Runner, timeout: float) -> str:
    """The literal `hostname` ssh would connect to for `alias` (`ssh -G`); '' if unknown."""
    # ssh_argv ends `<alias> 'cct '`; drop those two to keep the configured base (CCT_SSH).
    ssh = _remote().ssh_argv(cfg, alias, [])[:-2]
    try:
        r = run([*ssh, "-G", alias], capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return ""
    m = re.search(rb"^hostname (\S+)$", r.stdout, re.MULTILINE) if r.returncode == 0 else None
    return m.group(1).decode() if m else ""


def _resolve(hostname: str, timeout: float, getaddrinfo: Callable[..., Any]) -> set[str]:
    """Resolve under a HARD deadline: a stuck resolver costs `timeout`, never more.

    The C call cannot be interrupted, so it runs in a daemon thread that is simply abandoned
    on expiry (the shim process exits right after, taking it along).
    """
    got: dict[str, set[str]] = {}

    def work() -> None:
        try:
            got["ips"] = {str(info[4][0]) for info in getaddrinfo(hostname, None)}
        except OSError:
            got["ips"] = set()

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(max(timeout, 0.0))
    return got.get("ips", set())


def _match_alias(
    cfg: Config,
    ip: str,
    run: Runner,
    deadline: float,
    clock: Callable[[], float],
    getaddrinfo: Callable[..., Any],
) -> str:
    """The registered alias whose host is `ip`, within `deadline`; '' if none in time.

    LITERAL FIRST: every alias's `ssh -G` hostname is compared as written before any DNS, so
    the common case (hosts file names IPs, as the fleet's do) never touches a resolver.
    """
    named = []
    hosts: list[str] = _remote().list_hosts(cfg)
    for alias in hosts:
        left = deadline - clock()
        if left <= 0:
            return ""
        host = _ssh_hostname(cfg, alias, run, left)
        if host == ip:
            return alias
        if host:
            named.append((alias, host))
    for alias, host in named:
        left = deadline - clock()
        if left <= 0:
            return ""
        if ip in _resolve(host, left, getaddrinfo):
            return alias
    return ""


def _cache_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "clip-origin.json")


def _cached_alias(cfg: Config, pid: int, ip: str) -> str:
    """The alias resolved earlier for THIS client pid from THIS ip (pid reuse = a miss)."""
    hit = (read_json(_cache_path(cfg)) or {}).get(str(pid)) or {}
    alias = hit.get("alias", "") if hit.get("ip") == ip else ""
    hosts: list[str] = _remote().list_hosts(cfg)
    return alias if alias in hosts else ""


def _cache_alias(cfg: Config, pid: int, ip: str, alias: str) -> None:
    """Remember pid -> (ip, alias): Ctrl+V's check and save are two shim runs, resolve once.

    Holds no clipboard data. Bounded to the newest entries; a write that fails is a miss next
    time, never an error. Never creates CCT_DIR (that is ensure_dirs' job alone, X-07).
    """
    if not os.path.isdir(cfg.cct_dir):
        return
    path = _cache_path(cfg)
    try:
        with locked(path):
            data = read_json(path) or {}
            data.pop(str(pid), None)
            data[str(pid)] = {"ip": ip, "alias": alias}
            write_json_atomic(path, dict(list(data.items())[-_CACHE_MAX:]))
    except OSError:
        pass


@dataclass(frozen=True)
class Origin:
    """Who pressed Ctrl+V. `alias` set = pull from there; `remote` without alias = REFUSE."""

    alias: str
    why: str
    remote: bool = False
    client_pid: int = 0  # the local viewing client: its desktop session feeds the real tool


def find_origin_host(  # noqa: PLR0911 -- one return per refusal reason
    cfg: Config,
    run: Runner = subprocess.run,
    environ_of: Callable[[int], Mapping[str, str]] = _read_environ,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], float] = time.time,
    getaddrinfo: Callable[..., Any] = socket.getaddrinfo,
    ancestors: Callable[[], Sequence[int]] | None = None,
) -> Origin:
    """Bind the pull to LIVE HUMAN INTENT (architect ruling on #85).

    A pull is served only for a client that is viewing THIS pane's session AND was active
    within INTENT_WINDOW seconds: the Ctrl+V keystroke itself always satisfies both, while an
    idle human, or a human attached to some other session on the same server, never does.
    """
    if deadline is None:
        deadline = clock() + RESOLVE_BUDGET
    pane = cfg.env.get("TMUX_PANE", "")
    if not pane:
        return Origin("", "not inside a tmux pane")
    # TMUX_PANE is the CALLER's env: a process in session B exporting session A's pane id would
    # pass this gate while A's human is active (#88 / #85). The pane is DERIVED from process
    # ancestry (whose tmux pane root is one of my ancestors); the env var must agree with it.
    real = _pane_of_ancestry(
        run, (ancestors or _ancestor_pids)(), max(deadline - clock(), 0.0), cfg
    )
    if real != pane:
        return Origin(
            "",
            f"TMUX_PANE {pane} does not match this process's tmux pane ({real or 'none'})",
            remote=True,
        )
    left = max(deadline - clock(), 0.0)
    session = _tmux(run, ["display-message", "-p", "-t", pane, "#{session_name}"], left).strip()
    if not session:
        return Origin("", "cannot name this pane's session")
    activity, pid = _attached_client(run, session, max(deadline - clock(), 0.0))
    if not pid:
        return Origin("", f"no client viewing session {session}")
    conn = environ_of(pid).get("SSH_CONNECTION", "")
    if not conn:
        return Origin("", "the viewing client is local (no SSH_CONNECTION)", client_pid=pid)
    ip = conn.split()[0]
    idle = now() - activity
    if idle > INTENT_WINDOW:
        return Origin("", f"client from {ip} idle {idle:.0f}s (> {INTENT_WINDOW}s)", remote=True)
    alias = _cached_alias(cfg, pid, ip) or _match_alias(cfg, ip, run, deadline, clock, getaddrinfo)
    if not alias:
        return Origin("", f"client from {ip} matches no host in {_remote().hosts_file(cfg)}", True)
    _cache_alias(cfg, pid, ip, alias)
    return Origin(alias, f"client from {ip} = {alias}", remote=True)


# ── the shim (runs where claude runs) ───────────────────────────────────────────
def clip_shim(  # noqa: PLR0911 -- one return per outcome
    cfg: Config,
    tool: str,
    args: Sequence[str],
    *,
    run: Runner = subprocess.run,
    environ_of: Callable[[int], Mapping[str, str]] = _read_environ,
    execv: Callable[[str, list[str]], object] = os.execv,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], float] = time.time,
    getaddrinfo: Callable[..., Any] = socket.getaddrinfo,
    out: BinaryIO | None = None,
    err: BinaryIO | None = None,
    exec_env: MutableMapping[str, str] | None = None,
) -> int:
    """Serve one xclip / wl-paste call: remote image read, refusal, or the real tool.

    The WHOLE call is bounded by FETCH_TIMEOUT (resolution included): Ctrl+V is interactive.
    """
    out = out or sys.stdout.buffer
    err = err or sys.stderr.buffer
    start = clock()
    req = parse_request(tool, args)
    if req.kind == "other":
        origin = Origin("", "not an image read")
    else:
        origin = find_origin_host(
            cfg,
            run,
            environ_of,
            deadline=start + RESOLVE_BUDGET,
            clock=clock,
            now=now,
            getaddrinfo=getaddrinfo,
        )
    if origin.remote and not origin.alias:
        err.write(f"cct clip: refused ({origin.why})\n".encode())
        return 1
    if not origin.alias:
        real = _real_tool(tool, cfg.env.get("PATH", os.defpath))
        if not real:
            err.write(f"cct clip: no {tool} here and no remote clipboard ({origin.why})\n".encode())
            return 1
        # a pane spawned outside the desktop has no DISPLAY: borrow the viewing client's session
        (os.environ if exec_env is None else exec_env).update(
            _local_gui_env(cfg.env, origin.client_pid, environ_of)
        )
        execv(real, [tool, *args])
        return 1  # execv only returns under test
    alias = origin.alias
    want = ["--targets"] if req.kind == "targets" else ["--type", req.mime]
    left = FETCH_TIMEOUT - (clock() - start)
    try:
        r = run(
            _remote().ssh_argv(cfg, alias, ["_clip-read", *want]),
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=max(left, 0.1),
            check=False,
            env=cfg.child_env(),
        )
    except subprocess.TimeoutExpired:
        err.write(f"cct clip: {alias} gave no clipboard within {FETCH_TIMEOUT:g}s\n".encode())
        return 1
    if r.returncode != 0 or not r.stdout:
        err.write(f"cct clip: no image on {alias}'s clipboard (rc {r.returncode})\n".encode())
        return 1
    data = r.stdout
    if req.kind == "targets":  # defence in depth: never pass a non-image type through
        data = _image_lines(data)
        if not data:
            return 1
    out.write(data)
    out.flush()
    return 0


def _local_gui_env(
    env: Mapping[str, str], client_pid: int, environ_of: Callable[[int], Mapping[str, str]]
) -> dict[str, str]:
    """GUI vars for the real tool: the pane's own, else the client's, else the desktop's."""
    if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        # the pane carries only DISPLAY (pane_display): the shim adds the auth itself, from the
        # desktop's own env, and only when it is the SAME display the pane points at
        gui = desktop_display_env(environ_of=environ_of, keep=_GUI_VARS)
        same = all(gui.get(k) == env.get(k) for k in ("DISPLAY", "WAYLAND_DISPLAY") if env.get(k))
        return {k: gui[k] for k in _AUTH_VARS if gui.get(k) and not env.get(k)} if same else {}
    if client_pid:
        gui = gui_env({}, pids=[client_pid], environ_of=environ_of)
        if gui:
            return gui
    return gui_env({}, environ_of=environ_of)


def _image_lines(data: bytes) -> bytes:
    lines = [ln for ln in data.decode(errors="replace").splitlines() if ln in IMAGE_TYPES]
    return "".join(ln + "\n" for ln in lines).encode()


# ── the source side (runs on the workstation, over ssh) ───────────────────────────
_GUI_VARS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR")
_AUTH_VARS = ("XAUTHORITY", "XDG_RUNTIME_DIR")  # what the shim adds; NEVER put in a pane
_DESKTOP_TYPES = ("x11", "wayland", "mir")


def _own_pids() -> Iterable[int]:
    uid = os.getuid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    out = []
    for e in entries:
        if e.isdigit():
            try:
                if os.stat(f"/proc/{e}").st_uid == uid:
                    out.append(int(e))
            except OSError:
                continue
    return out


def gui_env(
    env: Mapping[str, str],
    pids: Iterable[int] | None = None,
    environ_of: Callable[[int], Mapping[str, str]] = _read_environ,
) -> dict[str, str]:
    """The graphical session's DISPLAY/WAYLAND vars, from wherever they can be found.

    Our own when set, else the MOST COMMON set among this user's processes: an ssh shell has
    none, the desktop session's processes do.
    """
    if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        return {k: env[k] for k in _GUI_VARS if env.get(k)}
    seen: collections.Counter[tuple[tuple[str, str], ...]] = collections.Counter()
    for pid in _own_pids() if pids is None else pids:
        e = environ_of(pid)
        if e.get("DISPLAY") or e.get("WAYLAND_DISPLAY"):
            seen[tuple((k, e[k]) for k in _GUI_VARS if e.get(k))] += 1
    if not seen:
        return {}
    return dict(seen.most_common(1)[0][0])


_DESKTOP_KEYS = tuple(k.encode() for k in ("XDG_SESSION_TYPE", *_GUI_VARS))  # all the scan asks for


def _environ_bytes(pid: int) -> bytes:
    """`/proc/<pid>/environ` as raw bytes with three syscalls; b"" when unreadable."""
    try:
        fd = os.open(f"/proc/{pid}/environ", os.O_RDONLY)
    except OSError:
        return b""
    try:
        chunks = []
        while chunk := os.read(fd, 1 << 20):
            chunks.append(chunk)
    except OSError:
        return b""
    finally:
        os.close(fd)
    return b"".join(chunks)


def _read_desktop_environ(pid: int) -> dict[str, str]:
    """`_read_environ` for the desktop scan: the session type and the GUI vars, nothing else.

    SPAWN SPEED: a spawn scans every own process (hundreds to ~2000 on a busy box). Only a process
    that names a session type is looked at, and of its environment only the five variables the
    scan asks for are cut out of the raw bytes (the LAST occurrence, as a dict would keep): the
    split-and-decode of every whole environment was half of the scan, the buffered `open` another
    quarter.
    """
    raw = _environ_bytes(pid)
    if b"XDG_SESSION_TYPE=" not in raw:
        return {}
    out = {}
    for key in _DESKTOP_KEYS:
        at = raw.rfind(b"\0" + key + b"=")
        if at < 0 and not raw.startswith(key + b"="):
            continue
        value = raw[at + len(key) + 2 :].partition(b"\0")[0]
        out[key.decode()] = value.decode(errors="replace")
    return out


def desktop_display_env(
    pids: Iterable[int] | None = None,
    environ_of: Callable[[int], Mapping[str, str]] = _read_environ,
    keep: Sequence[str] = ("DISPLAY", "WAYLAND_DISPLAY"),
) -> dict[str, str]:
    """The DESKTOP session's display vars: from its own processes, never an ssh-forwarded one.

    Only processes that say they belong to a graphical login (`XDG_SESSION_TYPE` x11/wayland/mir)
    count, so an ssh session's `DISPLAY=localhost:10.0` (X forwarding) or a pane's own value is
    never taken for the desktop. The most common set wins. {} on a host with no desktop session.
    """
    if environ_of is _read_environ:
        environ_of = _read_desktop_environ  # same answer: it asks for these variables only
    seen: collections.Counter[tuple[tuple[str, str], ...]] = collections.Counter()
    for pid in _own_pids() if pids is None else pids:
        e = environ_of(pid)
        if e.get("XDG_SESSION_TYPE") in _DESKTOP_TYPES and (
            e.get("DISPLAY") or e.get("WAYLAND_DISPLAY")
        ):
            seen[tuple((k, e[k]) for k in _GUI_VARS if e.get(k))] += 1
    if not seen:
        return {}
    return {k: v for k, v in seen.most_common(1)[0][0] if k in keep}


def pane_display(
    env: Mapping[str, str],
    pids: Iterable[int] | None = None,
    environ_of: Callable[[int], Mapping[str, str]] = _read_environ,
) -> dict[str, str]:
    """DISPLAY (+ WAYLAND_DISPLAY) for a new pane, so claude's own screenshot paste calls the shim.

    claude only looks at the clipboard when it has a display in its environment. Taken from the
    desktop session at spawn/resume, never a constant; {} on a headless host or when
    `CCT_PANE_DISPLAY=0`; `CCT_PANE_DISPLAY=:N` names the display itself. Never XAUTHORITY or a
    cookie: the shim adds the auth when it runs the real tool for a permitted viewing client.
    """
    want = env.get("CCT_PANE_DISPLAY", "1").strip()
    if want == "0":
        return {}
    if re.fullmatch(r":\d+(\.\d+)?", want):  # an explicit display (a VNC/Xvfb desktop, a test)
        return {"DISPLAY": want}
    return desktop_display_env(pids, environ_of)


def _reader_argv(
    gui: Mapping[str, str], want: Request, which: Callable[[str], str | None]
) -> list[str] | None:
    """The local clipboard command for `want`, Wayland first when both exist; None if none."""
    if gui.get("WAYLAND_DISPLAY") and which("wl-paste"):
        return ["wl-paste", "-l"] if want.kind == "targets" else ["wl-paste", "-t", want.mime]
    if gui.get("DISPLAY") and which("xclip"):
        t = TARGETS if want.kind == "targets" else want.mime
        return ["xclip", "-selection", "clipboard", "-t", t, "-o"]
    return None


AUDIT_NAME = "clip-audit.log"
AUDIT_MAX_BYTES = 1 << 20  # rotate past this (#88), keeping every generation (errlog.rotate)
_GRAPHICAL = ("x11", "wayland", "mir")


def _audit(cfg: Config, args: Sequence[str], outcome: str, reason: str) -> bool:
    """Append ONE line for this read attempt to CCT_DIR/clip-audit.log (0600); False if not.

    Records who asked (the SSH_CONNECTION peer), what was asked for, and the outcome — never a
    byte of clipboard content. The workstation owns its clipboard, so it keeps its own record
    instead of trusting the remote shim to have behaved.
    """
    peer = (cfg.env.get("SSH_CONNECTION", "").split() or ["local"])[0]
    line = json.dumps(
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "peer": peer,
            "requested": " ".join(args)[:80],
            "outcome": outcome,
            "reason": reason,
        },
        sort_keys=True,
    )
    path = os.path.join(cfg.cct_dir, AUDIT_NAME)
    try:
        privdirs.makedirs(cfg.cct_dir, 0o700)
        with contextlib.suppress(OSError):  # no file yet
            if os.path.getsize(path) > AUDIT_MAX_BYTES:
                errlog.rotate(path)  # the new file is created 0600
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.fchmod(fd, 0o600)  # an older, looser file is tightened, not trusted
            os.write(fd, (line + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


def _session_lock(run: Runner, which: Callable[[str], str | None]) -> str:
    """'locked' | 'unlocked' | 'unknown' for this user's graphical login session(s).

    Best effort by ruling: no loginctl, or no answer from it, is 'unknown' and the read
    proceeds (audited as such). ANY locked graphical session of ours is 'locked'.
    """
    if not which("loginctl"):
        return "unknown"
    user = pwd.getpwuid(os.getuid()).pw_name
    try:
        r = run(["loginctl", "list-sessions", "--no-legend"], **_QUICK)
        sids = [
            ln.split()[0]
            for ln in r.stdout.decode(errors="replace").splitlines()
            if len(ln.split()) > 2 and ln.split()[2] == user
        ]
        graphical = False
        for sid in sids:
            q = run(["loginctl", "show-session", sid, "-p", "Type", "-p", "LockedHint"], **_QUICK)
            props = dict(
                ln.split("=", 1)
                for ln in q.stdout.decode(errors="replace").splitlines()
                if "=" in ln
            )
            if props.get("Type") in _GRAPHICAL:
                graphical = True
                if props.get("LockedHint") == "yes":
                    return "locked"
    except subprocess.TimeoutExpired:
        return "unknown"
    return "unlocked" if graphical else "unknown"


_QUICK: dict[str, Any] = {"capture_output": True, "timeout": 2.0, "check": False}


def clip_read(  # noqa: PLR0911 -- one return per audited outcome
    cfg: Config,
    args: Sequence[str],
    *,
    run: Runner = subprocess.run,
    which: Callable[[str], str | None] | None = None,
    pids: Iterable[int] | None = None,
    environ_of: Callable[[int], Mapping[str, str]] = _read_environ,
    out: BinaryIO | None = None,
    err: BinaryIO | None = None,
) -> int:
    """`cct _clip-read --targets | --type <image/...>`: this host's clipboard, IMAGES ONLY.

    Every attempt is audited, refusals included, and nothing is served unless its audit line
    was written. A locked desktop session is refused.
    """
    out = out or sys.stdout.buffer
    err = err or sys.stderr.buffer
    which = which or shutil.which
    if list(args) == ["--targets"]:
        want = Request("targets")
    elif len(args) == 2 and args[0] == "--type" and args[1] in IMAGE_TYPES:
        want = Request("image", args[1])
    else:
        _audit(cfg, args, "refused", "not an image request")
        err.write(b"cct _clip-read: --targets | --type <image/png|jpeg|gif|webp|bmp>\n")
        return 2
    lock = _session_lock(run, which)
    if lock == "locked":
        _audit(cfg, args, "refused", "session locked")
        err.write(b"cct _clip-read: the desktop session is locked\n")
        return 1
    gui = gui_env(cfg.env, pids, environ_of)
    argv = _reader_argv(gui, want, which)
    if argv is None:
        _audit(cfg, args, "refused", "no graphical session")
        err.write(b"cct _clip-read: no graphical session with xclip/wl-paste on this host\n")
        return 1
    try:
        r = run(
            argv,
            capture_output=True,
            timeout=LOCAL_TIMEOUT,
            check=False,
            env={**cfg.child_env(), **gui},
        )
    except subprocess.TimeoutExpired:
        _audit(cfg, args, "refused", "clipboard tool timed out")
        return 1
    data = b""
    if r.returncode == 0:
        data = _image_lines(r.stdout) if want.kind == "targets" else r.stdout
    if not data:
        _audit(cfg, args, "refused", f"no image (rc {r.returncode}, lock {lock})")
        return 1
    if not _audit(cfg, args, "served", f"{len(data)} bytes, lock {lock}"):
        err.write(b"cct _clip-read: cannot write the audit log; refusing\n")
        return 1
    out.write(data)
    out.flush()
    return 0
