# ruff: noqa: INP001
"""Flipper Zero RPC engine for the cell image (DEVICES-PLUGIN; used by cct-flipper).

Wire protocol, as the official flipperzero_protobuf_py client implements it (and
Giscardo1/flipper-screen hand-encodes): the CDC port speaks an ascii CLI until
`start_rpc_session` is entered; from then on the stream is frames of varint(len) + a
protobuf `Main` message -- NOT a u32+padding header. This module implements the framing
itself (pure, stdlib) and leaves the protobuf encode/decode to the ENGINE seam:

* `Engine` -- the interface: `call(method, args) -> Any`, `open()/close()`.
* `FlipperEngine` -- the adapter over the OFFICIAL `flipperzero_protobuf` package (the
  cell image gets it from the `flipper` tools row: pyserial + protobuf +
  flipperzero-protobuf). The method map is the single place a firmware-induced name
  drift gets fixed at live bring-up; the repo's tests never import it (no dependency).
* `FakeEngine` -- the test engine (plugins/devices tests and test/test_devices_cell.py).

The transmit filter (FLIPPER.md rule 2, decision e) is here so every caller shares it:
unless the grant says transmit=full, only the eight calls in METHODS run (status, storage,
screen). An app start, GPIO output, GUI button injection and every call nobody listed are
refused: an allowlist, because app names and RPC names change with the firmware.

The mode is read from the environment of the container's first process, not from the caller's.
Podman fixed that one when the container was made, and cct-enter lets `transmit=full` into it
only when the root-owned grant marker says so. Unreadable or absent means filtered.

HONESTY (r1-5): this filter is ADVISORY, not a security boundary — it runs INSIDE the
cell, this file ships with the image, pyserial ships with the image, and the device node
is rw for the cell's uid, so ANY code in the cell can talk raw RPC to the port and none
of this can stop it. The real boundaries are on the HOST: hid-lockdown (USBGuard blocks
the HID classes from ever binding) and FLIPPER.md rule 2 as the human's policy. True
transmit blocking would need a host-side RPC proxy that parses the frames — out of scope
here, on the roadmap.
"""

from __future__ import annotations

import os
import sys
from typing import Any

__all__ = [
    "METHODS",
    "FakeEngine",
    "FlipperEngine",
    "frame",
    "read_frame",
    "refused",
    "transmit_mode",
]

# {command name: client method}: everything a filtered cell may call, and the ONE place a
# firmware or client update can drift. The names come from flipperzero_protobuf_py's FlipperProto;
# live bring-up verifies them and fixes them here, never in the CLI.
METHODS = {
    "ping": "rpc_system_ping",
    "device_info": "rpc_device_info",
    "storage_list": "rpc_storage_list",
    "storage_info": "rpc_storage_info",
    "storage_stat": "rpc_storage_stat",
    "storage_read": "rpc_storage_read",
    "storage_write": "rpc_storage_write",
    "gui_screen_frame": "rpc_gui_screen_frame",
}
INIT_ENVIRON = "/proc/1/environ"


def transmit_mode() -> str:
    """`full` only when the container was made with CCT_DEVICES_TRANSMIT=full, else filtered."""
    try:
        with open(INIT_ENVIRON, "rb") as fh:
            env = fh.read().split(b"\0")
    except OSError:
        return "filtered"
    return "full" if b"CCT_DEVICES_TRANSMIT=full" in env else "filtered"


def refused(method: str) -> str | None:
    """Why this RPC call is refused under the filtered mode (None when it may run)."""
    if method in METHODS or method in METHODS.values() or transmit_mode() == "full":
        return None
    return (
        f"RPC {method!r} is not one of the calls a filtered cell may make ({', '.join(METHODS)})."
        " Anything else can transmit or drive the device (FLIPPER.md rule 2: every transmit needs"
        " the human's one-action OK). The grant must say transmit=full (human only) to allow it."
    )


def frame(payload: bytes) -> bytes:
    """One RPC frame: varint(size) + payload (the official client's framing)."""
    n = len(payload)
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out) + payload


def read_frame(stream: Any) -> bytes | None:
    """Read one RPC frame's payload from `stream` (`.read(n) -> bytes`); None on EOF."""
    size = shift = 0
    while True:
        b = stream.read(1)
        if not b:
            return None
        byte = b[0] if isinstance(b, bytes) else ord(b)
        size |= (byte & 0x7F) << shift
        if not byte & 0x80:
            break
        shift += 7
        if shift > 28:
            raise ValueError("a frame longer than 268MB is not a frame")
    if not size:
        return b""
    got = stream.read(size)
    if len(got) < size:
        raise ValueError(f"short frame: wanted {size} bytes, got {len(got)}")
    return got


class FakeEngine:
    """The test engine: records calls, answers from a script; no serial, no protobuf."""

    def __init__(self, answers: dict[str, Any] | None = None) -> None:
        """Record every call; answer `method` from `answers` (None by default)."""
        self.calls: list[tuple[str, list[str]]] = []
        self.answers = answers or {}

    def call(self, method: str, args: list[str]) -> Any:
        """One recorded call, answered from the script."""
        self.calls.append((method, list(args)))
        return self.answers.get(method)


class FlipperEngine:
    """The real engine over the official flipperzero_protobuf package."""

    def __init__(self, dev: str) -> None:
        """Open the official client on `dev` (clear refusal when the image lacks the tools row)."""
        try:
            from flipperzero_protobuf.flipper_proto import FlipperProto  # the official client
        except ImportError as e:
            raise SystemExit(
                "cct-flipper: the cell image does not carry the flipper tools row -- ask"
                " for `cct org set-isolation ... tools=flipper` and an image rebuild"
                f" (import failed: {e})"
            ) from e
        self._proto = FlipperProto(serial_port=dev)

    def call(self, method: str, args: list[str]) -> Any:
        """One RPC call, mapped through METHODS (the single live-verified fix point)."""
        if method == "app":  # `cli app <name> ...`: start an app RPC session
            if not args:
                raise SystemExit("cct-flipper: cli app needs an app name")
            fn = getattr(self._proto, "rpc_app_start", None)
            if fn is None:
                raise SystemExit("cct-flipper: this client has no rpc_app_start")
            return fn(args[0])
        name = method if method.startswith("rpc_") else METHODS.get(method)
        if name is None:
            raise SystemExit(f"cct-flipper: unknown RPC method {method!r}")
        fn = getattr(self._proto, name, None)
        if fn is None:
            raise SystemExit(f"cct-flipper: this firmware/client has no {name}")
        return fn(*args)


def _show(out: Any, json_out: bool) -> None:
    """Print one engine answer: JSON when asked, the plain value otherwise."""
    if json_out:
        import json

        try:
            print(json.dumps(out, default=str))
        except TypeError:
            print(json.dumps({"result": str(out)}))
    else:
        print(out)


def _usage() -> None:
    """The command surface, to stderr."""
    print("usage: cct-flipper [--dev P] [--json] status | battery | info |", file=sys.stderr)
    print("       cli <rpc-method> [args...] | cli app <name> [args...]", file=sys.stderr)
    print("       storage ls|info|stat <path> | storage get <remote> <local>", file=sys.stderr)
    print("       storage put <local> <remote> | screen", file=sys.stderr)


def _flags(argv: list[str]) -> tuple[str, bool, list[str]] | None:
    """Split --dev/--json off the command words; None (message printed) on a flag error."""
    dev = os.environ.get("CCT_FLIPPER_DEV", "/dev/cct/dev0")
    json_out, args = False, []
    it = iter(argv)
    for a in it:
        if a == "--dev":
            dev = next(it, "")
            if not dev:
                print("cct-flipper: --dev needs a path", file=sys.stderr)
                return None
        elif a == "--json":
            json_out = True
        else:
            args.append(a)
    if not dev:
        print("cct-flipper: no device path (--dev or CCT_FLIPPER_DEV)", file=sys.stderr)
        return None
    return dev, json_out, args


_STORAGE = {
    "ls": "storage_list",
    "stat": "storage_stat",
    "info": "storage_info",
    "get": "storage_read",
    "put": "storage_write",
}


def _resolve(args: list[str]) -> tuple[str, list[str]] | None:
    """The (method, method args) a command maps to; None (message printed) on a bad one."""
    cmd, rest = args[0], args[1:]
    if cmd == "cli":
        if not rest:
            print("cct-flipper: cli needs an RPC method name", file=sys.stderr)
            return None
        return rest[0], rest[1:]
    if cmd == "storage":
        method = _STORAGE.get(rest[0], "") if rest else ""
        if not method:
            print(f"cct-flipper: no storage verb {rest[:1]!r}", file=sys.stderr)
            return None
        return method, rest[1:]
    if cmd in ("status", "battery", "info", "screen"):
        return ("gui_screen_frame" if cmd == "screen" else "device_info"), []
    print(f"cct-flipper: unknown command {cmd!r}", file=sys.stderr)
    return None


def main(argv: list[str]) -> int:
    """`cct-flipper [--dev P] [--json] <cmd> [args...]` -- see the plugin README for them."""
    parsed = _flags(argv)
    if parsed is None:
        return 2
    dev, json_out, args = parsed
    if not args:
        _usage()
        return 2
    resolved = _resolve(args)
    if resolved is None:
        return 2
    method, margs = resolved
    why = refused(method)  # BEFORE the port opens: a refusal never touches the device
    if why:
        print(f"cct-flipper: REFUSED: {why}", file=sys.stderr)
        return 3
    _show(FlipperEngine(dev).call(method, margs), json_out)
    return 0
