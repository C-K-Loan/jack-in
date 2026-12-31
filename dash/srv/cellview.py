"""srv.cellview: the picture of a browser cell's desktop, from the cell to one browser; in control also the human's
keys and pointer to the cell.

One view = one websocket, one child (`cct-enter --view`) and ONE thread: `_run` waits for both sides with `select` and does all
the reading and writing itself. So nothing is fed by two threads, and nothing is read while a frame is written: there is no
queue anywhere, a flood of the cell stays in the cell's own pipe. The rules for the bytes are in srv/rfb.py and srv/ws.py.

A view starts only with a ticket: 32 random bytes, good once, for 30 s, for one cell, one mode and one peer. Only its hash is
kept. The mode is `watch` or `control`; an open view never changes it. However control ends, `_run` lets go of every key and
button that is still down. A dash that is killed cannot: then the cell's X server releases the keys itself, and the buttons
when the next control starts (TigerVNC 1.12, read in its source).
"""

import hashlib
import os
import secrets
import select
import socket
import subprocess
import threading
import time
from typing import NamedTuple

from srv import rfb, ws

CHUNK = 65536  # the most that is read at once
TICK_S = 0.25  # the limits are looked at this often, also when no byte arrives
FRAME_S = 0.2  # at most 5 pictures a second
LIVE_S = 10.0  # how often the cell's setting is read again
BATCH = 2048  # bytes for the cell that are written at once, about; a pipe takes up to 4096 whole or not at all
RELEASE_S = 1.0  # the wait for room in the cell's pipe, to let go of the keys
QUIT_S, KILL_S = 3.0, 2.0  # for the child to end by itself, then after a signal
MAX_VIEWS, MAX_WAITING = 3, 4  # in the whole dash: views, and sockets that have not shown a ticket
MAX_TICKETS, TICKET_S = 8, 30.0
STDERR_MAX = 4096  # in a whole view
REFUSED_S = 60.0  # at most one audit row for refused tickets in this time


class Mode(NamedTuple):
    """The limits of a view, in seconds."""

    view: float  # the whole view
    idle: float  # without a key or a pointer message
    ping: float
    silent: float  # without any byte of the browser
    write: float  # a browser that does not take its bytes for this long is gone
    frames: int  # of the browser a second, pings and empty ones too


# In control a browser that is lost without a word holds its keys down for `silent` + `write` = 20 s at most.
MODES = {
    "watch": Mode(view=3600.0, idle=float("inf"), ping=20.0, silent=60.0, write=10.0, frames=400),
    "control": Mode(view=600.0, idle=60.0, ping=5.0, silent=15.0, write=5.0, frames=600),
}


class End(Exception):
    """The view ends. The text is ours and may be shown."""


class Tickets:
    """The open tickets, by hash."""

    def __init__(self, clock=time.monotonic):
        self.clock, self._lock, self._open = clock, threading.Lock(), {}

    def _drop_old(self):
        now = self.clock()
        self._open = {k: v for k, v in self._open.items() if v[2] > now}

    def make(self, cell, peer, mode="watch"):
        """A new ticket for `cell` (org, fleet), this peer and this mode, or None when too many are open."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._drop_old()
            if len(self._open) >= MAX_TICKETS:
                return None
            self._open[self._hash(token)] = ((cell, mode), peer, self.clock() + TICKET_S)
        return token

    def take(self, token, peer):
        """(cell, mode) of a good ticket, else None. The ticket is gone after this look, right or wrong."""
        with self._lock:
            self._drop_old()
            what, owner, _ = self._open.pop(self._hash(token), (None, None, 0))
        return what if owner == peer else None

    @staticmethod
    def _hash(token):
        return hashlib.sha256(token.encode("utf-8", "replace")).digest()


class Slots:
    """How many views and waiting sockets there are. A view counts until its child is reaped."""

    def __init__(self):
        self._lock, self._cells, self._waiting = threading.Lock(), set(), 0

    def wait(self):
        """True when one more socket may wait for its ticket."""
        with self._lock:
            if self._waiting >= MAX_WAITING:
                return False
            self._waiting += 1
            return True

    def waited(self):
        with self._lock:
            self._waiting -= 1

    def _why(self, cell):
        if cell in self._cells:
            return "somebody watches this cell already"
        return "too many views are open" if len(self._cells) >= MAX_VIEWS else ""

    def busy(self, cell):
        """Why no view of `cell` could start now, or ""."""
        with self._lock:
            return self._why(cell)

    def enter(self, cell):
        """"" when a view of `cell` may start (and now counts), else why not."""
        with self._lock:
            why = self._why(cell)
            if not why:
                self._cells.add(cell)
            return why

    def leave(self, cell):
        with self._lock:
            self._cells.discard(cell)


class Refusals:
    """At most one audit row per minute for refused tickets, with the count since the last one."""

    def __init__(self, clock=time.monotonic):
        self.clock, self._lock, self._n, self._next = clock, threading.Lock(), 0, clock()

    def note(self):
        """The number to write in a row now, or 0 for no row."""
        with self._lock:
            self._n += 1
            if self.clock() < self._next:
                return 0
            n, self._n, self._next = self._n, 0, self.clock() + REFUSED_S
            return n


class Browser:
    """The browser's websocket."""

    def __init__(self, sock, clock=time.monotonic):
        self.sock, self.clock = sock, clock
        self.sent, self.heard = 0, clock()
        self._frames = ws.Reader()
        self.use("watch")

    def use(self, mode):
        """The limits of this mode."""
        self.mode, limits = mode, MODES[mode]
        self._rate = rfb.Rate(limits.frames, "the browser sends too much", self.clock)
        self.sock.settimeout(limits.write)  # for a whole `sendall`; reads happen only when select says so

    def send(self, kind, payload=b""):
        self.sock.sendall(ws.frame(kind, payload))
        self.sent += len(payload)

    def read(self):
        """The messages that are complete now; pings are answered and pongs dropped here."""
        data = self.sock.recv(CHUNK)
        if not data:
            raise End("the browser went away")
        self.heard = self.clock()
        got = []
        for kind, body in self._frames.feed(data):
            self._rate.take()
            if kind == "close":
                raise End("the browser closed the view")
            if kind == "ping":
                self.send("pong", body)
            elif kind != "pong":
                got.append((kind, body))
        return got


class _Bridge:
    """The two protocol ends and what lies between them."""

    def __init__(self, browser, child, clock):
        self.browser, self.child, self.clock = browser, child, clock
        self.control, self.used = browser.mode == "control", clock()  # when a key or the pointer was used last
        self.unsent, self.cut = b"", False  # messages the cell's pipe refused; True = it took a part of one
        self.cell, self.viewer = rfb.Cell(clock), None
        self.want, self.full = False, True  # the first request is for the whole screen
        self.next_at, self.busy = 0.0, 0.0

    def check(self):
        self.cell.check()
        if self.viewer:
            self.viewer.check()

    def ask(self):
        """The next picture, when the browser wants one, the last is written and its pause is over."""
        now = self.clock()
        if self.want and not self.cell.asked and now >= self.next_at:
            self.cell.request(self.full)
            self.want = self.full = False
            self.next_at = now + FRAME_S
        self._tell()

    def _tell(self):
        """Write to the cell what waits for it: whole messages, few enough that the pipe takes all of them or none."""
        data = self.cell.take()
        if data:
            took = self.child.stdin.write(data)  # never blocks: see `serve`
            if took != len(data):
                self.unsent, self.cut = data, bool(took)
                raise End("the cell does not read")

    def let_go(self):
        """Control is over, whatever the reason: release every key and button. Raises nothing."""
        if not self.control or not self.cell.ready or self.cut:
            return
        self.cell.release()
        try:
            if select.select([], [self.child.stdin], [], RELEASE_S)[1]:
                self.child.stdin.write(self.unsent + self.cell.take())
        except OSError:  # the cell is gone, and its keys with it
            pass

    def from_browser(self):
        for kind, body in self.browser.read():
            if kind != "data" or self.viewer is None:
                raise End("the browser sends a message that is not allowed")
            for event in self.viewer.feed(body):
                if event[0] == "want":
                    self.want, self.full = True, self.full or event[1]
                elif event[0] != "ready":
                    self.used = self.clock()
                    (self.cell.key if event[0] == "key" else self.cell.pointer)(*event[1:])
                    if len(self.cell.out) >= BATCH:
                        self._tell()
        if self.viewer and not self.cell.asked:  # only the handshake answers here
            self._flush()

    def from_cell(self):
        data = os.read(self.child.stdout.fileno(), CHUNK)
        if not data:
            raise End("the cell's desktop ended")
        start, asked = self.clock(), self.cell.asked
        for event in self.cell.feed(data):
            if event[0] == "ready":
                self.viewer = rfb.Viewer(self.cell.size, self.clock, self.control)
                if self.control:  # a button may still be down since a dash that was killed
                    self.cell.release()
                self._flush()
            elif event[0] == "update":
                self.viewer.update(event[1])
            else:
                self.viewer.rect(*event[1:])
        if asked and not self.cell.asked:
            self._flush()
        if asked:
            self.busy += self.clock() - start
        if asked and not self.cell.asked:  # the picture is written: a pause as long as it took
            self.next_at, self.busy = max(self.next_at, self.clock() + self.busy), 0.0

    def _flush(self):
        data = self.viewer.take()
        if data:
            self.browser.send("data", data)


def _run(browser, child, live, noise, clock):
    """Serve the view until something raises."""
    bridge = _Bridge(browser, child, clock)
    try:
        _loop(bridge, live, noise)
    finally:
        bridge.let_go()


def _loop(bridge, live, noise):
    browser, child, clock = bridge.browser, bridge.child, bridge.clock
    limits, now = MODES[browser.mode], clock()
    end, ping_at, live_at = now + limits.view, now + limits.ping, now + LIVE_S
    out, err = child.stdout.fileno(), child.stderr.fileno()
    fds = [browser.sock, out, err]
    while True:
        now = clock()
        if now >= end:
            raise End("the time of this view is up")
        if now - bridge.used >= limits.idle:
            raise End("no key and no pointer for a minute")
        if now - browser.heard >= limits.silent:
            raise End("the browser is silent")
        if now >= live_at:
            why = live()
            if why:
                raise End(why)
            live_at = clock() + LIVE_S
        if now >= ping_at:
            browser.send("ping")
            ping_at = now + limits.ping
        bridge.check()
        bridge.ask()
        ready = select.select(fds, [], [], TICK_S)[0]
        if err in ready:
            data = os.read(err, CHUNK)
            noise += data
            if len(noise) > STDERR_MAX:
                del noise[STDERR_MAX:]
                raise End("the cell writes too many errors")
            if not data:
                fds.remove(err)
        if browser.sock in ready:
            bridge.from_browser()
        if out in ready:
            bridge.from_cell()


def _end_child(child, log, done):
    """Close the child's pipes and reap it; `done` is called when it is gone, however long that takes.

    The child is root's `sudo`: a signal may be refused, then the closed pipes and the timeout in cct-enter end it.
    """
    for pipe in (child.stdin, child.stdout, child.stderr):
        try:
            pipe.close()
        except OSError:
            pass
    try:
        child.wait(QUIT_S)
    except subprocess.TimeoutExpired:
        try:
            child.terminate()
        except OSError:
            pass
        try:
            child.wait(KILL_S)
        except subprocess.TimeoutExpired:
            log(f"the view's child {child.pid} does not end; its place stays taken until it does")

            def reap():
                child.wait()
                done()

            threading.Thread(target=reap, name="cellview-reap", daemon=True).start()
            return
    done()


def hop(argv, env):
    """Start the hop from `/`, as every hop of cct: the cell's user cannot enter the caller's folder."""
    pipe = subprocess.PIPE
    return subprocess.Popen(argv, cwd="/", env=env, stdin=pipe, stdout=pipe, stderr=pipe, bufsize=0)


def serve(browser, spawn, live, audit, log, done, clock=time.monotonic, mode="watch"):
    """One whole view on an open websocket. Nothing starts without its start row in the audit. Whatever happens: both
    sides are closed, the child is reaped, `done` frees the place and the end row is written. Returns the reason, a fixed text of ours."""
    begun, child, noise, why = clock(), None, bytearray(), "internal error"
    try:
        browser.use(mode)
        audit({"event": "start"})
        child = spawn()
        os.set_blocking(child.stdin.fileno(), False)  # a cell that never reads would hold this thread for ever
        _run(browser, child, live, noise, clock)
    except (End, rfb.RfbError, ws.WsError) as e:
        why = str(e)
    except OSError as e:
        why = "the connection broke"
        log(f"view: {type(e).__name__}")
    except Exception as e:  # noqa: BLE001  the text of an unknown error is for the log only
        log(f"view: {type(e).__name__}: {e!r}")
    finally:
        hang_up(browser.sock)
        try:
            if child is None:
                done()
            else:
                _end_child(child, log, done)
        finally:
            if noise:
                log(f"view, the cell's stderr: {bytes(noise)!r}")
            audit({"event": "end", "why": why, "seconds": round(clock() - begun), "bytes": browser.sent})
    return why


def hang_up(sock):
    """Close a websocket without waiting for anybody."""
    try:
        sock.settimeout(1.0)
        sock.sendall(ws.frame("close"))
    except OSError:
        pass
    try:
        sock.shutdown(socket.SHUT_RDWR)  # the HTTP handler still holds files on it: close() alone would not hang up
    except OSError:
        pass
    sock.close()
