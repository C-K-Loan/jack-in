"""The one-way cell report relay (`cct org cell-report`): one session hears from a cell.

A contained cell agent has no cct verbs and no way to message anyone. This
gives it ONE narrow outbound note, with nothing coming back:

  in the cell   `cct-fetch report "<text>"` -> POST /report to 127.0.0.1:<port> through the
                cell's egress broker (that one loopback address is on the cell's allowlist)
  on the host   a user unit per cell, `cct-cellreport-<cell_slug>.service`, runs
                `cct org cell-report-serve`: a loopback-only HTTP listener that checks the post
                and hands the text to `cct send <receiver>`

Hard properties (each pinned by test/test_cellreport.py):
  * ONE WAY, ONE RECEIVER. The receiver is CCT_CELL_REPORT_TO of the account's own
    `~/.cct/config` (`receiver`); no environment and nothing in the request names a session, a
    verb or a path (extra JSON keys are ignored). Not set or not usable: nothing is sent, the cell
    is refused and the log says why. There is no reply: the answer to the cell is only ok /
    refused, never why and never anything the receiver said.
  * UNTRUSTED TEXT. The body always starts with the fixed prefix
    `[cell report, UNTRUSTED text from <agent>]`, so the receiver reads it as data. The text is
    cut to one line of printable characters: ANSI/OSC/escape sequences, every control character,
    bidi/format characters and non-UTF-8 bytes are gone, and `[` `]` become `(` `)` so the text
    cannot carry a fake `[from <name>]` header or a bracketed-paste marker.
  * BOUNDED. At most MAX_CHARS characters per report (longer is refused, not cut), MAX_BODY bytes
    on the wire, RATE_PER_HOUR reports per cell per hour (kept on disk, so a restart does not
    reset it). Refused posts do not use up the rate.
  * LOGGED. Every post, accepted or refused, is one line in `<cct dir>/cell-report/<slug>.log`.
  * HUMAN-ONLY to install/enable/disable/rm (like `egress-unit`); the listener only ever binds
    127.0.0.1.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

from . import display, isolation, names, orgs, privdirs
from .errors import EXIT_BLOCKED, CctError, usage
from .legacy import LegacyError

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

__all__ = ["PREFIX", "VERBS", "clean", "command", "receiver", "serve", "unit_name", "unit_text"]

TO_KEY = "CCT_CELL_REPORT_TO"  # who is told: only the account's own config says so
PREFIX = "cct-cellreport-"
VERBS = ("print", "install", "enable", "disable", "status", "rm")
HOST = "127.0.0.1"  # the listener's only address
DEFAULT_PORT = 8192
MAX_CHARS = 1500
MAX_BODY = 8192  # bytes on the wire (JSON escapes can double a 1500-char text)
RATE_PER_HOUR = 10
WINDOW_S = 3600.0
DEADLINE_S = 15.0  # a slow client is dropped
SEND_TIMEOUT_S = 150.0
_ESC = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC
    r"|[PX^_][^\x1b]*(?:\x1b\\)?"  # DCS / SOS / PM / APC
    r"|[ -/]*[0-~]?)"  # any other escape
)
_C1 = re.compile(r"[\x80-\x9f]")


def label(agent: str) -> str:
    """The fixed prefix naming the cell agent."""
    return f"[cell report, UNTRUSTED text from {agent}]"


def clean(text: str) -> str:
    """One printable line: no escape sequence, no control/format char, no brackets."""
    text = _ESC.sub(" ", text)
    text = _C1.sub(" ", text)
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch in "\r\n\t" or cat == "Zs":
            out.append(" ")
        elif cat[0] == "C":  # Cc, Cf (bidi), Cs (lone surrogate), Co, Cn
            continue
        elif ch in "[]":
            out.append("(" if ch == "[" else ")")
        else:
            out.append(ch)
    return " ".join("".join(out).split())


def _refuse_receiver(cfg: Config, name: str, agent: str) -> tuple[str, str]:
    """(why `name` may not receive the reports of `agent`, a note about a name that may)."""
    from . import mapping, sandboxmodel
    from .messaging import human_channels

    try:
        names.validate_name(name, what=TO_KEY)
        taken = names.is_reserved(name) or name in human_channels(cfg)
    except LegacyError:
        raise
    except CctError:
        taken = True
    if taken or display.claims_human(cfg, name):
        return f"is not a usable session name: {repr(name)[:64]}", ""
    if name == agent:
        return "names the reporting agent itself", ""
    row = mapping.load(cfg, name)
    if row is None:
        # a damaged or archived record reads as None too, and is not "a session elsewhere"
        if os.path.lexists(mapping.path(cfg, name)) or mapping.exists(cfg, name):
            return "names a session whose record is archived or cannot be read", ""
        return "", "not known on this host"
    orgs.registry_doc(cfg)  # raises: `org_of_fleet` reads an unreadable registry as "no org"
    fleet = str(row.get("fleet") or "")
    org = orgs.org_of_fleet(cfg, fleet) if fleet else None
    # `is_cell_agent` knows the cells with a sandbox model; a cell with any other model is one too
    if sandboxmodel.is_cell_agent(cfg, row) or (org and isolation.enabled(cfg, org, fleet)):
        return "names the agent of a sandbox cell", ""
    return "", ""


def receiver(cfg: Config, agent: str) -> tuple[str, str]:
    """(the session that gets the reports of `agent`, a note), or ("", why nobody does).

    Never raises and never falls back to another name: any doubt is "nobody", said out loud.
    In the listener it is called under the relay's lock: `display._own` refills a shared dict.
    """
    try:
        name = display._own(TO_KEY)  # noqa: SLF001 -- the reader of the account's own config
        if not name:
            return "", f"{TO_KEY} is not set in the account's own ~/.cct/config"
        why, note = _refuse_receiver(cfg, name, agent)
    except Exception as exc:  # noqa: BLE001 -- SecretError, sqlite, a damaged store: all "no"
        return "", f"{TO_KEY} could not be checked: {type(exc).__name__}"
    return ("", f"{TO_KEY} {why}") if why else (name, note)


def _slug(cfg: Config, org: str, fleet: str = "") -> str:
    return isolation.cell_name(cfg, org, fleet)


def unit_name(cfg: Config, org: str, fleet: str = "") -> str:
    """`cct-cellreport-<cell_slug>.service`."""
    return f"{PREFIX}{_slug(cfg, org, fleet)}.service"


def _dir(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "cell-report")


def log_path(cfg: Config, org: str, fleet: str = "") -> str:
    """The cell's report log (accepted and refused)."""
    return os.path.join(_dir(cfg), f"{_slug(cfg, org, fleet)}.log")


def _rate_path(cfg: Config, org: str, fleet: str = "") -> str:
    return os.path.join(_dir(cfg), f"{_slug(cfg, org, fleet)}.rate.json")


def unit_text(cfg: Config, org: str, agent: str, fleet: str = "", port: int = DEFAULT_PORT) -> str:
    """The user unit for one cell: ExecStart is always `org cell-report-serve`."""
    from .outboxtimer import _exe, _unit_arg

    serve_args = [
        "org",
        "cell-report-serve",
        org,
        "--agent",
        agent,
        *(["--fleet", fleet] if fleet else []),
        "--port",
        str(port),
    ]
    exec_start = " ".join([_unit_arg(_exe(cfg)), *(_unit_arg(a) for a in serve_args)])
    cell = f"{org} fleet {fleet}" if fleet else org
    return (
        f"[Unit]\nDescription=cct cell report relay for {cell.replace('%', '%%')} "
        f"(one way, {HOST} only)\n"
        "StartLimitIntervalSec=60\nStartLimitBurst=5\n\n"
        f"[Service]\nType=simple\nEnvironment={_unit_arg('CCT_DIR=' + cfg.cct_dir)}\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\nRestartSec=2\nNice=5\nNoNewPrivileges=yes\n"
        # loopback listener + the unix socket of tmux; nothing else
        "RestrictAddressFamilies=AF_UNIX AF_INET\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


# ---- the listener -------------------------------------------------------------------------------


def _deliver(cfg: Config, agent: str, body: str, to: str) -> str:
    """`cct send --from <agent> --file <body> <to>`: '' when sent, else why not."""
    from .outboxtimer import _exe

    fd, path = tempfile.mkstemp(prefix="cell-report-", dir=cfg.cct_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        argv = [_exe(cfg), "send", "--from", agent, "--file", path, to]
        try:
            done = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=SEND_TIMEOUT_S,
                check=False,
                env=cfg.child_env(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"send failed: {type(exc).__name__}"
        return "" if done.returncode in (0, 5) else f"send exit {done.returncode}"
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


class Relay(ThreadingHTTPServer):
    """The loopback listener of one cell."""

    daemon_threads = True

    def __init__(
        self,
        cfg: Config,
        org: str,
        agent: str,
        fleet: str = "",
        port: int = DEFAULT_PORT,
        deliver: Callable[[Config, str, str, str], str] = _deliver,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.cfg, self.org, self.agent, self.fleet = cfg, org, agent, fleet
        self.deliver, self.now = deliver, now
        self.lock = threading.Lock()
        super().__init__((HOST, port), _Handler)

    def log(self, verdict: str, why: str, size: int = 0) -> None:
        """One line per post; never raises."""
        path = log_path(self.cfg, self.org, self.fleet)
        with contextlib.suppress(OSError):
            privdirs.makedirs(os.path.dirname(path))
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {verdict} {size}c {why}\n")

    def take_slot(self) -> bool:
        """Record one report in the persisted hour window; False when the cell is at its limit."""
        path = _rate_path(self.cfg, self.org, self.fleet)
        now = self.now()
        try:
            with open(path, encoding="utf-8") as fh:
                loaded = json.load(fh)
        except (OSError, ValueError):
            loaded = []
        stamps = [t for t in loaded if isinstance(t, (int, float)) and now - WINDOW_S < t <= now]
        if len(stamps) >= RATE_PER_HOUR:
            return False
        privdirs.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as fh:
            json.dump([*stamps, now], fh)
        return True

    def handle_report(self, raw: bytes) -> tuple[int, str]:  # noqa: PLR0911 -- one return per rule
        """(http status, log verdict+why joined by a tab) for one POST body."""
        try:
            doc: Any = json.loads(raw.decode("utf-8"))
        except ValueError:  # includes UnicodeDecodeError
            return 400, "refused\tnot UTF-8 JSON"
        text = doc.get("text") if isinstance(doc, dict) else None
        if not isinstance(text, str):
            return 400, "refused\tno text field"
        if len(text) > MAX_CHARS:
            return 413, f"refused\ttext over {MAX_CHARS} chars"
        line = clean(text)
        if not line:
            return 400, "refused\tempty after cleaning"
        with self.lock:
            to, why = receiver(self.cfg, self.agent)
            if not to:  # before the slot: a missing setting does not use up the cell's hour
                return 502, f"refused\t{why}"
            if not self.take_slot():
                return 429, f"refused\tover {RATE_PER_HOUR} reports per hour"
            why = self.deliver(self.cfg, self.agent, f"{label(self.agent)} {line}", to)
        if why:
            return 502, f"failed\t{why}"
        return 200, "accepted\t"


class _Handler(BaseHTTPRequestHandler):
    server: Relay
    timeout = DEADLINE_S
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Silence the default stderr line: the per-cell log is the record."""

    def _answer(self, code: int, ok: bool) -> None:
        data = json.dumps({"ok": ok}).encode()  # never why, never what the receiver said
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _refuse(self, code: int, why: str, size: int = 0) -> None:
        self.server.log("refused", why, size)
        self._answer(code, False)

    def _any_method(self) -> None:
        self._refuse(405, f"method {self.command[:16]!r} not allowed")

    do_GET = do_PUT = do_DELETE = do_HEAD = do_PATCH = do_OPTIONS = _any_method  # noqa: N815

    def do_POST(self) -> None:
        if self.path != "/report":
            return self._refuse(404, f"path {self.path[:40]!r} not found")
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._refuse(411, "no usable Content-Length")
        if not 0 <= size <= MAX_BODY:
            return self._refuse(413, "body too large", size)
        code, verdict = self.server.handle_report(self.rfile.read(size))
        kind, _, why = verdict.partition("\t")
        self.server.log(kind, why, size)
        return self._answer(code, code == 200)


def serve(cfg: Config, org: str, agent: str, fleet: str = "", port: int = DEFAULT_PORT) -> int:
    """Run the relay until killed (the unit's ExecStart)."""
    names.validate_name(agent, what="cell agent name")
    relay = Relay(cfg, org, agent, fleet, port)
    try:
        relay.serve_forever()
    finally:
        relay.server_close()
    return 0


# ---- the unit command ---------------------------------------------------------------------------


def _human_only(cfg: Config, verb: str) -> None:
    who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    if who:
        raise CctError(
            f"cct org cell-report {verb}: refused: only the human may change what a cell can say"
            f" to this host ({who})",
            EXIT_BLOCKED,
        )
    if verb in ("install", "enable"):
        isolation.warn_unproven(f"cell-report {verb} (what a cell can say to this host)")


def _need_receiver(cfg: Config, verb: str, agent: str) -> None:
    """Refuse to set up a relay that could tell nobody; stop and rm always work."""
    to, why = receiver(cfg, agent)
    if verb in ("install", "enable") and not to:
        raise CctError(f"cct org cell-report {verb}: refused: {why}", EXIT_BLOCKED)


def _systemctl(cfg: Config, verb: str, unit: str, *args: str) -> None:
    from . import outboxtimer

    if outboxtimer.systemctl(cfg, verb, *args, unit):
        raise CctError(f"cct org cell-report: `systemctl --user {verb} {unit}` failed", 1)


def _unit_file(cfg: Config, org: str, fleet: str) -> str:
    from . import outboxtimer

    return os.path.join(outboxtimer.unit_dir(cfg), unit_name(cfg, org, fleet))


def _hint(org: str, fleet: str, agent: str, port: int, verb: str) -> str:
    fl = f" --fleet {fleet}" if fleet else ""
    return f"cct org cell-report {org}{fl} --agent {agent} --port {port} {verb}"


def _status(cfg: Config, org: str, fleet: str, agent: str, port: int) -> int:
    from . import outboxtimer

    unit = unit_name(cfg, org, fleet)
    if not os.path.isfile(_unit_file(cfg, org, fleet)):
        state = "no unit"
    elif outboxtimer.systemctl(cfg, "is-active", "--quiet", unit) == 0:
        state = "unit active"
    else:
        state = "unit inactive"
    print(f"cell {org}" + (f" fleet {fleet}" if fleet else "") + f": {unit}")
    to, note = receiver(cfg, agent)
    print(f"  {state}; listens on {HOST}:{port}; reports as {agent}")
    print(
        f"  reports go to {to}" + (f" ({note})" if note else "")
        if to
        else f"  reports go to NOBODY: {note}"
    )
    try:
        with open(log_path(cfg, org, fleet), encoding="utf-8") as fh:
            rows = fh.read().splitlines()
    except OSError:
        rows = []
    print(f"  last report: {rows[-1] if rows else '(none logged yet)'}")
    return 0


def command(cfg: Config, rest: list[str], fleet: str = "", agent: str = "", port: str = "") -> int:
    """`cct org cell-report <org> [--fleet F] --agent <name> [--port N] [print|...|rm]`."""
    if not rest or len(rest) > 2 or (len(rest) == 2 and rest[1] not in VERBS):
        raise usage(
            "cct org cell-report: <org> [--fleet <fleet>] --agent <cell agent> [--port <n>] "
            "[print|install|enable|disable|status|rm]"
        )
    if not agent:
        raise usage("cct org cell-report: --agent <the cell agent's session name> is required")
    names.validate_name(agent, what="cell agent name")
    if port and not (port.isdigit() and 1024 <= int(port) < 65536):
        raise usage("cct org cell-report: --port is a number from 1024 to 65535")
    num = int(port) if port else DEFAULT_PORT
    org = orgs.resolve_org(cfg, rest[0])
    if org is None:
        raise usage(f"cct org cell-report: no such org {rest[0]!r} (cct org ls)")
    verb = rest[1] if len(rest) == 2 else "print"
    unit = unit_name(cfg, org, fleet)
    if verb == "print":
        print(f"# {unit}  (nothing is written or started by `print`)")
        print(unit_text(cfg, org, agent, fleet, num), end="")
        print(f"# then, as the human:\n#   {_hint(org, fleet, agent, num, 'install')}")
        print(f"#   {_hint(org, fleet, agent, num, 'enable')}")
        print(f"# and put exactly {HOST}:{num} on the cell's allowlist (cct org set-net)")
        return 0
    if verb == "status":
        return _status(cfg, org, fleet, agent, num)
    _human_only(cfg, verb)
    _need_receiver(cfg, verb, agent)
    path = _unit_file(cfg, org, fleet)
    if verb == "install":
        privdirs.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(unit_text(cfg, org, agent, fleet, num))
        _reload(cfg)
        print(f"cct org cell-report: wrote {path}")
        return 0
    if not os.path.isfile(path):
        raise CctError(
            f"cct org cell-report {verb}: no unit for this cell yet "
            f"(`{_hint(org, fleet, agent, num, 'install')}`)",
            1,
        )
    if verb == "enable":
        _systemctl(cfg, "enable", unit, "--now")
    else:  # disable | rm
        _systemctl(cfg, "disable", unit, "--now")
    if verb == "rm":
        os.unlink(path)
        _reload(cfg)
    print(
        f"cct org cell-report: {unit} {verb}d"
        if verb != "rm"
        else f"cct org cell-report: {unit} removed"
    )
    return 0


def _reload(cfg: Config) -> None:
    from . import outboxtimer

    if outboxtimer.systemctl(cfg, "daemon-reload"):
        raise CctError("cct org cell-report: `systemctl --user daemon-reload` failed", 1)
