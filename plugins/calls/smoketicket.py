"""The dash's check of a test call's ticket (docs/CALLS-BRIDGE.md, "The test call").

Root's `cct-call-smoke-ticket` prints a ticket and leaves its sha256 in FILE. A file that root owns,
in a folder only root can write, is the proof: every agent has the dash's user, so a secret the dash
could check with would be theirs too.

Standard library only, and nothing from cct: dash.py loads this file by its path.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import stat
import time

FILE = "/run/cct-call/smoke/ticket"  # the same path as in etc/calls/cct-call-smoke-ticket
ROOT = 0
MAX_AGE_S = 60.0
READ_MAX = 100  # bytes; a sha256 is 64
TICKET = re.compile(r"[0-9a-f]{64}")

used: set[str] = set()  # the hashes that were taken; the caller holds the dash's call lock


def _stored() -> str:
    """The hash root left; OSError when there is none, ValueError says why it does not count."""
    fd = os.open(FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != ROOT or st.st_mode & 0o022:
            raise ValueError("the ticket file is not root's")
        if not 0 <= time.time() - st.st_mtime <= MAX_AGE_S:
            raise ValueError("the ticket is too old")
        return os.read(fd, READ_MAX).decode("ascii", "replace")
    finally:
        os.close(fd)


def take(ticket: object) -> str:
    """Use the ticket up -> "" or why it is refused."""
    if not isinstance(ticket, str) or not TICKET.fullmatch(ticket):
        return "that is not a ticket"
    mine = hashlib.sha256(ticket.encode()).hexdigest()
    try:
        if not hmac.compare_digest(mine.encode(), _stored().encode()):
            return "the ticket is not the one root gave out last"
    except OSError as e:
        return f"there is no ticket ({e.strerror})"
    except ValueError as e:
        return str(e)
    if mine in used:
        return "the ticket was used already"
    used.add(mine)
    return ""
