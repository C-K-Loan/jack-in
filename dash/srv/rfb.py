"""srv.rfb: the VNC protocol (RFB 3.8) for the view of a browser cell, both ends of it. Pure: bytes in, bytes and events out.

A page in the cell can own everything that speaks on the cell's side, so nothing the cell sends is passed on. `Cell` is the
client of the cell's X server: it asks for ONE encoding, Raw, whose length is `width * height * 4`, and turns the stream into
checked rectangles of pixels. `Viewer` is the server of the browser's noVNC: it writes a new stream, with the pixels compressed
HERE. So no compressed data from the cell is ever decompressed, by the dash or by the browser.

In control, `Viewer` reads the browser's keys and pointer into numbers, and `Cell` checks them and writes its own messages.
While somebody only watches, no key and no pointer leaves `Viewer`.

Both take only the messages listed in them. Everything else, and every number out of range, raises `RfbError`: the view ends.
No socket, no process and no thread in this module; the clock is injected.
"""

import struct
import time
import zlib

VERSION = b"RFB 003.008\n"
# 32 bits per pixel, depth 24, little endian, true colour, red in the first byte: the format noVNC asks for
PIXELS = struct.pack(">BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 0, 8, 16)
RAW, ZLIB = 0, 6
MIN_SIZE, MAX_SIZE = (320, 240), (1920, 1200)
MAX_NAME = 256  # the desktop's name: read and dropped
MAX_RECTS = 2048  # in one update
MAX_SCREENS = 2  # pixels in one update, in screens
MAX_ENCODINGS = 64  # in the browser's list
SLOW_S = 10.0  # the whole handshake, and one update from its first byte on
BELLS = 20  # a second
INPUTS = 200  # messages of the browser a second, from one that watches
CONTROL_INPUTS = 500  # ... in control: a fast wheel on a 120 Hz screen makes 240
MAX_HELD = 32  # keys that are down at once
PRESSES = 100  # keys pressed a second; above it control ends: half a command could mean something else
MOVES = 100  # pointer messages a second; more are dropped, but never the release of a button
BUTTONS = 0x1F  # left, middle, right and the wheel up and down
# The keys that may reach a cell (X11 keysyms). Any other key is dropped.
KEYS = (
    (0x20, 0x7E),  # ASCII
    (0xA0, 0xFF),  # the rest of Latin-1
    (0x100, 0x20FF),  # the older numbers of other alphabets
    (0xFE03, 0xFE03),  # AltGr
    (0xFE50, 0xFE6F),  # dead keys
    (0xFF08, 0xFF09),  # backspace, tab
    (0xFF0D, 0xFF0D),  # return
    (0xFF1B, 0xFF1B),  # escape
    (0xFF50, 0xFF58),  # home, arrows, page up and down, end
    (0xFF63, 0xFF63),  # insert
    (0xFF67, 0xFF67),  # menu
    (0xFF7E, 0xFFB9),  # AltGr of some layouts, num lock, the keypad
    (0xFFBE, 0xFFC9),  # F1 to F12
    (0xFFE1, 0xFFEE),  # shift, control, caps lock, alt, super
    (0xFFFF, 0xFFFF),  # delete
    (0x01000100, 0x0110FFFF),  # every other Unicode character
)


class RfbError(Exception):
    """This view ends. The text is ours, never the peer's."""


class Rate:
    """At most `n` a second (counted in whole windows of one second)."""

    def __init__(self, n, why, clock):
        self.n, self.why, self.clock = n, why, clock
        self.since, self.seen = clock(), 0

    def room(self):
        """Count one more; False when it is one too many."""
        now = self.clock()
        if now - self.since >= 1.0:
            self.since, self.seen = now, 0
        self.seen += 1
        return self.seen <= self.n

    def take(self):
        if not self.room():
            raise RfbError(self.why)


class _End:
    """One end of a connection: a buffer, and a generator (`_talk`) that says how many bytes it needs next.

    `feed` runs the generator as far as the bytes go, so the buffer never holds more than one item plus what was just fed.
    One object is fed by one thread. An end that has raised stays ended: every later call raises its first reason again.
    """

    WHO = ""  # for the text of an error

    def __init__(self, clock):
        self.clock = clock
        self._due = clock() + SLOW_S  # the handshake's limit; None = nothing has begun
        self._why = ""  # why this end is over
        self.out = bytearray()  # what to send to the peer; the caller takes it with `take`
        self.ready = False  # the handshake is over
        self._buf = bytearray()
        self._events = []
        self._run = self._talk()
        self._need = next(self._run)

    def take(self):
        """The bytes to send now."""
        data, self.out = bytes(self.out), bytearray()
        return data

    def check(self):
        """Raise when something that has begun takes too long. The caller asks now and then, also without new bytes."""
        if not self._why and self._due is not None and self.clock() > self._due:
            self._why = f"{self.WHO} is too slow"
        if self._why:
            raise RfbError(self._why)

    def feed(self, data):
        """Take bytes of the peer; returns the events they complete, in order."""
        self.check()
        try:
            return self._feed(data)
        except RfbError as e:
            self._why = str(e)
            raise

    def _feed(self, data):
        self._buf += data
        at = 0
        while len(self._buf) - at >= self._need:
            item = bytes(self._buf[at : at + self._need])
            at += self._need
            self._need = self._run.send(item)
        del self._buf[:at]
        events, self._events = self._events, []
        return events


class Cell(_End):
    """The cell's side. Events: `("ready",)`, `("update", n)`, then n times `("rect", x, y, w, h, pixels)`."""

    WHO = "the cell"

    def __init__(self, clock=time.monotonic):
        self.size = None
        self.asked = False  # an update is requested and not finished
        self._bells = Rate(BELLS, "the cell rings without end", clock)
        self._presses = Rate(PRESSES, "too many keys at once: control ended", clock)
        self._moves = Rate(MOVES, "", clock)
        self._held = {}  # the keys that are down, in the order they were pressed
        self._at, self._buttons = None, 0  # the pointer; None = in the corner
        super().__init__(clock)

    def request(self, full=False):
        """Ask for the next update. One at a time: the pace is ours, a flood stays in the cell's own pipe."""
        if not self.ready or self.asked:
            raise RfbError("an update is asked for too early")
        self.asked = True
        self.out += struct.pack(">BBHHHH", 3, 0 if full else 1, 0, 0, *self.size)

    def key(self, down, sym):
        """A key goes down or up. A key that is not in `KEYS`, and the release of one that is not down, do nothing."""
        if not down:
            if self._held.pop(sym, None):
                self._key(0, sym)
        elif any(a <= sym <= b for a, b in KEYS):
            self._presses.take()
            self._held[sym] = True
            if len(self._held) > MAX_HELD:
                del self._held[sym]
                raise RfbError("too many keys are held: control ended")
            self._key(1, sym)

    def _key(self, down, sym):
        self.out += struct.pack(">BBxxI", 4, down, sym)

    def pointer(self, buttons, x, y):
        """The pointer is here now, with these buttons down."""
        buttons &= BUTTONS
        if self._moves.room() or self._buttons & ~buttons:
            self._at, self._buttons = (min(x, self.size[0] - 1), min(y, self.size[1] - 1)), buttons
            self._point()

    def _point(self):
        x, y = self._at or (self.size[0] - 1, self.size[1] - 1)
        self.out += struct.pack(">BBHH", 5, self._buttons, x, y)

    def release(self):
        """Let go of every key and button. Only after the handshake."""
        for sym in self._held:
            self._key(0, sym)
        self._held, self._buttons = {}, 0
        self._point()

    def _talk(self):
        if (yield 12) != VERSION:
            raise RfbError("the cell speaks another protocol")
        self.out += VERSION
        kinds = yield (yield 1)[0]
        if 1 not in kinds:  # also an empty list: the server refuses, and its reason is not read
            raise RfbError("the cell's desktop wants a password")
        self.out += b"\x01"
        if (yield 4) != b"\0\0\0\0":
            raise RfbError("the cell's desktop refuses")
        self.out += b"\0"  # not shared
        w, h, _, name = struct.unpack(">HH16sI", (yield 24))
        if not (MIN_SIZE[0] <= w <= MAX_SIZE[0] and MIN_SIZE[1] <= h <= MAX_SIZE[1]):
            raise RfbError("the cell's screen has a size that is not allowed")
        if name > MAX_NAME:
            raise RfbError("the cell's desktop has too long a name")
        yield name
        self.size = (w, h)
        self.out += struct.pack(">B3x16s", 0, PIXELS) + struct.pack(">BxHi", 2, 1, RAW)
        self.ready, self._due = True, None
        self._events.append(("ready",))
        while True:
            kind = (yield 1)[0]
            if kind == 0:
                yield from self._update()
            elif kind == 2:
                self._bells.take()
            else:  # clipboard, colour map, resize and file messages: none was asked for
                raise RfbError("the cell sends a message that is not allowed")

    def _update(self):
        if not self.asked:
            raise RfbError("the cell sends an update nobody asked for")
        self._due = self.clock() + SLOW_S
        (count,) = struct.unpack(">xH", (yield 3))
        if count > MAX_RECTS:
            raise RfbError("the cell sends too many rectangles")
        self._events.append(("update", count))
        left = MAX_SCREENS * self.size[0] * self.size[1]
        for _ in range(count):
            x, y, w, h, encoding = struct.unpack(">HHHHi", (yield 12))
            if encoding != RAW:
                raise RfbError("the cell sends an encoding that is not allowed")
            if not w or not h or x + w > self.size[0] or y + h > self.size[1]:
                raise RfbError("the cell draws outside its screen")
            left -= w * h
            if left < 0:
                raise RfbError("the cell sends too many pixels at once")
            pixels = yield w * h * 4  # first the bytes, then the list: `feed` hands out a new one each time
            self._events.append(("rect", x, y, w, h, pixels))
        self.asked, self._due = False, None


class Viewer(_End):
    """The browser's side. Events: `("ready",)` and `("want", full)`; in control also `("key", down, sym)` and
    `("pointer", buttons, x, y)`. While somebody only watches, keys and pointer are read and dropped."""

    WHO = "the browser"

    def __init__(self, size, clock=time.monotonic, control=False):
        self.size, self.control = size, control
        self._inputs = Rate(CONTROL_INPUTS if control else INPUTS, "the browser sends too much", clock)
        self._zip = zlib.compressobj(1)  # one stream for the whole view, as the encoding wants it; the cheapest level
        super().__init__(clock)

    def update(self, count):
        """The head of an update of `count` rectangles."""
        self.out += struct.pack(">BxH", 0, count)

    def rect(self, x, y, w, h, pixels):
        """One rectangle, compressed here."""
        data = self._zip.compress(pixels) + self._zip.flush(zlib.Z_SYNC_FLUSH)
        self.out += struct.pack(">HHHHiI", x, y, w, h, ZLIB, len(data)) + data

    def _talk(self):
        self.out += VERSION
        if (yield 12) != VERSION:
            raise RfbError("the browser speaks another protocol")
        self.out += b"\x01\x01"
        if (yield 1) != b"\x01":
            raise RfbError("the browser wants another login")
        self.out += b"\0\0\0\0"
        yield 1  # shared or not: there is one viewer
        name = b"cell"
        self.out += struct.pack(">HH16sI", *self.size, PIXELS, len(name)) + name
        self.ready, self._due = True, None
        self._events.append(("ready",))
        while True:
            kind = (yield 1)[0]
            self._inputs.take()
            if kind == 0:
                if (yield 19)[3:] != PIXELS:
                    raise RfbError("the browser wants another pixel format")
            elif kind == 2:
                (count,) = struct.unpack(">xH", (yield 3))
                if count > MAX_ENCODINGS:
                    raise RfbError("the browser lists too many encodings")
                if ZLIB not in struct.unpack(f">{count}i", (yield 4 * count)):
                    raise RfbError("the browser cannot read our encoding")
            elif kind == 3:
                full = (yield 9)[0] == 0
                self._events.append(("want", full))
            elif kind == 4:
                down, sym = struct.unpack(">BxxI", (yield 7))
                if self.control:
                    self._events.append(("key", down != 0, sym))
            elif kind == 5:
                buttons, x, y = struct.unpack(">BHH", (yield 5))
                if self.control:
                    if buttons & 0x80:  # the mark of a longer message, which we never offered
                        raise RfbError("the browser sends a message that is not allowed")
                    self._events.append(("pointer", buttons, x, y))
            else:  # clipboard, resize, file and every other message
                raise RfbError("the browser sends a message that is not allowed")
