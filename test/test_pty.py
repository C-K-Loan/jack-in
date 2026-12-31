"""PTY section — cct owns the engine's PTY (#112, PR-1: the pty-host binary on the dummy).

Every delivery cct made until the IPC socket was KEYSTROKES into a tmux pane and every
observation a SCRAPE of it. `cct pty-host` puts a cct process between tmux and the engine so
the engine's bytes pass through cct both ways: a FACE in the pane (proxy, control socket, echo
watch, compose tracker, OSC scanner) and a detached HOLDER that owns the inner pty master and
is the engine's parent. DESIGN.md is the contract; this file is its proof on the dummy.

Tiers. [U] unit: the scanner, the tracker, the lane pump, argv/paths, the client. [I]
integration: a real tmux pane running the face on the dummy engine — the crash story
(PTY-10..16), byte transparency + SIGWINCH + OSC passthrough (PTY-20..22), receipts and the
human-pending refusal (PTY-23..24), the hint channel that no verdict reads (PTY-30..31).

A RECEIPT IS NOT A TURN (DESIGN.md §5): nothing here upgrades an rc; PTY-23b pins that an
`ok` receipt against a target that never answers stays exactly that.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shlex
import signal
import socket
import stat
import subprocess
import termios
import time
import uuid

import pytest
from conftest import CCT_BIN, DUMMY, wait_for

from cct import monitor, ptyholder, ptyhost
from cct.errors import CctError
from cct.jsonio import write_json_atomic
from cct.resolve import World

pytestmark = pytest.mark.integration

PASTE_ON, PASTE_OFF = ptyhost.PASTE_ON, ptyhost.PASTE_OFF
PASTE_ON_S = PASTE_ON.decode()


# ── harness ────────────────────────────────────────────────────────────────
class Pen:
    """One pty-host session: its names, its sockets, its record, its processes."""

    def __init__(self, iso, name, ident, sid, token):
        self.iso, self.name, self.ident, self.sid, self.token = iso, name, ident, sid, token
        self.cfg = iso.cfg

    @property
    def sock(self):
        return ptyhost.sock_path(self.cfg, self.ident)

    @property
    def holder_sock(self):
        return ptyhost.holder_path(self.cfg, self.ident)

    def record(self):
        return ptyhost.read_record(self.cfg, self.ident)

    def holder_log(self):
        with open(os.path.join(self.cfg.pty_dir, self.ident + ".holder.log")) as f:
            return f.read()

    def hello(self):
        return ptyhost.hello(self.sock)

    def probe(self):
        return ptyhost.probe(self.sock)

    def status(self):
        return ptyhost.request(self.sock, {"op": "status"}, timeout=5.0)

    def inject(self, text, **kw):
        return ptyhost.inject(self.sock, text, **kw)

    def request(self, req, timeout=5.0):
        return ptyhost.request(self.sock, req, timeout=timeout)

    def face_pid(self):
        v = self.iso.tmux("display-message", "-p", "-t", f"={self.name}:", "#{pane_pid}").stdout
        return int(v.strip() or 0)

    def pane_dead(self):
        v = self.iso.tmux("display-message", "-p", "-t", f"={self.name}:", "#{pane_dead}").stdout
        return v.strip() == "1"

    def holder_pid(self):
        rec = self.record()
        return int(rec["holder_pid"]) if rec else 0

    def engine_pid(self):
        rec = self.record()
        return int(rec["engine_pid"]) if rec else 0

    def received(self):
        return [
            r for r in self.iso.dummy_received(self.sid) if not r["text"].startswith("/rename ")
        ]

    def type(self, text, enter=True):
        self.iso.tmux("send-keys", "-t", f"={self.name}:", "-l", "--", text)
        if enter:
            self.iso.tmux("send-keys", "-t", f"={self.name}:", "Enter")

    def wait_received(self, payload, n=1):
        return wait_for(
            lambda: (
                [r for r in self.received() if payload in r["text"]]
                if len([r for r in self.received() if payload in r["text"]]) >= n
                else None
            ),
            desc=f"dummy received {payload!r}",
        )

    def wait_live(self):
        """Face attached, record written, control socket answering."""
        wait_for(
            lambda: os.path.exists(self.sock) and (self.record() or {}).get("state") == "attached",
            desc="pen attached",
        )
        return wait_for(lambda: _try(self.hello), desc="face answers hello")


def _closed(sock):
    """The server closed without a reply: EOF, or a reset when it left our bytes unread."""
    try:
        return sock.recv(100) == b""
    except ConnectionResetError:
        return True


def _try(fn):
    try:
        return fn()
    except CctError:
        return None


def _refuse():
    raise CctError("refused", 3)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def ppid_of(pid):
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            return int(fh.read().rpartition(")")[2].split()[1])
    except (OSError, IndexError, ValueError):
        return -1


def launch(
    iso,
    suffix,
    *dummy_args,
    env=None,
    ident=None,
    token="launch-1",  # noqa: S107 — a supersession token, not a secret
    sid=None,
    size=(80, 24),
    ready=True,
    exit_file=None,
):
    """Start a tmux session whose pane runs the FACE on the dummy (what `--pty` will do in PR-2).

    `exit_file`: wrap the face in `sh -c '…; echo $? > file'` so its exit code can be read after the
    pane has closed (the face is then a CHILD of the pane process, which the pid walk must allow).
    """
    name = iso.name(suffix)
    sid = sid or str(uuid.uuid4())
    ident = ident or name
    argv = [
        CCT_BIN,
        "pty-host",
        "--ident",
        ident,
        "--launch",
        token,
        "--",
        DUMMY,
        "--session-id",
        sid,
        *dummy_args,
    ]
    pre = [f"{k}={shlex.quote(v)}" for k, v in (env or {}).items()]
    cmd = " ".join(pre + [shlex.quote(a) for a in argv])
    if exit_file:
        cmd = f"{cmd}; echo $? > {shlex.quote(exit_file)}"
    r = iso.tmux(
        "new-session",
        "-d",
        "-s",
        name,
        "-c",
        iso.agent_root,
        "-x",
        str(size[0]),
        "-y",
        str(size[1]),
        cmd,
    )
    assert r.returncode == 0, r.stderr
    pen = Pen(iso, name, ident, sid, token)
    if ready:
        iso.wait_ready(name)
        pen.wait_live()
    return pen


def bus_pty_rows(iso):
    return [json.loads(ln) for ln in iso.bus_lines() if '"kind": "pty-host"' in ln]


# ═══════════════════════════════════════════════════════════════════════════
# UNIT TIER — the pieces, each against a fake it cannot tell from the real thing
# ═══════════════════════════════════════════════════════════════════════════
def _cp(rc=0, out=""):
    return subprocess.CompletedProcess(["tmux"], rc, stdout=out, stderr="")


class _FakeTmux:
    def __init__(self, rc=0, out="4242\n"):
        self.rc, self.out = rc, out

    def run(self, *args):
        return _cp(self.rc, self.out)


class _FakeWorld:
    def __init__(self, rc=0, out="4242\n"):
        self.tmux = _FakeTmux(rc, out)


def _serve_once(path, reply):
    """A one-shot fake face: accept, read the request, send `reply` bytes, close."""
    import threading

    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)

    def run():
        c, _ = srv.accept()
        ptyhost._read_line(c)
        if reply:
            c.sendall(reply)
        c.close()
        srv.close()

    threading.Thread(target=run, daemon=True).start()


def _serve_hello(path, reply_fn):
    """A persistent fake face answering `hello` with reply_fn(); None → close without a reply.

    Returns `stop()`, which ends the server thread DETERMINISTICALLY: a thread blocked in
    accept() does not wake when another thread closes the socket (measured by the gate: the
    old `except OSError: return` never ran), so the loop polls with a timeout and a flag. The
    timeout is swallowed by `suppress`, not an `except` arm: whether the caller's stop() lands
    while the thread is blocked in accept() (timeout fires) or while it is still answering the
    last request (loop exits on the flag) is a RACE, and a coverage line that depends on who
    wins it went red once in a full-suite run (gate-measured, 2026-11-09).
    """
    import threading

    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(4)
    srv.settimeout(0.1)
    stop = threading.Event()

    def answer(c):
        ptyhost._read_line(c)
        rep = reply_fn()
        if rep is not None:
            c.sendall(json.dumps(rep).encode() + b"\n")
        c.close()

    def run():
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                answer(srv.accept()[0])
        srv.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()

    def stopper():
        stop.set()
        t.join(2)
        assert not t.is_alive()

    return stopper


# ── PTY-01 — the OSC scanner ───────────────────────────────────────────────
def test_pty_01_the_osc_scanner_survives_split_sequences_and_both_terminators():
    sc = ptyhost.OscScanner()
    sc.feed(b"plain \x1b]2;ti")  # split mid-payload: nothing yet
    assert sc.title is None
    sc.feed(b"tle one\x07 more")  # BEL terminator
    assert sc.title == "title one" and sc.title_ts > 0
    sc.feed(b"\x1b]0;by zero\x1b")  # ST split: the ESC arrives, the backslash later
    sc.feed(b"\\")
    assert sc.title == "by zero"
    sc.feed(b'\x1b]7501;{"state": "busy"}\x1b\\')
    assert sc.status == {"state": "busy"} and sc.status_ts > 0
    sc.feed(b"\x1b]7501;not json\x07")
    assert sc.status == "not json"
    # a NEW escape inside an OSC abandons it; the new sequence is parsed from its first byte
    sc.feed(b"\x1b]2;abandoned\x1b\x1b]2;kept\x07")
    assert sc.title == "kept"
    # non-OSC escapes, an OSC without ';', a non-numeric code, a code nobody asked for: ignored
    sc.feed(b"\x1b[31mred\x1b[0m\x1b]x\x07\x1b]7501\x07\x1b]ab;c\x07\x1b]52;c;Zm9v\x07")
    assert sc.title == "kept" and sc.status == "not json"
    # an OSC past OSC_MAX is abandoned and counted; its tail is plain text, never buffered
    sc.feed(b"\x1b]2;" + b"x" * (ptyhost.OSC_MAX + 10))
    assert sc.dropped == 1
    sc.feed(b"y" * 100 + b"\x07")
    assert sc.title == "kept"
    assert set(sc.hints()) == {"title", "title_ts", "status", "status_ts"}


# ── PTY-02 — the compose tracker ───────────────────────────────────────────
def test_pty_02_the_compose_tracker_counts_a_draft_conservatively():
    t = ptyhost.ComposeTracker()
    t.feed(b"")
    assert t.pending == 0 and t.last_ts == 0.0 and t.clear_count() == 0
    t.feed(b"hello")
    assert t.pending == 5 and t.last_ts > 0 and t.clear_count() == 1
    t.feed(b"\x7f\x08")  # two backspaces
    assert t.pending == 3
    t.feed(b"\x1b[A\x1b[1;5C\x1bOP\x1bx")  # arrows, a modified arrow, F1, alt-x: all neutral
    assert t.pending == 3
    t.feed(b"\x1b")  # a split escape must not erase an existing human draft
    assert t.pending == 3
    for ending in (b"\r", b"\n", b"\x15", b"\x03"):  # Enter submits; Ctrl-U / Ctrl-C clear
        t.feed(b"abc" + ending)
        assert t.pending == 0
    # a bracketed paste: newlines inside are CONTENT; one Ctrl-U per logical line to clear it
    t.feed(b"\x1b[200~line one\nline two\x1b[201~")
    assert not t.paste and t.pending == len(b"line one\nline two") and t.newlines == 1
    assert t.clear_count() == 2
    t.feed(b"\n")
    assert t.pending == 0 and t.newlines == 0
    # a paste marker split across chunks is still a marker
    t.feed(b"\x1b[20")
    t.feed(b"0~x\n")
    assert t.paste and t.pending == 2
    t.feed(b"\x1b[31m")  # an SGR inside the paste: pasted CONTENT, counted byte for byte
    assert t.paste and t.pending == 2 + len(b"\x1b[31m")
    t.feed(b"\x1b[201~")
    assert not t.paste and t.pending == 2 + len(b"\x1b[31m")
    t.clear()
    t.feed(b"\x7f")  # backspace on an empty box stays at zero
    assert t.pending == 0


# ── PTY-03 — the lane pump: back-pressure, never a drop ────────────────────
def test_pty_03_a_lane_pauses_its_source_at_the_high_water_mark_and_drops_nothing(monkeypatch):
    src_r, src_w = os.pipe()
    dst_r, dst_w = os.pipe()
    lane = ptyhost.Lane(src_r, dst_w, hwm=1000)
    # fill the SINK pipe so nothing can be pushed
    os.set_blocking(dst_w, False)
    stuffed = 0
    while True:
        try:
            stuffed += os.write(dst_w, b"\0" * 4096)
        except BlockingIOError:
            break
    os.write(src_w, b"a" * 3000)
    _, pulled = ptyhost.pump_step([lane], [], 0.1)
    assert pulled[0][1] == b"a" * 3000 and len(lane.buf) == 3000
    assert lane.push() == 0 and len(lane.buf) == 3000  # the sink takes nothing: nothing is lost
    assert not lane.want_read() and lane.want_write()  # over the mark: the source is left alone
    os.write(src_w, b"b" * 10)
    _, pulled = ptyhost.pump_step([lane], [], 0.1)
    assert pulled == [] and len(lane.buf) == 3000  # not read, not dropped: it waits in the pipe
    # drain the sink: the lane writes, falls under the mark, and reads again — in order
    os.set_blocking(dst_r, False)
    got = bytearray()

    def drained():
        with contextlib.suppress(BlockingIOError):
            got.extend(os.read(dst_r, 65536))
        ptyhost.pump_step([lane], [], 0.01)
        return lane.written == 3010 and not lane.buf

    wait_for(drained, interval=0, desc="lane drained in order")
    with contextlib.suppress(BlockingIOError):
        got.extend(os.read(dst_r, 65536))
    assert bytes(got[stuffed:]) == b"a" * 3000 + b"b" * 10 and lane.written == 3010
    assert lane.pull() == b""  # nothing waiting: a non-blocking read says so (no eof)
    assert not lane.eof and lane.push() == 0  # nothing to push
    os.close(src_w)
    assert lane.pull() == b"" and lane.eof  # EOF
    # the sink refusing: EPIPE / EBADF mark the lane broken; anything else is raised
    lane2 = ptyhost.Lane(os.pipe()[0], os.pipe()[1])
    os.close(lane2.dst)
    lane2.buf += b"x"
    assert lane2.push() == 0 and lane2.broken
    r3, w3 = os.pipe()
    lane3 = ptyhost.Lane(os.pipe()[0], w3)
    os.close(r3)
    lane3.buf += b"x"
    assert lane3.push() == 0 and lane3.broken
    lane4 = ptyhost.Lane(os.pipe()[0], os.pipe()[1])
    lane4.buf += b"x"
    monkeypatch.setattr(
        os, "write", lambda fd, b: (_ for _ in ()).throw(OSError(errno.ENOSPC, "x"))
    )
    with pytest.raises(OSError, match="x"):
        lane4.push()
    monkeypatch.undo()
    # a pty master whose slave is gone reads EIO: that is EOF, not an error; EBADF is raised
    m, s = os.openpty()
    lane5 = ptyhost.Lane(m, os.pipe()[1])
    os.close(s)
    assert lane5.pull() == b"" and lane5.eof
    lane6 = ptyhost.Lane(os.pipe()[0], os.pipe()[1])
    os.close(lane6.src)
    with pytest.raises(OSError):
        lane6.pull()
    # the echo watcher's view of bytes
    assert ptyhost.visible("\x1b[2mhi\x1b[0m  there\x1b]2;t\x07\n") == "hi there"
    assert ptyhost.echo_needle("first line here that is longer than twenty-four\nsecond") == (
        "first line here that is "
    )


# ── PTY-04 — idents, paths, argv, the record readers ───────────────────────
def test_pty_04_idents_paths_and_argv_are_checked_before_anything_binds(iso, tmp_path):
    from cct import outbox
    from cct.config import Config
    from cct.jsonio import write_json_atomic

    cfg = iso.cfg
    with pytest.raises(CctError, match="1-128 chars"):
        ptyhost.sock_path(cfg, "bad/ident")
    with pytest.raises(CctError, match="1-128 chars"):
        ptyhost.holder_path(cfg, "")
    assert ptyhost.sock_path(cfg, "ok-1").endswith("/pty/ok-1.sock")
    assert ptyhost.holder_path(cfg, "ok-1").endswith("/pty/ok-1.holder")
    assert ptyhost.record_path(cfg, "ok-1").endswith("/pty/ok-1.json")
    # a path AF_UNIX cannot bind is refused BY NAME, pointing at the knob that fixes it
    long_cfg = Config.from_env({**iso.env, "CCT_PTY_DIR": str(tmp_path / ("d" * 90))})
    with pytest.raises(CctError, match="CCT_PTY_DIR"):
        ptyhost._bind(ptyhost.sock_path(long_cfg, "x"))
    # the dir is created lazily at 0700 and re-tightened when found looser
    d = ptyhost.ensure_dir(cfg)
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    os.chmod(d, 0o755)
    ptyhost.ensure_dir(cfg)
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    # argv
    a = ptyhost.parse_face_args(["--ident", "i", "--launch", "t", "--", "eng", "--flag"])
    assert (a.ident, a.launch, a.engine) == ("i", "t", ["eng", "--flag"])
    for bad, msg in (
        (["--ident", "i", "eng"], "missing `--`"),
        (["--bogus", "--", "eng"], "unexpected"),
        (["--ident", "i", "--", "eng"], "all required"),
        (["--ident", "i", "--launch", "t", "--"], "all required"),
    ):
        with pytest.raises(CctError, match=msg):
            ptyhost.parse_face_args(bad)
    # the record readers: no record, a non-dict, a live pid, a RECYCLED pid (start ticks differ)
    assert ptyhost.read_record(cfg, "none") is None and ptyhost.engine_pid(cfg, "none") is None
    write_json_atomic(ptyhost.record_path(cfg, "r1"), [1])
    assert ptyhost.read_record(cfg, "r1") is None
    me = os.getpid()
    write_json_atomic(
        ptyhost.record_path(cfg, "r2"),
        {"engine_pid": me, "engine_start": outbox._proc_start(me)},
    )
    assert ptyhost.engine_pid(cfg, "r2") == me
    write_json_atomic(ptyhost.record_path(cfg, "r3"), {"engine_pid": me, "engine_start": "1"})
    assert ptyhost.engine_pid(cfg, "r3") is None
    write_json_atomic(ptyhost.record_path(cfg, "r4"), {"engine_pid": "x"})
    assert ptyhost.engine_pid(cfg, "r4") is None
    # liveness: a dead pid, our own, and one we may not signal (init) but which exists
    dead = subprocess.run(["true"], check=False).returncode
    p = subprocess.Popen(["true"])
    p.wait()
    assert not ptyhost._alive(p.pid) and ptyhost._alive(me) and ptyhost._alive(1)


# ── PTY-05 — the client: every failure is rc 3 and says what it knows ──────
def test_pty_05_the_client_turns_every_failure_into_a_refusal_and_never_guesses(tmp_path):
    p = str(tmp_path / "a.sock")
    with pytest.raises(CctError, match="nothing delivered"):
        ptyhost.request(p, {"op": "hello"}, timeout=1.0)
    assert _try(lambda: 7) == 7 and _try(_refuse) is None  # the harness's own refusal arm
    _serve_once(p, b"")
    with pytest.raises(CctError, match="closed without answering"):
        ptyhost.request(p, {"op": "hello"}, timeout=2.0)
    _serve_once(p, b"garbage\n")
    with pytest.raises(CctError, match="unreadable reply"):
        ptyhost.request(p, {"op": "hello"}, timeout=2.0)
    _serve_once(p, b"[1]\n")
    with pytest.raises(CctError, match="malformed reply"):
        ptyhost.request(p, {"op": "hello"}, timeout=2.0)
    _serve_once(p, b'{"ok": true, "x": 1}\n')
    assert ptyhost.probe(p) == {"ok": True, "x": 1}
    _serve_once(p, b'{"ok": true}\n')
    assert ptyhost.inject(p, "t", enter=False, clear=True, echo_timeout=0.5) == {"ok": True}
    # one request is at most REQ_MAX bytes; a line is read to its newline or EOF
    a, b = socket.socketpair()
    a.sendall(b"x" * 20)
    a.close()
    with pytest.raises(CctError, match="exceeds 10 bytes"):
        ptyhost._read_line(b, limit=10)
    a, b = socket.socketpair()
    a.sendall(b"partial")
    a.close()
    assert ptyhost._read_line(b) == b"partial"
    # the peer check: a socket we cannot ask about is refused
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.close()
    assert ptyhost._peer_ok(s) is False
    a, b = socket.socketpair()
    assert ptyhost._peer_ok(a) is True
    real = os.getuid
    try:
        os.getuid = lambda: -1  # the peer's uid is ours; "ours" is now someone else's
        assert ptyhost._peer_ok(a) is False
    finally:
        os.getuid = real


def test_pty_05b_socket_for_verifies_uid_ident_and_the_pane_process_tree(iso, monkeypatch):
    from cct import codexid

    cfg, ident = iso.cfg, "sf"
    path = ptyhost.sock_path(cfg, ident)
    ptyhost.ensure_dir(cfg)
    world = _FakeWorld(0, "4242\n")
    monkeypatch.setattr(codexid, "_descendants", lambda pane: {4242, os.getpid()})
    assert ptyhost.socket_for(cfg, world, "n", ident) is None  # no file
    open(path, "w").close()
    assert ptyhost.socket_for(cfg, world, "n", ident) is None  # not a socket
    os.unlink(path)
    answers = [None]  # None → the server closes without answering
    stop = _serve_hello(path, lambda: answers[0])
    try:
        assert ptyhost.socket_for(cfg, world, "n", ident) is None  # hello failed
        answers[0] = {"ok": True, "ident": "other", "pid": os.getpid()}
        assert ptyhost.socket_for(cfg, world, "n", ident) is None  # another ident
        answers[0] = {"ok": True, "ident": ident, "pid": "1"}
        assert ptyhost.socket_for(cfg, world, "n", ident) is None  # pid not an int
        answers[0] = {"ok": True, "ident": ident, "pid": 99999999}
        assert ptyhost.socket_for(cfg, world, "n", ident) is None  # not under the pane
        answers[0] = {"ok": True, "ident": ident, "pid": os.getpid()}
        assert ptyhost.socket_for(cfg, world, "n", ident) == path  # ours, named right, in the tree
        assert ptyhost.socket_for(cfg, _FakeWorld(1, ""), "n", ident) is None  # pane unreadable
        assert ptyhost.socket_for(cfg, _FakeWorld(0, "abc\n"), "n", ident) is None  # pid unparsable
        monkeypatch.setattr(
            codexid, "_descendants", lambda pane: None
        )  # no process table: pane only
        assert ptyhost.socket_for(cfg, _FakeWorld(0, f"{os.getpid()}\n"), "n", ident) == path
        monkeypatch.setattr(os, "getuid", lambda: os.getuid.__wrapped__() + 1 if False else -1)
        assert (
            ptyhost.socket_for(cfg, world, "n", ident) is None
        )  # another uid's socket: never used
    finally:
        stop()


# ── PTY-06 — face internals against fakes (the branches a live pane cannot reach) ──
def _face(iso, engine=("true",)):
    """A face on throwaway pipes (NEVER pytest's own fds: the lanes set theirs non-blocking)."""
    stdin_fd, stdout_fd = os.pipe()[0], os.pipe()[1]
    args = ptyhost.FaceArgs("u-face", "tok", list(engine))
    return ptyhost.Face(iso.cfg, args, stdin_fd=stdin_fd, stdout_fd=stdout_fd)


def test_pty_06_face_attach_handshake_refusals_and_replay(iso, monkeypatch):
    import threading

    f = _face(iso)
    assert f._tmux("display-message") is None
    f.pane_id, f.tmux_sock = "%1", "/nonexistent/sock"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    assert f._tmux("display-message") is None
    monkeypatch.undo()
    f._restore()
    m, s = os.openpty()
    f._orig_termios = termios.tcgetattr(s)

    def holder(reply, fds=(), extra=b""):
        a, b = socket.socketpair()

        def serve():
            ptyhost._read_line(b)
            socket.send_fds(b, [json.dumps(reply).encode() + b"\n" + extra[:4]], list(fds))
            if extra[4:]:
                time.sleep(0.05)
                b.sendall(extra[4:])
            b.close()

        threading.Thread(target=serve, daemon=True).start()
        monkeypatch.setattr(f, "_connect_holder", lambda path: a)

    holder({"ok": False, "reason": "attached"})
    with pytest.raises(CctError, match=r"holder refused.*attached"):
        f._attach(24, 80)
    holder({"ok": True})
    with pytest.raises(CctError, match="sent no master fd"):
        f._attach(24, 80)
    # a reattach with replayed output split across two sends: every byte lands in the pane lane
    holder(
        {"ok": True, "engine_pid": 4242, "reattach": True, "replay_len": 10},
        fds=[m],
        extra=b"0123456789",
    )
    f._attach(24, 80)
    assert f.engine_pid == 4242 and f.holder_state == "attached" and f.from_engine is not None
    assert bytes(f.from_engine.buf) == b"0123456789"
    # cct-28: the FIRST step of the repaint nudge only; the true size follows RENUDGE later
    # (test_rol_07), because two resizes at once are one SIGWINCH and repaint nothing
    assert ptyhost._winsize(f.master) == (24, 79) and f._renudge > time.monotonic()
    # a holder that promised 10 replay bytes and closed after 4: what came is kept, no hang
    holder({"ok": True, "engine_pid": 4242, "replay_len": 10}, fds=[m], extra=b"0123")
    f._attach(24, 80)
    assert bytes(f.from_engine.buf) == b"0123"
    # the holder never binding is a loud failure naming the log
    monkeypatch.setattr(f, "_connect_holder", lambda path: None)
    with pytest.raises(CctError, match=r"did not bind .*holder\.log"):
        f._wait_holder("/x/y.holder", timeout=0.2)
    # PR-2: `superseded` and a holder that hangs up without a word (`gone`) are a PREDECESSOR on
    # its way out: wait for it, spawn our own holder, knock again — never die on the doorstep
    second = {}

    def fresh_holder(reply, fds=()):
        second.clear()
        a2, b2 = socket.socketpair()
        threading.Thread(
            target=lambda: (
                ptyhost._read_line(b2),
                socket.send_fds(b2, [json.dumps(reply).encode() + b"\n"], list(fds)),
                b2.close(),
            ),
            daemon=True,
        ).start()
        monkeypatch.setattr(f, "_wait_predecessor", lambda *_a, **_k: second.update(waited=True))
        monkeypatch.setattr(f, "_spawn_holder", lambda: second.update(spawned=True))
        monkeypatch.setattr(f, "_wait_holder", lambda path: a2)

    holder({"ok": False, "reason": "superseded"})
    fresh_holder({"ok": True, "engine_pid": 77}, fds=[m])
    f._attach(24, 80)
    assert second == {"waited": True, "spawned": True} and f.engine_pid == 77
    a, b = socket.socketpair()
    b.close()  # the holder closed its listener on us mid-shutdown: our connect is reset/EOF
    monkeypatch.setattr(f, "_connect_holder", lambda path: a)
    fresh_holder({"ok": True, "engine_pid": 78}, fds=[m])
    f._attach(24, 80)
    assert second == {"waited": True, "spawned": True} and f.engine_pid == 78
    # a second refusal after the fresh start IS fatal (nothing left to wait for)
    holder({"ok": False, "reason": "superseded"})
    fresh_holder({"ok": False, "reason": "superseded"})
    with pytest.raises(CctError, match=r"holder refused.*superseded"):
        f._attach(24, 80)
    # PR-2: _restore unlinks the control socket only while it is still OURS (by inode): a newer
    # face that bound the same path keeps its socket when the stranded old face exits
    path = ptyhost.sock_path(iso.cfg, f.args.ident)
    ptyhost.ensure_dir(iso.cfg)
    f.ctl = ptyhost._bind(path)
    f._ctl_id = ptyhost._file_id(path)
    successor = ptyhost._bind(path)
    f._restore()
    assert os.path.exists(path)  # not ours any more: untouched
    successor.close()
    f.ctl = ptyhost._bind(path)
    f._ctl_id = ptyhost._file_id(path)
    f._restore()
    assert ptyhost._file_id(path) is None  # ours: gone


def test_pty_06b_face_loop_edges_signals_holder_messages_and_ends(iso):
    f = _face(iso)
    # lanes over pipes
    e_r, e_w = os.pipe()  # "engine" output
    p_r, p_w = os.pipe()  # "pane"
    f.to_engine = ptyhost.Lane(os.pipe()[0], os.pipe()[1])
    f.from_engine = ptyhost.Lane(e_r, p_w)
    f.lanes = [f.to_engine, f.from_engine]
    f.master = e_r
    f.session = "u-face"
    # a signal arriving through the wakeup pipe ends the face with 128+n
    f._wake_r, f._wake_w = os.pipe()
    os.write(f._wake_w, b"\x0f")
    f._signalled = 15
    f._on_wake()
    assert (f.exit_code, f.exit_reason) == (143, "signal 15")
    f._end(0, "again")
    assert f.exit_code == 143
    f.exit_code = None
    f._check_ends()
    assert f.exit_code is None
    # holder messages: blocking (nothing yet), chatter, exited, shutdown, EOF
    a, b = socket.socketpair()
    a.setblocking(False)
    f.holder, f.holder_state = a, "attached"
    f._on_holder()
    b.sendall(b'{"other": 1}\nnot json\n')
    time.sleep(0.05)
    f._on_holder()
    assert f.exit_code is None
    b.sendall(b'{"shutdown": "superseded"}\n')
    time.sleep(0.05)
    f._on_holder()
    assert f._holder_shutdown == "superseded"
    b.close()
    time.sleep(0.05)
    f._on_holder()
    assert f.holder is None and f.holder_state == "shutdown" and not bus_pty_rows(iso)
    # the engine's tty closes with the holder gone on purpose: a quiet end
    os.close(e_w)
    f.from_engine.pull()
    assert f.from_engine.eof
    f._check_ends()
    assert (f.exit_code, f.exit_reason) == (0, "holder-shutdown:superseded") and not bus_pty_rows(
        iso
    )
    # ...and with NO word from the holder it is said out loud (engine_pid + state in the record)
    f.exit_code, f._holder_shutdown, f.engine_pid = None, "", 777
    f._check_ends()
    assert f.exit_code == 0 and f.exit_reason == "engine-gone-status-unknown"
    rows = bus_pty_rows(iso)
    assert rows[-1]["status"] == "engine-gone" and "engine_pid=777" in rows[-1]["text"]
    # a holder loss with the holder already gone is still recorded once
    f.holder = None
    f._holder_lost()
    assert bus_pty_rows(iso)[-1]["status"] == "holder-lost" and f.holder_state == "lost"
    # a holder still attached when the tty closes: wait for its status, then give up at 2 s
    f.exit_code = None
    c, d = socket.socketpair()
    f.holder = c
    f._eof_since = 0.0
    f._check_ends()
    assert f.exit_code is None and f._eof_since > 0
    f._check_ends()  # still inside the 2 s: keep waiting for the holder's status
    assert f.exit_code is None
    f._eof_since = time.monotonic() - 3
    f._check_ends()
    assert f.exit_reason == "engine-gone-status-unknown"
    # a holder socket that errors reads as lost
    f.exit_code = None
    f.holder = c
    c.close()
    f._on_holder()
    assert f.holder is None and f.holder_state == "lost"
    # the pane hanging up ends the face with 129 and leaves remain-on-exit alone
    f.exit_code = None
    f.from_engine = ptyhost.Lane(os.pipe()[0], os.pipe()[1])
    f.to_engine.eof = True
    f._check_ends()
    assert (f.exit_code, f.exit_reason) == (129, "pane-hangup")
    # the engine's exit status (via the holder) is drained then passed through; a signal is 128+n
    f.exit_code = None
    g_r, g_w = os.pipe()
    f.from_engine = ptyhost.Lane(g_r, os.pipe()[1])
    os.write(g_w, b"last words")
    os.close(g_w)
    f._engine_exited(-9)
    assert (f.exit_code, f.exit_reason) == (137, "engine-exited") and f.from_engine.written == 10
    # the source already at EOF with bytes still queued: they are pushed before leaving
    f.exit_code = None
    f.from_engine = ptyhost.Lane(os.pipe()[0], os.pipe()[1])
    f.from_engine.eof = True
    f.from_engine.buf += b"queued"
    f._engine_exited(2)
    assert f.exit_code == 2 and f.from_engine.written == 6 and not f.from_engine.buf


def test_pty_06c_face_control_socket_edges_and_inject_bookkeeping(iso, monkeypatch, tmp_path):
    f = _face(iso)
    f.to_engine = ptyhost.Lane(os.pipe()[0], os.pipe()[1])
    f.from_engine = ptyhost.Lane(os.pipe()[0], os.pipe()[1])
    f.lanes = [f.to_engine, f.from_engine]
    # accept on a socket that is not listening: swallowed
    f.ctl = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    f._accept()
    f.ctl.close()
    # a peer of another uid is closed without a word
    path = str(tmp_path / "c.sock")
    f.ctl = ptyhost._bind(path)
    f.ctl.setblocking(False)
    monkeypatch.setattr(ptyhost, "_peer_ok", lambda conn: False)
    cl = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    cl.connect(path)
    cl.sendall(b'{"op": "hello"}\n')
    time.sleep(0.05)
    f._accept()
    assert _closed(cl)
    cl.close()
    monkeypatch.undo()
    # an inject while the holder is lost and the engine is gone is refused by name
    p = subprocess.Popen(["true"])
    p.wait()
    f.holder, f.engine_pid = None, p.pid
    a, b = socket.socketpair()
    f._handle(a, {"op": "inject", "text": "x"})
    assert json.loads(b.recv(1000)) == {"ok": False, "reason": "holder-lost-no-engine"}
    # an injection the engine never reads is reported after 30 s with what went in (nothing)
    a, b = socket.socketpair()
    f.engine_pid = os.getpid()
    assert f._start_inject(a, {"op": "inject", "text": "slow"}) is True
    f.inject.started -= 31
    f.inject.mark = f.to_engine.written + 10**6
    f._tick_inject()
    rep = json.loads(b.recv(4000))
    assert (
        rep["ok"] and rep["written"] == 0 and rep["queued"] == len(PASTE_ON + b"slow" + PASTE_OFF)
    )
    assert rep["echo"] == "none" and rep["echo_ms"] is None and f.inject is None
    # an end with an injection in flight answers it before leaving
    a, b = socket.socketpair()
    assert f._start_inject(a, {"op": "inject", "text": "bye", "enter": False}) is True
    f._end(0, "engine-exited")
    assert json.loads(b.recv(4000))["enter"] is False and f.inject is None
    f._restore()
    assert not os.path.exists(ptyhost.sock_path(iso.cfg, "u-face"))


# ── PTY-07 — holder internals against fakes ────────────────────────────────
def _holder(iso, ident="u-holder"):
    h = ptyhost.Holder(iso.cfg, ident)
    ptyhost.ensure_dir(iso.cfg)
    return h


def test_pty_07_holder_tmux_drain_reap_and_step(iso, monkeypatch):
    h = _holder(iso)
    assert h._tmux("display-message") is None
    h.pane_id, h.tmux_sock = "%1", "/nonexistent"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    assert h._tmux("display-message") is None
    monkeypatch.undo()
    h.pane_id = ""
    # draining while unattached keeps the LAST DRAIN_KEEP bytes
    # a socketpair, not a pipe: under load the kernel shrinks a new pipe to 8 KiB (user pipe
    # pages over the soft limit) and the 60 KB write below then blocks the worker for good
    rs, ws = socket.socketpair()
    r, w = rs.fileno(), ws
    os.set_blocking(r, False)
    h.master = r
    h._drain()
    w.sendall(b"a" * 60000)
    h.srv = ptyhost._bind(ptyhost.holder_path(iso.cfg, h.ident))
    h._wake_r, h._wake_w = os.pipe()
    os.set_blocking(h._wake_r, False)
    h._step()
    assert len(h.buffer) == 60000
    w.sendall(b"b" * 10000)
    h._drain()
    assert bytes(h.buffer) == (b"a" * 60000 + b"b" * 10000)[-ptyhost.DRAIN_KEEP :]
    rs.close()
    ws.close()
    h._drain()
    h.master = -1
    # a wakeup with a signal pending: an announced shutdown, said on the bus (nothing to kill)
    os.write(h._wake_w, b"\x0f")
    h._signalled = 15
    h._step()
    assert (
        h.done == 0 and h.reason == "signal 15" and bus_pty_rows(iso)[-1]["status"] == "signal 15"
    )
    assert not os.path.exists(ptyhost.holder_path(iso.cfg, h.ident))
    # reaping a pid that is not our child: its status is lost, so it reads as a crash
    h2 = _holder(iso, "u-holder2")
    h2.srv = ptyhost._bind(ptyhost.holder_path(iso.cfg, h2.ident))
    h2._wake_r, h2._wake_w = os.pipe()
    h2.engine_pid = os.getpid()
    h2._step()
    assert (h2.done, h2.reason) == (0, "engine-exited")
    # a real child: reaped with its status, told to the attached face
    h3 = _holder(iso, "u-holder3")
    a, b = socket.socketpair()
    h3.face = a
    h3.engine_pid = os.spawnlp(os.P_NOWAIT, "sh", "sh", "-c", "exit 7")  # noqa: S606 — ours to reap
    wait_for(h3._reap, desc="reaped")
    assert (h3.done, h3.reason) == (0, "engine-exited")
    # first that it crashed (the face keeps the pane while its text is read), then the status
    assert b.recv(100) == b'{"dying": 7}\n{"exited": 7}\n' and b.recv(10) == b""


def test_pty_07b_holder_attach_edges_and_face_loss_branches(iso, monkeypatch):
    h = _holder(iso)
    # accept on a non-listening socket: swallowed; a foreign uid is closed without a word
    h.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    h._accept()
    h.srv.close()
    hp = ptyhost.holder_path(iso.cfg, h.ident)
    h.srv = ptyhost._bind(hp)
    monkeypatch.setattr(ptyholder, "_peer_ok", lambda conn: False)  # the holder's own reference
    cl = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    cl.connect(hp)
    cl.sendall(b"{}\n")
    h._accept()
    assert _closed(cl)
    monkeypatch.undo()
    cl = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # garbage: closed
    cl.connect(hp)
    cl.sendall(b"nope\n")
    h._accept()
    assert _closed(cl)
    # an attach that cannot start the engine answers why and ends the holder
    a, b = socket.socketpair()
    h._attach(a, {"op": "attach", "ident": h.ident})
    assert json.loads(b.recv(1000))["reason"].startswith("engine-start-failed")
    assert (h.done, h.reason) == (3, "engine-start-failed")
    # a reattach hands the master dup AND the buffered output; a dead client is tolerated
    m, s = os.openpty()
    h2 = _holder(iso, "u-h2")
    h2.master, h2.engine_pid, h2.launch, h2.buffer = m, os.getpid(), "tok", bytearray(b"replayed!")
    a, b = socket.socketpair()
    h2._attach(a, {"op": "attach", "ident": h2.ident, "launch": "tok", "face_pid": 7})
    msg, fds, _f, _a = socket.recv_fds(b, 65536, 1)
    head, _nl, rest = msg.partition(b"\n")
    reply = json.loads(head)
    assert reply["reattach"] and reply["replay_len"] == 9 and len(fds) == 1
    assert rest + (b.recv(100) if len(rest) < 9 else b"") == b"replayed!"
    assert (
        h2.face is a
        and h2.face_pid == 7
        and ptyhost.read_record(iso.cfg, h2.ident)["state"] == "attached"
    )
    os.close(fds[0])
    h2.face = None
    c, d = socket.socketpair()
    d.close()
    h2._attach(c, {"op": "attach", "ident": h2.ident, "launch": "tok"})
    assert h2.face is None  # the send failed: nothing attached, nothing broken
    # the face connection: blocking (nothing), chatter, an error, EOF → face lost
    a, b = socket.socketpair()
    a.setblocking(False)
    h2.face = a
    h2._on_face()
    b.sendall(b"chatter")
    time.sleep(0.05)
    h2._on_face()
    assert h2.face is a
    # face lost with the pane ALIVE under someone else: step aside, quietly
    fake = {"out": "0 999\n", "rc": 0}  # alive under a pane_pid we never attached under
    monkeypatch.setattr(h2, "_tmux", lambda *args: _cp(fake["rc"], fake["out"]))
    h2.engine_pid = 0
    b.close()
    time.sleep(0.05)
    h2._on_face()
    assert h2.face is None and h2.reason == "superseded-pane-alive"
    # face lost, pane dead, but no relaunch command: an announced, recorded shutdown
    h3 = _holder(iso, "u-h3")
    monkeypatch.setattr(h3, "_tmux", lambda *args: _cp(0, "1 0\n"))
    h3._face_lost()
    assert (
        h3.reason == "no-respawn-command"
        and bus_pty_rows(iso)[-1]["status"] == "no-respawn-command"
    )
    # a respawn tmux refuses ends the holder too; old respawn stamps age out of the window
    h4 = _holder(iso, "u-h4")
    h4.respawn_cmd = "cmd"
    calls = []

    def tmux4(*args):
        calls.append(args)
        return _cp(1 if args[0] == "respawn-pane" else 0, "1 0\n")

    monkeypatch.setattr(h4, "_tmux", tmux4)
    h4.respawns.append(time.monotonic() - ptyhost.RESPAWN_WINDOW - 5)
    h4._face_lost()
    assert h4.reason == "respawn-failed" and len(h4.respawns) == 1 and h4.respawn_total == 1
    # a socket that errors on read counts as the face gone
    h5 = _holder(iso, "u-h5")
    monkeypatch.setattr(h5, "_tmux", lambda *args: None)
    e, _g = socket.socketpair()
    e.close()
    h5.face = e
    h5._on_face()
    assert h5.reason == "pane-gone"
    # a FIRST attach without termios starts a real engine on the inner pty (here: `true`)
    h6 = _holder(iso, "u-h6")
    a, b = socket.socketpair()
    req = {"op": "attach", "ident": h6.ident, "launch": "t", "argv": ["true"], "face_pid": 1}
    req.update({"winsize": [24, 80], "termios": None, "cwd": iso.agent_root})
    h6._attach(a, req)
    msg, fds, _f, _a = socket.recv_fds(b, 65536, 1)
    assert json.loads(msg.partition(b"\n")[0])["reattach"] is False and len(fds) == 1
    os.close(fds[0])
    assert h6.engine_pid > 0 and h6.engine_start != ""
    wait_for(h6._reap, desc="true exited")
    assert json.loads(b.recv(100)) == {"exited": 0} and h6.done == 0
    # an engine that ignores the hangup AND the term: the shutdown escalates to KILL and still ends
    h7 = _holder(iso, "u-h7")
    h7.engine_pid = os.spawnlp(  # noqa: S606 — ours to reap
        os.P_NOWAIT, "sh", "sh", "-c", 'trap "" HUP TERM; while :; do sleep 0.2; done'
    )
    time.sleep(0.3)  # let the trap install
    h7._shutdown("stubborn")
    assert h7.engine_pid == 0 and h7.done == 0
    # _wait_engine: no engine → nothing to wait for; a non-child → cleared
    h5.engine_pid = 0
    h5._wait_engine(0.1)
    h5.engine_pid = os.getpid()
    h5._wait_engine(0.1)
    assert h5.engine_pid == 0


def test_pty_07c_the_holder_drops_its_socket_first_and_its_record_last(iso):
    """PR-2: the record outlives the socket — it is what a successor face and `_kill_and_wait`
    wait on while the engine is still going down; and the socket unlink is idempotent, so a
    later call never touches a successor's socket at the same path."""
    h = _holder(iso, "u-h8")
    hp = ptyhost.holder_path(iso.cfg, h.ident)
    h.srv = ptyhost._bind(hp)
    h.launch = "tok"
    h._write_record("attached")
    h._cleanup_sockets()
    assert not os.path.exists(hp) and h.srv is None
    assert ptyhost.read_record(iso.cfg, h.ident)["state"] == "attached"  # the record stays
    successor = ptyhost._bind(hp)  # a new pair bound the same path
    h._cleanup_sockets()
    assert os.path.exists(hp)  # not ours any more: untouched
    successor.close()
    os.unlink(hp)
    # a full shutdown with a live engine: socket gone, engine gone, RECORD STILL THERE
    h9 = _holder(iso, "u-h9")
    h9.srv = ptyhost._bind(ptyhost.holder_path(iso.cfg, h9.ident))
    h9.engine_pid = os.spawnlp(os.P_NOWAIT, "sleep", "sleep", "30")  # noqa: S606 — ours to reap
    h9.engine_start = ptyhost._proc_start(h9.engine_pid)
    h9._write_record("attached")
    assert ptyhost.engine_pid(iso.cfg, h9.ident) == h9.engine_pid
    h9._shutdown("superseded")
    assert not os.path.exists(ptyhost.holder_path(iso.cfg, h9.ident)) and h9.engine_pid == 0
    rec = ptyhost.read_record(iso.cfg, h9.ident)
    assert rec is not None and ptyhost.engine_pid(iso.cfg, h9.ident) is None  # named, and dead
    h9._cleanup_record()
    assert ptyhost.read_record(iso.cfg, h9.ident) is None


def test_pty_07d_a_dead_face_is_told_from_a_relaunched_pane_by_who_runs_it(iso, monkeypatch):
    """PTY-07d [U] (#112 PR-2) the kernel hands the holder a dead face's EOF at once; tmux flips
    `#{pane_dead}` on ITS loop, later under load. Read once, a plain crash shut the engine down
    as a supersession (PTY-14 in a full-suite run, 2026-11-09). So the holder tells the two apart
    by WHO runs the pane: the same pane_pid, not yet dead -> wait for tmux (bounded); a different
    pane_pid -> the pane was relaunched, step aside at the first look. And a face loss that ends
    the pen must not crash the step that delivered it: the listener is already gone."""
    monkeypatch.setattr(ptyholder, "FACE_REAP_GRACE", 0.3)
    queries = []

    def tmux_for(answers, respawn_rc=0):
        def _t(*args):
            if args[0] == "respawn-pane":
                return _cp(respawn_rc)
            queries.append(args[-1])
            return _cp(0, answers.pop(0) if len(answers) > 1 else answers[0])

        return _t

    # (a) the same pane_pid, not yet reaped, then dead: healed, after waiting for tmux
    h = _holder(iso, "u-h7")
    h.respawn_cmd, h.pane_pid = "cmd", "4242"
    monkeypatch.setattr(h, "_tmux", tmux_for(["0 4242\n", "0 4242\n", "1 4242\n"]))
    h._face_lost()
    assert h.reason == "" and h.respawn_total == 1 and len(queries) == 3
    assert queries[0] == "#{pane_dead} #{pane_pid}"
    # (b) a DIFFERENT pane_pid with the pane alive: the supersession, told at the first look
    h = _holder(iso, "u-h8")
    h.respawn_cmd, h.pane_pid = "cmd", "4242"
    queries.clear()
    monkeypatch.setattr(h, "_tmux", tmux_for(["0 7777\n"]))
    h._face_lost()
    assert h.reason == "superseded-pane-alive" and h.respawn_total == 0 and len(queries) == 1
    # (c) the same pane_pid never reaped: the grace bounds the wait, then the holder steps aside
    h = _holder(iso, "u-h9")
    h.respawn_cmd, h.pane_pid = "cmd", "4242"
    queries.clear()
    monkeypatch.setattr(h, "_tmux", tmux_for(["0 4242\n"]))
    t0 = time.monotonic()
    h._face_lost()
    assert h.reason == "superseded-pane-alive" and 0.3 <= time.monotonic() - t0 < 2
    assert len(queries) > 3
    # (d) a face loss that ENDS the pen, delivered through _step: the listener is gone by the
    # time control returns to the step, which must not ask it anything more (23 retained holder
    # logs ended in an AttributeError traceback before this pin; nothing read them)
    h = _holder(iso, "u-h10")
    h.srv = ptyhost._bind(ptyhost.holder_path(iso.cfg, h.ident))
    h._wake_r, h._wake_w = os.pipe()
    monkeypatch.setattr(h, "_tmux", tmux_for(["0 7777\n"]))
    a, b = socket.socketpair()
    a.setblocking(False)
    h.face, h.face_pid = a, 5
    b.close()
    h._step()
    assert (h.done, h.reason, h.srv) == (0, "superseded-pane-alive", None)
    assert not os.path.exists(ptyhost.holder_path(iso.cfg, h.ident))
    os.close(h._wake_r)
    os.close(h._wake_w)


# ── PTY-10 — boot: three processes, two ptys, one pen ──────────────────────
def test_pty_10_face_holder_engine_boot_with_the_pane_as_viewport(iso):
    pen = launch(iso, "boot")
    rec = pen.record()
    h = pen.hello()
    face, holder, engine = pen.face_pid(), rec["holder_pid"], rec["engine_pid"]
    assert h["pid"] == face and h["engine_pid"] == engine and h["ident"] == pen.ident
    assert h["launch"] == pen.token and h["holder"] == "attached" and h["session"] == pen.name
    # the holder is the engine's PARENT (it alone gets the exit status) and a session leader of
    # its own (no terminal hangup reaches it); the face is the pane's process
    assert ppid_of(engine) == holder and ppid_of(face) != holder
    assert ppid_of(1 << 30) == -1  # no such process: the harness says so instead of raising
    assert rec["state"] == "attached" and rec["face_pid"] == face and rec["launch"] == pen.token
    assert rec["engine_argv"][0] == DUMMY and rec["session"] == pen.name and rec["respawns"] == 0
    # the engine's controlling tty is the INNER pty, not the pane's
    tty_of = lambda p: os.readlink(f"/proc/{p}/fd/0")  # noqa: E731
    assert tty_of(engine) != tty_of(face) and tty_of(engine).startswith("/dev/pts/")
    # identity is the process: 0700 dir, 0600 sockets, nothing listening on a port
    assert stat.S_IMODE(os.stat(iso.cfg.pty_dir).st_mode) == 0o700
    for p in (pen.sock, pen.holder_sock):
        st = os.stat(p)
        assert stat.S_ISSOCK(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600
    # the dummy's launch record carries the same pid and a transcript under the sandbox
    launch_rec = wait_for(lambda: iso.dummy_launch(pen.sid), desc="dummy launch record")
    assert launch_rec["pid"] == engine


def _winsize(iso, sid):
    p = os.path.join(iso.dummy_state, f"winsize-{sid}.json")
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def fake_attach(pen, launch):
    """A second face knocking on the holder's attach socket; returns the holder's reply."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    s.connect(pen.holder_sock)
    req = {
        "op": "attach",
        "ident": pen.ident,
        "launch": launch,
        "argv": [DUMMY],
        "cwd": pen.iso.agent_root,
        "winsize": [24, 80],
        "termios": None,
        "pane_id": "%999",
        "tmux_socket": "",
        "session": pen.name,
        "face_pid": os.getpid(),
        "respawn": "true",
    }
    s.sendall(json.dumps(req).encode() + b"\n")
    msg, fds, _f, _a = socket.recv_fds(s, 65536, 1)
    s.close()
    assert (
        not fds
    )  # a fake attach is only ever REFUSED; a master dup here would be a leak and a lie
    return json.loads(msg.partition(b"\n")[0])


def transcript_lines(iso, sid):
    tp = iso.transcript_path(iso.agent_root, sid)
    if not os.path.exists(tp):
        return []
    with open(tp, encoding="utf-8") as fh:
        return [json.loads(ln) for ln in fh if ln.strip()]


# ── PTY-11 — tier 1: the face dies, the holder heals it, same engine ───────
def test_pty_11_a_face_crash_is_healed_by_the_holder_with_the_same_engine(iso):
    pen = launch(iso, "facecrash")
    engine, holder, face0 = pen.engine_pid(), pen.holder_pid(), pen.face_pid()
    pen.type("before crash")
    pen.wait_received("before crash")
    os.kill(face0, signal.SIGKILL)
    wait_for(
        lambda: pen.face_pid() not in (0, face0) and not pen.pane_dead(), desc="face respawned"
    )
    pen.wait_live()
    # the pane's new pid shows BEFORE the holder rewrites its record (face_pid 0 in between,
    # still "attached" from the old face): wait for the record to name the new face (failed in a
    # loaded full gate: `0 == <face_pid>`)
    wait_for(lambda: (pen.record() or {}).get("face_pid") == pen.face_pid(), desc="record updated")
    # the SAME engine (pid, transcript, conversation) under the SAME holder; one respawn recorded
    assert pen.engine_pid() == engine and alive(engine) and pen.holder_pid() == holder
    assert pen.record()["respawns"] == 1 and pen.record()["face_pid"] == pen.face_pid() != face0
    assert pen.hello()["pid"] == pen.face_pid() and pen.hello()["engine_pid"] == engine
    # ...and it still carries bytes both ways: a typed line is answered by the same conversation
    pen.type("after crash")
    pen.wait_received("after crash")
    wait_for(
        lambda: "echo: after crash" in iso.pane_text(pen.name), desc="echo painted after respawn"
    )
    assert transcript_lines(iso, "no-such-sid") == []  # no transcript yet reads as no lines
    users = [r for r in transcript_lines(iso, pen.sid) if r.get("type") == "user"]
    assert [u["message"]["content"] for u in users] == ["before crash", "after crash"]
    assert not bus_pty_rows(iso)  # a healed crash is not an incident: nothing on the bus


# ── PTY-12 — tier 2: the holder dies, a NEW holder adopts the live engine (M23 D13b) ──
def test_pty_12_a_holder_crash_is_said_out_loud_and_a_new_holder_adopts_the_engine(iso):
    pen = launch(iso, "holdercrash")
    engine, holder = pen.engine_pid(), pen.holder_pid()
    assert ptyhost.engine_pid(iso.cfg, pen.ident) == engine
    os.kill(holder, signal.SIGKILL)
    rows = wait_for(
        lambda: [r for r in bus_pty_rows(iso) if r["status"] == "holder-lost"] or None,
        desc="loud record",
    )
    # architect note (a): the record carries the engine pid + the last known state for a postmortem
    assert rows[-1]["to"] == pen.name and rows[-1]["priority"] == "high"
    assert f"engine_pid={engine}" in rows[-1]["text"] and "holder=lost" in rows[-1]["text"]
    assert "human_pending=0" in rows[-1]["text"] and "hints=" in rows[-1]["text"]
    assert f"cct restart {pen.name}" in rows[-1]["text"]
    # ...and then a replacement holder takes the SAME engine over: supervised again
    adopted = wait_for(
        lambda: [r for r in bus_pty_rows(iso) if r["status"] == "holder-readopted"] or None,
        desc="readopt record",
    )
    assert f"adopted the engine (pid {engine})" in adopted[-1]["text"]
    assert pen.hello()["holder"] == "attached" and alive(engine)
    # hello() answers as soon as the new holder attaches; the record can still name the killed one
    wait_for(lambda: pen.holder_pid() not in (None, holder), desc="record names the new holder")
    assert pen.engine_pid() == engine
    assert pen.record()["engine_pid"] == engine and alive(pen.holder_pid())
    pen.type("still here")
    pen.wait_received("still here")
    wait_for(lambda: "echo: still here" in iso.pane_text(pen.name), desc="echo after readopt")
    # a face crash now heals as in tier 1: the new holder respawns it, the engine is untouched
    face0 = pen.face_pid()
    os.kill(face0, signal.SIGKILL)
    wait_for(lambda: pen.face_pid() not in (0, face0) and not pen.pane_dead(), desc="face respawn")
    pen.wait_live()
    assert pen.engine_pid() == engine and alive(engine)
    # the engine ends: the adopted holder notices (no status to collect), the pane closes
    os.kill(engine, signal.SIGTERM)
    wait_for(lambda: pen.name not in iso.live_sessions(), desc="pane closed after the engine exit")
    wait_for(lambda: pen.record() is None, desc="the new holder cleaned up")
    assert not os.path.exists(ptyhost.exited_path(iso.cfg, pen.ident)), "unknown status is no /exit"


# ── PTY-13 — supersession: a face from another launch is refused, the old engine shut down ──
def test_pty_13_a_face_from_another_launch_is_refused_and_the_old_engine_shut_down(iso):
    pen = launch(iso, "supersede")
    engine, holder = pen.engine_pid(), pen.holder_pid()
    # control: a second face of the SAME launch while one is attached is refused and changes nothing
    assert fake_attach(pen, launch=pen.token) == {"ok": False, "reason": "attached"}
    assert alive(engine) and alive(holder) and pen.hello()["engine_pid"] == engine
    pen.type("still mine")
    pen.wait_received("still mine")
    # a DIFFERENT launch token: the pane was re-launched in place; attaching it to the old engine
    # would silently keep the old account. Refused, and the old pair is taken down.
    assert fake_attach(pen, launch="launch-2") == {"ok": False, "reason": "superseded"}
    wait_for(lambda: not alive(engine) and not alive(holder), desc="old engine + holder gone")
    assert not os.path.exists(pen.holder_sock) and pen.record() is None
    assert "Traceback" not in pen.holder_log()  # an announced shutdown ends the holder CLEANLY
    # the stranded face ends quietly (an ANNOUNCED shutdown is not a holder loss); the pane closes
    wait_for(lambda: pen.name not in iso.live_sessions(), desc="old pane closed")
    assert not [r for r in bus_pty_rows(iso) if r["status"] in ("holder-lost", "engine-gone")]


# ── PTY-14 — the respawn bound: a storm ends the pen loudly and leaves a dead pane ──
def test_pty_14_a_respawn_storm_ends_the_pen_loudly_and_leaves_a_dead_pane(iso):
    pen = launch(iso, "storm")
    engine, holder = pen.engine_pid(), pen.holder_pid()
    for i in range(ptyhost.RESPAWN_MAX):
        face = pen.face_pid()
        os.kill(face, signal.SIGKILL)
        wait_for(
            lambda face=face: pen.face_pid() not in (0, face) and not pen.pane_dead(),
            desc=f"respawn {i + 1}",
        )
        pen.wait_live()
        assert pen.record()["respawns"] == i + 1
    assert pen.engine_pid() == engine and alive(engine)  # five crashes healed, same engine
    os.kill(pen.face_pid(), signal.SIGKILL)  # the sixth inside the window is the storm
    wait_for(lambda: not alive(engine) and not alive(holder), desc="storm shutdown")
    assert "Traceback" not in pen.holder_log()  # the storm ends the holder CLEANLY, not by a crash
    rows = wait_for(
        lambda: [r for r in bus_pty_rows(iso) if r["status"] == "respawn-storm"] or None,
        desc="storm record",
    )
    assert (
        f"engine_pid={engine}" in rows[-1]["text"] and f"cct restart {pen.name}" in rows[-1]["text"]
    )
    assert f"respawns={ptyhost.RESPAWN_MAX}" in rows[-1]["text"]
    # the pane stays, DEAD, by design: its screen is the postmortem
    assert pen.name in iso.live_sessions() and pen.pane_dead()
    assert not os.path.exists(pen.holder_sock) and pen.record() is None


# ── PTY-15 — tier 3: both die at once → the engine dies, as today ──────────
def test_pty_15_both_dying_at_once_takes_the_engine_down_as_today(iso):
    pen = launch(iso, "tier3")
    engine, holder, face = pen.engine_pid(), pen.holder_pid(), pen.face_pid()
    os.kill(holder, signal.SIGKILL)
    os.kill(face, signal.SIGKILL)
    wait_for(lambda: not alive(engine), desc="engine gone with both its holders")
    assert pen.pane_dead()  # remain-on-exit kept the pane; nothing is left to respawn it


# ── PTY-16 — architect note (b): a dead pane is RENDERED dead, never working ──
def test_pty_16_a_dead_pane_classifies_as_dead_pane_in_every_reader(iso):
    pen = launch(iso, "deadpane")
    iso.write_mapping(pen.name, engine="dummy", uuid=pen.sid, cwd=iso.agent_root)
    world = World(iso.cfg)
    assert monitor.classify(iso.cfg, world, pen.name) == "idle"  # the control: alive reads idle
    os.kill(pen.holder_pid(), signal.SIGKILL)
    os.kill(pen.face_pid(), signal.SIGKILL)
    wait_for(pen.pane_dead, desc="pane dead")
    assert "❯" in iso.pane_text(
        pen.name
    )  # the screen STILL shows the prompt a text read calls idle
    assert monitor.classify(iso.cfg, world, pen.name) == "dead-pane"
    rows = json.loads(iso.run("top", "--json", check=0).stdout)
    assert next(r for r in rows if r["name"] == pen.name)["state"] == "dead-pane"
    r = iso.run("send", pen.name, "anyone home?", check=3)
    assert "DEAD" in r.stderr and "NOT typed" in r.stderr
    assert not [x for x in pen.received() if "anyone home" in x["text"]]


# ── PTY-20 — byte transparency, both directions ────────────────────────────
def test_pty_20_bytes_pass_both_ways_untouched_and_in_order(iso):
    pen = launch(iso, "bytes")
    pen.type("--dash ünïcode ✓ ok")
    recs = pen.wait_received("--dash")
    assert recs[-1]["text"] == "--dash ünïcode ✓ ok"
    wait_for(lambda: "echo: --dash ünïcode ✓ ok" in iso.pane_text(pen.name), desc="echo painted")
    # a body larger than any pty buffer, in ONE injection: every byte, in order, one message
    big = "".join(f"line {i:04d} " + "x" * 60 + "\n" for i in range(1200))  # ~85 KiB
    r = pen.inject(big)
    assert r["ok"]
    # THE RECEIPT IS AN ACCOUNTING CLAIM, NOT A SPEED CLAIM, and the old `queued == 0` made it the
    # second one by accident. `queued` is `mark - lane.written` at the moment `_finish_inject`
    # runs, and the ONLY path that reports it non-zero is the 30-SECOND bail-out in ptyhost
    # ("the engine is not reading: report what went in"). So `queued == 0` asserted that an 85 KiB
    # drain FINISHES INSIDE A FIXED WALL-CLOCK DEADLINE -- a claim about this box's speed, wearing
    # a state assertion's clothes. Measured 2026-11-10 on a contended box: queued=10461 of 85200,
    # i.e. 87.7% drained, so the run was progressing and ran out of clock. That 30s is NOT
    # per-test tunable, so the test could not ask for enough clock, only demand the box be fast.
    # cct-master ruled (owner cct-pty-dev being out of tokens) that the bail-out is an
    # engine-not-reading SAFETY VALVE and not a contract a test may assert against, and that
    # ptyhost itself stays untouched.
    #
    # NOTHING IS LOST BY WAITING: `Lane.push` is driven by `want_write()`, which is
    # `bool(self.buf) and not self.broken` and does NOT consult `self.inject`, so the lane keeps
    # draining after the receipt is sent and no byte is dropped. The receipt is a progress
    # snapshot, so what is still true of it at ANY drain rate is that it accounts for every byte.
    assert r["written"] + r["queued"] == len(PASTE_ON) + len(big.encode()) + len(PASTE_OFF) + 1
    # AND THE CONTRACT IS ASSERTED BELOW, WHERE IT ALWAYS WAS: every byte arrives, in order, as
    # ONE message. That is the invariant this test is named for, it is strictly stronger than the
    # receipt check, and its wait_for carries a per-test timeout -- the knob the receipt lacks. A
    # genuinely stalled engine still FAILS here, so nothing is weakened: only the clock moved out
    # of the assertion and into a bound the test is allowed to choose.
    recs = wait_for(
        lambda: [x for x in pen.received() if "line 1199" in x["text"]] or None,
        desc="big paste",
        timeout=40,
    )
    assert recs[-1]["text"] == big.rstrip("\n") and recs[-1]["raw"].startswith(PASTE_ON_S)


# ── PTY-21 — SIGWINCH: a pane resize reaches the engine's tty ──────────────
def test_pty_21_a_pane_resize_reaches_the_engine_tty(iso):
    pen = launch(iso, "winch", size=(100, 30))
    assert _winsize(iso, "no-such-sid") is None  # the harness reads "not yet" as None
    rec = wait_for(lambda: _winsize(iso, pen.sid), desc="boot winsize")
    assert (rec["rows"], rec["cols"]) == (30, 100)
    assert iso.tmux("resize-window", "-t", f"={pen.name}:", "-x", "120", "-y", "40").returncode == 0
    rec = wait_for(
        lambda: (w := _winsize(iso, pen.sid)) and w["count"] >= 2 and w["cols"] == 120 and w,
        desc="resized winsize",
    )
    assert (rec["rows"], rec["cols"]) == (40, 120)


# ── PTY-21b — a SIGWINCH burst must not kill the engine (the PTY-11/14 flake, root-caused) ──
def test_pty_21b_a_sigwinch_burst_never_crashes_the_engine(iso):
    """PTY-21b [I] the PTY-11/14 flake, found by #140's crash seam during PR-3's gate runs: the
    face sends TWO SIGWINCH nudges on every reattach, and the dummy's handler wrote a PID-NAMED
    tmp then os.replace'd it -- a second signal landing inside that window ran a NESTED handler
    that replaced the same tmp away, the outer replace raised FileNotFoundError, and the engine
    exited 1 (holder log: `engine pid=N exited code=1` right after `face attached
    (reattach=True)`; then `pen attached` timed out). Load-dependent through the face; driven
    DIRECTLY here as the face does it: PAIRS of SIGWINCH back to back, each pair from an idle
    handler (a 2 ms gap) -- the first wakes the handler, the second lands inside it. A
    continuous burst does NOT reproduce it (the pending signal coalesces and runs after); the
    pair shape was measured to crash the pre-fix dummy at 0-50 us spacing every time. Pinned:
    no crash file, the engine alive and still answering through the pen, the winsize record
    moved. CONTROL: on the pre-fix dummy this produced the crash file with that exact traceback
    (3/3 runs before the fix landed)."""
    pen = launch(iso, "winchburst")
    engine = pen.engine_pid()
    wait_for(lambda: _winsize(iso, pen.sid), desc="boot winsize")
    crash = os.path.join(iso.dummy_state, f"crash-{engine}.txt")
    for i in range(800):
        # a dead engine (the pre-fix outcome) is not the error to report: the crash file below is
        with contextlib.suppress(ProcessLookupError):
            os.kill(engine, signal.SIGWINCH)
            if i % 2:  # alternate back-to-back with a ~20 us spin: both spacings re-enter
                t = time.perf_counter() + 2e-5
                while time.perf_counter() < t:
                    pass
            os.kill(engine, signal.SIGWINCH)
        time.sleep(0.002)
    time.sleep(0.2)  # let a dying engine finish writing its crash file
    assert not os.path.exists(crash), open(crash).read()
    assert alive(engine) and pen.engine_pid() == engine
    pen.type("still here")
    pen.wait_received("still here")
    assert _winsize(iso, pen.sid)["count"] >= 2  # the handler ran, more than at boot
    assert "Traceback" not in pen.holder_log() and "exited" not in pen.holder_log()


# ── PTY-22/31 — OSC passthrough + the hint channel ─────────────────────────
def test_pty_22_osc_title_and_status_pass_through_and_are_served_as_hints(iso):
    pen = launch(iso, "osc", env={"DUMMY_OSC_STATUS": "1"})
    reply = wait_for(
        lambda: (x := pen.status()) and x["hints"].get("status") == {"state": "idle"} and x,
        desc="idle hint",
    )
    assert set(reply) == {"ok", "hints"}  # hints live under `hints`; no top-level state claim
    assert reply["hints"]["title"] == f"dummy:{pen.sid}" and reply["hints"]["title_ts"] > 0
    # passthrough: tmux saw the same title, so the bytes reached the pane untouched
    title = iso.tmux("display-message", "-p", "-t", f"={pen.name}:", "#{pane_title}").stdout.strip()
    assert title == f"dummy:{pen.sid}"
    text = iso.pane_text(pen.name)
    assert "7501" not in text and "]2;" not in text  # and never leaked into the visible text
    pen.type("turn")
    wait_for(
        lambda: pen.status()["hints"]["status_ts"] > reply["hints"]["status_ts"], desc="hint moved"
    )


# ── PTY-23 — the receipt: bytes + echo, and nothing more ───────────────────
def test_pty_23_an_inject_receipt_reports_bytes_and_echo_and_nothing_more(iso):
    pen = launch(iso, "receipt")
    chunk = len(PASTE_ON) + len(b"hello pen") + len(PASTE_OFF) + 1
    r = pen.inject("hello pen")
    assert (
        r["ok"] and r["written"] == chunk and r["queued"] == 0 and r["enter"] and r["cleared"] == 0
    )
    assert r["echo"] == "observed" and isinstance(r["echo_ms"], int) and r["human_pending"] == 0
    assert set(r) == {
        "ok",
        "written",
        "queued",
        "enter",
        "cleared",
        "echo",
        "echo_ms",
        "submitted",
        "enter_retries",
        "human_pending",
        "ts",
    }
    recs = pen.wait_received("hello pen")
    assert recs[-1]["text"] == "hello pen" and recs[-1]["raw"].startswith(PASTE_ON_S)
    # enter=False types without submitting; the human's Enter later submits exactly that
    r2 = pen.inject("no enter yet", enter=False)
    assert (
        r2["ok"]
        and not r2["enter"]
        and r2["written"] == chunk + len("no enter yet") - len("hello pen") - 1
    )
    time.sleep(0.4)
    assert not [x for x in pen.received() if "no enter yet" in x["text"]]
    pen.type("")
    recs = pen.wait_received("no enter yet")
    assert recs[-1]["text"] == "no enter yet"
    # refusals are answers, not silence
    assert pen.request({"op": "inject"}) == {"ok": False, "reason": "no-text"}
    assert pen.request({"op": "nope"}) == {"ok": False, "reason": "unknown-op"}


def test_pty_23b_a_receipt_is_not_a_turn(iso):
    pen = launch(iso, "noturn", env={"BUSY_FOREVER": "1"}, ready=False)
    wait_for(lambda: "esc to interrupt" in iso.pane_text(pen.name), desc="busy painted")
    pen.wait_live()
    r = pen.inject("into the void")
    assert (
        r["ok"] and r["written"] > 0 and r["echo"] == "observed"
    )  # the tty echoed; the engine even read it
    pen.wait_received("into the void")
    time.sleep(0.5)
    assert not [
        x for x in transcript_lines(iso, pen.sid) if x.get("type") == "user"
    ]  # no turn happened
    # the verdict still comes from the pane, exactly as before the pen existed
    assert monitor.classify(iso.cfg, World(iso.cfg), pen.name) == "cooking"


# ── PTY-24 — a human draft refuses the pen until cleared ───────────────────
def test_pty_24_a_human_draft_refuses_the_pen_until_cleared(iso):
    pen = launch(iso, "draft")
    pen.type("my draft", enter=False)
    wait_for(lambda: pen.probe()["human_pending"] == len("my draft"), desc="draft counted")
    r = pen.inject("agent message")
    assert (
        r["ok"] is False
        and r["reason"] == "human-pending"
        and r["human_pending"] == len("my draft")
    )
    assert r["human_last_ts"] > 0
    time.sleep(0.3)
    assert not [x for x in pen.received() if "agent message" in x["text"]]
    assert "my draft" in iso.pane_text(pen.name)  # the draft is untouched on the input line
    # clear=True: one C-u per pending line, then the message; the engine never sees the draft
    r = pen.inject("agent message", clear=True)
    assert r["ok"] and r["cleared"] == 1 and r["human_pending"] == 0
    recs = pen.wait_received("agent message")
    assert recs[-1]["text"] == "agent message" and "my draft" not in recs[-1]["text"]
    # a human's own Enter clears the count; so does Ctrl-U
    pen.type("typed line")
    pen.wait_received("typed line")
    assert pen.probe()["human_pending"] == 0
    pen.type("half", enter=False)
    wait_for(lambda: pen.probe()["human_pending"] == 4, desc="half counted")
    iso.tmux("send-keys", "-t", f"={pen.name}:", "C-u")
    wait_for(lambda: pen.probe()["human_pending"] == 0, desc="C-u cleared")


# ── PTY-30 — a lying status hint changes no verdict ────────────────────────
def test_pty_30_a_lying_status_hint_changes_no_verdict(iso):
    pen = launch(
        iso,
        "liar",
        env={"DUMMY_OSC_STATUS": "1", "DUMMY_OSC_LIE": "1", "BUSY_SECONDS": "30"},
        ready=False,
    )
    wait_for(lambda: "esc to interrupt" in iso.pane_text(pen.name), desc="busy painted")
    pen.wait_live()
    hints = wait_for(lambda: (h := pen.status()["hints"]) and h.get("status") and h, desc="hint")
    assert hints["status"] == {"state": "idle"}  # the engine's own claim
    assert (
        monitor.classify(iso.cfg, World(iso.cfg), pen.name) == "cooking"
    )  # cct's verdict: the pane
    assert pen.probe()["hints"]["status"] == {"state": "idle"}  # served, labelled, unused


# ── PTY-17 — a normal engine exit: status transparent, pane closes, nothing left behind ──
def test_pty_17_the_engine_exit_status_passes_through_and_the_pen_cleans_up(iso):
    ef = os.path.join(iso.state_dir, "exit-143")
    pen = launch(iso, "exit143", exit_file=ef)
    engine, holder = pen.engine_pid(), pen.holder_pid()
    os.kill(engine, signal.SIGTERM)  # a signal death: 128 + 15, as a shell would report it
    wait_for(lambda: pen.name not in iso.live_sessions(), desc="pane closed on engine exit")
    assert open(ef).read().strip() == "143"
    wait_for(lambda: not alive(holder), desc="holder exits after reaping")
    assert (
        not os.path.exists(pen.holder_sock)
        and not os.path.exists(pen.sock)
        and pen.record() is None
    )
    assert not bus_pty_rows(iso)  # a clean end is not an incident
    # a plain non-zero exit (the engine refusing to start) passes through unchanged too
    ef1 = os.path.join(iso.state_dir, "exit-1")
    pen1 = launch(iso, "exit1", "--resume", str(uuid.uuid4()), exit_file=ef1, ready=False)
    wait_for(
        lambda: pen1.name not in iso.live_sessions(),
        desc="pane closed on engine refusal",
        timeout=20,
    )
    assert open(ef1).read().strip() == "1"


# ── PTY-18 — signals: a TERM to the face ends the session (as killing the engine does today);
#              a TERM to the holder is an announced shutdown, said on the bus ──
def test_pty_18_a_signalled_face_exit_ends_the_session_and_a_holder_sigterm_is_announced(iso):
    pen = launch(iso, "sigface")
    engine, holder, face0 = pen.engine_pid(), pen.holder_pid(), pen.face_pid()
    os.kill(face0, signal.SIGTERM)
    # only an UNSIGNALLED death (SIGKILL, a crash, the OOM killer) is a crash to heal: a face told
    # to terminate exits 143, lets the pane close, and the holder finds no pane and stops the engine
    wait_for(lambda: pen.name not in iso.live_sessions(), desc="pane closed on face SIGTERM")
    wait_for(lambda: not alive(engine) and not alive(holder), desc="pair down")
    assert not bus_pty_rows(iso)  # an ordered end is not an incident
    # the holder is told to stop: it says so on the bus (with the engine pid), takes the engine
    # down, tells the face, and the face ends QUIETLY — an announced shutdown is not a holder loss
    pen2 = launch(iso, "sigholder")
    engine2, holder2 = pen2.engine_pid(), pen2.holder_pid()
    os.kill(holder2, signal.SIGTERM)
    wait_for(lambda: not alive(engine2) and not alive(holder2), desc="pair down")
    rows = wait_for(
        lambda: [r for r in bus_pty_rows(iso) if r["status"] == "signal 15"] or None, desc="record"
    )
    assert f"engine_pid={engine2}" in rows[-1]["text"] and rows[-1]["to"] == pen2.name
    wait_for(lambda: pen2.name not in iso.live_sessions(), desc="pane closed")
    assert not [r for r in bus_pty_rows(iso) if r["status"] in ("holder-lost", "engine-gone")]


# ── PTY-19 — the pane goes away under the pair (kill-session, or a foreign respawn) ──
def test_pty_19_a_pane_that_goes_away_or_is_taken_over_ends_the_pair_quietly(iso):
    # kill-session (today's `cct kill`): the face dies with the pane, the holder finds no pane
    pen = launch(iso, "killed")
    engine, holder = pen.engine_pid(), pen.holder_pid()
    assert iso.tmux("kill-session", "-t", f"={pen.name}").returncode == 0
    wait_for(lambda: not alive(engine) and not alive(holder), desc="pair down after kill-session")
    assert not os.path.exists(pen.holder_sock) and pen.record() is None
    # a FOREIGN command respawned into our pane: not ours any more, the pair steps aside
    pen2 = launch(iso, "takenover")
    engine2, holder2 = pen2.engine_pid(), pen2.holder_pid()
    assert iso.tmux("respawn-pane", "-k", "-t", f"={pen2.name}:", "sleep 300").returncode == 0
    wait_for(lambda: not alive(engine2) and not alive(holder2), desc="pair down after takeover")
    assert pen2.name in iso.live_sessions() and not pen2.pane_dead()  # the stranger keeps the pane
    assert not bus_pty_rows(iso)  # neither is an incident of the pen's making


# ── PTY-25 — the control socket refuses garbage without dying ──────────────
def test_pty_25_garbage_on_the_control_socket_is_closed_not_served_and_the_face_lives(iso):
    pen = launch(iso, "garbage")
    for payload in (b"not json\n", b"[1, 2]\n", b"\x00" * 2048):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect(pen.sock)
        s.sendall(payload)
        assert s.recv(100) == b""  # closed, no reply
        s.close()
    s = socket.socket(
        socket.AF_UNIX, socket.SOCK_STREAM
    )  # an EMPTY request is answered, not acted on
    s.settimeout(5)
    s.connect(pen.sock)
    s.shutdown(socket.SHUT_WR)
    assert json.loads(s.recv(200).partition(b"\n")[0]) == {"ok": False, "reason": "unknown-op"}
    s.close()
    with pytest.raises(CctError, match="closed without answering"):
        ptyhost.request(pen.sock, [1], timeout=5.0)  # a non-dict body: closed, unanswered
    assert pen.hello()["ident"] == pen.ident  # still serving
    # a bad request on the HOLDER's socket is answered, not acted on
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(pen.holder_sock)
    s.sendall(json.dumps({"op": "attach", "ident": "someone-else"}).encode() + b"\n")
    assert json.loads(s.recv(1000).partition(b"\n")[0]) == {"ok": False, "reason": "bad-request"}
    s.close()
    assert alive(pen.holder_pid()) and pen.hello()["holder"] == "attached"
    holder = pen.holder_pid()
    os.kill(pen.engine_pid(), signal.SIGTERM)  # a clean end: the holder reaps, exits, cleans up
    wait_for(lambda: pen.name not in iso.live_sessions() and not alive(holder), desc="pair ended")


# ── PTY-26 — one injection at a time; echo 'none' when the TUI paints nothing ──
def test_pty_26_a_second_inject_while_one_is_in_flight_is_refused_and_a_silent_tui_reads_echo_none(
    iso,
):
    # cbreak + no echo for the whole window (the real-TUI shape): the kernel echoes nothing and
    # the dummy paints nothing until the turn ends, so the echo watch runs to its timeout
    pen = launch(
        iso, "busyinj", env={"BUSY_SECONDS": "20", "DUMMY_NARROW_FOOTER": "1"}, ready=False
    )
    wait_for(lambda: "auto mode on" in iso.pane_text(pen.name), desc="footer painted")
    pen.wait_live()
    import threading

    out = {}

    def first():
        out["first"] = pen.inject("slow one", echo_timeout=2.5)

    t = threading.Thread(target=first)
    t.start()
    wait_for(lambda: pen.probe()["inject_busy"], desc="first inject in flight")
    assert pen.inject("second") == {"ok": False, "reason": "inject-busy"}
    t.join(10)
    r = out["first"]
    assert r["ok"] and r["echo"] == "none" and r["echo_ms"] >= 2400 and r["written"] > 0
    assert not pen.probe()["inject_busy"]


# ── PTY-27 — a collapsing TUI: the echo is the placeholder, and that is what is reported ──
def test_pty_27_a_paste_collapsing_tui_reports_echo_placeholder(iso):
    pen = launch(iso, "collapse", env={"DUMMY_PASTE_COLLAPSE": "1"})
    r = pen.inject("line one\nline two", echo_timeout=3.0)
    assert r["ok"] and r["echo"] == "placeholder"
    recs = pen.wait_received("line one")
    assert recs[-1]["text"] == "line one\nline two"


# ── PTY-27b — the echo watch in-process: needle, placeholder, nothing ──────
def test_pty_27b_the_echo_watch_names_needle_placeholder_and_silence_in_process(iso):
    """PTY-27 proves the placeholder verdict end to end through a tmux-spawned pair whose
    coverage flush races the fixture teardown; this pins the face's watcher verdicts where
    nothing is reaped (the branch's coverage was otherwise flush-timing luck under load)."""
    f = _face(iso)
    a, b = socket.socketpair()
    try:
        f.inject = ptyhost._Inject(
            conn=a, mark=0, size=17, enter=False, cleared=0, needle="line one", echo_timeout=3.0
        )
        f._watch_echo(b"\x1b[2K> \x1b[1m[Pasted text #1 +1 lines]\x1b[0m")  # a collapsing TUI
        assert f.inject.echo == "placeholder"
        f.inject.echo, f.inject.seen = "none", ""
        f._watch_echo(b"> line o")  # the needle may arrive in pieces
        assert f.inject.echo == "none"
        f._watch_echo(b"ne\r\n")
        assert f.inject.echo == "observed"
        f.inject.echo, f.inject.seen = "none", ""
        f._watch_echo(b"thinking\xe2\x80\xa6")
        assert f.inject.echo == "none" and f.inject.seen == "thinking\u2026"
        f.inject.seen = "x" * (ptyhost.OSC_MAX + 5)
        f._watch_echo(b"[Pasted text #2 +9 lines]")  # the window is bounded, and still read
        assert f.inject.echo == "placeholder" and len(f.inject.seen) == ptyhost.OSC_MAX
    finally:
        a.close()
        b.close()


# ── PTY-28 — the verbs refuse wrong shapes loudly ──────────────────────────
def test_pty_28_the_face_needs_a_tty_and_the_holder_its_cct_dir(iso):
    r = iso.run("pty-host", "--ident", "x", "--launch", "t", "--", "true", check=1)
    assert "stdin is not a tty" in r.stderr
    r = iso.run("pty-host", "--ident", "x", "true", check=1)
    assert "missing `--`" in r.stderr
    r = iso.run(
        "_pty-holder", "x", check=3
    )  # the pinned-verb refusal is rc 3, like every orphan guard
    assert "--cct-dir" in r.stderr
    r = iso.run("_pty-holder", "--cct-dir", iso.cct_dir, check=1)
    assert "_pty-holder <ident>" in r.stderr
    assert "pty-host" in iso.run("--help", check=0).stdout


# ── PTY-31 — a newer launch of the same ident: wait for the old pair, then start fresh ──
def test_pty_31_a_face_of_a_newer_launch_waits_for_the_old_pair_then_starts_fresh(iso):
    name = iso.name("takeover")
    stubborn = ["sh", "-c", 'trap "" HUP TERM; while :; do sleep 0.1; done']
    argv = [CCT_BIN, "pty-host", "--ident", name, "--launch", "launch-1", "--", *stubborn]
    r = iso.tmux(
        "new-session", "-d", "-s", name, "-c", iso.agent_root, "-x", "80", "-y", "24",
        shlex.join(argv),
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    old = Pen(iso, name, name, "", "launch-1")
    old.wait_live()
    engine1, holder1 = old.engine_pid(), old.holder_pid()
    time.sleep(0.3)  # let the trap install: this engine ignores HUP and TERM
    # a NEWER launch of the same ident (what an in-place `switch` is): its face knocks on the live
    # holder, is refused `superseded`, and the holder takes its engine down — HUP and TERM ignored,
    # SIGKILL ~3 s in. The new face must WAIT for that, not start on top of it.
    pen = launch(iso, "takeover-new", ident=name, token="launch-2", ready=False)  # noqa: S106 — a supersession token, not a secret
    iso.wait_ready(pen.name, timeout=20)
    pen.wait_live()
    assert not alive(engine1) and not alive(holder1)  # gone BEFORE the new pen was live
    rec = pen.record()
    assert rec["launch"] == "launch-2" and rec["engine_pid"] != engine1
    assert rec["holder_pid"] != holder1
    pen.type("fresh start")
    pen.wait_received("fresh start")
    # the stranded old face ended quietly (an announced shutdown): its pane closed, nothing loud
    wait_for(lambda: name not in iso.live_sessions(), desc="old pane closed")
    assert pen.hello()["launch"] == "launch-2"  # and its exit did not take OUR socket with it
    assert not [r for r in bus_pty_rows(iso) if r["status"] in ("holder-lost", "engine-gone")]


def test_pty_31b_wait_predecessor_waits_on_the_record_pids_and_gives_up_loudly(iso):
    import threading

    f = _face(iso)
    ident = f.args.ident
    ptyhost.ensure_dir(iso.cfg)
    f._wait_predecessor(timeout=0)  # no record: nothing to wait for (timeout 0 raises if it waits)
    holder = subprocess.Popen(["sleep", "30"])
    engine = subprocess.Popen(["sleep", "30"])
    rec = {
        "ident": ident,
        "holder_pid": holder.pid,
        "holder_start": ptyhost._proc_start(holder.pid),
        "engine_pid": engine.pid,
        "engine_start": ptyhost._proc_start(engine.pid),
    }
    try:
        write_json_atomic(ptyhost.record_path(iso.cfg, ident), rec)
        # terminate AND reap (a holder waitpid()s its engine; an unreaped zombie still "exists")
        threading.Timer(0.3, lambda: (engine.terminate(), engine.wait())).start()
        threading.Timer(0.7, lambda: (holder.terminate(), holder.wait())).start()
        t0 = time.monotonic()
        f._wait_predecessor()
        assert time.monotonic() - t0 >= 0.6  # the HOLDER's death released it, not the engine's
    finally:
        engine.terminate()
        holder.terminate()
        engine.wait()
        holder.wait()
    f._wait_predecessor(timeout=0)  # the record is stale now (both dead): no wait
    stuck = subprocess.Popen(["sleep", "30"])
    try:
        rec.update(engine_pid=stuck.pid, engine_start=ptyhost._proc_start(stuck.pid))
        write_json_atomic(ptyhost.record_path(iso.cfg, ident), rec)
        with pytest.raises(CctError, match=f"earlier pty-host for '{ident}' is still holding"):
            f._wait_predecessor(timeout=0.3)
    finally:
        stuck.terminate()
        stuck.wait()


def test_pty_hard_timeout_fails_a_test_stuck_in_a_blocking_syscall():
    # the conftest `_hard_timeout` guard: a read nobody will ever answer ends as a failure
    r, w = os.pipe()
    try:
        signal.setitimer(signal.ITIMER_REAL, 0.2)
        with pytest.raises(pytest.fail.Exception, match="hard timeout"):
            os.read(r, 1)
    finally:
        os.close(r)
        os.close(w)


# ── M23 D13b — the adoption refusals and the fallbacks, against fakes ──────
def test_pty_adopt_refuses_what_it_cannot_prove(iso):
    h = _holder(iso, "u-adopt")
    r, w = os.pipe()
    me = os.getpid()
    req = {
        "launch": "l",
        "argv": [DUMMY],
        "adopt": {"engine_pid": me, "engine_start": "not-my-start"},
    }
    with pytest.raises(ValueError, match="without a master"):
        h._adopt_engine(req, [])
    with pytest.raises(ValueError, match="not the engine"):  # a recycled pid is not the engine
        h._adopt_engine(req, [r])
    with pytest.raises(OSError):  # the refused master was closed, not leaked
        os.fstat(r)
    req["adopt"]["engine_start"] = ptyhost._proc_start(me)
    h._adopt_engine(req, [w])
    assert h.adopted and h.engine_pid == me and h.master == w and h.launch == "l"
    # alive and the same process: nothing to reap; a changed start means it is gone (a crash)
    assert h._reap() is False
    h.engine_start = "changed"
    h.face = None
    h.pane_id = ""
    assert h._reap() is True and h.done == 0 and h.clean_exit is False
    # the shutdown wait on a pid we cannot wait(2) polls it instead
    h.adopted, h.engine_pid = True, me
    t0 = time.monotonic()
    h._wait_engine(0.15)
    assert time.monotonic() - t0 >= 0.1 and h.engine_pid == me
    child = subprocess.Popen(["sleep", "30"])
    h.engine_pid = child.pid
    child.kill()
    child.wait()
    h._wait_engine(2.0)
    assert h.engine_pid == 0
    # a bad request that carries a descriptor: answered, and the descriptor is closed
    hp = ptyhost.holder_path(iso.cfg, h.ident)
    h.srv = ptyhost._bind(hp)
    cl = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    cl.settimeout(5)
    cl.connect(hp)
    r2, w2 = os.pipe()
    socket.send_fds(cl, [b'{"op": "attach", "ident": "someone-else"}\n'], [r2])
    h._accept()
    assert json.loads(cl.recv(1000).partition(b"\n")[0]) == {"ok": False, "reason": "bad-request"}
    cl.close()
    h.srv.close()
    os.close(r2)
    os.close(w2)


def test_pty_recv_request_reads_a_long_line_in_pieces_and_bounds_it():
    a, b = socket.socketpair()
    a.sendall(b"x" * 70000)
    a.sendall(b"y\n")
    head, fds = ptyhost._recv_request(b)
    assert head.endswith(b"y\n") and len(head) == 70002 and fds == []
    a.sendall(b"z" * 5000)
    with pytest.raises(CctError, match="exceeds"):
        ptyhost._recv_request(b, limit=100)


def test_pty_readopt_stays_quiet_when_there_is_nothing_to_adopt_or_no_holder_starts(
    iso, monkeypatch
):
    f = ptyhost.Face(
        iso.cfg, ptyhost.parse_face_args(["--ident", "u-ra", "--launch", "l", "--", DUMMY])
    )
    f.engine_pid, f.master = 0, -1
    f._readopt()  # no engine: nothing to adopt
    f.engine_pid, f.master = os.getpid(), 5
    monkeypatch.setattr(ptyhost, "_alive", lambda pid: False)
    f._readopt()  # a dead engine is not adopted
    monkeypatch.undo()
    monkeypatch.setattr(f, "_spawn_holder", lambda: (_ for _ in ()).throw(OSError("no fork")))
    f.holder_state = "lost"
    f._readopt()  # the spawn failed: the loud holder-lost row already said it; state unchanged
    assert f.holder is None and f.holder_state == "lost"
    # a holder that refuses leaves it the same way, and the echoed master is closed
    c, d = socket.socketpair()
    closed = []
    monkeypatch.setattr(f, "_spawn_holder", lambda: None)
    monkeypatch.setattr(f, "_wait_holder", lambda *a, **k: c)
    monkeypatch.setattr(f, "_attach_req", lambda rows, cols: {})
    monkeypatch.setattr(f, "stdin_fd", 0, raising=False)
    monkeypatch.setattr(ptyhost, "_winsize", lambda fd: (24, 80))
    monkeypatch.setattr(f, "_knock", lambda conn, req, give=-1: ({"ok": False}, [], b""))
    f._readopt()
    assert f.holder is None and closed == []
    r, w = os.pipe()
    monkeypatch.setattr(
        f, "_knock", lambda conn, req, give=-1: ({"ok": True, "holder_pid": 9}, [w], b"")
    )
    f._readopt()
    assert f.holder is c and f.holder_state == "attached"
    with pytest.raises(OSError):
        os.fstat(w)
    d.close()
    os.close(r)


def test_pty_knock_hands_the_master_over_with_the_request(iso):
    f = _face(iso)
    a, b = socket.socketpair()
    b.sendall(b'{"ok": true, "holder_pid": 5}\n')  # the holder's answer, waiting for us
    r, w = os.pipe()
    reply, fds, rest = f._knock(a, {"op": "attach"}, give=w)
    assert reply == {"ok": True, "holder_pid": 5} and fds == [] and rest == b""
    msg, got, _flags, _addr = socket.recv_fds(b, 1000, 1)
    assert json.loads(msg) == {"op": "attach"} and len(got) == 1
    os.write(got[0], b"x")  # the passed descriptor is the very pipe we gave
    assert os.read(r, 1) == b"x"
    for fd in (r, w, got[0]):
        os.close(fd)
    a.close()
    b.close()


def test_pty_a_split_escape_sequence_is_forwarded_whole_never_as_a_lone_escape():
    """cct-master deaf 1 h 45 min: a focus-out report (ESC [ O) split across two reads reached
    Claude as a lone ESC = the Escape key, which aborted the just-submitted turn and put the
    prompt text back in the input box."""
    sr, sw = os.pipe()
    dr, dw = os.pipe()
    try:
        lane = ptyhost.Lane(sr, dw, esc_hold=0.2)
        os.write(sw, b"hi\x1b")
        lane.pull()
        assert lane.hold_remaining() > 0 and not lane.want_write()  # the ESC waits for its rest
        os.write(sw, b"[O")
        lane.pull()
        assert lane.hold_remaining() == 0 and lane.want_write()
        lane.push()
        assert os.read(dr, 64) == b"hi\x1b[O"  # ONE write, the whole report
        # a real Escape press (nothing follows) is only delayed, never lost
        os.write(sw, b"\x1b")
        lane.pull()
        assert not lane.want_write()
        time.sleep(0.25)
        assert lane.want_write()
        lane.push()
        assert os.read(dr, 64) == b"\x1b"
        # a lane without a hold (the engine -> face direction) forwards at once
        out = ptyhost.Lane(sr, dw)
        os.write(sw, b"\x1b")
        out.pull()
        assert out.want_write()
    finally:
        for fd in (sr, sw, dr, dw):
            os.close(fd)


def test_pty_a_terminal_report_cut_by_our_own_clear_is_not_a_human_draft():
    """N1 (cct-master deaf, #910 again): ESC | clear() | `[?1;2c` left pending=6 because
    clear() wiped the half-parsed report. The parser's position survives cct's own clear."""
    t = ptyhost.ComposeTracker()
    t.feed(b"\x1b")
    t.clear()
    t.feed(b"[?1;2c")
    assert t.pending == 0 and bytes(t.raw) == b""
    t.feed(b"\x1b")
    t.clear()
    t.feed(b"[O")  # the focus report whose ESC arrived in an earlier read
    assert t.pending == 0
    t.feed(b"\x1b[")
    t.clear()
    t.feed(b"I")
    assert t.pending == 0


def test_pty_a_report_split_across_reads_is_never_a_draft():
    """N2 (case A): reads cut anywhere inside ESC [ O, and `[` `O` typed by a human are text."""
    for cut in (1, 2):
        t = ptyhost.ComposeTracker()
        seq = b"\x1b[O"
        t.feed(seq[:cut])
        t.feed(seq[cut:])
        assert t.pending == 0
    t = ptyhost.ComposeTracker()
    t.feed(b"[")
    t.feed(b"O")
    assert t.pending == 2  # no ESC ever seen: it is what the human typed


def test_pty_a_refused_draft_capture_counts_toward_the_stuck_box_escalation(iso, monkeypatch):
    """cct-master: 22 sends parked behind a 'draft' and nobody was told, because only the tmux
    refusal path called boxstuck.note_refusal."""
    from types import SimpleNamespace

    from cct import boxstuck, ptydraft

    seen = []
    monkeypatch.setattr(boxstuck, "note_refusal", lambda cfg, world, name: seen.append(name))
    monkeypatch.setattr(
        ptyhost, "request", lambda sock, req, timeout=0: {"ok": False, "reason": "x"}
    )
    world = SimpleNamespace(cfg=iso.cfg)
    with pytest.raises(ptyhost.PenRefusedError):
        ptydraft.send_stashed(world, "stuckbox", "/nosock", "hello")
    assert seen == ["stuckbox"]


def _later(monkeypatch, seconds):
    real = time.time()
    monkeypatch.setattr(time, "time", lambda: real + seconds)


def test_pty_an_osc_without_its_terminator_does_not_swallow_later_typing(monkeypatch):
    """clear() no longer resets the parser, so a stalled OSC must expire by time or every later
    keystroke would vanish into _seq and cct could type over a human's text."""
    t = ptyhost.ComposeTracker()
    t.feed(b"\x1b]11;rgb:0000")  # the BEL / ST never arrives
    _later(monkeypatch, 2.0)
    t.feed(b"hello")
    assert t.pending == len(b"]11;rgb:0000") + 5  # the stalled bytes are text, then the typing
    assert bytes(t.raw).endswith(b"hello")


def test_pty_a_paste_without_its_end_marker_does_not_hide_later_typing(monkeypatch):
    t = ptyhost.ComposeTracker()
    t.feed(b"\x1b[200~pasted")
    assert t.pending == 6 and t.paste
    _later(monkeypatch, 2.0)
    t.feed(b"typed")
    assert not t.paste and t.pending == 11


def test_pty_a_report_arriving_within_the_bound_is_still_one_report(monkeypatch):
    t = ptyhost.ComposeTracker()
    t.feed(b"\x1b")
    _later(monkeypatch, 0.2)
    t.feed(b"[?1;2c")
    assert t.pending == 0


def test_pty_own_typed_text_in_the_box_is_never_a_human_draft(iso, monkeypatch):
    """cct-master: cct's own message sat un-submitted in the box (an Escape put it back); a 2-byte
    tracker count plus 'attached client' sent every later send down the draft-stash path, which
    refused for 1 h 45. Text cct typed moments ago takes the residue path instead."""
    from types import SimpleNamespace

    from cct import messaging, ptydraft

    old = "[from a@b] the earlier message that was typed and never submitted"
    messaging._note_typed(iso.cfg, "ownbox", old)
    pane = f"────\n❯ {old}\n────\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
    tmux = SimpleNamespace(
        capture_pane=lambda n, scrollback=0: pane, has_human_client=lambda n: True
    )
    world = SimpleNamespace(cfg=iso.cfg, tmux=tmux)
    calls = []
    monkeypatch.setattr(ptyhost, "probe", lambda sock: {"human_pending": 2})
    monkeypatch.setattr(ptyhost, "typed", lambda sock, t: calls.append(("typed", t)) or {})
    monkeypatch.setattr(ptydraft, "send_stashed", lambda *a, **k: calls.append(("stash",)) or {})
    monkeypatch.setattr(messaging, "_pty_residue", lambda *a, **k: calls.append(("residue",)))
    messaging._pty_inject(world, "ownbox", "/s", "next message", cfg=iso.cfg)
    assert ("stash",) not in calls and ("residue",) in calls
    # a DIFFERENT text in the box is a human draft: the stash path, as before
    pane2 = "────\n❯ something a human is typing\n────\n  ⏵⏵ bypass permissions on\n"
    tmux.capture_pane = lambda n, scrollback=0: pane2
    calls.clear()
    messaging._pty_inject(world, "ownbox", "/s", "next message", cfg=iso.cfg)
    assert ("stash",) in calls


def _silent_face(tmp_path, reply: bytes | None):
    """A unix socket that reads one request line and answers `reply` (None: just closes)."""
    import socket
    import threading

    path = str(tmp_path / "f.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)

    def serve():
        c, _ = srv.accept()
        c.makefile("rb").readline()
        if reply is not None:
            c.sendall(reply)
        c.close()
        srv.close()

    threading.Thread(target=serve, daemon=True).start()
    return path


@pytest.mark.parametrize("reply", [None, b"\n", b"not json\n", b"[1]\n"])
def test_pty_req_1_a_lost_inject_answer_may_have_been_typed(tmp_path, reply):
    """W3: after a successful send the missing/garbled reply proves nothing about the engine."""
    path = _silent_face(tmp_path, reply)
    with pytest.raises(CctError) as ei:
        ptyhost.request(path, {"op": "inject", "text": "x"}, timeout=2.0)
    assert ei.value.exit_code == 3 and getattr(ei.value, "maybe_typed", False) is True


def test_pty_req_2_a_refused_connect_or_a_non_inject_is_not_maybe_typed(tmp_path):
    with pytest.raises(CctError) as ei:
        ptyhost.request(str(tmp_path / "none.sock"), {"op": "inject", "text": "x"}, timeout=1.0)
    assert ei.value.exit_code == 3 and not getattr(ei.value, "maybe_typed", False)
    path = _silent_face(tmp_path, None)
    with pytest.raises(CctError) as ei2:
        ptyhost.request(path, {"op": "hello"}, timeout=2.0)
    assert not getattr(ei2.value, "maybe_typed", False)


def test_pty_form_typed_raises_a_held_refusal_that_names_the_form(monkeypatch):
    from cct import ptyhost

    monkeypatch.setattr(
        ptyhost,
        "inject",
        lambda *a, **k: {"ok": False, "reason": "human-pending", "form_open": "permission"},
    )
    from cct import netoutbox

    monkeypatch.setattr(netoutbox, "typing_started", lambda: None)
    with pytest.raises(ptyhost.PenRefusedError, match="'permission' form is open") as e:
        ptyhost.typed("sock", "hi")
    assert e.value.form_open == "permission" and e.value.reason == "human-pending"


def test_pty_typed_a_refusal_without_a_form_keeps_the_old_reasons(monkeypatch):
    from cct import netoutbox

    monkeypatch.setattr(netoutbox, "typing_started", lambda: None)
    for rep, text in (
        ({"ok": False, "reason": "human-pending", "human_pending": 3}, "human draft"),
        ({"ok": False, "reason": "inject-busy"}, "refused the injection"),
    ):
        monkeypatch.setattr(ptyhost, "inject", lambda *a, _r=rep, **k: _r)
        with pytest.raises(ptyhost.PenRefusedError, match=text) as e:
            ptyhost.typed("sock", "hi")
        assert not hasattr(e.value, "form_open")
