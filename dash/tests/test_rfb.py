#!/usr/bin/env python3
"""srv/rfb.py: what a hostile cell and a browser may say in the view of a browser cell. Bytes only: no socket, no process."""
import os
import random
import struct
import sys
import zlib

import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(here))
from srv import rfb
from srv.rfb import RfbError

bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:260] + ("" if ok else f"   expected {want!r}"))
def why(call, *a):
    """The text of the RfbError `call` raises, or None."""
    try:
        call(*a)
    except RfbError as e:
        return str(e)
class Clock:
    t = 100.0
    def __call__(self):
        return self.t

# ---- the cell's side
def hello(w=640, h=480, name=b"x", kinds=b"\x02\x01", result=0, version=rfb.VERSION):
    pf = b"\x10" * 16   # its own pixel format does not matter: ours is set
    return version + bytes([len(kinds)]) + kinds + struct.pack(">I", result) + struct.pack(">HH16sI", w, h, pf, len(name)) + name
def cell(clock=None, **kw):
    c = rfb.Cell(clock or Clock()); c.feed(hello(**kw)); c.take()
    return c
def rect(x, y, w, h, enc=0, fill=b"\1\2\3\4"):
    return struct.pack(">HHHHi", x, y, w, h, enc) + fill * (w * h)
def update(*rects, count=None):
    return struct.pack(">BxH", 0, len(rects) if count is None else count) + b"".join(rects)
def asked(**kw):
    c = cell(**kw); c.request(); c.take()
    return c

c = rfb.Cell(Clock())
check("nothing is said before the server speaks", c.take(), b"")
check("the handshake ends in one event", c.feed(hello(name=b"n" * 256)), [("ready",)])
ours = c.take()
check("... we ask for no password, the exclusive view, our pixels and ONE encoding: Raw", ours,
      rfb.VERSION + b"\x01" + b"\0" + b"\0\0\0\0" + rfb.PIXELS + struct.pack(">BxHi", 2, 1, 0))
check("the size is the screen's", c.size, (640, 480))
c.request(full=True)
check("the first request is for the whole screen", c.take(), struct.pack(">BBHHHH", 3, 0, 0, 0, 640, 480))
check("one request at a time", why(c.request), "an update is asked for too early")
check("an update gives its rectangles, pixels as they are", c.feed(update(rect(0, 0, 2, 1), rect(638, 479, 2, 1))),
      [("update", 2), ("rect", 0, 0, 2, 1, b"\1\2\3\4" * 2), ("rect", 638, 479, 2, 1, b"\1\2\3\4" * 2)])
c.request()
check("then the next, for what changed", c.take()[:2], b"\x03\x01")
check("an empty update is an update", (c.feed(update()), c.asked), ([("update", 0)], False))
check("no request before the handshake is over", why(rfb.Cell(Clock()).request), "an update is asked for too early")

for label, kw, want in (
    ("another protocol version", dict(version=b"RFB 003.003\n"), "the cell speaks another protocol"),
    ("only a password login", dict(kinds=b"\x02"), "the cell's desktop wants a password"),
    ("no login at all", dict(kinds=b""), "the cell's desktop wants a password"),
    ("a refused login", dict(result=1), "the cell's desktop refuses"),
    ("a name one byte too long", dict(name=b"n" * 257), "the cell's desktop has too long a name"),
    *((f"a screen of {w}x{h}", dict(w=w, h=h), "the cell's screen has a size that is not allowed")
      for w, h in ((319, 480), (640, 239), (1921, 480), (640, 1201), (0, 0), (65535, 65535))),
):
    check(f"refused: {label}", why(rfb.Cell(Clock()).feed, hello(**kw)), want)
for w, h in ((320, 240), (1920, 1200)):
    check(f"allowed: a screen of {w}x{h}", cell(w=w, h=h).size, (w, h))

for label, data, want in (
    ("one pixel past the right edge", update(rect(639, 0, 2, 1)), "the cell draws outside its screen"),
    ("one pixel past the bottom", update(rect(0, 479, 1, 2)), "the cell draws outside its screen"),
    ("a rectangle without width", update(rect(0, 0, 0, 1)), "the cell draws outside its screen"),
    ("a rectangle without height", update(rect(0, 0, 1, 0)), "the cell draws outside its screen"),
    *((f"encoding {e}", update(rect(0, 0, 1, 1, enc=e)), "the cell sends an encoding that is not allowed")
      for e in (1, 5, 6, 7, 16, 21, 50, -223, -224, -239, -307, -308, 0x574D5664)),
    ("2049 rectangles", update(count=2049), "the cell sends too many rectangles"),
    ("'until the last rectangle'", update(count=65535), "the cell sends too many rectangles"),
    *((f"message {k}", bytes([k]) + b"\0" * 64, "the cell sends a message that is not allowed")
      for k in (1, 3, 4, 150, 173, 248, 250, 252, 253, 255)),
):
    check(f"refused: {label}", why(asked().feed, data), want)
check("allowed: 2048 rectangles", len(asked().feed(update(*[rect(0, 0, 1, 1)] * 2048))), 2049)
full = rect(0, 0, 320, 240)
check("allowed: two screens of pixels", len(asked(w=320, h=240).feed(update(full, full))), 3)
check("refused: one pixel more", why(asked(w=320, h=240).feed, update(full, full, rect(0, 0, 1, 1))), "the cell sends too many pixels at once")
check("refused before its pixels are read", why(asked(w=320, h=240).feed, update(full, full, rect(0, 0, 320, 240)[:12], count=3)), "the cell sends too many pixels at once")
check("refused: an update nobody asked for", why(cell().feed, update()), "the cell sends an update nobody asked for")
c = asked(); c.feed(update())
check("refused: a second one for one request", why(c.feed, update()), "the cell sends an update nobody asked for")

k = Clock(); c = cell(clock=k)
check("20 bells in a second are dropped", c.feed(b"\x02" * 20), [])
k.t += 1.0
check("... and 20 in the next", c.feed(b"\x02" * 20), [])
check("... the 21st ends the view", why(c.feed, b"\x02"), "the cell rings without end")

k = Clock(); c = rfb.Cell(k); c.feed(hello()[:20])
k.t += 10.0; check("10 s for the handshake", why(c.check), None)
k.t += 0.1; check("... not more, also without a byte", why(c.check), "the cell is too slow")
check("... and a late byte does not save it", why(c.feed, b"\0"), "the cell is too slow")
k = Clock(); c = asked(clock=k)
k.t += 3600; check("a still screen may take for ever", why(c.check), None)
c.feed(update(rect(0, 0, 9, 9))[:40]); k.t += 10.1
check("... an update that has begun may not", why(c.check), "the cell is too slow")

whole = hello() + update(rect(0, 0, 3, 2), rect(1, 1, 1, 1)) + b"\x02"
def by(sizes):
    """The events of `whole` cut into pieces; the request is made as soon as it may be."""
    c, got, at = rfb.Cell(Clock()), [], 0
    for n in sizes:
        got += c.feed(whole[at:at + n]); at += n
        if c.ready and not c.asked and len(got) == 1:
            c.request()
    return got
cut = len(hello())
want = by([cut, len(whole)])
check("the stream is read once", [e[0] for e in want], ["ready", "update", "rect", "rect"])
check("... the same cut at every byte", by([1] * len(whole)), want)
check("... and in two pieces, wherever the cut is", all(by([cut, n, len(whole)]) == want for n in range(len(whole) - cut)))

rnd = random.Random(7)
def noise(start):
    """Random bytes after a good start: the only way out is RfbError, and every rectangle is inside the screen."""
    c, got = asked(w=320, h=240) if start else rfb.Cell(Clock()), []
    try:
        for _ in range(40):
            got += c.feed(bytes(rnd.choice((0, 0, 0, 1, 2, rnd.randrange(256))) for _ in range(rnd.randrange(1, 60))))
    except RfbError:
        pass
    inside = all(e[1] + e[3] <= 320 and e[2] + e[4] <= 240 and len(e[5]) == e[3] * e[4] * 4 for e in got if e[0] == "rect")
    return inside and len(c._buf) <= 320 * 240 * 4 + 60
check("3000 random streams never do anything else", all(noise(i % 2) for i in range(3000)))

# ---- the browser's side
NOVNC = struct.pack(">B3x16s", 0, rfb.PIXELS) + struct.pack(">BxH3i", 2, 3, 1, 6, 0)   # what noVNC sends after its login
def viewer(clock=None):
    v = rfb.Viewer((640, 480), clock or Clock()); v.take(); v.feed(rfb.VERSION + b"\x01" + b"\x01"); v.take()
    return v
v = rfb.Viewer((640, 480), Clock())
check("the browser hears a fixed version first", v.take(), rfb.VERSION)
v.feed(rfb.VERSION); check("... one login: none", v.take(), b"\x01\x01")
v.feed(b"\x01"); check("... accepted", v.take(), b"\0\0\0\0")
check("... and the screen, with a fixed name", (v.feed(b"\x01"), v.take()), ([("ready",)], struct.pack(">HH16sI", 640, 480, rfb.PIXELS, 4) + b"cell"))
check("noVNC's settings are read and swallowed", (v.feed(NOVNC), v.take()), ([], b""))
check("its requests say only that it wants a picture", v.feed(struct.pack(">BBHHHH", 3, 0, 0, 0, 9, 9) + struct.pack(">BBHHHH", 3, 1, 5, 5, 1, 1)), [("want", True), ("want", False)])
v2 = viewer(); two = NOVNC + struct.pack(">BBHHHH", 3, 0, 0, 0, 9, 9) + struct.pack(">BBHHHH", 3, 1, 5, 5, 1, 1)
check("... also when every byte comes alone", [e for n in two for e in v2.feed(bytes([n]))], [("want", True), ("want", False)])
check("watch only: a key and the pointer do nothing", (v.feed(struct.pack(">BBxxI", 4, 1, 0xFF0D) + struct.pack(">BBHH", 5, 1, 10, 10)), v.take()), ([], b""))
for label, data, want in (
    ("another pixel format", struct.pack(">B3x16s", 0, b"\x08" + rfb.PIXELS[1:]), "the browser wants another pixel format"),
    ("65 encodings", struct.pack(">BxH", 2, 65), "the browser lists too many encodings"),
    ("a list without ours", struct.pack(">BxH2i", 2, 2, 0, 7), "the browser cannot read our encoding"),
    *((f"message {k}", bytes([k]) + b"\0" * 64, "the browser sends a message that is not allowed") for k in (1, 6, 7, 150, 248, 250, 251, 252, 255)),
):
    check(f"refused: {label}", why(viewer().feed, data), want)
check("allowed: 64 encodings", viewer().feed(struct.pack(">BxH64i", 2, 64, *[0] * 63, 6)), [])
check("refused: another version", why(rfb.Viewer((640, 480), Clock()).feed, b"RFB 003.003\n"), "the browser speaks another protocol")
check("refused: another login", why(rfb.Viewer((640, 480), Clock()).feed, rfb.VERSION + b"\x02"), "the browser wants another login")
key = struct.pack(">BBxxI", 4, 1, 65)
k = Clock(); v = viewer(clock=k)
check("200 messages a second", v.feed(key * 200), [])
k.t += 1.0; check("... and again in the next", v.feed(key * 200), [])
check("... the 201st ends the view", why(v.feed, key), "the browser sends too much")


# ---- control: keys and pointer, first as the browser says them, then as the cell gets them
def down(sym, d=1): return struct.pack(">BBxxI", 4, d, sym)
def point(b, x, y): return struct.pack(">BBHH", 5, b, x, y)
def pilot(clock=None):
    v = rfb.Viewer((640, 480), clock or Clock(), control=True); v.feed(rfb.VERSION + b"\x01" + b"\x01"); v.take()
    return v
said = down(65) + point(1, 9, 8) + down(65, 0)
check("in control the browser's keys and pointer are events", pilot().feed(said), [("key", True, 65), ("pointer", 1, 9, 8), ("key", False, 65)])
v = pilot(); check("... also when every byte comes alone", len([e for n in said for e in v.feed(bytes([n]))]), 3)
check("refused in control: the longer pointer message", why(pilot().feed, point(0x81, 1, 1)), "the browser sends a message that is not allowed")
check("refused in control as well: the clipboard", why(pilot().feed, b"\x06" + bytes(64)), "the browser sends a message that is not allowed")
v = pilot(); check("500 messages a second in control, not one more", (len(v.feed(said[:8] * 500)), why(v.feed, said[:8])), (500, "the browser sends too much"))

c = cell(); c.key(True, 65); c.key(True, 65); c.key(False, 65); c.key(False, 65); c.key(False, 66)
check("a key repeats, and goes up once and only when it was down", c.take(), down(65) * 2 + down(65, 0))
def passes(sym):
    c = cell(); c.key(True, sym); return c.take() == down(sym)
edges = [e for r in rfb.KEYS for e in r]
check("the edges of every range of keys pass", all(map(passes, edges)))
inside = lambda s: any(a <= s <= b for a, b in rfb.KEYS)
check("... one past them does not", any(passes(s) for e in edges for s in (e - 1, e + 1) if not inside(s)), False)
check("a letter, Ctrl, Return, F12 and an emoji pass; a media key, F13, pause, print and 'end the X server' do not",
      [passes(s) for s in (0x61, 0xFFE3, 0xFF0D, 0xFFC9, 0x0101F600, 0x1008FF13, 0xFFCA, 0xFF13, 0xFF61, 0xFED5, 0, 0xFFFFFFFF)], [True] * 5 + [False] * 7)
c = cell(); [c.key(True, 0x100 + n) for n in range(32)]; c.key(True, 0x100)
check("the 33rd key that is held ends control", why(c.key, True, 0x200), "too many keys are held: control ended")
c.take(); c.release(); check("... and is not among those let go", c.take(), b"".join(down(0x100 + n, 0) for n in range(32)) + point(0, 639, 479))
k = Clock(); c = cell(clock=k)
for _ in range(100): c.key(True, 65)
c.key(False, 65); check("100 presses a second, releases are free", len(c.take()), 101 * 8)
check("... one more ends control: no key is dropped in silence", why(c.key, True, 65), "too many keys at once: control ended")
c = cell(clock=k); [c.key(True, 0) for _ in range(300)]; check("a key that may not pass is not counted", (c.take(), why(c.key, True, 65)), (b"", None))

c = cell(); c.pointer(1, 5, 6); c.pointer(0x7F, 639, 480); c.pointer(0, 65535, 65535)
check("the pointer stays on the screen, with five buttons", c.take(), point(1, 5, 6) + point(0x1F, 639, 479) + point(0, 639, 479))
k = Clock(); c = cell(clock=k); c.pointer(4, 1, 1)
for n in range(150): c.pointer(4, n, 2)
check("100 pointer messages a second, the rest is dropped", len(c.take()), 100 * 6)
c.pointer(0, 7, 7); check("... but never the release of a button", c.take(), point(0, 7, 7))
c.pointer(1, 7, 7); check("... a press is", c.take(), b"")
k.t += 1.0; c.pointer(1, 7, 7); check("... until the next second", c.take(), point(1, 7, 7))
c.key(True, 65); c.key(True, 0xFFE3); c.take(); c.release()
check("letting go: every key, then the buttons, where the pointer is", c.take(), down(65, 0) + down(0xFFE3, 0) + point(0, 7, 7))
c.release(); check("... twice does no harm", c.take(), point(0, 7, 7))

k = Clock(); v = rfb.Viewer((640, 480), k); v.feed(rfb.VERSION)
k.t += 10.0; check("10 s for the browser's handshake", why(v.check), None)
k.t += 0.1; check("... not more", (why(v.check), why(v.feed, b"\x01")), ("the browser is too slow",) * 2)
k = Clock(); v = viewer(clock=k); k.t += 3600
check("... after it the browser may be silent", why(v.check), None)
for label, end, wrong, good, text in (
    ("cell", asked(), b"\xff", update(), "the cell sends a message that is not allowed"),
    ("browser", viewer(), b"\xff", key, "the browser sends a message that is not allowed"),
):
    check(f"an ended view stays ended with its first reason: {label}", [why(end.feed, wrong), why(end.feed, good), why(end.check)], [text] * 3)

v = viewer(); unzip = zlib.decompressobj()   # noVNC keeps one stream for the view as well
a, b = os.urandom(3 * 2 * 4), b"\7" * (640 * 480 * 4)
v.update(2); v.rect(1, 2, 3, 2, a); v.rect(0, 0, 640, 480, b)
out, got = v.take(), []
check("an update names its rectangles", out[:4], struct.pack(">BxH", 0, 2)); at = 4
while at < len(out):
    x, y, w, h, enc, n = struct.unpack(">HHHHiI", out[at:at + 16]); at += 16 + n
    got.append((x, y, w, h, enc, unzip.decompress(out[at - n:at])))
check("each has our encoding and exactly its own pixels", got == [(1, 2, 3, 2, 6, a), (0, 0, 640, 480, 6, b)])
check("the pixels are compressed", len(out) < len(b) // 50)
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
