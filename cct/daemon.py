"""cct-46 — one long-lived helper per host answering the read-only polled verbs over a unix socket.

WHY. Pollers (the dash, an external backend, usagemeter, tmux's status line) call `cct peek`,
`cct ls`, `cct top --json` and `cct _hb-status` many times a minute, and every call starts a
python interpreter and imports the cct package: 0.2-0.4 CPU-s each (measured by
a CPU profile script). `cct daemon` pays that start once.

SHAPE. `bin/cct` asks `try_client()` first. When `<CCT_DIR>/cctd.sock` exists and answers, the
verb's stdout/stderr/exit code come back from the daemon; in every other case (no socket,
a refused or slow connection, a daemon running other code, a verb outside the allow-list) it returns
None and bin/cct runs the verb in-process exactly as before. The daemon can therefore only ever SAVE
work. No network listener: AF_UNIX only, mode 0600, and the peer uid must be our own (SO_PEERCRED).

SAFETY RULES (each one is pinned in test_daemon.py).
- ALLOW-LIST: only verbs that read state (peek, ls, top, _hb-status), and only argv shapes that
  cannot be interactive. Anything else is answered "fallback" and runs in the client's process.
- Each request runs with the CLIENT's environment and cwd (os.environ is swapped for the call;
  requests are serialised), so a request behaves as the same command typed by that caller.
- A short cache (CCT_DAEMON_TTL seconds, default 1.0, ls/top 3.0 unless set) keyed on argv + cwd
  + the env keys that steer cct, so a burst of identical polls costs one run. TTL 0 disables it.
  `peek` is NEVER cached (UNCACHED_VERBS): its answer is a live state and a stale `idle` is a
  wrong answer.
- The daemon exits when its own source files change (systemd restarts it on the new code) and
  refuses (fallback) a client whose cct tree is a different one.
- MEMORY IS BOUNDED (measured 768 MB RSS after an hour on a host, with `top --json` replies of 15 MB
  and the module-level transcript caches that a long-lived process keeps): after every request the
  heap is returned to the OS (gc + malloc_trim), the reply cache holds at most CACHE_MAX_ENTRIES
  replies of at most CACHE_MAX_BYTES each (CACHE_TOTAL_BYTES together), and when RSS still
  exceeds CCT_DAEMON_MAX_RSS_MB (default 100) the daemon finishes that reply and exits so
  systemd restarts it small.
- FORK PER REQUEST (WO-6, `cct daemon` proper; Server(fork=True)). The parent only owns the socket,
  the reply cache and a poll loop: it NEVER runs a verb, so it holds no sqlite handle and no
  thread, which is what makes `os.fork()` safe (checked before every fork). A miss forks a child
  that runs the verb and writes ONE length-prefixed json frame to a pipe; identical requests in
  flight share that child; a slow verb no longer stalls the fast ones behind it. The child's
  tmux/ssh subprocesses may outlive a child the daemon killed at its deadline (the verbs are
  read-only, so that is harmless). Identical requests in flight share one run even at ttl 0, so
  an answer can be as old as that run.
"""

from __future__ import annotations

import contextlib
import ctypes
import gc
import io
import json
import os
import select
import signal
import socket
import sys
import threading
import time
import traceback
from typing import TYPE_CHECKING, Any

from . import privdirs

if TYPE_CHECKING:
    from collections.abc import Callable

SOCK_NAME = "cctd.sock"
ALLOWED_VERBS = frozenset({"peek", "ls", "top", "_hb-status"})
# A peek answers "is it idle?": a reply up to a TTL old said idle for a pane that had gone busy
# (M23 D3: 168 of 2955 answers stale up to 0.94 s, 28 wrongly idle). It is never cached; the
# daemon still saves the interpreter start, which is the cost this exists to remove.
UNCACHED_VERBS = frozenset({"peek"})
# Per-verb cache TTL (seconds) used ONLY when neither CCT_DAEMON_TTL nor `--ttl` is set: the polled
# list verbs tolerate 3 s (the dash already lives with an 8 s ls cache) and each hit saves a fork.
# Any other cached verb keeps the base TTL (1.0). An explicit TTL applies to every verb unchanged.
DEFAULT_VERB_TTL = {"ls": 3.0, "top": 3.0}
# verbs whose correct answer can be NOTHING (`_hb-status` of a session with no live heartbeat). The
# server marks such a reply `empty_ok` and the client trusts that mark only for these verbs; an
# empty answer from any other verb is the bug the client guard exists for (see Switch).
EMPTY_OK_VERBS = frozenset({"_hb-status"})


def is_empty_ok(argv: list[str]) -> bool:
    """Whether an empty answer to `argv` is genuine (`ls --names` of a host with no sessions)."""
    return argv[0] in EMPTY_OK_VERBS or (argv[0] == "ls" and "--names" in argv[1:])


MAX_REQUEST = 1 << 20
CACHE_MAX_ENTRIES = 32
CACHE_MAX_BYTES = 1024 * 1024  # per reply: host-a's `ls --all --json` is 574 KB
CACHE_TOTAL_BYTES = 4 * 1024 * 1024  # all held replies together, so 32 big entries cannot pile up
DEFAULT_MAX_RSS_MB = 100
CONNECT_TIMEOUT = 0.25
REPLY_TIMEOUT = 30.0
# WO-6: the parent forks one child per uncached request. At most `max_children` run at once
# (CCT_DAEMON_MAX_CHILDREN, read once in main(); default MAX_CHILDREN; joiners of an in-flight
# identical request do not count; the next distinct one gets `fallback`; today's one).
# A child runs at most CHILD_DEADLINE seconds, under the client's REPLY_TIMEOUT;
# a client that does not take its reply within WRITE_DEADLINE seconds is dropped.
MAX_CHILDREN = 4  # the default cap (measurement: bench/guards, see the PR)
CHILD_DEADLINE = REPLY_TIMEOUT - 3.0
WRITE_DEADLINE = 5.0
READ_DEADLINE = 5.0
_POLL_BAD = select.POLLHUP | select.POLLERR | select.POLLNVAL
_FRAME = 8  # bytes of big-endian length before the json payload of a child's reply
# environment that changes what a verb prints; everything else is noise for the cache key
_KEY_ENV_PREFIXES = ("CCT_", "TMUX")
# TMUX_PANE is NOT keyed (S7): no served verb (ls/top/peek/_hb-status) reads it, so the same poll
# from two panes of one tmux server shared nothing and each paid the full run. TMUX (the socket)
# stays: it picks which server is listed. If a served verb ever depends on the caller's pane,
# key it for that verb only.
_KEY_ENV_SKIP = ("TMUX_PANE",)
_KEY_ENV_NAMES = ("AI_AGENT", "HOME", "PATH", "USER", "LANG", "LC_ALL", "TERM", "COLUMNS", "LINES")
ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def allowed(argv: list[str]) -> bool:
    """True when `argv` is a read-only, non-interactive shape of an allow-listed verb."""
    if not argv or argv[0] not in ALLOWED_VERBS:
        return False
    if argv[0] == "ls":  # `--archived` etc. stay in-process; only the plain listings are served
        return "--archived" not in argv
    if argv[0] == "top":  # without --json it is a curses UI on a tty: never served
        return "--json" in argv
    return True


def plain_cct_dir(env: dict[str, str]) -> str | None:
    """CCT_DIR as bin/cct can know it without importing cct; None when anything is unusual."""
    home = env.get("HOME") or os.path.expanduser("~")
    val = env.get("CCT_DIR")
    if val is None:
        profile = env.get("CCT_PROFILE") or os.path.join(home, ".cct", "config")
        try:
            with open(profile, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except FileNotFoundError:
            text = ""
        except OSError:
            return None
        if "CCT_DIR" in text:
            return None  # a relocating profile: let the real parser (in-process) decide
    elif any(c in val for c in "$~ \t") or not val:
        return None
    return val if val is not None else os.path.join(home, ".cct")


def note(cct_dir: str, text: str) -> None:
    """Append one line to <CCT_DIR>/cctd-client.log (best effort, capped at 64 KiB)."""
    path = os.path.join(cct_dir, "cctd-client.log")
    with contextlib.suppress(OSError):
        if os.path.getsize(path) > 64 * 1024:
            os.unlink(path)
    with contextlib.suppress(OSError), open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {text}\n")
    from . import errlog

    # The line above never said WHO asked: 488 "empty reply for ['ls', '--names']" lines on host-b
    # could not be told apart from test traffic. The caller's cwd goes on record with it.
    errlog.record(
        cct_dir,
        "daemon-client",
        "daemon reply unusable, ran in-process",
        text,
        throttle_s=600.0,
        key=f"{text}|{os.getcwd()}",
        cwd=os.getcwd(),
    )


def sock_path(cct_dir: str) -> str:
    """The daemon socket inside CCT_DIR."""
    return os.path.join(cct_dir, SOCK_NAME)


def cache_key(argv: list[str], cwd: str, env: dict[str, str]) -> str:
    """Identity of a request for the short cache: argv + cwd + the env that steers cct."""
    keyed = {
        k: v
        for k, v in env.items()
        if (k.startswith(_KEY_ENV_PREFIXES) or k in _KEY_ENV_NAMES) and k not in _KEY_ENV_SKIP
    }
    return json.dumps([argv, cwd, sorted(keyed.items())])


# ---------------------------------------------------------------------------- client


def try_client(  # noqa: PLR0911 one early return per fallback reason
    argv: list[str], env: dict[str, str] | None = None
) -> int | None:
    """Run `argv` through the daemon. Returns the exit code, or None = run it in-process."""
    env = dict(os.environ if env is None else env)
    if env.get("CCT_NO_DAEMON") or not allowed(argv) or sys.stdout.isatty() or sys.stderr.isatty():
        return None  # a tty caller gets the table/colour renderers, which the daemon cannot see
    cct_dir = plain_cct_dir(env)
    if cct_dir is None:
        return None
    path = sock_path(cct_dir)
    if not os.path.exists(path):
        return None
    req = {"argv": argv, "cwd": os.getcwd(), "env": env, "root": ROOT}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(CONNECT_TIMEOUT)
            s.connect(path)
            s.settimeout(REPLY_TIMEOUT)
            s.sendall(json.dumps(req).encode() + b"\n")
            s.shutdown(socket.SHUT_WR)
            buf = bytearray()
            while chunk := s.recv(65536):
                buf += chunk
        rep = json.loads(buf)
        if rep.get("fallback"):
            return None
        out, err, rc = rep["out"], rep["err"], int(rep["rc"])
    except (OSError, ValueError, KeyError, TypeError):
        return None  # nothing was printed yet, and the verbs are read-only: safe to run in-process
    empty_ok = rep.get("empty_ok") is True and is_empty_ok(argv)
    text = isinstance(out, str) and isinstance(err, str)
    if not text or (not out and not err and not empty_ok):
        # Never hand a poller an empty answer on the daemon's word: the first version of this
        # daemon returned 0 bytes / rc 0 for every request after its first (see Switch), silently,
        # for 90 minutes. A genuinely empty answer (`_hb-status` of a dead heartbeat) is cheap to
        # recompute in-process, so empty always means "ask the real thing" -- and leaves a trace.
        note(cct_dir, f"empty reply for {argv[:2]!r} rc={rc}: ran in-process")
        return None
    sys.stdout.write(out)
    sys.stdout.flush()
    sys.stderr.write(err)
    sys.stderr.flush()
    return rc


# ---------------------------------------------------------------------------- server


def source_stamp(root: str = ROOT) -> float:
    """Newest mtime of the cct package sources; a change means this process runs stale code."""
    newest = 0.0
    with contextlib.suppress(OSError):
        for e in os.scandir(os.path.join(root, "cct")):
            if e.name.endswith(".py"):
                newest = max(newest, e.stat().st_mtime)
    return newest


def _well_formed(argv: object, cwd: object, env: object) -> bool:
    return (
        isinstance(argv, list)
        and all(isinstance(a, str) for a in argv)
        and isinstance(cwd, str)
        and isinstance(env, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
    )


def rss_mb() -> float:
    """This process's resident set in MiB (0.0 where /proc is absent)."""
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            return int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / (1 << 20)
    except (OSError, ValueError, IndexError):
        return 0.0


def reclaim() -> None:
    """Give freed heap back to the OS: a 15 MB reply otherwise leaves its arenas resident."""
    gc.collect()
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL("libc.so.6").malloc_trim(0)


class Switch:
    """A stand-in for sys.stdout / sys.stderr that is installed ONCE and re-pointed per request.

    Why not `contextlib.redirect_stdout` per request: cct has ~30 functions declared
    `out: TextIO = sys.stdout`. A default argument is evaluated when its module is IMPORTED, and
    in a long-lived process that import happens inside the FIRST request, so the default froze that
    request's buffer: request 1 answered correctly and every later `ls` / `peek` printed into the
    first request's dead buffer and came back as 0 bytes, rc 0. With this proxy installed before
    anything is imported the frozen default IS the proxy, which writes to the current request.
    """

    def __init__(self, real: Any) -> None:
        """Wrap the real stream; `target` None means 'write to the real one'."""
        self.real = real
        self.target: Any = None

    def _t(self) -> Any:
        return self.real if self.target is None else self.target

    def write(self, text: str) -> int:
        """Forward to the current request's buffer."""
        return int(self._t().write(text))

    def flush(self) -> None:
        """Forward to the current request's buffer."""
        self._t().flush()

    def isatty(self) -> bool:
        """Never a tty: the client only uses the daemon for non-tty callers."""
        return False

    def __getattr__(self, name: str) -> Any:
        """Everything else (.buffer, .encoding, .fileno ...) comes from the current stream."""
        return getattr(self._t(), name)


def install_streams(preload: bool = True) -> None:
    """Install the stdout/stderr proxies (idempotent) and, by default, import cct.cli under them."""
    if not isinstance(sys.stdout, Switch):
        sys.stdout = Switch(sys.stdout)
    if not isinstance(sys.stderr, Switch):
        sys.stderr = Switch(sys.stderr)
    if preload:
        # imported HERE so every `out=sys.stdout` default in cct is a Switch
        from cct import cli  # noqa: F401


def _capture() -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="replace", write_through=True)


def _text(stream: io.TextIOWrapper) -> str:
    stream.flush()
    return bytes(stream.buffer.getvalue()).decode("utf-8", "replace")  # type: ignore[attr-defined]


def run_request(req: dict[str, Any]) -> dict[str, Any]:
    """Execute one request in this process with the caller's env/cwd; capture its output."""
    from cct import cli, privacy

    out, err = _capture(), _capture()
    old_env, old_cwd = dict(os.environ), os.getcwd()
    so, se = sys.stdout, sys.stderr
    rc = 1
    try:
        os.environ.clear()
        os.environ.update(req["env"])
        with contextlib.suppress(OSError):
            os.chdir(req["cwd"])
        with contextlib.ExitStack() as stack:
            if isinstance(so, Switch) and isinstance(se, Switch):
                so.target, se.target = out, err
                stack.callback(_untarget, so, se)
            else:  # not installed (unit tests): plain redirection
                stack.enter_context(contextlib.redirect_stdout(out))
                stack.enter_context(contextlib.redirect_stderr(err))
            try:
                with privacy.no_caller():  # this process tree is not the client's
                    rc = cli.main(list(req["argv"]))
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
            except Exception:  # noqa: BLE001 — a verb's crash must not take the daemon down
                traceback.print_exc()
                rc = 1
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        os.chdir(old_cwd)
    return {"rc": rc, "out": _text(out), "err": _text(err)}


def _untarget(*switches: Switch) -> None:
    for sw in switches:
        sw.target = None


class _Conn:
    """One client connection of the fork path: reading its request, waiting, or being answered."""

    __slots__ = ("buf", "closed", "job", "out", "sent", "sock", "t0", "t_out", "uid")

    def __init__(self, sock: socket.socket, uid: int, now: float) -> None:
        self.sock, self.uid, self.t0 = sock, uid, now
        self.buf = bytearray()
        self.out = b""
        self.sent = 0
        self.t_out = 0.0
        self.job: _Job | None = None
        self.closed = False


class _Job:
    """One forked child running a verb, and every client waiting for its reply."""

    __slots__ = ("argv", "buf", "key", "pid", "rfd", "store", "t0", "waiters")

    def __init__(
        self, pid: int, rfd: int, key: str, argv: list[str], store: str, now: float
    ) -> None:
        self.pid, self.rfd, self.key, self.argv, self.store, self.t0 = (
            pid,
            rfd,
            key,
            argv,
            store,
            now,
        )
        self.buf = bytearray()
        self.waiters: list[_Conn] = []


class Server:
    """The accept loop. `clock` and `handle` are separate so tests drive them without sockets."""

    def __init__(
        self,
        cct_dir: str,
        ttl: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        max_rss_mb: float = DEFAULT_MAX_RSS_MB,
        fork: bool = False,
        max_children: int = MAX_CHILDREN,
        verb_ttl: dict[str, float] | None = None,
        autorevive: float = 0.0,
    ) -> None:
        """Remember where the socket lives, the cache ttl and the source stamp at start."""
        self.cct_dir = cct_dir
        self.path = sock_path(cct_dir)
        self.ttl = ttl
        self.verb_ttl = dict(
            verb_ttl or {}
        )  # per-verb overrides of `ttl` (empty = one ttl for all)
        self.max_ttl = max([ttl, *self.verb_ttl.values()])  # the longest any entry may live
        self.clock = clock
        self.cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self.stamp = source_stamp()
        self.stale = False
        self.max_rss_mb = max_rss_mb
        self.fork = fork  # WO-6: serve through forked children (main() sets it; tests opt in)
        self.max_children = max_children  # WO-Q974: CCT_DAEMON_MAX_CHILDREN, read once in main()
        self.conns: list[_Conn] = []
        self.jobs: dict[str, _Job] = {}
        self.reaping: list[int] = []
        self.ar_every = autorevive  # seconds between tmux-death watcher ticks; 0 = none
        self.ar_next = 0.0
        self.ar_pid = 0
        self.serial = 0
        self.srv: socket.socket | None = None
        # test seams: the real calls, replaceable so the fork path is covered without forking
        self._fork: Callable[[], int] = os.fork
        self._exit: Callable[[int], Any] = os._exit
        self._threads: Callable[[], int] = threading.active_count

    def ttl_for(self, verb: str) -> float:
        """The cache ttl of one verb: its override when it has one, else the base ttl."""
        return self.verb_ttl.get(verb, self.ttl)

    def _plan(self, raw: bytes) -> tuple[str, Any]:
        """Decide one raw request: ("reply", rep) now, or ("run", (req, key, argv)) to execute."""
        try:
            req = json.loads(raw)
            argv, cwd, env = req["argv"], req["cwd"], req["env"]
        except (ValueError, KeyError, TypeError):
            return "reply", {"fallback": True}
        if not _well_formed(argv, cwd, env):
            return "reply", {"fallback": True}
        if not allowed(argv) or req.get("root") != ROOT:
            return "reply", {"fallback": True}
        if source_stamp() != self.stamp:
            self.stale = True  # new code on disk: answer this one in-process, then exit
            return "reply", {"fallback": True}
        key = cache_key(argv, cwd, env)
        now = self.clock()
        hit = self.cache.get(key)
        if (
            hit is not None
            and now - hit[0] < self.ttl_for(argv[0])
            and argv[0] not in UNCACHED_VERBS
        ):
            return "reply", hit[1]
        return "run", (req, key, argv)

    def _store(self, key: str, argv: list[str], rep: dict[str, Any], now: float) -> None:
        """Put a finished reply in the cache when the ttl and the size caps allow it."""
        self.cache = {k: v for k, v in self.cache.items() if now - v[0] < self.max_ttl}
        size = len(rep["out"]) + len(rep["err"])
        held = sum(len(v[1]["out"]) + len(v[1]["err"]) for v in self.cache.values())
        if (
            self.ttl_for(argv[0]) > 0
            and argv[0] not in UNCACHED_VERBS
            and size <= CACHE_MAX_BYTES
            and held + size <= CACHE_TOTAL_BYTES
            and len(self.cache) < CACHE_MAX_ENTRIES
        ):
            self.cache[key] = (self.clock(), rep)

    def handle(self, raw: bytes) -> dict[str, Any]:
        """Answer one raw request IN THIS PROCESS (tests; the fork path never calls it)."""
        kind, val = self._plan(raw)
        if kind == "reply":
            return val  # type: ignore[no-any-return]
        req, key, argv = val
        now = self.clock()
        rep = run_request(req)
        rep["empty_ok"] = is_empty_ok(argv)
        reclaim()
        if self.max_rss_mb > 0 and rss_mb() > self.max_rss_mb:
            self.stale = True  # too big: answer this one, then exit and let systemd restart small
        self._store(key, argv, rep, now)
        return rep

    def bind(self) -> socket.socket:
        """Bind the 0600 socket atomically; refuse when a live daemon already answers there."""
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(CONNECT_TIMEOUT)
        try:
            probe.connect(self.path)
        except OSError:
            pass
        else:
            raise SystemExit("cct daemon: already running")
        finally:
            probe.close()
        tmp = f"{self.path}.{os.getpid()}"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            srv.bind(tmp)
        finally:
            os.umask(old)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)  # also clears a stale socket file of a dead daemon
        srv.listen(16)
        return srv

    def serve_one(self, srv: socket.socket) -> None:
        """Accept one connection, check its uid, answer it."""
        conn, _ = srv.accept()
        with conn:
            conn.settimeout(5.0)
            try:
                creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                uid = int.from_bytes(creds[4:8], sys.byteorder)
                buf = bytearray()
                while chunk := conn.recv(65536):
                    buf += chunk
                    if len(buf) > MAX_REQUEST:
                        break
                rep = (
                    {"fallback": True}
                    if uid != os.getuid() or len(buf) > MAX_REQUEST
                    else self.handle(bytes(buf))
                )
                conn.sendall(json.dumps(rep).encode())
            except OSError:
                return

    # ---------------------------------------------------------------- fork path (WO-6)

    def _reply(self, c: _Conn, rep: dict[str, Any]) -> None:
        """Queue `rep` for a client and try to send it now; the poll loop finishes a partial one."""
        c.job = None
        c.out = json.dumps(rep).encode()
        c.t_out = time.monotonic()
        self._flush(c)

    def _drop(self, c: _Conn) -> None:
        """Forget a client; an UNCACHED verb nobody waits for any more is killed."""
        if c.closed:
            return
        c.closed = True
        self.conns.remove(c)
        with contextlib.suppress(OSError):
            c.sock.close()
        job = c.job
        if job is not None:
            if c in job.waiters:
                job.waiters.remove(c)
            if not job.waiters and job.argv[0] in UNCACHED_VERBS:
                self._end_job(job, None)

    def _flush(self, c: _Conn) -> None:
        """Send as much of the queued reply as the socket takes without blocking."""
        try:
            while c.sent < len(c.out):
                c.sent += c.sock.send(c.out[c.sent : c.sent + 65536])
        except BlockingIOError:
            return
        except OSError:
            self._drop(c)
            return
        self._drop(c)

    def _end_job(self, job: _Job, rep: dict[str, Any] | None) -> None:
        """Finish a child: hand its reply (or fallback) to every waiter and cache a real reply."""
        self.jobs.pop(job.store, None)
        with contextlib.suppress(OSError):
            os.close(job.rfd)
        if rep is None:
            with contextlib.suppress(OSError):
                os.kill(job.pid, signal.SIGKILL)
        self.reaping.append(job.pid)
        waiters, job.waiters = job.waiters, []
        if rep is not None:
            self._store(job.key, job.argv, rep, self.clock())
        for w in waiters:
            self._reply(w, rep if rep is not None else {"fallback": True})

    def _reap(self) -> None:
        """Collect exited children (no zombies), and the ssh masters of the in-process path."""
        for pid in list(self.reaping):
            try:
                done, _ = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                done = pid
            if done:
                self.reaping.remove(pid)
        reap_children()

    def _child(self, req: dict[str, Any], rfd: int, wfd: int) -> None:
        """The forked child: drop the parent's descriptors, run the verb, write one frame, exit."""
        code = 0
        try:
            if self.srv is not None:
                self.srv.close()
            for c in self.conns:
                c.sock.close()
            for j in self.jobs.values():
                os.close(j.rfd)
            os.close(rfd)
            rep = run_request(req)
            rep["empty_ok"] = is_empty_ok(req["argv"])
            payload = json.dumps(rep).encode()
            data = memoryview(len(payload).to_bytes(_FRAME, "big") + payload)
            while data:
                data = data[os.write(wfd, data) :]
        except BaseException:  # noqa: BLE001 — any failure ends in "no frame": the parent falls back
            code = 1
        self._exit(code)

    def _spawn(self, req: dict[str, Any], key: str, argv: list[str], store: str) -> _Job | None:
        """Fork a child for `req`; None when this process may not or cannot fork."""
        if self._threads() != 1:
            note(self.cct_dir, f"fork refused: {self._threads()} threads in the daemon")
            return None
        try:
            rfd, wfd = os.pipe()
        except OSError:
            return None
        try:
            pid = self._fork()
        except OSError:
            os.close(rfd)
            os.close(wfd)
            return None
        if pid == 0:
            self._child(req, rfd, wfd)
            return None  # only reached when _exit is stubbed
        os.close(wfd)
        return _Job(pid, rfd, key, argv, store, time.monotonic())

    def _dispatch(self, c: _Conn) -> None:
        """A complete request: answer from the cache, join an identical run, or start a child."""
        if c.uid != os.getuid():
            self._reply(c, {"fallback": True})
            return
        kind, val = self._plan(bytes(c.buf))
        if kind == "reply":
            self._reply(c, val)
            return
        req, key, argv = val
        self.serial += 1
        store = key if argv[0] not in UNCACHED_VERBS else f"{key}#{self.serial}"
        job = self.jobs.get(store)
        if job is None:
            job = (
                None if len(self.jobs) >= self.max_children else self._spawn(req, key, argv, store)
            )
            if job is None:
                self._reply(c, {"fallback": True})
                return
            self.jobs[store] = job
        job.waiters.append(c)
        c.job = job

    def _accept(self, srv: socket.socket) -> None:
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        conn.setblocking(False)
        try:
            creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        except OSError:
            conn.close()
            return
        uid = int.from_bytes(creds[4:8], sys.byteorder)
        self.conns.append(_Conn(conn, uid, time.monotonic()))

    def _read_conn(self, c: _Conn) -> None:
        try:
            chunk = c.sock.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            self._drop(c)
            return
        if not chunk:  # the client shut its write side: the request is complete
            self._dispatch(c)
            return
        c.buf += chunk
        if len(c.buf) > MAX_REQUEST:
            self._reply(c, {"fallback": True})

    def _read_job(self, job: _Job) -> None:
        """Collect a child's frame; EOF or an unparsable frame before it is complete = no reply."""
        try:
            chunk = os.read(job.rfd, 1 << 20)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        job.buf += chunk
        want = int.from_bytes(job.buf[:_FRAME], "big") + _FRAME if len(job.buf) >= _FRAME else None
        if want is not None and len(job.buf) >= want:
            try:
                rep = json.loads(bytes(job.buf[_FRAME:want]))
            except ValueError:
                rep = None
            self._end_job(job, rep if isinstance(rep, dict) else None)
        elif not chunk:
            self._end_job(job, None)

    def _event(self, obj: Any, ev: int) -> None:
        """One poll event for a client connection."""
        if obj.closed:
            return
        idle = not obj.job and not obj.out  # still reading its request
        if obj.out and ev & select.POLLOUT:
            self._flush(obj)
        elif ev & _POLL_BAD and not (ev & select.POLLIN and idle):
            self._drop(obj)  # gone while waiting or being answered
        elif ev & select.POLLIN and idle:
            self._read_conn(obj)

    def _expire(self) -> None:
        """Deadlines: a request never finished, a reply never taken, a child that runs too long."""
        now = time.monotonic()
        for c in list(self.conns):
            slow_out = c.out and now - c.t_out > WRITE_DEADLINE
            slow_in = not c.out and not c.job and now - c.t0 > READ_DEADLINE
            if slow_out or slow_in:
                self._drop(c)
        for j in list(self.jobs.values()):
            if now - j.t0 > CHILD_DEADLINE:
                self._end_job(j, None)

    def _tick(self, srv: socket.socket) -> None:
        """One pass of the poll loop: accept, read, collect, send, enforce deadlines, reap."""
        poller = select.poll()
        who: dict[int, Any] = {}
        if not self.stale:
            poller.register(srv, select.POLLIN)
            who[srv.fileno()] = srv
        for c in self.conns:
            poller.register(c.sock, select.POLLOUT if c.out else (0 if c.job else select.POLLIN))
            who[c.sock.fileno()] = c
        for j in self.jobs.values():
            poller.register(j.rfd, select.POLLIN)
            who[j.rfd] = j
        now = time.monotonic()
        waits = [0.5]
        waits += [c.t0 + READ_DEADLINE - now for c in self.conns if not c.out and not c.job]
        waits += [c.t_out + WRITE_DEADLINE - now for c in self.conns if c.out]
        waits += [j.t0 + CHILD_DEADLINE - now for j in self.jobs.values()]
        for fd, ev in poller.poll(max(min(waits), 0.0) * 1000):
            obj = who[fd]
            if obj is srv:
                self._accept(srv)
            elif isinstance(obj, _Job):
                if obj.store in self.jobs:
                    self._read_job(obj)
            else:
                self._event(obj, ev)
        self._expire()
        self._reap()

    def _autorevive_pump(self) -> None:
        """Fork the tmux-death watcher (cct/autorevive.py) every `ar_every` s, one at a time.

        A child, never a thread: the watcher shells out to tmux and may revive agents for
        minutes, and the parent must stay a poll loop with no thread (that is what lets it fork).
        """
        if not self.ar_every:
            return
        if self.ar_pid:
            try:
                done, _ = os.waitpid(self.ar_pid, os.WNOHANG)
            except ChildProcessError:
                done = self.ar_pid
            if not done:
                return
            self.ar_pid = 0
        now = self.clock()
        if now < self.ar_next or self._threads() != 1:
            return
        self.ar_next = now + self.ar_every
        try:
            pid = self._fork()
        except OSError:
            return
        if pid:
            self.ar_pid = pid
            return
        code = 0
        try:
            if self.srv is not None:
                self.srv.close()
            for c in self.conns:
                c.sock.close()
            for j in self.jobs.values():
                os.close(j.rfd)
            run_autorevive(self.cct_dir)
        except BaseException:  # noqa: BLE001 — a watcher failure ends only this child
            code = 1
        self._exit(code)

    def _serve_poll(self, srv: socket.socket) -> None:
        srv.setblocking(False)
        self.srv = srv
        gc.freeze()  # the parent's heap is shared with every child: keep gc from dirtying its pages
        while not self.stale or any(c.out for c in self.conns):
            self._tick(srv)
            self._autorevive_pump()
        for j in list(self.jobs.values()):
            self._end_job(j, None)
        for c in list(self.conns):
            self._drop(c)
        for pid in self.reaping:  # every child was ended above (SIGKILL or already exiting)
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, 0)
        self.reaping.clear()

    def serve_forever(self, srv: socket.socket) -> int:
        """Serve until the sources change on disk; always unlinks the socket on the way out."""
        try:
            if self.fork:
                self._serve_poll(srv)
            while not self.stale:
                self.serve_one(srv)
                reap_children()
        finally:
            srv.close()
            with contextlib.suppress(OSError):
                os.unlink(self.path)
        return 0


def run_autorevive(cct_dir: str) -> None:
    """One watcher tick in this (forked) process, against the daemon's own CCT_DIR."""
    from cct import autorevive
    from cct.config import Config
    from cct.resolve import World

    cfg = Config.from_env({**os.environ, "CCT_DIR": cct_dir})
    autorevive.tick(cfg, World(cfg))


def reap_children() -> None:
    """Collect ssh masters that exited (M24i): the daemon is the one process that outlives them.

    Only if `cct.remote` was ever loaded here (a hop happened): a daemon that never touched ssh
    pays no import and has nothing to reap.
    """
    remote = sys.modules.get("cct.remote")
    if remote is not None:
        remote.reap_masters()


def autorevive_interval(env: dict[str, str]) -> float:
    """Seconds between watcher ticks (CCT_AUTOREVIVE_INTERVAL, default 5); 0 = off."""
    if env.get("CCT_AUTOREVIVE", "on").lower() == "off":
        return 0.0
    try:
        return max(0.0, float(env.get("CCT_AUTOREVIVE_INTERVAL") or 5.0))
    except ValueError:
        return 5.0


def main(argv: list[str], env: dict[str, str] | None = None) -> int:
    """`cct daemon [--ttl SECONDS]`: serve in the foreground (systemd supervises it)."""
    env = dict(os.environ if env is None else env)
    cct_dir = plain_cct_dir(env) or os.path.join(env.get("HOME", os.path.expanduser("~")), ".cct")
    ttl = float(env.get("CCT_DAEMON_TTL", "1.0"))
    explicit = "CCT_DAEMON_TTL" in env
    if argv[:1] == ["--ttl"] and len(argv) > 1:
        ttl, explicit = float(argv[1]), True
    privdirs.makedirs(cct_dir, 0o700)
    install_streams()
    srv = Server(
        cct_dir,
        ttl,
        max_rss_mb=float(env.get("CCT_DAEMON_MAX_RSS_MB", DEFAULT_MAX_RSS_MB)),
        fork=True,
        max_children=max(1, int(env.get("CCT_DAEMON_MAX_CHILDREN", MAX_CHILDREN))),
        verb_ttl=None if explicit else DEFAULT_VERB_TTL,
        autorevive=autorevive_interval(env),
    )
    return srv.serve_forever(srv.bind())
