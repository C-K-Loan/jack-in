"""The host side of a claude in a cell: `cct sandbox-model claude-proxy <org> <fleet>`.

One process and one unix socket per cell (`<cell root>/sock/claude.sock`, a folder the cell mounts
read-only). The cell speaks plain http to it and holds a placeholder; this process holds the key,
checks every request (vet.py), charges it to the cell's daily budget (money.py) and makes the one
call to the vendor itself. Allowed are exactly

    POST /v1/messages        POST /v1/messages/count_tokens        (each also with ?beta=true)

`HEAD /api/hello` is answered here; everything else is refused here. The socket does not pass the
egress broker, so the cell's setting and its net mode are read again for every request, and every
`WATCH_S` seconds while an answer runs. A cell whose setting does not say `claude=proxy` gets
nothing. No key, header or body is ever logged or shown: the audit log has one JSON line per call
(`<CCT_DIR>/egress/claude-<cell>.log`, rotated and kept).
"""

from __future__ import annotations

import collections
import contextlib
import http.client
import http.server
import json
import os
import select
import socket
import socketserver
import ssl
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from cct import egressbroker, isolation, privdirs, proxyshared
from cct.errors import EXIT_BLOCKED, CctError

from . import money, vet

if TYPE_CHECKING:
    from collections.abc import Callable

    from cct.config import Config

__all__ = ["IN_BOX", "Proxy", "cell_state", "serve", "sock_path"]

UPSTREAM_HOST = "api.anthropic.com"
IN_BOX = "127.0.0.1:18797"  # where the cell's forwarder listens, so the only Host it may send
MESSAGES, COUNT = "/v1/messages", "/v1/messages/count_tokens"
PATHS = {p + q: p for p in (MESSAGES, COUNT) for q in ("", "?beta=true")}
VERSION = "2023-06-01"
MAX_BODY = 32 << 20
MAX_ERROR = 64 << 10
MAX_CALLS = 8  # calls to the vendor at the same time
PER_MINUTE = 120
WATCH_S = 5.0
UPSTREAM_TIMEOUT_S = 600.0
# turned away before the model ran; after any other error the call may have been billed
UNBILLED = frozenset({400, 401, 402, 403, 404, 409, 413, 422, 429, 529})
# what goes back to the cell: nothing that names the account or its limits
BACK = ("content-type", "request-id", "retry-after", "x-should-retry")


class Answer(Protocol):
    """The vendor's answer, as the proxy reads it."""

    status: int

    def begin(self) -> None:
        """Wait for the status and the headers."""

    def header(self, name: str) -> str:
        """One header, '' when absent."""

    def read(self) -> bytes:
        """The next bytes, b'' at the end."""

    def cut(self) -> None:
        """Hang up from another thread: wakes `begin` and `read`."""

    def close(self) -> None:
        """Free it, from the thread that reads."""


class VendorAnswer:
    """The real answer over TLS."""

    def __init__(self, conn: http.client.HTTPSConnection) -> None:
        """The request is sent, nothing is read yet."""
        self._sock, self._conn, self.status = conn.sock, conn, 0

    def begin(self) -> None:
        """Wait for the status and the headers: a call without a stream spends its time here."""
        self._resp = self._conn.getresponse()
        self.status = self._resp.status

    def header(self, name: str) -> str:
        """One header, '' when absent."""
        return self._resp.getheader(name) or ""

    def read(self) -> bytes:
        """The next bytes, b'' at the end."""
        return self._resp.read1(65536)

    def cut(self) -> None:
        """Shut the socket: that wakes the reading thread, a plain close does not."""
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        """Shut and free it, also when the answer owns the socket (`Connection: close`)."""
        self.cut()
        self._conn.close()


def call_vendor(path: str, headers: dict[str, str], body: bytes) -> VendorAnswer:
    """The one network call: a fixed host, TLS checked, no redirect, no proxy from the env."""
    conn = http.client.HTTPSConnection(
        UPSTREAM_HOST, 443, timeout=UPSTREAM_TIMEOUT_S, context=ssl.create_default_context()
    )
    try:
        conn.request("POST", path, body=body, headers=headers)
        return VendorAnswer(conn)
    except BaseException:
        conn.close()
        raise


class State(NamedTuple):
    """What the cell's setting says right now."""

    why: str  # '' = it may call
    budget: int = 0  # nano-dollars a day


def cell_state(cfg: Config, org: str, fleet: str) -> State:
    """May this cell use claude now, and for how much a day? Anything unclear is a no."""
    try:
        eff = isolation.effective_sandbox(cfg, org, fleet)
        if eff["state"] != "on" or not eff["cell"].endswith(f"/{fleet}"):
            return State("this fleet has no cell of its own")
        if eff.get("claude", "off") != "proxy":
            return State("claude is off for this cell")
        if egressbroker.effective(cfg, org, fleet)["mode"] == "none":
            return State("this cell's net mode is none: nothing leaves it")
        dollars = eff.get("claude_budget", 0)
        if type(dollars) is not int or dollars <= 0:
            return State("this cell has no claude budget")
        return State("", dollars * money.NANO)
    except Exception:  # noqa: BLE001 -- a setting that cannot be read never lets a call through
        return State("this cell's setting cannot be read")


def sock_path(cfg: Config, org: str, fleet: str) -> str:
    """Where the cell finds this proxy; REFUSES a cell that has no root of its own yet."""
    if not isolation.migrated(cfg, org, fleet):
        raise CctError(
            f"cct sandbox-model claude-proxy: {org}/{fleet} has no provisioned cell of its own"
            f" (`cct org provision-runner {org} --fleet {fleet}`)",
            EXIT_BLOCKED,
        )
    return os.path.join(egressbroker.sock_dir(cfg, org, fleet), "claude.sock")


class Deny(Exception):  # noqa: N818 -- an answer, not a crash
    """Answer the cell with this status and text."""

    def __init__(self, code: int, why: str, kind: str = "", *, retry: int = 0) -> None:
        """`retry`: seconds after which it may work; 0 = asking again is no use."""
        super().__init__(why)
        self.code, self.why, self.retry = code, why, retry
        self.kind = kind or ("invalid_request_error" if code == 400 else "permission_error")


class _Handler(proxyshared.RequestDeadline, http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # the answer ends at close: a stream needs no framing
    server_version, sys_version = "cct", ""
    timeout = proxyshared.SOCKET_TIMEOUT_S
    server: Proxy

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002, ARG002
        return  # the base class would print the request line

    # ── the request ──────────────────────────────────────────────────────────

    def _one(self, name: str) -> str:
        got = self.headers.get_all(name) or []
        if len(got) > 1:
            raise Deny(400, f"the {name} header is there twice")
        return str(got[0]).strip() if got else ""

    def _route(self) -> str:
        """The allowed path of this request, judged before a byte of its body is read."""
        path = PATHS.get(self.requestline.split()[1]) if self.command == "POST" else None
        if path is None:
            raise Deny(403, "a cell may only POST /v1/messages and /v1/messages/count_tokens")
        if self._one("Host") != IN_BOX:
            raise Deny(403, "wrong Host header")
        if "Origin" in self.headers:
            raise Deny(403, "a web page may not call the model")
        if self._one("Content-Type").partition(";")[0].strip().lower() != "application/json":
            raise Deny(415, "send application/json")
        if "Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers:
            raise Deny(411, "send a plain body with a Content-Length")
        return path

    def _size(self) -> int:
        """The announced size of the body, within the cap."""
        size = self._one("Content-Length")
        if not (size.isascii() and size.isdigit()) or len(size) > 12:
            raise Deny(411, "send a Content-Length")
        if int(size) > MAX_BODY:
            raise Deny(413, "the request is too large", "request_too_large")
        return int(size)

    def _drain(self, size: int) -> None:
        """Read the body away in small parts: closing on unread data would lose the refusal."""
        while size > 0 and (part := self.rfile.read(min(size, 65536))):
            size -= len(part)

    def _headers_out(self, betas: str) -> dict[str, str]:
        """Built from nothing: no header of the cell travels as it came."""
        if self._one("anthropic-version") != VERSION:
            raise Deny(400, f"anthropic-version must be {VERSION}")
        out = {
            "Content-Type": "application/json",
            "Anthropic-Version": VERSION,
            "X-Api-Key": self.server.key,
        }
        return {**out, "Anthropic-Beta": betas} if betas else out

    # ── one call ─────────────────────────────────────────────────────────────

    def do_POST(self) -> None:
        """Every method lands here: only the two allowed calls get further than `_route`."""
        row: dict[str, Any] = {"verdict": "DENY", "status": 0}
        try:
            self._call(row)
        except Deny as d:
            row["status"] = d.code
            row.setdefault("why", d.why)  # the watcher may have said it already
            self._refuse(d)
        except OSError:  # the cell hung up, or stalled
            row.setdefault("why", "the connection broke off")
        finally:
            self.close_connection = True
            self.server.audit(row)

    do_GET = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_POST  # noqa: N815

    def do_HEAD(self) -> None:
        """Claude Code's connection probe."""
        self.send_response(200 if self.path == "/api/hello" else 403)
        self.end_headers()

    def _call(self, row: dict[str, Any]) -> None:
        srv = self.server
        path, size = self._route(), self._size()
        if not srv.slots.acquire(blocking=False):  # before the body: only MAX_CALLS are held
            self._drain(size)
            raise Deny(429, "too many calls at the same time", "rate_limit_error", retry=2)
        try:
            self._checked(row, path, size)
        finally:
            srv.slots.release()

    def _checked(self, row: dict[str, Any], path: str, size: int) -> None:
        srv = self.server
        raw = self.read_body(size)
        if raw is None:
            raise Deny(400, "the body ended early")
        state = srv.state()
        if state.why:
            raise Deny(403, state.why)
        try:
            with srv.parsing:
                req = vet.vet(raw, count=path == COUNT)
            headers = self._headers_out(vet.betas(self.headers.get_all("anthropic-beta") or []))
        except vet.Refused as e:
            raise Deny(400, f"{e}") from None
        price = money.PRICES.get(req.model)
        if price is None:
            raise Deny(400, f"model: not one a cell may use ({', '.join(money.PRICES)})")
        row.update(model=req.model, call=path.rpartition("/")[2])
        if not srv.per_minute():
            raise Deny(429, "too many calls in a minute", "rate_limit_error", retry=10)
        self._charged(row, path, req, headers, price, state.budget)

    def _charged(
        self,
        row: dict[str, Any],
        path: str,
        req: vet.Request,
        headers: dict[str, str],
        price: money.Price,
        limit: int,
    ) -> None:
        """Reserve, call, settle. Counting tokens is free at the vendor."""
        srv, day, held = self.server, "", 0
        if path == MESSAGES:
            held = price.worst(money.WINDOW if req.pdf else req.input_tokens, req.max_tokens)
            day, why = srv.budget.reserve(held, limit)
            if why:
                raise Deny(403, why, "billing_error")
        row.update(verdict="ALLOW", cost=held)
        meter = money.Meter(stream=req.stream)
        try:
            self._relay(row, path, headers, req.body, meter)
        finally:
            if day and (meter.final or row.get("unbilled")):
                real = price.real(meter.use)
                srv.budget.settle(day, held, real)
                row.update(cost=real, tokens=meter.use)
            row.pop("unbilled", None)

    def _relay(
        self,
        row: dict[str, Any],
        path: str,
        headers: dict[str, str],
        body: bytes,
        meter: money.Meter,
    ) -> None:
        # it may have been billed: the reservation stands. Never the exception's own text
        silent = Deny(502, "the model endpoint did not answer", "api_error", retry=5)
        try:
            answer = self.server.call(path, headers, body)
        except (OSError, http.client.HTTPException, ValueError):
            raise silent from None
        done = threading.Event()
        threading.Thread(target=self._watch, args=(answer, done, row), daemon=True).start()
        try:
            try:
                answer.begin()
            except (OSError, http.client.HTTPException, ValueError):
                raise silent from None
            row["status"] = answer.status
            if answer.status != 200:
                row["unbilled"] = answer.status in UNBILLED
                self._error(answer)
            self._stream(answer, meter)
        except (http.client.HTTPException, ValueError):  # cut in the middle, or by `_watch`
            row.setdefault("why", "the answer broke off")
        finally:
            done.set()
            answer.close()

    def _stream(self, answer: Answer, meter: money.Meter) -> None:
        self.send_response(200)
        for name in BACK:
            if value := answer.header(name):
                self.send_header(name, value)
        self.end_headers()
        while chunk := answer.read():
            meter.feed(chunk)
            self.wfile.write(chunk)
        meter.end()

    def _error(self, answer: Answer) -> None:
        """An error of the vendor: only a 400 keeps its text, the client acts on it."""
        code = answer.status
        wait = answer.header("retry-after")
        retry = int(wait) if wait.isascii() and wait.isdigit() and len(wait) < 6 else 5
        if code == 400:
            text = b""
            while len(text) <= MAX_ERROR and (chunk := answer.read()):
                text += chunk
            why = _message(text)
            if self.server.key not in text.decode("latin-1") and self.server.key not in why:
                raise Deny(400, why)
            raise Deny(400, "the vendor refused the request")
        if code in (401, 403):
            raise Deny(502, "the host's key was refused: tell the human", "api_error")
        if code == 429:
            raise Deny(429, "the vendor's rate limit", "rate_limit_error", retry=retry)
        if code in (404, 413):
            raise Deny(code, "the vendor refused the request")
        code = code if 500 <= code <= 599 else 502
        raise Deny(code, "the vendor had an error", "api_error", retry=retry)

    def _watch(self, answer: Answer, done: threading.Event, row: dict[str, Any]) -> None:
        """Hang up at the vendor when the cell is gone, or may not call any more."""
        while not done.wait(self.server.watch_s):
            why = self.server.state().why or ("the cell hung up" if self._gone() else "")
            if why:
                row["why"] = why
                answer.cut()
                with contextlib.suppress(OSError):
                    self.connection.shutdown(socket.SHUT_RDWR)
                return

    def _gone(self) -> bool:
        """True when the cell closed its end (it sends nothing after its request)."""
        try:
            poll = select.poll()
            poll.register(self.connection, select.POLLIN)
            return bool(poll.poll(0)) and not self.connection.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True

    def _refuse(self, d: Deny) -> None:
        """The refusal in the vendor's own shape, so the client can show it."""
        body = json.dumps({"type": "error", "error": {"type": d.kind, "message": f"cct: {d.why}"}})
        with contextlib.suppress(OSError):
            self.send_response(d.code)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Should-Retry", "true" if d.retry else "false")
            if d.retry:
                self.send_header("Retry-After", str(d.retry))
            self.end_headers()
            self.wfile.write(body.encode())


def _message(text: bytes) -> str:
    """The `error.message` of a vendor error, in printable ASCII; a fixed text when it has none."""
    try:
        why = json.loads(text)["error"]["message"]
    except (ValueError, KeyError, TypeError, RecursionError):
        why = ""
    if not isinstance(why, str) or not why:
        return "the vendor refused the request"
    return egressbroker._shown(why)[:4000]  # noqa: SLF001 -- the broker's own log cleaner


class Proxy(proxyshared.ConnectionCap, socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """The per-cell server. `call` and `state` are injectable: tests never touch a network."""

    daemon_threads = True

    def __init__(
        self,
        cfg: Config,
        org: str,
        fleet: str,
        key: str,
        path: str,
        call: Callable[[str, dict[str, str], bytes], Answer] = call_vendor,
        state: Callable[[], State] | None = None,
        watch_s: float = WATCH_S,
    ) -> None:
        """Bind `path`; the folder (one traverse ACL for the cell's user) decides who gets there."""
        self.cfg, self.key, self.call, self.watch_s = cfg, key, call, watch_s
        self.state = state or (lambda: cell_state(cfg, org, fleet))
        slug = isolation.cell_name(cfg, org, fleet)
        self.log_path = os.path.join(cfg.cct_dir, "egress", f"claude-{slug}.log")
        self.budget = money.Budget(os.path.join(cfg.cct_dir, "egress", f"claude-{slug}.budget"))
        self.slots = threading.BoundedSemaphore(MAX_CALLS)
        self.parsing = threading.Lock()  # one at a time: 32 MB of JSON can take 1 GB to read
        self._lock = threading.Lock()
        self._recent: collections.deque[float] = collections.deque(maxlen=PER_MINUTE)
        self._denies = egressbroker._Rows()  # noqa: SLF001 -- the broker's own flood cap
        egressbroker._prepare_path(path)  # noqa: SLF001 -- the broker's own socket rules
        super().__init__(path, _Handler)
        os.chmod(path, 0o666)  # noqa: S103 -- as the broker's: the folder gates access

    def handle_error(self, request: Any, client_address: Any) -> None:  # noqa: ARG002
        """A bug in a handler: name its kind only; the base class prints the exception's text."""
        kind = sys.exc_info()[0] or Exception
        if not issubclass(kind, OSError):  # a client that left is routine
            print(f"cct claude-proxy: a request failed ({kind.__name__})", file=sys.stderr)

    def per_minute(self) -> bool:
        """Count one call; False when `PER_MINUTE` were made in the last minute."""
        now = time.monotonic()
        with self._lock:
            if len(self._recent) == PER_MINUTE and now - self._recent[0] < 60:
                return False
            self._recent.append(now)
            return True

    def audit(self, row: dict[str, Any]) -> None:
        """One JSON line per call (0600); refusals only up to the broker's cap a minute."""
        rows = [{"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **row}]
        with contextlib.suppress(OSError), self._lock:
            if left_out := self._denies.roll():
                rows.insert(0, {"ts": rows[0]["ts"], "verdict": "DENY", "not_listed": left_out})
            if row["verdict"] == "DENY" and not self._denies.take():
                rows.pop()
            privdirs.makedirs(os.path.dirname(self.log_path))
            proxyshared.rotate(self.log_path)
            fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.writelines(json.dumps(r) + "\n" for r in rows)


def serve(cfg: Config, org: str, fleet: str) -> int:
    """Run the cell's proxy until it is stopped, or its socket is replaced."""
    from . import unit

    path = sock_path(cfg, org, fleet)
    unit.check_hidden(cfg)
    with Proxy(cfg, org, fleet, unit.loaded_key(), path) as srv:
        ino = os.stat(path).st_ino
        threading.Thread(target=egressbroker.watch, args=(srv, path, ino), daemon=True).start()
        srv.serve_forever()
    return 0
