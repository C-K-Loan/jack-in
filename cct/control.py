"""tmux control-mode (-C) client for cct send (feature 13). Imported only by messaging.py.

ControlChannel(cfg, name) runs `tmux [-L cfg.tmux_socket] -C attach-session -t =<name>` (exact
name, never a prefix) with cfg.child_env(), stderr to /dev/null and start_new_session, then waits
up to 3.0s for the attach greeting (%begin or %end). pump(timeout): timeout 0 is at most one read of
up to 64 KiB; a timeout > 0 keeps reading while select finds data within the time left (zero once
past the deadline), so the deadline bounds the wait for the next chunk, not the total read, and a
busy pane can hold it past the deadline. Lines decode as UTF-8 with replacement; %output payloads
are unescaped (three-digit octal, doubled backslash) into .output, other lines go to ._meta.
close() sends detach-client and waits 2s, kills the client if that fails or stalls, swallows
OSError. kill() is the CCT_TEST_CONTROL_DIE hook. alive() has no caller in cct/, and .output
accumulates for the channel's lifetime with no production reader (tests read both).
ControlError on: Popen OSError, no greeting, select failure, EOF. messaging.make_observer then
uses the scrape observer (transport "control" fails the send instead), and a death mid-send
finishes on scrape with the same exactly-once invariant (SND-21).
One client per operation (open, use, close): no daemon, nothing on disk.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import re
import select
import signal
import subprocess
import sys
import time
from typing import TYPE_CHECKING

from . import tmuxscope
from .tmuxctl import sess_target

if TYPE_CHECKING:
    from .config import Config

__all__ = ["ControlChannel", "ControlError"]

_ESCAPE = re.compile(r"\\([0-7]{3}|\\)")


def _unescape(s: str) -> str:
    """%output data uses octal escapes for non-printables + doubled backslash."""
    return _ESCAPE.sub(lambda m: "\\" if m.group(1) == "\\" else chr(int(m.group(1), 8)), s)


_PR_SET_PDEATHSIG = 1  # <linux/prctl.h>


def _die_with_parent() -> None:
    """Child-side, between fork and exec: ask the kernel to SIGKILL us when the sender dies.

    M23 D13a: a sender killed mid-send (~1.6 s in, 4/4) left its `tmux -C` client at ppid 1 for
    good. The client only ends when it sees stdin EOF, and it does not always look (it was still
    attaching under load); the kernel's parent-death signal does not depend on it. Linux only
    (macOS has no equivalent: the stdin-EOF end remains there). A parent that died before the
    prctl took effect never signals, so that race ends the child here.
    """
    if not sys.platform.startswith("linux"):  # pragma: no cover  # platform-exclusive
        return
    parent = os.getppid()
    ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_PDEATHSIG, int(signal.SIGKILL))
    if os.getppid() != parent:
        os._exit(1)


class ControlError(Exception):
    """Control channel unavailable or died — caller degrades to scrape."""


# GRW: .output and ._meta accumulated for the channel's lifetime with no production reader
# (pump(0) is a liveness probe; the pane is read through capture-pane). A busy pane pushes
# megabytes through a long send, so both keep only a bounded tail.
_KEEP = 1 << 16


class ControlChannel:
    """One control-mode client attached to one session."""

    def __init__(self, cfg: Config, name: str) -> None:
        """Attach a control-mode client and wait for the greeting.

        attach-session AUTO-STARTS a server when the socket has none: a mid-send server
        death would otherwise strand a sessionless, non-NNP server that later spawns reuse
        while it silently writes utmp/wtmp pane logins again (review #1354 r1). So the key
        on means this client runs under the same setpriv --no-new-privs prefix as a spawn.
        """
        argv = [*tmuxscope.no_new_privs_prefix(cfg), cfg.tmux_bin]
        if cfg.tmux_socket:
            argv += ["-L", cfg.tmux_socket]
        argv += ["-C", "attach-session", "-t", sess_target(name)]
        try:
            self.proc: subprocess.Popen[bytes] = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=cfg.child_env(),
                start_new_session=True,
                preexec_fn=_die_with_parent,  # noqa: PLW1509 — one short syscall, no threads here
            )
        except OSError as e:
            raise ControlError(f"cannot start control client: {e}") from None
        assert self.proc.stdin is not None  # noqa: S101 — created with PIPE, never None (mypy narrowing)
        assert self.proc.stdout is not None  # noqa: S101 — created with PIPE, never None (mypy narrowing)
        self._stdin = self.proc.stdin
        self._stdout = self.proc.stdout
        self.fd = self._stdout.fileno()
        self._raw = b""
        self.output = ""  # decoded %output stream, in arrival order
        self._meta = ""  # non-%output control lines (%begin/%end/…)
        if not self._wait_greeting(3.0):
            self.close()
            raise ControlError("no control-mode greeting (tmux without -C?)")

    def _wait_greeting(self, timeout: float) -> bool:
        """Return True once the attach greeting (%begin/%end) has arrived."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                # M19 #3: wake the instant the greeting is readable. `pump(0.1)` kept draining to
                # its deadline, so every attach cost a flat 100 ms however fast tmux answered.
                select.select([self.fd], [], [], min(0.1, max(0.0, deadline - time.monotonic())))
                self.pump(0)
            except (OSError, ValueError):
                return False
            except ControlError:
                return False
            if "%end" in self._meta:
                # The block closed cleanly: that is the greeting. `%begin` alone is not one: a
                # refused attach answers `%begin .. %error` and then EOFs (-> ControlError).
                return True
        return False

    def alive(self) -> bool:
        """True while the control client process is still running."""
        return self.proc.poll() is None

    def pump(self, timeout: float = 0.0) -> None:
        """Drain what the server pushed; ControlError on EOF or select failure (SND-21)."""
        deadline = time.monotonic() + timeout
        while True:
            wait = max(0.0, deadline - time.monotonic())
            try:
                r, _, _ = select.select([self.fd], [], [], wait)
            except (OSError, ValueError):
                raise ControlError("control channel select failed") from None
            if not r:
                return
            chunk = os.read(self.fd, 65536)
            if chunk == b"":
                raise ControlError("control channel EOF")
            self._raw += chunk
            while b"\n" in self._raw:
                line, self._raw = self._raw.split(b"\n", 1)
                self._handle(line.decode("utf-8", "replace"))
            if timeout == 0:
                return

    def _handle(self, line: str) -> None:
        """Route one control line: %output payloads decode into the stream."""
        if line.startswith("%output "):
            # line shape: %output %<pane-id> then the escaped data
            parts = line.split(" ", 2)
            if len(parts) == 3:
                self.output = (self.output + _unescape(parts[2]))[-_KEEP:]
        else:
            self._meta = (self._meta + line + "\n")[-_KEEP:]

    def kill(self) -> None:
        """Simulate the channel dying mid-send (test hook CCT_TEST_CONTROL_DIE)."""
        with contextlib.suppress(OSError):
            self.proc.kill()

    def close(self) -> None:
        """Detach the client cleanly, killing it if detach stalls."""
        try:
            if self.proc.poll() is None:
                self._stdin.write(b"detach-client\n")
                self._stdin.flush()
                self.proc.wait(timeout=2)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            self.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                self.proc.wait(timeout=2)  # GRW: a killed client is reaped, never a zombie
        try:
            self._stdout.close()
            self._stdin.close()
        except OSError:
            pass
