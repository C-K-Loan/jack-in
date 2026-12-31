"""srv.ws: the small part of the websocket protocol (RFC 6455) the view of a browser cell needs, server side. Pure.

A client frame is one whole message: masked, not fragmented, without an extension, at most 4 KB. Anything else raises `WsError`
and the connection ends. No socket, no thread and no clock in this module.
"""

import base64
import binascii
import hashlib
import struct

MAX_FRAME = 4096
_MAGIC = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
KINDS = {1: "text", 2: "data", 8: "close", 9: "ping", 10: "pong"}


class WsError(Exception):
    """This connection ends. The text is ours, never the peer's."""


def accept(headers):
    """The `Sec-WebSocket-Accept` value for a valid upgrade request, else WsError. `headers` has `.get` (any case)."""

    def words(name):
        return [w.strip().lower() for w in (headers.get(name) or "").split(",")]

    if "websocket" not in words("Upgrade") or "upgrade" not in words("Connection"):
        raise WsError("not a websocket request")
    if (headers.get("Sec-WebSocket-Version") or "").strip() != "13":
        raise WsError("another websocket version")
    key = (headers.get("Sec-WebSocket-Key") or "").strip()
    try:
        raw = base64.b64decode(key, validate=True)
    except (binascii.Error, ValueError):
        raw = b""
    if len(raw) != 16:
        raise WsError("no usable websocket key")
    return base64.b64encode(hashlib.sha1(key.encode() + _MAGIC).digest()).decode()  # the protocol's fixed hash, no secret


def frame(kind, payload=b""):
    """One frame of ours: whole and unmasked, as a server must send it."""
    op = next(k for k, v in KINDS.items() if v == kind)
    n = len(payload)
    if n < 126:
        head = struct.pack(">BB", 0x80 | op, n)
    elif n < 65536:
        head = struct.pack(">BBH", 0x80 | op, 126, n)
    else:
        head = struct.pack(">BBQ", 0x80 | op, 127, n)
    return head + payload


class Reader:
    """Turns the client's bytes into `(kind, payload)` pairs. Never holds more than one frame plus what was just fed."""

    def __init__(self):
        self._buf = bytearray()

    def feed(self, data):
        self._buf += data
        got = []
        while (one := self._one()) is not None:
            got.append(one)
        return got

    def _one(self):
        """The next whole frame, or None. The head is judged as soon as it is there, before the payload arrives."""
        buf = self._buf
        if len(buf) < 2:
            return None
        op, size = buf[0] & 0x0F, buf[1] & 0x7F
        if buf[0] & 0xF0 != 0x80:
            raise WsError("a fragment or an extension")
        if op not in KINDS:
            raise WsError("an unknown kind of frame")
        if not buf[1] & 0x80:
            raise WsError("an unmasked frame")
        if size == 127 or (size == 126 and op >= 8):
            raise WsError("a frame that is too long")
        at = 2
        if size == 126:
            if len(buf) < 4:
                return None
            (size,) = struct.unpack_from(">H", buf, 2)
            at = 4
            if size < 126 or size > MAX_FRAME:
                raise WsError("a frame with a length that is not allowed")
        if len(buf) < at + 4 + size:
            return None
        mask, body = buf[at : at + 4], buf[at + 4 : at + 4 + size]
        del buf[: at + 4 + size]
        return KINDS[op], bytes(b ^ mask[i & 3] for i, b in enumerate(body))
