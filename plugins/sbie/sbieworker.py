"""Client for the UIA worker (design 12.4 + 12.11), testable on Linux.

The worker is a separate process with NO handle to the boxd pipe; it parses what a hostile boxed
app's UIA provider hands it. So boxd treats everything it says as untrusted: one JSON line per
request and per reply, a hard size cap, a hard time cap, and on ANY violation (too big, too slow,
not JSON, not an object, exited) the worker is killed and the next call starts a fresh one.
"""

from __future__ import annotations

import json
import queue
import threading
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "MAX_REPLY",
    "WHY_CAP",
    "WORKER_TIMEOUT_S",
    "Proc",
    "StderrTail",
    "WorkerClient",
    "WorkerError",
    "describe_exit",
]

MAX_REPLY = 2 << 20  # bytes per reply line (a 1 MiB PNG is 1.4 MB of base64)
WORKER_TIMEOUT_S = 8.0
WHY_CAP = 160  # chars of "why the worker died" that reach the reply


class WorkerError(Exception):
    """The worker broke the protocol; `code` is one of timeout, too_big, bad_reply, worker_gone.

    `why` is a short human reason when one is known (exit code, last stderr line, spawn error).
    """

    def __init__(self, code: str, why: str = "") -> None:
        """Keep the machine-readable code and the reason."""
        super().__init__(code)
        self.code = code
        self.why = why[:WHY_CAP]


def describe_exit(code: int | None) -> str:
    """`exit 0x80131623` for a dead worker (Windows codes are unsigned 32-bit), else `running`."""
    if code is None:
        return "running"
    return f"exit 0x{code & 0xFFFFFFFF:08X}"


class StderrTail:
    """Keeps the last bytes a child wrote to stderr, so a dead worker can say why (bounded)."""

    def __init__(self, stream: Any, cap: int = 512) -> None:
        """Drain `stream` in a daemon thread; at most `cap` bytes are kept."""
        self.cap, self.buf = cap, b""
        self._lock = threading.Lock()
        threading.Thread(target=self._drain, args=(stream,), daemon=True).start()

    def _drain(self, stream: Any) -> None:
        try:
            while chunk := stream.read(256):
                with self._lock:
                    self.buf = (self.buf + chunk)[-self.cap :]
        except (OSError, ValueError):
            pass

    def last_line(self) -> str:
        """The last non-empty stderr line, printable only."""
        with self._lock:
            text = self.buf.decode("utf-8", "replace")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        return "".join(ch for ch in lines[-1] if ch.isprintable()) if lines else ""


class Proc(Protocol):
    """What the client needs of a child process (`subprocess.Popen` fits)."""

    stdin: Any
    stdout: Any

    def kill(self) -> None:
        """Kill it now."""

    def wait(self, timeout: float | None = None) -> Any:
        """Reap it."""

    def why(self) -> str:
        """Optional: why it is dead (exit code, last stderr line)."""


class WorkerClient:
    """One request at a time; the child is (re)spawned lazily by `spawn`."""

    def __init__(
        self,
        spawn: Callable[[], Proc],
        max_reply: int = MAX_REPLY,
        timeout_s: float = WORKER_TIMEOUT_S,
    ) -> None:
        """`spawn` starts a worker (on Windows: Low-IL, no inherited handles)."""
        self.spawn, self.max_reply, self.timeout_s = spawn, max_reply, timeout_s
        self.proc: Proc | None = None
        self.lock = threading.Lock()

    def close(self) -> None:
        """Kill the child, if any."""
        with self.lock:
            self._kill()

    def _kill(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                proc.kill()
                proc.wait(2)
            except Exception:  # noqa: BLE001, S110 - already dying; nothing left to do
                pass

    def call(self, req: dict[str, Any], timeout_s: float | None = None) -> dict[str, Any]:
        """Send `req`, return the reply object; abuse raises `WorkerError` and kills the child."""
        with self.lock:
            try:
                return self._call(req, self.timeout_s if timeout_s is None else timeout_s)
            except WorkerError:
                self._kill()
                raise

    def _call(self, req: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        if self.proc is None:
            try:
                self.proc = self.spawn()
            except Exception as exc:
                raise WorkerError("worker_gone", f"spawn: {type(exc).__name__}: {exc}") from exc
        proc = self.proc
        try:
            proc.stdin.write((json.dumps(req) + "\n").encode())
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise WorkerError("worker_gone", _why(proc)) from exc
        box: queue.Queue[bytes | BaseException] = queue.Queue(1)

        def read() -> None:
            try:
                box.put(proc.stdout.readline(self.max_reply + 1))
            except BaseException as exc:  # noqa: BLE001 - handed to the caller
                box.put(exc)

        threading.Thread(target=read, daemon=True).start()
        try:
            line = box.get(timeout=timeout_s)
        except queue.Empty as exc:
            raise WorkerError("timeout") from exc
        if isinstance(line, BaseException) or not line:
            raise WorkerError("worker_gone", _why(proc))
        if len(line) > self.max_reply:
            raise WorkerError("too_big")
        try:
            rep = json.loads(line)
        except (ValueError, RecursionError) as exc:  # deep nesting is a RecursionError
            raise WorkerError("bad_reply") from exc
        if not isinstance(rep, dict):
            raise WorkerError("bad_reply")
        return rep


def _why(proc: Any) -> str:
    """The child's own account of its death, when it keeps one."""
    why = getattr(proc, "why", None)
    return str(why()) if why is not None else ""
