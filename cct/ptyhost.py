"""cct pty-host — cct owns the engine's PTY (#112, the first unit of epic #27).

Every delivery cct made until the IPC socket was KEYSTROKES into a tmux pane (`send-keys`,
`paste-buffer`) and every observation a SCRAPE of it (`capture-pane`). The engine's own
terminal belonged to tmux; cct drove it second-hand, and the #99 class (lost sends, injection
races, contested input lines) lived in that gap. This module puts a cct process between tmux
and the engine so that the engine's input and output pass through cct byte for byte.

THREE PROCESSES, TWO PTYS, ONE PEN (DESIGN.md §1):

    tmux pane pty ── stdin/stdout ──▶ FACE  (this pane's process: `cct pty-host …`)
                                       │ master dup (SCM_RIGHTS)        ▲ control socket
                                       ▼                                 │ <pty_dir>/<ident>.sock
                        inner pty master ◀── held by ── HOLDER  (cct/ptyholder.py, setsid,
                                       │                 the engine's PARENT; attach socket
                                       ▼                 <pty_dir>/<ident>.holder)
                        inner pty slave ── controlling tty of ──▶ ENGINE (claude/codex/dummy)

* The FACE proxies the pane to the inner pty (raw outer tty, SIGWINCH mirrored, two bounded
  lanes so nothing is dropped and nothing deadlocks), serves the control socket (`inject`,
  `probe`, `status`, `hello`), observes the echo of what it injects, tracks what a human has
  typed and not yet submitted, and scans OSC sequences for HINTS. It is the complex part.
* The HOLDER is deliberately dumb: it creates the inner pty, forks the engine (so it alone gets
  the exit status), keeps the master open for life, hands a dup to ONE attached face at a time,
  drains into a bounded buffer while nobody is attached, respawns a dead face through tmux
  (`remain-on-exit` keeps the pane), and shuts the engine down when the pane is gone.

THE CRASH STORY (DESIGN.md §2, measured before this was written): the engine lives exactly as
long as SOME process holds the inner master, and there are always two — so a face crash leaves
the engine (same pid) alive under the holder and the respawned face resumes I/O, a holder crash
leaves it alive under the face's dup (status lost, said out loud), and only both dying at once
kills it, which is today's baseline. A `--launch` token refuses a face from a DIFFERENT launch
(an in-place `switch` respawned the pane): the holder treats that as superseded and shuts down
rather than attaching the new face to the old engine.

A RECEIPT IS NOT A TURN. `inject` returns evidence (bytes the kernel accepted, whether the TUI
echoed them) and nothing more; the rc ladder is decided by the transcript exactly as before
(DESIGN.md §5). OSC 7501 / title captures are HINTS (`hints` in every reply) and no cct verdict
reads them (§7: the herdr lesson — a self-reported status is anyone's say-so).

Identity is the process, as for `cct mcp`: AF_UNIX only, dir 0700, sockets 0600, SO_PEERCRED
uid check where the platform has it, and the client cross-checks the answering pid against the
target pane's process tree. No port is ever opened.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import select
import shlex
import signal
import socket
import stat
import struct
import subprocess
import termios
import time
import tty
from typing import TYPE_CHECKING, Any

from . import engines
from .errors import EXIT_FAILED, CctError, failed, usage
from .jsonio import read_json, write_json_atomic
from .ptyholder import (  # the holder lives in its own stdlib-only module (see its docstring)
    DRAIN_KEEP,
    FACE_REAP_GRACE,
    HANDOFF_WAIT,  # noqa: F401 -- re-exported (tests name it here)
    REQ_MAX,
    RESPAWN_MAX,
    RESPAWN_WINDOW,
    Holder,
    _alive,
    _bind,
    _check_ident,
    _file_id,
    _peer_ok,
    _proc_start,
    _read_line,
    _recv_request,  # noqa: F401 -- re-exported: tests name it here
    _send_json,
    _set_winsize,
    _termios_from_json,
    boot_argv,
    ensure_dir,
    exited_path,
    holder_path,
    modes_path,
    record_path,
    tmux_bin,
    writer_alive,
)
from .version import entry_argv, entry_path

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = [
    "DRAIN_KEEP",
    "ENTER_RETRIES",
    "FACE_REAP_GRACE",
    "HWM",
    "OSC_MAX",
    "PROTOCOL",
    "RELOAD_QUIET",
    "REQ_MAX",
    "RESPAWN_MAX",
    "RESPAWN_WINDOW",
    "ComposeTracker",
    "Face",
    "Holder",
    "Lane",
    "ModeTracker",
    "OscScanner",
    "PenRefusedError",
    "_proc_start",
    "_send_json",
    "deliver",
    "echo_needle",
    "engine_pid",
    "ensure_dir",
    "exited_path",
    "extra_roots",
    "hello",
    "holder_path",
    "inject",
    "modes_path",
    "parse_face_args",
    "probe",
    "pump_step",
    "read_record",
    "receipt_text",
    "record_path",
    "reload",
    "request",
    "run_face",
    "run_holder",
    "sock_path",
    "socket_for",
    "typed",
    "visible",
    "wait_for_socket",
    "wanted",
]

PROTOCOL = 1
ENTER_SETTLE = 0.3  # cct-26: pause between a paste and its Enter (a separate write)
CHIP_WAIT = 0.6  # cct-26: after Enter, how long before the input box is read for a chip
ENTER_RETRIES = 4  # cct-28: extra Enters while OUR chip is provably still in the input box
TICK_IDLE, TICK_BUSY = 0.5, 0.05  # cct-28: the loop's wait; short while a human may be held
SEQ_STALE = 1.0  # s of silence after which a half-parsed escape sequence / paste is abandoned
HWM = 256 * 1024  # a lane stops READING its source once this much is waiting for its sink
OSC_MAX = 64 * 1024  # an OSC longer than this is abandoned, never buffered further
TERMIOS_ENV = "CCT_PTY_TERMIOS"  # cct-37: the cooked termios an exec'd face must restore at exit
READOPT_WAIT = 3.0  # M23 D13b: how long a face stalls its proxy waiting for a replacement holder
RELOAD_QUIET = 10.0  # cct-28: a face reloads only this long after the human's last keystroke
REPAINT_WAIT = (
    1.2  # cct-38: after a reattach nudge, how long before the pane is checked for a repaint
)
REPAINT_TRIES = 4  # cct-38: nudges a still-blank pane gets before the face stops insisting
DYING_WAIT = 15.0  # how long a face holds the pane of a crashed engine while its holder reads it
RENUDGE = 0.3  # cct-28: the gap between the two steps of the reattach resize (see _attach)
# DEC private modes a respawned pane must be given back: `respawn-pane` resets the pane's
# terminal, the engine still believes it set them. Alternate screen, mouse reporting and its
# encodings, focus events, bracketed paste. Per-frame modes (cursor, synchronized output) are
# the repaint's own business and are NOT tracked.
_KEPT_MODES = frozenset({47, 1047, 1049, 1000, 1002, 1003, 1004, 1005, 1006, 1015, 2004})
_MODE = re.compile(rb"\x1b\[\?([0-9;]{1,64})([hl])")
_MODE_TAIL = re.compile(rb"\x1b(?:\[(?:\?[0-9;]{0,64})?)?\Z")
ECHO_PREFIX = 24  # visible characters of the first line the echo watcher looks for
_READ = 65536
ESC_HOLD = 0.025  # s a trailing half escape sequence of human input waits for its rest
# a buffer that ENDS inside an escape sequence: ESC alone, ESC [ + parameters, ESC O (SS3), ESC ]
_HALF_ESC = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*|O|\])?$")
PASTE_ON, PASTE_OFF = b"\x1b[200~", b"\x1b[201~"
# SGR/CSI, OSC (BEL or ST terminated) and two-byte escapes, stripped for the echo watcher
_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
_WS = re.compile(r"\s+")


# ── paths ───────────────────────────────────────────────────────────────────


def sock_path(cfg: Config, ident: str) -> str:
    """The face's control socket for `ident`."""
    return os.path.join(cfg.pty_dir, _check_ident(ident) + ".sock")


def read_record(cfg: Config, ident: str) -> dict[str, Any] | None:
    """The holder's record, or None when there is none (or it is not a dict)."""
    rec = read_json(record_path(cfg, ident))
    return rec if isinstance(rec, dict) else None


def engine_pid(cfg: Config, ident: str) -> int | None:
    """The LIVE engine pid recorded for `ident`, or None (no record, or that process is gone).

    Pid AND start ticks (the `outbox.writer_alive` rule): a recycled pid is not the engine.
    """
    return _live_pid(read_record(cfg, ident), "engine")


def holder_pid(cfg: Config, ident: str) -> int | None:
    """The LIVE holder pid recorded for `ident`, or None — the same liveness rule as engine_pid."""
    return _live_pid(read_record(cfg, ident), "holder")


def _live_pid(rec: dict[str, Any] | None, who: str) -> int | None:
    if not rec:
        return None
    pid = rec.get(f"{who}_pid")
    if isinstance(pid, int) and writer_alive(pid, rec.get(f"{who}_start") or ""):
        return pid
    return None


class ModeTracker:
    """Which kept DEC private modes the engine has ON (observe-only, chunk-boundary safe)."""

    def __init__(self) -> None:
        """Nothing is on until the engine says so."""
        self.on: set[int] = set()
        self._carry = b""

    def feed(self, data: bytes) -> bool:
        """Observe engine output; True when the set of kept modes changed."""
        data = self._carry + data
        tail = _MODE_TAIL.search(data)
        self._carry = data[tail.start() :] if tail else b""
        before = set(self.on)
        for m in _MODE.finditer(data):
            for part in m.group(1).split(b";"):
                mode = int(part or 0)
                if mode in _KEPT_MODES:
                    (self.on.add if m.group(2) == b"h" else self.on.discard)(mode)
        return self.on != before

    @staticmethod
    def restore(modes: list[int]) -> bytes:
        """The bytes that switch `modes` back on in a freshly reset pane."""
        kept = sorted(m for m in modes if m in _KEPT_MODES)
        return b"".join(b"\x1b[?%dh" % m for m in kept)


# ── the OSC scanner (observe-only; bytes pass through untouched) ────────────
class OscScanner:
    r"""Pull OSC 0/2 (title) and OSC 7501 (status) out of a copy of the output stream.

    A byte-level state machine that survives sequences split across reads, accepts BEL and
    ST (ESC \) terminators, and abandons anything longer than OSC_MAX. It never alters the
    stream it reads: the face writes the original bytes to the pane. Everything it finds is a
    HINT (DESIGN.md §7) — served under `hints`, read by no cct verdict.
    """

    def __init__(self) -> None:
        """Start in the ground state with nothing captured."""
        self.title: str | None = None
        self.title_ts = 0.0
        self.status: Any = None
        self.status_ts = 0.0
        self.dropped = 0
        self._esc = False
        self._osc: bytearray | None = None
        self._osc_esc = False

    def feed(self, data: bytes) -> None:
        """Scan `data` (any chunking); updates title/status when a sequence completes."""
        i, n = 0, len(data)
        while i < n:
            if self._osc is not None:
                i = self._in_osc(data, i)
            elif self._esc:
                self._esc = False
                if data[i] == 0x5D:  # ']'
                    self._osc = bytearray()
                i += 1
            else:
                j = data.find(b"\x1b", i)
                if j < 0:
                    return
                self._esc = True
                i = j + 1

    def _in_osc(self, data: bytes, i: int) -> int:
        osc = self._osc
        if osc is None:  # pragma: no cover  # defensive-unreachable
            return i
        if self._osc_esc:
            self._osc_esc = False
            if data[i] == 0x5C:  # ESC \ = ST
                self._complete(bytes(osc))
            else:  # something else followed the ESC: the OSC is abandoned; a second ESC
                self._esc = data[i] == 0x1B  # introduces whatever comes next
            self._osc = None
            return i + 1
        bel, esc = data.find(b"\x07", i), data.find(b"\x1b", i)
        end = min(x for x in (bel, esc) if x >= 0) if bel >= 0 or esc >= 0 else -1
        chunk = data[i:] if end < 0 else data[i:end]
        osc += chunk
        if len(osc) > OSC_MAX:
            self._osc = None
            self.dropped += 1
            return i + len(chunk)
        if end < 0:
            return len(data)
        if end == bel:
            self._complete(bytes(osc))
            self._osc = None
        else:
            self._osc_esc = True
        return end + 1

    def _complete(self, payload: bytes) -> None:
        num, sep, rest = payload.partition(b";")
        if not sep or not num.isdigit():
            return
        text = rest.decode("utf-8", "replace")
        code = int(num)
        if code in (0, 2):
            self.title, self.title_ts = text.strip(), time.time()
        elif code == 7501:
            try:
                self.status = json.loads(text)
            except ValueError:
                self.status = text
            self.status_ts = time.time()

    def hints(self) -> dict[str, Any]:
        """The captured hints, labelled as such (keys: title/title_ts/status/status_ts)."""
        return {
            "title": self.title,
            "title_ts": self.title_ts,
            "status": self.status,
            "status_ts": self.status_ts,
        }


# ── the compose-buffer tracker (what a human typed and has not submitted) ───
def _key_event(seq: bytes) -> tuple[int, int, int] | None:
    """Decode kitty CSI-u / xterm modifyOtherKeys / application keypad Enter.

    Kitty: https://sw.kovidgoyal.net/kitty/keyboard-protocol/ (event 3 is release).
    Keypad Enter is 57414; control modifiers use bit 4 after subtracting one.
    """
    if seq == b"\x1bOM":
        return 13, 1, 1
    kitty = re.fullmatch(rb"\x1b\[(\d+)(?::[\d:]*)?(?:;(\d*)(?::([123]))?)?(?:;[\d:]*)?u", seq)
    if kitty:
        return int(kitty[1]), int(kitty[2] or 1), int(kitty[3] or 1)
    xterm = re.fullmatch(rb"\x1b\[27;(\d+);(\d+)~", seq)
    if xterm:
        return int(xterm[2]), int(xterm[1]), 1
    return None


class ComposeTracker:
    """Track printable compose bytes, separately from terminal protocol traffic.

    Escape parsing survives arbitrary read boundaries. Editing we cannot reconstruct
    marks the capture uncertain; only a submit/clear establishes a new exact buffer.
    The proxy still forwards every input byte unchanged.
    """

    def __init__(self) -> None:
        """Start an exact, empty compose buffer and incremental terminal parser."""
        self.pending = 0
        self.newlines = 0
        self.last_ts = 0.0
        self.paste = False
        self.raw = bytearray()
        self.exact = True
        self._seq = bytearray()
        self._mouse = 0

    def feed(self, data: bytes) -> None:
        """Observe human input; keep protocol bytes out of the compose buffer."""
        if data:
            now = time.time()
            if (self._seq or self._mouse or self.paste) and now - self.last_ts > SEQ_STALE:
                self._abandon_parse()
            self.last_ts = now
        for b in data:
            if self._mouse:
                self._mouse -= 1
            elif self._seq:
                self._in_seq(b)
            elif b == 0x1B:
                self._seq.append(b)
            elif self.paste:
                self._append(bytes([b]))
            else:
                self._plain(b)

    def _append(self, data: bytes) -> None:
        self.pending += len(data)
        self.newlines += data.count(b"\n") + data.count(b"\r")
        self.raw.extend(data[: max(0, HWM - len(self.raw))])
        if self.pending > HWM:
            self.exact = False

    def _abandon_parse(self) -> None:
        """Treat a stalled half-parsed sequence or paste as text.

        clear() no longer resets the parser, so a lost OSC terminator / PASTE_OFF would otherwise
        swallow every later keystroke unseen.
        """
        stuck = bytes(self._seq)
        self._seq.clear()
        self._mouse = 0
        self.paste = False
        for b in stuck:
            self._plain(b)

    def restore_bytes(self, raw: bytes) -> None:
        """Set verified engine compose content after a restore."""
        self.clear()
        self._append(raw)

    def _plain(self, b: int) -> None:
        if b in (0x0A, 0x0D, 0x15, 0x03):
            self.clear()
        elif b in (0x7F, 0x08):
            # Delete one UTF-8 character, not one byte of a multi-byte character.
            while self.raw:
                tail = self.raw.pop()
                self.pending = max(0, self.pending - 1)
                if tail & 0xC0 != 0x80:
                    break
        elif b >= 0x20:
            self._append(bytes([b]))
        elif b in (0x01, 0x02, 0x04, 0x05, 0x06, 0x0B, 0x0E, 0x10, 0x14, 0x17, 0x19, 0x09):
            self.exact = False  # cursor/history/kill/yank/completion: screen must reconcile
        # Other C0 reports/shortcuts (e.g. redraw Ctrl-L) add no compose text.

    def _in_seq(self, b: int) -> None:
        self._seq.append(b)
        seq = bytes(self._seq)
        if seq in (PASTE_ON, PASTE_OFF):
            self.paste = seq == PASTE_ON
            self._seq.clear()
        elif PASTE_ON.startswith(seq) or PASTE_OFF.startswith(seq):
            return
        elif self.paste:
            self._append(seq)
            self._seq.clear()
        elif seq[1] in (0x5D, 0x50, 0x5E, 0x5F):  # OSC/DCS/PM/APC replies
            if b == 7 or seq.endswith(b"\x1b\\"):
                self._seq.clear()
            elif len(seq) >= OSC_MAX:
                self._seq[:] = seq[:2] + seq[-2:]
        elif len(seq) == 2 and seq[1] in (0x5B, 0x4F):
            return
        elif seq == b"\x1b[M":
            self._mouse = 3  # X10 mouse's payload is not printable input
            self._seq.clear()
        elif seq[1] == 0x5B and not 0x40 <= b <= 0x7E:
            if len(seq) >= 128:
                del self._seq[2:]
            return
        else:
            self._complete(seq, b)
            self._seq.clear()

    def _complete(self, seq: bytes, final: int) -> None:
        event = _key_event(seq)
        if event is not None:
            self._key(*event)
        elif final in b"ABCDHF~" or seq[1] not in (0x5B, 0x4F):
            self.exact = False

    def _key(self, code: int, modifiers: int, event: int) -> None:
        if event == 3:
            return  # a key release never submits/clears the next draft
        if code in (3, 10, 13, 21, 57414):
            self.clear()
        elif (modifiers - 1) & 4 and code in (99, 117, 67, 85):
            self.clear()  # encoded Ctrl-C / Ctrl-U, including Shift variants
        elif (modifiers - 1) & 6:
            self.exact = False  # another Ctrl/Alt shortcut may edit or open a modal
        elif code < 128:
            self._plain(code)
        else:
            self.exact = False  # unsupported functional/Unicode key: screen must reconcile

    def clear(self) -> None:
        """A submitted or cleared line establishes an empty buffer."""
        self.pending = 0
        self.newlines = 0
        self.raw.clear()
        # NOT `_seq` / `_mouse` / `paste`: those are the PARSER's position in the human's byte
        # stream, not the compose buffer. cct's own clear() between ESC and `[?1;2c` used to
        # wipe the half-parsed report and leave its tail counted as a 6-byte human draft (N1).
        self.exact = True

    def reset(self) -> None:
        """clear() AND forget the parser's position.

        The SCREEN is the authority (a verified-empty box over a ghost draft), so a half-parsed
        sequence or paste is not worth keeping.
        """
        self.clear()
        self._seq.clear()
        self._mouse = 0
        self.paste = False

    def clear_count(self) -> int:
        """One kill-line per logical compose row."""
        return 1 + self.newlines if self.pending else 0

    def snapshot(self) -> dict[str, Any]:
        """Private socket only: the hex is what a human typed, so no consumer may print it."""
        return {
            "human_hex": self.raw.hex(),
            "human_exact": self.exact and not self.paste and not self._seq and not self._mouse,
            "human_protocol_hex": self._seq.hex(),
            "human_incomplete": bool(self._seq or self._mouse or self.paste),
            "human_pending": self.pending,
        }


# ── the byte pump: two bounded lanes, nothing dropped, nothing deadlocked ───
class Lane:
    """One direction: `src` fd -> `dst` fd through a bounded buffer (DESIGN.md §3).

    Both fds are non-blocking. The lane is READ only while its buffer is under the high-water
    mark, so a sink that stops accepting bytes pauses the source (back-pressure end to end)
    instead of growing memory or dropping; writes are partial-safe. `eof` is set when the
    source is exhausted (b"" or EIO: a pty master raises EIO once every slave fd is closed),
    `broken` when the sink refuses (EPIPE/EIO/EBADF).
    """

    def __init__(self, src: int, dst: int, hwm: int = HWM, esc_hold: float = 0.0) -> None:
        """Bind the lane; sets both fds non-blocking."""
        self.src, self.dst, self.hwm = src, dst, hwm
        self.esc_hold = esc_hold  # seconds a trailing half escape sequence waits for its rest
        self._partial_at = 0.0
        self.buf = bytearray()
        self.eof = False
        self.paused = False
        self.broken = False
        self.written = 0  # total bytes the sink accepted (the inject receipt reads it)
        for fd in (src, dst):
            os.set_blocking(fd, False)

    def want_read(self) -> bool:
        """True while the source may be read without overfilling the buffer."""
        return not self.paused and not self.eof and len(self.buf) < self.hwm

    def hold_remaining(self) -> float:
        """Seconds the buffer's TRAILING half escape sequence may still wait for its rest.

        A terminal report (focus-out ESC [ O, a resize, an arrow) can arrive split across two
        reads. Forwarded at the split, the engine reads a LONE ESC = the Escape key: Claude Code
        aborted the turn that had just been submitted and put the prompt text back in its input
        box (cct-master deaf for 1 h 45 min). Waiting a few ms for the rest costs a real Escape
        press only that long.
        """
        if not self.esc_hold or not self.buf or not _HALF_ESC.search(self.buf):
            return 0.0
        return max(0.0, self._partial_at + self.esc_hold - time.monotonic())

    def want_write(self) -> bool:
        """True while bytes wait for the sink (and no half escape sequence is being waited out)."""
        return bool(self.buf) and not self.broken and self.hold_remaining() <= 0.0

    def pull(self) -> bytes:
        """Read what is available from the source into the buffer; returns the new bytes."""
        try:
            data = os.read(self.src, _READ)
        except BlockingIOError:
            return b""
        except OSError as e:
            if e.errno == errno.EIO:  # pty master: the slave side is gone
                self.eof = True
                return b""
            raise
        if not data:
            self.eof = True
            return b""
        self.buf += data
        self._partial_at = time.monotonic()
        return data

    def push(self) -> int:
        """Write as much of the buffer as the sink takes now; returns the bytes written."""
        if not self.buf:
            return 0
        try:
            n = os.write(self.dst, self.buf)
        except BlockingIOError:
            return 0
        except OSError as e:
            if e.errno in (errno.EPIPE, errno.EIO, errno.EBADF):
                self.broken = True
                return 0
            raise
        del self.buf[:n]
        self.written += n
        return n

    def queue(self, data: bytes) -> int:
        """Append `data` for the sink (an injection); returns the buffer position it ends at."""
        self.buf += data
        return self.written + len(self.buf)


def pump_step(
    lanes: list[Lane], extra: list[int], timeout: float
) -> tuple[list[int], list[tuple[Lane, bytes]]]:
    """One select round over the lanes (+ `extra` readable fds).

    Returns the extras that are readable and, per lane that was readable, the bytes pulled.
    Writes happen first so a sink that just drained frees its lane for reading in the same
    round.
    """
    rd = [ln.src for ln in lanes if ln.want_read()] + extra
    wr = [ln.dst for ln in lanes if ln.want_write()]
    waits = [w for w in (ln.hold_remaining() for ln in lanes) if w > 0.0]
    rr, ww, _ = select.select(rd, wr, [], min([timeout, *waits]))
    for ln in lanes:
        if ln.dst in ww:
            ln.push()
    pulled = [(ln, ln.pull()) for ln in lanes if ln.src in rr]
    return [fd for fd in extra if fd in rr], pulled


def visible(text: str) -> str:
    """`text` with escape sequences stripped and whitespace collapsed (the echo watcher's view)."""
    return _WS.sub(" ", _ANSI.sub("", text)).strip()


def echo_needle(text: str) -> str:
    """What the echo watcher looks for: the first ECHO_PREFIX visible chars of the first line."""
    first = text.split("\n", 1)[0]
    return visible(first)[:ECHO_PREFIX]


# ── sockets: one JSON line each way, same-uid only ──────────────────────────


def _assert_server_peer(conn: socket.socket, expected: dict[int, str]) -> None:
    """Authenticate an identity response against kernel PID/start, never its claimed pid."""
    from .outbox import _proc_start

    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        raise failed("cct identity: kernel peer PID credentials are unavailable")
    creds = conn.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i"))
    pid, uid, _gid = struct.unpack("3i", creds)
    if uid != os.getuid() or not expected.get(pid) or _proc_start(pid) != expected[pid]:
        raise failed("cct identity: socket server is not the live mapped pane process")


def request(
    path: str,
    req: dict[str, Any],
    timeout: float = 30.0,
    *,
    peer_starts: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Send one request to a face's control socket and return its reply.

    Raises `failed` (rc 3). A failed connect or send means the engine saw no byte of an `inject`:
    the one case "nothing delivered, retry" is true. Once the request WAS sent, a missing,
    empty or unreadable reply proves nothing (the face may have typed it): for an `inject` that
    failure carries `maybe_typed = True`, and the send path answers rc 5, not rc 3. A reply with
    `ok: false` is returned, not raised: the caller maps the reason.
    """
    inject = isinstance(req, dict) and req.get("op") == "inject"

    def lost(msg: str) -> CctError:
        err = failed(msg)
        if inject and sent:
            err.maybe_typed = True  # type: ignore[attr-defined]  # read via getattr
        return err

    sent = False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        if peer_starts is not None:
            _assert_server_peer(s, peer_starts)
        s.sendall(json.dumps(req).encode("utf-8") + b"\n")
        sent = True
        line = _read_line(s)
        if peer_starts is not None:
            _assert_server_peer(s, peer_starts)
    except OSError as e:
        raise lost(
            f"cct pty-host: could not reach the face at {path} ({e}) — nothing delivered; the "
            f"face may be respawning (retry) or the session may have no pty-host"
        ) from None
    finally:
        s.close()
    if not line:
        raise lost(f"cct pty-host: the face at {path} closed without answering — retry")
    try:
        reply = json.loads(line)
    except ValueError:
        raise lost(f"cct pty-host: unreadable reply from {path}") from None
    if not isinstance(reply, dict):
        raise lost(f"cct pty-host: malformed reply from {path}")
    return reply


def hello(path: str) -> dict[str, Any]:
    """Who answers at `path`: pid, engine pid, pane, ident, launch, holder state."""
    return request(path, {"op": "hello"}, timeout=5.0)


def reload(path: str) -> dict[str, Any]:
    """Ask an idle face to hand over to a fresh process; `ok: false` names why it will not."""
    return request(path, {"op": "reload"}, timeout=5.0)


def probe(path: str) -> dict[str, Any]:
    """The compose-buffer view plus hints."""
    return request(path, {"op": "probe"}, timeout=5.0)


def inject(
    path: str,
    text: str,
    *,
    enter: bool = True,
    clear: bool = False,
    echo_timeout: float = 1.5,
) -> dict[str, Any]:
    """Type `text` through the pen; returns the receipt (or an `ok: false` refusal).

    The receipt says what the kernel accepted and whether the TUI echoed it. It is NOT a turn:
    the caller's transcript verification decides rc 0 / 5 exactly as after a keystroke Enter.
    """
    return request(
        path,
        {
            "op": "inject",
            "text": text,
            "enter": enter,
            "clear": clear,
            "echo_timeout": echo_timeout,
        },
        timeout=max(5.0, echo_timeout + 30.0),
    )


def socket_for(cfg: Config, world: World, name: str, ident: str) -> str | None:
    """The live, VERIFIED control socket for `name`'s pty-host, or None.

    Ours (uid) and a socket; the face answers `hello` with the same ident; and the answering
    pid is in the target pane's process tree (`codexid._descendants`, the one pane->pids
    reader) — a face from another incarnation or another tmux server is refused, not used.
    """
    path = sock_path(cfg, ident)
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
        return None
    try:
        h = hello(path)
    except CctError:
        return None
    pid = h.get("pid")
    if h.get("ident") != ident or not isinstance(pid, int):
        return None
    return path if pid in _pane_pids(world, name) else None


def wanted(cfg: Config, m: dict[str, Any] | None, transport: str | None) -> str:
    """'' (never), 'auto' (the mapping says pty: take the pen) or 'require' — from the knob.

    `pty` REQUIRES a live face (rc 3 without one). Under `auto` the pen is taken only for a
    session the mapping records as `pty` (nothing else has a face), and it is taken FIRST —
    before the IPC socket and before keystrokes (ruling 4, measured in DESIGN.md §12). `ipc`,
    `control` and `scrape` never use it.
    """
    t = transport or cfg.send_transport or "auto"
    if t == "pty":
        return "require"
    if t == "auto" and (m or {}).get("pty"):
        return "auto"
    return ""


def extra_roots(cfg: Config, m: dict[str, Any] | None, name: str) -> list[int]:
    """The LIVE engine pid of `name`'s pen, as an extra process-tree root — [] when not a pen.

    IPC and codex-id discovery walk the pane's process tree. After a tier-1 respawn the holder
    (and so the engine) is reparented and no longer under the pane, so a pen's engine is reached
    through the holder's record instead (pid + start ticks: a recycled pid is not the engine).
    """
    from . import mapping as mapping_mod

    if not (m or {}).get("pty"):
        return []
    pid = engine_pid(cfg, mapping_mod.session_ident(m, name))
    return [pid] if pid else []


def wait_for_socket(cfg: Config, world: World, name: str, ident: str, timeout: float) -> str | None:
    """`socket_for`, re-asked until the face answers or `timeout` passes.

    For a pane the caller has ALREADY proven ready: a respawn takes ~30 ms and a revive is
    booting, so a short bound is enough (the IPC carrier's rule). Never a substitute for the
    ready wait itself.
    """
    deadline = time.monotonic() + timeout
    while True:
        path = socket_for(cfg, world, name, ident)
        if path or time.monotonic() >= deadline:
            return path
        time.sleep(0.1)


class PenRefusedError(CctError):
    """The face answered `ok: false`: nothing was typed. `reason` is the face's word (rc 3)."""

    def __init__(self, message: str, reason: str) -> None:
        """A retryable refusal that names which guard of the pen refused."""
        super().__init__(message, EXIT_FAILED)
        self.reason = reason


def typed(path: str, text: str, *, clear: bool = False) -> dict[str, Any]:
    """Type `text` + Enter through the pen; the receipt, or a refusal raised (rc 3, nothing typed).

    A refusal is mapped, never swallowed: `human-pending` is the human-draft class (PenRefusedError
    carries it so the send path can mark the bounce the way the keystroke guards do); every
    other `ok: false` (inject-busy, superseded, holder lost) is "nothing delivered, retry". Past
    `ok: true` the bytes are in the engine's hands and the caller's transcript verification
    decides rc 0 / 5 exactly as after a keystroke Enter (DESIGN.md §5: a receipt is not a turn).
    """
    from . import netoutbox  # the sender's side; the long-lived face never loads it

    netoutbox.typing_started()
    rep = inject(path, text, enter=True, clear=clear)
    if rep.get("ok") and rep.get("enter_withheld"):
        rep = {"ok": False, "reason": "human-pending", "form_open": rep["enter_withheld"]}
    if rep.get("ok"):
        return rep
    reason = str(rep.get("reason") or "refused")
    if rep.get("form_open"):
        err = PenRefusedError(
            f"cct send: a '{rep['form_open']}' form is open in the pane (a question for the "
            "human); message NOT typed — held until it closes",
            reason,
        )
        err.form_open = str(rep["form_open"])  # type: ignore[attr-defined]
        raise err
    if reason == "human-pending":
        raise PenRefusedError(
            f"cct send: input line busy — human draft ({rep.get('human_pending', '?')} byte(s) "
            f"typed in the pane) — the pen refused to type over it; message NOT typed — retry "
            f"later",
            reason,
        )
    raise PenRefusedError(
        f"cct send: the pty-host face refused the injection ({reason}) — nothing delivered; "
        f"retry (a respawn is ~30 ms; `superseded` means a newer launch owns the pane)",
        reason,
    )


def deliver(path: str, text: str) -> None:
    """The `deliver=` carrier of the inbox drain and the outbox replay: `typed`, receipt dropped."""
    typed(path, text)


def receipt_text(rep: dict[str, Any]) -> str:
    """The receipt as ONE bus-row string: what the kernel accepted and whether the TUI echoed it."""
    parts = [f"written={rep.get('written', 0)}", f"echo={rep.get('echo', 'none')}"]
    if rep.get("echo_ms") is not None:
        parts.append(f"echo_ms={rep['echo_ms']}")
    if rep.get("cleared"):
        parts.append(f"cleared={rep['cleared']}")
    if rep.get("queued"):
        parts.append(f"queued={rep['queued']}")
    if rep.get("submitted") is not None:  # cct-28: the chip check's verdict, and what it cost
        parts.append(f"submitted={'yes' if rep['submitted'] else 'no'}")
    if rep.get("enter_retries"):
        parts.append(f"enter_retries={rep['enter_retries']}")
    return " ".join(parts)


def _pane_pids(world: World, name: str) -> set[int]:
    """Every pid in `name`'s pane process tree (empty when the pane cannot be read)."""
    from . import codexid
    from .tmuxctl import pane_target

    r = world.tmux.run("list-panes", "-t", pane_target(name), "-F", "#{pane_pid}")
    lines = (r.stdout or "").strip().splitlines() if r.returncode == 0 else []
    if not lines or not lines[0].isdigit():
        return set()
    pane = int(lines[0])
    return codexid._descendants(pane) or {pane}  # noqa: SLF001 — the one pane→pids reader


# ── the face ────────────────────────────────────────────────────────────────
class FaceArgs:
    """`cct pty-host --ident <id> --launch <token> [--reattach] -- <engine argv>`.

    `--reattach` (no engine argv, `--launch` optional: the record's token is used) gives an
    ORPHANED holder's engine a new pane; the engine argv is then learnt from the holder.

    Plain classes here and in `_Inject`, not dataclasses: importing dataclasses costs ~1 MB (it
    pulls in inspect) in a process that lives as long as the agent does.
    """

    def __init__(self, ident: str, launch: str, engine: list[str], reattach: bool = False) -> None:
        """Hold the parsed arguments."""
        self.ident, self.launch, self.engine, self.reattach = ident, launch, engine, reattach

    def __repr__(self) -> str:
        """`FaceArgs(ident=..., launch=..., engine=[...], reattach=...)`."""
        return (
            f"FaceArgs(ident={self.ident!r}, launch={self.launch!r}, engine={self.engine!r}, "
            f"reattach={self.reattach!r})"
        )

    def __eq__(self, other: object) -> bool:
        """Equal when all four fields are."""
        return isinstance(other, FaceArgs) and (
            self.ident,
            self.launch,
            self.engine,
            self.reattach,
        ) == (other.ident, other.launch, other.engine, other.reattach)

    __hash__ = None  # type: ignore[assignment]  # mutable, like the dataclass it replaces


def parse_face_args(argv: list[str]) -> FaceArgs:
    """Parse the face's argv; a usage error names the shape."""
    shape = (
        "cct pty-host --ident <id> --launch <token> -- <engine argv...>"
        " | cct pty-host --ident <id> [--launch <token>] --reattach"
    )
    cut = argv.index("--") if "--" in argv else len(argv)
    head, engine = argv[:cut], argv[cut + 1 :]
    reattach = "--reattach" in head
    if "--" not in argv and not reattach:
        raise usage(f"cct pty-host: missing `--` before the engine argv: {shape}")
    opts: dict[str, str] = {}
    i = 0
    while i < len(head):
        if head[i] in ("--ident", "--launch") and i + 1 < len(head):
            opts[head[i][2:]] = head[i + 1]
            i += 2
        elif head[i] == "--reattach":
            i += 1
        else:
            raise usage(f"cct pty-host: unexpected {head[i]!r}: {shape}")
    if reattach and engine:
        raise usage(f"cct pty-host: --reattach takes no engine argv (the holder has it): {shape}")
    if not opts.get("ident") or (not reattach and not (opts.get("launch") and engine)):
        raise usage(f"cct pty-host: --ident, --launch and an engine argv are all required: {shape}")
    return FaceArgs(_check_ident(opts["ident"]), opts.get("launch", ""), engine, reattach)


def cct_bin() -> str:
    """Absolute path to `bin/cct` — the same answer as `lifecycle.cct_bin`, WITHOUT importing it.

    cct-17: `lifecycle` drags in clip/remote/db/sqlite3 (~3 MiB RSS) that an idle face and holder
    never use, and the face resolved it on every start. test_ptyentry pins the two equal.
    """
    return entry_path()


def stable_entry() -> list[str]:
    """The argv prefix a pane (start or respawn) uses to run cct: NEVER an install or venv path.

    2026-12-15: two masters' panes died when the install dir moved, because
    their start command carried `<venv python> <install>/bin/cct`. The stable entry is the
    `~/.local/bin/cct` link (it is re-pointed on a move; the pane command is not), then `cct` on
    PATH only when it is OUR cct, and only as a last resort this tree's own launcher.
    """
    link = os.path.join(os.path.expanduser("~"), ".local", "bin", "cct")
    if os.access(link, os.X_OK):
        return [link]
    return entry_argv()


def mint_token() -> str:
    """A per-launch supersession token for `--launch`: minted by the spawner, never reused.

    Not a secret (it rides the visible pane command); it only tells one launch from another, so
    the holder of an earlier launch can refuse a face of a later one (`superseded`).
    """
    return os.urandom(8).hex()


def wrap_argv(ident: str, launch: str, engine: list[str]) -> list[str]:
    """The pane command for an engine under cct's PTY supervisor — THE one argv shape (#112 PR-2).

    `--pty` spawns, the in-place `switch` and the holder's respawn of a crashed face all build it
    here, so a respawned face is byte-identical to the launched one (same ident, same token).
    """
    return [
        *stable_entry(),
        "pty-host",
        "--ident",
        ident,
        "--launch",
        launch,
        "--",
        *engine,
    ]


def wrap_reattach(ident: str, launch: str) -> list[str]:
    """The pane command that gives an ORPHANED engine a new pane (no engine argv, no resume)."""
    return [*stable_entry(), "pty-host", "--ident", ident, "--launch", launch, "--reattach"]


class _Inject:
    """One in-flight injection: queued bytes, the echo watch, the waiting client."""

    def __init__(
        self,
        conn: socket.socket,
        mark: int,  # lane.written value at which the whole chunk has been accepted
        size: int,
        enter: bool,
        cleared: int,
        needle: str,
        echo_timeout: float,
        started: float | None = None,
        written_at: float = 0.0,
        human_before: int = 0,
        echo: str = "none",
        seen: str = "",  # visible output since the chunk was fully written (bounded)
        engine: str = "claude",
        multi: bool = False,  # multi-line/long text: claude collapses it into a paste chip
        text_lines: int = 0,  # newlines in the pasted text (what a wipe must cover)
        text_chars: int = 0,  # len(text): vibe's "[Pasted N characters]" count names it
        text_bytes: int = 0,  # len(text.encode()): the marker may count bytes instead
    ) -> None:
        """Record one injection; `started` defaults to now (compared with monotonic below)."""
        self.conn, self.mark, self.size, self.enter = conn, mark, size, enter
        self.cleared, self.needle, self.echo_timeout = cleared, needle, echo_timeout
        self.started = time.monotonic() if started is None else started
        self.written_at, self.human_before = written_at, human_before
        self.echo, self.seen = echo, seen
        self.engine, self.multi = engine, multi
        self.text_lines = text_lines
        self.text_chars, self.text_bytes = text_chars, text_bytes
        self.form = ""  # the kind of a form that opened before our Enter ("" = none)
        self.enter_sent = False
        self.enter_at = 0.0  # when the (latest) Enter was fully written
        self.enter_retries = 0  # extra Enters pressed because the chip was still in the box
        self.submitted: bool | None = None  # None = not checked; False = chip still in the box
        self.chip = ""  # the visible stuck paste marker, named in the receipt (P1 2026-12-21)


def _termios_json(attrs: list[Any]) -> list[Any]:
    cc = [c if isinstance(c, int) else c[0] for c in attrs[6]]
    return [*attrs[:6], cc]


def _winsize(fd: int) -> tuple[int, int]:
    rows, cols = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))[:2]
    return rows, cols


def _tmux_socket(env: dict[str, str]) -> str:
    return (env.get("TMUX") or "").split(",")[0]


class Face:
    """The pane-side process: proxy, control socket, echo watch, compose tracker, scanner."""

    def __init__(
        self, cfg: Config, args: FaceArgs, *, stdin_fd: int = 0, stdout_fd: int = 1
    ) -> None:
        """Bind to the pane's fds; nothing is touched until `run`."""
        self.cfg, self.args = cfg, args
        self.stdin_fd, self.stdout_fd = stdin_fd, stdout_fd
        self.pane_id = cfg.env.get("TMUX_PANE", "")
        self.tmux_sock = _tmux_socket(cfg.env)
        self.session = ""
        self.master = -1
        self.engine_pid = 0
        self.holder: socket.socket | None = None
        self.holder_state = "none"
        self.holder_handoff = False  # cct-37: the holder understands an in-place face exec
        self.ctl: socket.socket | None = None
        self.lanes: list[Lane] = []
        self.to_engine: Lane | None = None
        self.from_engine: Lane | None = None
        self.scanner = OscScanner()
        self.modes = ModeTracker()
        self._renudge = 0.0  # when the second step of a reattach resize is due (0 = none)
        self._repaint_due = 0.0  # cct-38: when to check that the nudge really repainted (0 = none)
        self._repaint_left = 0
        self.tracker = ComposeTracker()
        self.inject: _Inject | None = None
        self.attached_since = 0.0
        self.exit_code: int | None = None
        self.exit_reason = ""
        self._orig_termios: list[Any] | None = None
        self._wake_r, self._wake_w = -1, -1
        self._signalled = 0
        self._eof_since = 0.0
        self._dying = False  # the holder is still reading the pane of an engine that crashed
        self._holder_shutdown = ""  # the holder's announced reason, when it ended on purpose
        self._ctl_id: tuple[int, int] | None = None  # our control socket's file identity
        from . import version

        self.code = version.started_commit()  # the code THIS process runs, for `cct rollout`
        from .ptydraft import Stash

        self.stash = Stash(self)

    # ── lifecycle ──
    def run(self) -> int:
        """Attach (spawning the holder if needed), proxy until the engine or the pane is gone."""
        if not os.isatty(self.stdin_fd):
            raise usage(
                "cct pty-host: must run inside a terminal (a tmux pane); stdin is not a tty"
            )
        self._orig_termios = termios.tcgetattr(self.stdin_fd)
        inherited = os.environ.pop(TERMIOS_ENV, "")
        if inherited:  # cct-37: an exec'd successor inherits a RAW tty; the cooked one rides here
            with contextlib.suppress(ValueError, TypeError, IndexError):
                self._orig_termios = _termios_from_json(json.loads(inherited))
        rows, cols = _winsize(self.stdin_fd)
        ensure_dir(self.cfg)
        self.session = self._session_name()
        if self.args.reattach and not self.args.launch:
            self.args.launch = str((read_record(self.cfg, self.args.ident) or {}).get("launch", ""))
        try:
            self._attach(rows, cols)
            self._raw()
            self._remain_on_exit(True)
            self.ctl = _bind(sock_path(self.cfg, self.args.ident))
            self._ctl_id = _file_id(sock_path(self.cfg, self.args.ident))
            self._install_signals()
            self._loop()
            if self.exit_reason == "reload" and self.holder_handoff:
                self._exec_successor()
        finally:
            self._restore()
        return self.exit_code if self.exit_code is not None else EXIT_FAILED

    def _exec_successor(self) -> None:
        """cct-37: replace this face by a fresh one IN PLACE: same pid, same pty, no dead pane.

        The respawn route (exit, holder sees EOF, `respawn-pane -k`) leaves a window where the
        pane is dead and tmux drops every key the human types, and a send finds no socket. An
        exec keeps the pane, its terminal state and the kernel's input queue, so a key typed
        during the swap is simply read by the successor. The holder is told first (it would
        otherwise take a live pane with no new face for a superseded one); if the exec fails
        we fall through to the old exit and the holder's respawn after HANDOFF_WAIT.
        """
        assert self.holder is not None  # noqa: S101
        argv = wrap_argv(self.args.ident, self.args.launch, self.args.engine)
        env = dict(os.environ)
        env[TERMIOS_ENV] = json.dumps(_termios_json(self._orig_termios or []))
        try:
            self.holder.send(b"handoff\n")
            self._release_ctl()
            os.execvpe(argv[0], argv, env)  # noqa: S606 -- our own argv, no shell
        except OSError as e:
            self._record("reload-exec-failed", f"face exec failed ({e}); exiting for a respawn")

    def _session_name(self) -> str:
        r = self._tmux("display-message", "-p", "-t", self.pane_id, "#{session_name}")
        return r.stdout.strip() if r is not None and r.returncode == 0 else ""

    def _tmux(self, *args: str) -> subprocess.CompletedProcess[str] | None:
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

    def _remain_on_exit(self, on: bool) -> None:
        self._tmux("set-option", "-p", "-t", self.pane_id, "remain-on-exit", "on" if on else "off")

    def _raw(self) -> None:
        tty.setraw(self.stdin_fd, termios.TCSANOW)

    def _restore(self) -> None:
        if self._orig_termios is not None:
            with contextlib.suppress(termios.error):
                termios.tcsetattr(self.stdin_fd, termios.TCSANOW, self._orig_termios)
        self._release_ctl()

    def _release_ctl(self) -> None:
        if self.ctl is not None:
            self.ctl.close()
            path = sock_path(self.cfg, self.args.ident)
            # OURS by identity, not by name (#112 PR-2): a stranded face (holder shutdown
            # announced, engine still draining) can outlive the moment a successor face binds
            # the same path; unlinking by name there would take the NEW pen's socket down.
            if _file_id(path) == self._ctl_id:
                with contextlib.suppress(OSError):
                    os.unlink(path)

    def _install_signals(self) -> None:
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_w, False)
        os.set_blocking(self._wake_r, False)
        signal.set_wakeup_fd(self._wake_w)
        signal.signal(signal.SIGWINCH, lambda *_: None)
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, self._on_signal)

    def _on_signal(self, signum: int, _frame: Any) -> None:
        self._signalled = signum

    # ── holder attach ──
    def _attach(self, rows: int, cols: int) -> None:
        hp = holder_path(self.cfg, self.args.ident)
        conn = self._connect_holder(hp)
        if conn is None:
            # No holder listening. One may still be going DOWN: an in-place switch respawned the
            # pane, the old holder lost its face with the pane alive and is taking its engine
            # with it (socket first, record last). Wait for it, or the engine we start now opens
            # the transcript the dying one still holds.
            self._wait_predecessor()
            self._spawn_holder()
            conn = self._wait_holder(hp)
        req = self._attach_req(rows, cols)
        reply, fds, rest = self._knock(conn, req)
        if reply.get("reason") in ("superseded", "gone"):
            # This face carries a NEWER launch token than the holder it found (the pane was
            # relaunched in place), or the holder hung up on us mid-shutdown. Either way it is
            # taking its engine down; a face that died here left the user a dead pane. Wait for
            # the old pair, then start FRESH.
            self._wait_predecessor()
            self._spawn_holder()
            conn = self._wait_holder(hp)
            reply, fds, rest = self._knock(conn, req)
        if not reply.get("ok"):
            raise failed(
                f"cct pty-host: the holder refused this face "
                f"({reply.get('reason', 'no reply')}) — a different launch owns the engine"
            )
        if not fds:
            conn.close()
            raise failed("cct pty-host: the holder sent no master fd")
        self.master = fds[0]
        self.engine_pid = int(reply.get("engine_pid") or 0)
        self._learn_engine(reply)
        replay = bytearray(rest)
        want = int(reply.get("replay_len") or 0)
        while len(replay) < want:
            chunk = conn.recv(_READ)
            if not chunk:
                break
            replay += chunk
        conn.setblocking(False)
        self.holder, self.holder_state = conn, "attached"
        self.holder_handoff = bool(reply.get("handoff"))
        self.attached_since = time.time()
        self.to_engine = Lane(self.stdin_fd, self.master, esc_hold=ESC_HOLD)
        self.from_engine = Lane(self.master, self.stdout_fd)
        self.lanes = [self.to_engine, self.from_engine]
        if reply.get("reattach"):
            # cct-28: `respawn-pane` RESET the pane's terminal. The engine still believes it
            # is on the alternate screen with mouse reporting on; give the pane those modes
            # back (what our predecessor saw the engine switch on) BEFORE anything is drawn.
            saved = read_json(modes_path(self.cfg, self.args.ident)) or {}
            if saved.get("launch") == self.args.launch:
                self.modes.on = {int(m) for m in saved.get("on", [])} & _KEPT_MODES
                self.from_engine.buf += ModeTracker.restore(sorted(self.modes.on))
        if replay:
            self.from_engine.buf += replay  # the pane missed this while no face was attached
        if reply.get("reattach"):
            # A winsize nudge makes the TUI repaint, but only as TWO resizes it can tell
            # apart. Both steps in one go (the old code) are one SIGWINCH to a TUI that then
            # reads the size it already had and repaints NOTHING: measured on claude 2.1.325,
            # a respawned idle pane stayed blank and the next send reported "target stalled".
            # So: one column narrower now, the true size RENUDGE later (the loop does it).
            _set_winsize(self.master, rows, max(1, cols - 1))
            self._renudge = time.monotonic() + RENUDGE
            self._repaint_due = self._renudge + REPAINT_WAIT
            self._repaint_left = REPAINT_TRIES

    def _learn_engine(self, reply: dict[str, Any]) -> None:
        """A `--reattach` face has no engine argv: take the holder's (an exec-in-place needs it).

        From here on it is a face like any other (a holder crash re-adopts, an exec re-wraps).
        """
        if self.args.reattach:
            self.args.engine = [str(a) for a in reply.get("argv") or []]
            self.args.reattach = False

    def _orphan_ttl_request(self) -> str:
        """The configured orphan TTL; unset means 3600 on the default (prod) tmux server only.

        A `-L` bench server (or the sweep's own) has nobody to give a kept engine a new pane: its
        engines would linger for an hour burning quota. So without an explicit setting they do
        not outlive their server at all.
        """
        value = str(self.cfg.env.get("CCT_PTY_ORPHAN_TTL", "") or "")
        if value or not self.tmux_sock or os.path.basename(self.tmux_sock) == "default":
            return value
        return "0"

    def _attach_req(self, rows: int, cols: int) -> dict[str, Any]:
        """The attach request: how a holder starts, or re-joins, this face's engine."""
        return {
            "op": "attach",
            "ident": self.args.ident,
            "launch": self.args.launch,
            "argv": self.args.engine,
            "reattach": self.args.reattach,
            "orphan_ttl": self._orphan_ttl_request(),
            "cwd": os.getcwd(),
            "winsize": [rows, cols],
            "termios": _termios_json(self._orig_termios or termios.tcgetattr(self.stdin_fd)),
            "pane_id": self.pane_id,
            "tmux_socket": self.tmux_sock,
            "session": self.session,
            "face_pid": os.getpid(),
            # The command the holder respawns the pane with when this face dies. OUR OWN argv,
            # not tmux's `#{pane_start_command}`: tmux renders that as ONE quoted shell word
            # (measured: "bash: /path/cct pty-host --ident …: No such file or directory",
            # pane dead with status 127), and a launch's `K=v` env prefix is the shell's, not
            # ours — a respawned face needs neither, the engine it re-joins already has its env.
            "respawn": self._respawn_cmd(),
        }

    def _knock(
        self, conn: socket.socket, req: dict[str, Any], give: int = -1
    ) -> tuple[dict[str, Any], list[int], bytes]:
        """Send the attach request; (reply, master fds, replay head). A refusal closes `conn`.

        A holder that hangs up without a word (EOF, or a reset: our connect landed in its backlog
        the instant it closed its socket to shut down) answers `gone` — it is a predecessor on its
        way out, to be waited for, not a fatal no-reply.
        """
        conn.settimeout(30.0)
        try:
            line = json.dumps(req).encode("utf-8") + b"\n"
            if give >= 0:  # M23 D13b: re-adoption hands the NEW holder the master we hold
                socket.send_fds(conn, [line], [give])
            else:
                conn.sendall(line)
            msg, fds, _flags, _addr = socket.recv_fds(conn, _READ, 1)
        except OSError:
            msg, fds = b"", []
        head, _nl, rest = msg.partition(b"\n")
        reply: dict[str, Any] = json.loads(head) if head else {"ok": False, "reason": "gone"}
        if not reply.get("ok"):
            conn.close()
        return reply, list(fds), rest

    def _wait_predecessor(self, timeout: float = 12.0) -> None:
        """Wait until no EARLIER pair of this ident is left: its holder and its engine both dead.

        The holder unlinks its socket FIRST and its record LAST (after the engine is gone), so
        the record's pids are the truth to wait on; a stale record (a holder SIGKILLed mid-way)
        names dead pids and never blocks. The HOLDER pid is waited on too, not just the engine:
        a process that has exited runs no cleanup after ours begins, which is what makes the
        hand-over deterministic rather than a race its two cleanups usually win.
        """
        deadline = time.monotonic() + timeout
        while (
            engine_pid(self.cfg, self.args.ident) is not None
            or holder_pid(self.cfg, self.args.ident) is not None
        ):
            if time.monotonic() >= deadline:
                raise failed(
                    f"cct pty-host: an earlier pty-host for '{self.args.ident}' is still holding "
                    f"its engine after {timeout:g}s — `cct kill` it before relaunching"
                )
            time.sleep(0.05)

    def _respawn_cmd(self) -> str:
        if self.args.reattach:
            return shlex.join(wrap_reattach(self.args.ident, self.args.launch))
        return shlex.join(wrap_argv(self.args.ident, self.args.launch, self.args.engine))

    def _connect_holder(self, path: str) -> socket.socket | None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5.0)
        try:
            s.connect(path)
        except OSError:
            s.close()
            return None
        return s

    def _spawn_holder(self) -> None:
        if self.args.reattach:  # a new holder has no engine to give: only an orphan's holder can
            raise failed(
                f"cct pty-host: nothing to reattach for '{self.args.ident}' (its holder ended, "
                f"its orphan TTL ran out, or another launch owns it) — `cct restart` resumes the "
                f"conversation instead"
            )
        # a stale socket is the new holder's to replace: only it can tell, under a lock, that no
        # other face's holder has bound the path since we looked
        log = open(  # noqa: SIM115 — handed to Popen as the holder's stderr, closed below
            os.path.join(self.cfg.pty_dir, self.args.ident + ".holder.log"), "ab", buffering=0
        )
        try:
            subprocess.Popen(
                boot_argv(
                    self.cfg.cct_dir,
                    self.cfg.pty_dir,
                    self.args.ident,
                    isolate=self.cfg.test_hook("CCT_TEST_HOLDER_SITE") is None,
                ),
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log,
                env=self.cfg.child_env(),
                close_fds=True,
            )
        finally:
            log.close()

    def _wait_holder(self, path: str, timeout: float = 10.0) -> socket.socket:
        deadline = time.monotonic() + timeout
        while True:
            conn = self._connect_holder(path)
            if conn is not None:
                return conn
            if time.monotonic() >= deadline:
                raise failed(
                    f"cct pty-host: the holder did not bind {path} within {timeout:g}s (see "
                    f"{path.rsplit('.', 1)[0]}.holder.log)"
                )
            time.sleep(0.05)

    # ── the loop ──
    def _loop(self) -> None:
        assert self.to_engine is not None  # noqa: S101 — set by _attach
        assert self.from_engine is not None  # noqa: S101 — set by _attach
        while self.exit_code is None:
            extra = [fd for fd in (self._ctl_fd(), self._holder_fd(), self._wake_r) if fd >= 0]
            # cct-28: every phase of an injection or a draft transaction advances on a tick,
            # and a human's keyboard may be held for all of them. At the idle 0.5 s a quiet
            # pane spent most of a hold just waiting for the next tick.
            busy = self.inject is not None or self.stash.conn is not None
            ready, pulled = pump_step(self.lanes, extra, TICK_BUSY if busy else TICK_IDLE)
            for lane, data in pulled:
                self._on_lane(lane, data)
            if self._wake_r in ready:
                self._on_wake()
            if self._holder_fd() in ready:
                self._on_holder()
            if self._ctl_fd() in ready:
                self._accept()
            self._tick_inject()
            self.stash.tick()
            if self._renudge and time.monotonic() >= self._renudge:
                self._renudge = 0.0
                self._sync_winsize()
            if self._repaint_due and not self._renudge and time.monotonic() >= self._repaint_due:
                self._verify_repaint()
            self._check_ends()

    def _ctl_fd(self) -> int:
        return self.ctl.fileno() if self.ctl is not None else -1

    def _holder_fd(self) -> int:
        return self.holder.fileno() if self.holder is not None else -1

    def _on_lane(self, lane: Lane, data: bytes) -> None:
        if lane is self.to_engine:
            if data:
                self.stash.hold(lane, data)
        elif data:
            self.stash.output = True
            self.scanner.feed(data)
            if self.modes.feed(data):
                # rare (a TUI sets these once at start), and it must survive a face CRASH
                with contextlib.suppress(OSError):
                    write_json_atomic(
                        modes_path(self.cfg, self.args.ident),
                        {"launch": self.args.launch, "on": sorted(self.modes.on)},
                    )
            if self.inject is not None and self.inject.written_at:
                self._watch_echo(data)

    def _on_wake(self) -> None:
        with contextlib.suppress(OSError):
            os.read(self._wake_r, _READ)
        if self._signalled:
            self._end(128 + self._signalled, f"signal {self._signalled}")
            return
        self._sync_winsize()

    def _pane_blank(self) -> bool | None:
        """Whether the pane shows nothing at all (None: tmux could not be read)."""
        r = self._tmux("capture-pane", "-p", "-t", self.pane_id)
        if r is None or r.returncode != 0:
            return None
        return not r.stdout.strip()

    def _verify_repaint(self) -> None:
        """Check that a reattach's resize nudge really repainted the pane (cct-38).

        The nudge is a REQUEST, not a repaint. A TUI that ignores it
        (measured: idle claude after a face reload) leaves the respawned pane BLANK until a
        client attaches with another size and forces one -- the screen "comes back by itself".
        So look, and ask again (a bounded number of times) while the pane is still empty.
        """
        self._repaint_due = 0.0
        if self._pane_blank() is not True or self._repaint_left <= 0:
            return
        self._repaint_left -= 1
        with contextlib.suppress(OSError):
            rows, cols = _winsize(self.stdin_fd)
            _set_winsize(self.master, rows, max(1, cols - 1))
        self._renudge = time.monotonic() + RENUDGE
        self._repaint_due = self._renudge + REPAINT_WAIT

    def _sync_winsize(self) -> None:
        with contextlib.suppress(OSError):
            rows, cols = _winsize(self.stdin_fd)
            _set_winsize(self.master, rows, cols)

    def _on_holder(self) -> None:
        assert self.holder is not None  # noqa: S101 — guarded by the caller's fd check
        try:
            data = self.holder.recv(_READ)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            if self._holder_shutdown:  # announced: superseded / pane gone / storm — not a loss
                self.holder.close()
                self.holder, self.holder_state = None, "shutdown"
            else:
                self._holder_lost()
            return
        for line in data.splitlines():
            with contextlib.suppress(ValueError):
                msg = json.loads(line)
                if isinstance(msg, dict) and "exited" in msg:
                    self._engine_exited(int(msg["exited"]))
                elif isinstance(msg, dict) and "dying" in msg:
                    self._dying = True
                elif isinstance(msg, dict) and "shutdown" in msg:
                    self._holder_shutdown = str(msg["shutdown"]) or "unspecified"

    def _holder_lost(self) -> None:
        if self.holder is not None:
            self.holder.close()
        self.holder, self.holder_state = None, "lost"
        self._record(
            "holder-lost",
            f"pty-host holder for '{self.session or self.args.ident}' died; the engine "
            f"(pid {self.engine_pid}) is alive under this face only until a new holder "
            f"adopts it (next row); if none does, its exit status will be lost and a face "
            f"crash now kills it: `cct restart {self.session}` re-pairs it",
        )
        self._readopt()

    def _readopt(self) -> None:
        """M23 D13b: a holder crash left the engine re-parented to init with nobody supervising.

        Start a new holder and hand it the master we still hold: it adopts the engine (a pid it
        cannot wait(2) on, so it watches it) and serves reattaches and face respawns again. A
        failure leaves the old state, already said out loud above.
        """
        if not self.engine_pid or self.master < 0 or not _alive(self.engine_pid):
            return
        hp = holder_path(self.cfg, self.args.ident)
        try:
            self._spawn_holder()
            conn = self._wait_holder(hp, timeout=READOPT_WAIT)
            rows, cols = _winsize(self.stdin_fd)
            req = {
                **self._attach_req(rows, cols),
                "adopt": {
                    "engine_pid": self.engine_pid,
                    "engine_start": _proc_start(self.engine_pid),
                },
            }
            reply, fds, _rest = self._knock(conn, req, give=self.master)
        except (CctError, OSError):
            return
        for fd in fds:  # the holder echoes a dup of the master; we already have it
            os.close(fd)
        if not reply.get("ok"):
            return
        conn.setblocking(False)
        self.holder, self.holder_state = conn, "attached"
        self.holder_handoff = bool(reply.get("handoff"))
        self._record(
            "holder-readopted",
            f"pty-host holder for '{self.session or self.args.ident}' was replaced: a new holder "
            f"(pid {reply.get('holder_pid')}) adopted the engine (pid {self.engine_pid})",
        )

    def _check_ends(self) -> None:
        assert self.to_engine is not None  # noqa: S101
        assert self.from_engine is not None  # noqa: S101
        if self.exit_code is not None:
            return
        if self.from_engine.eof and not self.from_engine.buf:
            if self.holder is not None:
                # the holder reaps the engine and tells us the status; give it a moment
                if self._eof_since == 0.0:
                    self._eof_since = time.monotonic()
                elif time.monotonic() - self._eof_since > (DYING_WAIT if self._dying else 2.0):
                    self._end(0, "engine-gone-status-unknown")
            elif self._holder_shutdown:
                self._end(0, "holder-shutdown:" + self._holder_shutdown)
            else:
                self._end(0, "engine-gone-status-unknown")
        elif self.to_engine.eof or self.from_engine.broken:
            self._end(129, "pane-hangup")

    def _engine_exited(self, code: int) -> None:
        assert self.from_engine is not None  # noqa: S101
        # drain what the engine wrote last, then leave with its status
        deadline = time.monotonic() + 1.0
        while not self.from_engine.eof and time.monotonic() < deadline:
            pump_step([self.from_engine], [], 0.05)
        while self.from_engine.buf and not self.from_engine.broken:
            pump_step([self.from_engine], [], 0.05)
        self._end(code if code >= 0 else 128 - code, "engine-exited")

    def _end(self, code: int, reason: str) -> None:
        if self.exit_code is None:
            self.exit_code, self.exit_reason = code, reason
            if reason not in ("pane-hangup", "reload"):
                self._remain_on_exit(False)  # a clean end closes the pane as today
            if reason == "engine-gone-status-unknown":
                self._record(
                    "engine-gone",
                    f"pty-host face for '{self.session or self.args.ident}': the engine "
                    f"(pid {self.engine_pid}) closed its tty with no holder to report its status; "
                    f"exiting 0, status unknown",
                )
            if self.inject is not None:
                self._finish_inject()

    def record_draft(self, reason: str, text: str) -> None:
        """Audit a draft transaction using the existing supervisor bus record."""
        self._record(reason, text)

    def inject_stashed(self, conn: socket.socket, text: str) -> bool:
        """Queue a message only after this face verified and cleared its held draft.

        False = the injection was refused and the client already has the refusal reply.
        """
        return self._start_inject(
            conn,
            {
                "text": text,
                "draft_token": self.args.launch,
                "engine": self.stash.saved.get("engine"),
            },
        )

    def _record(self, reason: str, text: str) -> None:
        """A loud `kind=pty-host` bus row; `reason` rides the record's `status` field.

        It is a SUPERVISOR reason (holder-lost, engine-gone, respawn-storm, ...), never a
        delivery outcome: no pty-host row is a send, so the send-kinds rule (GR-13) must
        never read one as such.
        """
        from . import orgs
        from .bus import log_message

        with contextlib.suppress(Exception):  # a loud record must never take the proxy down
            log_message(
                self.cfg,
                "cct",
                self.session or self.args.ident,
                orgs.project_of_cwd(self.cfg, os.getcwd()),
                "high",
                "pty-host",
                text + f" [engine_pid={self.engine_pid} holder={self.holder_state} "
                f"human_pending={self.tracker.pending} hints={json.dumps(self.scanner.hints())}]",
                status=reason,
            )

    # ── the control socket ──
    def _accept(self) -> None:
        assert self.ctl is not None  # noqa: S101
        try:
            conn, _ = self.ctl.accept()
        except OSError:
            return
        if not _peer_ok(conn):
            conn.close()
            return
        conn.settimeout(2.0)
        try:
            req = json.loads(_read_line(conn) or b"{}")
        except (OSError, ValueError, CctError):
            conn.close()
            return
        if not isinstance(req, dict):
            conn.close()
            return
        self._handle(conn, req)

    def _handle(self, conn: socket.socket, req: dict[str, Any]) -> None:
        op = req.get("op")
        if op == "hello":
            _send_json(conn, self._hello())
        elif op == "probe":
            _send_json(conn, {"ok": True, **self._probe()})
        elif op == "status":
            _send_json(conn, {"ok": True, "hints": self.scanner.hints()})
        elif op == "reload":
            _send_json(conn, self._reload())
        elif op in ("draft-send", "draft-restore"):
            if self.stash.start(conn, req, restore=op == "draft-restore"):
                return
        elif op == "inject":
            if self._start_inject(conn, req):
                return  # answered later, when the chunk is written and the echo window closes
        else:
            _send_json(conn, {"ok": False, "reason": "unknown-op"})
        conn.close()

    def _hello(self) -> dict[str, Any]:
        from . import version

        return {
            "ok": True,
            "version": PROTOCOL,
            "ident": self.args.ident,
            "launch": self.args.launch,
            "pid": os.getpid(),
            "engine_pid": self.engine_pid,
            "pane": self.pane_id,
            "session": self.session,
            "attached_since": self.attached_since,
            "holder": self.holder_state,
            "code": self.code,
            "code_root": version.code_root(),
        }

    def _reload(self) -> dict[str, Any]:
        """Hand the pane to a FRESH face process (new code on disk); the engine is untouched.

        cct-28: a deploy rewrites the checkout, but a running face keeps the modules it
        imported, for days. The crash story already makes a face replaceable: it exits with
        `remain-on-exit` left on, the holder sees its EOF and respawns the pane with the same
        argv, and the new process attaches to the SAME engine (the replay buffer covers the
        gap). So a reload is a deliberate, idle-only face exit. Refused whenever a keystroke
        or an injection could fall into the gap, and without a holder: nobody would respawn
        us and the engine would die with this process.
        """
        assert self.to_engine is not None  # noqa: S101
        probe = self.tracker.snapshot()
        if self.holder is None:
            reason = "no-holder"
        elif self.inject is not None or self.to_engine.buf:
            reason = "inject-busy"
        elif self.stash.active:
            reason = "draft-pending"
        elif probe["human_pending"] or probe["human_incomplete"]:
            reason = "human-pending"
        elif time.time() - self.tracker.last_ts < RELOAD_QUIET:
            reason = "human-typing"
        elif select.select([self.stdin_fd], [], [], 0)[0]:
            # cct-37: a key that landed after this round's read and before this decision is
            # still unread in the tty: the quiet clock has not seen it yet. Not idle -- refuse.
            reason = "human-typing"
        else:
            reason = self._box_blocks_reload()
            if not reason:
                self._end(0, "reload")
                return {"ok": True, "code": self.code}
        return {"ok": False, "reason": reason, "code": self.code}

    def _box_blocks_reload(self) -> str:
        """cct-37: why the screen's input box forbids a reload, '' when it is PROVEN empty.

        The compose tracker only knows the keys this face counted; an arrow-edited line, a
        cleared count or a draft the engine restored on its own leave it blind while the box
        still holds text. The box is the truth: a box that reads NON-empty forbids the reload.
        One that cannot be read (no cursor, no prompt row: a dialog, a mid-turn repaint, a
        screen this sensor has no model for) decides nothing either way, so it defers to the
        tracker checks that already passed; refusing on it would stall every reload on any such
        pane for as long as it lasts.
        """
        from .ptydraft import screen

        engine = os.path.basename(self.args.engine[0]) if self.args.engine else ""
        try:
            text = screen(self.stash.tmux, self.session, engine)
        except CctError:
            return ""
        return "draft-on-screen" if text else ""

    def _probe(self) -> dict[str, Any]:
        assert self.to_engine is not None  # noqa: S101
        return {
            **self.tracker.snapshot(),
            **self.stash.info(),
            "human_newlines": self.tracker.newlines,
            "human_last_ts": self.tracker.last_ts,
            "inject_pending": len(self.to_engine.buf),
            "inject_busy": self.inject is not None,
            "hints": self.scanner.hints(),
        }

    def _start_inject(  # noqa: PLR0911 one refusal per reason, flat on purpose
        self, conn: socket.socket, req: dict[str, Any]
    ) -> bool:
        assert self.to_engine is not None  # noqa: S101
        text = req.get("text")
        if not isinstance(text, str) or not text:
            _send_json(conn, {"ok": False, "reason": "no-text"})
            return False
        if self.inject is not None:
            _send_json(conn, {"ok": False, "reason": "inject-busy"})
            return False
        if self.holder is None and self.engine_pid and not _alive(self.engine_pid):
            _send_json(conn, {"ok": False, "reason": "holder-lost-no-engine"})
            return False
        if (
            self.stash.active
            and req.get("draft_token") != self.args.launch
            and not self.stash._park_stale()  # noqa: SLF001 a stale RELEASED stash over an empty box is parked, never deleted
        ):
            return self.stash.refuse(conn, "draft recovery pending")
        kind = self.stash._form_open(str(req.get("engine") or "claude"))  # noqa: SLF001
        if kind:  # an open question: ONE choke for every typing path, nothing goes into a form
            self.record_draft("draft-form", f"inject held: a '{kind}' form is open")
            _send_json(conn, {"ok": False, "reason": "human-pending", "form_open": kind})
            return False
        clear = bool(req.get("clear"))
        if self.tracker.pending and not clear:
            _send_json(
                conn,
                {
                    "ok": False,
                    "reason": "human-pending",
                    "human_pending": self.tracker.pending,
                    "human_last_ts": self.tracker.last_ts,
                    **self.tracker.snapshot(),
                },
            )
            return False
        cleared = self.tracker.clear_count() if clear else 0
        enter = bool(req.get("enter", True))
        # cct-26: the Enter is a SEPARATE, later write. Fired in the same write as the paste
        # close, claude's paste handling swallows it and the text sits in the box as a
        # "[Pasted text #N +M lines]" chip (observed twice, 23 and 25 lines).
        chunk = b"\x15" * cleared + PASTE_ON + text.encode("utf-8") + PASTE_OFF
        mark = self.to_engine.queue(chunk)
        if cleared:
            self.tracker.clear()
        self.inject = _Inject(
            conn=conn,
            mark=mark,
            size=len(chunk),
            enter=enter,
            cleared=cleared,
            needle=echo_needle(text),
            echo_timeout=float(req.get("echo_timeout") or 1.5),
            human_before=self.tracker.pending,
            engine=str(req.get("engine") or "claude"),
            multi="\n" in text or len(text) > 800,
            text_lines=text.count("\n"),
            text_chars=len(text),
            text_bytes=len(text.encode("utf-8")),
        )
        conn.setblocking(False)
        return True

    def _tick_inject(self) -> None:
        inj, lane = self.inject, self.to_engine
        if inj is None or lane is None:
            return
        if not inj.written_at:
            if lane.written >= inj.mark:
                inj.written_at = time.monotonic()
            elif time.monotonic() - inj.started > 30.0 or lane.broken:
                self._finish_inject()  # the engine is not reading: report what went in
            return
        now = time.monotonic()
        if inj.enter and not inj.enter_sent:
            # cct-30: the settle exists for the paste CHIP (a multi-line or long text). A
            # short single line is never collapsed into one, so its Enter follows at once
            # (still a separate write): #190 charged every healthy send the full settle.
            if not inj.multi or now - inj.written_at >= ENTER_SETTLE:
                inj.enter_sent = True
                self._queue_enter(inj)
            return
        if inj.enter and not inj.enter_at:
            if lane.written >= inj.mark:
                inj.enter_at = now
            elif lane.broken or now - inj.started > 30.0:
                self._finish_inject()
            return
        chip = inj.enter and (inj.echo == "placeholder" or inj.multi)
        # cct-28: a multi-line paste is drawn as a chip, so its first line is (almost) never
        # echoed and waiting for it only spent the whole echo window (1.5 s measured on every
        # long send) with the human's keyboard held. The input box is the evidence there.
        if inj.echo == "none" and not chip and now - inj.written_at < inj.echo_timeout:
            return
        if chip:
            self._check_chip(inj, now)
            return
        self._finish_inject()

    def _withhold_enter(self, inj: _Inject) -> bool:
        """LAST-MOMENT form check, right before an Enter: True = a form opened, Enter NOT sent.

        The check in `_start_inject` runs BEFORE the paste; a turn can open an AskUserQuestion in
        the gap (the Enter follows the paste by a settle), and an Enter then submits our text as
        the human's answer (P0 2026-12-15). So the pane is read again here. The pasted line is
        wiped with Ctrl-U (one per line), the sender is told nothing was submitted, and the
        message is held like any form-open refusal. An unreadable pane does not withhold: the
        pre-paste check already passed, and a transient read failure must not strand the text.
        """
        assert self.to_engine is not None  # noqa: S101
        try:
            pane = self.stash.tmux.capture_pane(self.session)
        except CctError:
            return False
        kind = engines.form_open(inj.engine, pane)
        if not kind:
            return False
        self.to_engine.queue(b"\x15" * (1 + inj.text_lines))
        inj.form = kind
        self.record_draft("draft-form", f"enter withheld: a '{kind}' form opened mid-send")
        self._finish_inject()
        return True

    def _queue_enter(self, inj: _Inject) -> None:
        assert self.to_engine is not None  # noqa: S101
        if self._withhold_enter(inj):  # the ONE choke for every Enter, first press and retries
            return
        inj.mark = self.to_engine.queue(b"\r")
        inj.size += 1
        inj.enter_at = 0.0

    def _screen_input(self, engine: str) -> str | None:
        from . import ptydraft

        try:
            return ptydraft.screen(self.stash.tmux, self.session, engine)
        except CctError:
            return None

    def _check_chip(self, inj: _Inject, now: float) -> None:
        """Prove the message LEFT the input box; press Enter again while a chip remains.

        cct-28: ONE retry was not a bound anyone measured. A loaded TUI (a manager pane with
        sub-agents streaming) can still be inside its paste handling 0.9 s after the paste, and
        an Enter it drops there leaves the message unsubmitted with the sender told rc 5. Each
        retry is licensed by the SCREEN: our chip is in the input box right now, so it has not
        run. An Enter that lands late on an already-empty box submits nothing.

        P1 2026-12-21: vibe collapses a paste into "[Pasted N characters]" and its Enter can
        land before the collapse — the same race, so the same retries, licensed by the exact
        count (`_chip_is_ours`); a FOREIGN vibe marker never gets our Enter.
        """
        if now - inj.enter_at < CHIP_WAIT:
            return
        text = self._screen_input(inj.engine)
        if text is None:
            inj.submitted = None  # unverifiable is not proof
        elif not ("[pasted text" in text.lower() or engines.vibe_chip_visible(text)):
            inj.submitted = True
        elif inj.enter_retries < ENTER_RETRIES and self._chip_is_ours(inj, text):
            inj.enter_retries += 1
            self._queue_enter(inj)
            return
        else:
            inj.submitted = False
            # name the stuck marker in the receipt (P1 2026-12-21), never the text around it
            inj.chip = engines.paste_marker(text)
        self._finish_inject()

    def _chip_is_ours(self, inj: _Inject, text: str) -> bool:
        """May another Enter be pressed against the chip the box still shows?

        claude's "[Pasted text #N +M lines]" chip carries no exact count, so the standing
        licence is the pre-paste clear plus the chip's bare presence (cct-28). Vibe's
        "[Pasted N characters]" marker counts EXACTLY: a count that names the injected text's
        size (chars or UTF-8 bytes) proves the chip is ours and one more Enter submits it,
        while a mismatched count is a FOREIGN paste our Enter must never submit (P1
        2026-12-21).
        """
        n = engines.vibe_chip_count(text)
        if n is None and not engines.vibe_chip_visible(text):
            return True  # a claude-shaped chip: no count to check
        return n in (inj.text_chars, inj.text_bytes)

    def _watch_echo(self, data: bytes) -> None:
        inj = self.inject
        if inj is None:  # pragma: no cover  # defensive-unreachable
            return
        inj.seen = (inj.seen + visible(data.decode("utf-8", "replace")))[-(OSC_MAX):]
        if inj.echo == "placeholder":
            return  # sticky: a chip once drawn is what the submit check must look for
        if inj.needle and inj.needle in inj.seen:
            inj.echo = "observed"
        elif "[pasted text" in inj.seen.lower() or engines.vibe_chip_visible(inj.seen):
            inj.echo = "placeholder"

    def _finish_inject(self) -> None:
        inj, lane = self.inject, self.to_engine
        if inj is None or lane is None:  # pragma: no cover  # defensive-unreachable
            return
        self.inject = None
        accepted = max(0, inj.size - max(0, inj.mark - lane.written))
        receipt = {
            "ok": True,
            "written": accepted,
            "queued": inj.size - accepted,
            "enter": inj.enter,
            "cleared": inj.cleared,
            "echo": inj.echo,
            "submitted": inj.submitted,
            "enter_retries": inj.enter_retries,
            "echo_ms": int((time.monotonic() - inj.written_at) * 1000) if inj.written_at else None,
            "human_pending": self.tracker.pending,
            "ts": time.time(),
        }
        if inj.form:  # only a withheld Enter adds a field: the ordinary receipt is exact
            receipt["enter_withheld"] = inj.form
        if inj.chip:  # the marker the box was stuck on, so the sender can NAME it (P1 2026-12-21)
            receipt["chip"] = inj.chip
        if self.stash.conn is inj.conn:
            self.stash.receipt = receipt
        else:
            _send_json(inj.conn, receipt)
            inj.conn.close()


def run_face(cfg: Config, argv: list[str]) -> int:
    """`cct pty-host …` entry: parse, run the face, return the engine's exit code."""
    return Face(cfg, parse_face_args(argv)).run()


# ── the holder ──────────────────────────────────────────────────────────────


def run_holder(cfg: Config, ident: str) -> int:
    """`cct _pty-holder <ident>` entry (pinned: runs only with --cct-dir)."""
    return Holder(cfg, ident).run()
