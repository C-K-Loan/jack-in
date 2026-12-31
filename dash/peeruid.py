"""Which local user owns the other end of a TCP connection to the dash (Linux, IPv4).

The dash listens on loopback and on this node's Tailscale address, and any account on the
machine can connect to both. The kernel knows the uid of the client's socket: it is asked for
that one socket over netlink (sock_diag, microseconds), else it is read from /proc/net/tcp and
tcp6 (milliseconds on a busy host). None means unknown; the caller decides.
"""

import os
import pwd
import socket
import struct

PROC_NET = "/proc/net"
_NETLINK_SOCK_DIAG, _SOCK_DIAG_BY_FAMILY, _NLM_F_REQUEST = 4, 20, 1
_NO_COOKIE = 0xFFFFFFFF
_GONE_STATES = (6, 10)  # TIME_WAIT reports uid 0 whoever owned it; 10 is a listener, not this connection


def available():
    """False where there is no /proc to ask (macOS, BSD): the dash then cannot tell local users apart."""
    return os.path.exists(f"{PROC_NET}/tcp")


def _diag_uid(peer, server):
    """The exact-socket netlink query. `peer`'s socket has peer as its local end and server as its remote end."""
    sid = struct.pack("!HH4s12x4s12x", peer[1], server[1], socket.inet_aton(peer[0]), socket.inet_aton(server[0]))
    req = struct.pack("=BBBBI", socket.AF_INET, socket.IPPROTO_TCP, 0, 0, 0xFFFFFFFF) + sid + struct.pack("=III", 0, _NO_COOKIE, _NO_COOKIE)
    head = struct.pack("=IHHII", 16 + len(req), _SOCK_DIAG_BY_FAMILY, _NLM_F_REQUEST, 1, 0)
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, _NETLINK_SOCK_DIAG) as s:
        s.settimeout(1.0)
        s.sendto(head + req, (0, 0))
        data = s.recv(4096)
    if len(data) < 88 or struct.unpack_from("=H", data, 4)[0] != _SOCK_DIAG_BY_FAMILY:  # an error reply: no such socket
        return None
    ports = struct.unpack_from("!HH", data, 20)
    uid, inode = struct.unpack_from("=II", data, 80)
    if ports != (peer[1], server[1]) or data[17] in _GONE_STATES or not inode:
        return None
    return uid


def _hex_addr(raw):
    """An address as /proc/net/tcp prints it: each 32-bit word in host byte order."""
    return "".join("%08X" % w for (w,) in struct.iter_unpack("=I", raw))


def _proc_uid(peer, server):
    for table, prefix in (("tcp", b""), ("tcp6", bytes(10) + b"\xff\xff")):  # an IPv6 socket talking IPv4 is listed v4-mapped in tcp6
        local, remote = (f"{_hex_addr(prefix + socket.inet_aton(ip))}:{port:04X}" for ip, port in (peer, server))
        try:
            with open(f"{PROC_NET}/{table}") as fh:
                next(fh, None)
                for line in fh:
                    f = line.split()
                    if len(f) > 9 and f[1] == local and f[2] == remote and int(f[3], 16) not in _GONE_STATES and f[9] != "0":
                        return int(f[7])
        except (OSError, ValueError):
            continue
    return None


def uid_of(peer, server):
    """The uid owning the socket at `peer` (ip, port) that is connected to `server` (ip, port), or None."""
    try:
        uid = _diag_uid(peer, server)
    except (OSError, struct.error, AttributeError):  # no netlink here (no AF_NETLINK, a seccomp filter): /proc answers
        uid = None
    if uid is None:
        try:
            uid = _proc_uid(peer, server)
            if uid is None:  # the table is not read atomically: a row can be skipped while others change
                uid = _proc_uid(peer, server)
        except OSError:  # an address that is not IPv4
            uid = None
    return uid


def parse_uids(spec):
    """(uids, unknown) from a comma or space separated list of uids and user names."""
    uids, unknown = set(), []
    for item in spec.replace(",", " ").split():
        if item.isdigit():
            uids.add(int(item))
            continue
        try:
            uids.add(pwd.getpwnam(item).pw_uid)
        except KeyError:
            unknown.append(item)
    return uids, unknown


def label(uid):
    if uid is None:
        return "uid unknown"
    try:
        return f"uid {uid} ({pwd.getpwuid(uid).pw_name})"
    except KeyError:
        return f"uid {uid}"
