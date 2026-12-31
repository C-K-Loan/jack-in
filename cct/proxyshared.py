"""What the cell proxies and their callers share, so no caller needs `egressbroker`.

Addresses, limits and small helpers of a loopback model proxy, the egress broker
(`cct/egressbroker.py`) and cct-boxproxy (the `sbie` plugin). Keep it light: a cell launch imports
this module, so it must never pull `http.server`.
"""

from __future__ import annotations

import contextlib
import gzip
import ipaddress
import json
import os
import secrets
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any

from . import privdirs
from .errors import usage

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "BOXPROXY_DEFAULT_ADDR",
    "BOXPROXY_INSTALL_TIMEOUT_S",
    "DEFAULT_ADDR",
    "DEFAULT_VISION_MODEL",
    "LOG_MAX",
    "LOOK_HEADER",
    "MAX_PNG_H",
    "MAX_PNG_W",
    "PNG_URL",
    "VISION_MAX_TOKENS",
    "Budget",
    "addr_of",
    "listen_addr",
    "look_secret",
    "loopback",
    "png_size",
    "port_free",
    "rotate",
]

DEFAULT_ADDR = "127.0.0.1:18793"
# The second model id (look(), design 12.6): bound to its role. It takes ONE image that
# cct-boxproxy itself just captured from a session-box window, and nothing else.
DEFAULT_VISION_MODEL = "local-vision-model"
VISION_MAX_TOKENS = 150
MAX_PNG_W, MAX_PNG_H = 1280, 800
PNG_URL = "data:image/png;base64,"
LOOK_HEADER = "X-CCT-Look"  # carries `look_secret`: this vision request is cct-boxproxy's own
# The broker and the sbie plugin's cct-boxproxy share these: the broker must not import a plugin.
BOXPROXY_DEFAULT_ADDR = "127.0.0.1:18796"
BOXPROXY_INSTALL_TIMEOUT_S = 5400.0
LOG_MAX = 8 << 20  # the decision log rotates (compressed, never deleted) past this many bytes


def loopback(host: str) -> bool:
    """True when `host` is a literal loopback IP address."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def listen_addr(raw: str) -> tuple[str, int]:
    """`(host, port)` from `host:port`; anything but a loopback address is refused."""
    host, _, port = raw.strip().rpartition(":")
    if not loopback(host) or not port.isdigit() or not 0 < int(port) < 65536:
        raise usage(
            f"cct sandbox-model proxy: {raw!r} is not a loopback host:port (127.0.0.1:18793)"
        )
    return host, int(port)


def addr_of(cfg: Config) -> str:
    """The proxy's `host:port` (config `CCT_SANDBOX_PROXY`, default 127.0.0.1:18793)."""
    return (cfg.env.get("CCT_SANDBOX_PROXY") or "").strip() or DEFAULT_ADDR


def port_free(host: str, port: int) -> bool:
    """True when nothing listens on host:port (a bind probe; the socket is closed at once)."""
    with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as s:
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


SOCKET_TIMEOUT_S = 30.0  # a loopback client that stalls this long on one read or write is dropped
REQUEST_DEADLINE_S = (
    30.0  # ... and one that has not sent its WHOLE request (headers + body) by then
)


class RequestDeadline:
    """Mixin for a `BaseHTTPRequestHandler`: the request must arrive within `deadline_s` in total.

    `timeout` is per read, so a client that drips one byte at a time never trips it and would hold
    a handler slot for ever. This timer shuts the socket after `deadline_s`; `read_body` stops it
    once the body is in (what follows, a model call or an install, may take as long as it needs).
    List it FIRST: `class _Handler(RequestDeadline, BaseHTTPRequestHandler)`.
    """

    deadline_s = REQUEST_DEADLINE_S

    def setup(self) -> None:
        """Start the clock when the connection is accepted."""
        super().setup()  # type: ignore[misc]
        self._deadline = threading.Timer(self.deadline_s, self._expire)
        self._deadline.daemon = True
        self._deadline.start()

    def _expire(self) -> None:
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)  # type: ignore[attr-defined]

    def read_body(self, size: int) -> bytes | None:
        """The `size` body bytes, or None when the client left (or was cut off) before the end."""
        data: bytes = self.rfile.read(size)  # type: ignore[attr-defined]
        self._deadline.cancel()
        return data if len(data) == size else None

    def finish(self) -> None:
        """Stop the clock, then close as usual."""
        self._deadline.cancel()
        super().finish()  # type: ignore[misc]


class ConnectionCap:
    """Mixin for a `ThreadingHTTPServer`: at most `max_connections` handler threads at once.

    A connection over the cap is closed without an answer, so a cell that holds sockets open
    cannot grow the thread count without bound. List it FIRST: `class Proxy(ConnectionCap, ...)`.
    """

    max_connections = 32

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Make the slot counter, then bind as the server class does."""
        self._conn_slots = threading.BoundedSemaphore(self.max_connections)
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        """Hand the connection to a thread when a slot is free, else drop it."""
        if self._conn_slots.acquire(blocking=False):
            super().process_request(request, client_address)  # type: ignore[misc]
        else:
            self.shutdown_request(request)  # type: ignore[attr-defined]

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that timed out or left is routine: no traceback in the unit's log for it."""
        if not isinstance(sys.exc_info()[1], OSError):
            super().handle_error(request, client_address)  # type: ignore[misc]

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        """The handler thread's body; frees the slot when it ends."""
        try:
            super().process_request_thread(request, client_address)  # type: ignore[misc]
        finally:
            self._conn_slots.release()


class Budget:
    """The daily request + token counters, one JSON file, so a restart does not reset them."""

    def __init__(self, path: str, max_requests: int, max_tokens: int) -> None:
        """`path` is the counters file; the two limits are per local day."""
        self.path, self.max_requests, self.max_tokens = path, max_requests, max_tokens
        self._lock = threading.Lock()

    def _load(self, today: str) -> dict[str, Any]:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            if data.get("day") == today:
                return {
                    "day": today,
                    "requests": int(data["requests"]),
                    "tokens": int(data["tokens"]),
                }
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return {"day": today, "requests": 0, "tokens": 0}

    def charge(self, tokens: int) -> str:
        """Count one request of `tokens`; `''` when it fits today's budget, else why not."""
        today = time.strftime("%Y-%m-%d")
        with self._lock:
            cur = self._load(today)
            if cur["requests"] + 1 > self.max_requests:
                return (
                    f"daily request budget used up ({cur['requests']}/{self.max_requests});"
                    " resets tomorrow"
                )
            if cur["tokens"] + tokens > self.max_tokens:
                return (
                    f"daily token budget used up ({cur['tokens']}/{self.max_tokens}, this call"
                    f" needs {tokens}); resets tomorrow"
                )
            cur["requests"] += 1
            cur["tokens"] += tokens
            d = os.path.dirname(self.path)
            privdirs.makedirs(d)
            fd, tmp = tempfile.mkstemp(dir=d, prefix=".budget-")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(cur, fh)
            os.replace(tmp, self.path)
        return ""


def look_secret(cct_dir: str, *, create: bool = False) -> str:
    """The secret cct-boxproxy shows the path filter with each vision request; `''` when none.

    A 0600 file on the host (`<cct dir>/boxproxy/look.key`): a cell has no file here, so it cannot
    pass its own request off as a look(). Only cct-boxproxy creates it (`create`). A file others can
    read, or that another user owns, is no secret: `''`, and an OSError for the creator.
    """
    path = os.path.join(cct_dir, "boxproxy", "look.key")
    if create and not os.path.lexists(path):
        privdirs.makedirs(os.path.dirname(path))
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".look-")  # 0600
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(secrets.token_hex(32))
        with contextlib.suppress(FileExistsError):  # another thread was first: use its secret
            os.link(tmp, path)
        os.unlink(tmp)
    got = ""
    with contextlib.suppress(OSError), open(path, encoding="utf-8") as fh:
        st = os.fstat(fh.fileno())
        if st.st_uid == os.getuid() and not st.st_mode & 0o077:
            got = fh.read(256).strip()
    if create and not got:
        raise PermissionError(f"{path} is not a private file of this user; delete it")
    return got


def png_size(png: bytes) -> tuple[int, int]:
    """`(width, height)` from the IHDR of a PNG; `(0, 0)` when it is not one."""
    if not png.startswith(b"\x89PNG\r\n\x1a\n") or png[12:16] != b"IHDR" or len(png) < 24:
        return 0, 0
    w, h = struct.unpack(">II", png[16:24])
    return w, h


def rotate(path: str, limit: int | None = None) -> str:
    """Once `path` is past `limit` bytes, move it to `<path>.<stamp>.gz` (compressed, KEPT).

    Size-based, no age limit and no count cap: old logs are never deleted. Returns the new file
    ('' when nothing was rotated). Two brokers racing on one cell (a migration) may both try;
    the loser's rename fails and it just appends to the fresh file.
    """
    limit = LOG_MAX if limit is None else limit
    try:
        if os.path.getsize(path) < limit:
            return ""
    except OSError:
        return ""
    plain = f"{path}.{time.strftime('%Y%m%dT%H%M%S')}"
    try:
        os.rename(path, plain)
    except OSError:
        return ""
    with open(plain, "rb") as src, gzip.open(plain + ".gz", "wb") as dst:
        shutil.copyfileobj(src, dst)
    os.unlink(plain)  # the compressed copy is complete: this only drops the uncompressed twin
    return plain + ".gz"
