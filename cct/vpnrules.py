"""The PURE rules of the `web-vpn` egress mode (permission profiles S2): who may be dialled.

`web-vpn` lets a cell reach the open web, but only through the VPN and only to the public
internet. This module is the decision and nothing else: no socket, no file, no clock, no env. The
broker (later slices) feeds it a name, a port, the addresses the name resolved to, and the home and
exit IPs; it answers "these addresses may be dialled" or "refused, because ...".

FAIL CLOSED: any doubt is a refusal. An unparsable name, an odd literal, an empty or garbled
answer, an unknown home/exit IP, a resolver that raised: refused. Nothing here ever "allows by
default", and a stored setting that is out of range is narrowed, never trusted.

What is refused, always:
  * names under a blocked suffix (`.local .lan .internal .home.arpa .ts.net .localhost` and this
    installation's own), `localhost`, any single-label name (`router`), a numeric last label
    (`127.1`, `0x7f.1`: legacy IPv4 forms);
  * every address that is not global unicast IPv4: RFC1918, loopback, link-local, CGNAT and
    tailnet 100.64/10, ULA, multicast, reserved; IPv6 is not carried at all (A records only), so
    an IPv4-mapped v6 answer is refused too, whatever it wraps;
  * the home public IP and the current VPN exit IP (a cell must not reach the host's own door);
  * ports outside the cell's `ports` (default 80,443); 25/465/587 can never be allowed.

ONE private (or odd) address among a name's answers refuses the whole name: a rebinding answer
that mixes a public and a private IP gets nothing. `vet` re-resolves at EVERY call (no cache here),
so a name that turns private between two connections is refused at the second.
"""

from __future__ import annotations

import ipaddress
import re
from typing import TYPE_CHECKING

from . import legacy

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable

__all__ = [
    "DEFAULT_PORTS",
    "NEVER_PORTS",
    "clean_ports",
    "decide_vpn",
    "norm_host",
    "plain_host",
    "public_v4",
    "target_why",
    "vet",
]

DEFAULT_PORTS = (80, 443)
NEVER_PORTS = frozenset({25, 465, 587})  # mail submission: never addable, even by hand-edited rows
# A name that ends in one of these (or is one) is ours: the LAN, the tailnet, this host. The old
# names of this installation (legacy.py) are blocked too.
BLOCKED_SUFFIXES = ("local", "lan", "internal", "home.arpa", "ts.net", "localhost")
# Belt and braces over `ipaddress.is_global`, which changed across 3.10 point releases.
_BLOCKED_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.88.99.0/24",  # 6to4 relay anycast: `is_global` calls it public
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
    )
)
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
HOST_MAX = 253
# More A records than this refuse the name: the cell may own the zone, and one name listing hundreds
# of addresses would test them all against the home address in one request.
MAX_ANSWERS = 16
# All a cell hears when the ADDRESSES of a name are refused. The reason (which address, private or
# home, or no such name) goes to the host's decision log only: it would map the home network.
ADDR_REFUSED = "not a public address or name (the host's decision log says why)"


def plain_host(host: str) -> str:
    """`host` lower-cased, ONE trailing dot dropped; '' unless it is a plain host name or IPv4.

    Every label is letters, digits and inner hyphens, so no NUL, control byte, space or non-ASCII
    text passes. The caller matches, resolves and dials THIS value and never the raw text: C code
    ends a name at a NUL, so a raw name can be one host to a match and another to the lookup.
    """
    if not host.isascii():  # before lower(): U+212A (Kelvin) lower-cases to a plain `k`
        return ""
    name = host.lower().removesuffix(".")
    ok = len(name) <= HOST_MAX and all(_LABEL.fullmatch(label) for label in name.split("."))
    return name if ok else ""


def clean_ports(raw: object) -> list[int]:
    """The ports a stored value allows: valid ints only, never a mail port. Garbage gives `[]`."""
    if not isinstance(raw, list):
        return []
    ok = {p for p in raw if isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536}
    return sorted(ok - NEVER_PORTS)


def _local_why(host: str) -> str:
    """Why `host` is a name of ours ('' when it is not); every name is, when the list is broken."""
    try:
        ours = (*BLOCKED_SUFFIXES, *legacy.names("blocked_suffixes"))
    except legacy.LegacyError:
        return "the list of blocked names cannot be read, so every name is refused"
    if any(host == s or host.endswith("." + s) for s in ours):
        return "a local name (.local .lan .internal .home.arpa .ts.net)"
    return ""


def _name_why(host: str) -> str:
    """Why `host` is not an acceptable public name ('' when it is, or is a dotted IPv4)."""
    if len(host) > 253 or not host.isascii():
        return "not a plain DNS name"
    labels = host.split(".")
    if not all(_LABEL.fullmatch(label) for label in labels):
        return "not a plain DNS name"
    if len(labels) < 2:
        return "single-label name (a local name)"
    if why := _local_why(host):
        return why
    if labels[-1].isdigit():  # (a full dotted quad never gets here: decide_vpn judges its address)
        return "numeric last label (a legacy IPv4 spelling)"
    return ""


def _dotted_quad(host: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(host), ipaddress.IPv4Address)
    except ValueError:
        return False


def public_v4(ip: ipaddress.IPv4Address) -> bool:
    """True for global unicast IPv4 outside every special range."""
    return ip.is_global and not ip.is_multicast and not any(ip in n for n in _BLOCKED_NETS)


def _addr_why(addr: object) -> str:
    """Why one resolved address may not be dialled ('' when it may)."""
    try:
        ip = ipaddress.ip_address(addr)  # type: ignore[arg-type]
    except ValueError:
        return f"{addr!r} is not an IP address"
    if not isinstance(ip, ipaddress.IPv4Address):  # incl. v4-mapped: whatever it wraps
        return f"{ip} is not IPv4 (IPv6 is not carried)"
    if not public_v4(ip):
        return f"{ip} is not a public address"
    return ""


def _target_why(host: str, port: object, ports: Collection[int]) -> str:
    """Why the name or the port is refused, before any address is looked at ('' when fine)."""
    if host.startswith("[") and host.endswith("]"):
        return "IPv6 is not carried by web-vpn"
    why = "" if _dotted_quad(host) else _name_why(host)  # a literal is judged by its address
    if why:
        return f"{host or '(empty)'}: {why}"
    allowed = set(clean_ports(list(ports)))
    if not isinstance(port, int) or isinstance(port, bool) or port not in allowed:
        return f"port {port} is not allowed (web-vpn ports: {sorted(allowed) or 'none'})"
    return ""


def _answers(
    host: str, answers: list[object], home_ips: Collection[str], exit_ips: Collection[str]
) -> tuple[list[str], str]:
    if not home_ips or not exit_ips:
        return [], "home or exit IP not known yet (the exit guard has not learned them)"
    if not answers:
        return [], f"{host} does not resolve"
    if len(answers) > MAX_ANSWERS:
        return [], f"{host}: more than {MAX_ANSWERS} addresses"
    out: list[str] = []
    for a in answers:
        why = _addr_why(a)
        if why:
            return [], f"{host}: {why}"
        if str(a) in home_ips or str(a) in exit_ips:
            return [], f"{host}: {a} is our own home or VPN exit address"
        out.append(str(a))
    return sorted(set(out)), ""


def norm_host(host: str) -> str:
    """The name as the rules judge it: trimmed, lower case, no trailing dot (`[v6]` kept as is).

    Non-ASCII text is returned untouched, so the rules refuse it: `lower()` would turn U+212A (the
    Kelvin sign) into a plain `k`. An international name must arrive in its `xn--` form.
    """
    if not host.isascii():
        return host
    host = host.strip().lower()
    return host if host.startswith("[") else host.removesuffix(".")


def target_why(host: str, port: object, ports: Collection[int]) -> str:
    """Why the name or port is refused before anything is resolved ('' when it may go on)."""
    return _target_why(norm_host(host), port, ports)


def decide_vpn(
    host: str,
    port: int,
    addrs: Iterable[object],
    *,
    ports: Collection[int],
    home_ips: Collection[str],
    exit_ips: Collection[str],
) -> tuple[list[str], str]:
    """(the IPv4 literals the broker may dial, '') or ([], why not). Pure; fails closed.

    `ports` is the cell's stored list (cleaned here again). `home_ips` and `exit_ips` must both
    be known: an empty one means "not learned yet", which refuses everything.
    """
    host = norm_host(host)
    why = _target_why(host, port, ports)
    if why:
        return [], why
    return _answers(host, list(addrs), home_ips, exit_ips)


def vet(
    host: str,
    port: int,
    resolve: Callable[[str], Iterable[object]],
    *,
    ports: Collection[int],
    home_ips: Collection[str],
    exit_ips: Collection[str],
) -> tuple[list[str], str]:
    """Resolve `host` NOW (every call, no cache) and decide. A resolver that raises refuses."""
    try:
        addrs = list(resolve(host))
    except Exception as exc:  # noqa: BLE001 -- any failure to resolve is a refusal, never an allow
        return [], f"{host} does not resolve ({type(exc).__name__})"
    return decide_vpn(host, port, addrs, ports=ports, home_ips=home_ips, exit_ips=exit_ips)
