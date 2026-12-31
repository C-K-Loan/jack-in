"""The opencode channel: cct talks to the HTTP API of the TUI the human is looking at.

`opencode --port N --hostname 127.0.0.1` makes the running TUI host its own API (measured on
1.19.6): `POST /tui/append-prompt` + `POST /tui/submit-prompt` type into and submit that TUI,
`GET /session/status` is `{}` when idle and `{id: {type: busy}}` while a turn runs, `GET
/permission` lists pending permission requests (the status still says busy while one is
pending), `POST /permission/<id>/reply` answers, `POST /session/<id>/abort` interrupts, `GET
/event` is an SSE stream. Auth is HTTP basic, user `opencode`, the password from
`OPENCODE_SERVER_PASSWORD` (read from a 0600 secret file, never argv). LOOPBACK ONLY: any other
host is refused here, whatever the endpoint says.

Two things the pane path did not have to know: the API answers only after opencode's own start-up
(27 to 90 s measured under load), so `open()` fails during boot and the pane is used; and
`submit-prompt` returns before the turn starts, so `state()` says busy for a short grace window
after a submit instead of reporting a false idle.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import socket
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from cct.channels.base import (
    OPEN_TIMEOUT_S,
    Approval,
    ChannelError,
    Cursor,
    Endpoint,
    NotWrittenError,
    Receipt,
    State,
    WriteUnknownError,
    register,
)

if TYPE_CHECKING:
    from collections.abc import Callable

LOOPBACK = ("127.0.0.1", "::1", "localhost")
GRACE_S = 0.5  # busy right after a submit: the status map fills a moment later
CALL_TIMEOUT_S = 2.0
_REPLY = {"allow": "once", "allow_session": "always", "deny": "reject"}
_EVENTS = ("session.status", "session.idle", "permission.asked", "permission.replied")


class _NoConnectError(ChannelError):
    """Nothing was sent: the connection could not be made."""


class _LostError(ChannelError):
    """The request went out and the answer did not come back."""


class OpencodeChannel:
    """Channel for a TUI started with `--port`."""

    name = "opencode-tui"
    busy_send = "queue"

    def __init__(self) -> None:
        """Start closed."""
        self.timeout = CALL_TIMEOUT_S
        self.cap = OPEN_TIMEOUT_S  # open() and state(): a live send never waits longer than this
        self._host = ""
        self._port = 0
        self._auth = ""
        self._submitted = 0.0
        self._cbs: list[Callable[[State], None]] = []
        self._last = ""
        self._stop = threading.Event()
        self._sse_sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    # -- transport -------------------------------------------------------------------------
    def _conn(self, timeout: float | None) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(self._host, self._port, timeout=timeout)

    def _call(
        self, method: str, path: str, body: Any = None, timeout: float | None = None
    ) -> tuple[int, Any]:
        """One request. `_NoConnectError` = nothing sent; `_LostError` = sent, no answer."""
        conn = self._conn(timeout or self.timeout)
        try:
            conn.connect()
        except OSError as e:
            raise _NoConnectError(str(e)) from None
        headers = {"Authorization": self._auth, "Content-Type": "application/json"}
        try:
            conn.request(method, path, None if body is None else json.dumps(body), headers)
            resp = conn.getresponse()
            raw = resp.read()
        except (OSError, http.client.HTTPException) as e:
            raise _LostError(str(e) or type(e).__name__) from None
        finally:
            conn.close()
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        return resp.status, data

    def _read(
        self, method: str, path: str, want: type, *, body: Any = None, timeout: float | None = None
    ) -> Any:
        """One request whose answer must be a 200 carrying a `want`-shaped JSON body, else an error.

        THE one place the HTTP status is checked for reads: a proxy error page, another process on
        the port or a 401 JSON body must never read as "nothing pending, nothing busy" (a false
        idle) or as a permission list. Anything else is a ChannelError, which `timed_state` turns
        into `unknown`.
        """
        status, data = self._call(method, path, body, timeout)
        if status != 200:
            raise ChannelError(f"{path} answered {status}")
        if not isinstance(data, want):
            raise ChannelError(f"{path} answered something that is not a {want.__name__}")
        return data

    # -- the Channel protocol --------------------------------------------------------------
    def open(self, ep: Endpoint) -> None:
        """Connect and prove the password; refuses anything but loopback."""
        u = urlparse(ep.address)
        if ep.transport != "http" or u.hostname not in LOOPBACK or not u.port:
            raise ChannelError(f"opencode channel is loopback http only, not {ep.address!r}")
        try:
            with open(ep.secret_file, encoding="utf-8") as fh:
                secret = fh.read().strip()
        except OSError as e:
            raise ChannelError(f"cannot read the secret file: {e}") from None
        if not secret:
            raise ChannelError("the secret file is empty")
        self._host, self._port = u.hostname or "", u.port
        self._auth = "Basic " + base64.b64encode(f"opencode:{secret}".encode()).decode()
        try:
            status, _ = self._call("GET", "/session/status", timeout=self.cap)
        except (_NoConnectError, _LostError) as e:
            raise ChannelError(f"opencode API not answering: {e}") from None
        if status != 200:
            raise ChannelError(f"opencode API answered {status} (wrong password?)")

    def state(self, timeout: float | None = None) -> State:
        """needs_approval from /permission, busy from /session/status, else idle."""
        cap = timeout or self.cap
        if self._read("GET", "/permission", list, timeout=cap):
            return State("needs_approval")
        status = self._read("GET", "/session/status", dict, timeout=cap)
        if status or time.monotonic() - self._submitted < GRACE_S:
            return State("busy")
        return State("idle")

    def deliver(self, text: str, mode: str = "queue") -> Receipt:
        """Append the text to the TUI's prompt and submit it. See the module doc for the rules."""
        if mode != "queue":  # the API has no steer: say so before anything is written
            raise NotWrittenError(f"opencode channel cannot deliver in mode {mode!r}")
        t0 = time.monotonic()
        try:
            status, _ = self._call("POST", "/tui/append-prompt", {"text": text})
        except _NoConnectError as e:
            raise NotWrittenError(str(e)) from None
        except _LostError as e:
            raise WriteUnknownError(f"append-prompt: {e}") from None
        if status in (401, 403):
            raise NotWrittenError(f"auth refused ({status})")
        if status != 200:
            raise WriteUnknownError(f"append-prompt answered {status}")
        try:
            status, _ = self._call("POST", "/tui/submit-prompt")
        except (_NoConnectError, _LostError) as e:
            raise WriteUnknownError(f"the text is in the prompt box, submit failed: {e}") from None
        if status != 200:
            raise WriteUnknownError(
                f"submit-prompt answered {status}; the text is in the prompt box"
            )
        self._submitted = time.monotonic()
        return Receipt(True, int((self._submitted - t0) * 1000), "submitted")

    def interrupt(self) -> None:
        """Abort every running session of this TUI."""
        for sid in self._read("GET", "/session/status", dict):
            self._read("POST", f"/session/{sid}/abort", bool)

    def approvals(self) -> list[Approval]:
        """The pending permission requests, normalised."""
        out = []
        for p in self._read("GET", "/permission", list):
            cmd = (p.get("metadata") or {}).get("command") or " ".join(p.get("patterns") or [])
            out.append(Approval(p["id"], p.get("permission", ""), cmd, tuple(_REPLY)))
        return out

    def answer(self, approval_id: str, decision: str) -> None:
        """Map allow to once, allow_session to always and deny to reject."""
        if decision not in _REPLY:
            raise ChannelError(f"unknown decision {decision!r}")
        self._read(
            "POST", f"/permission/{approval_id}/reply", bool, body={"reply": _REPLY[decision]}
        )

    def cursor(self) -> Cursor:
        """The newest session; the transcript is opencode's own sqlite store."""
        sessions = self._read("GET", "/session", list)
        return Cursor("opencode.db", sessions[0]["id"] if sessions else "")

    def subscribe(self, cb: Callable[[State], None]) -> None:
        """Push every state transition from the SSE stream (one reader thread, started once)."""
        self._cbs.append(cb)
        if self._thread is None:
            self._thread = threading.Thread(target=self._events, daemon=True)
            self._thread.start()

    def close(self) -> None:
        """Stop the reader."""
        self._stop.set()
        if self._sse_sock is not None:
            with contextlib.suppress(OSError):
                self._sse_sock.shutdown(socket.SHUT_RDWR)

    # -- the SSE reader --------------------------------------------------------------------
    def _events(self) -> None:
        try:
            conn = self._conn(None)
            conn.request("GET", "/event", headers={"Authorization": self._auth})
            # getresponse() hands the socket to the response and clears conn.sock: keep our own
            # reference or close() could never wake a reader blocked on the stream
            self._sse_sock = conn.sock
            resp = conn.getresponse()
            for raw in resp:
                if self._stop.is_set():
                    return
                if raw.startswith(b"data:"):
                    self._on_event(raw[5:])
        except (OSError, http.client.HTTPException):
            return  # the stream ended; the caller's next state() call tells the truth

    def _on_event(self, payload: bytes) -> None:
        try:
            kind = json.loads(payload).get("type")
        except ValueError:
            return
        if kind not in _EVENTS:
            return
        state = State("needs_approval") if kind == "permission.asked" else None
        # permission.asked precedes the /permission listing: trust the event, not a re-read
        for _ in range(
            3 if state is None else 0
        ):  # the push must not lose a transition to one slow answer
            try:
                state = self.state(self.timeout)
                break
            except ChannelError:  # slow, down or a wrong answer: ask again, then give up quietly
                time.sleep(0.1)
        if state is None:
            return
        if state.kind != self._last:
            self._last = state.kind
            for cb in self._cbs:
                cb(state)


register(OpencodeChannel.name, OpencodeChannel)
