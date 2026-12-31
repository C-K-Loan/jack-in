"""The pty HOLDER: the dumb half of a pen, importable WITHOUT the rest of cct (#112).

Every agent in `--pty` mode costs two long-lived python processes: the FACE (the pane's
process, `cct/ptyhost.py`) and this HOLDER (the engine's parent). The holder used to be started
as `cct _pty-holder`, so it loaded all of cct.ptyhost (transcripts, engines, bus, outbox, ...:
143 modules, ~9.4 MB anonymous) to do four things: keep the inner pty master open, fork the
engine, hand a dup of the master to ONE attached face, and respawn a dead face through tmux.
Measured on the bench (M27) that pair was ~41 MB RSS per agent.

So this module imports only the stdlib plus `cct.errors` and `cct.jsonio` (both stdlib-only),
and is started as `python3 -S -I -c <boot> <root> ...` (see `boot_argv`): no site import, no
editable-finder .pth, nothing of cct but this file. The one rare path that needs the bus (a LOUD
shutdown record) imports it THEN, at the end of the holder's life. A test pins that nothing
else here may import a heavy cct module (AST), and that a standalone start loads none.

Protocol, records, tokens, respawn and drain are the code that was in ptyhost.py, moved
verbatim: crash recovery and the injection guarantees are unchanged by construction.
`cct _pty-holder` stays as an entry (an older face, or a test, may still start it).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import time
from collections import deque

from . import privdirs
from .errors import EXIT_FAILED, CctError, failed, usage
from .jsonio import write_json_atomic

# our own constant, not `typing.TYPE_CHECKING`: importing typing costs ~0.5 MB private memory in
# every holder, for names only annotations use (type checkers honour a local TYPE_CHECKING)
TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

__all__ = [
    "DRAIN_KEEP",
    "FACE_REAP_GRACE",
    "HANDOFF_WAIT",
    "ORPHAN_TTL_DEFAULT",
    "REQ_MAX",
    "RESPAWN_MAX",
    "RESPAWN_WINDOW",
    "Holder",
    "HolderFacts",
    "boot_argv",
    "default_pty_dir",
    "exited_path",
    "holder_path",
    "main",
    "modes_path",
    "orphan_record",
    "orphan_ttl",
    "record_path",
    "tmux_bin",
]

DRAIN_KEEP = 64 * 1024  # the holder keeps this much engine output while no face is attached
REQ_MAX = 1 << 20  # one control request (a brief can be big)
RESPAWN_MAX, RESPAWN_WINDOW = 5, 60.0  # a face dying more often than this is a storm
HANDOFF_WAIT = 5.0  # cct-37: how long a holder waits for a face that announced an in-place exec
FACE_REAP_GRACE = 3.0  # how long tmux may take to notice a dead face we already saw die
TTL_REREAD = 5.0  # seconds between looks at the live config for the orphan TTL
LOOK_EVERY = 1.0  # seconds between the holder's looks at what it cannot be told (see `_watch`)
FACE_WAIT = 60.0  # how long a respawned face may take to attach before the holder acts
ENGINE_WAIT = 60.0  # a holder nobody gave an engine to in this long has nothing to hold
CALLER_WAIT = 5.0  # how long a caller that connected may stay silent
ORPHAN_TTL_DEFAULT = 3600.0  # CCT_PTY_ORPHAN_TTL: how long an engine outlives a lost tmux server
_READ = 65536
_SOCK_PATH_MAX = 100  # sun_path is 108 on Linux and 104 on macOS; refuse before bind fails
_IDENT = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
# holder shutdowns that are NOT incidents (an in-place relaunch, the pane going away) or were
# already recorded in detail at the decision point (the respawn storm): no second bus row
_QUIET_SHUTDOWNS = frozenset({"superseded", "superseded-pane-alive", "pane-gone", "respawn-storm"})


# what acts on a pane or takes its text: never sent to a server that is not the one we attached to
_TOUCHES = frozenset({"respawn-pane", "kill-pane", "capture-pane"})


def tmux_bin(env: Mapping[str, str] | None = None) -> str:
    """The tmux binary to run: `CCT_TMUX_BIN` from env (default the process env), else 'tmux'."""
    return (os.environ if env is None else env).get("CCT_TMUX_BIN") or "tmux"


class HolderFacts:
    """What a standalone holder needs of a Config: where its files live and the engine's env.

    A plain class, not a dataclass: importing dataclasses costs ~1 MB (it pulls in inspect).
    """

    def __init__(self, pty_dir: str, cct_dir: str, env: dict[str, str]) -> None:
        """Hold the three facts."""
        self.pty_dir, self.cct_dir, self.env = pty_dir, cct_dir, env

    def child_env(self) -> dict[str, str]:
        """A fresh child environment (the engine's), as Config.child_env gives it."""
        return dict(self.env)


def _proc_start(pid: int) -> str:
    """Start ticks of `pid` from /proc (field 22), '' where /proc is absent or the pid is gone.

    The same reader as `outbox._proc_start`, kept here so the holder does not import outbox (and
    with it engines/transcripts/bus); a test pins that the two agree.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:  # the comm is raw bytes
            data = fh.read().decode("utf-8", "surrogateescape")
        return data.rpartition(")")[2].split()[19]
    except (OSError, IndexError):
        return ""


def writer_alive(pid: object, start: object = "") -> bool:
    """`outbox.writer_alive`, copied so the pane's face does not import outbox (~1.4 MB Pss each).

    Pid AND start ticks: a recycled pid is not the process. A test pins that the two agree.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass  # EPERM: exists, not ours to signal -- identity decides below where it can
    now = _proc_start(pid)
    if start and now:
        return now == str(start)
    return True


def orphan_ttl(value: object) -> float:
    """`CCT_PTY_ORPHAN_TTL` seconds: unset or junk = the default, 0 (or less) = never orphan."""
    if value is None or value == "":
        return ORPHAN_TTL_DEFAULT
    try:
        return max(0.0, float(str(value)))
    except ValueError:
        return ORPHAN_TTL_DEFAULT


def _check_ident(ident: str) -> str:
    if not _IDENT.fullmatch(ident):
        raise usage(
            f"cct pty-host: ident {ident!r} must be 1-128 chars of [A-Za-z0-9._-] (it names "
            f"files under {'CCT_PTY_DIR'})"
        )
    return ident


def ensure_dir(cfg: Any) -> str:
    """Create `<pty_dir>` 0700 (lazily — CFG-04b: nothing exists until a pty session does)."""
    d: str = cfg.pty_dir
    privdirs.makedirs(d, 0o700)
    os.chmod(d, 0o700)  # makedirs honours the umask; the mode must be exact
    return d


def holder_path(cfg: Any, ident: str) -> str:
    """The holder's attach socket for `ident`."""
    return os.path.join(cfg.pty_dir, _check_ident(ident) + ".holder")


def check_socket_room(cfg: Any, ident: str) -> None:
    """Refuse a pty dir too deep for this ident's sockets (`.holder` is the longest name)."""
    _check_path_len(holder_path(cfg, ident))


def exited_path(cfg: Any, ident: str) -> str:
    """The marker a holder leaves when its engine ended ON ITS OWN with a clean status (/exit)."""
    return os.path.join(cfg.pty_dir, _check_ident(ident) + ".exited")


def modes_path(cfg: Any, ident: str) -> str:
    """Where a face keeps the terminal modes its engine has switched on (for its successor)."""
    return os.path.join(cfg.pty_dir, _check_ident(ident) + ".modes.json")


def record_path(cfg: Any, ident: str) -> str:
    """The holder's process record for `ident` (process identity only, never status)."""
    return os.path.join(cfg.pty_dir, _check_ident(ident) + ".json")


def orphan_record(cfg: Any, ident: str) -> dict[str, Any] | None:
    """The record of a LIVE orphaned holder whose engine is alive too, else None.

    THE one check every revive path asks (`cct recover`, autorevive, `cct <name>`,
    `cct restart`, a send's wake): a hit means "reattach a pane, never resume" -- a resume would
    start a second writer on the conversation the kept engine still has open. Stdlib only, so
    `cct ls` can ask it for every dormant pty row.
    """
    try:
        with open(record_path(cfg, ident), encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict) or rec.get("state") != "orphaned" or not rec.get("launch"):
        return None
    if not (
        writer_alive(rec.get("holder_pid"), rec.get("holder_start") or "")
        and writer_alive(rec.get("engine_pid"), rec.get("engine_start") or "")
    ):
        return None
    return rec if os.path.exists(holder_path(cfg, ident)) else None


def _file_id(path: str) -> tuple[int, int] | None:
    """(device, inode) of `path`, or None: the identity of a socket FILE, which a name is not."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _check_path_len(path: str) -> str:
    if len(path.encode("utf-8")) > _SOCK_PATH_MAX:
        raise failed(
            f"cct pty-host: socket path too long for AF_UNIX ({len(path)} > {_SOCK_PATH_MAX}): "
            f"{path} — set CCT_PTY_DIR to a shorter directory"
        )
    return path


def _peer_ok(conn: socket.socket) -> bool:
    """Linux: SO_PEERCRED uid must be ours. Elsewhere the 0700 dir + 0600 socket is the floor."""
    if not hasattr(socket, "SO_PEERCRED"):  # pragma: no cover  # platform-exclusive
        return True
    try:
        creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except OSError:
        return False
    _pid, uid, _gid = struct.unpack("3i", creds)
    return int(uid) == os.getuid()


def _bind(path: str) -> socket.socket:
    """Bind a 0600 listening socket at `path`, replacing a stale file."""
    _check_path_len(path)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o077)
    try:
        srv.bind(path)
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    srv.listen(8)
    return srv


def _read_line(conn: socket.socket, limit: int = REQ_MAX) -> bytes:
    """Read one newline-terminated line (≤ limit); b"" on EOF before any byte."""
    buf = bytearray()
    while not buf.endswith(b"\n"):
        chunk = conn.recv(_READ)
        if not chunk:
            break
        buf += chunk
        if len(buf) > limit:
            raise failed(f"cct pty-host: request exceeds {limit} bytes")
    return bytes(buf)


def _recv_request(conn: socket.socket, limit: int = REQ_MAX) -> tuple[bytes, list[int]]:
    """One request line plus any fds that rode with it (the re-adoption master)."""
    chunk, fds, _flags, _addr = socket.recv_fds(conn, _READ, 1)
    buf = bytearray(chunk)
    try:
        while chunk and not buf.endswith(b"\n"):
            if len(buf) > limit:
                raise failed(f"cct pty-host: request exceeds {limit} bytes")
            chunk = conn.recv(_READ)
            buf += chunk
    except (OSError, CctError):
        _close_fds(fds)
        raise
    return bytes(buf), list(fds)


def _close_fds(fds: Any) -> None:
    for fd in fds:
        os.close(fd)


def _send_json(conn: socket.socket, obj: dict[str, Any]) -> None:
    with contextlib.suppress(OSError):
        conn.sendall(json.dumps(obj).encode("utf-8") + b"\n")


def _termios_from_json(obj: list[Any]) -> list[Any]:
    cc = [v if i in (termios.VMIN, termios.VTIME) else bytes([v]) for i, v in enumerate(obj[6])]
    return [*obj[:6], cc]


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


# ── the holder ──────────────────────────────────────────────────────────────
class Holder:
    """The dumb half: own the inner pty master, parent the engine, hand dups to one face."""

    orphaned_at = (
        0.0  # class default: a Holder built without __init__ (a test fake) is not orphaned
    )
    orphaned_mono = 0.0
    _ttl_read = 0.0

    def __init__(self, cfg: Any, ident: str) -> None:
        """Bind to `ident`; nothing is created until `run`."""
        self.cfg, self.ident = cfg, _check_ident(ident)
        self.launch = ""
        self.argv: list[str] = []
        self.cwd = ""
        self.pane_id = ""
        self.tmux_sock = ""
        self.session = ""
        self.respawn_cmd = ""
        self.server_id = ""  # "<tmux pid>:<start time>" of the server the face attached under
        self.ttl = orphan_ttl(cfg.env.get("CCT_PTY_ORPHAN_TTL"))  # a face's request refreshes it
        self.orphaned_at = 0.0  # >0: the tmux server is gone, the engine is kept for a new pane
        self.orphaned_mono = 0.0  # the same moment on the monotonic clock: the TTL runs on THIS
        self._ttl_read = 0.0  # monotonic time of the last live-config look at the TTL
        self.master = -1
        self.engine_pid = 0
        self.engine_start = ""
        self.face: socket.socket | None = None
        self.face_pid = 0
        self.pane_pid = ""  # tmux's pid for the pane the face attached under
        self.buffer = bytearray()
        self.adopted = (
            False  # M23 D13b: the engine is not our child (a predecessor's), watched by pid
        )
        self.respawns: deque[float] = deque()
        self.respawn_total = 0
        self.handoff_until = 0.0  # cct-37: a face said it is exec-ing itself; do not respawn yet
        self.started_at = 0.0
        self.srv: socket.socket | None = None
        self.done: int | None = None
        self.reason = ""
        self.clean_exit = False  # the engine ended by itself with status 0 (not killed, not asked)
        self.born = 0.0  # monotonic time this holder began to listen
        self.unattached_at = 0.0  # monotonic, >0: the engine runs and a face is due to attach
        self.new_pane_pid = ""  # the process of the pane we respawned, once tmux named it
        self.pane_misses = 0  # looks in a row at which the server answered and our pane was gone
        self.respawn_retried = False  # the respawned face was already given a second try
        self.callers: list[tuple[socket.socket, float]] = []  # connected, silent; and until when
        self._look_at = 0.0  # monotonic time of the next `_watch`
        self._sock_id: tuple[int, int] | None = None  # our listening socket's file identity
        self._wake_r, self._wake_w = -1, -1
        self._signalled = 0

    # ── lifecycle ──
    def run(self) -> int:
        """Serve attaches until the engine exits or the pane is gone."""
        ensure_dir(self.cfg)
        self._claim()
        with contextlib.suppress(OSError):
            os.unlink(exited_path(self.cfg, self.ident))  # a new life: the old marker is stale
        self._install_signals()
        self._log(f"holder pid={os.getpid()} bound {holder_path(self.cfg, self.ident)}")
        try:
            while self.done is None:
                self._step()
        finally:
            self._cleanup_sockets()
            self._cleanup_record()
        return self.done if self.done is not None else EXIT_FAILED

    def _claim(self) -> None:
        """Bind the ident's socket, unless a live holder already listens there.

        Two faces that both found no holder each start one. Under the directory's lock the second
        sees the first listening and ends; replacing its socket would leave two engines on one
        conversation.
        """
        path = _check_path_len(holder_path(self.cfg, self.ident))
        lock = os.open(self.cfg.pty_dir, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(CALLER_WAIT)
                with contextlib.suppress(FileNotFoundError, ConnectionRefusedError):  # stale
                    probe.connect(path)
                    raise failed(f"cct pty-host: a live holder already serves '{self.ident}'")
            self.srv = _bind(path)
            self._sock_id = _file_id(path)
        finally:
            os.close(lock)
        self.born = time.monotonic()

    def _install_signals(self) -> None:
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_w, False)
        os.set_blocking(self._wake_r, False)
        signal.set_wakeup_fd(self._wake_w)
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, self._on_signal)
        signal.signal(signal.SIGCHLD, lambda *_: None)  # wakes select via the wakeup fd

    def _on_signal(self, signum: int, _frame: Any) -> None:
        self._signalled = signum

    def _log(self, text: str) -> None:
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write(f"{time.strftime('%H:%M:%S')} {text}\n")
            sys.stderr.flush()

    def _step(self) -> None:
        assert self.srv is not None  # noqa: S101
        rd = [self.srv.fileno(), self._wake_r]
        if self.face is not None:
            rd.append(self.face.fileno())
        elif self.master >= 0:
            rd.append(self.master)  # drain while unattached so the engine never blocks
        rd += [conn.fileno() for conn, _until in self.callers]
        rr, _, _ = select.select(rd, [], [], 0.5)
        if self._wake_r in rr:
            with contextlib.suppress(OSError):
                os.read(self._wake_r, _READ)
        if self._signalled:
            self._shutdown(f"signal {self._signalled}")
            return
        if self._reap() or self._orphan_expired(rr) or self._watch(rr):
            return
        if self.handoff_until and self.face is None and time.monotonic() > self.handoff_until:
            self.handoff_until = 0.0  # no successor came: the ordinary face-lost path decides
            self._face_lost()
            if self.srv is None:
                return
        if self.face is not None and self.face.fileno() in rr:
            self._on_face()
            if self.srv is None:
                return  # the face loss ended the pen: nothing listens any more
        elif self.master >= 0 and self.master in rr:
            self._drain()
        if self.srv.fileno() in rr:
            self._accept()
        self._hear_callers(rr)

    # ── what nobody tells the holder ──
    def _watch(self, ready: Any = ()) -> bool:
        """Look, once a second, at what no event reports; True when the holder has ended.

        A holder with a face hears of everything through it. Without one, a tmux server that
        dies, a pane that is closed or a respawned face that never comes left the engine running
        unseen for good: no pane, not "orphaned", so no revive path would touch it.
        """
        if time.monotonic() < self._look_at or self._at_door(ready):
            return False
        if self.face is not None:
            self._learn_server()
        elif self._sock_id is not None and self._sock_id != _file_id(
            holder_path(self.cfg, self.ident)
        ):
            self._nothing_to_hold("socket-gone")  # no face can reach us; another holder may serve
        elif self.born and not self.engine_pid and time.monotonic() - self.born > ENGINE_WAIT:
            self._nothing_to_hold("no-engine")
        elif self.unattached_at and not self.orphaned_at:
            self._watch_pane()
        self._look_at = max(self._look_at, time.monotonic() + LOOK_EVERY)
        return self.done is not None

    def _at_door(self, ready: Any) -> bool:
        """A caller has connected (or is about to be accepted): serve it before deciding."""
        return bool(self.callers) or (self.srv is not None and self.srv.fileno() in ready)

    def _nothing_to_hold(self, reason: str) -> None:
        if self.engine_pid:
            self._shutdown(reason)
            return
        self._log(f"ending: {reason}")
        self.done, self.reason = 0, reason

    def _learn_server(self) -> None:
        """Ask again for the server and pane identity when the read at the attach failed.

        Without them the next face loss cannot tell a dead server from a closed pane.
        """
        if not (self.pane_id and self.tmux_sock) or (self.server_id and self.pane_pid):
            return
        self.pane_pid = self.pane_pid or self._pane_pid()
        self.server_id = self.server_id or self._server_id()
        if self.server_id and self.pane_pid:
            self._write_record("attached")
        else:
            self._look_at = time.monotonic() + TTL_REREAD  # tmux is slow: do not hammer it

    def _watch_pane(self) -> None:
        """No face, and one is due: is there still a server, a pane, a face on its way?"""
        if self._server_gone():
            self._pane_lost("pane-gone")
            return
        r = self._tmux("display-message", "-p", "-t", self.pane_id, "#{pane_pid}")
        if r is None:
            return  # no answer says nothing
        if r.returncode != 0 and "protocol version" in (r.stderr or ""):
            return  # tmux was upgraded under a running server: it lives, this client cannot talk
        pid = r.stdout.strip() if r.returncode == 0 else ""
        if not pid:  # the server answers and the pane is not there: `cct kill`, closed by hand
            self.pane_misses += 1
            if self.pane_misses > 1:
                self._pane_lost("pane-gone")
            return
        self.pane_misses = 0
        self.new_pane_pid = self.new_pane_pid or pid
        if pid != self.new_pane_pid:
            self._shutdown("superseded-pane-alive")  # relaunched by somebody else
        elif time.monotonic() - self.unattached_at > FACE_WAIT:
            self._no_face()

    def _no_face(self) -> None:
        """The respawned face never attached: one more try, then keep the engine as an orphan."""
        if self.respawn_cmd and not self.respawn_retried:
            self.respawn_retried = True
            self._log(f"no face attached in {FACE_WAIT:g}s; respawning once more")
            self._respawn(self.respawn_cmd)
            return
        # the server lives: an `autorevive hold`, which speaks of its end, says nothing here
        self._refresh_ttl(force=True)
        orphan = self.ttl > 0 and not self._killed_by_name()
        self._tmux("kill-pane", "-t", self.pane_id)  # it frees the name for `cct <name>`
        if orphan:
            self._orphan("its pane came up twice without a supervisor")
        else:
            self._shutdown("no-face")

    def _reap(self) -> bool:
        if not self.engine_pid:
            return False
        if self.adopted:  # not our child: no status to collect, only a death to notice
            if _alive(self.engine_pid) and _proc_start(self.engine_pid) == self.engine_start:
                return False
            self._engine_exited(1)  # status unknown: reads as a crash, never as a clean /exit
            return True
        try:
            pid, status = os.waitpid(self.engine_pid, os.WNOHANG)
        except ChildProcessError:
            self._engine_exited(1)  # reaped elsewhere, status unknown: a crash, as above
            return True
        if not pid:
            return False
        self._engine_exited(os.waitstatus_to_exitcode(status))
        return True

    def _drain(self) -> None:
        try:
            data = os.read(self.master, _READ)
        except BlockingIOError:
            return
        except OSError:
            return  # EIO: the slave side closed; _reap will report the exit
        self.buffer += data
        if len(self.buffer) > DRAIN_KEEP:
            del self.buffer[: len(self.buffer) - DRAIN_KEEP]

    # ── attach ──
    def _accept(self) -> None:
        assert self.srv is not None  # noqa: S101
        try:
            conn, _ = self.srv.accept()
        except OSError:
            return
        if not _peer_ok(conn):
            conn.close()
            return
        conn.settimeout(CALLER_WAIT)
        if select.select([conn], [], [], 0.05)[0]:
            self._serve(conn)
        else:  # silent so far: the engine's output and exit must not wait for it
            self.callers.append((conn, time.monotonic() + CALLER_WAIT))

    def _hear_callers(self, ready: Any) -> None:
        for caller in list(self.callers):
            conn, until = caller
            if caller not in self.callers:
                return  # serving the one before ended the pen
            if conn.fileno() in ready:
                self.callers.remove(caller)
                self._serve(conn)
            elif time.monotonic() > until:
                self.callers.remove(caller)
                conn.close()

    def _serve(self, conn: socket.socket) -> None:
        fds: list[int] = []
        try:
            head, fds = _recv_request(conn)
            req = json.loads(head or b"{}")
        except (OSError, ValueError, CctError):
            _close_fds(fds)
            conn.close()
            return
        if not isinstance(req, dict) or req.get("op") != "attach" or req.get("ident") != self.ident:
            _close_fds(fds)
            _send_json(conn, {"ok": False, "reason": "bad-request"})
            conn.close()
            return
        self._attach(conn, req, fds)

    def _attach(
        self, conn: socket.socket, req: dict[str, Any], fds: list[int] | None = None
    ) -> None:
        reattach = self.engine_pid != 0
        if reattach or not req.get("adopt"):
            _close_fds(fds or [])  # only an adoption takes the master a caller brings
        if req.get("reattach") and not reattach:  # a pane for an engine this holder never had
            _send_json(conn, {"ok": False, "reason": "no-engine"})
            conn.close()
            return
        if not reattach:
            if not self._first_attach(conn, req, fds or []):
                return
        elif req.get("reattach") and req.get("launch") != self.launch:
            # it came to SAVE this engine, not to replace it: a stale or unreadable token is no
            # reason to end it
            _send_json(conn, {"ok": False, "reason": "wrong-launch"})
            conn.close()
            return
        elif req.get("launch") != self.launch:
            # SUPERSEDED: a face from a DIFFERENT launch (an in-place switch respawned the
            # pane). Attaching it to the old engine would silently keep the old account.
            _send_json(conn, {"ok": False, "reason": "superseded"})
            conn.close()
            self._shutdown("superseded")
            return
        elif self.face is not None:
            _send_json(conn, {"ok": False, "reason": "attached"})
            conn.close()
            return
        reply = {
            "ok": True,
            "engine_pid": self.engine_pid,
            "holder_pid": os.getpid(),
            "reattach": reattach,
            "replay_len": len(self.buffer),
            "handoff": True,
            "argv": self.argv,  # a `--reattach` face carries none: it learns the engine's here
        }
        try:
            socket.send_fds(conn, [json.dumps(reply).encode("utf-8") + b"\n"], [self.master])
            if self.buffer:
                conn.sendall(bytes(self.buffer))
        except OSError:  # the face died at the door: its pane, or its server, may be gone with it
            conn.close()
            if not self.orphaned_at:
                self.server_id = self.server_id or self._server_id()
                self._await_face()
            return
        self.buffer.clear()
        conn.setblocking(False)
        self.face = conn
        self.handoff_until = 0.0
        self.face_pid = int(req.get("face_pid") or 0)
        if reattach:
            self._retarget(req)  # a NEW pane (perhaps on a new tmux server) now hosts the face
        self.orphaned_at = self.orphaned_mono = 0.0
        self.unattached_at, self.respawn_retried = 0.0, False
        self.pane_pid = self._pane_pid()  # re-read on EVERY attach: a respawned pane has a new one
        self.server_id = self._server_id()
        self._write_record("attached")
        self._log(f"face pid={self.face_pid} attached (reattach={reattach})")

    def _first_attach(self, conn: socket.socket, req: dict[str, Any], fds: list[int]) -> bool:
        """Start (or adopt) the engine; False when that failed, told to the face, and ended us."""
        try:
            if req.get("adopt"):
                self._adopt_engine(req, fds)
            else:
                self._start_engine(req)
        except (OSError, ValueError, KeyError) as e:
            _send_json(conn, {"ok": False, "reason": f"engine-start-failed: {e}"})
            conn.close()
            self.done, self.reason = EXIT_FAILED, "engine-start-failed"
            return False
        self._write_record("starting")  # at once: another face waits for the pids named here
        return True

    def _retarget(self, req: dict[str, Any]) -> None:
        """Follow the face to its pane: after an orphaning the old pane id means nothing."""
        self.pane_id = str(req.get("pane_id") or self.pane_id)
        self.tmux_sock = str(req.get("tmux_socket") or self.tmux_sock)
        self.session = str(req.get("session") or self.session)
        if "orphan_ttl" in req:
            self.ttl = orphan_ttl(req["orphan_ttl"])

    def _take_req(self, req: dict[str, Any]) -> None:
        self.launch = str(req["launch"])
        self.argv = [str(a) for a in req["argv"]]
        self.cwd = str(req.get("cwd") or os.getcwd())
        self.respawn_cmd = str(req.get("respawn") or "")
        self._retarget(req)

    def _adopt_engine(self, req: dict[str, Any], fds: list[int]) -> None:
        """M23 D13b: take over a LIVE engine whose holder died, given its master by the face.

        Refuses (ValueError -> engine-start-failed, the new holder exits) unless a master arrived
        and the pid is alive AND is the same process the face recorded (start ticks): a recycled
        pid is not the engine.
        """
        want = req["adopt"]
        pid, start = int(want["engine_pid"]), str(want["engine_start"])
        bad = "" if fds else "adopt without a master fd"
        if not bad and (not _alive(pid) or _proc_start(pid) != start):
            bad = f"pid {pid} is not the engine the face recorded"
        if bad:
            _close_fds(fds)
            raise ValueError(bad)
        self._take_req(req)
        os.set_blocking(fds[0], False)
        self.master, self.engine_pid, self.engine_start = fds[0], pid, start
        self.adopted = True
        self.started_at = time.time()
        self._log(f"adopted engine pid={pid} argv={self.argv!r} cwd={self.cwd}")

    def _start_engine(self, req: dict[str, Any]) -> None:
        self._take_req(req)
        rows, cols = (int(x) for x in req.get("winsize") or (24, 80))
        attrs = req.get("termios")
        master, slave = os.openpty()
        _set_winsize(slave, rows, cols)
        if attrs:
            with contextlib.suppress(termios.error, ValueError, TypeError):
                termios.tcsetattr(slave, termios.TCSANOW, _termios_from_json(attrs))
        env = self.cfg.child_env()
        pid = os.fork()
        if pid == 0:  # pragma: no cover  # interactive-tty
            try:
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
                os.dup2(slave, 0)
                os.dup2(slave, 1)
                os.dup2(slave, 2)
                if slave > 2:
                    os.close(slave)
                os.close(master)
                os.chdir(self.cwd)
                os.execvpe(self.argv[0], self.argv, env)  # noqa: S606 — the engine, no shell
            finally:
                os._exit(127)
        os.close(slave)
        os.set_blocking(master, False)
        self.master, self.engine_pid = master, pid
        self.engine_start = _proc_start(pid)
        self.started_at = time.time()
        self._log(f"engine pid={pid} argv={self.argv!r} cwd={self.cwd}")

    # ── face loss ──
    def _on_face(self) -> None:
        assert self.face is not None  # noqa: S101
        try:
            data = self.face.recv(_READ)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            if data.startswith(b"handoff"):
                self.handoff_until = time.monotonic() + HANDOFF_WAIT
            return  # anything else is chatter
        self.face.close()
        self.face = None
        self._log(f"face pid={self.face_pid} lost")
        self.face_pid = 0
        if self.handoff_until and time.monotonic() <= self.handoff_until:
            self._log("face handed itself off; waiting for its successor")
            return  # the pane is alive and a successor attaches: no respawn, no dead pane
        self.handoff_until = 0.0
        self._face_lost()

    def _pane_pid(self) -> str:
        r = self._tmux("display-message", "-p", "-t", self.pane_id, "#{pane_pid}")
        return r.stdout.strip() if r is not None and r.returncode == 0 else ""

    def _face_lost(self) -> None:
        # The kernel hands us the face's EOF the instant it dies; tmux learns of the same death
        # on ITS event loop (master EOF / SIGCHLD) and flips #{pane_dead} a little later -- under
        # a full-suite load, later than our first look (PTY-14, 2026-11-09): a plain crash read
        # as "someone else runs in our pane" and the engine was shut down for it. So the two are
        # told apart by WHO runs the pane, not by when we looked: the pane_pid we attached under,
        # still there and not yet dead, is our unreaped face -- wait for tmux (bounded); a
        # different one means the pane was relaunched under another command: the supersession.
        if self._server_gone():  # died or was replaced: the pane is gone WITH it, and on a new
            self._pane_lost("pane-gone")  # server our pane id is somebody else's
            return
        deadline = time.monotonic() + FACE_REAP_GRACE
        while True:
            r = self._tmux("display-message", "-p", "-t", self.pane_id, "#{pane_dead} #{pane_pid}")
            if r is None or r.returncode != 0:
                self._pane_lost("pane-gone")
                return
            dead, _sp, pane_pid = r.stdout.strip().partition(" ")
            if dead == "1" and pane_pid == (self.pane_pid or pane_pid):
                break
            if pane_pid != self.pane_pid or time.monotonic() >= deadline:
                self._shutdown("superseded-pane-alive")  # someone else runs in our pane now
                return
            time.sleep(0.05)
        if not self.respawn_cmd:
            self._shutdown("no-respawn-command")  # a face that never said how to bring it back
            return
        self._respawn(self.respawn_cmd)

    def _pane_lost(self, reason: str) -> None:
        """Our pane is gone: with its server the engine is kept, by itself the pen ends."""
        if self._server_lost():
            self._orphan("the tmux server is gone")
        else:
            self._shutdown(reason)

    def _server_lost(self) -> bool:
        """The server is gone, and nobody meant it to be: the engine is worth keeping."""
        return self._may_orphan() and self._server_gone()

    def _may_orphan(self) -> bool:
        """Orphaning is on (by the live config) and the end was not deliberate."""
        self._refresh_ttl(force=True)  # the live config, not what this holder was started with
        return self.ttl > 0 and not self._killed_on_purpose()

    def _server_gone(self) -> bool:
        """True when the tmux server we attached under is GONE or has been REPLACED.

        2026-12-18: a tmux crash read here as "pane gone" and every pty engine was killed. A
        dead server is the one case where the pane going away says nothing about the agent, so
        it is told apart first: the socket refuses/vanished (gone) or the server on it is not the
        one we recorded (changed: autorevive had already started a new one on the same path).
        A server that merely does not answer is not gone. A holder that never learned the identity
        can still tell a dead one, not a replaced one.
        """
        if not self.tmux_sock:
            return False
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(2.0)
        try:
            probe.connect(self.tmux_sock)
        except (FileNotFoundError, ConnectionRefusedError):
            return True
        except OSError:
            return False
        finally:
            probe.close()
        now = self._server_id() if self.server_id else ""
        return bool(now) and now != self.server_id

    def _killed_on_purpose(self) -> bool:
        """The server's end was deliberate: `cct kill` of its last session, or an autorevive hold.

        `cct kill` marks the name expected-gone (a host's last session ends its server). A
        `cct autorevive hold` (deploy, a hand kill-server) declares the next server exit
        deliberate: the same word that stops the watcher reviving must stop engines lingering.
        """
        with contextlib.suppress(Exception):  # the marker reader never takes the holder down
            from . import panegone

            return self._killed_by_name() or panegone.deliberate_death(self.cfg, self.server_id)
        return False

    def _killed_by_name(self) -> bool:
        """This very agent is being taken down by cct (`cct kill`, stop, move)."""
        with contextlib.suppress(Exception):  # as above
            from . import panegone

            return panegone.is_expected(self.cfg, self.session or self.ident)
        return False

    def _refresh_ttl(self, *, force: bool = False) -> None:
        """Take the TTL from the LIVE config, so `CCT_PTY_ORPHAN_TTL=0` also stops old holders.

        The face's request only sets the value an engine STARTED with; a rollback that edits
        `~/.cct/config` must reach engines that are already running. Precedence as everywhere:
        this holder's env, then the profile file; with neither the face's request stands. Read
        at most every few seconds (the loop asks every tick while orphaned).
        """
        now = time.monotonic()
        if not force and now - self._ttl_read < TTL_REREAD:
            return
        self._ttl_read = now
        with contextlib.suppress(Exception):  # an unreadable profile keeps the TTL we have
            value = self.cfg.env.get("CCT_PTY_ORPHAN_TTL")
            if not value:
                from .config import _load_profile

                path = self.cfg.env.get("CCT_PROFILE") or os.path.join(
                    self.cfg.env.get("HOME") or os.path.expanduser("~"), ".cct", "config"
                )
                value = _load_profile(path).get("CCT_PTY_ORPHAN_TTL")
            if value:
                self.ttl = orphan_ttl(value)

    def _server_id(self) -> str:
        """`<server pid>:<start time>` of the tmux server behind our socket, '' when unknown."""
        r = self._tmux_raw("display-message", "-p", "#{pid}:#{start_time}")
        return r.stdout.strip() if r is not None and r.returncode == 0 else ""

    def _orphan_expired(self, ready: Any = ()) -> bool:
        """Nobody reattached within the TTL: today's ending, only later.

        The clock is monotonic (a wall-clock step must not end, or extend, a conversation's
        life); `orphaned_at` is the wall time for the record only. A face whose connection is
        ALREADY waiting on the socket (`ready` is the loop's select result) is served first: a
        reattach that arrives as the TTL runs out is not turned away by it.
        """
        if not self.orphaned_at:
            return False
        self._refresh_ttl()
        if time.monotonic() - self.orphaned_mono < self.ttl:
            return False
        if self._at_door(ready):
            self._log("orphan TTL ran out with a face waiting at the door: serving it first")
            return False
        self._shutdown("orphan-ttl")
        return True

    def _orphan(self, why: str) -> None:
        """Keep the engine and wait for a new pane: `cct recover`/`cct <name>` reattach to us."""
        self.orphaned_at = time.time()
        self.orphaned_mono = time.monotonic()
        self._record(
            "orphaned",
            f"pty-host holder for '{self.session or self.ident}': {why}; the "
            f"engine (pid {self.engine_pid}) is kept for {self.ttl:g}s — `cct recover --apply` "
            f"or `cct {self.session or self.ident}` gives it a new pane",
        )
        self._write_record("orphaned")
        self._log(f"orphaned: {why}, engine kept for {self.ttl:g}s")

    def _respawn(self, cmd: str) -> None:
        now = time.monotonic()
        while self.respawns and now - self.respawns[0] > RESPAWN_WINDOW:
            self.respawns.popleft()
        if len(self.respawns) >= RESPAWN_MAX:
            self._record(
                "respawn-storm",
                f"pty-host face for '{self.session or self.ident}' died {RESPAWN_MAX} times in "
                f"{RESPAWN_WINDOW:g}s; giving up: the engine (pid {self.engine_pid}) is being shut "
                f"down and the pane stays dead — `cct restart {self.session}` to recover",
            )
            self._shutdown("respawn-storm")
            return
        self.respawns.append(now)
        self.respawn_total += 1
        r = self._tmux("respawn-pane", "-k", "-t", self.pane_id, cmd)
        if r is None or r.returncode != 0:
            self._pane_lost("respawn-failed")
            return
        self._await_face()
        self._log(f"respawned face #{self.respawn_total}: {cmd[:120]}")

    def _await_face(self) -> None:
        """The engine runs without a face and one is due: `_watch_pane` keeps an eye on it."""
        self.unattached_at = time.monotonic()
        self.new_pane_pid, self.pane_misses = "", 0
        self._write_record("unattached")

    # ── endings ──
    def _engine_exited(self, code: int) -> None:
        self._log(f"engine pid={self.engine_pid} exited code={code}")
        self.clean_exit = code == 0
        if code != 0:
            if self.face is not None:  # it saw the tty close: hold the pane while we read it
                _send_json(self.face, {"dying": code})
            self._record_death(code)  # BEFORE the pane closes: its text still holds the traceback
        if self.face is not None:
            _send_json(self.face, {"exited": code})
            self.face.close()
            self.face = None
        else:
            self._tmux("kill-pane", "-t", self.pane_id)  # no face to close the pane: do it
        if self.master >= 0:
            os.close(self.master)
            self.master = -1
        self.done, self.reason = 0, "engine-exited"

    def _record_death(self, code: int) -> None:
        """An engine that died by itself (not a cct kill/stop/move/ttl) leaves its own record.

        harness.jsonl + errors row with the exit code and the last 20 pane lines. A marker from
        cct's own kill (the hangup can reach the engine before the holder sees the face go) means
        this is expected: no row.
        """
        with contextlib.suppress(Exception):  # the incident path never takes the holder down
            from . import panegone

            name = self.session or self.ident
            if panegone.is_expected(self.cfg, name) or panegone.recorded(self.cfg, name):
                return
            r = self._tmux("capture-pane", "-t", self.pane_id, "-p")
            text = r.stdout if r is not None and r.returncode == 0 else ""
            if not text.strip():  # no pane to read: whatever the holder drained itself
                text = self.buffer.decode("utf-8", errors="replace")
            panegone.record_exit(
                self.cfg,
                name,
                tail=panegone.tail_lines(text),  # `record_exit` drops a private fleet's
                exit_code=code,
                source="holder",
                ident=self.ident,  # a rename leaves `name` behind; the privacy check needs who
            )

    def _config(self) -> Any:
        """The full Config: a standalone holder carries only the facts it needs."""
        if hasattr(self.cfg, "agent_root"):
            return self.cfg
        from .config import Config

        return Config.from_env(self.cfg.env)

    def _shutdown(self, reason: str) -> None:
        self._log(f"shutdown: {reason}")
        self.reason = reason
        if reason not in _QUIET_SHUTDOWNS:  # BEFORE the kill, so the record names the engine pid
            self._record(
                reason, f"pty-host holder for '{self.session or self.ident}' shut down: {reason}"
            )
        self._cleanup_sockets()  # FIRST: no new face may find us while we take the engine down
        if self.face is not None:
            _send_json(self.face, {"shutdown": reason})
            self.face.close()
            self.face = None
        if self.master >= 0:
            os.close(self.master)
            self.master = -1
        # The terminal hangup alone is not enough: an attached face still holds a master dup,
        # so the slave stays open. SIGHUP is what the hangup would have delivered; then the
        # escalation every supervisor owes a child that ignores it.
        for sig, grace in ((signal.SIGHUP, 1.5), (signal.SIGTERM, 1.5), (signal.SIGKILL, 2.0)):
            if not (self.engine_pid and _alive(self.engine_pid)):
                break
            with contextlib.suppress(OSError):
                os.kill(self.engine_pid, sig)
            self._wait_engine(grace)
        self.done = 0

    def _wait_engine(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while self.engine_pid and time.monotonic() < deadline:
            if self.adopted:
                if not _alive(self.engine_pid):
                    self.engine_pid = 0
                    return
                time.sleep(0.05)
                continue
            try:
                pid, _status = os.waitpid(self.engine_pid, os.WNOHANG)
            except ChildProcessError:
                self.engine_pid = 0
                return
            if pid:
                self.engine_pid = 0
                return
            time.sleep(0.05)

    def _cleanup_sockets(self) -> None:
        """Stop listening and unlink OUR socket, once: a later call must not touch a successor's."""
        if self.srv is None:
            return
        self.srv.close()
        self.srv = None
        while self.callers:
            self.callers.pop()[0].close()
        path = holder_path(self.cfg, self.ident)
        if self._sock_id in (None, _file_id(path)):  # by identity: the name may be a successor's
            with contextlib.suppress(OSError):
                os.unlink(path)

    def _cleanup_record(self) -> None:
        """Drop the record LAST, when the engine is gone and we are about to exit.

        Until then its pids are what a successor face (`Face._wait_predecessor`) and the
        spawner's `_kill_and_wait` wait on; a record unlinked with the engine still dying would
        let a resume of the same transcript race it.
        """
        if self.clean_exit:  # `cct recover` tells /exit from a crash by this and nothing else
            with contextlib.suppress(OSError):
                write_json_atomic(exited_path(self.cfg, self.ident), {"at": time.time()})
        try:
            with open(record_path(self.cfg, self.ident), encoding="utf-8") as fh:
                mine = json.load(fh)["holder_pid"] == os.getpid()
        except (OSError, ValueError, KeyError, TypeError):
            mine = False
        if not mine:
            return  # no record of ours: what lies there is another holder's
        for path in (record_path(self.cfg, self.ident), modes_path(self.cfg, self.ident)):
            with contextlib.suppress(OSError):
                os.unlink(path)

    # ── records ──
    def _write_record(self, state: str) -> None:
        with contextlib.suppress(OSError):
            write_json_atomic(
                record_path(self.cfg, self.ident),
                {
                    "ident": self.ident,
                    "launch": self.launch,
                    "holder_pid": os.getpid(),
                    "holder_start": _proc_start(os.getpid()),
                    "engine_pid": self.engine_pid,
                    "engine_start": self.engine_start,
                    "engine_argv": self.argv,
                    "cwd": self.cwd,
                    "pane_id": self.pane_id,
                    "tmux_socket": self.tmux_sock,
                    "session": self.session,
                    "face_pid": self.face_pid,
                    "respawns": self.respawn_total,
                    "started_at": self.started_at,
                    "updated_at": time.time(),
                    "state": state,
                    "orphaned_at": self.orphaned_at,
                    "server_id": self.server_id,
                },
            )

    def _record(self, reason: str, text: str) -> None:
        """A loud `kind=pty-host` bus row; see Face._record for what `reason` is NOT."""
        with contextlib.suppress(Exception):  # a loud record must never take the holder down
            # the heavy modules load HERE, on the rare incident path, never at start-up (a
            # standalone holder carries only the facts it needs: pty_dir, env, cct_dir)
            from . import orgs
            from .bus import log_message

            cfg = self._config()
            log_message(
                cfg,
                "cct",
                self.session or self.ident,
                orgs.project_of_cwd(cfg, self.cwd or os.getcwd()),
                "high",
                "pty-host",
                text + f" [engine_pid={self.engine_pid} respawns={self.respawn_total}]",
                status=reason,
            )

    def _tmux(self, *args: str) -> subprocess.CompletedProcess[str] | None:
        if self.orphaned_at:
            return None  # our pane id belongs to a dead server; on a new one it is somebody else's
        if args[0] in _TOUCHES and self.server_id:
            now = self._server_id() or self._server_id()  # one failed answer is asked again
            if now != self.server_id:
                return None
        return self._tmux_raw(*args)

    def _tmux_raw(self, *args: str) -> subprocess.CompletedProcess[str] | None:
        if not self.pane_id or not self.tmux_sock:
            return None
        try:
            return subprocess.run(
                [tmux_bin(), "-S", self.tmux_sock, *args],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None


# ── standalone start ────────────────────────────────────────────────────────
_BOOT = (
    "import sys;sys.path.insert(0,sys.argv[1]);"
    "from cct.ptyholder import main;raise SystemExit(main(sys.argv[2:]))"
)


def boot_argv(cct_dir: str, pty_dir: str, ident: str, *, isolate: bool = True) -> list[str]:
    """The argv that starts a standalone holder: bare python, no site, only the cct package root.

    `-S -I`: no site-packages / .pth processing (the editable-install finder alone is ~11 ms and
    megabytes) and no user environment steering the interpreter. The cmdline keeps the module
    name `cct.ptyholder` so `pgrep -f` and `ps` still say what this is.

    `isolate=False` drops the two flags and exists for ONE reader, the coverage gate: the
    subprocess-coverage hook is a `sitecustomize` that only a normal `site` import runs, so under
    `-S -I` every line only the holder executes would read as untested. Production never passes
    it (`Face._spawn_holder` does so only under the CCT_TEST_HOLDER_SITE test hook).
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [
        sys.executable,
        *(["-S", "-I"] if isolate else []),
        "-c",
        _BOOT,
        root,
        "--cct-dir",
        cct_dir,
        "--pty-dir",
        pty_dir,
        ident,
    ]


def _expand(v: str) -> str:
    v = os.path.expandvars(v)
    return os.path.expanduser(v) if v.startswith("~") else v


def default_pty_dir(env: dict[str, str], cct_dir: str) -> str:
    """`CCT_PTY_DIR` (expanded) or `<cct_dir>/pty`: the derivation `Config.from_env` uses."""
    given = env.get("CCT_PTY_DIR")
    return _expand(given) if given else os.path.join(cct_dir, "pty")


def main(argv: list[str]) -> int:
    """`--cct-dir D [--pty-dir P] <ident>`: run one holder (refuses without --cct-dir, X-07)."""
    cct_dir = pty_dir = ""
    rest: list[str] = []
    it = iter(argv)
    for a in it:
        if a == "--cct-dir":
            cct_dir = next(it, "")
        elif a == "--pty-dir":
            pty_dir = next(it, "")
        else:
            rest.append(a)
    if not cct_dir:
        sys.stderr.write(
            "cct: the pty holder refuses to run without --cct-dir (detached children must "
            "not use the default CCT_DIR — X-07 defense-in-depth)\n"
        )
        return EXIT_FAILED
    if len(rest) != 1:
        sys.stderr.write("cct: ptyholder: --cct-dir <d> [--pty-dir <d>] <ident>\n")
        return EXIT_FAILED
    env = {**os.environ, "CCT_DIR": cct_dir}
    pty_dir = pty_dir or default_pty_dir(env, cct_dir)
    try:
        return Holder(HolderFacts(pty_dir, cct_dir, env), rest[0]).run()
    except CctError as e:
        sys.stderr.write(f"{e}\n")
        return e.exit_code
    except OSError as e:
        sys.stderr.write(f"cct: ptyholder: filesystem error ({e.strerror or e})\n")
        return EXIT_FAILED
