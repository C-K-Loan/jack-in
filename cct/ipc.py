"""IPC transport — deliver a send through the engine's own inbound socket, never its pane.

Claude Code >= 2.1.224 binds a Unix socket per interactive session
(`/tmp/cc-socks[-<uid>]/<pid>.sock`; documented at
https://code.claude.com/docs/en/cross-session-messaging) and reads what arrives on it BETWEEN
TOOL CALLS, or starts a turn with it when idle. The wire format is one JSON line, the same
shape as stream-json input: `{"type":"user","message":{"role":"user","content":"..."}}`. An
auth line is optional on macOS/Linux (required on native Windows, which cct does not host).

WHY THIS EXISTS. Every delivery cct made until now was KEYSTROKES into a pane a human may be
typing in, and the whole HTY/R2 apparatus (draft sensing, verify-before-enter, the contested
rc 6, the C-u residue rules) is the cost of that. A message written to the socket never meets
the input box: a parked human draft is untouched, a mid-turn target queues it itself, and the
engine records it in its transcript exactly as it records a typed one -- which is why the
verification half of `send()` (payload_ran / queue_events) needs no change at all. Measured
live on 2.1.317 (2026-11-03): one user line, no token, into a pane with a prompt; the pane
showed "Another Claude session sent a message:", the transcript gained a `type:"user"`
record (`isMeta`, `userType:"external"`, `turnOrigin:"peer"`) preceded by a `queue-operation`
enqueue whose `content` is the bare text, and the turn ran.

WHAT IT DOES NOT CHANGE. The attribution prefix (`[from <sender>@<host>] `) still rides in
the content; the bus row still carries the raw message; confirmation is still the transcript.
The socket sends nothing back, so there is no ack to read -- delivery is CONFIRMED the same
way a typed one is. A session launched with `--dangerously-skip-permissions` HOLDS a peer
message for the human unless its settings carry `"crossSessionInbound": "accept"` (the
sender does not attest a permission mode on this path); a yolo spawn therefore needs that
setting, which is the operator's call per account, not something cct writes silently.

SELECTION (`CCT_SEND_TRANSPORT`): `auto` (default) takes the socket when the engine declares
`ipc_socket` AND the target's pane exposes one, else the control/scrape keystroke path exactly
as before; `ipc` REQUIRES the socket and refuses rc 3 without it; `control` / `scrape` never
use it. `CCT_IPC_SOCK_DIR` overrides the socket directory (the test sandbox).
"""

from __future__ import annotations

import json
import os
import socket
import stat
import time
from typing import TYPE_CHECKING

from .errors import CctError, failed

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .config import Config
    from .engines import Engine
    from .resolve import World

__all__ = ["deliver", "socket_dir", "socket_for", "wait_for_socket", "wanted"]

CONNECT_TIMEOUT = 5.0


def socket_dirs(cfg: Config) -> list[str]:
    """Every directory this uid's engines may bind their sockets in, most likely first.

    The override alone when set (the test sandbox). Otherwise claude's own layouts, which differ
    by environment and were measured 2026-11-04: `$XDG_RUNTIME_DIR/cc-socks` on a desktop session
    (the fleet's shape), `/tmp/cc-socks-<uid>` and plain `/tmp/cc-socks` (root, and a process
    without XDG_RUNTIME_DIR). Looking in one of them only made the transport silently inert.
    """
    override = cfg.env.get("CCT_IPC_SOCK_DIR")
    if override:
        return [override]
    uid = os.getuid()
    out: list[str] = []
    xdg = cfg.env.get("XDG_RUNTIME_DIR")
    if xdg:
        out.append(os.path.join(xdg, "cc-socks"))
    if uid != 0:
        out.append(f"/tmp/cc-socks-{uid}")  # noqa: S108 — claude's path
    out.append("/tmp/cc-socks")  # noqa: S108 — claude's path
    return out


def socket_dir(cfg: Config) -> str:
    """The first of `socket_dirs` — the one a fresh engine is expected to bind in."""
    return socket_dirs(cfg)[0]


def wanted(cfg: Config, engine: Engine, transport: str | None) -> str:
    """'' (never), 'auto' (take it if present) or 'require' — from the transport knob."""
    t = transport or cfg.send_transport or "auto"
    if t == "ipc":
        return "require"
    if t == "auto" and engine.ipc_socket:
        return "auto"
    return ""


def socket_for(cfg: Config, world: World, name: str, extra_roots: Iterable[int] = ()) -> str | None:
    """The live socket of the engine running in `name`'s pane, or None.

    The engine may be the pane's own process or a child of it (tmux runs the launch line
    through a shell), so every pid under the pane is a candidate; the pane pid is tried
    first. A path counts only if it IS a socket -- a stale file left by a dead engine must
    not be "found", because connect() would fail later with a less useful message. A socket
    owned by ANOTHER uid is skipped too (message bodies must never go to someone else's listener).

    `extra_roots` (#112 PR-3): more trees to walk. A pty-host engine is the HOLDER's child, and
    after a tier-1 respawn the holder is reparented out from under the pane, so the pen's
    recorded engine pid is passed as a root (ptyhost.extra_roots) or its socket is never found.
    """
    from . import codexid
    from .tmuxctl import pane_target

    try:
        r = world.tmux.run("list-panes", "-t", pane_target(name), "-F", "#{pane_pid}")
    except CctError:
        return None
    lines = (r.stdout or "").strip().splitlines() if r.returncode == 0 else []
    try:
        pane = int(lines[0]) if lines else 0
    except ValueError:
        return None
    if not pane:
        return None
    pids = codexid._descendants(pane) or {pane}  # noqa: SLF001 — the one pane→pids reader
    for root in extra_roots:
        pids = pids | (codexid._descendants(root) or {root})  # noqa: SLF001
    dirs = socket_dirs(cfg)
    for pid in sorted(pids, key=lambda p: (p != pane, p)):
        for d in dirs:
            path = os.path.join(d, f"{pid}.sock")
            try:
                st = os.stat(path)
            except OSError:
                continue
            # OURS and a socket: /tmp/cc-socks is world-writable, so another local user could
            # pre-create <pid>.sock and receive every message body typed to it.
            if stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid():
                return path
    return None


def deliver(path: str, text: str) -> None:
    """Write ONE user line to the engine's socket. Raises failed (rc 3) if nothing could be sent.

    rc 3 is right here and only here: a refused connect or a write error means the engine
    never saw a byte, so "nothing delivered, retry" is the truth. Past `sendall` the line is in
    the engine's hands and the caller's verification takes over, exactly as after an Enter.
    """
    line = json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(CONNECT_TIMEOUT)
    try:
        s.connect(path)
        from . import netoutbox  # lazy: outbox/transcripts are heavy and a connect-only need

        netoutbox.typing_started()  # connected: the next write is the payload
        s.sendall(line.encode("utf-8"))
    except OSError as e:
        raise failed(
            f"cct send: ipc transport could not reach the target's socket ({path}: {e}) — "
            f"nothing delivered; the engine may have exited or the socket may be stale"
        ) from None
    finally:
        s.close()


def wait_for_socket(
    cfg: Config, world: World, name: str, timeout: float, extra_roots: Iterable[int] = ()
) -> str | None:
    """`socket_for`, re-asked until the socket appears or `timeout` passes.

    For a target whose pane is ALREADY PROVEN READY (the caller ran the settle wait): a booted
    engine's socket exists, or will within a moment, so a short bound is enough and a long one
    would only delay the keystroke fallback for an engine that binds nothing. Never a
    substitute for the ready wait itself (REV-03).
    """
    deadline = time.monotonic() + timeout
    while True:
        path = socket_for(cfg, world, name, extra_roots)
        if path or time.monotonic() >= deadline:
            return path
        time.sleep(0.1)
