"""The leg of a call into a desktop session on another computer.

See docs/CALLS-BRIDGE.md, "A call into a session". One ssh per call forwards one unix socket: the
media child speaks to the far call service as it does to the audio service here. Nothing listens on
the other computer's network, and nothing is started there: its service runs already, or the call is
refused. Which computer and which socket is only in the profile FILE, KEY: the page names an entry,
never a place.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import os
import re
import signal
import struct
import subprocess
import tempfile
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

KEY = "CCT_PLUGIN_CALLS_INTO"
_NAME = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}"  # a session's or an ssh host's name, never an option
_ENTRY = re.compile(rf"({_NAME})=({_NAME}):(/[A-Za-z0-9_./-]{{1,99}})")
LEG_S = 6.0  # from the start of ssh to the far service's hello
HELLO = "cct-call-into 1"  # the first record of the far service, before it looks at anything
OPTIONS = {  # all of them here: the human's own ssh config applies too
    "BatchMode": "yes",
    "StrictHostKeyChecking": "yes",
    "ConnectTimeout": "4",
    "ExitOnForwardFailure": "yes",
    "ServerAliveInterval": "2",  # with the next one: a frozen computer ends the call in about 6 s
    "ServerAliveCountMax": "3",
    "ForwardAgent": "no",
    "ForwardX11": "no",
    "PermitLocalCommand": "no",
    "ControlMaster": "no",  # over a shared connection the forward would outlive the hang-up
    "ControlPath": "none",
    "StreamLocalBindMask": "0177",
}
AWAY = (
    "the computer is not answering: it is off, frozen or offline, or it refused the connection."
    " Nothing was started there"
)
SILENT = "the computer answers, but its call service does not. Nothing was started there"
LOST = "the computer stopped answering"
MAYBE = "the app's call may still be on there"


class DownError(Exception):
    """Why there is no leg."""


def listed(profile: str) -> dict[str, tuple[str, str]]:
    """{session: (ssh host, socket there)} of KEY in the file `profile`. ValueError: not usable."""
    text = ""
    try:
        with open(profile, encoding="utf-8") as f:
            for ln in f:
                m = re.match(rf"\s*(?:export\s+)?{KEY}=(.*)$", ln)
                if m:
                    text = m[1].strip().strip("\"'")
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise ValueError(f"{KEY} cannot be read: {e.strerror}") from None
    out: dict[str, tuple[str, str]] = {}
    for part in filter(None, (p.strip() for p in text.split(","))):
        m = _ENTRY.fullmatch(part)
        if not m or ".." in m[3].split("/") or m[1] in out:
            raise ValueError(
                f"{KEY} is not usable: it needs session=host:/path/of/the.sock, comma separated,"
                " each session once"
            )
        out[m[1]] = (m[2], m[3])
    return out


def there(path: str) -> bool:
    """Whether the file is there. One that cannot be looked at counts: it is a kill switch."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def argv(host: str, local: str, far: str) -> list[str]:
    """The one ssh of a call."""
    options = [word for key, value in OPTIONS.items() for word in ("-o", f"{key}={value}")]
    return ["ssh", "-N", "-T", "-n", *options, "-L", f"{local}:{far}", "--", host]


def _die_with(parent: int, libc: Any) -> Callable[[], None]:
    """In the new process: it ends with the media child, also when that is killed."""

    def pre() -> None:
        libc.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
        if os.getppid() != parent:  # it was gone before
            os._exit(1)

    return pre


class Leg:
    """One ssh with one forwarded socket, for one call."""

    def __init__(self, host: str, far: str) -> None:
        """`far`: the call service's socket on `host`."""
        self.host, self.far, self.local = host, far, ""
        self.proc: subprocess.Popen[bytes] | None = None
        self.folder = ""
        self.through = False

    async def open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Both directions of the far service, after its hello. DownError: why not."""
        self.folder = tempfile.mkdtemp(prefix="cct-call-leg-")  # 0700
        self.local = os.path.join(self.folder, "s")
        try:
            self.proc = proc = self._ssh()
        except OSError as e:
            raise DownError(f"ssh cannot run on this computer: {e.strerror}") from None
        try:
            return await asyncio.wait_for(self._hello(proc), LEG_S)
        except asyncio.TimeoutError:
            raise DownError(SILENT if self.through else AWAY) from None

    def _ssh(self) -> subprocess.Popen[bytes]:
        return subprocess.Popen(  # an argv vector, never a shell
            argv(self.host, self.local, self.far),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            preexec_fn=_die_with(os.getpid(), ctypes.CDLL(None)),  # noqa: PLW1509  takes no lock
        )

    async def _hello(
        self, proc: subprocess.Popen[bytes]
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        while True:
            if proc.poll() is not None:
                raise DownError(AWAY)
            try:
                reader, writer = await asyncio.open_unix_connection(self.local)
                break
            except OSError:  # ssh makes the socket once it is let in
                await asyncio.sleep(0.02)
        self.through = True  # ssh is: it does not say when nobody listens at the far end
        os.unlink(self.local)  # one connection, and nobody else's
        word = None
        with contextlib.suppress(asyncio.IncompleteReadError, OSError, ValueError):
            kind, size = struct.unpack(">cH", await reader.readexactly(3))
            data = await reader.readexactly(size)
            word = json.loads(data) if kind == b"J" else None
        if word != {"hello": HELLO}:
            writer.close()
            raise DownError(SILENT)
        return reader, writer

    def close(self) -> None:
        """End ssh, by its own handle. It may be called at any time, and again."""
        if self.proc:
            self.proc.kill()
            self.proc.wait()
        if self.folder:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.local)
            os.rmdir(self.folder)
            self.folder = ""
