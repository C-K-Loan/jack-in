"""Thin tmux wrapper honoring CCT_TMUX_SOCKET for an isolated test socket.

CCT_TMUX_SOCKET (tmux -L <name>) keeps tests on an isolated socket so they
never touch the user's real server (X-07). Control mode (tmux -C) lands with
the send/monitor port; spawn needs only these.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import glob
import hashlib
import os
import pwd
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any

from . import errlog, privdirs, tmuxscope
from .errors import EXIT_BLOCKED, CctError, failed
from .procutil import proc_start, system_run

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from .config import Config

__all__ = ["SEP", "Tmux", "await_typed", "pane_target", "sess_target", "shell_command"]


class _Sep(str):
    """The type of `SEP`: only this object separates tmux commands, never a text that is ';'."""

    __slots__ = ()


SEP = _Sep(";")  # between two commands of one `Tmux.run(...)`


# What tmux does not take for a session's name even after `=`: nothing, an id (`$0`, `@2`, `%3`),
# `session:window.pane`, and a client's tty (its session answers).
_NOT_A_NAME = re.compile(r"\Z|[$@%]|.*[:.]|/dev/|(?:pts/|ttys?)\d+\Z", re.DOTALL)
_CLIENT_NAME = re.compile(r"client-\d+\Z")  # a client with no tty; also a legal agent name
_NOWHERE = "not a session name\x01"  # tmux keeps no control character in a name: matches nothing


def is_literal(name: str) -> bool:
    """Would tmux take `name` as the name of a session, and as nothing else?"""
    return not _NOT_A_NAME.match(name)


def sess_target(name: str) -> str:
    """The `-t` of a command that takes a SESSION (has-session, set-environment, attach, ...).

    `=` makes the match exact. A bare name also matches a window of the caller's session, a session
    that merely STARTS with it, and a pattern: `-t alpha` with no `alpha` wrote to `alpha-dev`.
    A name tmux would still read as something else (`is_literal`) becomes a target that matches
    nothing: every command then answers "can't find session", as for any dead one.
    """
    return f"={name if is_literal(name) else _NOWHERE}"


def pane_target(name: str) -> str:
    """The `-t` of a command that takes a WINDOW or PANE (set-option, list-panes, send-keys, ...).

    The colon is part of it: without one, tmux reads `=name` as a window (or pane) name first.
    """
    return sess_target(name) + ":"


def _escape(arg: str) -> str:
    """One argv word as tmux must get it: a trailing `;` ends the command unless escaped."""
    return arg if isinstance(arg, _Sep) or not arg.endswith(";") else f"{arg[:-1]}\\;"


_SECRET_KEY_PARTS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "APIKEY",
    "_KEY",
    "CREDENTIAL",
    "BEARER",
    "COOKIE",
    "PRIVATE",
)
_SECRET_VALUE_PREFIXES = ("sk-", "ghp_", "gho_", "ghs_", "github_pat_", "xox", "AKIA", "eyJ")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_STALE_ENV_FILE_S = 600  # a launch-env file older than this was never sourced (the pane died)


# WHOSE TMUX SERVER MAY SAY WHO A PROCESS IS. Anyone can start a server and call a session on it
# whatever they like, and CCT_TMUX_SOCKET, TMUX, TMUX_TMPDIR, CCT_TMUX_BIN and PATH all choose which
# server (or which program) answers cct. So a session's name proves an identity only on this user's
# default server, or on the one cct recorded in the session's mapping when it spawned it.
PANE_FORMAT = "#{pane_tty}|#{pane_pid}|#{session_name}"
# what a write under someone's name reaches; a store with one of these elsewhere is not one store
_STORE_PATHS = (
    "map_dir",
    "journal_dir",
    "bus",
    "status_dir",
    "hb_dir",
    "task_dir",
    "inbox_dir",
    "inbox_items_dir",
    "outbox_dir",
    "pty_dir",
    "run_dir",
    "db_dir",
    "db_queue_dir",
    "fleet_report_dir",
    "projects_file",
)


_TMUX_BASE = "/tmp"  # noqa: S108 -- where tmux itself keeps sockets without TMUX_TMPDIR


def _socket_path(base: str, label: str) -> str:
    return os.path.realpath(os.path.join(base, f"tmux-{os.getuid()}", label))


def default_socket() -> str:
    """This user's own tmux server socket, whatever the environment says."""
    return _socket_path(_TMUX_BASE, "default")


def named_socket(cfg: Config) -> str:
    """The socket `Tmux(cfg)` talks to, as tmux itself works it out: a claim of the caller's."""
    env = cfg.process_env
    inherited = (env.get("TMUX") or "").split(",")[0]
    if inherited and not cfg.tmux_socket:
        return os.path.realpath(inherited)
    base = env.get("TMUX_TMPDIR") or ""
    base = base if os.path.isdir(base) else _TMUX_BASE
    return _socket_path(base, cfg.tmux_socket or "default")


def _account_store(cfg: Config) -> bool:
    """Is CCT_DIR this account's real `~/.cct` (by the password database, not $HOME)?"""
    home = pwd.getpwuid(os.getuid()).pw_dir
    return os.path.realpath(cfg.cct_dir) == os.path.realpath(os.path.join(home, ".cct"))


def store_vouches(cfg: Config) -> bool:
    """May this store's records say who a process is, and be told where an agent lives?

    CCT_DIR is the caller's choice too, and so is every folder in it. A made-up store is harmless
    while it is all one: whatever is written under a name lands in it. It is a forgery as soon as
    one part (or the database's primary) is the real one, so every part must be where CCT_DIR
    alone puts it. The account's own store may keep a part behind a link, and have a primary.
    """
    from .config import Config

    alone = Config.from_env({"HOME": cfg.home, "CCT_DIR": cfg.cct_dir, "CCT_PROFILE": os.devnull})
    parts = [os.path.abspath(getattr(cfg, p)) for p in _STORE_PATHS]
    if parts != [os.path.abspath(getattr(alone, p)) for p in _STORE_PATHS]:
        return False
    if _account_store(cfg):
        return True
    root = os.path.join(os.path.realpath(cfg.cct_dir), "")
    return not cfg.db_primary and all(os.path.realpath(p).startswith(root) for p in parts)


def trusted_socket(cfg: Config, m: dict[str, Any] | None) -> str:
    """The one server that can prove the session mapped as `m`; "" when none can."""
    recorded = str((m or {}).get("tmux_socket") or "")
    if recorded in ("", default_socket()):
        return default_socket()  # this user's own server needs nobody's word
    return recorded if store_vouches(cfg) else ""


def _ask(socket: str, *args: str) -> str | None:
    """What the server on `socket` prints, asked by the system's own tmux; None: no answer.

    "" is an answer: no server runs there. The timeout is fixed, because CCT_TMUX_TIMEOUT is the
    caller's and a question cut short must not read as "that session is not live".
    """
    try:
        r = system_run("tmux", "-u", "-S", socket, *args)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode == 0:
        return r.stdout
    err = r.stderr.lower()
    return "" if "no server running" in err or "no such file" in err else None


def live_elsewhere(cfg: Config, name: str, prev: dict[str, Any]) -> str:
    """The server that still runs mapped agent `name`, when `cfg` names another one; else "".

    No answer counts as live: a spawn on the wrong guess ends the real agent. A whole store that is
    not the account's says nothing about the user's default server, so that one is not asked.
    """
    recorded = str(prev.get("tmux_socket") or "")
    home = recorded or default_socket()
    if not prev or named_socket(cfg) == home:
        return ""
    if not recorded and store_vouches(cfg) and not _account_store(cfg):
        return ""
    live = _ask(home, "list-sessions", "-F", "#{session_name}")
    return home if live is None or name in live.splitlines() else ""


def spawn_socket(cfg: Config, name: str, prev: dict[str, Any]) -> str:
    """The `tmux_socket` a spawn of `name` records: "" for the default server.

    An agent that has a record keeps the server in it, unless the store is all one and the session
    is known not to live there any more: spawning its name on another server must not make that
    server its proof.
    """
    sock = named_socket(cfg)
    if prev and (not store_vouches(cfg) or live_elsewhere(cfg, name, prev)):
        return str(prev.get("tmux_socket") or "")
    return "" if sock == default_socket() else sock


def is_secret_env(key: str, value: str) -> bool:
    """True for an env var that must never ride argv (visible in `ps -ef` to any local user)."""
    k = key.upper()
    if any(p in k for p in _SECRET_KEY_PARTS) or value.startswith(_SECRET_VALUE_PREFIXES):
        return True
    from .payloadgate import TOKEN_SHAPES  # lazy: it loads http.server, only a spawn needs it

    return any(shape.search(value) for shape in TOKEN_SHAPES.values())


def _tq(text: str) -> str:
    """Quote one word for a tmux stdin command: double quotes, special characters escaped."""
    esc = text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    return '"' + esc.replace("\n", "\\n") + '"'  # a line break as tmux's own `\n` escape


def _unlink_quiet(path: str) -> None:
    """Remove `path` if it is set and present; never raises."""
    if path:
        with contextlib.suppress(OSError):
            os.unlink(path)


_INCARNATION = "#{session_id} #{pid} #{session_created}"
_FRAME_HEAD = "#{pane_dead}\t#{cursor_x},#{cursor_y}\t#{pane_pid}\t#{pane_current_path}"
_FRAME_SEP = "@@cct-frame-sep@@"  # never a leading "-": display-message would read a flag


@dataclasses.dataclass(frozen=True)
class Frame:
    """One instant of a pane (`Tmux.frame`): the reads a classify takes, from one tmux exec."""

    dead: bool
    cursor: tuple[int, int] | None
    scroll: str  # `capture-pane -S -N` (only when asked for), else ""
    plain: str  # the visible pane
    esc: str  # the visible pane with SGR escapes
    pid: str = ""  # #{pane_pid}: `inbound.detect` asks it of every live row
    path: str = ""  # #{pane_current_path}: ditto


def _parse_frame(head: str, scroll: str, plain: str, esc: str) -> Frame:
    """A `Frame` from the head line (pane_dead, a tab, then x,y) and the captures."""
    dead, _, rest = head.rstrip("\n").partition("\t")
    cur, _, rest = rest.partition("\t")
    pid, _, path = rest.partition("\t")  # the path is last: it may hold anything but a newline
    x, _, y = cur.partition(",")
    cursor = (int(x), int(y)) if x.isdigit() and y.isdigit() else None
    return Frame(
        dead=dead == "1", cursor=cursor, scroll=scroll, plain=plain, esc=esc, pid=pid, path=path
    )


# One `tmux new-session` at a time per host, with a short pause between two of them. On 2026-12-08
# four concurrent spawns hit one tmux server together and the server segfaulted (all panes on it
# died). Creating a session is rare and takes milliseconds, so serializing it costs nothing a human
# sees; the pause lets the server finish the previous session's setup before the next arrives.
SPAWN_GAP_S = 0.25
SPAWN_LOCK_NOTE_S = 10.0  # a waiter says so on stderr this often
SPAWN_LOCK_POLL_S = 0.01
# A holder in another pid namespace (a sandboxed agent) cannot be looked up from here. Its record
# counts as live this long: more than any bounded spawn takes, so only a killed one gets there.
FOREIGN_HOLDER_S = 120.0


def _pid_ns() -> str:
    """This process's pid namespace id, '' where the kernel has none (macOS)."""
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return ""


def _holder_record() -> str:
    """This process as a holder record: `<pid> <start ticks> <pid namespace> <epoch>`."""
    pid = os.getpid()
    return f"{pid} {proc_start(pid) or '-'} {_pid_ns() or '-'} {time.time():.0f}"


def _holder_alive(rec: str) -> bool:
    """Is the process a holder record (`_holder_record`) names still that process?

    Pid AND start ticks: a recycled pid is a different process. Unparseable = nobody (dead). A
    pid of another namespace means nothing here, so such a record is judged by its age.
    """
    parts = rec.split()
    try:
        pid = int(parts[0])
        if len(parts) > 3 and parts[2] != (_pid_ns() or "-"):
            return time.time() - float(parts[3]) < FOREIGN_HOLDER_S
        if pid <= 0:  # kill(0) and kill(-1) address groups: never a holder
            return False
        os.kill(pid, 0)
    except (IndexError, ValueError, ProcessLookupError):
        return False
    except OSError:
        pass  # EPERM: it exists; identity decides below
    now = proc_start(pid)
    return not (len(parts) > 1 and now) or parts[1] in (now, "-")


def _read_holder(rec_path: str) -> str | None:
    try:
        with open(rec_path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _claim(rec_path: str, me: str) -> bool:
    """Create the holder record whole and atomically (link fails if one exists): lock is ours."""
    tmp = f"{rec_path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(me)
        os.link(tmp, rec_path)
    except FileExistsError:
        return False
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    return True


def _take_over(rec_path: str, seen: str, alive: Callable[[str], bool]) -> bool:
    """Remove the dead holder's record `seen`, True for exactly one of any number of waiters.

    Under a short flock (it dies with its process): re-read, and only a record that is still the
    same dead one goes. A waiter that lost the race finds the winner's live record and stands down.
    """
    with open(rec_path + ".takeover", "a", encoding="utf-8") as mutex:
        try:
            fcntl.flock(mutex, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        if _read_holder(rec_path) != seen or alive(seen):
            return False
        with contextlib.suppress(FileNotFoundError):
            os.unlink(rec_path)
        return True


def acquire_spawn_lock(
    rec_path: str,
    wait_s: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    alive: Callable[[str], bool] = _holder_alive,
    say: Callable[[str], None] = lambda m: print(m, file=sys.stderr),
) -> str:
    """Own the spawn lock `rec_path` and return our record, or raise: NEVER back without it.

    The lock is a holder record (pid + start ticks) created atomically. A live holder is waited
    for up to `wait_s` (0 = one try), with a line on stderr every SPAWN_LOCK_NOTE_S; a DEAD one
    (not running, or its pid reused) is taken over; at the bound a live holder is a refusal.
    """
    start = clock()
    next_note = start + SPAWN_LOCK_NOTE_S
    while True:
        me = _holder_record()  # fresh each try: its epoch is when the lock was taken
        if _claim(rec_path, me):
            return me
        seen = _read_holder(rec_path)
        if seen is None:
            continue  # released between the claim and the read: claim again
        pid = (seen.split() or ["?"])[0]
        if not alive(seen):
            if _take_over(rec_path, seen, alive):
                say(f"cct: spawn lock holder (pid {pid}) is gone; taking over")
            continue
        now = clock()
        if now - start >= wait_s:
            raise CctError(
                f"cct: the tmux spawn lock {rec_path} is held by live pid {pid} "
                f"(waited {now - start:.0f}s); not spawning without it. Raise "
                f"CCT_TMUX_SPAWN_LOCK_WAIT or stop pid {pid}",
                EXIT_BLOCKED,
            )
        if now >= next_note:
            say(f"cct: waiting for spawn lock (held by pid {pid}, {now - start:.0f}s)")
            next_note = now + SPAWN_LOCK_NOTE_S
        sleep(SPAWN_LOCK_POLL_S)


class Tmux:
    """Thin tmux CLI wrapper bound to a Config (socket-aware)."""

    @contextlib.contextmanager
    def _spawn_serialized(self) -> Iterator[None]:
        """Hold every spawn lock of this tmux server (`_spawn_locks`), always in the same order."""
        with contextlib.ExitStack() as held:
            for path in self._spawn_locks():
                held.enter_context(self._spawn_lock(path))
            yield

    def _spawn_locks(self) -> list[str]:
        """`<CCT_DIR>/tmux-spawn.lock`, then the one keyed by the SERVER in $XDG_RUNTIME_DIR/cct.

        The server belongs to the user and the socket, so two profiles with their own CCT_DIR can
        spawn on one server. The first lock stays for a caller with no runtime dir (cron).
        """
        locks = [os.path.join(self.cfg.cct_dir, "tmux-spawn.lock")]
        runtime = self.cfg.env.get("XDG_RUNTIME_DIR")
        if runtime and os.path.isdir(runtime):
            key = hashlib.sha256(self._socket_path().encode()).hexdigest()[:16]
            locks.append(os.path.join(runtime, "cct", f"tmux-spawn-{key}.lock"))
        return locks

    def _socket_path(self) -> str:
        """The server's socket as tmux finds it: -L, else the caller's $TMUX, else the default."""
        env = self.cfg.process_env
        inherited = env.get("TMUX", "").split(",")[0]
        if inherited and not self.cfg.tmux_socket:
            return os.path.realpath(inherited)
        base = env.get("TMUX_TMPDIR") or "/tmp"  # noqa: S108 -- tmux's own default, only hashed
        sock = os.path.join(base, f"tmux-{os.getuid()}", self.cfg.tmux_socket or "default")
        return os.path.realpath(sock)

    @contextlib.contextmanager
    def _spawn_lock(self, path: str) -> Iterator[None]:
        """Hold the spawn lock `<path>.holder`, SPAWN_GAP_S after its last holder.

        `path` itself is only the gap stamp (its mtime = the last spawn's end).
        """
        rec = path + ".holder"
        try:
            privdirs.makedirs(os.path.dirname(path))
            fh = open(path, "a+")  # noqa: SIM115 -- held across the yield
        except OSError:
            yield  # no place for the lock at all (read-only CCT_DIR): beats not spawning
            return
        me = ""
        try:
            with contextlib.suppress(OSError):  # a full disk: as above, beats not spawning
                me = acquire_spawn_lock(rec, self.cfg.spawn_lock_wait)
            wait = SPAWN_GAP_S - (time.time() - os.fstat(fh.fileno()).st_mtime)
            if 0 < wait <= SPAWN_GAP_S:  # a stamp in the future (clock jump) never sleeps long
                time.sleep(wait)
            yield
        finally:
            if me:
                with contextlib.suppress(OSError):
                    os.utime(fh.fileno())  # the spawn's end is the next spawn's gap start
                if _read_holder(rec) == me:  # not one that took over from us
                    _unlink_quiet(rec)
            fh.close()

    def __init__(self, cfg: Config) -> None:
        """Bind to cfg and precompute the socket-aware tmux base argv."""
        self.cfg = cfg
        self.base = [cfg.tmux_bin]
        if cfg.tmux_socket:
            self.base += ["-L", cfg.tmux_socket]
        self._hyperlinks_ok: bool | None = None  # tmux >= 3.4, asked once per Tmux

    def run(
        self,
        *args: str,
        check: bool = False,
        stdin: str | None = None,
        wrap: list[str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a tmux subcommand, surfacing failures as CctError (never a traceback).

        BOUNDED. This is the choke point for every tmux call cct makes, and it had no timeout:
        a wedged tmux server (one stuck on a full pty, a client in a hung hook, a socket whose
        server is mid-crash) made every `cct` command hang forever, the detached titler loop
        with them, and the dashboard's poller behind that. tmux commands answer in milliseconds;
        CCT_TMUX_TIMEOUT (default 30 s) is a ceiling no healthy server approaches, and 0
        disables it. A timeout is reported as a FAILED (rc 3) refusal naming the subcommand,
        the same class a tmux error already lands in, so callers need no new arm.

        `stdin` feeds the subcommand's stdin (`load-buffer -`): the one way a body of any size
        reaches tmux, and the one that keeps it out of the process table. `wrap` is an argv put
        in front of tmux (the server-start scope, `tmuxscope.start_prefix`).

        Two commands in one call are separated by `SEP`; any other `;` at the end of a word is
        text and is escaped here, or tmux would end the command there and drop it.
        """
        timeout = self.cfg.tmux_timeout or None
        try:
            return subprocess.run(
                [*(wrap or []), *self.base, *map(_escape, args)],
                capture_output=True,
                text=True,
                check=check,
                env=self.cfg.child_env(),
                timeout=timeout,
                input=stdin,
            )
        except FileNotFoundError:
            raise failed(
                "cct: tmux not found on PATH — install tmux >= 3.2 (apt/brew install tmux)"
            ) from None
        except subprocess.TimeoutExpired:
            sock = f" -L {self.cfg.tmux_socket}" if self.cfg.tmux_socket else ""
            raise failed(
                f"cct: tmux {args[0] if args else ''} did not answer within {timeout:g}s — the "
                f"tmux server looks wedged (check `tmux{sock} info`); raise CCT_TMUX_TIMEOUT "
                f"if it is merely slow"
            ) from None
        except subprocess.SubprocessError as e:
            raise failed(f"cct: tmux {args[0] if args else ''} failed: {e}") from None

    def trusted_panes(self, name: str) -> str:
        """`PANE_FORMAT` lines of session `name` from the server that may prove it; "" if none.

        "" too when this Tmux talks to another server: the caller is then not where `name` lives.
        """
        from . import mapping

        try:
            trusted = trusted_socket(self.cfg, mapping.load_listing(self.cfg, name))
        except CctError:
            return ""  # an unreadable record vouches for nobody
        if named_socket(self.cfg) != trusted:
            return ""
        rows = (_ask(trusted, "list-panes", "-a", "-F", PANE_FORMAT) or "").splitlines()
        return "\n".join(r for r in rows if r.split("|")[2:] == [name])

    def has_session(self, name: str) -> bool:
        """Return True if a live tmux session with this name exists."""
        if self.run("has-session", "-t", sess_target(name)).returncode != 0:
            return False
        # tmux also finds the session of the CLIENT called so
        return not _CLIENT_NAME.match(name) or name in self.list_session_names()

    def session_created(self, name: str) -> float | None:
        """When the live session `name` came up (epoch seconds); None when tmux does not say."""
        r = self.run("display-message", "-p", "-t", pane_target(name), "#{session_created}")
        try:
            return float(r.stdout) if r.returncode == 0 else None
        except ValueError:
            return None

    def list_session_names(self) -> list[str]:
        """List the names of all live tmux sessions."""
        r = self.run("list-sessions", "-F", "#{session_name}")
        if r.returncode != 0:
            return []
        return [ln for ln in r.stdout.splitlines() if ln]

    def unreadable(self) -> str:
        """Tmux's own text when the server cannot be ASKED (no permission), '' otherwise.

        `list_session_names` answers [] for any error; no server at all is the ordinary one.
        """
        r = self.run("list-sessions", "-F", "#{session_name}")
        text = r.stderr.strip()
        none = ("no server running", "No such file or directory", "Connection refused")
        return "" if r.returncode == 0 or any(t in text for t in none) else text

    def server_info(self) -> tuple[int, float] | None:
        """(pid, start epoch) of the tmux server, or None when no server answers."""
        r = self.run("display-message", "-p", "#{pid} #{start_time}")
        try:
            pid, start = r.stdout.split()
            return int(pid), float(start)
        except ValueError:  # no server (rc != 0, empty stdout) or an unreadable answer
            return None

    def new_session_detached(
        self,
        name: str,
        cwd: str,
        shell_cmd: str,
        env_pass: dict[str, str] | None = None,
    ) -> None:
        """Create a detached session, raising CctError on failure."""
        args = ["new-session", "-d", "-s", name, "-c", cwd]
        secrets = {k: v for k, v in (env_pass or {}).items() if is_secret_env(k, v)}
        for k, v in (env_pass or {}).items():
            if k not in secrets:
                args += ["-e", f"{k}={v}"]  # per-session env (tmux >=3.2)
        secret_file = ""
        if secrets:
            # SECURITY: a secret on argv sits in `ps -ef` (the tmux server keeps the first
            # session's argv for life). It rides a 0600 file the pane's own shell sources and
            # unlinks as its first act, then the session env via stdin (below).
            secret_file = self._write_secret_file(secrets)
            q = shlex.quote(secret_file)
            shell_cmd = f". {q}; rm -f {q}; {shell_cmd}"
        args.append(shell_cmd)
        with self._spawn_serialized():
            try:
                # The server-start wrap, both halves: the cgroup scope (tmuxscope), then
                # PR_SET_NO_NEW_PRIVS so the server this call may fork cannot write the
                # per-pane utmp/wtmp login records (CCT_TMUX_NO_NEW_PRIVS, 2026-12-20 P1).
                scope = tmuxscope.start_prefix(self.cfg, self)
                nnp = tmuxscope.no_new_privs_prefix(self.cfg)
                wrap = [*scope, *nnp]
                r = self.run(*args, wrap=wrap) if wrap else self.run(*args)
            except BaseException:
                _unlink_quiet(secret_file)
                raise
            if r.returncode != 0:
                _unlink_quiet(secret_file)
                raise failed(
                    f"cct: tmux new-session for '{name}' failed: "
                    f"{r.stderr.strip()} — the mapping is already on disk, "
                    f"so `cct {name}` retries safely"
                )
            for k, v in secrets.items():  # a respawn-pane child inherits the SESSION env
                self.set_session_env(name, k, v)
            self.apply_titles()
            self.apply_hyperlinks()

    def apply_hyperlinks(self) -> None:
        """Let OSC 8 links (Claude's markdown links) through tmux to the outer terminal.

        tmux drops OSC 8 unless the `hyperlinks` terminal feature is on (tmux >= 3.4). It is a
        SERVER option, so it is set on cct's own server only, appended (`-as`, never replacing a
        user's own terminal-features) and only once (a repeat spawn finds it and does nothing).
        An older tmux is skipped with one log line; a failure never fails a spawn.
        """
        if self._hyperlinks_ok is None:
            ver = ""
            with contextlib.suppress(CctError):
                ver = self.run("-V").stdout
            m = re.search(r"(\d+)\.(\d+)", ver)
            self._hyperlinks_ok = m is not None and (int(m[1]), int(m[2])) >= (3, 4)
            if not self._hyperlinks_ok:
                errlog.note(
                    self.cfg,
                    "tmux",
                    "no OSC 8 links",
                    "tmux older than 3.4: hyperlinks feature skipped",
                )
        if not self._hyperlinks_ok:
            return
        with contextlib.suppress(CctError):
            cur = self.run("show-options", "-s", "terminal-features")
            if "*:hyperlinks" not in cur.stdout:
                self.run("set-option", "-as", "terminal-features", ",*:hyperlinks")

    def apply_titles(self) -> None:
        """Make window titles durable: `set-titles on` + `set-titles-string "cct: #S"`.

        Run after every session cct creates, which is the moment a tmux server it owns exists
        (a server dies with its last session, so a restarted server has lost every global option).
        Two global options, one call, idempotent; a failure never fails a spawn. CCT_TMUX_TITLE
        overrides the string, and SET-but-empty leaves tmux alone (a user's own titles config).
        """
        title = self.cfg.env.get("CCT_TMUX_TITLE")
        title = "cct: #S" if title is None else title
        if not title:
            return
        with contextlib.suppress(CctError):
            self.run(
                "set-option",
                "-g",
                "set-titles",
                "on",
                SEP,
                "set-option",
                "-g",
                "set-titles-string",
                title,
            )

    def _write_secret_file(self, secrets: dict[str, str]) -> str:
        """Write `export K='v'` lines to a fresh 0600 file in a 0700 dir; return its path.

        A key is a shell word the pane SOURCES, so a name that is not an identifier is refused
        (it would run as code). The dir is forced to 0700 even if it pre-existed looser, and a
        file a dead pane never sourced (older than `_STALE_ENV_FILE_S`) is swept.
        """
        for k in secrets:
            if not _ENV_NAME.match(k):
                raise failed(f"cct: refusing to launch with env var name {k!r}: not an identifier")
        base = os.path.join(self.cfg.cct_dir, "launch-env")
        privdirs.makedirs(base, 0o700)
        os.chmod(base, 0o700)
        cutoff = time.time() - _STALE_ENV_FILE_S
        for old in glob.glob(os.path.join(base, "env-*")):
            with contextlib.suppress(OSError):
                if os.stat(old).st_mtime < cutoff:
                    os.unlink(old)
        fd, path = tempfile.mkstemp(prefix="env-", dir=base)  # mkstemp creates it 0600
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for k, v in secrets.items():
                fh.write(f"export {k}={shlex.quote(v)}\n")
        return path

    def set_session_env(self, name: str, key: str, value: str | None) -> None:
        """Set (or, with value=None, unset) a var in ONE session's environment.

        Session-scoped `set-environment -t`, never `-g`: a respawn-pane picks it up, and
        the value never rides the visible command string (#40's switch-path transport).
        """
        if value is None:
            self.run("set-environment", "-t", sess_target(name), "-u", key)
        elif is_secret_env(key, value):
            if not _ENV_NAME.match(key):
                raise failed(f"cct: refusing to set env var name {key!r}: not an identifier")
            # a secret never rides argv (`ps -ef`): tmux reads the command from stdin
            to = _tq(sess_target(name))
            self.run("source-file", "-", stdin=f"set-environment -t {to} {key} {_tq(value)}\n")
        else:
            self.run("set-environment", "-t", sess_target(name), key, value)

    def respawn_pane(self, name: str, shell_cmd: str, cwd: str = "") -> None:
        """Reload the session's pane IN PLACE with a new command (-k kills the old).

        Keeps session/window/pane identity and session options, so an ATTACHED client stays
        attached (unlike kill-session). `cwd` pins the new process's working directory.
        """
        args = ["respawn-pane", "-k"]
        if cwd:
            args += ["-c", cwd]
        args += ["-t", pane_target(name), shell_cmd]
        r = self.run(*args)
        if r.returncode != 0:
            raise failed(f"cct: tmux respawn-pane for '{name}' failed: {r.stderr.strip()}")

    def set_option(self, name: str, opt: str, val: str) -> None:
        """Set a session option; nothing is written when that very session is gone."""
        self.run("set-option", "-t", pane_target(name), opt, val)

    def set_options(self, name: str, pairs: Sequence[tuple[str, str]]) -> None:
        """Set several session options in ONE tmux call (`set-option ... ; set-option ...`).

        A spawn set four of them one process at a time: three extra fork+execs on the path to
        ready.
        """
        args: list[str] = []
        for o, v in pairs:
            if args:
                args.append(SEP)
            args += ["set-option", "-t", pane_target(name), o, v]
        if args:
            self.run(*args)

    def kill_session(self, name: str) -> bool:
        """Kill the named session; return True on success.

        The marker tells the monitor's pane-gone sweep this exit was deliberate (cct/panegone.py).
        """
        from . import panegone  # local: panegone imports config types only

        panegone.expect(self.cfg, name)
        return self.run("kill-session", "-t", sess_target(name)).returncode == 0

    def capture_pane(self, name: str, scrollback: int | None = None) -> str:
        """Capture the pane text (optionally with scrollback); '' on failure."""
        args = ["capture-pane", "-t", pane_target(name), "-p"]
        if scrollback:
            args += ["-S", str(-abs(scrollback))]
        r = self.run(*args)
        return r.stdout if r.returncode == 0 else ""

    def send_literal(self, name: str, text: str) -> bool:
        """Send literal text to the session's active pane; True iff tmux accepted it.

        THE `--` TERMINATOR IS LOAD-BEARING: without it tmux parses a payload starting with
        `-` as options, exits 1 and types NOTHING (measured: `-l '--x'` rc 1, `-l -- '--x'`
        rc 0). A brief can start with a dash. The outcome is RETURNED, as for send_enter:
        a silently dropped rc turned a refused keystroke into a lost brief, because the
        caller had already unlinked the brief file.
        """
        return self.run("send-keys", "-t", pane_target(name), "-l", "--", text).returncode == 0

    def send_enter(self, name: str) -> bool:
        """Send an Enter keypress to the session's active pane; True iff tmux accepted it.

        Enter is the keystroke that delivers. When tmux refuses it (pane gone, target
        vanished between paste and submit) the message sits typed-but-unsubmitted, and a
        caller that ignores the rc reports a false rc 0. The send path checks it;
        best-effort callers (dialog answers, the nudge) may still ignore it.
        """
        return self.run("send-keys", "-t", pane_target(name), "Enter").returncode == 0

    def send_key(self, name: str, key: str) -> bool:
        """Send ONE NAMED key (Down, Up, Escape) to the session's active pane; True iff accepted.

        Named, never literal: `send_literal` would type the word "Down". The rc is returned
        because a refused navigation key leaves the selection where it was, and a caller
        assuming it moved would confirm the WRONG row.
        """
        return self.run("send-keys", "-t", pane_target(name), key).returncode == 0

    def incarnation(self, name: str) -> str:
        """Session `name` as `<id> <server pid> <created>`, '' when it is not there.

        The id survives a rename; the pid and the time tell a new server's `$3` from the old one.
        """
        return self.display(name, _INCARNATION)

    def same_session(self, incarnation: str) -> bool:
        """Is the session `incarnation()` described still alive, under whatever name?"""
        if not incarnation:
            return False
        sid = incarnation.split(maxsplit=1)[0]
        r = self.run("display-message", "-p", "-t", sid + ":", _INCARNATION)
        return r.returncode == 0 and r.stdout.strip() == incarnation

    def display(self, name: str, fmt: str) -> str:
        """Return a display-message format expansion, stripped; '' on failure."""
        r = self.run("display-message", "-p", "-t", pane_target(name), fmt)
        return r.stdout.strip() if r.returncode == 0 else ""

    def capture_pane_esc(self, name: str) -> str:
        """Capture the pane WITH SGR escapes (`capture-pane -e`); '' on failure.

        #15: dimness is only visible in the escapes. A separate method so every other
        consumer keeps plain text.
        """
        r = self.run("capture-pane", "-t", pane_target(name), "-p", "-e")
        return r.stdout if r.returncode == 0 else ""

    def cursor(self, name: str) -> tuple[int, int] | None:
        """(cursor_x, cursor_y) of the pane, or None when it cannot be read.

        #15: the cursor tells a painted placeholder from typed input. claude renders its
        hints in the input row with the cursor still at the start; typed text moves it.
        Both render dim, so the escapes alone cannot decide it.
        """
        v = self.display(name, "#{cursor_x},#{cursor_y}")
        x, _, y = v.partition(",")
        if x.isdigit() and y.isdigit():
            return int(x), int(y)
        return None

    def pane_dead(self, name: str) -> bool:
        """#112: the session's pane holds a DEAD process (`remain-on-exit` kept it on screen).

        A pty-host face that crashed (and is being respawned by its holder) or a respawn storm
        the holder gave up on both leave the pane like this. Its screen still shows the last
        prompt, so a classify that read only the text would call it idle.
        """
        return self.display(name, "#{pane_dead}") == "1"

    def frame(self, name: str, scrollback: int | None = None) -> Frame | None:
        """Everything one classify of a pane asks of tmux, in ONE tmux exec (finding 4).

        A classify read `pane_dead`, `cursor`, `capture-pane`, `capture-pane -e` (and, on the
        send path, `capture-pane -S -N` and a `has-session`) as 5-6 separate spawns, every tick
        of every waiting `cct send` and every row of `cct top`. tmux runs a `;`-separated list
        in one invocation, so the same reads ride one process; each answer is cut apart on a
        separator line printed by tmux itself. All of them are taken in one command list, so
        they describe ONE instant of the pane, which is what the callers assumed anyway.

        None when tmux refused (the session is gone, the server is down) or the output did not
        split into the expected parts: the caller then falls back to the individual reads, whose
        errors it already handles. `scrollback` adds the `-S -N` capture the send path reads.
        """
        t = pane_target(name)
        cmd = ["display-message", "-p", "-t", t, _FRAME_HEAD]
        reads = [["capture-pane", "-t", t, "-p"], ["capture-pane", "-t", t, "-p", "-e"]]
        if scrollback:
            reads.insert(0, ["capture-pane", "-t", t, "-p", "-S", str(-abs(scrollback))])
        for r in reads:
            cmd += [SEP, "display-message", "-p", _FRAME_SEP, SEP, *r]
        res = self.run(*cmd)
        if res.returncode != 0:
            return None
        parts = res.stdout.split(_FRAME_SEP + "\n")
        if len(parts) != len(reads) + 1:
            return None
        return _parse_frame(parts[0], parts[1] if scrollback else "", parts[-2], parts[-1])

    def frames(self, names: list[str]) -> dict[str, Frame] | None:
        """`frame()` for MANY panes in ONE tmux exec (a `cct top` snapshot: 1 spawn, not 1 per row).

        All-or-nothing: tmux aborts a `;` list at its first error, so one session that vanished
        between the listing and this call fails the whole batch. None then tells the caller to
        take each pane's own `frame()`, which isolates the dead one. Same separators and the
        same visible/SGR reads as `frame()`, so a batched frame equals a single one.
        """
        if not names:
            return {}
        cmd: list[str] = []
        for name in names:
            t = pane_target(name)
            if cmd:
                cmd.append(SEP)
            cmd += ["display-message", "-p", _FRAME_SEP, SEP]
            cmd += ["display-message", "-p", "-t", t, _FRAME_HEAD, SEP]
            cmd += ["display-message", "-p", _FRAME_SEP, SEP, "capture-pane", "-t", t, "-p", SEP]
            cmd += ["display-message", "-p", _FRAME_SEP, SEP, "capture-pane", "-t", t, "-p", "-e"]
        res = self.run(*cmd)
        if res.returncode != 0:
            return None
        parts = res.stdout.split(_FRAME_SEP + "\n")
        if len(parts) != 3 * len(names) + 1 or parts[0]:
            return None
        out: dict[str, Frame] = {}
        for i, name in enumerate(names):
            head, plain, esc = parts[1 + 3 * i : 4 + 3 * i]
            out[name] = _parse_frame(head, "", plain, esc)
        return out

    def is_attached(self, name: str) -> bool:
        """RP-11: a session with an attached client (a human is looking at it)."""
        v = self.display(name, "#{session_attached}")
        return v.isdigit() and int(v) > 0

    def has_human_client(self, name: str, *, unsure: bool = False) -> bool:
        """HTY R1: a NON-control client is attached (a human at a terminal).

        Control-mode clients (-C) are machinery: cct's own send transport attaches one for
        every control-transport send, so counting it would deadlock R1 against ourselves.
        is_attached stays any-client (conservative for the reaper's RP-11).
        `unsure`: the answer when tmux cannot list the clients (a caller about to press keys
        into a dialog passes True).
        """
        r = self.run("list-clients", "-t", sess_target(name), "-F", "#{client_control_mode}")
        if r.returncode != 0:
            return unsure
        return any(v.strip() == "0" for v in r.stdout.splitlines())

    def detach_humans(self, name: str) -> int:
        """Detach every NON-control client of the session (a human's terminal); how many.

        cct's own control-mode clients are machinery and stay. Used by `cct move --force` so an
        attached pane does not block the move: the human is detached, never the agent killed
        for them. The session itself is untouched.
        """
        r = self.run(
            "list-clients", "-t", sess_target(name), "-F", "#{client_control_mode} #{client_name}"
        )
        if r.returncode != 0:
            return 0
        n = 0
        for line in r.stdout.splitlines():
            flag, _, client = line.partition(" ")
            if (
                flag.strip() == "0"
                and client
                and self.run("detach-client", "-t", client).returncode == 0
            ):
                n += 1
        return n

    def window_activity(self, name: str) -> int | None:
        """Epoch of the pane's last redraw, or None.

        tmux #{window_activity} — the idle-age source for the reaper.
        """
        v = self.display(name, "#{window_activity}")
        return int(v) if v.isdigit() else None

    def rename_session(self, old: str, new: str) -> bool:
        """Rename a session; return True on success."""
        return self.run("rename-session", "-t", sess_target(old), new).returncode == 0

    def attach(self, name: str) -> None:
        """Attach interactively. Returns after a clean detach; a non-zero outcome exits.

        A tty attach survives the pane or server dying (cct/reattach.py waits and reattaches;
        Ctrl-C exits 130, a give-up exits 3); no tty, or CCT_RECONNECT_WAIT=0, is the plain
        `exec_attach`, which never returns.
        """
        from . import reattach

        rc = reattach.attach(self, name)
        if rc:
            sys.exit(rc)

    def exec_attach(self, name: str) -> None:
        """Replace this process with tmux attach.

        attach auto-starts a server on a dead socket, so the key on means the same
        setpriv --no-new-privs prefix as a spawn (review #1354 r1): a stray attach must
        not strand a non-NNP server that later spawns reuse.
        """
        nnp = tmuxscope.no_new_privs_prefix(self.cfg)
        argv = [*nnp, *self.base, "attach", "-t", sess_target(name)]
        os.execvp(argv[0], argv)  # noqa: S606


def shell_command(
    argv: list[str],
    env_prefix: dict[str, str] | None = None,
    unset: tuple[str, ...] = (),
) -> str:
    """Quote argv (plus an optional {VAR: val} prefix) into a tmux command string.

    Everything is shlex-quoted: message bodies are never shell-evaluated by `tmux
    new-session`. `unset` (#40 TMUX-GLOBAL IMMUNITY) strips named vars via `env -u`, so a
    var cct is not setting for this launch cannot survive from the tmux server's global
    environment. Removing a var is not a secret, so it may ride the visible command string;
    VALUES never do.
    """
    parts = []
    if unset:
        parts += ["env", *[f"-u{shlex.quote(k)}" for k in unset]]
    for k, v in (env_prefix or {}).items():
        parts.append(f"{k}={shlex.quote(v)}")
    parts += [shlex.quote(a) for a in argv]
    return " ".join(parts)


def await_typed(
    tmux: Tmux,
    name: str,
    text: str,
    *,
    budget: float = 0.3,
    floor: float = 0.05,
    step: float = 0.02,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Wait until `text` shows in the pane, at most `budget` seconds, then `floor` more.

    HERDR-SPEED: the fixed 0.3 s between typing a slash command and its Enter was held UNDER the
    injection lock, so a send landing right after a spawn waited the whole of it (measured: a
    first send straight after ready cost ~250 ms more than one after the titler finished). Once
    the line is visible the TUI has ingested the keystrokes and the Enter that follows is ordered
    behind them, so the wait ends then. Never LONGER than the old fixed sleep: when the text does
    not show (slow TUI, a repaint that wraps it, an unreadable pane) the full `budget` elapses
    exactly as the fixed sleep did.
    """
    want = "".join(text.split())
    start = clock()
    while clock() - start < budget:
        try:
            pane = tmux.capture_pane(name)
        except CctError:
            break  # unreadable: keep the whole fixed wait
        if want in "".join(pane.split()):
            sleep(min(floor, max(0.0, budget - (clock() - start))))
            return
        sleep(step)
    rest = budget - (clock() - start)
    if rest > 0:
        sleep(rest)
