"""`cct-relay`: a FIXED-TARGET unix socket -> 127.0.0.1:<port> relay, and its managed user unit.

A cell whose egress broker runs with `RestrictAddressFamilies=AF_UNIX` cannot open an IP socket
at all. The only processes on the host that may open TCP for it are these relays, and each has
ONE target, a loopback literal fixed when the unit is installed:

  broker -> unix ~/.cct/relay/<svc>.sock -> `cct org relay-serve <svc> --port P` -> 127.0.0.1:P

  vpn     127.0.0.1:8888   gluetun's HTTP proxy (the web-vpn path; default port 8888)
  model   127.0.0.1:18793  the model path filter (`cct sandbox-model proxy`)
  report  127.0.0.1:8192   the one-way cell report listener (`cct org cell-report`)
  ctl     127.0.0.1:8001   gluetun's control server (the exit guard's read-only public-IP check)

Hard properties (each pinned by test/test_relay.py):
  * FIXED TARGET. The target is `127.0.0.1:<port>`, baked into the unit's ExecStart at install.
    The relay reads NOTHING from a client to decide where to dial: it copies bytes and parses
    nothing, so no request, however crafted, can name another host or port.
  * LOOPBACK ONLY. The target host must be in 127.0.0.0/8; anything else makes the relay exit 2
    at start, before it binds the socket. The unit text has no TCP listener.
  * The unix socket is 0600 in a 0700 directory, ours (the human's user), outside every folder a
    cell can write.
  * `install`/`enable`/`disable`/`rm` are the HUMAN's (like `egress-unit`): an agent is refused.
    `print` and `status` touch nothing and dial nothing.
"""

from __future__ import annotations

import contextlib
import ipaddress
import os
import signal
import socket
import stat
import sys
import threading
from typing import TYPE_CHECKING

from . import cellreport, isolation, privdirs, proxyshared
from .errors import EXIT_BLOCKED, CctError, usage

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "HOST",
    "PREFIX",
    "SERVICES",
    "VERBS",
    "check_target",
    "command",
    "serve",
    "serve_cli",
    "sock_path",
    "unit_name",
    "unit_text",
]

PREFIX = "cct-relay-"
HOST = "127.0.0.1"
VERBS = ("print", "install", "enable", "disable", "status", "rm")
SERVICES = ("vpn", "model", "report", "ctl")
VPN_PORT = 8888
CTL_PORT = 8001
MODEL_PORT = proxyshared.listen_addr(proxyshared.DEFAULT_ADDR)[1]
MAX_CONNS = 64  # concurrent relayed connections; the 65th is closed at once
CHUNK = 65536
DIAL_TIMEOUT_S = 10.0
USAGE = (
    "cct org vpn-relay [--service vpn|model|report|ctl] [--port <n>] "
    "[print|install|enable|disable|status|rm]"
)


def check_target(host: str, port: int) -> str:
    """'' when `host:port` is a legal relay target, else the reason (loopback IPv4 literal only)."""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return f"target host {host!r} is not an IP literal"
    if addr.version != 4 or not addr.is_loopback:
        return f"target {host!r} is not in 127.0.0.0/8"
    if not 0 < port < 65536:
        return f"target port {port} is not 1..65535"
    return ""


def relay_dir(cfg: Config) -> str:
    """`<cct dir>/relay`: 0700, ours."""
    return os.path.join(cfg.cct_dir, "relay")


def sock_path(cfg: Config, svc: str) -> str:
    """The unix socket a broker dials for service `svc`."""
    return os.path.join(relay_dir(cfg), f"{svc}.sock")


def unit_name(svc: str) -> str:
    """`cct-relay-<svc>.service`."""
    return f"{PREFIX}{svc}.service"


# ---- the relay process --------------------------------------------------------------------------


def _pump(src: socket.socket, dst: socket.socket) -> None:
    """Copy src -> dst until EOF or error, then half-close dst so the peer sees the end."""
    with contextlib.suppress(OSError):
        while True:
            data = src.recv(CHUNK)
            if not data:
                break
            dst.sendall(data)
    with contextlib.suppress(OSError):
        dst.shutdown(socket.SHUT_WR)


def _handle(conn: socket.socket, host: str, port: int, slots: threading.BoundedSemaphore) -> None:
    """One client: dial the fixed target, copy both ways, close both. Nothing is parsed."""
    try:
        with (
            contextlib.suppress(OSError),
            socket.create_connection((host, port), timeout=DIAL_TIMEOUT_S) as up,
        ):
            up.settimeout(None)
            back = threading.Thread(target=_pump, args=(up, conn), daemon=True)
            back.start()
            _pump(conn, up)
            back.join()
    finally:
        conn.close()
        slots.release()


def _bind(cfg: Config, svc: str) -> socket.socket:
    """Bind the 0600 unix socket (a stale file is replaced; the unit runs one relay per service)."""
    path = sock_path(cfg, svc)
    privdirs.makedirs(os.path.dirname(path), 0o700)
    os.chmod(os.path.dirname(path), 0o700)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    srv = socket.socket(socket.AF_UNIX)
    old = os.umask(0o177)
    try:
        srv.bind(path)
    finally:
        os.umask(old)
    srv.listen(16)
    return srv


def serve(
    cfg: Config,
    svc: str,
    port: int,
    host: str = HOST,
    stop: threading.Event | None = None,
    ready: threading.Event | None = None,
) -> int:
    """Run the relay until `stop` (SIGTERM when None). Exit 2 when the target is not loopback."""
    why = check_target(host, port)
    if why:
        print(f"cct relay {svc}: refused to start: {why}", file=sys.stderr)
        return 2
    srv = _bind(cfg, svc)
    if stop is None:
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
    slots = threading.BoundedSemaphore(MAX_CONNS)
    srv.settimeout(0.2)
    if ready is not None:
        ready.set()
    try:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            if slots.acquire(blocking=False):
                threading.Thread(
                    target=_handle, args=(conn, host, port, slots), daemon=True
                ).start()
            else:
                conn.close()
    finally:
        srv.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(sock_path(cfg, svc))
    return 0


def serve_cli(cfg: Config, rest: list[str], port: str) -> int:
    """`cct org relay-serve <svc> --port <n>`: the unit's ExecStart."""
    if len(rest) != 1 or rest[0] not in SERVICES or not port.isdigit():
        print(f"cct relay-serve: <{'|'.join(SERVICES)}> --port <n> is required", file=sys.stderr)
        return 2
    return serve(cfg, rest[0], int(port))


# ---- the unit -----------------------------------------------------------------------------------


def default_port(cfg: Config, svc: str) -> int:
    """The usual loopback port: gluetun 8888 (control 8001), the model filter's, the report's."""
    if svc == "ctl":
        return CTL_PORT
    if svc == "model":
        return proxyshared.listen_addr(proxyshared.addr_of(cfg))[1]
    return cellreport.DEFAULT_PORT if svc == "report" else VPN_PORT


def unit_text(cfg: Config, svc: str, port: int) -> str:
    """The user unit: ExecStart is always `org relay-serve`; AF_UNIX + AF_INET, no listener."""
    from .outboxtimer import _exe, _unit_arg

    serve_args = ["org", "relay-serve", svc, "--port", str(port)]
    exec_start = " ".join([_unit_arg(_exe(cfg)), *(_unit_arg(a) for a in serve_args)])
    rw = relay_dir(cfg).replace("%", "%%")
    return (
        f"[Unit]\nDescription=cct fixed-target relay {svc} (unix socket to {HOST}:{port})\n"
        "StartLimitIntervalSec=60\nStartLimitBurst=5\n\n"
        f"[Service]\nType=simple\nEnvironment={_unit_arg('CCT_DIR=' + cfg.cct_dir)}\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\nRestartSec=2\nNice=5\n"
        "NoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=strict\n"
        f"ReadWritePaths={rw}\n"
        # the one TCP dial is the loopback target; the socket it serves is AF_UNIX
        "RestrictAddressFamilies=AF_UNIX AF_INET\n"
        "CapabilityBoundingSet=\nRestrictNamespaces=yes\nLockPersonality=yes\n"
        "ProtectKernelTunables=yes\nProtectKernelModules=yes\nProtectControlGroups=yes\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def _unit_file(cfg: Config, svc: str) -> str:
    from . import outboxtimer

    return os.path.join(outboxtimer.unit_dir(cfg), unit_name(svc))


def _human_only(cfg: Config, verb: str) -> None:
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    if who:
        raise CctError(
            f"cct org vpn-relay {verb}: refused: only the human may change what a cell's broker"
            f" can reach ({who})",
            EXIT_BLOCKED,
        )
    if verb in ("install", "enable"):
        isolation.warn_unproven(f"vpn-relay {verb} (what a cell's broker can reach)")


def _systemctl(cfg: Config, verb: str, *args: str) -> None:
    from . import outboxtimer

    if outboxtimer.systemctl(cfg, verb, *args):
        raise CctError(f"cct org vpn-relay: `systemctl --user {verb} {' '.join(args)}` failed", 1)


def _hint(svc: str, port: int, verb: str) -> str:
    return f"cct org vpn-relay --service {svc} --port {port} {verb}"


def _status(cfg: Config, svc: str, port: int) -> int:
    from . import outboxtimer

    unit = unit_name(svc)
    if not os.path.isfile(_unit_file(cfg, svc)):
        state = "no unit"
    elif outboxtimer.systemctl(cfg, "is-active", "--quiet", unit) == 0:
        state = "unit active"
    else:
        state = "unit inactive"
    path = sock_path(cfg, svc)
    try:
        there = stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        there = False
    print(f"relay {svc}: {unit}")
    print(f"  {state}; fixed target {HOST}:{port}")
    print(f"  socket: {'present' if there else 'MISSING'} {path}  (status dials nothing)")
    return 0


def command(cfg: Config, rest: list[str], service: str = "", port: str = "") -> int:
    """`cct org vpn-relay [--service S] [--port N] [print|install|enable|disable|status|rm]`."""
    svc = service or "vpn"
    if len(rest) > 1 or (rest and rest[0] not in VERBS) or svc not in SERVICES:
        raise usage(f"cct org: {USAGE}")
    if port and not (port.isdigit() and 0 < int(port) < 65536):
        raise usage("cct org vpn-relay: --port is a number from 1 to 65535")
    num = int(port) if port else default_port(cfg, svc)
    verb = rest[0] if rest else "print"
    unit = unit_name(svc)
    if verb == "print":
        print(f"# {unit}  (nothing is written, started or dialled by `print`)")
        print(unit_text(cfg, svc, num), end="")
        print(f"# then, as the human:\n#   {_hint(svc, num, 'install')}")
        print(f"#   {_hint(svc, num, 'enable')}")
        return 0
    if verb == "status":
        return _status(cfg, svc, num)
    _human_only(cfg, verb)
    if verb == "install" and svc == "model" and not port and num != MODEL_PORT:
        raise CctError(
            f"cct org vpn-relay install: CCT_SANDBOX_PROXY, which any agent can edit, names"
            f" port {num}. To use it, name it yourself: `{_hint(svc, num, 'install')}`",
            EXIT_BLOCKED,
        )
    path = _unit_file(cfg, svc)
    if verb == "install":
        privdirs.makedirs(relay_dir(cfg), 0o700)  # ReadWritePaths must exist
        privdirs.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(unit_text(cfg, svc, num))
        _systemctl(cfg, "daemon-reload")
        print(f"cct org vpn-relay: wrote {path}")
        return 0
    if not os.path.isfile(path):
        raise CctError(f"cct org vpn-relay {verb}: no unit yet (`{_hint(svc, num, 'install')}`)", 1)
    if verb == "enable":
        _systemctl(cfg, "enable", unit, "--now")
        print(f"cct org vpn-relay: {unit} enabled and started")
        return 0
    _systemctl(cfg, "disable", unit, "--now")
    if verb == "rm":
        os.unlink(path)
        _systemctl(cfg, "daemon-reload")
        print(f"cct org vpn-relay: {unit} removed")
        return 0
    print(f"cct org vpn-relay: {unit} disabled")
    return 0
