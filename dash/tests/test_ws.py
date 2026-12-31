#!/usr/bin/env python3
"""srv/ws.py: the websocket frames of the cell view. Bytes only: no socket."""
import os
import struct
import sys

import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(here))
from srv import ws
from srv.ws import WsError

bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:90} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
def why(call, *a):
    """The text of the WsError `call` raises, or None."""
    try:
        call(*a)
    except WsError as e:
        return str(e)
MASK = b"\x11\x22\x33\x44"
def client(op, body=b"", first=0x80, mask=True, size=None):
    n = len(body) if size is None else size
    head = bytes([first | op]) + (struct.pack(">B", 0x80 * mask | n) if n < 126 else struct.pack(">BH", 0x80 * mask | 126, n))
    return head + (MASK * mask) + bytes(b ^ (MASK[i % 4] if mask else 0) for i, b in enumerate(body))

GOOD = {"Upgrade": "websocket", "Connection": "keep-alive, Upgrade", "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}
check("the answer to the RFC's own example", ws.accept(GOOD), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
for label, change, want in (
    ("no Upgrade", {"Upgrade": None}, "not a websocket request"),
    ("another upgrade", {"Upgrade": "h2c"}, "not a websocket request"),
    ("no Connection", {"Connection": "keep-alive"}, "not a websocket request"),
    ("version 8", {"Sec-WebSocket-Version": "8"}, "another websocket version"),
    ("no version", {"Sec-WebSocket-Version": None}, "another websocket version"),
    ("no key", {"Sec-WebSocket-Key": None}, "no usable websocket key"),
    ("a key that is not base64", {"Sec-WebSocket-Key": "dGhl*"}, "no usable websocket key"),
    ("a key that is not ASCII", {"Sec-WebSocket-Key": "\xe9" * 24}, "no usable websocket key"),
    ("a short key", {"Sec-WebSocket-Key": "dGhl"}, "no usable websocket key"),
):
    check(f"refused: {label}", why(ws.accept, {**GOOD, **change}), want)

check("our frames: short", ws.frame("text", b"ok"), b"\x81\x02ok")
check("... empty", (ws.frame("ping"), ws.frame("close")), (b"\x89\x00", b"\x88\x00"))
check("... 125 and 126 bytes", (ws.frame("data", b"x" * 125)[:2], ws.frame("data", b"x" * 126)[:4]), (b"\x82\x7d", b"\x82\x7e\x00\x7e"))
check("... 65535 and 65536 bytes", (ws.frame("data", b"x" * 65535)[:4], ws.frame("data", b"x" * 65536)[:10]), (b"\x82\x7e\xff\xff", b"\x82\x7f" + struct.pack(">Q", 65536)))

for n in (0, 1, 125, 126, 4096):
    check(f"a client message of {n} bytes", ws.Reader().feed(client(2, b"a" * n)) == [("data", b"a" * n)])
flow = client(1, b"ticket") + client(9, b"p") + client(10) + client(2, bytes(range(200))) + client(8, b"\x03\xe8")
want = [("text", b"ticket"), ("ping", b"p"), ("pong", b""), ("data", bytes(range(200))), ("close", b"\x03\xe8")]
check("several at once", ws.Reader().feed(flow) == want)
r = ws.Reader()
check("... and byte by byte", [e for b in flow for e in r.feed(bytes([b]))] == want)
for label, data, text in (
    ("no FIN bit", client(2, b"a", first=0), "a fragment or an extension"),
    ("a continuation", client(0, b"a"), "an unknown kind of frame"),
    *((f"reserved bit {b:#x}", client(2, b"a", first=0x80 | b), "a fragment or an extension") for b in (0x40, 0x20, 0x10)),
    *((f"kind {k}", client(k), "an unknown kind of frame") for k in (3, 7, 11, 15)),
    ("no mask", client(2, b"a", mask=False), "an unmasked frame"),
    ("4097 bytes, refused at the head", client(2, size=4097)[:4], "a frame with a length that is not allowed"),
    ("a 64 bit length, refused at the head", b"\x82\xff", "a frame that is too long"),
    ("a short length in the long form", b"\x82\xfe\x00\x7d", "a frame with a length that is not allowed"),
    ("a ping of 126 bytes", client(9, b"a" * 126), "a frame that is too long"),
):
    check(f"refused: {label}", why(ws.Reader().feed, data), text)
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
