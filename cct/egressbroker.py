"""The per-org egress broker: the ONLY way out of an org container (series PR C).

The container has no network namespace of its own (`--network=none`). A tiny forwarder inside it
(`cct-fwd`, in the org image) listens on 127.0.0.1:3128 and pipes each connection to the unix
socket `<cct dir>/egress-sock/<org folder>/proxy.sock` (mounted read-only); this broker, a host
process of the org's owner,
answers on that socket as an HTTP CONNECT proxy and decides, per connection, from the org's
live `net` setting (read at every connection: a switch needs no restart):

  cct org set-net <org> none|allowlist|web-vpn|full [allow=host:port,host:port] [ports=80,443]
  cct org net [<org>] [--json]   (allowlist/web-vpn cells also show used/limit, see netlimits.py)

`allow=@pkg-mirrors` (deb.debian.org, pypi.org, files.pythonhosted.org, registry.npmjs.org) and
`@git-mirrors` (github.com and its download hosts) expand to host:443 entries when written; the
entries are what is stored, and adding them is a widening like any other host.

  none       nothing leaves (the default of a container org)
  allowlist  only the listed host:port (`*.example.com:443` allowed for a name)
  full       any PUBLIC address, plus the exact `allow=` entries that are IP LITERALS
             (`full allow=127.0.0.1:18793`: that address and that port, nothing around it)
  web-vpn    only through the relay and gluetun (`vpnupstream`): a CONNECT, or a plain-http
             request in absolute form rewritten to origin form (`httpfwd`); 443 must open with TLS

Whatever the mode, a target that resolves to a non-public address (loopback, RFC1918, tailnet
100.64/10, link-local, ULA, ...) is refused, so the container cannot reach this host, the LAN or
the tailnet. The one exception is deliberate: in `allowlist` AND `full` mode an entry whose host
is an IP LITERAL (`100.64.0.20:8080`) may name a private address, because the human wrote that
address (exact IP, exact port: no CIDR, wildcard or port range). A NAME that resolves privately
is always refused, listed or not (DNS must not be a way in). The broker connects
to the address it checked, never re-resolving. Every decision is one line in `egress/<org>.log`
(past `REFUSE_ROWS` refusals a minute the rest are counted in one row).

A name must be a plain host name (`vpnrules.plain_host`) before it is matched or looked up, and a
name the list refuses is never looked up. An open tunnel is judged again by the live setting every
`POLICY_S`: one the new setting forbids is CUT.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import select
import socket
import socketserver
import stat
import struct
import threading
import time
from functools import partial
from typing import TYPE_CHECKING, Any

from . import (
    cellbrowser,
    exitguard,
    httpfwd,
    isolation,
    netlimits,
    privdirs,
    proxyshared,
    relay,
    toolscatalog,
    vpnrules,
    vpnupstream,
)
from .errors import EXIT_BLOCKED, CctError, usage

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

__all__ = [
    "Broker",
    "command",
    "decide",
    "ensure",
    "idle_for",
    "log_path",
    "parse_allow",
    "retire",
    "serve",
    "sock_path",
    "target_why",
]

SETTING_KEY = "net"
# `web-vpn` is DATA plus the pure rules (`vpnrules`) so far (permission profiles S1, S2): the broker
# answers 503 "not built" to every connection of a web-vpn cell until the upstream exists (S4).
MODES = ("none", "allowlist", "web-vpn", "full")
IDLE_S = 300.0
LONG_IDLE_MARGIN_S = 60.0  # the boxproxy tunnel outlives boxproxy's own install limit by this much
# The broker is a HOST process (ours, in no cgroup) that a contained agent talks to, so the agent
# must not be able to make it grow: a cap on live connections, a deadline for the request head,
# a cap on header lines (Opus F10).
MAX_CONN = 64
HEADER_S = 15.0
MAX_HEADERS = 64
MAX_HEAD = 65536  # the whole request head (line + headers); more is a 431
MAX_LINE = 16384  # one request or header line (common servers allow 8-16 KB); longer is a 431
WATCH_S = 5.0
# How often an open tunnel is judged again by the cell's live setting. A cut can take twice that:
# almost one POLICY_S waiting for data, then one more in a send the peer does not take.
POLICY_S = 5.0
RETIRE_S = 15.0  # how long `retire` waits for a broker to notice (WATCH_S) and exit
REFUSE_ROWS = 300  # refusal rows a minute per log: a cell that loops must not fill the host's disk
LIMITED = ("allowlist", "web-vpn")  # the modes the limits (`netlimits`) and the request log cover
_HOST = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")


def _is_num(text: str) -> bool:
    """ASCII digits only: `str.isdigit` also takes a superscript `\u00b3`, which `int` rejects."""
    return text.isascii() and text.isdigit()


def parse_allow(item: str) -> tuple[str, int]:
    """`host:port` (host lowercase; `*.suffix` or an IPv4 literal allowed) or a usage error."""
    host, _, port = item.strip().lower().rpartition(":")
    if not host or not _is_num(port) or not 0 < int(port) < 65536 or not _HOST.fullmatch(host):
        raise usage(f"cct org set-net: {item!r} is not host:port (api.mistral.ai:443)")
    return host, int(port)


def _stored(cfg: Config, org: str, fleet: str = "") -> dict[str, Any]:
    from . import settings

    if fleet:  # a fleet cell keeps its own allowlist, in the fleet's scope
        return settings.stored(cfg, "fleet", fleet, SETTING_KEY)
    return settings.stored(cfg, "org", org, SETTING_KEY)


def effective(cfg: Config, org: str, fleet: str = "") -> dict[str, Any]:
    """`{mode, allow}`: `none` with an empty list when nothing is set (`fleet`: that cell's)."""
    st = _stored(cfg, org, fleet)
    mode = st.get("mode") if st.get("mode") in MODES else "none"
    out: dict[str, Any] = {
        "mode": mode,
        "allow": [a for a in st.get("allow", []) if isinstance(a, str)],
    }
    if mode == "web-vpn":  # only web-vpn has ports; a stored value out of range is narrowed
        out["ports"] = vpnrules.clean_ports(st.get("ports", list(vpnrules.DEFAULT_PORTS)))
    return out


def _public(addr: str) -> bool:
    """A public IPv4 by web-vpn's own rules; no IPv6 form is ever public here."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return isinstance(ip, ipaddress.IPv4Address) and vpnrules.public_v4(ip)


def parse_literal(item: str) -> tuple[str, int]:
    """`ipv4:port` (the only `allow=` form `full` mode takes) or a usage error."""
    host, _, port = item.strip().rpartition(":")
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        raise usage(
            f"cct org set-net: in full mode allow= takes an exact IPv4 literal and port "
            f"(127.0.0.1:18793), not {item.strip()!r}: no names, CIDR ranges or wildcards"
        ) from None
    return parse_allow(f"{host}:{port}")


def _checker(mode: str) -> Callable[[str], tuple[str, int]]:
    return parse_literal if mode == "full" else parse_allow


def _row(cfg: Config, org: str, fleet: str) -> dict[str, Any]:
    row = {"org": org, **({"fleet": fleet} if fleet else {}), **effective(cfg, org, fleet)}
    if row["mode"] == "full":
        row["exceptions"] = exceptions(row)
    return row


def exceptions(st: dict[str, Any]) -> list[str]:
    """The private-address exceptions a `full` setting carries: its IPv4-literal `allow=` entries.

    Names (left over from an earlier allowlist) are ignored, never an error: they open nothing.
    """
    out = []
    for a in st.get("allow", []):
        try:
            host, port = parse_literal(a)
        except CctError:
            continue
        out.append(f"{host}:{port}")
    return out


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _match(entry: str, host: str) -> bool:
    if entry.startswith("*."):
        return host.endswith(entry[1:]) and len(host) > len(entry) - 1
    return entry == host


def listed(allow: list[str], addr: str) -> bool:
    """True when the `host:port` text `addr` is covered by the row's `allow` entries."""
    host, port = parse_allow(addr)
    return any(p == port and _match(h, host) for h, p in map(parse_allow, allow))


def _ruled(st: dict[str, Any], name: str, port: int) -> tuple[str, str]:
    """(the entry that covers `name:port`, '') or ('', why not), before any lookup.

    `name` is `plain_host`'s answer ('' = not a host name). The entry is '' in `full` mode for
    anything but a literal the human wrote.
    """
    mode = st.get("mode", "none")
    if mode == "none":
        return "", "egress is off for this org (cct org set-net)"
    if mode not in ("allowlist", "full"):
        return "", "unknown egress mode"
    if not name:
        return "", "not a plain host name"
    if mode == "full":  # a NAME never matches: exceptions are literals
        return (name if f"{name}:{port}" in exceptions(st) else ""), ""
    entries = [parse_allow(a) for a in st.get("allow", [])]
    hits = [h for h, p in entries if p == port and _match(h, name)]
    if not hits:
        return "", f"{name}:{port} is not on the allowlist"
    return (name if name in hits else hits[0]), ""


def _own(st: dict[str, Any], entry: str, home: str) -> tuple[frozenset[str], str]:
    """(our home addresses this target may not reach, '') or (none, why the value is unusable)."""
    if home.strip() and (st["mode"] == "full" or entry.startswith("*.")):
        return exitguard.home_of(home)
    return frozenset(), ""


def target_why(st: dict[str, Any], host: str, port: int, home: str = "") -> str:
    """Why the requested NAME and port are refused, before anything is resolved ('' = go on).

    A lookup is itself a way out (`<data>.attacker.example`): only a name that passed is resolved.
    """
    entry, why = _ruled(st, vpnrules.plain_host(host), port)
    return why or _own(st, entry, home)[1]


def decide(
    st: dict[str, Any], host: str, port: int, addrs: list[str], home: str = ""
) -> tuple[list[str], str]:
    """(addresses the broker may connect to, '') or ([], why not). Pure.

    `home` is the raw `CCT_EGRESS_HOME_IP`: `full` mode and a WILDCARD entry never dial those
    addresses (a literal or an exact name the human wrote may), and refuse everything when the
    value is set but unreadable.
    """
    name = vpnrules.plain_host(host)
    entry, why = _ruled(st, name, port)
    if why:
        return [], why
    named_ip = entry == name and _is_ip(name)  # the human wrote this very address
    own, why = _own(st, entry, home)
    if why:
        return [], why
    if not addrs:
        return [], f"{name} does not resolve"
    ok = [a for a in addrs if (_public(a) and a not in own) or (named_ip and a == name)]
    if not ok and own.intersection(addrs):
        return [], f"{name} resolves to our own home address"
    if not ok:
        return [], f"{name} resolves to a non-public address (loopback/LAN/tailnet are refused)"
    return ok, ""


def sock_dir(cfg: Config, org: str, fleet: str = "") -> str:
    """The broker's socket directory: ours (the host's), OUTSIDE the org folder the agent can write.

    It is mounted READ-ONLY into the container, and the org user reaches it through a
    traverse-only ACL (`provision-runner`). Inside the org folder (the old place) the agent could
    delete the socket (a second broker per delete) or swap the directory for a symlink (Opus F11).

    A fleet cell provisioned at its cell root keeps it OUTSIDE /home, at `<cell root>/sock`
    (`isolation.migrated`); one not yet re-provisioned keeps the old place under the cct dir.
    """
    if isolation.migrated(cfg, org, fleet):
        return os.path.join(isolation.cell_root(cfg, org, fleet), "sock")
    return os.path.join(cfg.cct_dir, "egress-sock", isolation.cell_name(cfg, org, fleet))


def sock_path(cfg: Config, org: str, fleet: str = "") -> str:
    """Where the container finds the broker: `<sock_dir>/proxy.sock`."""
    return os.path.join(sock_dir(cfg, org, fleet), "proxy.sock")


def log_path(cfg: Config, org: str, fleet: str = "") -> str:
    """The cell's decision log, `<cct dir>/egress/<cell slug>.log`."""
    return os.path.join(cfg.cct_dir, "egress", f"{isolation.cell_slug(org, fleet)}.log")


def budget_path(cfg: Config, org: str, fleet: str = "") -> str:
    """The cell's persisted daily byte counters, `<cct dir>/egress/<cell slug>.budget.json`."""
    return os.path.join(cfg.cct_dir, "egress", f"{isolation.cell_slug(org, fleet)}.budget.json")


def req_path(cfg: Config, org: str, fleet: str = "") -> str:
    """The cell's request log (host, port, bytes; no paths), `<cell slug>.req.jsonl`."""
    return os.path.join(cfg.cct_dir, "egress", f"{isolation.cell_slug(org, fleet)}.req.jsonl")


def limits_of(cfg: Config, org: str, fleet: str = "") -> dict[str, int]:
    """The cell's effective limits (`rate hostrate conns down up`), read live at every use."""
    eff = isolation.effective_sandbox(cfg, org, fleet)
    return {k: int(eff[k]) for k in isolation.LIMIT_DEFAULTS}


def _resolve(host: str, port: int) -> list[str]:
    if _is_ip(host):
        return [host]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return []
    return list(dict.fromkeys(str(i[4][0]) for i in infos))


def idle_for(cfg: Config, host: str, port: int) -> float:
    """The idle deadline of one tunnel: `IDLE_S`, except the exact configured cct-boxproxy address.

    An install is ONE request whose answer only comes when boxd finishes (up to boxproxy's
    BOXPROXY_INSTALL_TIMEOUT_S), so that tunnel stays open that long plus a margin; every other
    destination keeps `IDLE_S`. No new setting: the address is `CCT_BOXPROXY_ADDR` (the
    allowlist row the human added), matched as exact host:port.
    """
    addr = (cfg.env.get("CCT_BOXPROXY_ADDR") or "").strip() or proxyshared.BOXPROXY_DEFAULT_ADDR
    if f"{host.lower()}:{port}" == addr.lower():
        return max(IDLE_S, proxyshared.BOXPROXY_INSTALL_TIMEOUT_S + LONG_IDLE_MARGIN_S)
    return IDLE_S


def _connect(addr: str, port: int) -> socket.socket:
    return socket.create_connection((addr, port), timeout=10)


def _prepare_path(path: str) -> None:
    """Make `path`'s directory ours and the path free, never following an agent's symlink.

    The socket lives in the org folder, which the contained agent can write. It could replace
    `.cct-egress` with a symlink so this host process (as our user) binds, unlinks and chmods inside
    any user-writable directory (Opus F11). So the parent must be a REAL directory owned by us
    (lstat, no follow), and only an old SOCKET at the path is removed.
    """
    parent = os.path.dirname(path)
    if not os.path.lexists(parent):
        os.makedirs(parent, exist_ok=True)
    st = os.lstat(parent)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise CctError(
            f"cct: the egress socket directory {parent} is not a plain directory of ours "
            "(a symlink or another owner): refusing to bind there",
            1,
        )
    try:
        old = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(old.st_mode):
        raise CctError(f"cct: {path} exists and is not a socket: refusing to replace it", 1)
    os.unlink(path)


def watch(srv: socketserver.BaseServer, path: str, ino: int, every: float = WATCH_S) -> None:
    """Shut `srv` down once the socket at `path` is no longer the one it bound (deleted/replaced).

    An agent that deletes `proxy.sock` makes `_alive` false, so the next launch starts a second
    broker; without this the first one would run forever (a leak per delete, Opus F11).
    """
    while True:
        time.sleep(every)
        try:
            same = os.stat(path).st_ino == ino
        except OSError:
            same = False
        if not same:
            srv.shutdown()
            return


class _Rows:
    """How many refusal rows one log still takes this minute; the rest are only counted."""

    def __init__(self) -> None:
        self.start, self.n = time.monotonic(), 0

    def roll(self) -> int:
        """Start a new minute when it is time; returns how many rows the last one left out."""
        now = time.monotonic()
        if now - self.start < 60.0:
            return 0
        left_out = max(0, self.n - REFUSE_ROWS)
        self.start, self.n = now, 0
        return left_out

    def take(self) -> bool:
        """Count one refusal: True when its row may be written."""
        self.n += 1
        return self.n <= REFUSE_ROWS


def _shown(text: str) -> str:
    """Cell text for a log line: anything but printable ASCII is escaped (no NUL, no ESC)."""
    return "".join(c if " " <= c <= "~" else c.encode("unicode_escape").decode() for c in text)


class Broker(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """The CONNECT proxy. `resolve`/`connect` are injectable so tests never touch a network."""

    daemon_threads = True

    def __init__(
        self,
        path: str,
        cfg: Config,
        org: str,
        resolve: Callable[[str, int], list[str]] = _resolve,
        connect: Callable[[str, int], socket.socket] = _connect,
        fleet: str = "",
        vpn: vpnupstream.Upstream | None = None,
    ) -> None:
        """Bind `path` (0660) and remember how to decide."""
        self.cfg, self.org, self.resolve, self.connect = cfg, org, resolve, connect
        self.vpn = vpn or vpnupstream.Upstream(cfg)
        self.fleet = fleet
        self.slots = threading.BoundedSemaphore(MAX_CONN)
        self.log_lock = threading.Lock()
        self.denies, self.req_denies = _Rows(), _Rows()  # used under log_lock
        self.limits = netlimits.Limits(
            budget_path(cfg, org, fleet), isolation.cell_slug(org, fleet), self.req_log
        )
        _prepare_path(path)
        super().__init__(path, _Handler)
        os.chmod(path, 0o666)  # noqa: S103 -- the dir (0700 + one traverse ACL) gates access

    def log(self, verdict: str, target: str, why: str = "") -> None:
        """One line per decision (refusals: `REFUSE_ROWS` a minute, then a count); never raises."""
        path = log_path(self.cfg, self.org, self.fleet)
        with contextlib.suppress(OSError):
            privdirs.makedirs(os.path.dirname(path))
            with self.log_lock:
                rows = [f"{verdict} {_shown(target)} {_shown(why)}\n"]
                if left_out := self.denies.roll():
                    rows.insert(0, f"DENY - {left_out} more refusals in a minute, not listed\n")
                if verdict == "DENY" and not self.denies.take():
                    rows.pop()
                if not rows:
                    return
                proxyshared.rotate(path)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.writelines(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {r}" for r in rows)

    def req_log(self, rec: dict[str, Any]) -> None:
        """One JSON line per finished connection (0600, rotated and compressed, never deleted).

        Refusals past `REFUSE_ROWS` a minute get no line (the decision log carries their count).
        """
        path = req_path(self.cfg, self.org, self.fleet)
        with contextlib.suppress(OSError):
            privdirs.makedirs(os.path.dirname(path))
            with self.log_lock:
                self.req_denies.roll()
                if rec.get("verdict") == "DENY" and not self.req_denies.take():
                    return
                proxyshared.rotate(path)
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec) + "\n")


class _Handler(socketserver.StreamRequestHandler):
    server: Broker
    rbufsize = 0  # unbuffered: a request body that follows the head must stay on the socket
    plain: httpfwd.Forward | None = None  # set for a plain-http request (web-vpn only)

    def handle(self) -> None:
        if not self.server.slots.acquire(blocking=False):
            return self._refuse(503, "too many connections", "")
        try:
            self._handle()
        except OSError:
            return None  # a slow or vanished client: the deadline or the peer ended it
        finally:
            self.server.slots.release()

    def _handle(self) -> None:  # noqa: PLR0911 -- one early return per refusal
        deadline, used = time.monotonic() + HEADER_S, 0  # ONE deadline and ONE size for the head
        heads: list[bytes] = []
        line, raw = "", b""
        try:
            for n in range(MAX_HEADERS + 1):  # the request line, then the header lines
                got = self._read_line(deadline)
                used += len(got)
                if n == 0:
                    if not got:
                        # Connect-and-close: the liveness probe (`_alive`, run by `cct org
                        # egress-unit status` and `ensure`) or a port scan. Nothing was asked, so
                        # nothing is decided or logged. It used to log "DENY only CONNECT", and
                        # `status` then showed its own probe as the cell's last decision whenever
                        # the broker thread was quick.
                        return None
                    raw = got
                    line = raw.decode("latin-1").strip()
                if len(got) > MAX_LINE:  # never hand on half a line: the rest would parse as new
                    what = "request line" if n == 0 else "header line"
                    return self._refuse(431, f"{what} longer than {MAX_LINE} bytes", line[:60])
                if used > MAX_HEAD:
                    return self._refuse(
                        431, f"request head larger than {MAX_HEAD} bytes", line[:60]
                    )
                if n and got in (b"\r\n", b"\n", b""):
                    break  # a CONNECT carries no header we use; a plain request's are rewritten
                if n:
                    heads.append(got)
            else:
                return self._refuse(431, "too many header lines", line[:60])
        except TimeoutError:
            return self._refuse(408, f"request head not complete in {HEADER_S:g} s", line[:60])
        parts = line.split()
        if len(parts) == 3 and parts[0] != "CONNECT" and self._web_vpn():
            return self._forward(raw, parts, heads)
        if len(parts) != 3 or parts[0] != "CONNECT":
            return self._refuse(405, "only CONNECT (https) goes through the broker", line[:60])
        host, _, port_s = parts[1].rpartition(":")
        if not host or not _is_num(port_s) or not 0 < int(port_s) < 65536:
            return self._refuse(400, "bad CONNECT target", parts[1][:80])
        return self._route(host, int(port_s))

    def _read_line(self, deadline: float) -> bytes:
        """One line (newline kept), at most `MAX_LINE`+1 bytes, before `deadline` (TimeoutError).

        Peeks a block and takes exactly up to the newline, so bytes after the head stay on the
        socket (a request body) and a drip of single bytes cannot outlast the one deadline.
        """
        buf: bytes = b""  # self.request is untyped: keep the result bytes for the caller
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            self.request.settimeout(left)
            seen = self.request.recv(MAX_LINE + 1 - len(buf), socket.MSG_PEEK)
            if not seen:
                return buf  # the client closed
            nl = seen.find(b"\n")
            buf += self.request.recv(nl + 1 if nl >= 0 else len(seen))
            if nl >= 0 or len(buf) > MAX_LINE:
                return buf

    def _web_vpn(self) -> bool:
        """True when this cell is web-vpn now (the only mode that forwards plain http)."""
        mode = effective(self.server.cfg, self.server.org, self.server.fleet)["mode"]
        return bool(mode == "web-vpn")

    def _forward(self, raw: bytes, parts: list[str], heads: list[bytes]) -> None:
        """A plain-http request (absolute-form): rewritten to origin form, then routed as a CONNECT.

        It takes the very path a CONNECT takes (`_route`: limits, rules, DoH, exit guard, the
        tunnel), so it is judged, counted and logged the same; only the first bytes differ.
        """
        try:
            self.plain = httpfwd.rewrite(raw, parts, heads)
        except httpfwd.FwdError as exc:
            return self._refuse_plain(exc, parts[0])
        return self._route(self.plain.host, self.plain.port)

    def _refuse_plain(self, exc: httpfwd.FwdError, method: str) -> None:
        """A plain request refused before any dial (400/431): decision log AND a req.jsonl row."""
        srv = self.server
        host, _, port_s = exc.target.rpartition(":")
        lim = limits_of(srv.cfg, srv.org, srv.fleet)
        tk = netlimits.Ticket(srv.limits, host or "-", int(port_s) if port_s.isdigit() else 0, lim)
        tk.kind, tk.method = "HTTP", method if re.fullmatch(r"[A-Z]{3,12}", method) else "?"
        try:
            return self._refuse(exc.code, exc.why, exc.target or method[:12], 0, tk)
        finally:
            tk.close()

    def _route(self, host: str, port: int) -> None:
        srv = self.server
        st = effective(srv.cfg, srv.org, srv.fleet)
        if st["mode"] not in LIMITED:  # `full` is uncounted, `none` refuses below
            return self._dispatch(st, host, port, None)
        # the limits come first: they also cap the DoH lookups and the dials a loop would cause
        tk = srv.limits.admit(host, port, limits_of(srv.cfg, srv.org, srv.fleet))
        try:
            if tk.code:
                return self._refuse(tk.code, tk.why, f"{tk.host}:{port}", tk.retry, tk)
            return self._dispatch(st, host, port, tk)
        finally:
            tk.close()

    def _dispatch(
        self, st: dict[str, Any], host: str, port: int, tk: netlimits.Ticket | None
    ) -> None:
        if st["mode"] == "web-vpn":  # only through the relay and gluetun, never direct
            assert tk is not None  # noqa: S101 -- web-vpn is always counted (LIMITED)
            return self._route_vpn(host, port, st["ports"], tk, st["allow"])
        home = self.server.cfg.env.get("CCT_EGRESS_HOME_IP", "")
        if why := target_why(st, host, port, home):  # refused before any lookup
            return self._refuse(403, why, f"{host}:{port}", 0, tk)
        host = vpnrules.plain_host(host)  # from here on only this: resolved, judged, dialled
        addrs, why = decide(st, host, port, self.server.resolve(host, port), home)
        if why:  # one text for "no such name" and "private": the two would map the home network
            return self._refuse(403, why, f"{host}:{port}", 0, tk, vpnrules.ADDR_REFUSED)
        for a in addrs:
            try:
                up = self.server.connect(a, port)
            except OSError:
                continue
            lit = "" if _public(a) else " allowed-by-literal"  # the human's exact private address
            self.server.log("ALLOW", f"{host}:{port}", f"-> {a} ({st['mode']}){lit}")
            self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            self.wfile.flush()
            self.request.settimeout(None)  # the pipe has its own idle deadline
            if tk:
                tk.ip = a
            still = partial(self._policy_why, host, port, a, False)
            return self._pipe(
                up, tk, idle_for(self.server.cfg, host, port), f"{host}:{port}", still
            )
        return self._refuse(502, "could not connect", f"{host}:{port}", 0, tk)

    def _local_relay(self, host: str, port: int, allow: list[str]) -> str:
        """`model`/`report` when `host:port` is that relay's exact loopback `allow=` literal."""
        if self.plain is not None or f"{host}:{port}" not in allow:
            return ""  # only a CONNECT to a literal the human wrote; a plain request never
        # report first: its port is fixed, the model's comes from a setting an agent can edit
        for svc in ("report", "model"):
            if host == relay.HOST and port == relay.default_port(self.server.cfg, svc):
                return svc
        return ""

    def _policy_why(self, host: str, port: int, ip: str, relayed: bool) -> str:
        """'' while the cell's setting NOW still allows this open tunnel, else why it is cut.

        `relayed`: the tunnel goes through a relay (web-vpn), not straight from this host. A
        setting that cannot be read allows nothing.
        """
        srv = self.server
        try:
            st = effective(srv.cfg, srv.org, srv.fleet)
            if st["mode"] != "web-vpn":
                home = srv.cfg.env.get("CCT_EGRESS_HOME_IP", "")
                why = decide(st, host, port, [ip], home)[1]
            elif not relayed:
                why = "a direct tunnel in a web-vpn cell"
            elif ip == relay.HOST:  # a host-local service: only while its literal is listed
                listed_now = self._local_relay(host, port, st["allow"])
                why = "" if listed_now else f"{host}:{port} is not on the allowlist"
            else:
                why = vpnrules.target_why(host, port, st["ports"])
        except Exception as exc:  # noqa: BLE001 -- fail closed, whatever broke the read
            why = f"the setting cannot be read ({type(exc).__name__})"
        return f"setting changed: {why}" if why else ""

    def _route_local(self, svc: str, host: str, port: int, tk: netlimits.Ticket) -> None:
        """Model filter / cell report: its fixed-target relay, never the VPN; counted, logged."""
        target = f"{host}:{port}"
        try:
            up = self.server.vpn.local(svc)
        except vpnupstream.UpstreamError as exc:
            return self._refuse(exc.code, f"{exc.tag}: {exc.why}", target, 0, tk)
        tk.ip = relay.HOST
        self.server.log("ALLOW", target, f"-> {svc} relay (host-local)")
        with contextlib.closing(up):
            self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            self.wfile.flush()
            self.request.settimeout(None)
            still = partial(self._policy_why, host, port, relay.HOST, True)
            return self._pipe(up, tk, target=target, still=still)

    def _route_vpn(  # noqa: PLR0911 -- one early return per refusal
        self,
        host: str,
        port: int,
        ports: list[int],
        tk: netlimits.Ticket,
        allow: list[str] | None = None,
    ) -> None:
        target = f"{host}:{port}"
        if svc := self._local_relay(host.lower(), port, allow or []):
            return self._route_local(svc, host.lower(), port, tk)
        if self.plain is None and port == 80:  # port 80 always goes through the HTTP parser
            return self._refuse(
                403, "port 80 is plain http: send the request, not CONNECT", target, 0, tk
            )
        if self.plain is not None and port == 443:  # and 443 always gets the TLS check
            return self._refuse(403, "port 443 is TLS: use CONNECT, not plain http", target, 0, tk)
        try:
            ip, up = self.server.vpn.open(host, port, ports)
        except vpnupstream.UpstreamError as exc:  # every failure refuses; there is no fallback
            say = f"{exc.tag}: {exc.say}" if exc.say else ""
            return self._refuse(exc.code, f"{exc.tag}: {exc.why}", target, 0, tk, say)
        tk.ip = ip
        if self.plain:  # the request log says HTTP and the verb, not CONNECT/TLS
            tk.kind, tk.method = "HTTP", self.plain.method
        via = f"web-vpn {self.plain.method}" if self.plain else "web-vpn"
        self.server.log("ALLOW", target, f"-> {ip} ({via})")
        still = partial(self._policy_why, host, port, ip, True)
        with contextlib.closing(up):  # closed on every way out, also a failed first send
            if self.plain:  # the rewritten head is the first thing the web server hears
                if why := tk.charge(len(self.plain.head), True):  # counted: it is upload too
                    return self.server.log("CUT", target, why)
                ended = self._judge(tk, target, still)
                # asked before the first byte: the setting may have changed while we dialled
                if ended() or not self._send(up, self.plain.head, tk, target, IDLE_S, ended):
                    return None
                if self.plain.upgrade and not self._switching(up, tk):
                    return None
            else:
                self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                self.wfile.flush()
                if port == 443 and not self._tls_hello():  # the first bytes must be a TLS hello
                    return self.server.log("CUT", target, tk.cut("non-TLS on 443"))
            self.request.settimeout(None)
            return self._pipe(up, tk, target=target, still=still)

    def _switching(self, up: socket.socket, tk: netlimits.Ticket) -> bool:
        """After an Upgrade head: True once the origin said `101` (bytes then pass untouched).

        No client byte is forwarded before that, so a pipelined second request cannot ride on the
        admitted connection; any other answer (or silence) is relayed once and the connection ends.
        """
        up.settimeout(HEADER_S)
        buf = b""
        with contextlib.suppress(OSError):  # a timeout or a reset: whatever came is the answer
            while b"\r\n\r\n" not in buf and len(buf) < 8192:
                chunk = up.recv(8192)
                if not chunk:
                    break
                buf += chunk
        up.settimeout(None)
        if buf and (why := tk.charge(len(buf), False)):
            self.server.log("CUT", f"{tk.host}:{tk.port}", why)
            return False
        with contextlib.suppress(OSError):
            self.wfile.write(buf)
            self.wfile.flush()
        ok = buf.startswith((b"HTTP/1.1 101", b"HTTP/1.0 101"))
        if not ok:
            self.server.log("CUT", f"{tk.host}:{tk.port}", "upgrade refused by the origin")
        return ok

    def _tls_hello(self) -> bool:
        """Peek (consume nothing) the first client bytes: must be a TLS record header, in time."""
        end = time.monotonic() + HEADER_S
        while time.monotonic() < end:
            try:
                first = self.request.recv(2, socket.MSG_PEEK)
            except OSError:  # nothing came before the socket deadline
                return False
            seen = httpfwd.tls_start(first)
            if seen is not None:
                return seen
            time.sleep(0.02)  # one byte so far (0x16): wait for the second
        return False

    def _refuse(
        self,
        code: int,
        why: str,
        target: str,
        retry: int = 0,
        tk: netlimits.Ticket | None = None,
        say: str = "",
    ) -> None:
        """Log `why` and answer `code`; the cell hears `say` instead when the reason is ours."""
        self.server.log("DENY", target, why)
        if tk:
            tk.deny(why)
        body = f"cct egress: {say or why}\n".encode()
        after = f"Retry-After: {retry}\r\n" if retry else ""
        head = f"HTTP/1.1 {code} cct-egress\r\n{after}Content-Length: {len(body)}\r\n\r\n"
        with contextlib.suppress(OSError):
            self.wfile.write(head.encode() + body)

    def _judge(
        self, tk: netlimits.Ticket | None, target: str, still: Callable[[], str] | None
    ) -> Callable[[], bool]:
        """A check that is True once the tunnel must end (the CUT is logged by then).

        `still` (the live setting) is asked at the first call and then every `POLICY_S`.
        """
        judge_at = 0.0

        def ended() -> bool:
            nonlocal judge_at
            if still and time.monotonic() >= judge_at:
                if why := still():
                    if tk:
                        tk.cut(why)
                    self.server.log("CUT", target, why)
                    return True
                judge_at = time.monotonic() + POLICY_S
            if tk and (why := tk.expired()):
                self.server.log("CUT", f"{tk.host}:{tk.port}", why)
                return True
            return False

        return ended

    def _send(
        self,
        dst: socket.socket,
        data: bytes,
        tk: netlimits.Ticket | None,
        target: str,
        idle: float,
        ended: Callable[[], bool],
    ) -> bool:
        """Send all of `data` within `idle`; a stall is a logged CUT, not silence.

        In slices that wait at most `POLICY_S` each: between them `ended` is asked, so a peer
        that takes no data cannot hold open a tunnel the setting forbids by now. With the wait
        in `_pipe` before it, a cut comes at most about 2 * `POLICY_S` (10 s) after the change.
        """
        deadline, rest = time.monotonic() + idle, memoryview(data)
        while (left := deadline - time.monotonic()) > 0:
            dst.settimeout(min(POLICY_S, left))  # nor the 10 s connect timeout the dial left
            with contextlib.suppress(TimeoutError, BlockingIOError):
                rest = rest[dst.send(rest) :]
            if not rest:
                dst.settimeout(idle)
                return True
            if ended():
                return False
        why = f"stalled: peer took no data for {idle:g} s"
        if tk:
            tk.cut(why)
        self.server.log("CUT", target, why)
        return False

    def _pipe(
        self,
        up: socket.socket,
        tk: netlimits.Ticket | None = None,
        idle: float = IDLE_S,
        target: str = "-",
        still: Callable[[], str] | None = None,
    ) -> None:
        """Copy both ways until one side closes, idles out, or (counted cells) a limit cuts it.

        `still` says why the tunnel may not go on ('' = it may): asked at the start (the setting
        may have changed while we dialled) and then every `POLICY_S`, busy or idle; a peer that
        takes no data can delay one question by another `POLICY_S` (see `_send`).
        """
        down = self.request
        socks = [down, up]
        deadline = time.monotonic() + idle
        # The connect timeout (10 s) must not stay on `up`: a send to a slow upstream would raise
        # and the cut looked like a vanished client. `_send` sets its own; recv only runs after
        # select said ready.
        up.settimeout(idle)
        down.settimeout(idle)
        ended = self._judge(tk, target, still)
        with contextlib.closing(up):
            while time.monotonic() < deadline:
                if ended():
                    return None
                ready, _, _ = select.select(socks, [], [], 5.0)
                for s in ready:
                    data = s.recv(65536)
                    if not data:
                        return None
                    if tk and (why := tk.charge(len(data), s is down)):  # before it is forwarded
                        return self.server.log("CUT", f"{tk.host}:{tk.port}", why)
                    if not self._send(up if s is down else down, data, tk, target, idle, ended):
                        return None
                    deadline = time.monotonic() + idle
            if tk:
                tk.cut(f"idle: nothing moved for {round(idle / 60)} minutes")
                self.server.log("CUT", f"{tk.host}:{tk.port}", tk.why)
        return None


def _alive(path: str) -> bool:
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(1.0)
    try:
        s.connect(path)
    except OSError:
        return False
    finally:
        s.close()
    return True


def _listener(path: str) -> int | None:
    """The pid that listens on `path`, by the kernel's word (SO_PEERCRED); None: nobody does.

    A full backlog (a cell may flood the socket) is not "nobody": it is asked again for
    `RETIRE_S`, then the OSError goes to the caller.
    """
    end = time.monotonic() + RETIRE_S
    while True:
        with contextlib.closing(socket.socket(socket.AF_UNIX)) as s:
            s.settimeout(1.0)
            try:
                s.connect(path)
            except (FileNotFoundError, ConnectionRefusedError):
                return None
            except OSError:
                if time.monotonic() >= end:
                    raise
            else:
                raw = s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                return int(struct.unpack("3i", raw)[0])
        time.sleep(0.02)


def retire(path: str) -> int | None:
    """End the broker that serves `path`, whoever started it: its pid once gone, None: nobody.

    Nothing is killed and nothing is found by name: the socket file is removed, `watch` in the
    broker sees that within `WATCH_S` and the process ends, with its open tunnels. The pid (from
    the kernel, held as a pidfd so it cannot be reused) only proves the exit; a broker that stays
    is an error.
    """
    try:
        pid = _listener(path)
    except OSError as exc:
        _prepare_path(path)  # the broker still ends by its watch; only the proof is missing
        raise CctError(
            f"cct: the egress broker at {path} does not answer ({exc}): its socket is removed, so"
            " it should end within seconds, but that is NOT confirmed",
            1,
        ) from None
    if pid is None:
        return None
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:  # it ended between the two calls
        return pid
    try:
        _prepare_path(path)  # removes a socket of ours only, never through a symlink
        if not select.select([fd], [], [], RETIRE_S)[0]:
            raise CctError(
                f"cct: the egress broker at {path} (pid {pid}) is still running {RETIRE_S:g} s"
                " after its socket was removed: its open tunnels still carry data; end that"
                " process by hand",
                1,
            )
    finally:
        os.close(fd)
    return pid


def _taken(path: str) -> bool:
    """True unless nobody listens on `path`: a broker too busy to answer still holds its cell."""
    with contextlib.closing(socket.socket(socket.AF_UNIX)) as s:
        s.settimeout(1.0)
        try:
            s.connect(path)
        except (FileNotFoundError, ConnectionRefusedError):
            return False
        except OSError:
            return True
    return True


def _refuse_takeover(cfg: Config, org: str, fleet: str, path: str) -> None:
    """Refuse a broker that would take a cell's egress over, or bring back what the human stopped.

    The rules come from the settings the broker's own caller names, so a second broker is a way
    around the human-only `set-net`. Only the cell's own unit may replace a running one.
    """
    from . import egressunit

    if egressunit.inside(cfg, org, fleet):
        return
    why = ""
    if egressunit.disabled(cfg, org, fleet):
        why = f"its egress is disabled (`{egressunit.hint(org, fleet, 'enable')}` lifts it)"
    elif egressunit.installed(cfg, org, fleet):
        why = f"only its unit {egressunit.unit_name(cfg, org, fleet)} may serve it"
    elif _taken(path):
        why = f"a broker already serves it ({path})"
    if why:
        cell = f"{org}/{fleet}" if fleet else org
        raise CctError(f"cct org egress-serve: refused for cell {cell}: {why}", EXIT_BLOCKED)


def ensure(cfg: Config, org: str, fleet: str = "") -> None:
    """Make the cell's broker answer: its managed unit when it has one, else a detached process.

    A cell whose unit was disabled on purpose (`cct org egress-unit ... disable`) is BLOCKED: a
    clear error, never a silent fallback to a detached broker. That holds after `rm` too: only
    `enable` lifts it. A cell with a unit is served by its unit: when something else answers (a
    broker from before `install`), the unit is started and takes the socket over.
    """
    from . import egressunit

    unit = egressunit.installed(cfg, org, fleet)
    if egressunit.disabled(cfg, org, fleet):
        first = "" if unit else f"`{egressunit.hint(org, fleet, 'install')}`, then "
        raise CctError(
            f"cct: the egress unit of cell {org}{f'/{fleet}' if fleet else ''} is disabled"
            f" ({first}`{egressunit.hint(org, fleet, 'enable')}` re-enables it): launch blocked",
            1,
        )
    path = sock_path(cfg, org, fleet)
    if _alive(path) and (not unit or egressunit.active(cfg, org, fleet)):
        return
    if unit:  # the unit owns the process: start IT, so a launch and the unit never race
        egressunit.start(cfg, org, fleet)
        return
    if effective(cfg, org, fleet)["mode"] == "web-vpn":  # never a detached broker for web-vpn
        raise CctError(
            f"cct: cell {org}{f'/{fleet}' if fleet else ''} is web-vpn: its broker needs the"
            f" AF_UNIX unit (`{egressunit.hint(org, fleet, 'install')}`); launch blocked",
            1,
        )
    from .lifecycle import _spawn_detached, helper_argv

    # CCT_DIR rides in the env: `org egress-serve` takes exactly <org>, and a trailing
    # `--cct-dir <d>` made it refuse ("wrong arguments"), so the broker never came up (M1)
    _spawn_detached(
        [
            *helper_argv(),
            "org",
            "egress-serve",
            org,
            *(["--fleet", fleet] if fleet else []),
        ],
        {**cfg.child_env(), "CCT_DIR": cfg.cct_dir},
    )
    for _ in range(50):
        if _alive(path):
            return
        time.sleep(0.1)
    raise CctError(f"cct: the egress broker of org {org} did not come up ({path})", 1)


def serve(cfg: Config, org: str, fleet: str = "") -> int:
    """`cct org egress-serve <org> [--fleet F]`: run the broker until killed."""
    path = sock_path(cfg, org, fleet)
    _refuse_takeover(cfg, org, fleet, path)
    srv = Broker(path, cfg, org, fleet=fleet)
    vpnupstream.install_sighup(srv.vpn.auth)
    stop = threading.Event()
    guard = exitguard.ExitGuard(
        cfg,
        exitguard.state_path(cfg, org, fleet),
        emit=srv.log,
        active=lambda: effective(cfg, org, fleet)["mode"] == "web-vpn",
    )
    srv.vpn.guard = guard
    threading.Thread(target=guard.run, args=(stop,), daemon=True, name="cct-egress-guard").start()
    threading.current_thread().name = f"cct-egress-{isolation.cell_slug(org, fleet)}"
    threading.Thread(
        target=watch, args=(srv, path, os.stat(path).st_ino), daemon=True, name="cct-egress-watch"
    ).start()
    with srv:
        try:
            srv.serve_forever()
        finally:
            stop.set()
    return 0


def _has_cell_user(cfg: Config, org: str, fleet: str) -> bool:
    """True when this fleet's cell Linux user exists (its egress is then worth gating)."""
    import pwd

    from . import runnerplan

    if not fleet:
        return False
    try:
        pwd.getpwnam(runnerplan.user_of(isolation.cell_name(cfg, org, fleet)))
    except KeyError:
        return False
    return True


def _expand_allow(allow: list[str]) -> list[str]:
    """`@pkg-mirrors` / `@git-mirrors` -> their hosts, at write time; a bad one is a usage error."""
    try:
        return toolscatalog.expand_allow(allow)
    except ValueError as e:
        raise usage(f"cct org set-net: allow=: {e}") from None


def command(cfg: Config, sub: str, rest: list[str], as_json: bool, fleet: str = "") -> int:
    """`cct org set-net <org> [--fleet F] none|allowlist|web-vpn|full [allow=..] [ports=..]`; `net`.

    `--fleet F` addresses that fleet's own cell (its allowlist lives in the fleet's scope).
    """
    from . import backupflag, limits, orgs, privacy

    if sub == "set-net":
        return _set_net(cfg, rest, fleet)
    want = orgs.resolve_org(cfg, rest[0]) if rest else None
    if rest and want is None:
        raise usage(f"cct org net: no such org {rest[0]!r} (cct org ls)")
    names = [want] if want else sorted(limits._org_names(cfg))  # noqa: SLF001
    rows = [
        {**_net_row(cfg, o, fleet), **privacy.row(cfg, o, fleet), **backupflag.row(cfg, o, fleet)}
        for o in names
    ]
    if as_json:
        print(json.dumps({"orgs": rows}))
        return 0
    for r in rows:
        tail = " [private fleet]" if r.get("private") else ""
        if r.get("private_fleets"):
            tail = f" [private fleets: {','.join(r['private_fleets'])}]"
        if r.get("backup") is False:
            tail += " [backup off]"
        if r.get("backup_off_fleets"):
            tail += f" [backup off: {','.join(r['backup_off_fleets'])}]"
        print(f"{r['org']:<20} {_fmt(r)}{_fmt_used(r)}{tail}")
    return 0


def _net_row(cfg: Config, org: str, fleet: str) -> dict[str, Any]:
    """One `cct org net` row; the counted modes also carry their limits and today's use."""
    row = _row(cfg, org, fleet)
    if row["mode"] in LIMITED:
        lim = limits_of(cfg, org, fleet)
        got = netlimits.used(budget_path(cfg, org, fleet))
        row["limits"] = lim
        row["used"] = got
        row["throttled"] = got["down"] >= lim["down"] or got["up"] >= lim["up"]
    return row


def _fmt_used(r: dict[str, Any]) -> str:
    """` | down 12M/2G up 1M/200M [throttled]` for a counted row, else nothing."""
    if "used" not in r:
        return ""
    cap, got = r["limits"], r["used"]
    return (
        f" | down {isolation.size_text(got['down'])}/{isolation.size_text(cap['down'])}"
        f" up {isolation.size_text(got['up'])}/{isolation.size_text(cap['up'])}"
        f" | {cap['rate']}/min {cap['hostrate']}/min/host {cap['conns']} conns"
        + (" | THROTTLED until 00:00 UTC" if r["throttled"] else "")
    )


def _set_net(cfg: Config, rest: list[str], fleet: str) -> int:
    """`cct org set-net`: parse, validate, gate (human-only to widen) and store."""
    from . import orgs, settings

    if len(rest) < 2 or rest[1] not in MODES:
        raise usage(
            "cct org set-net: <org> none|allowlist|web-vpn|full"
            " [allow=host:port|@pkg-mirrors|@git-mirrors,...] [ports=80,443]"
        )
    org = orgs.resolve_org(cfg, rest[0])
    if org is None:
        raise usage(f"cct org set-net: no such org {rest[0]!r} (cct org ls)")
    opts = {o.partition("=")[0]: o.partition("=")[2] for o in rest[2:]}
    if (
        len(opts) != len(rest[2:])
        or not set(opts) <= {"allow", "ports"}
        or any("=" not in o for o in rest[2:])
    ):
        raise usage(
            "cct org set-net: the only options are allow=host:port,host:port and ports=80,443"
            " (web-vpn), each once"
        )
    allow = [a for a in opts.get("allow", "").split(",") if a.strip()]
    allow = _expand_allow(allow)  # `@pkg-mirrors` -> its hosts, BEFORE the checks (widening)
    for a in allow:
        _checker(rest[1])(a)
    old = effective(cfg, org, fleet)
    keep = old["allow"] if "allow" not in opts else []
    new = {"mode": rest[1], "allow": [*keep, *[a.strip().lower() for a in allow]]}
    if "ports" in opts and rest[1] != "web-vpn":
        raise usage("cct org set-net: ports= belongs to web-vpn only")
    if rest[1] == "web-vpn":
        new["ports"] = _ports_arg(opts.get("ports"), old)
    if rest[1] == "allowlist" and not new["allow"]:
        raise usage("cct org set-net: allowlist needs allow=host:port (nothing would pass)")
    kind, scope = ("fleet", fleet) if fleet else ("org", org)
    if fleet:  # the row is stored by fleet name: ask under every org it can take effect in
        for o in isolation.scope_orgs(cfg, org, fleet, "set-net"):
            cellbrowser.check_other(cfg, o, fleet, "set-net", new, net=new)
    widens = isolation.net_loosens(old, new)
    if isolation.enabled(cfg, org, fleet) or _has_cell_user(cfg, org, fleet) or widens:
        # ANY widening is the human's, whether or not the fleet is a cell yet (a later
        # set-isolation would inherit the row); an agent may narrow, a cell's writes are audited.
        # The gate comes first so every refused attempt leaves an audit row (E2E SHOULD 3).
        isolation.gate(cfg, f"{org}/{fleet}" if fleet else org, "set-net", new, widens)
    if new["mode"] == "web-vpn":
        _one_web_vpn_cell(cfg, org, fleet)
    settings.set_value(cfg, kind, scope, SETTING_KEY, new)
    print(f"cct org: {kind} {scope} net: {_fmt(new)} (live: no restart)")
    return 0


def _ports_arg(arg: str | None, old: dict[str, Any]) -> list[int]:
    """The `ports` of a web-vpn row: `ports=` (never 25/465/587), else the old ones, else 80,443."""
    if arg is None:
        return list(old.get("ports") or vpnrules.DEFAULT_PORTS)
    items = [p.strip() for p in arg.split(",")]
    if not all(_is_num(p) and 0 < int(p) < 65536 for p in items):
        raise usage("cct org set-net: ports= is a comma list of port numbers (80,443)")
    ports = sorted({int(p) for p in items})
    if set(ports) & vpnrules.NEVER_PORTS:
        raise usage("cct org set-net: ports 25, 465 and 587 (mail) can never be added")
    return ports


def _one_web_vpn_cell(cfg: Config, org: str, fleet: str) -> None:
    """Refuse a second web-vpn cell: the VPN exit IP is shared, so v1 allows exactly one."""
    from . import settings

    me = ("fleet", fleet) if fleet else ("org", org)
    for row in settings.rows(cfg):
        val = row.get("value")
        if (
            row["key"] == SETTING_KEY
            and (row["scope_kind"], row["scope"]) != me
            and isinstance(val, dict)
            and val.get("mode") == "web-vpn"
        ):
            raise usage(
                f"cct org set-net: {row['scope_kind']} {row['scope']} is already the web-vpn cell"
                " (one at a time: the exit IP is shared); switch that one off first"
            )


def _fmt(st: dict[str, Any]) -> str:
    if st["mode"] == "full":  # the allow= entries that open a private address, next to the mode
        exc = exceptions(st)
        return "full" + (f" (private exceptions: {','.join(exc)})" if exc else "")
    return (
        str(st["mode"])
        + (f" {','.join(st['allow'])}" if st["allow"] else "")
        + (f" ports={','.join(map(str, st['ports'])) or 'none'}" if "ports" in st else "")
    )
