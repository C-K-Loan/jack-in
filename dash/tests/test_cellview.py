#!/usr/bin/env python3
"""srv/cellview.py: tickets, places, and one whole view between a socket and a stand-in for the cell (a script that speaks RFB)."""
import fcntl
import os
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
import zlib

import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(here))
from srv import cellview as cv, rfb

bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:260] + ("" if ok else f"   expected {want!r}"))
class Clock:
    t = 100.0
    def __call__(self):
        return self.t

# ---- tickets
k = Clock(); T = cv.Tickets(k); A, B = ("acme", "f1"), ("acme", "f2")
t = T.make(A, "p1")
check("a ticket is long, and only its hash is kept", (len(t) >= 43, t in repr(T._open)), (True, False))
check("it opens its cell", T.take(t, "p1"), (A, "watch"))
check("... once", T.take(t, "p1"), None)
t = T.make(A, "p1"); check("another peer gets nothing", T.take(t, "p2"), None)
check("... and has spent it", T.take(t, "p1"), None)
t = T.make(B, "p1"); k.t += 30; check("30 s later it is worth nothing", T.take(t, "p1"), None)
check("a wrong one, a strange one", (T.take("x", "p1"), T.take("\ud800", "p1")), (None, None))
t = T.make(A, "p1", "control"); check("the mode is the ticket's", T.take(t, "p1"), (A, "control"))
many = [T.make(A, "p1") for _ in range(9)]
check("eight are open at most", (all(many[:8]), many[8]), (True, None))
k.t += 30; check("... old ones make room", T.make(A, "p1") is not None)

# ---- places
P = cv.Slots()
check("one view per cell", (P.enter(A), P.enter(A)), ("", "somebody watches this cell already"))
check("three in the dash", (P.enter(B), P.enter("c"), P.enter("d")), ("", "", "too many views are open"))
check("... asked without taking a place", (P.busy(A), P.busy("d")), ("somebody watches this cell already", "too many views are open"))
P.leave(A); check("a place that is left is free", P.enter("d"), "")
check("four sockets wait for a ticket", [P.wait() for _ in range(5)], [True] * 4 + [False])
P.waited(); check("... then the next", P.wait())
k = Clock(); R = cv.Refusals(k)
check("one row a minute for refused tickets", [R.note() for _ in range(5)], [1, 0, 0, 0, 0])
k.t += 60; check("... with the count since the last", (R.note(), R.note()), (5, 0))

# ---- a whole view
tmp = tempfile.TemporaryDirectory(prefix="cellview-")
CELL = os.path.join(tmp.name, "cell.py")
with open(CELL, "w") as fh:
    fh.write('''import os, signal, struct, sys, time
mode, log = sys.argv[1], sys.argv[2]
def rd(n):
    b = b""
    while len(b) < n:
        p = os.read(0, n - len(b))
        if not p: raise SystemExit(0)
        b += p
    return b
def wr(b):
    while b: b = b[os.write(1, b):]
if mode in ("deaf", "stubborn"): signal.signal(signal.SIGTERM, signal.SIG_IGN if mode == "stubborn" else signal.SIG_DFL)
if mode == "silent": rd(1)
wr(b"RFB 003.008\\n"); rd(12); wr(b"\\1\\1"); rd(1); wr(bytes(4)); rd(1)
wr(struct.pack(">HH16sI", 320, 240, bytes(16), 1) + b"x"); rd(20); rd(8)
if mode == "noisy": os.write(2, b"\\x1b[2Jboo" + b"y" * 4000); os.close(2)
if mode == "loud": os.write(2, b"z" * 4097)
if mode in ("keys", "quit"):
    with open(log, "ab", 0) as f:
        while (d := os.read(0, 4096)):
            f.write(d)
            if mode == "quit" and b"\\4\\1" in d: raise SystemExit(0)
    raise SystemExit(0)
n = 0
while True:
    r = rd(10); n += 1
    with open(log, "a") as f: f.write(f"{time.monotonic()} {r[1]}\\n")
    if mode == "bad": wr(b"\\3" + bytes(99))
    if mode == "gone": raise SystemExit(0)
    if mode in ("deaf", "stubborn"):
        while True: time.sleep(1)
    w, h = (320, 240) if mode in ("big", "slow") else (2, 1)
    wr(struct.pack(">BxHHHHHi", 0, 1, 0, 0, w, h, 0) + (os.urandom(w * h * 4) if mode == "big" else bytes([n % 256]) * (w * h * 4)))
''')

class Eye:
    """The browser's end: just enough of noVNC, over real websocket frames."""
    def __init__(self, sock):
        self.s, self.raw, self.buf, self.zip, self.other = sock, b"", b"", zlib.decompressobj(), []
        sock.settimeout(15)
    def frame(self, op, body=b""):
        n = len(body); head = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else b"\xfe" + struct.pack(">H", n))
        self.s.sendall(head + bytes(4) + body)
    def more(self):
        d = self.s.recv(1 << 16)
        if not d: raise EOFError
        self.raw += d
        while len(self.raw) >= 2:
            n, at = self.raw[1], 2
            if n == 126: n, at = struct.unpack_from(">H", self.raw, 2)[0], 4
            elif n == 127: n, at = struct.unpack_from(">Q", self.raw, 2)[0], 10
            if len(self.raw) < at + n: return
            op, body, self.raw = self.raw[0] & 15, self.raw[at:at + n], self.raw[at + n:]
            if op == 2: self.buf += body
            else: self.other.append((op, body))
    def get(self, n):
        while len(self.buf) < n: self.more()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out
    def hello(self):
        self.get(12); self.frame(2, rfb.VERSION); self.get(2); self.frame(2, b"\1"); self.get(4); self.frame(2, b"\1")
        size = struct.unpack(">HH", self.get(28)[:4])
        self.frame(2, struct.pack(">B3x16s", 0, rfb.PIXELS) + struct.pack(">BxH2i", 2, 2, 6, 0))
        return size
    def ask(self, full=False):
        self.frame(2, struct.pack(">BBHHHH", 3, not full, 0, 0, 320, 240))
    def picture(self):
        got = []
        for _ in range(struct.unpack(">BxH", self.get(4))[1]):
            x, y, w, h, enc, n = struct.unpack(">HHHHiI", self.get(16)); got.append((x, y, w, h, enc, self.zip.decompress(self.get(n))))
        return got
    def end(self):
        try:
            while True: self.more()
        except (EOFError, OSError): pass

class Show:
    """A view on its own thread."""
    count = 0
    def __init__(self, mode, live=lambda: "", clock=time.monotonic, spawn=None, audit=None, how="watch"):
        Show.count += 1
        self.log = os.path.join(tmp.name, f"log{Show.count}")
        a, b = socket.socketpair()
        self.eye, self.rows, self.said, self.done, self.why, self.child = Eye(b), [], [], threading.Event(), None, None
        def start():
            self.child = cv.hop([sys.executable, "-I", CELL, mode, self.log], {"PATH": "/usr/bin:/bin"})
            return self.child
        def run():
            self.why = cv.serve(cv.Browser(a, clock), spawn or start, live, audit or self.rows.append, self.said.append, self.done.set, clock, mode=how)
        self.t = threading.Thread(target=run); self.t.start()
    def over(self):
        self.eye.end(); self.t.join(20)
        return self.why

v = Show("ok"); size = v.eye.hello(); v.eye.ask(full=True)
check("the browser hears the cell's size", size, (320, 240))
check("... and gets the first picture", v.eye.picture(), [(0, 0, 2, 1, 6, b"\1" * 8)])
for n in (2, 3, 4):
    v.eye.ask(); check(f"picture {n}", v.eye.picture(), [(0, 0, 2, 1, 6, bytes([n]) * 8)])
v.eye.frame(9, b"hi"); v.eye.frame(10); v.eye.ask(); v.eye.picture()
check("a ping is answered", v.eye.other, [(10, b"hi")])
v.eye.frame(8); check("the browser may close it", v.over(), "the browser closed the view")
check("the child is reaped and the place is free", (v.child.returncode is not None, v.done.is_set()), (True, True))
check("two audit rows, the last with the reason", [(r["event"], r.get("why")) for r in v.rows], [("start", None), ("end", "the browser closed the view")])
check("... and the bytes that were sent", v.rows[1]["bytes"] > 50)
rows = [line.split() for line in open(v.log)]
check("the first request is for the whole screen, the others for changes", [r[1] for r in rows], ["0", "1", "1", "1", "1"])
gaps = [float(b[0]) - float(a[0]) for a, b in zip(rows, rows[1:], strict=False)]
check("five pictures a second at most", min(gaps) >= cv.FRAME_S * 0.9)

v = Show("big"); v.eye.hello(); v.eye.ask(full=True); one = v.eye.picture()
check("a picture larger than one read", (one[0][:5], len(one[0][5])), ((0, 0, 320, 240, 6), 320 * 240 * 4))
v.eye.s.close(); v.t.join(20)
check("a browser that is gone ends the view", (v.why in ("the browser went away", "the connection broke"), v.done.is_set()), (True, True))
for mode, why in (("bad", "the cell sends a message that is not allowed"), ("gone", "the cell's desktop ended")):
    v = Show(mode); v.eye.hello(); v.eye.ask()
    check(f"a cell that is {mode}", (v.over(), v.done.is_set()), (why, True))
v = Show("noisy"); v.eye.hello(); v.eye.ask(); v.eye.picture(); v.eye.ask(); v.eye.picture(); v.eye.frame(2, b"\xff")
check("a wrong message of the browser", v.over(), "the browser sends a message that is not allowed")
check("the cell's stderr is in the log: 4 KB, escaped, not in the audit", (len(v.said), "\\x1b[2Jboo" in v.said[0], "\x1b" in v.said[0], len(v.said[0]) < 4200, "boo" in repr(v.rows)), (1, True, False, True, False))
v = Show("loud"); check("more than 4 KB of errors end the view", (v.over(), len(v.said), len(v.said[0]) < 4200), ("the cell writes too many errors", 1, True))
v = Show("silent"); v.eye.frame(2, b"early")
check("a browser that speaks before its server", v.over(), "the browser sends a message that is not allowed")
v = Show("ok"); v.eye.get(12); v.eye.frame(1, b"text"); check("a text message", v.over(), "the browser sends a message that is not allowed")
v = Show("ok"); v.eye.s.sendall(b"\x02\x00"); check("a broken frame", v.over(), "a fragment or an extension")

def boom(*_): raise ValueError("secret")
def nohop(): raise FileNotFoundError("sudo")
v = Show("", spawn=boom)
check("any error ends it with a fixed text", (v.over(), v.done.is_set(), v.rows[-1]["why"], "secret" in v.said[0]), ("internal error", True, "internal error", True))
v = Show("", spawn=nohop); check("no hop", (v.over(), v.done.is_set()), ("the connection broke", True))
cv.LIVE_S, was = 0.0, cv.LIVE_S
v2 = Show("ok", live=lambda: "the cell has no desktop"); check("the setting is read again during the view", v2.over(), "the cell has no desktop")
v3 = Show("ok", live=boom); check("... an error there ends it too", (v3.over(), v3.done.is_set()), ("internal error", True))
cv.LIVE_S = was

for label, jump, why in (("an hour", 3600.1, "the time of this view is up"), ("a minute of silence", 60.1, "the browser is silent"), ("a slow handshake", 10.1, "the cell is too slow")):
    k = Clock(); v = Show("silent", clock=k); time.sleep(0.3); k.t += jump
    check(f"ends after {label}", v.over(), why)
k = Clock(); v = Show("ok", clock=k); v.eye.get(12); time.sleep(0.3); k.t += 10.1; check("... and the browser's slow handshake", v.over(), "the browser is too slow")
k = Clock(); v = Show("ok", clock=k); v.eye.hello(); time.sleep(0.3); k.t += 20.1; time.sleep(0.6); v.eye.frame(8); v.over()
check("a ping after 20 s", (9, b"") in v.eye.other)

# ---- control
def down(sym, d=1): return struct.pack(">BBxxI", 4, d, sym)
def point(b, x, y): return struct.pack(">BBHH", 5, b, x, y)
def told(v): return open(v.log, "rb").read() if os.path.exists(v.log) else b""
def until(what, seconds=15):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end: time.sleep(0.01)
    return bool(what())
FREE = point(0, 319, 239)   # nothing is down, the pointer in the corner
HELD = down(0xFFE3) + down(0x77) + point(1, 10, 20)
GONE = down(0xFFE3, 0) + down(0x77, 0) + point(0, 10, 20)
def pilot(mode="keys", how="control", hold=True, **kw):
    """A view with Ctrl, w and the left button held."""
    v = Show(mode, how=how, **kw); v.eye.hello()
    if hold:
        for m in (HELD[:8], HELD[8:16], HELD[16:]): v.eye.frame(2, m)
        until(lambda: HELD in told(v))
    return v
v = pilot(how="watch", hold=False); [v.eye.frame(2, m) for m in (down(65), point(1, 1, 1), down(65, 0))]; v.eye.ask()
until(lambda: len(told(v)) == 10); v.eye.frame(8); v.over()
check("somebody who watches: no key, no click and no letting go reaches the cell", told(v), struct.pack(">BBHHHH", 3, 0, 0, 0, 320, 240))
v = pilot(); check("in control they do, after a first message that frees the buttons", told(v), FREE + HELD)
v.eye.frame(8); check("... the button of the page ends it", v.over(), "the browser closed the view")
check("... and everything held is let go", told(v), FREE + HELD + GONE)
check("the audit has no key in it", (sorted(v.rows[1]), [r["event"] for r in v.rows]), (["bytes", "event", "seconds", "why"], ["start", "end"]))
v = pilot(); v.eye.s.close(); v.t.join(20); check("held keys are let go: a lost socket", (v.why, told(v).endswith(HELD + GONE)), ("the browser went away", True))
v = pilot(); v.eye.frame(2, b"\x06" + bytes(9)); check("... a clipboard message", (v.over(), told(v).endswith(HELD + GONE)), ("the browser sends a message that is not allowed", True))
v = pilot(); v.eye.frame(2, down(65) * 100); check("... too many keys", (v.over(), told(v).endswith(down(65, 0) + point(0, 10, 20))), ("too many keys at once: control ended", True))
no = [""]; cv.LIVE_S, was = 0.05, cv.LIVE_S
v = pilot(live=lambda: no[0]); no[0] = "the fleet is private"; check("... the look at the cell's setting", (v.over(), told(v).endswith(HELD + GONE)), ("the fleet is private", True))
hit = []; v = pilot(live=lambda: boom() if hit else ""); hit.append(1); check("... an error of ours", (v.over(), told(v).endswith(HELD + GONE)), ("internal error", True))
cv.LIVE_S = was
for label, jump, why in (("60 s without input", 60.1, "no key and no pointer for a minute"), ("ten minutes", 600.1, "the time of this view is up")):
    k = Clock(); v = pilot(clock=k); k.t += jump; check(f"... {label}", (v.over(), told(v).endswith(HELD + GONE)), (why, True))
k = Clock(); v = pilot(clock=k); k.t += 15.1; check("... 15 s of silence", (v.over(), told(v).endswith(HELD + GONE)), ("the browser is silent", True))
k = Clock(); v = pilot(clock=k)
for n in range(8):
    k.t += 10; v.eye.frame(2, point(1, 30 + n, 30)); until(lambda: point(1, 30 + n, 30) in told(v))   # noqa: B023  used at once
check("moving the pointer keeps control", v.why, None)
for _ in range(5): k.t += 10; v.eye.frame(10); time.sleep(0.4)
k.t += 10.1
check("... an answer to a ping does not", v.over(), "no key and no pointer for a minute")
v = pilot("quit", hold=False); v.eye.frame(2, down(65)); check("a cell that is gone: the first reason stays, the end is whole", (v.over(), v.done.is_set(), v.rows[-1]["why"], v.child.returncode), ("the cell's desktop ended", True, "the cell's desktop ended", 0))
v = Show("silent", how="control"); v.eye.frame(2, b"early"); check("before the handshake nothing is let go", (v.over(), told(v)), ("the browser sends a message that is not allowed", b""))
def deny(row): raise PermissionError("audit")
ran = []; v = Show("", how="control", spawn=lambda: ran.append(1), audit=lambda row: deny(row) if row["event"] == "start" else None)
check("no start row in the audit, no control", (v.over(), ran, v.done.is_set()), ("the connection broke", [], True))
check("the limits of control are the tighter ones", all(a <= b for a, b in zip(cv.MODES["control"][:5], cv.MODES["watch"][:5], strict=True)))

cv.QUIT_S, cv.KILL_S = 0.3, 0.3
v = Show("deaf"); v.eye.hello(); v.eye.ask(); time.sleep(0.4); v.eye.frame(8); v.over()
check("a child that ignores the closed pipe gets a signal", (v.child.returncode, v.done.is_set()), (-signal.SIGTERM, True))
v = Show("stubborn"); v.eye.hello(); v.eye.ask(); time.sleep(0.4); v.eye.frame(8); v.over()
check("one that ignores the signal keeps its place, and that is logged", (v.done.is_set(), "does not end" in v.said[0]), (False, True))
v.child.kill(); check("... until it is really gone", v.done.wait(10))
class Root:
    """A child that may not be signalled: root's."""
    pid, returncode = 1, None
    stdin = stdout = stderr = type("Pipe", (), {"close": lambda self: nohop()})()
    gone = threading.Event()
    def wait(self, timeout=None):
        if not self.gone.wait(timeout): raise cv.subprocess.TimeoutExpired("sudo", timeout)
    def terminate(self): raise PermissionError
said, free = [], threading.Event(); cv._end_child(Root(), said.append, free.set)
check("a signal that is refused is no error", (len(said), free.is_set()), (1, False))
Root.gone.set(); check("... the place comes back when it ends", free.wait(10))

was = dict(cv.MODES); cv.MODES["watch"] = was["watch"]._replace(write=0.5)
v = Show("big"); v.eye.hello(); v.eye.s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
for _ in range(9): v.eye.ask(full=True)
v.t.join(20); check("a browser that does not read is given up", (v.t.is_alive(), v.why, v.done.is_set()), (False, "the connection broke", True))
cv.MODES.update(was)

# a cell that answers but never reads: the pipe fills, the view ends instead of standing still
r_, w_ = os.pipe(); fcntl.fcntl(w_, fcntl.F_SETPIPE_SZ, 4096); os.set_blocking(w_, False)
a, b = socket.socketpair(); full = cv._Bridge(cv.Browser(a), type("Kid", (), {"stdin": open(w_, "wb", buffering=0)}), Clock())
def fill():
    for n in range(1, 9999):
        full.cell.out += b"r" * 10
        try: full.ask()
        except cv.End as e: return n > 300, str(e)
check("a cell that never reads ends the view", fill(), (True, "the cell does not read"))
full.child.stdin.close(); os.close(r_)

# the same for a pilot: what the pipe refused is told again when there is room, so no release is lost
def stuck():
    """A bridge in control whose cell is ready and whose pipe is full; (bridge, the pipe's read end)."""
    r, w = os.pipe(); fcntl.fcntl(w, fcntl.F_SETPIPE_SZ, 4096); os.set_blocking(w, False); os.set_blocking(r, False)
    eye_ = cv.Browser(a); eye_.use("control"); br = cv._Bridge(eye_, type("Kid", (), {"stdin": open(w, "wb", buffering=0)}), Clock())
    br.cell.size, br.cell.ready = (320, 240), True; br.cell.key(True, 65); br._tell(); os.read(r, 99)
    while os.write(w, bytes(4096)) != 4096: pass
    br.cell.key(False, 65)
    try: br._tell()
    except cv.End as e: check("a full pipe ends control", str(e), "the cell does not read")
    return br, r
cv.RELEASE_S, was = 0.1, cv.RELEASE_S
br, r_ = stuck(); check("... all of the message was refused, none of it cut", (br.unsent, br.cut), (down(65, 0), False))
br.let_go(); check("a cell that never reads does not hold up the end", os.read(r_, 9999), bytes(4096))
br, r_b = stuck(); os.read(r_b, 9999); br.let_go(); check("one that reads again hears the lost release", os.read(r_b, 99), down(65, 0) + FREE)
br.cut = True; br.let_go()
try: rest = os.read(r_b, 99)
except BlockingIOError: rest = "nothing"
check("after a message that was cut nothing more is said", rest, "nothing")
br.cut = False; os.close(r_b); br.let_go(); check("a closed pipe is no error", True); br.child.stdin.close(); os.close(r_); cv.RELEASE_S = was
# a big batch goes out in pieces the pipe takes whole
class Sizes:
    got = []
    def write(self, d): self.got.append(d); return len(d)
c1, c2 = socket.socketpair(); eye_ = cv.Browser(c1); eye_.use("control"); br = cv._Bridge(eye_, type("Kid", (), {"stdin": Sizes()}), Clock())
br.cell.size, br.cell.ready, br.cell.asked = (320, 240), True, True; br.viewer = rfb.Viewer((320, 240), Clock(), True); br.viewer.feed(rfb.VERSION + b"\1\1"); br.viewer.take()
class Leaps(Clock):   # every message in a second of its own: no cap makes the batch small
    def __call__(self): self.t += 1; return self.t
br.cell._moves.clock = Leaps(); far = Eye(c2); burst = b"".join(point(n % 2, n % 300, 1) for n in range(500))
far.frame(2, burst[:1500]); far.frame(2, burst[1500:]); br.from_browser(); br._tell()
check("500 clicks at once go out in pieces of whole messages, far below 4096 bytes", ([len(d) for d in Sizes.got], b"".join(Sizes.got) == burst), ([2052, 948], True)); c1.close(); c2.close()
v = Show("ok"); time.sleep(0.2); check("... the child's pipe never blocks", os.get_blocking(v.child.stdin.fileno()), False); v.eye.frame(8); v.over()

k = Clock(); br = cv.Browser(a, k); eye = Eye(b)
def flood(n):
    try:
        for _ in range(n): eye.frame(10); br.read()
    except rfb.RfbError as e: return str(e)
check("400 frames a second, empty ones too", (flood(400), flood(1)), (None, "the browser sends too much"))
held = a.makefile("rb"); cv.hang_up(a); b.settimeout(2)
check("hanging up ends the connection while a file is open on it", (b.recv(99), b.recv(1)), (b"\x88\x00", b"")); held.close(); b.close()
a, b = socket.socketpair(); held = a.makefile("rb"); a.shutdown(socket.SHUT_WR); cv.hang_up(a); check("... also when the last frame cannot be sent", b.recv(1), b""); held.close(); b.close()
cv.hang_up(a); check("... and a second time is no error", a.fileno(), -1)

# the pause: a picture that took long is followed by a pause as long
k = Clock(); a, b = socket.socketpair(); eye = Eye(b)
class Out: fileno = lambda self: None
class In:
    got = b""
    def write(self, d): self.got += d; return len(d)
class Kid: stdin, stdout = In(), Out()
br = cv._Bridge(cv.Browser(a, k), Kid, k); feed = []
def read(_fd, _n): k.t += feed[0][1]; return feed.pop(0)[0]
real, cv.os = cv.os, type("os", (), {"read": staticmethod(read)})
hello = rfb.VERSION + b"\1\1" + bytes(4) + struct.pack(">HH16sI", 320, 240, bytes(16), 0)
feed.append((hello, 0)); br.from_cell()
for part in (rfb.VERSION, b"\1", b"\1" + struct.pack(">BBHHHH", 3, 0, 0, 0, 1, 1)): eye.frame(2, part); br.from_browser()
br.ask(); check("asked once", (br.cell.asked, In.got == b"" and Kid.stdin.got[-10:]), (True, struct.pack(">BBHHHH", 3, 0, 0, 0, 320, 240)))
slow = br.viewer.rect
def rect(*r): k.t += 0.7; slow(*r)
br.viewer.rect = rect
feed.append((struct.pack(">BxHHHHHi", 0, 1, 0, 0, 1, 1, 0) + b"abcd", 0)); br.from_cell()
eye.ask(); br.from_browser(); k.t += 0.69; br.ask(); check("after 0.7 s of work no request for 0.7 s", br.cell.asked, False)
k.t += 0.02; br.ask(); check("... then the next", br.cell.asked)
feed.append((b"\0", 0)); br.from_cell(); before = len(eye.other); eye.ask(); br.from_browser()
check("no byte of a picture that is not complete", br.viewer.take()[:1] == b"" and br.want)
cv.os = real; a.close(); b.close()
tmp.cleanup()
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
