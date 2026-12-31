"""The shared ssh connection master of one host: is it alive, and may it be closed?

ONE master per host serves every cct command, every open attach and the dashboard's polls. So a
call that ends rc 255 over it must not close it on suspicion: ssh also answers 255 when only THAT
call failed (the server refused one more session, the remote command itself exited 255), and
`ssh -O exit` on a live master ends every other session on it. `drop` asks `ssh -O check` first
and closes only a master that no longer answers.

Stdlib only and no import from the package: the dashboard, which imports nothing from cct, loads
this file by path (dash/sshmux.py), so both sides run the same rule.
"""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import time

__all__ = ["DROP_WAIT", "drop", "link_ok", "live"]

CONTROL_TIMEOUT = 2  # seconds one `-O check` / `-O exit` may take: it only talks to a local socket
DROP_WAIT = 1.0  # seconds a dropped master gets to remove its own socket


def live(sock: str) -> bool:
    """True iff something is listening on ``sock``; a refused (stale) socket file is removed."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(1.0)
        probe.connect(sock)
    except ConnectionRefusedError:
        with contextlib.suppress(OSError):
            os.unlink(sock)
        return False
    except OSError:
        return False
    else:
        return True
    finally:
        probe.close()


def _control(ssh: list[str], host: str, sock: str, verb: str, env: dict[str, str] | None) -> bool:
    """Run `ssh -O <verb>` against the master on ``sock``; True when it answered rc 0."""
    argv = [*ssh, "-oBatchMode=yes", f"-oControlPath={sock}", "-O", verb, host]
    try:
        r = subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=CONTROL_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return getattr(r, "returncode", 1) == 0


def link_ok(ssh: list[str], host: str, sock: str, env: dict[str, str] | None = None) -> bool:
    """True when the master answers `-O check`: a 255 over it was then that one call's failure."""
    return _control(ssh, host, sock, "check", env)


def drop(
    ssh: list[str],
    host: str,
    sock: str,
    *,
    env: dict[str, str] | None = None,
    wait: float = DROP_WAIT,
) -> bool:
    """After a 255 over the master on ``sock``: close it ONLY if it is dead. True when closed.

    `-O exit` only ASKS: the old master unlinks ITS socket when it finishes closing. Unlinking
    and re-arming at once let a late-exiting old master delete the NEW master's socket (two
    masters, one path, one socketless: VERIFY-M30). So wait up to ``wait`` for it to take its
    socket away itself; only a socket still there after that is stale and removed here.
    """
    if link_ok(ssh, host, sock, env):
        return False
    _control(ssh, host, sock, "exit", env)
    end = time.monotonic() + wait
    while os.path.exists(sock) and time.monotonic() < end:
        time.sleep(0.02)
    with contextlib.suppress(OSError):
        os.unlink(sock)
    return True
