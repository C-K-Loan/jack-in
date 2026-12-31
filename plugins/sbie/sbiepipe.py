r"""boxd's named pipe server `\\.\pipe\<name>` (design 12.1, slice W1), testable on Linux.

The transport is SSH -> rpc.exe (ForceCommand, local user `boxrpc`) -> THIS pipe -> `Boxd.handle`.
The loop and every decision live here against the `PipeOps` interface; the Win32 calls behind it
are `sbiewin.WinPipeOps`. What this module enforces:
  * the pipe is created with a protected DACL (`dacl_sddl`: GENERIC_ALL to boxrpc + the desk user
    only; NO deny for network logons: a local ssh session token carries NETWORK, 12.11) and
    PIPE_REJECT_REMOTE_CLIENTS (the ops layer's job; `PipeOps.create`), boxed processes are
    kept out by ClosedIpcPath and the `boxed_client` refusal below;
  * anti-squatting, boxd's side: the FIRST instance is created with FILE_FLAG_FIRST_PIPE_INSTANCE
    as the very first thing boxd does (it is also the single-instance lock: a taken name, whether
    ACCESS_DENIED or PIPE_BUSY 231, is `PipeTaken`), and boxd refuses to start when its own pid is
    inside a box;
  * a client whose pid the driver puts in ANY box is refused (`not_allowed`): a boxed process
    must never drive boxd, even if a DACL or ClosedIpcPath were mis-set;
  * one request line (<= 4096 bytes) in, one reply line out, then the instance is closed.
The anti-squatting check on the client side (server pid not boxed, pipe owned by the user's SID) is
in rpc.ps1; it never reads the interpreter's image path (boxrpc cannot).
"""

from __future__ import annotations

import json
import threading
from typing import TYPE_CHECKING, Any, Protocol

from . import sbienames
from .sbiebox import SbieError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .sbiebox import Boxd, SbieApi

__all__ = [
    "MAX_INSTANCES",
    "MAX_LINE",
    "PipeOps",
    "PipeTaken",
    "create_failure",
    "dacl_sddl",
    "pipe_name",
    "serve",
    "serve_one",
]

MAX_LINE = 4096
# the pipe's nMaxInstances AND the most serving threads: bounded, so a flood of connections can
# never open more than this many handles. 3 = one long install plus two for status/procs/kill.
MAX_INSTANCES = 3
WAKE_EVERY_S = 0.5  # while stopping: how often idle instances are woken until all loops ended
ERROR_ACCESS_DENIED = 5  # a squatter's pipe under another owner
ERROR_PIPE_BUSY = 231  # nMaxInstances=1 and boxd already holds the only instance


class PipeTaken(RuntimeError):  # noqa: N818 - a refusal state, not an "error" name
    """The pipe name already has a server: a squatter (or a second boxd) won the race."""


class PipeOps(Protocol):
    """The Win32 side of the pipe; `sbiewin.WinPipeOps` is the real one, tests use a fake."""

    def create(self, *, first: bool) -> Any:
        """A new server instance: protected DACL, PIPE_REJECT_REMOTE_CLIENTS, byte mode.

        `first=True` adds FILE_FLAG_FIRST_PIPE_INSTANCE and raises `PipeTaken`.
        """

    def wake(self) -> None:
        """Connect once and hang up, so an `accept` blocked on the pipe returns (clean stop)."""

    def accept(self, handle: Any) -> None:
        """Block until a client connects to `handle`."""

    def client_pid(self, handle: Any) -> int:
        """GetNamedPipeClientProcessId."""

    def read_line(self, handle: Any, limit: int) -> bytes | None:
        """One line without the newline; None when longer than `limit` or the client left."""

    def write(self, handle: Any, data: bytes) -> None:
        """Write the reply and flush."""

    def close(self, handle: Any) -> None:
        """Disconnect and close the instance."""


def create_failure(name: str, err: int, *, first: bool) -> Exception:
    """What a failed CreateNamedPipeW(`err`) means: a taken name (first) or I/O."""
    if first and err in (ERROR_ACCESS_DENIED, ERROR_PIPE_BUSY):
        return PipeTaken(name)
    return OSError(err, "CreateNamedPipeW")


def pipe_name() -> str:
    """The full name of boxd's pipe."""
    return "\\\\.\\pipe\\" + sbienames.load().pipe


def dacl_sddl(sids: Sequence[str]) -> str:
    """The pipe's SDDL: protected, GENERIC_ALL to exactly `sids` and nobody else.

    `sids` are boxrpc and the desk user. No deny ACE: the NETWORK one also hit local ssh tokens.
    Remote clients are refused by PIPE_REJECT_REMOTE_CLIENTS. A malformed SID is a bug.
    """
    if not sids:
        raise ValueError("a pipe DACL needs at least one allowed SID")
    for sid in sids:
        if not sid.startswith("S-1-") or not all(c.isdigit() or c == "-" for c in sid[2:]):
            raise ValueError(f"not a SID: {sid[:40]!r}")
    allow = "".join(f"(A;;GA;;;{sid})" for sid in sids)
    return f"D:P{allow}"


def _reply(rep: dict[str, Any]) -> bytes:
    return (json.dumps(rep, sort_keys=True) + "\n").encode()


def serve_one(
    ops: PipeOps,
    handle: Any,
    boxd: Boxd,
    api: SbieApi,
    audit: Callable[[dict[str, Any]], None],
) -> None:
    """Serve ONE already-connected client; never raises for anything the client does."""
    pid = ops.client_pid(handle)
    try:
        boxed = api.box_of(pid) is not None
    except SbieError as exc:  # cannot attribute the client: refuse, with a reason
        audit({"verb": "?", "ok": False, "error": "sbie_failed", "reason": str(exc)[:80]})
        ops.write(handle, _reply({"ok": False, "error": "sbie_failed"}))
        return
    if boxed:
        audit({"verb": "?", "ok": False, "error": "not_allowed", "reason": "boxed_client"})
        ops.write(handle, _reply({"ok": False, "error": "not_allowed"}))
        return
    line = ops.read_line(handle, MAX_LINE)
    if line is None:
        audit({"verb": "?", "ok": False, "error": "bad_request", "reason": "line"})
        ops.write(handle, _reply({"ok": False, "error": "bad_request", "detail": "line"}))
        return
    ops.write(handle, boxd.handle(line.decode("utf-8", "replace")).encode() + b"\n")


def _loop(
    ops: PipeOps,
    handle: Any,
    boxd: Boxd,
    api: SbieApi,
    audit: Callable[[dict[str, Any]], None],
    stop: Callable[[], bool],
) -> None:
    """One instance's accept loop: accept, serve one client, close, make the next instance."""
    while not stop():
        try:
            ops.accept(handle)
            if not stop():
                serve_one(ops, handle, boxd, api, audit)
        except Exception as exc:  # noqa: BLE001 - one bad client or verb never ends the accept loop
            audit({"verb": "?", "ok": False, "error": "rpc_failed", "reason": type(exc).__name__})
        finally:
            ops.close(handle)
        handle = ops.create(first=False)
    ops.close(handle)


def serve(
    ops: PipeOps,
    boxd: Boxd,
    api: SbieApi,
    audit: Callable[[dict[str, Any]], None],
    stop: Callable[[], bool],
    own_pid: int,
    handle: Any = None,
    instances: int = 1,
) -> None:
    """Run until `stop()`; the first instance must be ours, and boxd itself must not be boxed.

    `handle` = the first instance when the caller already took it (the single-instance lock);
    without one `serve` creates it. `stop()` is checked before every accept and right after it,
    so a stop request wakes the idle loop without running a verb: the verb in flight finishes.

    `instances` > 1 serves that many clients at once (at most `MAX_INSTANCES`, the pipe's
    nMaxInstances): one thread per instance, each an independent accept loop with the SAME
    per-client checks (`serve_one`: boxed-client refusal, one 4096-byte line). An install holds
    its instance for up to an hour; the others keep answering (`Boxd` decides which verbs).
    """
    if not 1 <= instances <= MAX_INSTANCES:
        raise ValueError(f"instances must be 1..{MAX_INSTANCES}")
    if api.box_of(own_pid) is not None:
        if handle is not None:
            ops.close(handle)
        raise PipeTaken("boxd runs inside a box: refusing to serve")
    if handle is None:
        handle = ops.create(first=True)
    if instances == 1:
        _loop(ops, handle, boxd, api, audit, stop)
        return
    _serve_pool(ops, handle, boxd, api, audit, stop, instances)


def _serve_pool(
    ops: PipeOps,
    handle: Any,
    boxd: Boxd,
    api: SbieApi,
    audit: Callable[[dict[str, Any]], None],
    stop: Callable[[], bool],
    instances: int,
) -> None:
    """`instances` accept loops in threads; returns when every loop ended (after a stop)."""
    failed: list[Exception] = []

    def run(first: Any) -> None:
        try:
            _loop(
                ops, first if first is not None else ops.create(first=False), boxd, api, audit, stop
            )
        except Exception as exc:  # noqa: BLE001 - this instance is lost; the others keep serving
            failed.append(exc)
            audit(
                {"verb": "?", "ok": False, "error": "pipe_instance", "reason": type(exc).__name__}
            )

    threads = [
        threading.Thread(target=run, args=(h,), name=f"boxd-pipe-{i}", daemon=True)
        for i, h in enumerate([handle, *[None] * (instances - 1)])
    ]
    for th in threads:
        th.start()
    while any(th.is_alive() for th in threads):
        if stop():
            ops.wake()  # an idle instance blocked in accept returns; a busy one finishes its verb
        threads[0].join(WAKE_EVERY_S)
        for th in threads[1:]:
            th.join(0)
    if failed and not stop():
        raise failed[0]  # every instance died before a stop was asked: do not exit quietly
