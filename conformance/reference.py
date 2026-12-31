"""A reference Channel: a tiny in-process engine that talks to the loopback fake model.

It exists so the conformance rig has something real to measure and so the rig can be tested: a
correct implementation passes every case, and the mutants in test_conformance.py must fail the
case that names their bug. It speaks OpenAI chat-completions streaming to fakellm.py, runs one
turn at a time with a FIFO queue (busy_send = queue) and asks for approval on a tool call.
"""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from urllib.parse import urlparse

from cct.channels import Approval, ChannelError, Cursor, Endpoint, NotWrittenError, Receipt, State

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
        },
    }
]


class ReferenceChannel:
    name = "reference"
    busy_send = "queue"

    def __init__(self):
        self.host = ""
        self.port = 0
        self.lock = threading.Lock()
        self.wake = threading.Condition(self.lock)
        self.queue: list[str] = []
        self.running = False
        self.pending: Approval | None = None
        self.decision: str | None = None
        self.decided = threading.Event()
        self.cancel = threading.Event()
        self.conn: http.client.HTTPConnection | None = None
        self.subs: list = []
        self.kind = "idle"
        self.turns = 0
        self.closed = False
        self.worker: threading.Thread | None = None

    # -- the Channel protocol -------------------------------------------------------------
    def open(self, ep: Endpoint) -> None:
        u = urlparse(ep.address)
        self.host, self.port = u.hostname or "", u.port or 80
        try:
            http.client.HTTPConnection(self.host, self.port, timeout=0.2).connect()
        except OSError as e:
            raise ChannelError(f"cannot reach {ep.address}: {e}") from None
        # one worker for the channel's life: a thread started by deliver() would put the wait
        # for that thread to get a CPU into the ack time
        self.worker = threading.Thread(target=self._loop, daemon=True)
        self.worker.start()

    def state(self) -> State:
        return State(self.kind)

    def deliver(self, text: str, mode: str = "queue") -> Receipt:
        if not self.host:
            raise NotWrittenError("channel not open")
        t0 = time.monotonic()
        with self.lock:
            busy = self.running or bool(self.queue)
            self.queue.append(text)
            self._set("busy")
            self.running = True
            self.wake.notify()
        return Receipt(True, int((time.monotonic() - t0) * 1000), "queued" if busy else "started")

    def interrupt(self) -> None:
        self.cancel.set()
        if self.conn is not None and self.conn.sock is not None:
            # shutdown, not close: close() does not wake a thread blocked in recv on the socket
            try:
                self.conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.decided.set()

    def approvals(self) -> list[Approval]:
        return [self.pending] if self.pending else []

    def answer(self, approval_id: str, decision: str) -> None:
        if self.pending and self.pending.id == approval_id:
            self.decision = decision
            self.decided.set()

    def cursor(self) -> Cursor:
        return Cursor("reference", str(self.turns))

    def subscribe(self, cb) -> None:
        self.subs.append(cb)

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.wake.notify()
        self.interrupt()

    # -- the engine -------------------------------------------------------------------------
    def _set(self, kind: str) -> None:
        if kind != self.kind:
            self.kind = kind
            for cb in self.subs:
                cb(State(kind))

    def _loop(self) -> None:
        while True:
            with self.lock:
                if self.running and (not self.queue or self.closed):
                    self.running = False
                    self.cancel.clear()
                    self._set("idle")
                self.wake.wait_for(lambda: self.queue or self.closed)
                if self.closed:
                    self.running = False
                    self._set("idle")
                    return
                text = self.queue.pop(0)
            try:
                self._turn(text)
            except (OSError, http.client.HTTPException, ValueError):
                pass  # interrupted: the connection was closed under us
            self.turns += 1

    def _request(self, messages: list[dict]) -> list[dict] | None:
        """One streamed completion; returns the tool_calls it asked for, or None."""
        self.conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        body = json.dumps(
            {"model": "fake-model", "stream": True, "messages": messages, "tools": TOOLS}
        )
        self.conn.request(
            "POST", "/v1/chat/completions", body, {"Content-Type": "application/json"}
        )
        if self.cancel.is_set():  # interrupted while connecting: the shutdown above missed us
            self.conn.close()
            raise OSError("interrupted")
        resp = self.conn.getresponse()
        calls = None
        for raw in resp:
            line = raw.decode().strip()
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            for ch in json.loads(line[6:]).get("choices", []):
                calls = ch.get("delta", {}).get("tool_calls") or calls
        return calls

    def _turn(self, text: str) -> None:
        if self.cancel.is_set():
            return  # interrupted before the request went out
        messages = [{"role": "user", "content": text}]
        calls = self._request(messages)
        if calls and not self.cancel.is_set():
            fn = calls[0]["function"]
            self.pending = Approval(calls[0]["id"], fn["name"], fn["arguments"], ("allow", "deny"))
            self.decided.clear()
            self._set("needs_approval")
            self.decided.wait(30)
            decision, self.pending, self.decision = self.decision, None, None
            self._set("busy")
            if decision and decision.startswith("allow") and not self.cancel.is_set():
                messages += [
                    {"role": "assistant", "content": None, "tool_calls": calls},
                    {"role": "tool", "tool_call_id": calls[0]["id"], "content": "done"},
                ]
                self._request(messages)


class ReferenceHarness:
    """What the rig needs from an adapter: start a channel against the fake, and a dead endpoint."""

    engine = "reference"
    channel = "reference"
    factory = ReferenceChannel

    def start(self, fake_url: str, workdir: str):
        ch = self.factory()
        ch.open(Endpoint("http", fake_url))
        self.ch = ch
        return ch

    def dead_endpoint(self) -> Endpoint:
        return Endpoint("http", "http://127.0.0.1:9")  # the discard port: nothing listens

    def stop(self) -> None:
        self.ch.close()
