"""The exit guard (permission profiles S6, kill-switch layer K4): is the exit really the VPN?

Every 60 s (and on demand once a verdict is older than 120 s) the web-vpn broker asks gluetun's OWN
control server which public IP it exits from:

    GET http://127.0.0.1:8001/v1/publicip/ip      header X-Api-Key (route-scoped, read-only)

The broker has no IP stack (AF_UNIX only), so the request goes through the fixed-target `ctl`
relay (`relay.py`, 127.0.0.1:8001). The key is read from the secret provider and kept only in
the request bytes: it is never in argv, env, a log, an error text, the state file or `status`.

The guard FREEZES the cell's web-vpn egress (every connection refused 503 "vpn exit not verified")
when the check says false, errors, times out, answers with the HOME IP, has gone stale, or simply
cannot run (no key, no `CCT_EGRESS_HOME_IP`, relay down). It unfreezes only after a verified exit
(a public IPv4/IPv6 that is not the home IP). Nothing here dials anything but the relay socket.
"""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import os
import threading
import time
from typing import TYPE_CHECKING

from . import isolation, privdirs, relay, secretprov, vpnupstream

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from .config import Config

__all__ = ["ExitGuard", "describe", "home_of", "judge", "state_path"]

DEFAULT_KEY = "vpn_control_apikey"  # a secret NAME, never a value; CCT_EGRESS_GUARD_KEY overrides
ROUTE = "/v1/publicip/ip"
EVERY_S = 60.0
STALE_S = 120.0  # a verdict older than this is re-checked on demand, else it freezes
TIMEOUT_S = 5.0
BODY_MAX = 1 << 14
STATE_FRESH_S = 180.0  # `status` calls a state file older than this stale (the broker is gone)


def state_path(cfg: Config, org: str, fleet: str = "") -> str:
    """`<cct dir>/egress/<cell slug>.guard.json`: the guard's last verdict, for `status`."""
    return os.path.join(cfg.cct_dir, "egress", f"{isolation.cell_slug(org, fleet)}.guard.json")


def _ip(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """The address `text` names; an IPv4 one written as IPv6 (`::ffff:a.b.c.d`) is that IPv4."""
    addr = ipaddress.ip_address(text)
    return getattr(addr, "ipv4_mapped", None) or addr


def home_of(raw: str) -> tuple[frozenset[str], str]:
    """(home IPs, '') from `CCT_EGRESS_HOME_IP` (comma list of literals), else (empty, why)."""
    items = [p.strip() for p in raw.split(",") if p.strip()]
    if not items:
        return frozenset(), "home IP not set (CCT_EGRESS_HOME_IP)"
    try:
        return frozenset(str(_ip(p)) for p in items), ""
    except ValueError:
        return frozenset(), "CCT_EGRESS_HOME_IP is not an IP address list"


def judge(status: int, body: bytes, home: frozenset[str]) -> tuple[str, str, str]:
    """(exit IP, region, '') for a verified exit, else ('', '', why). Pure."""
    if status in (401, 403):
        return "", "", f"control server refused the API key ({status})"
    if status != 200:
        return "", "", f"control server answered {status}"
    try:
        doc = json.loads(body)
    except ValueError:
        doc = None
    raw = doc.get("public_ip") if isinstance(doc, dict) else None
    try:
        addr = _ip(raw) if isinstance(raw, str) else None
    except ValueError:
        addr = None
    if addr is None:
        return "", "", "control server gave no exit IP"
    if str(addr) in home:
        return "", "", "exit IP equals the home IP (the VPN is not carrying the traffic)"
    if not addr.is_global:
        return "", "", "exit IP is not a public address"
    region = "".join(c for c in str(doc.get("region") or "")[:40] if c.isprintable())
    return str(addr), region, ""


def _fetch(path: str, key: str) -> tuple[int, bytes]:
    """GET the route over the relay socket; OSError/HTTPException for any transport problem."""
    sock = vpnupstream.unix_connect(path)
    try:
        sock.settimeout(TIMEOUT_S)
        conn = http.client.HTTPConnection("127.0.0.1", relay.CTL_PORT, timeout=TIMEOUT_S)
        conn.sock = sock  # a ready socket: no direct connect happens
        conn.request("GET", ROUTE, headers={"X-Api-Key": key, "Connection": "close"})
        resp = conn.getresponse()
        return resp.status, resp.read(BODY_MAX)
    finally:
        sock.close()


class ExitGuard:
    """The freshest verdict on the VPN exit; `verdict()` is what every web-vpn connection asks."""

    def __init__(
        self,
        cfg: Config,
        state_file: str,
        *,
        fetch: Callable[[str, str], tuple[int, bytes]] = _fetch,
        read_key: Callable[[str], str] = vpnupstream.read_secret,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        env: Mapping[str, str] | None = None,
        emit: Callable[[str, str, str], None] | None = None,
        active: Callable[[], bool] = lambda: True,
    ) -> None:
        """All injectable: the gate runs this with a fake control server and no network."""
        self.sock = relay.sock_path(cfg, "ctl")
        self._state_file, self._fetch, self._read_key = state_file, fetch, read_key
        self._clock, self._wall, self._emit, self._active = clock, wall, emit, active
        self._env = os.environ if env is None else env
        self._lock = threading.Lock()
        self._at: float | None = None  # when the exit was last verified (None: frozen)
        self._home: frozenset[str] = frozenset()
        self._exit = ""
        self._region = ""
        self._why = "not checked yet"
        self._last: tuple[bool, str] | None = None

    def check(self) -> None:
        """One pass; never raises (any surprise freezes)."""
        with self._lock:
            self._check()

    def _check(self) -> None:
        home: frozenset[str] = frozenset()
        ip = region = ""
        try:
            home, why = home_of(self._env.get("CCT_EGRESS_HOME_IP", ""))
            if not why:
                name = self._env.get("CCT_EGRESS_GUARD_KEY") or DEFAULT_KEY
                key = self._read_key(name)
                why = "" if key else secretprov.missing(name)
            if not why:
                try:
                    status, body = self._fetch(self.sock, key)
                except (OSError, http.client.HTTPException):
                    why = "control server unreachable or timed out (is the ctl relay up?)"
                else:
                    ip, region, why = judge(status, body, home)
        except Exception:  # noqa: BLE001 -- a guard that dies must freeze, not crash the broker
            ip, region, why = "", "", "exit check failed unexpectedly"
        self._at = None if why else self._clock()
        self._home = home if not why else frozenset()
        self._exit, self._region, self._why = ip, region, why
        self._publish()

    def _publish(self) -> None:
        """The state file (every pass) and one decision-log row per CHANGE of verdict."""
        verified = self._at is not None
        now = (verified, self._exit if verified else self._why)
        if self._emit and now != self._last:
            text = f"verified exit {self._exit} {self._region}".rstrip() if verified else self._why
            self._emit("GUARD", "exit", text if verified else f"FROZEN: {text}")
        self._last = now
        doc = {
            "verified": verified,
            "why": self._why,
            "exit": self._exit,
            "region": self._region,
            "at": self._wall(),
        }
        with contextlib.suppress(OSError):
            privdirs.makedirs(os.path.dirname(self._state_file))
            tmp = f"{self._state_file}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            os.replace(tmp, self._state_file)

    def verdict(self) -> tuple[str, frozenset[str], frozenset[str]]:
        """('', home IPs, exit IPs) while the exit is verified and fresh, else (why, {}, {}).

        A verdict older than `STALE_S` (the loop is dead or stuck) is re-checked right here.
        """
        with self._lock:
            if self._at is None or self._clock() - self._at > STALE_S:
                self._check()
            if self._at is None:
                return self._why, frozenset(), frozenset()
            return "", self._home, frozenset({self._exit})

    def run(self, stop: threading.Event) -> None:
        """The 60 s loop (a thread): check while the cell is web-vpn, until `stop`."""
        while True:
            if self._active():
                self.check()
            if stop.wait(EVERY_S):
                return


def describe(path: str, wall: Callable[[], float] = time.time) -> str:
    """One `status` line from the state file the broker keeps ('' is never returned)."""
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        age = max(0.0, wall() - float(doc["at"]))
        verified, why = bool(doc["verified"]), str(doc["why"])
        where = f"{doc['exit']} {doc['region']}".strip()
    except (OSError, ValueError, KeyError, TypeError):
        return "exit guard: no verdict yet (the broker has not run a check)"
    if age > STATE_FRESH_S:
        return f"exit guard: STALE, last pass {age:.0f}s ago (broker not running?)"
    if verified:
        return f"exit guard: verified exit {where} ({age:.0f}s ago)"
    return f"exit guard: FROZEN, all web-vpn refused: {why} ({age:.0f}s ago)"
