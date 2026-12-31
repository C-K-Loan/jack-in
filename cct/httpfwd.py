"""Plain-http forward for web-vpn cells (permission profiles S5). Pure: no socket, no clock.

A cell's `http_proxy` client sends `GET http://host/path HTTP/1.1` (absolute-form) to the broker.
`rewrite()` turns that request head into the ORIGIN-form head the web server expects, and the
broker sends it through the same checked tunnel a CONNECT would use (`vpnupstream`: name rules,
DoH, public-only answers, the exit guard, the limits; gluetun always gets `CONNECT <ip>:<port>`).

What the rewrite does, and why:
  * the target must be `http://` with a plain `host[:port]` (no userinfo, no `https://`, no
    origin-form): the broker decides from the authority, never from a header the cell can lie in;
  * `Host` is replaced by that authority, so the request cannot name another site than the tunnel;
  * every `Proxy-*` header is dropped (the cell's own `Proxy-Authorization` is never forwarded;
    gluetun's reply head never reaches the cell either), as is `Keep-Alive`;
  * `Connection: close`: ONE request head per connection, so the tunnel the broker checked and
    counted is one request. An `Upgrade` request keeps `Connection: Upgrade` (websockets are in
    the design), but the broker forwards no client byte after the head until the origin answers
    `101`; any other answer is relayed and the connection ends, so pipelining cannot hide behind
    an Upgrade header;
  * strict headers (RFC 9112): a CR, LF, NUL or other control character (HTAB aside) in a name or
    value, an obs-fold, a second Host, Content-Length with Transfer-Encoding, a Transfer-Encoding
    that is not exactly `chunked`, or a non-numeric/conflicting Content-Length is a 400;
  * a malformed head (folded or colon-less header, bad token, bad port, over-long line) is refused.

`tls_start()` is the other half: on port 443 the broker peeks the first client bytes after its 200
and requires a TLS record header (`0x16 0x03`); anything else is cut (blocks plaintext ssh-over-443,
not a TLS-wrapped tunnel: nothing inside TLS is visible, by choice).
"""

from __future__ import annotations

import re
from typing import NamedTuple

__all__ = ["Forward", "FwdError", "rewrite", "tls_start"]

_METHOD = re.compile(r"^[A-Z]{3,12}$")
_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_VERSION = ("HTTP/1.0", "HTTP/1.1")
_DROP = frozenset({"host", "connection", "keep-alive"})


class FwdError(Exception):
    """A refusal: HTTP `code` and `why` for the cell, `target` (never a path) for the log."""

    def __init__(self, code: int, why: str, target: str = "") -> None:
        """`target` is `host:port` once it is known, else empty."""
        super().__init__(why)
        self.code, self.why, self.target = code, why, target


class Forward(NamedTuple):
    """What the broker needs to send a plain-http request: where, and the rewritten head."""

    host: str
    port: int
    method: str
    head: bytes
    upgrade: bool = False  # an Upgrade request: the broker lets nothing more through before a 101


def _split(target: str) -> tuple[str, str]:
    """(authority, origin-form path) of `http://authority/path`; only plain http is forwarded."""
    low = target[:8].lower()
    if low.startswith("https://"):
        raise FwdError(400, "https goes by CONNECT; this broker forwards plain http here")
    if not low.startswith("http://"):
        raise FwdError(400, "a proxy request needs the absolute-form target http://host/path")
    rest = target[7:]
    cut = next((i for i, c in enumerate(rest) if c in "/?#"), len(rest))
    auth, path = rest[:cut], rest[cut:]
    if path.startswith("?"):
        path = "/" + path
    elif not path.startswith("/"):  # nothing after the authority, or only a fragment
        path = "/"
    return auth, path


def _hostport(auth: str) -> tuple[str, int]:
    """`host[:port]` (port default 80) or a 400; the host is NOT judged here (the rules do that)."""
    if not auth or "@" in auth:
        raise FwdError(400, "bad request target (no userinfo, a host is required)")
    host, sep, port_s = auth.rpartition(":")
    if not sep or not port_s.isdigit():
        host, port_s = auth, "80"
    if not host or not port_s.isdigit() or not 0 < int(port_s) < 65536:
        raise FwdError(400, "bad request target port")
    return host, int(port_s)


def _strict(item: bytes, target: str) -> str:
    """A header line minus its one CRLF/LF; a CR, NUL or other CTL (HTAB aside) is a 400."""
    if not item.endswith(b"\n"):  # filled the read cap: a line longer than we accept
        raise FwdError(431, "header line too long", target)
    line = item[:-2] if item.endswith(b"\r\n") else item[:-1]
    if any((c < 32 and c != 9) or c == 127 for c in line):  # RFC 9112 5.5: a bare CR smuggles
        raise FwdError(400, "control character in a header", target)
    return line.decode("latin-1")


def _headers(raw: list[bytes], target: str) -> tuple[list[str], bool]:
    """The kept `Name: value` lines and whether the request asks for an Upgrade (RFC 9112)."""
    kept: list[str] = []
    seen: dict[str, list[str]] = {}
    for item in raw:
        name, colon, value = _strict(item, target).partition(":")
        if not colon or not _TOKEN.fullmatch(name):  # also an obs-fold line (starts with SP/HTAB)
            raise FwdError(400, "malformed header line", target)
        low = name.lower()
        seen.setdefault(low, []).append(value.strip(" \t"))
        if low.startswith("proxy-") or low in _DROP:
            continue
        kept.append(f"{name}:{value}")
    if len(seen.get("host", [])) > 1:
        raise FwdError(400, "more than one Host header", target)
    cl, te = seen.get("content-length", []), seen.get("transfer-encoding", [])
    if cl and te:
        raise FwdError(400, "Content-Length and Transfer-Encoding together", target)
    if te and (len(te) > 1 or te[0].lower() != "chunked"):
        raise FwdError(400, "Transfer-Encoding must be exactly chunked", target)
    if any(not v.isascii() or not v.isdigit() for v in cl) or len(set(cl)) > 1:
        raise FwdError(400, "bad Content-Length", target)
    return kept, "upgrade" in seen


def rewrite(raw_line: bytes, parts: list[str], headers: list[bytes]) -> Forward:
    """The origin-form request for `parts` (method, absolute target, version) and its head lines.

    Raises `FwdError` for anything that is not a well-formed plain-http proxy request.
    """
    method, target, version = parts
    if not raw_line.endswith(b"\n"):
        raise FwdError(431, "request line too long")
    if not _METHOD.fullmatch(method) or method == "CONNECT" or version not in _VERSION:
        raise FwdError(400, "bad request line")
    if any(ord(c) < 33 or ord(c) > 126 for c in target):
        raise FwdError(400, "bad request target")
    auth, path = _split(target)
    host, port = _hostport(auth)
    where = f"{host}:{port}"
    kept, upgrade = _headers(headers, where)
    conn = "Upgrade" if upgrade else "close"
    lines = [f"{method} {path} {version}", f"Host: {auth}", *kept, f"Connection: {conn}", "", ""]
    return Forward(host, port, method, "\r\n".join(lines).encode("latin-1"), upgrade)


def tls_start(first: bytes) -> bool | None:
    """True once `first` starts a TLS record (`0x16 0x03`), False if it cannot, None: need more."""
    if not first or first[0] != 0x16 or (len(first) > 1 and first[1] != 0x03):
        return False
    return True if len(first) > 1 else None
