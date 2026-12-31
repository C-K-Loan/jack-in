"""Remote sessions over plain ssh (RMT).

No daemon, no protocol: `ssh <alias> cct <same args>` is the whole transport. `<host>:<name>`
is accepted wherever a local name is; `--host <h>` on up/who/ls.

CCT_SSH selects the ssh binary (default 'ssh', shlex-split so `ssh -F cfg` works);
BatchMode=yes and ConnectTimeout<=3 are injected on EVERY call. The LOCAL argv keeps
name/message as single elements and the REMOTE command line is shlex-quoted, so a hostile
name or body is never shell-split or read as an ssh option (RMT-09); `--` ends cct's own
option parsing on the remote side.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from . import errlog, netoutbox, privdirs, sendkeys, sendoutcome, sshlink
from .errors import (
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_QUEUED,
    EXIT_UNCONFIRMED,
    EXIT_USAGE,
    CctError,
    failed,
    usage,
)
from .jsonio import locked, read_json, write_json_atomic
from .version import entry_argv

if TYPE_CHECKING:
    import io
    from collections.abc import Callable
    from typing import TextIO

    from .config import Config

__all__ = [
    "alias_for",
    "attach",
    "ensure_master",
    "has_host_sep",
    "hosts_check",
    "hosts_file",
    "is_cct_banner",
    "list_hosts",
    "parse_addr",
    "parse_at_target",
    "parse_target",
    "peer_hosts",
    "reap_masters",
    "replay",
    "retry_loop",
    "run",
    "run_io",
    "run_io_stream",
    "send",
    "simple",
    "spawn_retrier",
    "ssh_argv",
    "ssh_prefix",
    "version_handshake",
]

# RMT-06: our `--version` contract is "cct <digit…>" (VER-08). A remote is our cct
# ONLY if its banner matches this — never merely because a binary NAMED cct exited 0.
# Live incident: PROJ's Coordinate Conversion Tool (Debian proj-bin) ships /usr/bin/cct
# and prints "cct: Rel. 8.2.1, January 1st, 2022" — an impostor the probe MUST reject.
_BANNER_RE = re.compile(r"^cct [0-9]+\.[0-9]+")


def is_cct_banner(text: str) -> bool:
    """True iff the first line of `text` matches cct's --version contract (^cct [0-9])."""
    lines = (text or "").strip().splitlines()
    return bool(lines) and _BANNER_RE.match(lines[0]) is not None


# CCT_ROUTED: a hop that was addressed on purpose (typed `host:name`, or decided by where.locate)
# carries this so the far end does not route it a second time (where.already_routed, O2). It is
# an env PREFIX like CCT_SEND_FAST, so an old peer simply ignores it.
ROUTED_ENV = {"CCT_ROUTED": "1"}


def parse_target(target: str) -> tuple[str, str] | None:
    """Parse '<host>:<name>' into (host, name), or None if not remote-addressed.

    RMT-08: multiple colons / empty host / empty name are rejected (pairs with
    RES-21 / SND-22 which already refuse ':' in local names).
    """
    if ":" not in target:
        return None
    parts = target.split(":")
    if len(parts) != 2:
        raise usage(
            f"cct: bad remote address '{target}' — want exactly one '<host>:<name>' (too many ':')"
        )
    host, name = parts
    if not host or not name:
        raise usage(f"cct: bad remote address '{target}' — empty {'host' if not host else 'name'}")
    return host, name


def has_host_sep(target: str) -> bool:
    """True iff `target` carries a host separator: ':' (canonical) or '@' (alias).

    The cheap gate every target-taking verb uses before paying for a parse.
    """
    return ":" in target or "@" in target


def parse_at_target(cfg: Config, target: str) -> tuple[str, str] | None:
    """Parse the '@' host-separator alias into (host, name), in EITHER order (AT-SEP).

    `mac@dev` and `dev@mac` both address session `dev` on host `mac`: the host is whichever
    side EXACTLY matches a configured alias (cct/hosts), never a near-miss. Both sides
    matching, or neither, refuses loudly naming what is configured; guessing would ssh to
    the wrong box or read a host as a session. Either order is accepted because the fleet
    already writes `<session>@<host>` in bus origins (RMT-11). ':' stays canonical and
    host-first (parse_target).
    """
    if "@" not in target:
        return None
    parts = target.split("@")
    if len(parts) != 2:
        raise usage(
            f"cct: bad remote address '{target}' — want exactly one "
            f"'<host>@<name>' or '<name>@<host>' (too many '@')"
        )
    left, right = parts
    if not left or not right:
        raise usage(
            f"cct: bad remote address '{target}' — empty "
            f"{'left' if not left else 'right'} side of '@'"
        )
    hosts = list_hosts(cfg)
    known = set().union(*_host_entries(cfg).values())  # a bus origin carries the host's LABEL
    known |= {typed for typed, name in host_spellings(cfg).items() if name in known}
    left_is, right_is = left in known, right in known
    if left_is and not right_is:
        return alias_for(cfg, left) or left, right
    if right_is and not left_is:
        return alias_for(cfg, right) or right, left
    configured = ", ".join(hosts) if hosts else f"(none — add aliases to {hosts_file(cfg)})"
    if left_is and right_is:
        raise usage(
            f"cct: ambiguous remote address '{target}' — BOTH '{left}' and '{right}' are "
            f"configured hosts, so cct cannot tell which side is the session. Say it "
            f"exactly: `{left}:{right}` or `{right}:{left}`. Configured hosts: {configured}"
        )
    raise usage(
        f"cct: bad remote address '{target}' — neither '{left}' nor '{right}' is a "
        f"configured host, so there is no way to tell which side is which. "
        f"Configured hosts: {configured}"
    )


def parse_addr(cfg: Config, target: str) -> tuple[str, str] | None:
    """(host, name) for a remote-addressed target, or None if it is a plain local name.

    ':' first and unchanged (canonical, host-first); '@' is the AT-SEP alias.
    A target carrying BOTH is read as ':' — the canonical form wins, and the
    leftover '@' then fails name validation loudly rather than being guessed at.
    """
    if ":" in target:
        parsed = parse_target(target)
        return parsed and (typed_host(cfg, parsed[0]), parsed[1])
    return parse_at_target(cfg, target)


def typed_host(cfg: Config, host: str) -> str:
    """The ssh alias of a host somebody TYPED; refuses, before any ssh, one that is not listed.

    A label or a profile spelling (`host_spellings`) of a listed host gives its alias. With an
    empty hosts file there is no list to check against and ssh is the judge, as for `--host`
    (`spawn_target`).
    """
    known = known_hosts(cfg)
    if not list_hosts(cfg) or host in known or host in self_labels(cfg):
        return host
    alias = alias_for(cfg, host)
    if alias is None:
        raise usage(
            f"cct: '{host}' is not a listed host, so nothing was done. Known hosts: "
            f"{', '.join(known)}. To list it, add its ssh alias as a line in {hosts_file(cfg)}; "
            f"if it is another name of a known host, add {host}=<that host> to "
            f"CCT_DASH_HOST_ALIASES in the profile"
        )
    return alias


def self_labels(cfg: Config) -> set[str]:
    """Every label that means THIS machine: CCT_HOST, the hostname, CCT_HOST_ALIASES, spellings.

    The aliases are for a name the machine cannot know by itself: on a server the ssh alias `srv`
    is how every other host addresses it, while its hostname is `srv2`.
    A `host_spellings` entry for one of these is this machine too: one line can serve every host.
    One that the hosts file gives to another machine is ignored, and said once on stderr.
    """
    own = _own_names(cfg)
    ignored = ignored_spellings(cfg)
    for typed in sorted(ignored - _SPELLINGS_SAID):
        _SPELLINGS_SAID.add(typed)
        print(f"cct: {_spelling_note(typed)}", file=sys.stderr)
    return own | ({typed for typed, name in host_spellings(cfg).items() if name in own} - ignored)


def _own_names(cfg: Config) -> set[str]:
    """`self_labels` without the profile spellings."""
    import platform
    import socket

    hosts = {cfg.host_label, cfg.env.get("CCT_HOST", ""), socket.gethostname(), platform.node()}
    hosts.update(a.strip() for a in cfg.env.get("CCT_HOST_ALIASES", "").split(","))
    return {label for host in hosts if host for label in (host, host.split(".")[0])}


_SPELLINGS_SAID: set[str] = set()  # ignored spellings this process has already reported


def _spelling_note(typed: str) -> str:
    return f"profile alias {typed} ignored: the hosts file names another machine"


def ignored_spellings(cfg: Config) -> set[str]:
    """Profile spellings of THIS machine that a hosts line gives to another one: the file wins."""
    own = _own_names(cfg)
    here = {typed for typed, name in host_spellings(cfg).items() if name in own} - own
    others = [names for names in _host_entries(cfg).values() if not names & own] if here else []
    return here.intersection(set().union(*others))


def host_spellings(cfg: Config) -> dict[str, str]:
    """What people TYPE for a host -> its listed name: `CCT_DASH_HOST_ALIASES=typed=name,...`.

    The dash reads the same profile line, so one spelling works on the page and in the CLI.
    """
    pairs = (p.partition("=") for p in cfg.env.get("CCT_DASH_HOST_ALIASES", "").split(","))
    return {a.strip(): b.strip() for a, _sep, b in pairs if a.strip() and b.strip()}


def strip_self(cfg: Config, target: str) -> str:
    """`<this-host>:<name>` -> `<name>` (with one stderr line); every other target unchanged.

    A host-prefixed target naming this machine used to take the ssh hop to itself. Where the
    machine cannot ssh to itself (one server: its own key is not authorised, so ssh ends rc 255) the
    send was read as "host unreachable", queued in the network outbox and failed 24 h later:
    7 messages between 2026-11-29 and 2026-12-07 (`srv2:a-master`, `srv:b-master`).
    Only the canonical ':' form is rewritten; '@' needs a configured alias and stays as it is.
    """
    if ":" not in target or target in cfg.channels:
        return target
    parsed = parse_target(target)
    if parsed is None or parsed[0] not in self_labels(cfg):
        return target
    print(
        f"cct: '{parsed[0]}' is this host; '{target}' is handled locally as '{parsed[1]}'",
        file=sys.stderr,
    )
    return parsed[1]


def _ssh_base(cfg: Config, control_path: str = "none") -> list[str]:
    """Build the ssh base argv (binary plus injected BatchMode/ConnectTimeout).

    ``control_path`` is ``none`` (no multiplexing, the RMT-07 default) or the socket of a LIVE
    cct-owned master (see ``_mux_path``): clients only ever REUSE a master, never become one.
    """
    ssh = cfg.env.get("CCT_SSH") or "ssh"
    argv = shlex.split(ssh)
    # 1..3 s whatever the knob says: 0 is "no timeout" to ssh and a negative value a usage error
    # (rc 255, read here as every host being unreachable).
    try:
        timeout = min(3, max(1, int(cfg.env.get("CCT_SSH_CONNECT_TIMEOUT", "2"))))
    except ValueError:
        timeout = 3
    if control_path != "none":
        # On a dead master ssh falls back to a FRESH connection, which waits this timeout (M12:
        # master dead ~2.5 s + 3 s = 7.3-8.1 s). A healthy reuse never connects, so only the
        # fallback pays: cap it at 2 s to keep a warm dead-link send near 5 s.
        timeout = min(timeout, 2)
    # Injected on EVERY call (RMT-04), never left to the alias. ControlMaster=no + ControlPath=none
    # opt out of ssh multiplexing: a ControlPersist master inherits run()'s captured pipe fds and
    # never closes them, so communicate() hangs (the RMT-07 two-host relay hang).
    argv += [
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={timeout}",
        "-o",
        "ControlMaster=no",
        "-o",
        f"ControlPath={control_path}",
        # ConnectTimeout bounds the TCP connect and nothing after it (review B12): a host that
        # accepts and then stalls held `cct top`, `hosts check` and the send handshake forever.
        # Keepalives drop the connection after 2 x 5 s of silence from the server side; the
        # sender-side deadline in run() is the other half.
        "-o",
        "ServerAliveInterval=5",
        "-o",
        "ServerAliveCountMax=2",
    ]
    return argv


# ── connection reuse (REMOTE-FAST) ──────────────────────────────────────────
# Measured workstation -> server, warm network, 2026-11-13: every hop paid a FULL ssh handshake
# because ControlMaster=no/ControlPath=none is injected on every call: `ssh true` 0.23-0.31 s,
# vs 0.03 s over a reused connection (`cct peek` hop 0.49 s -> 0.17 s). `send` pays it twice
# (version probe + send). RMT-07's hang came from a master CREATED BY a capturing client, which
# inherited that client's pipe fds. So the master is never started by a client: it is spawned
# here, detached (own session, stdio=DEVNULL, no inherited fds), AFTER a hop, and clients only
# ever reuse it (ControlMaster=no + ControlPath=<live socket>). A dead/stale socket is removed
# before use, so ssh never prints its "Control socket connect" noise into captured stderr.
_MUX_PERSIST = "10m"
# A client that REUSES the master has no connect timeout and no keepalive of its own: a hop into a
# dead link lives exactly as long as the MASTER's keepalive (measured M11: 15 s x 3 = 55-60 s, vs
# 3.2 s cold). 1 s x 2 kills a silent master in ~2.5-3 s (2 s x 2 measured ~4.5 s), so every
# send hop is bounded whether or not a master is alive; a healthy master answers keepalives in
# milliseconds and is unaffected.
_MUX_ALIVE = 1
_MUX_PATH_MAX = 100  # sun_path is 104-108 bytes; ssh appends a 17-char temp suffix on bind
_masters: list[subprocess.Popen[bytes]] = []  # keep the Popen objects: no GC-time warning


_MUX_DROP_WAIT = sshlink.DROP_WAIT  # seconds a dropped master gets to remove its own socket


def _mux_enabled(cfg: Config) -> bool:
    """CCT_SSH_MUX=on|off (also 1/true/yes, 0/false/no); unset = on in production, off in tests.

    An unrecognised value never silently picks the default: it says so once on stderr.
    """
    raw = (cfg.env.get("CCT_SSH_MUX") or "").strip().lower()
    if raw in ("on", "1", "true", "yes"):
        return True
    if raw in ("off", "0", "false", "no"):
        return False
    if raw:
        _warn_mux_value(raw)
    return not cfg.test_mode


_mux_warned: set[str] = set()


def _warn_mux_value(raw: str) -> None:
    if raw not in _mux_warned:
        _mux_warned.add(raw)
        sys.stderr.write(f"cct: CCT_SSH_MUX={raw!r} is not on/off (or 1/0); using the default\n")


def _mux_path(cfg: Config, host: str) -> str:
    """Short, private, per-host socket path (a unix socket path is capped near 104 bytes).

    ``""`` when no private directory can be had (unwritable, or owned by someone else): no
    multiplexing for that call, never a socket in a directory another user controls.
    """
    base = os.path.join(cfg.cct_dir, "ssh")
    key = f"{cfg.env.get('CCT_SSH') or 'ssh'} {host}".encode()
    tag = "cm-" + hashlib.sha1(key, usedforsecurity=False).hexdigest()[:16]
    if len(os.path.join(base, tag)) >= _MUX_PATH_MAX:
        base = os.path.join("/tmp", f"cct-ssh-{os.getuid()}")  # noqa: S108 — per-uid, owner-checked
    try:
        privdirs.makedirs(base, 0o700)
        mine = os.stat(base).st_uid == os.getuid()
    except OSError:
        return ""
    return os.path.join(base, tag) if mine else ""  # a dir someone else made is not ours to use


def _control_path(cfg: Config, host: str) -> str:
    """The socket to reuse for ``host`` right now, else ``none``."""
    if not _mux_enabled(cfg):
        return "none"
    sock = _mux_path(cfg, host)
    return sock if sock and sshlink.live(sock) else "none"


def reap_masters() -> None:
    """Collect every ssh master that has exited; keep the ones still running.

    A master is spawned detached and never waited on: it lives ControlPersist (10 min idle) and
    then exits. A short-lived `cct` never noticed, but the long-lived daemon (M24i) kept the Popen
    in `_masters` for good and nothing ever called wait(), so each expired master stayed a zombie
    child until the daemon restarted. `poll()` is the wait(): it reaps the child and we drop it.
    """
    _masters[:] = [p for p in _masters if p.poll() is None]


def ensure_master(cfg: Config, host: str) -> None:
    """Start a detached ssh master for ``host`` if none is live; never waits, never raises.

    NO LEAK, BY CONSTRUCTION. The spawn is ``ssh -o ControlMaster=yes -o ControlPersist=10m
    host true`` and deliberately NOT ``-fN``: measured, N concurrent spawns racing on one socket
    leave exactly ONE master (the losers print "ControlSocket already exists", run ``true`` and
    exit), whereas ``-fN`` losers lingered forever as plain unmultiplexed ssh processes. The
    winner's master closes itself after 10 idle minutes (ControlPersist). One socket per
    (ssh command, host) pair, in a 0700 directory this user owns.
    """
    reap_masters()
    if not _mux_enabled(cfg) or host.startswith("-") or any(c.isspace() for c in host):
        return
    sock = _mux_path(cfg, host)
    if not sock or sshlink.live(sock):
        return
    argv = [
        *shlex.split(cfg.env.get("CCT_SSH") or "ssh"),
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=3",
        "-o", f"ServerAliveInterval={_MUX_ALIVE}",
        "-o", "ServerAliveCountMax=2",
        "-o", "ControlMaster=yes",
        "-o", f"ControlPersist={_MUX_PERSIST}",
        "-o", f"ControlPath={sock}",
        host,
        "true",
    ]  # fmt: skip
    with contextlib.suppress(OSError):
        _masters.append(
            subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=cfg.child_env(),
            )
        )


def _remote_cmd(remote_args: list[str], env: dict[str, str] | None = None) -> str:
    """Shell-quote the remote `cct <args>` line, optionally with an ENV PREFIX.

    `--` stops cct's own option parsing so a leading-dash name/body is never
    taken as a flag (RMT-09).

    THE PREFIX IS HOW A NEW BEHAVIOUR CROSSES THE HOP WITHOUT A FLAG (BUSY-FAST). ssh runs this
    string through the remote SHELL, so `CCT_SEND_FAST=1 cct send ...` reaches any peer that reads
    the env — which is every 1.1.0 build. A flag would have needed a version gate, and measured,
    that gate cannot discriminate inside this series: `semver_tuple("1.1.0-dev")` is (1, 1, 0),
    the same tuple every build here reports, so a gate at >= 1.1.0 forwards an unknown flag to
    peers that read it as a session name (the C8 hazard) and a gate at >= 1.2.0 never fires at
    all. The prefix also keeps the remote SURFACE frozen, which is what C8 is protecting, and it
    automates the exact shape the fleet was already using by hand. Architect-ruled 2026-10-12; the
    flag form waits for a deliberate minor bump.
    """
    pre = "".join(f"{k}={shlex.quote(v)} " for k, v in sorted((env or {}).items()))
    return pre + "cct " + " ".join(shlex.quote(a) for a in remote_args)


def ssh_prefix(cfg: Config, host: str) -> list[str]:
    """The ssh argv up to (not including) the host: cct's own BatchMode/timeout/mux settings.

    For callers that need plain ssh (rsync's -e, a raw shell command) rather than `cct <args>`.
    """
    return _ssh_base(cfg, _control_path(cfg, host))


def ssh_argv(
    cfg: Config,
    host: str,
    remote_args: list[str],
    *,
    tty: bool = False,
    env: dict[str, str] | None = None,
    script: str | None = None,
) -> list[str]:
    """Build the ssh argv that runs `cct <remote_args>` on host (or the shell `script` as is)."""
    # THE HOST IS AN ssh ARGV ELEMENT WITH NO `--` BEFORE IT (C8 froze the remote surface, and
    # RMT-09 moved the NAME defence up to validation) — so a host that starts with `-` is read by
    # ssh as an OPTION. `-oProxyCommand=<cmd>` runs <cmd> LOCALLY before any connection, and
    # the host reaches here from every spelling the CLI accepts (`<host>:<name>`, `--host`, the
    # hosts file), only one of which was validated at all (the name half). Refuse the shape
    # rather than add `--`: the terminator would widen the frozen surface, and no real host
    # starts with a dash or contains whitespace.
    if host.startswith("-") or any(c.isspace() for c in host):
        raise usage(
            f"cct: bad remote host {host!r} — a host must not start with '-' or contain "
            f"whitespace (it is passed to ssh as a bare argument, where '-…' is an option)"
        )
    argv = _ssh_base(cfg, _control_path(cfg, host))
    if tty:
        argv.append("-t")
    argv.append(host)
    argv.append(script if script is not None else _remote_cmd(remote_args, env))
    return argv


def run(
    cfg: Config,
    host: str,
    remote_args: list[str],
    *,
    tty: bool = False,
    capture: bool = True,
    env: dict[str, str] | None = None,
    deadline: float | None = None,
    script: str | None = None,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `cct <remote_args>` on host over ssh and return the CompletedProcess.

    `stdin_text` rides the ssh STDIN (a body too big for the command line: one argv element tops out
    at ~128 KB, and ssh itself fails with "Argument list too long" beyond it).

    `script` (the batched send, `_batch_hop`) replaces the `cct <args>` line with a shell script.

    `deadline` (seconds) is a SENDER-SIDE cap. Without one the local caller inherits the
    remote's own full budget — measured: a send to a busy remote target blocked the caller
    past 100 s and their outer `timeout 100` turned it into exit 124, which destroys cct's rc
    semantics (124 is neither delivered, queued, nor refused). A loud cct rc beats a wrapper's
    SIGKILL, so the cap raises instead of hanging. None (the default) is the PROBE deadline
    (`cfg.remote_probe_deadline`, 20 s): every hop that is not a send -- the version
    handshake, `simple`, `hosts check`, `top --json` -- used to pass 0 and could hang on a host
    that accepted the connection and stalled. 0 is still "unbounded", explicitly.
    """
    probe = deadline is None
    if probe:
        deadline = cfg.remote_probe_deadline
    argv = ssh_argv(cfg, host, remote_args, tty=tty, env=env, script=script)
    # stdin=DEVNULL: this is the capturing, non-interactive path (attach uses os.execvp), so ssh
    # must never inherit and block on the caller's stdin.
    try:
        done = subprocess.run(
            argv,
            env=cfg.child_env(),
            text=True,
            capture_output=capture,
            check=False,
            **({"input": stdin_text} if stdin_text is not None else {"stdin": subprocess.DEVNULL}),
            timeout=deadline or None,
        )
    except OSError as e:  # E2BIG ("Argument list too long") and friends: ssh never started
        raise failed(f"cct: could not start ssh for '{host}': {e}") from None
    except subprocess.TimeoutExpired as late:
        if probe:
            stalled = failed(
                f"cct: '{host}' accepted the connection but gave no answer to "
                f"`cct {' '.join(remote_args)}` within {deadline:g}s (CCT_REMOTE_PROBE_DEADLINE) "
                f"— nothing was sent; the host or its cct is wedged"
            )
            stalled.probe_deadline = True  # type: ignore[attr-defined]  # read via getattr
            raise stalled from None
        # W3: a deadline is not a refusal. The remote `cct send` may still type, so the answer
        # is rc 5 (unconfirmed), never rc 3 ("nothing delivered, retry" -> typed twice).
        err = CctError(
            f"cct: the remote hop to '{host}' exceeded the sender-side deadline "
            f"({deadline:g}s) and was abandoned HERE. The remote command may still be running: "
            f"DELIVERED-UNCONFIRMED, DO NOT RETRY blindly (check cct peek {host}:<name> --full; "
            f"raise CCT_REMOTE_DEADLINE if the remote is merely slow).",
            EXIT_UNCONFIRMED,
        )
        err.deadline = True  # type: ignore[attr-defined]
        # what had arrived (bytes even with text=True): a batch still settles the rows that ran
        err.partial = (late.stdout or b"").decode("utf-8", "replace")  # type: ignore[attr-defined]
        raise err from None
    if done.returncode != 255:  # 255 = ssh itself failed: an unreachable host gets no master
        ensure_master(cfg, host)
    elif f"ControlPath={_ctl_of(argv)}" != "ControlPath=none":
        drop_master(cfg, host)  # a dead master goes away, so the next hop is cold
    return done


def _ctl_of(argv: list[str]) -> str:
    return next((a[len("ControlPath=") :] for a in argv if a.startswith("ControlPath=")), "none")


def drop_master(cfg: Config, host: str) -> None:
    """Close ``host``'s master after a 255 if it is dead (`sshlink.drop`); never raises.

    A master that still answers is left alone: other attaches and in-flight hops share it, and
    the 255 was this call's own. The call is NOT repeated here: a hop can have side effects.
    """
    sock = _mux_path(cfg, host)
    if sock:
        ssh = shlex.split(cfg.env.get("CCT_SSH") or "ssh")
        sshlink.drop(ssh, host, sock, env=cfg.child_env(), wait=_MUX_DROP_WAIT)


def run_io(
    cfg: Config,
    host: str,
    remote_args: list[str],
    *,
    input: bytes,  # noqa: A002 -- mirrors subprocess.run's own keyword
    deadline: float,
) -> subprocess.CompletedProcess[bytes]:
    """Run `cct <remote_args>` on host with `input` on its stdin; bytes both ways (#122 DB hops).

    The DB's two hops carry a BODY: `db apply --stdin` sends op lines up, `db snapshot --stdout`
    streams a SQLite file down, so this is `run()` without text mode and without DEVNULL. Same
    argv builder (BatchMode, ConnectTimeout, no multiplexing), same sender-side deadline rule:
    a primary that accepts the connection and stalls returns a loud rc 3 here instead of hanging
    the verb. The deadline is mandatory because every caller has one (`CCT_DB_DEADLINE`); 0 is
    "unbounded", explicitly, as for run().
    """
    argv = ssh_argv(cfg, host, remote_args)
    try:
        return subprocess.run(
            argv,
            env=cfg.child_env(),
            input=input,
            capture_output=True,
            check=False,
            timeout=deadline or None,  # 0 = unbounded, as for run()
        )
    except subprocess.TimeoutExpired:
        raise _lost_answer(
            f"cct: '{host}' gave no answer to `cct {' '.join(remote_args)}` within {deadline:g}s "
            f"(CCT_DB_DEADLINE) — the hop was abandoned HERE; the primary may still be applying "
            f"it, and an op carries its own id so a replay can never apply twice"
        ) from None


def run_io_stream(
    cfg: Config,
    host: str,
    remote_args: list[str],
    *,
    deadline: float,
    sink: Callable[[bytes], None],
) -> tuple[int, bytes]:
    """`run_io` for a BIG stdout: chunks go to `sink` as they arrive, nothing is held (cct-db a).

    `run_io` captures the whole answer (a pull's 263 MB snapshot, then joins it: 541 MB peak RSS).
    Here the peak is one chunk. Same argv, same sender-side deadline rule (a timer kills ssh and the
    same loud rc-3 message follows); returns (rc, the last 64 KiB of stderr).
    """
    import tempfile
    import threading

    argv = ssh_argv(cfg, host, remote_args)
    with tempfile.TemporaryFile() as errf:  # a file, not a pipe: stderr cannot block stdout
        proc = subprocess.Popen(
            argv, env=cfg.child_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errf
        )
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(deadline, _kill) if deadline else None
        if timer:
            timer.start()
        stdout = cast("io.BufferedReader", proc.stdout)  # PIPE was requested above
        try:
            while chunk := stdout.read1(1 << 20):
                sink(chunk)
            rc = proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        finally:
            if timer:
                timer.cancel()
            stdout.close()
        if timed_out.is_set():
            raise _lost_answer(
                f"cct: '{host}' gave no answer to `cct {' '.join(remote_args)}` within "
                f"{deadline:g}s (CCT_DB_DEADLINE) — the hop was abandoned HERE; the primary may "
                f"still be applying it, and an op carries its own id so a replay can never apply "
                f"twice"
            )
        errf.seek(0, os.SEEK_END)
        errf.seek(max(0, errf.tell() - 65536))
        return rc, errf.read()


class HostDownError(Exception):
    """The ssh link to a host is down (ssh rc 255 on the first probe)."""


class HostRefusedError(HostDownError):
    """ssh answered but REFUSED (auth, unknown alias, host key): the host is not 'unreachable'."""


_SSH_REFUSALS = (
    "permission denied",
    "host key verification failed",
    "bad configuration option",
    "too many authentication failures",
)
_SSH_UNRESOLVED = "could not resolve hostname"


def _one_line(stderr: str) -> str:
    return " ".join((stderr or "").split())[:200]


def ssh_refusal(stderr: str) -> str:
    """Return ssh's own text when rc 255 is a refusal (auth / host key / config), else ''.

    Timeout, connection refused and no route stay 'unreachable' (the host may come back), and so
    does a name that does not resolve: DNS, the VPN or Tailscale may be down for a moment. A
    refusal never heals by waiting, so queueing it for 24 h only loses the message silently.
    """
    low = (stderr or "").lower()
    return _one_line(stderr) if any(k in low for k in _SSH_REFUSALS) else ""


def ssh_unresolved(stderr: str) -> str:
    """Return ssh's own text when it could not resolve the host's name (a blip, or a typo)."""
    return _one_line(stderr) if _SSH_UNRESOLVED in (stderr or "").lower() else ""


class PeerVersion(str):
    """A peer's release number, plus the `features` it advertised with it."""

    __slots__ = ("features",)
    features: frozenset[str]


def _peer_version(version: str, features: object) -> PeerVersion:
    """`features` is the peer's own JSON value: anything but a list counts as none."""
    v = PeerVersion(version)
    v.features = frozenset(map(str, features) if isinstance(features, list) else ())
    return v


def _shown(text: str, limit: int = 40) -> str:
    """Text a peer sent, for a message: no control codes (a terminal would run them), and short."""
    return "".join(c for c in text if c.isprintable())[:limit]


def _probe(cfg: Config, host: str) -> tuple[str, str, bool]:
    """Probe host's cct for (contract, version, is_ours): ONE ssh round-trip in the steady state.

    A current cct answers `--version --json` with {name, version, contract}; an old banner-only
    cct falls back to the plain banner and is BASELINE contract. A binary merely NAMED cct
    with a non-cct banner is not our peer (is_ours False).
    """
    cached = _probe_cached(cfg, host)
    if cached is not None:
        return cached
    found = _probe_hop(cfg, host)
    if found[2]:
        _probe_store(cfg, host, found)
    return found


_PROBE_TTL = 600.0  # seconds a positive handshake answer is trusted (production default)


def _probe_ttl(cfg: Config) -> float:
    """CCT_REMOTE_PROBE_TTL seconds (0 = always probe); default 600 s, 0 under the harness."""
    default = 0.0 if cfg.test_mode else _PROBE_TTL
    raw = (cfg.env.get("CCT_REMOTE_PROBE_TTL") or "").strip()
    try:
        return max(0.0, float(raw)) if raw else default
    except ValueError:
        return default


def _probe_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "cache", "remote-probe.json")


def _probe_cached(cfg: Config, host: str) -> tuple[str, str, bool] | None:
    """A recent POSITIVE probe answer for ``host``, else None.

    The handshake is a whole extra ssh round trip before every send (0.47 s measured). Only
    "this host is our cct, speaking contract C, version V" is cached, and only briefly: a
    contract change needs an upgrade of the remote, which is rarer than once per TTL, and the
    remote re-checks its own contract on every verb anyway.
    """
    ent = _probe_entry(cfg, host)
    contract, version = ent.get("contract"), ent.get("version")
    if isinstance(contract, str) and isinstance(version, str):
        return (contract, _peer_version(version, ent.get("features")), True)
    return None


def _probe_entry(cfg: Config, host: str) -> dict[str, Any]:
    """``host``'s cached probe row while it is fresh; {} when absent, expired or malformed."""
    ttl = _probe_ttl(cfg)
    seen = read_json(_probe_path(cfg), default={}) if ttl > 0 else {}
    ent = seen.get(host) if isinstance(seen, dict) else None
    if not isinstance(ent, dict):
        return {}
    try:
        age = time.time() - float(ent.get("at") or 0)
    except (TypeError, ValueError):
        return {}  # one bad field is a miss, not a crash of every send to that host
    return ent if 0 <= age < ttl else {}


_PEER_FEATURES: dict[str, list[str]] = {}  # host -> features of its last UNCACHED probe answer


def _probe_store(cfg: Config, host: str, found: tuple[str, str, bool]) -> None:
    """Record a positive probe answer (best effort; a read-only cache dir is not an error)."""
    if _probe_ttl(cfg) <= 0:
        return
    ent: dict[str, Any] = {"at": time.time(), "contract": found[0], "version": found[1]}
    feats = _PEER_FEATURES.pop(host, None)
    if feats is not None:
        ent["features"] = feats
    # locked: two sends to two hosts at once each keep the other's entry
    with contextlib.suppress(OSError), locked(_probe_path(cfg)):
        seen = read_json(_probe_path(cfg), default={})
        write_json_atomic(_probe_path(cfg), {**(seen if isinstance(seen, dict) else {}), host: ent})


def _probe_hop(cfg: Config, host: str) -> tuple[str, str, bool]:
    """The uncached probe: (contract, version, is_ours); see `_probe_answer`."""
    return _probe_answer(cfg, host)[:3]


class _Probe(NamedTuple):
    contract: str
    version: str
    ours: bool
    banner: str = ""
    label: str = ""  # what the peer calls itself; "" from a cct that does not say


def _probe_answer(cfg: Config, host: str) -> _Probe:
    """The peer's ``--version --json`` answer, else its plain banner.

    Raises HostRefusedError / HostDownError when ssh itself failed (rc 255).
    """
    from .version import BASELINE_CONTRACT

    _PEER_FEATURES.pop(host, None)  # an answer without features must not keep the old list
    rj = run(cfg, host, ["--version", "--json"])
    if (
        rj.returncode == 255
    ):  # ssh itself failed: the link is down; a second probe would only wait again
        why = ssh_refusal(rj.stderr)
        raise HostRefusedError(why) if why else HostDownError(ssh_unresolved(rj.stderr))
    if rj.returncode == 0:
        try:
            info = json.loads(rj.stdout)
        except (ValueError, TypeError):
            info = None
        if isinstance(info, dict) and info.get("name") == "cct" and info.get("version"):
            feats = info.get("features")
            if isinstance(feats, list):
                _PEER_FEATURES[host] = [str(f) for f in feats]
            contract = str(info.get("contract") or BASELINE_CONTRACT)
            peer_v = _peer_version(str(info["version"]), feats)
            return _Probe(contract, peer_v, True, label=str(info.get("host") or ""))
    rb = run(cfg, host, ["--version"])
    banner = (rb.stdout or "").strip()
    if rb.returncode == 0 and is_cct_banner(banner):
        # banner-only / old peer: NO contract field -> baseline (bridge stays up)
        version = banner.splitlines()[0].replace("cct ", "").split()[0]
        return _Probe(BASELINE_CONTRACT, version, True, banner)
    return _Probe("", "", False, banner)


def cached_peer_has(cfg: Config, host: str, feature: str) -> bool:
    """True only when a FRESH cached probe of `host` advertised `feature` (S4).

    Never probes: a cold, expired or featureless entry answers False, and the caller keeps the
    far-side guard (`cct --version --json | grep`), so an unknown peer is never sent a verb it
    would read as a session name. The cost of a stale True is a peer downgraded inside the
    CCT_REMOTE_PROBE_TTL window (600 s), which is the same window the contract check trusts.
    """
    feats = _probe_entry(cfg, host).get("features")
    return isinstance(feats, list) and feature in feats


def peer_features(cfg: Config, host: str) -> list[str]:
    """The `features` list the peer's `--version --json` advertises ([] for an old or odd peer)."""
    r = run(cfg, host, ["--version", "--json"])
    if r.returncode != 0:
        return []
    try:
        info = json.loads(r.stdout)
    except (ValueError, TypeError):
        return []
    feats = info.get("features") if isinstance(info, dict) else None
    return [str(f) for f in feats] if isinstance(feats, list) else []


def _skew_note_due(cfg: Config, host: str) -> bool:
    """True (recording it) iff a same-contract version-skew note is DUE for host today.

    Throttled to once per host per day via a marker under CCT_DIR, so a persistent version skew
    across the shadow bridge doesn't spam every send.
    """
    marker = os.path.join(cfg.cct_dir, "version-skew.json")
    today = time.strftime("%Y-%m-%d")
    seen = read_json(marker)
    if not isinstance(seen, dict):
        seen = {}
    if seen.get(host) == today:
        return False
    seen[host] = today
    privdirs.makedirs(cfg.cct_dir)
    with contextlib.suppress(OSError):
        write_json_atomic(marker, seen)
    return True


def version_handshake(
    cfg: Config, host: str, *, out: TextIO | None = None, raise_down: bool = False
) -> str:
    """RMT-06 + VER-05: probe the remote cct's integration contract and version.

    A DIFFERENT contract is a hard refusal (raise, no confirm path): a cross-contract exchange
    can corrupt state, and operator confirmation is not a safety property. A banner-only old
    cct has no contract field, reads as BASELINE, and so matches a baseline local (the shadow
    bridge is never severed). A same-contract version skew is a note, once per host per day.
    Returns the remote version, '' if the peer is not our cct.
    """
    out = sys.stderr if out is None else out
    from . import __version__
    from .version import CONTRACT

    try:
        contract, remote_v, is_ours = _probe(cfg, host)
    except HostDownError:
        if raise_down:
            raise
        return ""
    if not is_ours:
        return ""
    if contract != CONTRACT:
        raise failed(
            f"cct: remote '{host}' speaks integration contract {_shown(contract)}, this cct speaks "
            f"{CONTRACT} — refusing the operation (a cross-contract exchange can corrupt state; "
            f"this is a hard stop, not a warning). Upgrade the side on the older contract so both "
            f"match."
        )
    if remote_v and remote_v != __version__ and _skew_note_due(cfg, host):
        print(
            f"cct: note — remote '{host}' runs cct {_shown(remote_v)}, local is {__version__} "
            f"(same contract {CONTRACT}, compatible; upgrade when convenient)",
            file=out,
        )
    return remote_v


def _surface(
    cfg: Config,  # noqa: ARG001 — kept for call-site symmetry with run()/ssh_argv()
    host: str,
    r: subprocess.CompletedProcess[str],
) -> subprocess.CompletedProcess[str]:
    """Map ssh exit shapes to actionable local errors (RMT-04/05)."""
    if r.returncode == 255:
        raise failed(
            f"cct: cannot reach host '{host}' over ssh "
            f"({(r.stderr or '').strip()[:120]}). Check the alias / "
            f"network; cct injects BatchMode+ConnectTimeout so this "
            f"fails fast rather than hanging."
        )
    if r.returncode == 127:  # by rc, not by text: a login shell's rc file may print the same words
        # PERMANENT until someone fixes the remote PATH, so NOT rc 3 (retryable, AT-06): a
        # retry loop gated on rc 3 hammered a host that can never answer. rc 2 = refused, do
        # not retry (#88).
        raise CctError(
            f"cct: host '{host}' is reachable but has no 'cct' on its "
            f"PATH (non-login shells often miss ~/.local/bin). Install "
            f"cct there or fix the remote PATH.",
            EXIT_BLOCKED,
        )
    return r


def _from_supported(remote_v: str) -> bool:
    """True iff the remote cct parses the relay flags of `cct send`: `--from` (RMT-11), `--file`.

    The peer says so itself (RELAY_SEND_FEATURE), whatever its release number: a public 0.0.1 and
    an internal 1.x take the same flags. A peer from before that feature is judged by its number
    (semver 1.1.0+). The old shadow-bridge cct (0.9) would read a flag as a literal name, so there
    the attribution degrades to the remote's local tag instead.
    """
    from .version import RELAY_SEND_FEATURE, is_semver, semver_tuple

    if isinstance(remote_v, PeerVersion) and RELAY_SEND_FEATURE in remote_v.features:
        return True
    return bool(remote_v) and is_semver(remote_v) and semver_tuple(remote_v) >= (1, 1, 0)


def _send_call(cfg: Config, row: dict[str, Any], remote_v: str) -> tuple[list[str], dict[str, str]]:
    """(remote args, env prefix) of the `cct send` that delivers one queued row."""
    from .display import DEVICE_ENV, send_device

    name, origin = str(row["name"]), str(row.get("origin") or "")
    # C8 shadow bridge: the FROZEN surface `send [--high] <name> <msg>`, no `--` terminator (old
    # cct reads it as a session name). Safe: RES-23 validates the name before ssh, so it never
    # starts with '-', and the payload is shlex-quoted (RMT-09).
    args = ["send"] + (["--high"] if row.get("high") else [])
    if row.get("on_wake"):
        args.append("--on-wake")  # the far side PARKS for a dormant target; guarded in _send_cmd
    device = ""
    if origin and _from_supported(remote_v):  # RMT-11: origin attribution, new-peer only
        args += ["--from", origin]
        device = send_device(cfg, origin)
    # BUSY-FAST: fast mode rides as an ENV PREFIX, not a flag (see _remote_cmd for why the
    # version gate a flag would need cannot discriminate inside the 1.1.0-dev series).
    env = {"CCT_SEND_ID": str(row["id"]), **ROUTED_ENV}
    if row.get("fast"):
        env["CCT_SEND_FAST"] = "1"
    if device:
        env[DEVICE_ENV] = device
    return [*args, name, str(row["msg"])], env


# a body bigger than this never rides the ssh command line: it streams over stdin into a remote
# temp file that `cct send --file` reads
STDIN_BODY_BYTES = 60_000


def _big(row: dict[str, Any]) -> bool:
    return len(str(row["msg"]).encode("utf-8", "replace")) > STDIN_BODY_BYTES


def _send_cmd_stdin(cfg: Config, row: dict[str, Any], remote_v: str) -> str:
    """The shell line for a BIG row: stdin -> a 0600 temp file on the far side -> `cct send --file`.

    The file is removed whatever the verdict (trap), and the send's exit code is the line's exit
    code, so every rc the hop reports (0 delivered, 5 unconfirmed, 9 ...) is the real `cct send`
    one. The on-wake guard (`_send_cmd`) wraps the same command; stdin is consumed first either way.
    """
    if not _from_supported(
        remote_v
    ):  # the same check as the attribution flag: `--file` is not in the frozen old surface
        raise failed(
            f"cct: '{row['name']}' lives on a host whose cct "
            f"({_shown(remote_v) or 'unknown version'}) is too old to take a long message over the "
            f"relay; shorten it or upgrade that cct"
        )
    args, env = _send_call(cfg, row, remote_v)
    # [..., name, msg] -> [..., --file "$f", name]; "$f" is the far shell's, so it is not quoted
    head = _remote_cmd([*args[:-2], "--file"], env)
    guard = _wake_guard(row, f'{head} "$f" {shlex.quote(args[-2])}')
    return (
        'f=$(mktemp "${TMPDIR:-/tmp}/cct-relay.XXXXXX") || exit 3; trap \'rm -f "$f"\' EXIT; '
        f'cat > "$f"; {guard}'
    )


ON_WAKE_FEATURE = "on-wake-send"  # `cct --version --json` features: a relayed --on-wake is safe


def _wake_guard(row: dict[str, Any], cmd: str) -> str:
    """`cmd` as is; for an `--on-wake` row, only on a peer that knows the flag (`_send_cmd`)."""
    if not row.get("on_wake"):
        return cmd
    return _guarded(
        ON_WAKE_FEATURE,
        cmd,
        "cct send: --on-wake refused: the cct on this host cannot park a relayed "
        "message (it would revive the agent); upgrade it, or send without --on-wake",
    )


def _send_cmd(cfg: Config, row: dict[str, Any], remote_v: str) -> str:
    """The shell line that delivers one queued row; an `--on-wake` row is GUARDED.

    A peer that does not know the flag would read it as a session name or drop it, and a dropped
    --on-wake REVIVES the sleeping agent, the one thing the flag exists to prevent. So the guard
    runs ON THE FAR SIDE, in the same shell command: only a peer that advertises ON_WAKE_FEATURE
    runs the send, any other answers rc 1 (a permanent refusal: nothing was delivered, the
    sender is told) and the row is never retried into a revive.
    """
    args, env = _send_call(cfg, row, remote_v)
    return _wake_guard(row, _remote_cmd(args, env))


def _hop(
    cfg: Config, host: str, row: dict[str, Any], state: dict[str, str], *, own: bool
) -> tuple[int, str] | None:
    """Make ONE send hop for a queued row; (rc, detail) the remote answered, None if unreachable.

    ssh rc 255 is the ONLY unreachable shape (the connection never completed or died): the row
    stays queued. A dead link costs ONE ssh attempt (the version probe), not probe + probe + hop.
    The message id rides as `CCT_SEND_ID` so a replay after an uncertain delivery is deduped at
    the pane (cct/netoutbox.py).
    """
    started = time.monotonic()
    if "refused" in state:  # this pass already heard it: one ssh attempt, not one per row
        return _refused(cfg, host, state["refused"], own)
    if "v" not in state:
        try:
            state["v"] = version_handshake(cfg, host, raise_down=True)
        except HostRefusedError as e:
            state["refused"] = str(e)
            return _refused(cfg, host, str(e), own)
        except HostDownError as e:
            _say_unresolved(host, str(e), own)
            return None
    # ONE overall deadline (#20): the handshake hop spends from the same budget as the send hop,
    # so probe + send can no longer add up to more than CCT_REMOTE_DEADLINE. 0 stays unbounded.
    budget = (
        max(1.0, cfg.remote_deadline - (time.monotonic() - started))
        if cfg.remote_deadline
        else cfg.remote_deadline
    )
    if _big(row):
        r = run(
            cfg, host, [], script=_send_cmd_stdin(cfg, row, state["v"]),
            deadline=budget, stdin_text=str(row["msg"]),
        )  # fmt: skip
    elif row.get("on_wake"):
        r = run(cfg, host, [], script=_send_cmd(cfg, row, state["v"]), deadline=budget)
    else:
        args, env = _send_call(cfg, row, state["v"])
        r = run(cfg, host, args, env=env, deadline=budget)
    if r.returncode == 255:
        why = ssh_refusal(r.stderr)
        if why:
            state["refused"] = why
            return _refused(cfg, host, why, own)
        _say_unresolved(host, ssh_unresolved(r.stderr), own)
        return None
    r = _surface(cfg, host, r)
    if own:
        sendkeys.saw(r.stderr)  # the far side's words for a queued / parked / stored send
        sys.stderr.write(r.stderr)
        sys.stdout.write(r.stdout)
    return r.returncode, (r.stderr or r.stdout or "")


def _say_unresolved(host: str, unresolved: str, own: bool) -> None:
    """Tell the caller of `own` that the host's NAME is the problem: a typo never heals."""
    if own and unresolved:
        sys.stderr.write(
            f"cct: ssh could not resolve '{host}' — {unresolved}\n"
            f"cct: if DNS or the VPN is down this heals by itself; if '{host}' is a typo it never "
            f"does (cct hosts check).\n"
        )


def _refused(cfg: Config, host: str, why: str, own: bool) -> tuple[int, str]:
    """An ssh REFUSAL, not unreachable: final rc 3 with ssh's text, one alert an hour per host."""
    detail = f"{netoutbox.SSH_REFUSED} {why}"
    with contextlib.suppress(Exception):
        _alert_refused(cfg, host, detail)
    if own:
        sys.stderr.write(
            f"cct: ssh to '{host}' was REFUSED, not unreachable — {why}\n"
            f"cct: message NOT sent and NOT queued (rc {EXIT_FAILED}); fix the alias / ssh key.\n"
        )
    return EXIT_FAILED, detail


def _alert_refused(cfg: Config, host: str, detail: str) -> None:
    from . import alerts
    from .resolve import World

    mark = os.path.join(cfg.cct_dir, "cache", f"ssh-refused-{re.sub('[^A-Za-z0-9_.-]', '_', host)}")
    with contextlib.suppress(OSError):
        if time.time() - os.path.getmtime(mark) < 3600:
            return  # one alert an hour per host
    privdirs.makedirs(os.path.dirname(mark))
    with open(mark, "w"):
        pass
    dest = (cfg.alert_target or "").strip()
    world = World(cfg)
    route = alerts._route(cfg, world, dest)  # noqa: SLF001 — one route table
    if route in ("live", "park", "relay"):
        alerts._deliver(  # noqa: SLF001
            cfg, world, dest, route,
            f"[cct auto-alert] ssh to '{host}' is REFUSED, not unreachable ({detail}). Messages to "
            f"{host}: fail at once (rc 3) instead of queueing. Fix the alias / key for '{host}'.",
        )  # fmt: skip


BATCH_MAX = 32  # rows per ssh hop of a background drain
BATCH_ROW_S = 5.0  # what each further row adds to one hop's CCT_REMOTE_DEADLINE
BATCH_MAX_BYTES = 40 * 1024  # and the most message text one hop's command line carries
# One argv element tops out at 131072 bytes (MAX_ARG_STRLEN). The batch command carries every
# message twice (the `_batch-recv` JSON and the sh fallback) plus JSON/shell escaping, so the BUILT
# command is measured, not the text: past this the hop is not batched (one hop per row instead).
BATCH_CMD_MAX = 100_000


def _batch_script(cfg: Config, rows: list[dict[str, Any]], remote_v: str, nonce: str) -> str | None:
    """One POSIX-sh script that runs every row's `cct send` in order; None when a row is odd.

    Each row's output is framed `@@<nonce> <id> <rc>` + its merged stdout/stderr, so the sender
    reads one verdict per row from ONE ssh stream. Per-target order is kept ON THE REMOTE: once a
    row for a target ends with an rc that is neither delivered (0/5/8) nor a permanent usage
    refusal (1), that target's later rows are reported `skip` and not run (B<g> latches).
    """
    groups: dict[str, int] = {}
    parts: list[str] = []
    for row in rows:
        if not netoutbox.valid_id(row.get("id")) or _big(row):
            return None  # a big body cannot ride a script line: it goes alone, over stdin (_hop)
        g = groups.setdefault(str(row["name"]), len(groups))
        cmd = _send_cmd(cfg, row, remote_v)
        mark = f"@@{nonce} {row['id']}"
        parts.append(
            f'if [ -z "$B{g}" ]; then o=$({cmd} 2>&1 </dev/null); rc=$?; '
            f'printf \'{mark} %d\\n%s\\n\' "$rc" "$o"; '
            f"case $rc in 0|1|5|8) ;; *) B{g}=1;; esac; "
            f"else printf '{mark} skip\\n'; fi"
        )
    return "; ".join(parts)


def _batch_command(
    cfg: Config, rows: list[dict[str, Any]], remote_v: str, nonce: str, host: str = ""
) -> str | None:
    """The one remote command of a batch hop, or None when a row is odd (see `_batch_script`).

    A peer that advertises `batch-recv` in `cct --version --json` runs the WHOLE batch in ONE
    `cct _batch-recv` process (M24f: the sh script started one `cct send` process per row, ~0.21 s
    each). Any other peer runs the sh script, so an old cct is never sent a verb it would read as
    a session name to spawn. The check costs one `--version` process per batch, not per row.
    """
    script = _batch_script(cfg, rows, remote_v, nonce)
    if script is None:
        return None
    if any(r.get("on_wake") for r in rows):
        return script  # the guarded per-row shell line; `_batch-recv` has no feature guard
    payload = [
        {"id": r["id"], "name": r["name"], "args": a[1:], "env": e}  # a[0] is the verb `send`
        for r in rows
        for a, e in [_send_call(cfg, r, remote_v)]
    ]
    recv = _remote_cmd(["_batch-recv", nonce, json.dumps(payload)])
    if host and cached_peer_has(cfg, host, "batch-recv"):
        return recv  # S4: known from the probe cache: no remote `--version` and no second copy
    return (
        f"if cct --version --json 2>/dev/null | grep -q '\"batch-recv\"'; then {recv}; "
        f"else {script}; fi"
    )


def _batch_parse(out: str, nonce: str) -> dict[str, tuple[int, str] | None]:
    """{row id: (rc, detail)} per framed row; None = skipped on the remote (target blocked)."""
    res: dict[str, tuple[int, str] | None] = {}
    head = f"@@{nonce} "
    cur: tuple[str, int] | None = None
    body: list[str] = []

    def close() -> None:
        if cur is not None:
            res[cur[0]] = (cur[1], "\n".join(body))

    lines = out.split("\n")
    if lines[-1] == "":
        lines.pop()  # the newline that ends the last body, not an empty line of it
    for line in lines:
        if line.startswith(head):
            close()
            rid, _, verdict = line[len(head) :].partition(" ")
            cur, body = None, []
            if verdict == "skip":
                res[rid] = None
            elif verdict.lstrip("-").isdigit():
                cur = (rid, int(verdict))
        elif cur is not None:
            body.append(line)
    close()
    return res


def _batch_handshake(cfg: Config, host: str, state: dict[str, str]) -> str:
    """The version handshake of a batch: '' when it stands, 'down', or 'rows' (each row tells)."""
    try:
        state["v"] = version_handshake(cfg, host, raise_down=True)
    except HostRefusedError as e:
        state["refused"] = str(e)
        return "rows"
    except HostDownError:
        return "down"
    except CctError as e:  # a peer that stalls, or one that speaks another contract
        return "down" if getattr(e, "probe_deadline", False) else "rows"
    return ""


def _batch_hop(
    cfg: Config, host: str, rows: list[dict[str, Any]], state: dict[str, str]
) -> dict[str, tuple[int, str] | None] | None:
    """Deliver `rows` (oldest first) in ONE ssh hop: {id: (rc, detail) | None=skipped}.

    A row missing from the answer was not run (the connection died first): the caller treats the
    host as unreachable there, and the receiver's id dedupe makes a re-hop of a row that DID run
    harmless. None = this host cannot be batched (no framed answer from a live shell, an odd
    row) or it REFUSED us: the caller falls back to one hop per row, which works on every peer
    and settles a refusal. A hop that ran out of time keeps the answers that arrived and marks the
    row that was running `RAN_OUT`: the pass ends there, and the next one starts behind it.
    """
    started = time.monotonic()
    if "v" not in state and (failure := _batch_handshake(cfg, host, state)):
        return {} if failure == "down" else None
    nonce = uuid.uuid4().hex
    script = _batch_command(cfg, rows, state["v"], nonce, host)
    if script is None or len(script.encode()) > BATCH_CMD_MAX:
        return None
    budget = (
        max(
            1.0,
            cfg.remote_deadline + BATCH_ROW_S * (len(rows) - 1) - (time.monotonic() - started),
        )
        if cfg.remote_deadline
        else cfg.remote_deadline
    )
    try:
        r = run(cfg, host, [], script=script, deadline=budget)
    except CctError as e:
        return _ran_out(rows, e, nonce) if getattr(e, "deadline", False) else None
    got = _batch_parse(r.stdout or "", nonce)
    why = ssh_refusal(r.stderr) if r.returncode == 255 else ""
    if why and not got:  # the handshake came from the probe cache: refused only now
        state["refused"] = why
    return got if got or (r.returncode == 255 and not why) else None


def _ran_out(
    rows: list[dict[str, Any]], err: CctError, nonce: str
) -> dict[str, tuple[int, str] | None]:
    """The answers a timed-out batch did give, plus `RAN_OUT` for the row it was running."""
    whole, _, _ = getattr(err, "partial", "").rpartition("\n")  # a cut last line may be a cut rc
    got = _batch_parse(whole, nonce)
    running = next((str(r["id"]) for r in rows if str(r["id"]) not in got), None)
    if running is not None:
        got[running] = (netoutbox.RAN_OUT, "no answer before the batch ran out of time")
    return got


def _notify(cfg: Config, host: str, row: dict[str, Any], reason: str) -> None:
    """A queued message FAILED for good: tell the original sender and leave a bus row.

    The sender was promised delivery (rc 9). Best effort by route: a live local session gets a
    message, a dormant one has it parked, a remote one is relayed; a human at a shell sees it in
    `cct outbox`. Nothing here raises into the drain.
    """
    from . import alerts
    from .bus import log_message
    from .resolve import World

    origin = str(row.get("origin") or "")
    who, _, at = origin.partition("@")
    dest = who if at in ("", cfg.host_label) else origin
    text = str(row.get("msg") or "")
    body = (
        f"[cct outbox] your message to {row['name']} (on {host}) was NOT delivered and will not be "
        f"retried: {reason}. It was: {text[:200]}"
    )
    log_message(
        cfg, who or "human-cli", f"{host}:{row['name']}", "", "normal", "replay", text,
        status="undelivered-final",
    )  # fmt: skip
    sys.stderr.write(body + "\n")
    with errlog.swallow(cfg, "remote", "undelivered-final notice to the sender failed"):
        world = World(cfg)
        route = alerts._route(cfg, world, dest)  # noqa: SLF001 — the same route rules, one place
        if route not in ("live", "park", "relay"):
            # the sender is gone (retired / on a dead host): the loss must still leave a record
            # somebody reads, so it goes to the alert target instead of nowhere
            dest = (cfg.alert_target or "").strip()
            route = alerts._route(cfg, world, dest)  # noqa: SLF001
        if route in ("live", "park", "relay"):
            alerts._deliver(cfg, world, dest, route, body)  # noqa: SLF001


def _lost_answer(msg: str) -> CctError:
    """A `failed` error marked as "the primary may have committed" (read by dbq, not by text)."""
    err = failed(msg)
    err.lost_answer = True  # type: ignore[attr-defined]  # read via getattr
    return err


def _drain(cfg: Config, host: str, own: str = "") -> tuple[dict[str, int], bool]:
    from . import handoff  # local: handoff imports this module (ssh_prefix, spawn_retrier)

    state: dict[str, str] = {}
    batch = (
        None
        if cfg.env.get("CCT_OUTBOX_BATCH", "1") == "0"
        # a handoff row is a file copy, not a pane send: never batched with cct sends (a None
        # answer disables batching for the whole pass, which then hops it on its own)
        else (
            lambda rows: (
                None
                if any(r.get("kind") == handoff.KIND for r in rows)
                else _batch_hop(cfg, host, rows, state)
            )
        )
    )
    return netoutbox.drain(
        cfg,
        host,
        lambda row: (
            handoff.hop(cfg, host, row)
            if row.get("kind") == handoff.KIND
            else _hop(cfg, host, row, state, own=row["id"] == own)
        ),
        own=own,
        notify=lambda row, reason: _notify(cfg, host, row, reason),
        batch=batch,
        batch_max=BATCH_MAX,
        batch_bytes=BATCH_MAX_BYTES,
    )


def send(
    cfg: Config,
    host: str,
    name: str,
    msg: str,
    *,
    high: bool = False,
    from_origin: str = "",
    fast: bool = False,
    on_wake: bool = False,
) -> int:
    """Relay a send to host's cct, mirroring its output; return its exit code.

    The message is journaled on THIS host (fsynced, with an id) BEFORE the hop, then every
    earlier message for OUR TARGET is delivered in order, ours last; the rest of the host's backlog
    is left to the background retrier. If the host is unreachable it
    stays queued and the verdict is rc 9 (EXIT_QUEUED): `cct outbox` lists it and a short-lived
    background retrier (backoff, no daemon) plus the next send / `cct monitor` /
    `cct outbox --flush` deliver it (cct/netoutbox.py).
    """
    sendkeys.handed()
    msg_id = netoutbox.queue(
        cfg,
        host,
        {"name": name, "msg": msg, "high": high, "origin": from_origin, "fast": fast}
        | ({"on_wake": True} if on_wake else {}),
        leased=True,  # ours to hop: the background pass must not hop it first (M24g)
    )
    try:
        done, unreachable = _drain(cfg, host, msg_id)
    except CctError as e:
        if not getattr(e, "deadline", False):
            raise
        # W3: a deadline is neither a delivery nor a refusal. The remote may still be typing the
        # message; the row stays queued and is replayed with the SAME id (typed exactly once), so
        # the honest answer is the queued one: do not re-send, not even after a peek.
        netoutbox.release(cfg, host, msg_id)  # the retrier's row from now on
        spawn_retrier(cfg, host)
        sys.stderr.write(
            f"cct: the hop to '{host}' exceeded the sender-side deadline "
            f"({cfg.remote_deadline:g}s). The remote may still be typing the message to {name}; "
            f"it stays QUEUED locally (id {msg_id[:8]}) and is replayed with the same id, so it "
            f"is typed exactly once. Do NOT re-send, not even after a peek: that queues a second "
            f"copy. rc {EXIT_QUEUED}\n"
        )
        return EXIT_QUEUED
    if msg_id not in done:
        netoutbox.release(cfg, host, msg_id)  # not delivered by us: the retrier's again at once
    if msg_id not in done and not unreachable:
        # the background pass can deliver OUR row while we wait for the host lock: answer its
        # verdict, not a false "QUEUED, do NOT re-send" (M24b: 21 false rc 9 on a healthy link)
        gone = netoutbox.delivered_elsewhere(cfg, host, msg_id)
        if gone is not None:
            done[msg_id] = gone
    _report(host, done, msg_id, sys.stderr)
    if msg_id in done:
        netoutbox.kick(cfg, host)  # the host answered: a waiting retrier resets its backoff
        if netoutbox.pending(cfg, host):
            spawn_retrier(cfg, host)  # the rest of the backlog drains in the BACKGROUND (M24 #1)
        return done[msg_id]
    spawn_retrier(cfg, host)
    why = (
        unreachable_text(cfg, host)
        if unreachable
        else f"another delivery pass to '{host}' is in progress"
        if netoutbox.busy(cfg, host)
        else f"an earlier message to {name} (on {host}) is still being refused (the host is up)"
    )
    sys.stderr.write(
        f"cct: {why} — message to {name} (on {host}) QUEUED locally (id {msg_id[:8]}); it will be "
        f"delivered, in order, exactly once, as soon as it can (automatic retry, the next send, "
        f"`cct monitor`, or `cct outbox --flush`). Do NOT re-send: that queues a second copy. "
        f"rc {EXIT_QUEUED}\n"
    )
    return EXIT_QUEUED


def replay(cfg: Config, host: str, out: TextIO | None = None) -> tuple[dict[str, int], bool]:
    """Deliver what is queued for `host` (monitor / `--flush` / retrier): (closed, unreachable)."""
    out = sys.stderr if out is None else out
    before = {str(r["id"]): r for r in netoutbox.pending(cfg, host)}
    done, unreachable = _drain(cfg, host)
    _report(host, done, "", out)
    for rid, row in before.items():  # M24: a queued message settled later: queued_at / wait
        if rid in done:
            sendoutcome.record_late(cfg, host, row, done[rid])
    if not unreachable:
        netoutbox.kick(cfg, host)  # the host answered: a sleeping retrier resets its backoff
    return done, unreachable


def _report(host: str, done: dict[str, int], own: str, out: TextIO) -> None:
    """One line per EARLIER queued message this pass settled (the caller's own is its rc)."""
    for rid, rc in done.items():
        if rid != own:
            verdict = (
                "delivered"
                if rc in (0, 5)
                else "delivered but HELD by the target's inbound gate"
                if rc == 8
                else "FAILED for good, sender notified"
            )
            print(f"cct: queued message {rid[:8]} to '{host}': {verdict} (rc {rc})", file=out)


def spawn_retrier(cfg: Config, host: str) -> None:
    """Start the per-host backoff retrier unless one runs or retrying is off (CCT_OUTBOX_RETRY=0).

    NOT a daemon: it lives only while rows are pending (and at most MAX_AGE), holds one flock per
    host so a second spawn is a no-op, and exits when the queue is empty or its directory is gone.
    """
    if cfg.env.get("CCT_OUTBOX_RETRY", "1") == "0" or netoutbox.retrier_alive(cfg, host):
        return  # one already runs: do not pay a process start just to lose its lock
    with contextlib.suppress(OSError):
        subprocess.Popen(
            [*entry_argv(), "outbox", "--retry", host],
            env=cfg.child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def revive_retriers(cfg: Config) -> None:
    """Start a retrier for every host with pending rows and no live retrier (orphans).

    A sender killed (or a reboot) leaves rows with nobody to drain them; any cct invocation or
    the monitor sweep calls this. A directory scan when nothing is queued.
    """
    if not os.path.isdir(os.path.join(cfg.outbox_dir, "net")):
        return
    for host in netoutbox.pending_hosts(cfg):
        spawn_retrier(cfg, host)


# M15: a dead peer must not cost an ssh spawn every ~8 s forever (7.5/min measured on a 10-minute
# dead one). (dead for at least N seconds, nap of S seconds) -- the first minute keeps the normal
# cadence; a send/flush that reaches the host kicks the retrier and resets all of it.
DEAD_BACKOFF = ((600.0, 60.0), (300.0, 30.0), (60.0, 15.0))


def dead_wait(dead_for: float) -> float | None:
    """The nap a host that has been unreachable for `dead_for` seconds earns, or None (normal)."""
    for after, nap in DEAD_BACKOFF:
        if dead_for >= after:
            return nap
    return None


def retry_loop(
    cfg: Config,
    host: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
    base: float = 0.3,
    cap: float = 6.0,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Retry `host`'s queue with exponential backoff until nothing is pending; return passes run.

    The first wait is SHORT (`base`, 0.3 s; M18). A row is queued locally for two reasons: the
    host is down, or ANOTHER send to the same pane was mid-hop (the burst case). The second needs
    the next pass a moment later, not 5 s later (bench: 5 sends at 1 s, last visible at 20.5 s);
    the first is protected by the doubling (0.3, 0.6, ... to `cap`) and by `dead_wait`.

    Single instance per host (non-blocking flock); exits when the queue is empty, the outbox
    directory vanished. A kick (`netoutbox.kick`) resets the backoff. Every pass is `replay`,
    so ordering, dedupe and the failure notices are exactly those of any other trigger. A host
    that stays unreachable backs off further (`dead_wait`); a row that arrives in the instant the
    loop decides to exit gets a fresh retrier instead of waiting for the next timer tick.
    """
    privdirs.makedirs(os.path.join(cfg.outbox_dir, "net"), 0o700)
    fd = os.open(netoutbox.retry_lock_path(cfg, host), os.O_WRONLY | os.O_CREAT, 0o600)
    passes = 0
    held = False
    clean = (
        False  # the passes ran to the end: a pass that RAISED must not respawn into a crash loop
    )
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0
        held = True
        wait = base
        dead_since: float | None = None
        # No age cap here: rows older than MAX_AGE are expired BY the drain pass, so the loop
        # runs until nothing is pending (a row queued late is still expired, never left silent).
        while netoutbox.pending(cfg, host):
            if netoutbox.nap(cfg, host, wait, sleep):  # kicked: a send/flush proved the host up
                wait, dead_since = base, None
            if not os.path.isdir(cfg.outbox_dir):
                break
            _done, down = replay(cfg, host, sys.stderr)
            passes += 1
            dead_since = (dead_since if dead_since is not None else clock()) if down else None
            wait = min(wait * 2, cap)
            if dead_since is not None:
                wait = dead_wait(clock() - dead_since) or wait
        clean = True
    finally:
        os.close(fd)
    if held and clean and os.path.isdir(cfg.outbox_dir) and netoutbox.pending(cfg, host):
        spawn_retrier(cfg, host)  # a row landed between the last check and the lock release
    return passes


TTY_PATH = "/dev/tty"  # where the terminal-mode reset is written (a test points it at a file)
# Mouse tracking (1000-1006, 1015), focus events (1004), bracketed paste (2004), alt screen (1049),
# application cursor keys (1) + keypad (ESC >), cursor on, SGR reset: what a dead `ssh -t` leaves
# behind when tmux was in the middle of using them. Mouse modes left on are what turn every mouse
# move into `35;54;2M...` on the local prompt.
TTY_RESET = (
    "".join(f"\x1b[?{m}l" for m in (1000, 1001, 1002, 1003, 1005, 1006, 1015, 1004, 2004, 1, 1049))
    + "\x1b>\x1b[?25h\x1b[0m"
)
# Waits between reconnect tries after a dropped link; the last one repeats (a laptop can be offline
# for hours). Ctrl-C quits.
ATTACH_WAITS = (1.0, 2.0, 3.0, 5.0, 10.0, 15.0, 30.0)
ATTACH_TRIES = 0  # > 0 caps the reconnect tries always; 0 = the two caps below
ATTACH_HELD_TRIES = 240  # after a link that held: about 2 h of tries at the 30 s wait
# A link that NEVER stayed up (a typo'd host, a refused key, a host that was down at the start)
# also exits 255; retrying that forever would hide the mistake, so it gives up after this many.
ATTACH_FIRST_TRIES = 10
ATTACH_STABLE = 60.0  # a link that stayed up this long starts the backoff (and try count) afresh
# Interactive keepalive: _ssh_base's 5 s interval, 3 misses, so a silent peer is dropped after
# ~15-20 s (was 15 s x 4 = 60-75 s). It never rides the master, whose keepalive (_MUX_ALIVE x 2)
# would drop the human on a 3 s stall of the link.
ATTACH_ALIVE = {"ServerAliveCountMax=2": "ServerAliveCountMax=3"}


def _ssh_child(argv: list[str]) -> int:
    """Run the interactive ssh as a CHILD on our tty and return its exit code."""
    return subprocess.call(argv)


def _nap(seconds: float) -> None:
    time.sleep(seconds)


def _clock() -> float:
    return time.monotonic()


def _term_reset() -> None:
    """Put the local terminal back: mouse/focus/paste/alt-screen modes off, cursor on, `stty sane`.

    A killed `ssh -t` cannot undo what the remote tmux switched on, so every exit path does it
    here. Written to the controlling terminal; silently skipped when there is none (headless).
    """
    try:
        fd = os.open(TTY_PATH, os.O_WRONLY | os.O_APPEND | os.O_NOCTTY)
    except OSError:
        return
    try:
        os.write(fd, TTY_RESET.encode())
        if os.isatty(fd):
            with (
                contextlib.suppress(OSError, subprocess.SubprocessError),
                open(TTY_PATH) as tin,
            ):
                # rc ignored on purpose: a terminal that cannot be reset is no worse than before
                subprocess.run(["stty", "sane"], stdin=tin, check=False, timeout=2)
    except OSError:
        pass
    finally:
        os.close(fd)


ATTACH_FEATURE = "attach-only"  # the peer honours CCT_ATTACH_ONLY (cct/reattach.py `again`)


def _attach_argv(
    cfg: Config, host: str, args: list[str], attach_id: str, *, again: bool = False
) -> list[str]:
    """The `ssh -t` vector, with the interactive keepalive (ATTACH_ALIVE).

    `again` = a reconnect: the far side may only re-attach the session it recorded under
    `attach_id`, never resume or create one. A peer that cannot do that is sent no name at all.
    """
    env = {**ROUTED_ENV, "CCT_ATTACH_ID": attach_id}
    script = None
    if again:
        script = _guarded(
            ATTACH_FEATURE,
            _remote_cmd(args, {**env, "CCT_ATTACH_ONLY": "1"}),
            "cct: the cct on this host is too old to check that the session is still the same one",
        )
    argv = ssh_argv(cfg, host, args, tty=True, env=env, script=script)
    return [
        "ControlPath=none" if a.startswith("ControlPath=") else ATTACH_ALIVE.get(a, a) for a in argv
    ]


def _attach_hopeless(cfg: Config, host: str) -> str:
    """Why waiting cannot help an attach that never got through, '' when it can.

    The interactive ssh is not captured (it owns the terminal), so ssh is asked once more. Unlike
    a queued message, nothing is lost by stopping here: an unknown name ends it too, unless the
    resolver itself says the failure is temporary.
    """
    try:
        r = run(cfg, host, ["--version"])
    except CctError:
        return ""
    if r.returncode != 255:
        return ""
    unknown = "" if "temporary failure" in r.stderr.lower() else ssh_unresolved(r.stderr)
    return ssh_refusal(r.stderr) or unknown


def attach(cfg: Config, host: str, name: str, *, pty: bool | None = None) -> int:
    """Interactive: run `ssh -t` as a child so the local tty drives the remote attach.

    A child, not an exec, so this process is still here when the link dies: it resets the
    terminal modes the remote tmux left on (on EVERY exit, Ctrl-C included), and on rc 255 (the
    link, not the session) drops the stale master and re-attaches the SAME session, backing off
    along ATTACH_WAITS until the host answers again or the tries run out. Any other exit,
    including a plain detach, returns its code. Ctrl-C while reconnecting returns 130.

    Only the FIRST ssh may resume or create the agent. It carries a random id, under which the
    far side records the identity it attached; every later one asks for exactly that session, so
    an agent killed, renamed or retired while the link was down is reported, never started.
    """
    # C8 shadow bridge: no `--` (old cct reads it as a name); RES-23 forbids a leading dash.
    args = [name]
    if pty is not None:
        args.append("--pty" if pty else "--no-pty")
    held = False  # has any link of this attach stayed up for ATTACH_STABLE?
    tries = 0
    attach_id, again = uuid.uuid4().hex, False
    try:
        while True:
            argv = _attach_argv(cfg, host, args, attach_id, again=again)
            ensure_master(cfg, host)  # a cold attach pays one handshake; the NEXT hop reuses it
            began = _clock()
            try:
                rc = _ssh_child(argv)
            finally:
                _term_reset()
            if rc != 255:
                if again and rc in (EXIT_USAGE, EXIT_BLOCKED):  # the far side has said why
                    print(
                        f"[cct] not re-attached to {name} (on {host}); nothing was started. "
                        f"To open it again: cct {host}:{name}",
                        file=sys.stderr,
                    )
                return rc
            again = True  # even if this ssh never got through: from here on, attach only
            if _clock() - began >= ATTACH_STABLE:
                held, tries = True, 0  # a real session that dropped, not a failed try: start over
            tries += 1
            if tries == 1 and not held and (why := _attach_hopeless(cfg, host)):
                print(f"[cct] cannot attach to {host}: {why}; giving up", file=sys.stderr)
                return rc
            cap = ATTACH_TRIES or (ATTACH_HELD_TRIES if held else ATTACH_FIRST_TRIES)
            if tries > cap:
                print(
                    f"[cct] link to {host} still down after {cap} tries; giving up",
                    file=sys.stderr,
                )
                return rc
            wait = ATTACH_WAITS[min(tries, len(ATTACH_WAITS)) - 1]
            print(
                f"\r\n[cct] reconnecting to {host} (try {tries}, next in {wait:g}s, "
                f"Ctrl-C to quit)",
                file=sys.stderr,
            )
            drop_master(cfg, host)  # only a dead one: other windows may be riding it
            _nap(wait)
    except KeyboardInterrupt:
        _term_reset()
        print(f"\r\n[cct] stopped reconnecting to {name} (on {host})", file=sys.stderr)
        return 130


def simple(
    cfg: Config, host: str, remote_args: list[str], *, env: dict[str, str] | None = None
) -> int:
    """Run a remote cct subcommand, mirroring its output; return its exit code."""
    r = _surface(cfg, host, run(cfg, host, remote_args, env=env))
    sys.stderr.write(r.stderr)
    sys.stdout.write(r.stdout)
    return r.returncode


def spawn_hop(
    cfg: Config, host: str, remote_args: list[str], *, env: dict[str, str] | None = None
) -> int:
    """`simple` for a verb that SPAWNS on `host`: it outlasts the probe deadline, and says so.

    A spawn waits for the new agent before it answers, so the send deadline applies. Running out
    of it cancels nothing over there: rc 5 (check, do not repeat), never "nothing happened".
    """
    deadline = cfg.remote_deadline
    try:
        done = run(cfg, host, remote_args, env=env, deadline=deadline)
    except CctError as e:
        if not getattr(e, "deadline", False):
            raise
        raise CctError(
            f"cct: still running on '{host}': no answer within {deadline:g}s, so this side "
            f"stopped waiting. The spawn there was not cancelled and may still come up — check "
            f"`cct ls --host {host}` BEFORE spawning again (CCT_REMOTE_DEADLINE raises the wait).",
            EXIT_UNCONFIRMED,
        ) from None
    r = _surface(cfg, host, done)
    sys.stderr.write(r.stderr)
    sys.stdout.write(r.stdout)
    return r.returncode


# ── hosts registry + check (RMT-10) ─────────────────────────────────────────
def hosts_file(cfg: Config) -> str:
    """Path to the hosts registry file under CCT_DIR."""
    return os.path.join(cfg.cct_dir, "hosts")


def _host_entries(cfg: Config) -> dict[str, set[str]]:
    """The hosts file, in order: ssh alias -> every name that host goes by (the alias included).

    One host per line: `<alias> [label=<name>]...`, `#` starts a comment anywhere. A label is what
    the host calls ITSELF (its CCT_HOST, else its hostname) when that is not the alias. An alias
    on two lines is one host.
    """
    out: dict[str, set[str]] = {}
    try:
        with open(hosts_file(cfg)) as fh:
            lines = [ln.partition("#")[0].split() for ln in fh]
    except OSError:
        return {}
    for words in filter(None, lines):
        labels = {w.removeprefix("label=") for w in words[1:] if w.startswith("label=")}
        out.setdefault(words[0], {words[0]}).update(labels - {""})
    return out


def list_hosts(cfg: Config) -> list[str]:
    """Read configured host aliases, in file order, each once."""
    return list(_host_entries(cfg))


def alias_for(cfg: Config, label: str) -> str | None:
    """The ssh alias of the host that calls itself ``label``; None when the hosts file has none.

    A host's own label is a DISPLAY name. Handing it to ssh unchecked could reach a machine cct
    never listed, so a label becomes an address only through the hosts file. An exact alias always
    wins over another line's label, and both win over a profile spelling (`host_spellings`).
    """
    entries = _host_entries(cfg)
    if label in entries:
        return label
    _refuse_clash(cfg)
    for name in (label, host_spellings(cfg).get(label)):
        for alias, names in entries.items():
            if name in names:
                return alias
    return None


def label_clashes(cfg: Config) -> dict[str, str]:
    """Map an alias to its label that is ANOTHER line's alias (a mistake in the file)."""
    entries = _host_entries(cfg)
    return {a: hit for a, names in entries.items() for hit in names if hit != a and hit in entries}


def _refuse_clash(cfg: Config) -> None:
    """Raise on a hosts file in which one name means two machines: routing on it is a guess."""
    for alias, label in label_clashes(cfg).items():
        raise usage(
            f"cct: {hosts_file(cfg)} gives '{alias}' the label '{label}', which is the alias of "
            f"another line, so '{label}' could mean two machines; nothing was sent. Fix that line."
        )


def peer_hosts(cfg: Config) -> list[str]:
    """The aliases of the OTHER machines: never this one, and one alias per shared label."""
    _refuse_clash(cfg)
    seen = self_labels(cfg)
    out = []
    for alias, names in _host_entries(cfg).items():
        if names & seen:
            continue
        seen |= names
        out.append(alias)
    return out


def known_hosts(cfg: Config) -> list[str]:
    """The aliases a spawn may name: the hosts registry, its fallbacks, CCT_SPAWN_HOST."""
    out = list_hosts(cfg)
    for h in list(out):
        out += [alias for alias, _label in fallbacks(cfg, h)]
    if cfg.spawn_host:
        out.append(cfg.spawn_host)
    return list(dict.fromkeys(out))


def spawn_target(cfg: Config, host: str) -> str:
    """Check an explicit `--host` before any spawn: the alias to hop to, '' for this host.

    `here` and a name of this machine spawn here (the latter is said out loud). With a hosts
    registry any other unregistered name is refused; with none, ssh is the judge.
    """
    if not host.strip():  # "" would silently mean "spawn here"
        raise usage("cct: --host is empty — name an alias (cct hosts check) or 'here'")
    if host == "here":
        return ""
    if host == "auto":  # cmd_spawn resolves it before this; anywhere else it is not an alias
        raise usage(
            "cct: --host auto only places a NEW agent (`cct <name> --new --host auto`) — "
            "nothing was spawned"
        )
    if host in self_labels(cfg):
        print(f"cct: --host {host} is this host; spawning here", file=sys.stderr)
        return ""
    known = known_hosts(cfg)
    if list_hosts(cfg) and host not in known:
        raise usage(
            f"cct: unknown host '{host}' — nothing was spawned. Known hosts: "
            f"{', '.join(known)} (or 'here'). To add one: put its ssh alias in {hosts_file(cfg)}"
        )
    return host


def fallbacks(cfg: Config, host: str) -> list[tuple[str, str]]:
    """Ordered fallback aliases for `host` as (alias, label), from CCT_HOST_FALLBACK.

    Format: whitespace-separated entries `host:alias[=label][,alias[=label]...]`, e.g.
    `box:box-windows=windows`. A dual-boot machine answers on a DIFFERENT ssh alias (its own
    host key) while its other OS is booted; the label (default: the alias) is what `hosts check`
    calls that state. Malformed entries are ignored; the primary alias is always tried first.
    """
    out: list[tuple[str, str]] = []
    for entry in (cfg.env.get("CCT_HOST_FALLBACK") or "").split():
        owner, sep, rest = entry.partition(":")
        if not sep or owner != host:
            continue
        for item in rest.split(","):
            alias, _eq, label = item.partition("=")
            if alias and not alias.startswith("-"):
                out.append((alias, label or alias))
    return out


def reached_by_fallback(cfg: Config, host: str) -> tuple[str, str, bool] | None:
    """(alias, label, has_cct) of the first fallback alias of `host` that answers ssh, else None."""
    for alias, label in fallbacks(cfg, host):
        try:
            r = run(cfg, alias, ["--version"])
        except CctError:
            continue
        if r.returncode != 255:  # ssh connected: the machine is up, just not as itself
            return alias, label, r.returncode == 0 and is_cct_banner((r.stdout or "").strip())
    return None


def unreachable_text(cfg: Config, host: str) -> str:
    """`'host' is unreachable`, or what is really going on when a fallback alias answers."""
    got = reached_by_fallback(cfg, host) if fallbacks(cfg, host) else None
    if got is None:
        return f"'{host}' is unreachable"
    alias, label, has_cct = got
    tail = "" if has_cct else ", no agents"
    return f"'{host}' is up as {label}{tail} (via {alias}); nothing is running at '{host}' itself"


def _check_label(host: str, names: set[str], label: str) -> tuple[bool, str]:
    """(healthy, note): does the host call itself what its line in the hosts file says?"""
    if not label or label in names:
        return True, ""
    label = _shown(label, 64)  # a whole host name fits, so the `label=` hint stays usable
    if names == {host}:
        return True, f"; calls itself {label}: add `label={label}` to its line"
    return False, f"calls itself {label}, not {', '.join(sorted(names - {host}))}: fix its line"


def _check_host(cfg: Config, host: str, names: set[str]) -> tuple[bool, str]:
    """(healthy, report line) for one host of `cct hosts check`."""
    from .version import CONTRACT

    try:
        contract, version, ours, banner, label = _probe_answer(cfg, host)
    except HostDownError as e:
        why = str(e) if isinstance(e, HostRefusedError) else ""
        # A dual-boot machine in its other OS shows ANOTHER host key (or no answer): up, not an
        # error. Any other refusal (login, alias) is about the primary alias and needs fixing.
        other_os = not why or "host key" in why.lower()
        got = reached_by_fallback(cfg, host) if other_os else None
        if got is not None:
            return True, f"  up         {host}  ({got[1]}{'' if got[2] else ', no agents'})"
        return False, f"  refused    {host}  ({why})" if why else f"  unreachable {host}"
    except CctError as e:  # the probe deadline: report the host, keep checking the rest
        return False, f"  wedged     {host}  ({e})"
    if ours and contract != CONTRACT:
        return False, (
            f"  contract-mismatch {host}  (cct {_shown(version)} speaks contract "
            f"{_shown(contract)}, this cct {CONTRACT}; upgrade the older side)"
        )
    if ours:
        spelled = host_spellings(cfg).get(label) in names  # the profile already knows this name
        fine, note = _check_label(host, names, "" if spelled else label)
        good = f"  ok         {host}  (cct {_shown(version)}, contract {contract}{note})"
        return fine, good if fine else f"  label-mismatch {host}  ({note})"
    # RMT-06: a binary named 'cct' with a foreign banner is an impostor; quote it
    quoted = f"  (impostor banner: {banner.splitlines()[0]!r})" if banner else ""
    return False, f"  no-cct     {host}{quoted}"


_CHECK_WORKERS = 8  # hosts probed at once: one wedged host must not hold up the others


def hosts_check(cfg: Config, *, out: TextIO | None = None) -> int:
    """Probe every configured host's cct, all at once; return the worst exit code."""
    from concurrent.futures import ThreadPoolExecutor

    out = sys.stdout if out is None else out
    hosts = _host_entries(cfg)
    if not hosts:
        print(f"cct hosts: none configured (add aliases to {hosts_file(cfg)})", file=out)
        return 0
    worst = 0
    for alias, label in label_clashes(cfg).items():
        print(f"  label-clash {alias}  ('{label}' is another line's alias: fix it)", file=out)
        worst = 3
    for typed in sorted(ignored_spellings(cfg)):
        print(f"  note       {_spelling_note(typed)}", file=out)
    with ThreadPoolExecutor(max_workers=min(_CHECK_WORKERS, len(hosts))) as pool:
        for healthy, line in pool.map(lambda h: _check_host(cfg, h, hosts[h]), hosts):
            print(line, file=out)
            worst = max(worst, 0 if healthy else 3)
    return worst


def _guarded(feature: str, line: str, refusal: str) -> str:
    """Run `line` on a peer only if its cct advertises `feature`; else say why and exit 1.

    An old peer must never be sent a verb it does not know: an unknown word on an old cct is read
    as a session NAME to spawn.
    """
    return (
        f"if cct --version --json 2>/dev/null | grep -q '\"{feature}\"'; then {line}; "
        f"else echo '{refusal}' >&2; exit 1; fi"
    )


def prompts_hop(cfg: Config, host: str) -> subprocess.CompletedProcess[str]:
    """`cct prompts --json --local` on host, guarded by the `answer-prompts` feature."""
    line = _remote_cmd(["prompts", "--json", "--local"], dict(ROUTED_ENV))
    script = _guarded(
        "answer-prompts",
        line,
        "cct prompts: refused: the cct on this host cannot list prompts; upgrade it",
    )
    return run(cfg, host, [], script=script)


def answer_hop(cfg: Config, host: str, name: str, words: list[str], origin: str) -> int:
    """Relay `cct answer` to host: ONE ssh hop, the far side re-checks everything.

    No outbox: an answer is only meaningful against the screen the human is looking at now, so an
    unreachable host is reported (nothing pressed) instead of queued for later.
    """
    from .display import DEVICE_ENV, send_device

    env = dict(ROUTED_ENV)
    device = send_device(cfg, origin)
    env |= {DEVICE_ENV: device} if device else {}
    line = _remote_cmd(["answer", "--from", origin, *words, "--", name], env)
    script = _guarded(
        "answer-prompts",
        line,
        "cct answer: refused: the cct on this host cannot answer prompts; upgrade it",
    )
    budget = max(1.0, cfg.remote_deadline) if cfg.remote_deadline else cfg.remote_deadline
    done = run(cfg, host, [], script=script, deadline=budget)
    if done.returncode == 255:  # ssh itself failed
        raise failed(f"cct answer: {unreachable_text(cfg, host)}; nothing was pressed")
    done = _surface(cfg, host, done)
    sys.stderr.write(done.stderr)
    sys.stdout.write(done.stdout)
    return done.returncode


def model_switch(cfg: Config, host: str, name: str, model: str, origin: str, why: str = "") -> int:
    """Relay `cct model` to host: ONE ssh hop, guarded ON THE FAR SIDE.

    A peer that does not advertise `model-switch` in `cct --version --json` answers rc 1 and runs
    nothing: an unknown `model` word on an old cct would be read as a session NAME to spawn. No
    outbox: a model switch is idempotent and only meaningful now, so an unreachable host is
    reported (nothing typed) instead of queued for later.
    """
    from .display import DEVICE_ENV, send_device

    env = dict(ROUTED_ENV)
    device = send_device(cfg, origin)
    env |= {DEVICE_ENV: device} if device else {}
    flags = ["--why", why] if why else []  # an old peer answers 'unknown flag', nothing typed
    line = _remote_cmd(["model", "--from", origin, *flags, "--", name, model], env)
    script = (
        f"if cct --version --json 2>/dev/null | grep -q '\"model-switch\"'; then {line}; "
        "else echo 'cct model: refused: the cct on this host cannot switch a model; "
        "upgrade it' >&2; exit 1; fi"
    )
    budget = max(1.0, cfg.remote_deadline) if cfg.remote_deadline else cfg.remote_deadline
    done = run(cfg, host, [], script=script, deadline=budget)
    if done.returncode == 255:  # ssh itself failed
        raise failed(f"cct model: {unreachable_text(cfg, host)}; nothing was typed")
    done = _surface(cfg, host, done)
    sys.stderr.write(done.stderr)
    sys.stdout.write(done.stdout)
    return done.returncode


def compact(cfg: Config, host: str, name: str, keep: str, timeout: float, origin: str = "") -> int:
    """Relay `cct compact` to host: ONE ssh hop, guarded ON THE FAR SIDE.

    A peer without the `compact` feature answers rc 1 and runs nothing (an unknown `compact` word
    on an old cct would be read as a session NAME to spawn). No outbox: compaction is only
    meaningful while the agent is idle NOW, so an unreachable host is reported, never queued.
    """
    from .display import DEVICE_ENV, send_device

    env = dict(ROUTED_ENV)
    device = send_device(cfg, origin) if origin else ""
    env |= {DEVICE_ENV: device} if device else {}
    args = ["compact", "--timeout", f"{timeout:g}"]
    args += ["--from", origin] if origin else []
    line = _remote_cmd([*args, "--", name, *([keep] if keep else [])], env)
    script = (
        f"if cct --version --json 2>/dev/null | grep -q '\"compact\"'; then {line}; "
        "else echo 'cct compact: refused: the cct on this host cannot compact; "
        "upgrade it' >&2; exit 1; fi"
    )
    budget = max(1.0, cfg.remote_deadline) if cfg.remote_deadline else cfg.remote_deadline
    if budget:  # the hop must outlive the far side's own --timeout
        budget = max(budget, timeout + 30.0)
    done = run(cfg, host, [], script=script, deadline=budget)
    if done.returncode == 255:  # ssh itself failed
        raise failed(f"cct compact: {unreachable_text(cfg, host)}; nothing was typed")
    done = _surface(cfg, host, done)
    sys.stderr.write(done.stderr)
    sys.stdout.write(done.stdout)
    return done.returncode
