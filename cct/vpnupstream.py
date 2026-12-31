"""The broker's web-vpn upstream (permission profiles S4): the ONLY way a web-vpn cell leaves.

A web-vpn broker runs with `RestrictAddressFamilies=AF_UNIX`, so it has no IP stack. Everything it
does outward goes through the fixed-target relay (`relay.py`) to gluetun's HTTP proxy, which only
reaches the internet through the VPN (its kill switch). There is NO direct path and NO fallback:
every failure below refuses (`UpstreamError`); the code dials nothing but the relay socket.

  1. `confined()`   start-up self-check: if an AF_INET/AF_INET6 socket can be made, the process is
                    not confined (wrong unit) and every web-vpn connection is refused 503.
  2. name rules     `vpnrules.target_why`, before any lookup (a refused name is never resolved).
  3. `Doh`          the name is resolved by DoH (JSON, A records) THROUGH the relay, so no lookup
                    leaves from the home IP; every answer must be public (`vpnrules.vet`, re-run at
                    every use, a private answer refuses the whole name); TTL clamped to 30..300 s.
  4. `connect_via_relay`  `CONNECT <checked IPv4 literal>:<port>` + Proxy-Authorization to gluetun.
                    A NAME is never sent upstream, so gluetun cannot re-resolve to its own loopback.
  5. `VpnAuth`      the gluetun password: read from the secret provider, kept as the header
                    bytes in memory only, re-read once on a 407, forgotten on SIGHUP. Never in argv,
                    env, a log, an error text, `status` or any byte sent to the cell.

Exit/home IP knowledge and the freshness freeze belong to the exit guard (`exitguard.py`, S6): the
broker attaches one as `Upstream.guard`; while it is frozen (exit not verified, stale, home IP
seen, check cannot run) every connection is refused 503, and until it has filled
`Upstream.home_ips/exit_ips` `vpnrules` refuses everything ("not learned yet").
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import ipaddress
import json
import os
import signal
import socket
import ssl
import threading
import time
from typing import TYPE_CHECKING

from . import relay, secretprov, vpnrules

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config
    from .exitguard import ExitGuard

__all__ = [
    "Doh",
    "Upstream",
    "UpstreamError",
    "VpnAuth",
    "confinement_why",
    "connect_via_relay",
    "read_secret",
    "unix_connect",
]

DEFAULT_SECRET = "vpn_proxy_password"  # noqa: S105 -- a secret NAME, never a value
DEFAULT_USER = "sandbox"
# The VPN provider's own `base` resolver (194.242.2.4) does NOT answer from inside its tunnel
# (E2E 2026-12-20: CONNECT timed out); Cloudflare's answers there in ~20 ms.
DOH_HOST = "security.cloudflare-dns.com"  # JSON API, malware-FILTERING; TLS name checked
DOH_IP = "1.1.1.2"  # pinned: the broker never resolves the resolver; reached ONLY via the tunnel
TTL_MIN, TTL_MAX = 30.0, 300.0
UPSTREAM_S = 10.0
HEAD_MAX = 4096
DOH_MAX = 1 << 16
FATAL = frozenset({"vpn-down", "vpn-auth"})  # trying another address cannot help


class UpstreamError(Exception):
    """A refusal: HTTP `code` for the cell, `why` for the log (and the cell), `tag` for the log."""

    def __init__(self, code: int, why: str, tag: str, say: str = "") -> None:
        """`why` must never carry a secret; `say`, when set, is what the cell hears instead."""
        super().__init__(why)
        self.code, self.why, self.tag, self.say = code, why, tag, say


def confinement_why(make: Callable[..., socket.socket] = socket.socket) -> str:
    """'' when no IP socket can be created (the AF_UNIX-only unit), else why not."""
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            probe = make(family, socket.SOCK_STREAM)
        except OSError:
            continue
        probe.close()
        return "broker not confined (install the web-vpn unit)"
    return ""


def _read_secret(name: str) -> str:
    """The secret provider's value for `name` (5 s); '' when it cannot give it."""
    return secretprov.read_or_empty(name, timeout=5)


read_secret = _read_secret  # public: the exit guard reads its own key the same way


class VpnAuth:
    """gluetun's `Proxy-Authorization` header, from the secret provider, in memory only."""

    def __init__(self, read: Callable[[str], str] = _read_secret) -> None:
        """`read` gives the password for a secret name ('' when unreadable)."""
        self._read, self._header, self._lock = read, b"", threading.Lock()

    def header(self, refresh: bool = False) -> bytes:
        """The ready header line; `refresh` forgets the cached one first (after a 407)."""
        with self._lock:
            if refresh:
                self._header = b""
            if not self._header:
                pw = self._read(
                    secretprov.environment().get("CCT_EGRESS_VPN_SECRET") or DEFAULT_SECRET
                )
                if not pw:
                    raise UpstreamError(503, "vpn proxy auth unavailable", "vpn-auth")
                user = os.environ.get("CCT_EGRESS_VPN_USER") or DEFAULT_USER
                tok = base64.b64encode(f"{user}:{pw}".encode()).decode()
                self._header = f"Proxy-Authorization: Basic {tok}\r\n".encode()
            return self._header

    def forget(self) -> None:
        """Drop the cached header (SIGHUP, or a 407)."""
        with self._lock:
            self._header = b""


def install_sighup(auth: VpnAuth) -> None:
    """SIGHUP makes the broker forget the password (rotation without a restart)."""
    with contextlib.suppress(ValueError):  # not the main thread: nothing to install
        signal.signal(signal.SIGHUP, lambda _sig, _frame: auth.forget())


def _unix_connect(path: str) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(UPSTREAM_S)
    try:
        s.connect(path)
    except OSError:
        s.close()
        raise
    return s


unix_connect = _unix_connect  # public: the exit guard dials the ctl relay the same way


def _status_of(s: socket.socket) -> int:
    """Read gluetun's reply head byte by byte (nothing past it is consumed) and return its code."""
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        chunk = s.recv(1)
        if not chunk or len(head) > HEAD_MAX:
            return 0
        head += chunk
    parts = head.split(None, 2)
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0


def connect_via_relay(
    path: str,
    ip: str,
    port: int,
    auth: VpnAuth,
    connect: Callable[[str], socket.socket] = _unix_connect,
) -> socket.socket:
    """An open tunnel to `ip:port` through the relay and gluetun, or `UpstreamError`. Never direct.

    `ip` must be an IPv4 literal: a name is refused here, so gluetun is never asked to resolve.
    On a 407 the password is re-read once; a second 407 is `vpn-auth`.
    """
    try:
        ipaddress.IPv4Address(ip)
    except ValueError:
        raise UpstreamError(403, "upstream target is not an IPv4 literal", "rules") from None
    for attempt in (0, 1):
        auth_line = auth.header(refresh=attempt == 1)
        try:
            s = connect(path)
        except OSError:
            raise UpstreamError(503, "vpn path down", "vpn-down") from None
        try:
            s.sendall(f"CONNECT {ip}:{port} HTTP/1.1\r\nHost: {ip}:{port}\r\n".encode() + auth_line)
            s.sendall(b"\r\n")
            code = _status_of(s)
        except OSError:
            s.close()
            raise UpstreamError(502, "vpn proxy did not answer", "vpn-io") from None
        if code == 200:
            return s
        s.close()
        if code != 407:
            raise UpstreamError(502, f"vpn proxy answered {code or 'garbage'}", f"vpn-{code}")
    raise UpstreamError(503, "vpn proxy auth failed", "vpn-auth")


def _tls_wrap(s: socket.socket, server_hostname: str) -> socket.socket:
    return ssl.create_default_context().wrap_socket(s, server_hostname=server_hostname)


class Doh:
    """DoH (Cloudflare JSON API, pinned IP) through the tunnel: A records, TTL clamped, cached."""

    def __init__(
        self,
        tunnel: Callable[[str, int], socket.socket],
        wrap: Callable[[socket.socket, str], socket.socket] = _tls_wrap,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`tunnel(ip, port)` opens a tunnel through the relay; `wrap` is TLS to the resolver."""
        self._tunnel, self._wrap, self._clock = tunnel, wrap, clock
        self._cache: dict[str, tuple[float, list[str]]] = {}
        self._lock = threading.Lock()

    def resolve(self, name: str) -> list[str]:
        """The A answers for `name` (cached up to 300 s; the caller re-checks them every use)."""
        now = self._clock()
        with self._lock:
            hit = self._cache.get(name)
        if hit and hit[0] > now:
            return list(hit[1])
        addrs, ttl = self._fetch(name)
        with self._lock:
            self._cache[name] = (now + ttl, addrs)
        return list(addrs)

    def _fetch(self, name: str) -> tuple[list[str], float]:
        try:
            raw = self._tunnel(DOH_IP, 443)
        except UpstreamError as exc:
            if exc.tag in FATAL:
                raise
            # the resolver, not the target, is what is unreachable: say so (still refused)
            raise UpstreamError(502, "DoH resolver unreachable", "vpn-dns") from exc
        try:
            conn = http.client.HTTPConnection(DOH_HOST, 443, timeout=UPSTREAM_S)
            conn.sock = self._wrap(raw, DOH_HOST)  # a ready socket: no direct connect happens
            conn.request(
                "GET",
                f"/dns-query?name={name}&type=A",
                headers={"Accept": "application/dns-json", "Connection": "close"},
            )
            resp = conn.getresponse()
            body = json.loads(resp.read(DOH_MAX)) if resp.status == 200 else {}
        finally:
            raw.close()
        answers = body.get("Answer") if body.get("Status") == 0 else None
        found = (
            [a for a in answers if isinstance(a, dict) and a.get("type") == 1] if answers else []
        )
        ttls = [a["TTL"] for a in found if isinstance(a.get("TTL"), int | float)]
        ttl = min(TTL_MAX, max(TTL_MIN, float(min(ttls)))) if ttls else TTL_MIN
        return [str(a.get("data")) for a in found], ttl


class Upstream:
    """Everything the web-vpn broker needs: self-check, resolver, tunnel. One per broker."""

    def __init__(
        self,
        cfg: Config,
        *,
        auth: VpnAuth | None = None,
        connect: Callable[[str], socket.socket] = _unix_connect,
        wrap: Callable[[socket.socket, str], socket.socket] = _tls_wrap,
        clock: Callable[[], float] = time.monotonic,
        check: Callable[[], str] = confinement_why,
    ) -> None:
        """All injectable: the gate runs this with fakes and no network."""
        self.cfg = cfg
        self.path = relay.sock_path(cfg, "vpn")
        self.auth = auth or VpnAuth()
        self._connect, self._check = connect, check
        self.doh = Doh(self._tunnel, wrap, clock)
        self.guard: ExitGuard | None = (
            None  # set by the broker (`serve`); None keeps both IPs empty
        )
        self.home_ips: frozenset[str] = frozenset()  # filled from the exit guard's verdict
        self.exit_ips: frozenset[str] = frozenset()
        self._confined: str | None = None

    def _tunnel(self, ip: str, port: int) -> socket.socket:
        return connect_via_relay(self.path, ip, port, self.auth, self._connect)

    def local(self, svc: str) -> socket.socket:
        """A connection to a host-local fixed-target relay (`model`, `report`), never the VPN."""
        try:
            return self._connect(relay.sock_path(self.cfg, svc))
        except OSError:
            raise UpstreamError(503, f"{svc} relay down", f"{svc}-down") from None

    def confined(self) -> str:
        """The self-check, run once (before the first decision): '' when confined, else why not."""
        if self._confined is None:
            self._confined = self._check()
        return self._confined

    def _addrs(self, name: str) -> list[str]:
        try:
            ipaddress.IPv4Address(name)
        except ValueError:
            return self.doh.resolve(name)
        return [name]

    def open(self, host: str, port: int, ports: list[int]) -> tuple[str, socket.socket]:
        """(address dialled, open tunnel) for `host:port`, or `UpstreamError`; fails closed."""
        why = self.confined()
        if why:
            raise UpstreamError(503, why, "vpn-unconfined")
        if self.guard is not None:
            why, self.home_ips, self.exit_ips = self.guard.verdict()
            if why:  # frozen: the exit is not verified, so nothing leaves
                raise UpstreamError(503, f"vpn exit not verified: {why}", "vpn-frozen")
        host = vpnrules.norm_host(host)
        why = vpnrules.target_why(host, port, ports)
        if why:  # a refused name is never looked up
            raise UpstreamError(403, why, "rules")
        try:
            answers = self._addrs(host)  # resolved NOW, every call; only the cache is reused
        except UpstreamError:
            raise  # the relay or gluetun is down: say so, not "does not resolve"
        except Exception as exc:
            raise UpstreamError(403, f"{host} does not resolve", "rules") from exc
        addrs, why = vpnrules.decide_vpn(
            host, port, answers, ports=ports, home_ips=self.home_ips, exit_ips=self.exit_ips
        )
        if why:  # the reason may name the home address: the log gets it, the cell does not
            known = self.home_ips and self.exit_ips  # "not learned yet" names no address
            raise UpstreamError(403, why, "rules", vpnrules.ADDR_REFUSED if known else "")
        err = UpstreamError(502, "no address could be dialled", "vpn-502")
        for ip in addrs:
            try:
                return ip, self._tunnel(ip, port)
            except UpstreamError as exc:  # noqa: PERF203 -- at most a few addresses
                if exc.tag in FATAL:
                    raise
                err = exc
        raise err
