"""Sender PROVENANCE: which signal established an identity, and whether it could be forged.

THE DEFECT THIS UNIT EXISTS FOR, measured 2026-10-20 from inside a live agent pane with the label
computed and nothing sent:

    my own pane (control)          derived 'alpha-dev'  verdict=RESOLVED
    TMUX_PANE=%4 (another agent)   derived 'beta-dev'    verdict=RESOLVED
    TMUX_PANE=%99999 (dead pane)   derived 'alpha-dev'  verdict=RESOLVED (fell to ancestry)

One environment word returned ANOTHER AGENT'S IDENTITY at the highest confidence verdict, with no
`--from` anywhere in it. The identity ladder's first rung reads `TMUX_PANE` -- an input the sender
owns -- so what looked like DERIVATION was a CLAIM wearing derivation's clothes. The dead-pane row
is why the rung tests tmux's OUTPUT rather than its exit code, and that part was already right.

WHY A PROVENANCE FIELD WITHOUT THIS FIX WOULD HAVE MADE THINGS WORSE, which is what forced the
design change: a TMUX_PANE-forged row derives cleanly, so it would have been stamped ESTABLISHED
-- the most credible row on the bus. Today such a row is merely INDISTINGUISHABLE from an honest
one; stamped, it would be positively vouched for. A provenance stamp over a forgeable input
inverts its own purpose.

ANCESTRY IS THE ONLY RUNG THE SENDER DOES NOT CONTROL. `_self_by_ancestry` walks pid -> ppid with
no environment variable involved, and a process cannot choose its own parent chain. Everything
else on this box is forgeable because every agent runs as the SAME UID (verified across 6 live
panes, all uid 1000): no secret is withholdable, so no capability token can work on-host, and an
on-disk registry would be exactly as forgeable as the env.

THE RULED PREDICATE (design review, 2026-10-20). A claim is refused only when the sender COULD
have been derived -- the refusal exists to stop someone derivable from claiming otherwise, and has
no business refusing someone for whom no derivation exists at all:

    ancestry answers + claim/env DIFFERS  -> REFUSE, naming both (forgery, or a miswired relay)
    ancestry answers + agreement          -> ESTABLISHED  (the claim is redundant)
    ancestry silent  + bridge proven      -> BRIDGED      (see _bridge_host)
    ancestry silent  + env present        -> ENV_ASSERTED (stale residue, or a frozen daemon)
    ancestry silent  + bare claim         -> CLAIMED      (daemon-exec codex lands here, named)
    nothing at all                        -> UNKNOWN

PROVENANCE RECORDS **SOURCE**, NOT TRUST (architect ruling), because the uncorroborated sources
FAIL DIFFERENTLY: env residue fails by staleness or a frozen daemon, a bridge fails by a spoofed
peer, a bare claim is anyone's say-so. When a row is wrong, "who said this name" is the first
audit question and it must be answerable from the row itself. REGISTERED is RESERVED as a sixth
value for the day a bg-pty-host fork shape exists and a registry ships against something
measurable; it is deliberately absent here rather than built against a guess.

WHAT THIS CLOSES, stated at the level it earns: no sender can obtain ESTABLISHED provenance for an
identity it cannot demonstrate, and uncorroborated names are always VISIBLY uncorroborated. It
does NOT prevent a wrong row absolutely -- an evader can still strip its ancestry and choose a
name at CLAIMED grade, which is the point: it loses the ability to look established.
"""

from __future__ import annotations

import errno
import glob
import ipaddress
import os
import re
import socket
import subprocess
from collections.abc import Callable
from typing import TYPE_CHECKING, NamedTuple

from . import callerenv
from .errors import CctError, usage

Reader = Callable[[str], str] | None
Runner = Callable[[str], "subprocess.CompletedProcess[str]"] | None

if TYPE_CHECKING:  # annotation-only: `from __future__ import annotations` defers both
    from .config import Config
    from .resolve import World

__all__ = [
    "BRIDGED",
    "CLAIMED",
    "ENV_ASSERTED",
    "ESTABLISHED",
    "FIT_MISMATCH",
    "FIT_OK",
    "PROVENANCE_VALUES",
    "UNKNOWN",
    "VALIDATED",
    "WORKER_VERIFIED",
    "Peer",
    "Signals",
    "decide",
    "origin_fit",
    "peer",
    "peer_host",
    "proven_name",
    "refuse_foreign",
    "tree_name",
]

ESTABLISHED = "established"
VALIDATED = "validated"  # #54: a claim made from the claimed session's folder; NOT proof of self
ENV_ASSERTED = "env-asserted"
BRIDGED = "bridged"
CLAIMED = "claimed"
UNKNOWN = "unknown"
WORKER_VERIFIED = "worker-verified"

FIT_OK = "ok"
FIT_MISMATCH = "mismatch"

# REGISTERED is reserved, not shipped: see the module docstring. Listing the shipped set in one
# place so a reader of a bus row can enumerate what the field can hold without grepping.
PROVENANCE_VALUES = (
    ESTABLISHED,
    VALIDATED,
    ENV_ASSERTED,
    BRIDGED,
    CLAIMED,
    UNKNOWN,
    WORKER_VERIFIED,
)


class Signals(NamedTuple):
    """The identity evidence available to ONE invocation, gathered once.

    One source of SIGNALS with two POLICIES: this unit's send-path predicate, and the existing
    `self_session_id` ladder, which keeps its own precedence for its own callers. Gathering twice
    would let the two drift apart on the exact question they must agree about.
    """

    ancestry_name: str  # from the process tree; the sender cannot choose it
    ancestry_verdict: str  # SELF_RESOLVED / SELF_BARE / SELF_UNKNOWN
    env_name: str  # TMUX_PANE resolved through tmux; "" when absent or the pane is dead
    bridge_host: str  # registered ssh alias the sshd peer matched; "" when not a proven hop
    origin_fit: str = ""  # #54: FIT_OK / FIT_MISMATCH / "" (not checkable); see origin_fit()
    origin_cwd: str = ""  # the claimed session's recorded cwd when it mismatched (for the message)


def _read_text(path: str) -> str:
    """Contents of `path`, or '' when it cannot be read.

    A process that exits mid-scan is not an error, it is just gone — and /proc is full of entries
    that vanish between the glob and the read, so every read here is best-effort by design.
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


# THE ANCESTOR WALK READS /proc ONLY THROUGH `lifecycle._ancestor_parents`, AND ONLY AS A FAST PATH.
# The first draft of this module read /proc/*/stat for the sshd walk, which `_ps_parents`' own
# docstring names as "a Linux-only hole this tree has fallen into twice" -- a /proc-ONLY walk
# would have been the third, because macOS has no /proc. What is safe is a walk that has a portable
# path and uses /proc purely to skip a ~50 ms `ps -e` fork on Linux: `_ancestor_parents` reads our
# own chain (6-10 pids) from /proc and, for a non-Linux system, a vanished pid, a line that does not
# parse or a tty it cannot name, falls back to the WHOLE POSIX `ps` walk (measured on macOS 26.2:
# 737/737 rows parsed) -- never a half chain. One helper serves this walk and `_self_by_ancestry`,
# so the two cannot disagree. What remains Linux-only is the SOCKET PEER read below, and that
# degrades honestly:
# no peer means no BRIDGED, so a cross-host claim lands CLAIMED -- visibly uncorroborated rather
# than wrongly vouched for. See _peer_addrs.


# From OpenSSH 9.8 the per-connection processes are `sshd-session`; only the listener is `sshd`.
_SSHD_NAMES = ("sshd", "sshd-session")
_SYSTEM_DIRS = ("/usr/", "/sbin/", "/opt/", "/nix/store/")
_SSHD_UID = 0  # who owns the sshd binary, its privileged process and its listening socket


def _ancestor_sshd(
    parents: dict[int, int],
    pid: int,
    read: Reader = None,
    exe: Callable[[int], bool] | None = None,
) -> int:
    """The nearest sshd ANCESTOR's pid, or 0.

    THE WHOLE POINT OF WALKING RATHER THAN READING SSH_CONNECTION: `SSH_CONNECTION` is plain
    environment and the same actor we are defending against can set it. An sshd-shaped
    ancestor is NECESSARY but NOT SUFFICIENT: comm and the exe basename are both chosen by
    whoever exec'd the binary, so a same-uid agent CAN plant an ancestor it named sshd
    itself (Sonnet review, 2026-12-21), open an outbound socket of its own, and make its exe
    link unreadable. So nobody may take this pid as a hop: use `hop_sshd`, or test
    `under_root_sshd` as the human gate (modelswitch._bare_verdict) does.
    """
    rd = read or _read_text
    is_sshd = exe or _exe_is_sshd
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)  # a pid tree cannot cycle, but a corrupt table must not hang the send path
        if rd(f"/proc/{pid}/comm").strip() in _SSHD_NAMES and is_sshd(pid):
            return pid
        pid = parents.get(pid, 0)
    return 0


def under_root_sshd(parents: dict[int, int], sshd: int) -> bool:
    """Whether `sshd`'s own parent is the root-owned sshd: the part a same-uid agent cannot forge.

    An unreadable uid (-1) is not root: refused. Residual: whoever can make root processes.
    """
    from .lifecycle import _proc_comm, _proc_uid

    parent = parents.get(sshd, 0)
    return bool(sshd) and _proc_comm(parent) in _SSHD_NAMES and _proc_uid(parent) == _SSHD_UID


def hop_sshd(parents: dict[int, int], pid: int) -> int:
    """The sshd this process really arrived through, or 0."""
    sshd = _ancestor_sshd(parents, pid)
    return sshd if under_root_sshd(parents, sshd) else 0


def _exe_is_sshd(pid: int) -> bool:
    """True unless /proc/<pid>/exe is readable and is NOT the system's sshd binary (COR).

    `comm` is whatever the process wrote into prctl(PR_SET_NAME): a same-uid process can call
    itself sshd. Its exe link cannot lie, and a same-uid process's link is always readable -- so
    a readable exe that is not sshd is the forgery. The NAME of the file is the sender's choice too
    (`cp python3 sshd`), so the binary must lie in a system folder and be root's, writable by
    nobody else. Unreadable (a root process, or one marked non-dumpable, which a forger can do
    as well) proves nothing either way: `under_root_sshd` decides.
    """
    try:
        exe = os.readlink(f"/proc/{pid}/exe")
        st = os.stat(f"/proc/{pid}/exe")
    except OSError:
        return True
    return (
        os.path.basename(exe).split(" ")[0] in _SSHD_NAMES
        and exe.startswith(_SYSTEM_DIRS)
        and st.st_uid == _SSHD_UID
        and not st.st_mode & 0o022
    )


def _peer_addrs(sshd_pid: int) -> set[str]:
    """Remote addresses of sshd_pid's sockets, FROM THE SOCKET rather than from the environment.

    Read via the socket inodes in /proc/<pid>/fd matched against /proc/<pid>/net/tcp{,6} -- the
    process's OWN net namespace view, not the caller's. The address is kernel state about an
    established connection; nothing the sender writes can change it.

    LINUX-ONLY, AND THE DEGRADATION IS THE DESIGN. There is no portable way to read another
    process's socket peer without /proc, and `_ps_parents`' docstring is the standing warning
    about reaching for /proc generally. So on a host without it this returns an empty set, no
    bridge is proven, and a cross-host claim lands CLAIMED instead of BRIDGED: visibly
    uncorroborated rather than wrongly vouched for, which is the failure direction this whole
    unit is built around. It is NOT a refusal, so mac-originated relays keep delivering.
    """
    inodes: set[str] = set()
    for fd in glob.glob(f"/proc/{sshd_pid}/fd/*"):
        try:
            target = os.readlink(fd)
        except OSError:
            continue  # the fd closed between the glob and the readlink; not an error
        if target.startswith("socket:["):
            inodes.add(target[8:-1])
    if not inodes:
        # NEWER sshd (privsep split) marks its post-auth child NON-DUMPABLE, so /proc/<pid>/fd is
        # unreadable to the very user it serves (host-b -> host-a: 0 fds), so EVERY ssh hop
        # from host-b graded `unknown-agent`. Use the sshd-exported SSH_CONNECTION, but only
        # as a HINT the kernel table must confirm (see _hinted_peer).
        return _hinted_peer(
            os.environ.get("SSH_CONNECTION", ""),
            _read_text("/proc/net/tcp"),
            _read_text("/proc/net/tcp6"),
        )
    return _parse_peers(
        inodes,
        _read_text(f"/proc/{sshd_pid}/net/tcp"),
        _read_text(f"/proc/{sshd_pid}/net/tcp6"),
    )


def _parse_peers(inodes: set[str], tcp: str, tcp6: str) -> set[str]:
    """Remote addresses for `inodes`, decoded from /proc net table TEXT. PURE.

    SPLIT OUT OF THE IO BECAUSE THE DECODE IS WHAT A BUG WOULD SILENCE. /proc writes the address
    LITTLE-ENDIAN, and v6 as four little-endian 32-bit words each byte-reversed in place. Get
    either wrong and you produce a plausible WRONG address: it matches no registered host, no
    bridge is proven, and every relay quietly degrades to CLAIMED with no error anywhere. A pure
    function over known bytes is the only way to pin that; monkeypatching the caller -- which is
    what my first tests did -- exercises none of it.
    """
    out: set[str] = set()
    accepting = _listen_ports(tcp, tcp6)
    for proto, text in (("tcp", tcp), ("tcp6", tcp6)):
        for line in text.splitlines()[1:]:
            f = line.split()
            # f[3] IS THE STATE AND IT IS LOAD-BEARING: 01 is ESTABLISHED. Without it a LISTEN
            # row's all-zero remote address decodes to 0.0.0.0 / :: and lands in a set this
            # docstring calls established-connection addresses -- measured by cct-rev-lastact at
            # 42 such rows in tcp and 22 in tcp6 on this box, the only two addresses their
            # whole-population run returned beyond what `ss` calls a peer. Latent rather than
            # live (nothing currently resolves to a null address) and wrong regardless.
            if len(f) < 10 or f[9] not in inodes or f[3].upper() != "01":
                continue
            hexip = f[2].split(":")[0]
            if f[1].rpartition(":")[2] not in accepting:
                continue  # a connection this process OPENED says nothing about where it came from
            try:
                if proto == "tcp":
                    out.add(socket.inet_ntop(socket.AF_INET, bytes.fromhex(hexip)[::-1]))
                else:
                    words = [hexip[i : i + 8] for i in range(0, 32, 8)]
                    addr = socket.inet_ntop(
                        socket.AF_INET6, b"".join(bytes.fromhex(w)[::-1] for w in words)
                    )
                    out.add(addr)
                    if addr.startswith("::ffff:"):
                        out.add(addr[7:])  # v4-mapped: compare against the v4 form too
            except (ValueError, OSError):
                continue  # a torn or short row is not an address
    return out


def _listen_ports(tcp: str, tcp6: str) -> set[str]:
    """The local ports (hex, as printed) root listens on: a hop's socket has one of them.

    Root's only, because a sender can open a listener on the very port it connects out from.
    """
    rows = (line.split() for text in (tcp, tcp6) for line in text.splitlines()[1:])
    return {
        f[1].rpartition(":")[2]
        for f in rows
        if len(f) >= 8 and f[3].upper() == "0A" and f[7] == str(_SSHD_UID)
    }


def _hex_ip(proto: str, hexip: str) -> str:
    """The textual address of one /proc/net row's hex remote (v4 little-endian; v6 word-swapped)."""
    if proto == "tcp":
        return socket.inet_ntop(socket.AF_INET, bytes.fromhex(hexip)[::-1])
    words = [hexip[i : i + 8] for i in range(0, 32, 8)]
    return socket.inet_ntop(socket.AF_INET6, b"".join(bytes.fromhex(w)[::-1] for w in words))


def _hinted_peer(ssh_connection: str, tcp: str, tcp6: str) -> set[str]:
    """The ssh client address, from SSH_CONNECTION, iff the KERNEL confirms such a connection.

    SSH_CONNECTION is plain environment, so on its own it is a claim (the reason `_ancestor_sshd`
    exists). It is only used here when (a) an sshd ancestor was proven, and (b) an ESTABLISHED
    socket in the kernel table has exactly that remote ip:port to the stated local port, and root
    listens on that port (so the connection came IN). What a same-uid sender who did arrive over
    ssh can still do is quote ANOTHER real inbound connection's tuple: that forges which registered
    host the row says it came from (BRIDGED, or unknown-agent@<host>), never a session identity.
    """
    f = ssh_connection.split()
    if len(f) != 4 or not (f[1].isdigit() and f[3].isdigit()):
        return set()
    cip, cport, lport = f[0], int(f[1]), int(f[3])
    if f"{lport:04X}" not in _listen_ports(tcp, tcp6):
        return set()
    for proto, text in (("tcp", tcp), ("tcp6", tcp6)):
        for line in text.splitlines()[1:]:
            row = line.split()
            if len(row) < 4 or row[3].upper() != "01":
                continue
            try:
                lhex, rhex = row[1], row[2]
                lp, (rip_hex, rp) = int(lhex.rsplit(":", 1)[1], 16), rhex.rsplit(":", 1)
                if lp == lport and int(rp, 16) == cport:
                    rip = _hex_ip(proto, rip_hex)
                    if rip == cip or rip == "::ffff:" + cip:
                        return {cip}
            except (ValueError, OSError, IndexError):
                continue  # a torn row is not evidence
    return set()


def _is_own_addr(ip: str) -> bool:
    """Is `ip` an address of THIS host? Asked of the kernel: only an own address can be bound."""
    if ip.lower().startswith("fe80:"):
        return True  # link-local needs an interface to tell: undecidable counts as our own
    try:
        with socket.socket(socket.AF_INET6 if ":" in ip else socket.AF_INET) as s:
            s.bind((ip, 0))
    except OSError as e:
        return e.errno != errno.EADDRNOTAVAIL
    return True


def _sshd_ports() -> set[int]:
    files = ["/etc/ssh/sshd_config", *sorted(glob.glob("/etc/ssh/sshd_config.d/*.conf"))]
    text = "\n".join(_read_text(f) for f in files)
    found = re.findall(r'(?im)^\s*Port[\s=]+"?(\d+)', text)
    # `ListenAddress host:port` and `[v6]:port` name one too
    found += re.findall(r'(?im)^\s*ListenAddress[\s=]+"?(?:\[[^\]\s]*\]|[^\s:"]+):(\d+)', text)
    return {22, *(int(p) for p in found)}


def ssh_from_here(tables: tuple[str, str] | None = None) -> bool:
    """Is any ssh connection to this host's sshd open FROM this host (or can that not be told)?

    An sshd ancestor proves a hop, not where it began: `ssh localhost` has one too. A newer sshd
    hides its sockets from its own user (`_peer_addrs`) and SSH_CONNECTION is the caller's to
    write, so the hop's own peer cannot be proven. The kernel's connection table can be read, and
    it is asked the wider question: while ANY such connection is open, no hop counts as remote.
    LISTEN (0A) and TIME_WAIT (06: its sshd is done) rows carry no session; every other state does.
    """
    tcp, tcp6 = tables or (_read_text("/proc/net/tcp"), _read_text("/proc/net/tcp6"))
    if not tcp:
        return True
    ports = _sshd_ports()
    for proto, text in (("tcp", tcp), ("tcp6", tcp6)):
        for line in text.splitlines()[1:]:
            row = line.split()
            if int(row[1].rsplit(":", 1)[1], 16) not in ports or row[3].upper() in ("0A", "06"):
                continue
            if _is_own_addr(_hex_ip(proto, row[2].split(":")[0]).removeprefix("::ffff:")):
                return True
    return False


def _ssh_g(alias: str) -> subprocess.CompletedProcess[str]:
    """`ssh -G <alias>`, argv-only (never a shell), bounded. The one IO call in the resolver."""
    return subprocess.run(
        ["ssh", "-G", alias], capture_output=True, text=True, timeout=10, check=False
    )


def _host_addrs(alias: str, run: Runner = None) -> set[str]:
    """Addresses an ssh ALIAS will actually connect to, or an empty set.

    ASK SSH, NOT DNS, AND THE REASON IS A MEASUREMENT THAT KILLED THE FIRST VERSION. That version
    called `getaddrinfo(alias)` on the premise that "the fleet's aliases are Tailscale names that
    resolve directly". They are not names ssh resolves at all -- they are ssh CONFIG aliases whose
    real hostnames live in ~/.ssh/config -- and this box's resolv.conf carries `search lab` with a
    resolver that answers EVERY name. Measured on all three hosts (by a reviewer, and I
    reproduced it with a second instrument):

        ssh -G mac  -> hostname 100.64.0.61      getaddrinfo("mac")  -> 192.0.2.84
        ssh -G host-b2 -> hostname 100.64.0.84      getaddrinfo("host-b2") -> 192.0.2.84
        getent hosts definitely-not-a-host-xyz-9f3a -> 192.0.2.84 (...xyz-9f3a.lab)

    So the old resolver returned ONE wildcard address for every alias and for any garbage: a
    genuine Tailscale peer intersected NOTHING (BRIDGED unreachable on 3 of 3 hosts), while a hop
    from 192.0.2.84 -- NOT a registered cct host -- intersected every alias and
    was stamped BRIDGED naming whichever came FIRST IN REGISTRY ORDER.

    AND THE OLD RATIONALE NAMED THE WRONG FAILURE MODE, which is the part worth keeping: it argued
    that a resolution FAILURE degrades honestly to CLAIMED. The live behaviour was resolution
    SUCCESS WITH A WRONG ANSWER. A false positive is not a degradation, and a paragraph defending
    the failure direction one imagined is not evidence about the one that happens.

    `ssh -G` is forked only on the rare proven cross-host relay (see _bridge_host's ordering), and
    its answer is used DIRECTLY when it is already an address -- which on this fleet it is, so DNS
    is out of the path entirely rather than worked around.
    """
    runner = run or _ssh_g
    try:
        r = runner(alias)
    except (OSError, subprocess.SubprocessError):
        return set()  # no ssh, or it hung: no bridge is proven, which is the safe direction
    if r.returncode != 0:
        return set()
    host = ""
    for line in r.stdout.splitlines():
        if line.startswith("hostname "):
            host = line.split(None, 1)[1].strip()
            break
    if not host:
        return set()
    try:
        return {str(ipaddress.ip_address(host))}
    except ValueError:
        # FAIL CLOSED, AND THERE IS NO DNS FALLBACK ON PURPOSE (the reviewer's shape, taken over
        # my own guarded version). `ssh -G` yields a LITERAL ADDRESS for every registered alias on
        # all three fleet hosts, measured in both directions -- including `host-a -> 100.64.0.14`
        # from mac, which is exactly the peer a genuine hop from host-a presents. A getaddrinfo
        # fallback would therefore be DEAD IN PRODUCTION: a branch nothing exercises, whose
        # correctness only a test asserts, and whose test the coverage floor would force me to
        # write synthetically. That is precisely where the wildcard resolver got in the first time.
        #
        # Dropping it makes "DNS is never consulted" STRUCTURAL rather than asserted -- there is no
        # call left to prove unreached -- and converts the regression class (an alias given a
        # ProxyCommand, or a name-valued HostName) from A WRONG ANSWER into A FEATURE THAT SILENTLY
        # STOPS WORKING: no address, no bridge proven, the claim lands CLAIMED. Visibly
        # uncorroborated rather than wrongly vouched for, which is this unit's whole direction.
        return set()


def _bridge_host(cfg: Config, claim: str) -> str:
    """The registered cct host this invocation arrived FROM, iff it is the one the CLAIM names.

    THE CLAIM'S @HOST IS LOAD-BEARING, not validated-and-discarded (review SHOULD-FIX 1).
    The first version awarded BRIDGED whenever ANY registered alias's address matched the peer, so
    `--from agent@mac` over a proven hop from host-b2 read BRIDGED: the HOP was corroborated and the
    NAME was not. Requiring the claim's own host removes the registry iteration altogether, so the
    line-order nondeterminism that made a foreign hop read as `mac` has nowhere left to live.

    A BARE `--from name` CAN NEVER BE BRIDGED, by construction: there is no host for a hop to
    corroborate, so it stays CLAIMED.

    ORDERED CHEAPEST-FIRST so a local send pays nothing: no @host, or a host that is not
    registered, costs one string split; only then the ancestor walk, only then the socket read,
    and `ssh -G` last of all.

    THE LOCAL HOST IS EXCLUDED BY CONSTRUCTION, not by enumerating loopback spellings: ~/.cct/hosts
    lists REMOTE aliases only -- the box never registers itself -- so an `ssh localhost` hop
    acquires a genuine sshd ancestor, names no registered host in its claim, and matches nothing.
    """
    from .lifecycle import _ancestor_parents
    from .remote import list_hosts

    _slug, _at, host = claim.partition("@")
    if not host or host not in list_hosts(cfg):
        return ""
    parents = {pid: pp for pid, (pp, _tty) in _ancestor_parents(os.getpid()).items()}
    sshd = hop_sshd(parents, os.getpid())
    if not sshd:
        return ""
    peers = _peer_addrs(sshd)
    if not peers:
        return ""
    return host if peers & _host_addrs(host) else ""


class Peer(NamedTuple):
    """Every registered host the sshd peer matched, and the ONE label that may be published.

    TWO FIELDS WOULD LET THEM DISAGREE, so there is one: `host` is DERIVED from `candidates`, and
    the multi-match-stays-bare rule is therefore a property of the type rather than a branch each
    caller has to remember. A caller cannot publish `candidates[0]` by accident, because the only
    thing it is handed for labelling is already "" when the set is ambiguous.

    `candidates` is carried for FORENSICS (architect refinement, SND-SENTINEL): an alert row may
    say "the peer matched host-a or host-b2" even though a LABEL may not, because a row is evidence
    read by a human while a label propagates into bus consumers as a fact.
    """

    candidates: tuple[str, ...] = ()

    @property
    def host(self) -> str:
        """The single matched host, or "" when zero or several matched. Never a pick."""
        return self.candidates[0] if len(self.candidates) == 1 else ""


def peer(cfg: Config) -> Peer:
    """The registered host this invocation arrived FROM, measured from the SOCKET, no claim.

    A DIFFERENT QUESTION FROM `_bridge_host`, which asks "is the peer the host the CLAIM names?".
    Here the ladder has already landed UNKNOWN, so there is no claim to corroborate and the
    question is "WHICH registered host is the peer?" -- matching the registry is the right
    instrument for that, not the widening `_bridge_host` was fixed for.

    A MULTI-MATCH LEAVES `host` EMPTY, taken straight from the same fix: `_bridge_host`'s first
    version matched ANY registered alias and produced line-order nondeterminism, a foreign hop
    reading as `mac`. With no claim there is nothing to disambiguate two matching aliases, so
    picking one would re-import exactly that defect. Zero matches and several matches both mean
    "cannot say", and the caller's label stays bare -- but the SET is returned either way, so a
    forensic row can say what the label cannot.

    PAID ONLY ON THE UNKNOWN PATH. This re-walks the process table rather than reusing
    `gather`'s, because `gather` gates its socket work on a CLAIM for cost reasons and the
    unknown rung has none. Unknown senders are rare; every ordinary send is unchanged.
    """
    from .lifecycle import _ancestor_parents
    from .remote import list_hosts

    hosts = list_hosts(cfg)
    if not hosts:
        return Peer()
    parents = {pid: pp for pid, (pp, _tty) in _ancestor_parents(os.getpid()).items()}
    sshd = hop_sshd(parents, os.getpid())
    if not sshd:
        return Peer()
    # THE CHEAP EXITS COME FIRST ON PURPOSE: a local unknown sender has no sshd ancestor, so the
    # common unknown path costs one `ps` and never reaches the per-host `ssh -G` sweep below.
    peers = _peer_addrs(sshd)
    if not peers:
        return Peer()
    # SORTED, because `list_hosts` order is registry order and a forensic row that lists the
    # candidate set must read the same on two hosts for the same two matches.
    return Peer(tuple(sorted(h for h in hosts if peers & _host_addrs(h))))


def peer_host(cfg: Config) -> str:
    """`peer(cfg).host`, for the label rung, which has no use for the candidate set.

    A NARROWING ADAPTER, not a second measurement path: same reason `resolved_sender` wraps
    `resolved_sender_prov` rather than re-deciding identity.
    """
    return peer(cfg).host


def origin_fit(cfg: Config, claim: str) -> tuple[str, str]:
    """#54 THE VALIDATED-ORIGIN RUNG: ``(fit, recorded cwd)`` for a claimed LOCAL session name.

    A claim that reaches this far has no process-tree corroboration (a daemon-exec codex worker,
    a `cct run` child, a nohup helper). What this host CAN still check without trusting the
    sender: the named session EXISTS here (a mapping or a run record), and the caller's REAL
    working directory is EXACTLY (realpath) the one that session recorded; a subdirectory or
    parent does not fit. THIS IS A LABEL ON A CLAIM, NOT PROOF: the caller picks its cwd with
    `cd`, so the fit catches an honest mistake and stops nobody who tries. It only grades a bus
    row; `lifecycle.self_session_id` never takes it as identity.
    A shared codex daemon freezes its first caller's CCT_SEND_ORIGIN and hands it to every later
    worker; the 2026-11-03 specimens were one project's workers sending as demo-diary,
    a session whose cwd is another project entirely. That is exactly the shape the fit refuses.

    Two workers of ONE project share a cwd, so a frozen origin naming a sibling fits as well. A
    `name@host` claim is a relay origin, never self: not checkable here.
    """
    from . import mapping as mapping_mod
    from . import names

    slug, at, _host = claim.partition("@")
    if at:
        return "", ""
    try:
        names.validate_name(slug, what="origin")
    except CctError:
        return "", ""
    m = mapping_mod.load_listing(cfg, slug) or {}
    recorded = str(m.get("cwd") or "")
    if not recorded:
        from . import runs

        hit = next((r for r in runs.rows(cfg, open_only=True) if r.get("name") == slug), None)
        recorded = str((hit or {}).get("cwd") or "")
    if not recorded:
        return "", ""
    try:
        here = os.path.realpath(os.getcwd())
    except OSError:
        return "", ""
    want = os.path.realpath(recorded)
    if here == want:  # EXACT: a subdirectory of the recorded cwd is NOT a fit
        return FIT_OK, recorded
    return FIT_MISMATCH, recorded


def env_claim_stands(cfg: Config, claim: str) -> bool:
    """Whether an INHERITED claim (``CCT_SEND_ORIGIN``) may override a disagreeing ancestry.

    The pane environment is written at launch and a running engine keeps it through `cct rename`,
    so a session name there may be the caller's own former name, by now free or taken by another
    agent. Only values that no session can carry stand: a relay's ``name@host``, a pane-less
    identity, or the lane of a `cct run` that is a real ancestor of this process.
    An explicit ``--from`` is not inherited and never comes here; nor does a claim of the human,
    which the ladder drops under any agent.
    """
    from .headless import is_headless_name

    if "@" in claim or is_headless_name(cfg, claim):
        return True
    from . import runs

    return runs.inside_lane(cfg, claim)


def _holder_ident(pid: int) -> str | None:
    """The session ident of a cct PTY holder, from its argv in /proc; None when `pid` is none."""
    from .sweep import _BOOT_HEAD

    argv = _read_text(f"/proc/{pid}/cmdline").split("\0")[:-1]
    if any(a == "_pty-holder" or a.startswith(_BOOT_HEAD) for a in argv):
        return argv[-1]
    return None


def _session_on(cfg: Config, server: int, pane: int) -> str | None:
    """The session of the tmux server `server` whose pane process is `pane`; None: no answer.

    The server is asked through its OWN executable on its OWN socket, both read from the kernel:
    CCT_TMUX_BIN, PATH and CCT_TMUX_SOCKET are the caller's, and here the answer decides.
    """
    from dataclasses import replace

    from .lifecycle import pane_table_on, tmux_server_socket

    socket_path = tmux_server_socket(server)
    if not socket_path:
        return None
    asked = replace(cfg, tmux_bin=f"/proc/{server}/exe")
    _tty, by_pid, err = pane_table_on(asked, socket_path)
    # A child of the server that is no pane is a job the server ran (`tmux run-shell`, a popup, a
    # hook): any pane may have asked for it, so it is no answer, never "the human's own session".
    return None if err else by_pid.get(pane)


def _registries(cfg: Config) -> dict[str, str]:
    """``name -> session ident`` of every agent the caller's OR the account's own registry knows.

    The caller chooses CCT_DIR and CCT_MAP_DIR, so its registry can add an agent, never hide one.
    """
    from . import mapping, secretprov
    from .config import Config as Cfg

    out: dict[str, str] = {}
    for c in (cfg, Cfg.from_env(secretprov.own_env())):
        for name, m in mapping.load_all_listing(c).items():
            out[name] = mapping.session_ident(m, name)
    return out


def kernel_agent(cfg: Config) -> str:
    """The agent this process runs under by the KERNEL's word; `unknown-agent` in doubt; '' = none.

    Asked only when the answer would otherwise be the human. `gather` reads the pane table of the
    tmux server the ENVIRONMENT names: with another one in CCT_TMUX_SOCKET it finds no agent, and
    an agent's `--from <human>` stood. This reads no variable: it walks the whole parent chain, and
    every tmux server and every PTY holder in it must be accounted for (the nearest one alone
    could be a stand-in the caller started). The human's own tmux, a relay under sshd and the dash
    have no agent there. Without /proc (macOS) there is nothing to ask: ''.
    """
    from .lifecycle import _ancestor_parents, _proc_comm, is_tmux_server_comm, tmux_server_socket
    from .messaging import UNKNOWN_AGENT
    from .tmuxctl import default_socket

    if not os.path.exists("/proc/self"):
        return ""
    parents = _ancestor_parents(os.getpid())
    known: dict[str, str] | None = None
    doubt, below, pid = False, 0, os.getpid()
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        if pid not in parents:
            return UNKNOWN_AGENT  # the chain breaks off: undecidable is never the human
        server = is_tmux_server_comm(_proc_comm(pid))
        ident = None if server else _holder_ident(pid)
        if server or ident is not None:
            try:
                known = _registries(cfg) if known is None else known
            except Exception:  # noqa: BLE001 -- a registry that cannot be read proves nobody human
                return UNKNOWN_AGENT
            if server:
                session = _session_on(cfg, pid, below)
                if session in known:
                    return str(session)
                # a session no registry knows is the human's only on the user's own server: anyone
                # can start another one, and nothing says whose session that is
                own = os.path.realpath(tmux_server_socket(pid) or "/") == default_socket()
                doubt = doubt or session is None or not own
            else:
                doubt = True  # a holder is always an agent's
                for name, held in known.items():
                    if held == ident:
                        return name
        below, pid = pid, parents[pid][0]
    return UNKNOWN_AGENT if doubt else ""


def _by_tree(cfg: Config, world: World) -> tuple[str, str, bool]:
    """``(name, verdict, in_pane)`` from the process tree alone: the cct pane, else the pty engine.

    `in_pane` is True when the pane itself answered: then a disagreeing TMUX_PANE is never stale.
    """
    from .lifecycle import _self_by_ancestry

    name, verdict = _self_by_ancestry(world)
    in_pane = bool(name)
    if not name:
        from .workerid import engine_ancestor

        name = engine_ancestor(cfg, world)
        if name:
            verdict = "resolved"
    return name, verdict, in_pane


def tree_name(cfg: Config, world: World) -> str:
    """The session this process demonstrably runs in ('' = none, `unknown-agent` in doubt).

    `_by_tree` asks the tmux server the ENVIRONMENT names; where it finds nobody the kernel's own
    answer counts, so CCT_TMUX_SOCKET hides no session.
    """
    return _by_tree(cfg, world)[0] or kernel_agent(cfg)


def proven_name(cfg: Config, world: World) -> str:
    """The session a record may be OWNED by: a pane on a trusted server, or a verified engine.

    Not `tree_name`: `kernel_agent` believes the server above the caller, and anyone can start one
    with a session named like another agent. Its answer may deny or label, never prove; the same
    goes for CCT_SEND_ORIGIN, whatever folder the caller stands in.
    """
    return _by_tree(cfg, world)[0]


def refuse_foreign(cfg: Config, world: World, name: str | None, verb: str) -> None:
    """Refuse ``--name <other>`` from a process the tree places in a different session.

    A caller the tree cannot place (a codex worker, a publisher script) keeps `--name`: that is
    what the flag is for.
    """
    real = tree_name(cfg, world) if name else ""
    if real and real != name:
        raise usage(
            f"cct {verb}: refused: --name '{name}' is another session's record and this process "
            f"runs in '{real}'. Drop --name; a session writes only its own."
        )


def gather(cfg: Config, world: World, claim: str = "") -> Signals:
    """Every identity signal for THIS invocation, read once.

    THE BRIDGE WORK IS GATED ON `claim`, NOT ON THE ENV, and the first draft had this wrong in a
    way that would have made BRIDGED unreachable in production: the relay passes the origin as an
    ARGV FLAG (`remote.py` appends `--from <origin>`), not as CCT_SEND_ORIGIN, so a gate reading
    the environment would have been False on exactly the path it exists to serve. Gating on the
    claim keeps a LOCAL send paying nothing -- no claim, no ancestor walk, no address reads.
    """
    from .lifecycle import SELF_UNKNOWN, env_pane_name

    anc_name, anc_verdict, in_pane = _by_tree(cfg, world)
    env_name = env_pane_name(cfg, world)
    if env_name and not in_pane and env_name != anc_name:
        from .workerid import env_pane_is_stale

        if env_pane_is_stale(cfg):  # the pane a kept engine left: today it is somebody else's
            env_name = ""
            anc_verdict = anc_verdict if anc_name else SELF_UNKNOWN  # an agent, never "bare"
    fit, recorded = origin_fit(cfg, claim) if claim and not anc_name else ("", "")
    return Signals(
        ancestry_name=anc_name,
        ancestry_verdict=anc_verdict,
        env_name=env_name,
        bridge_host=_bridge_host(cfg, claim) if claim else "",
        origin_fit=fit,
        origin_cwd=recorded,
    )


def decide(sig: Signals, claim: str = "") -> tuple[str, str]:
    """``(name, provenance)`` for one invocation, or a REFUSAL naming both identities.

    `claim` is the explicit `--from` / `CCT_SEND_ORIGIN` value, already format-validated by the
    caller; "" when none was given.
    """
    if sig.ancestry_name:
        # ANCESTRY ANSWERED. A DISAGREEING **ENV PANE** IS REFUSED, because there is no legitimate
        # shape that produces one: TMUX_PANE names the pane a process runs in, so a value naming
        # someone else's live pane is either a forgery or a miswire, and both deserve the same loud
        # stop. Naming BOTH identities is what makes either one diagnosable from one line.
        if sig.env_name and sig.env_name != sig.ancestry_name:
            raise usage(
                f"cct: refusing an identity this process cannot demonstrate — the process tree "
                f"says '{sig.ancestry_name}' and TMUX_PANE says '{sig.env_name}'. The process "
                f"tree cannot be chosen by the sender, so it wins. Drop the TMUX_PANE override, "
                f"or fix the relay that set it."
            )
        # A DISAGREEING **EXPLICIT CLAIM** IS NOT REFUSED, AND THIS WAS A CORRECTION TO THIS UNIT
        # CAUGHT BY ITS OWN GATE. #46 RELAY-ATTR is a standing ruling that test_snd_46 pins in
        # prose: "origin outranks self_session_name -- an IN-TMUX RELAYER forwarding on behalf of
        # an origin attributes to the ORIGIN". That shape is in a pane, so ancestry answers, and
        # its claim legitimately differs. Refusing it would have broken every relayed send while
        # my own "0 of 219 live processes in the refusal set" measurement said the refusal was
        # free -- because a relay is a TRANSIENT INVOCATION, not a standing process, so a census
        # of running processes could not see it. Measuring processes is not measuring code paths.
        #
        # Nothing is given away: the claim is kept and marked CLAIMED, so it cannot pass as
        # ESTABLISHED, which is exactly the shipped wording -- no sender can OBTAIN ESTABLISHED
        # PROVENANCE for an identity it cannot demonstrate. A forger who switches from TMUX_PANE
        # to --from lands here too, visibly uncorroborated, which is the point rather than a leak.
        if claim and claim != sig.ancestry_name:
            return claim, BRIDGED if sig.bridge_host else CLAIMED
        return sig.ancestry_name, ESTABLISHED
    # ANCESTRY SILENT: no derivation exists, so a name may be accepted -- and is MARKED, never
    # dressed as established.
    #
    # AN EXPLICIT CLAIM OUTRANKS THE ENV PANE HERE, and the first version had this backwards. I
    # ordered env above a bare claim, which broke #46 RELAY-ATTR a second time: a relayer runs in
    # its own pane, so the env names the RELAYER while the claim names the ORIGIN, and the bus
    # identity of a relayed send must be the ORIGIN. test_snd_46 caught it by reporting the
    # relayer's own name as `from`.
    #
    # THE BRIEF HAD WARNED ME -- "relays genuinely need it, which is the design tension" -- and I
    # still designed the precedence from the FORGERY direction only, then checked it against a
    # census of live PROCESSES that could not contain a transient relay invocation. The env pane
    # is a FALLBACK for when nothing was claimed, never a competitor to an explicit origin.
    if claim:
        # #54: THE STORE CAN STILL CORROBORATE A CLAIM NOBODY'S PROCESS TREE CAN. A cwd that does
        # not fit EXACTLY only fails to corroborate: the claim DOWNGRADES to the pre-#72 CLAIMED
        # (an honest worktree worker keeps sending). Neither grade identifies a writer.
        if sig.origin_fit == FIT_OK:
            return claim, VALIDATED
        return claim, BRIDGED if sig.bridge_host else CLAIMED
    if sig.env_name:
        return sig.env_name, ENV_ASSERTED
    return "", UNKNOWN


def unknown_why(cfg: Config) -> str:
    """One plain sentence saying WHY this invocation graded UNKNOWN (cct-ident).

    The label `unknown-agent` alone set off a hunt ("[from unknown-agent]" about host-a load): the
    bus knew nothing more, the sender was never told, and the alert row could not say which of the
    four unattributable shapes it was. Every path that lands UNKNOWN now names its shape:

      * ssh hop whose peer is ambiguous / unregistered / unreadable -> which, with the addresses;
      * an agent-runtime process with no pane in its tree (detached daemon, codex helper);
      * a detached process with no controlling tty (cron, background helper);
      * anything else with no origin.

    Pure observation, same instruments as `peer`; never raises past `peer`'s own guards.
    """
    from .lifecycle import (
        _ancestor_parents,
        agent_runtime_env,
        has_controlling_tty,
    )

    hint = "pass --from <session> (or CCT_SEND_ORIGIN=<session>) or relay with `cct send host:name`"
    parents = {pid: pp for pid, (pp, _tty) in _ancestor_parents(os.getpid()).items()}
    sshd = hop_sshd(parents, os.getpid())
    if sshd:
        # M18 wave 2.4: over ssh the fix is a specific command line, so name it (one line).
        hint = (
            "fix: ssh <host> 'CCT_SEND_ORIGIN=<your-session> cct send <name> ...' "
            "(or pass --from <session>), or relay with `cct send host:name`"
        )
        addrs = sorted(_peer_addrs(sshd))
        cands = peer(cfg).candidates
        if len(cands) > 1:
            return f"arrived over ssh from an ambiguous peer ({', '.join(cands)}); {hint}"
        if cands:
            return f"arrived over ssh from {cands[0]} with no origin claim; {hint}"
        where = ", ".join(addrs) if addrs else "an unreadable peer"
        return f"arrived over ssh from {where}, which matches no registered host; {hint}"
    if agent_runtime_env(cfg.env):
        kind = callerenv.caller_engine(cfg.env)
        label = f"{kind} agent-runtime" if kind and kind != "agent" else "agent-runtime"
        return f"{label} process with no tmux pane in its tree and no origin; {hint}"
    if not has_controlling_tty():
        return f"detached process (no tty, no pane: cron/daemon/helper) and no origin; {hint}"
    return f"identity could not be derived and no origin was given; {hint}"
