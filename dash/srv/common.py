"""srv.common: small helpers shared by the moved dash modules, dash refactor slice S2.

Moved verbatim out of app.py, which re-exports every name (so `app.X` patches reach them through the facade).
"""

import calendar
import json
import os
import re
import threading
import time

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


FLEET_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")


def _txt(v, n):
    return v.strip()[:n] if isinstance(v, str) else ""


def _json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


# ---- history is never deleted (USER): what leaves a live file is archived, numbered or moved aside ----
_ROTATE_LOCK = threading.Lock()


def free_path(base, n=1):
    """`base.N`, the first N from `n` that no file has."""
    while os.path.exists(f"{base}.{n}"):
        n += 1
    return f"{base}.{n}"


def keep_rows(path, rows):
    """Append the rows leaving the live file `path` to `<path>.archive` (0600, one per line; a dict becomes JSON, bytes stay as they are).
    Raises OSError: the caller must then not drop them."""
    if not rows:
        return
    lines = (r if isinstance(r, bytes) else json.dumps(r).encode() for r in rows)
    data = b"".join(x.rstrip(b"\n") + b"\n" for x in lines)
    fd = os.open(path + ".archive", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "ab") as fh:
        fh.write(data)


def rotate_keep(path, max_bytes):
    """Past `max_bytes`, `path` becomes `path.1`; the generation that was `.1` moves to the first free of `.2`, `.3`, ... Raises OSError."""
    with _ROTATE_LOCK:
        if os.path.getsize(path) <= max_bytes:
            return
        if os.path.exists(path + ".1"):
            os.rename(path + ".1", free_path(path, 2))
        os.replace(path, path + ".1")


def move_aside(path, tag=".unreadable", copy=False):
    """A file this dash cannot use goes to `<path><tag>.N` before anything writes `path` again. copy=True leaves `path` in place too (a hard link).
    -> True when `<path><tag>.N` holds it."""
    try:
        dest = free_path(path + tag)
        if copy:
            try:
                os.link(path, dest)
                return True
            except OSError:
                pass  # no hard links here: move it
        os.rename(path, dest)
        return True
    except OSError:
        return False


class Unread(dict):
    """A store that is there but could not be read: shown as empty, never written back."""


def read_store(path):
    """The JSON object of a file this dash rewrites. Missing: {}. Unreadable: Unread(). Not a JSON object: moved aside, then {}."""
    try:
        with open(path, "rb") as fh:
            d = json.load(fh)
    except FileNotFoundError:
        return {}
    except OSError:
        return Unread()
    except ValueError:
        d = None
    if isinstance(d, dict):
        return d
    return {} if move_aside(path) else Unread()


def parse_ts(v):
    try:
        return calendar.timegm(
            time.strptime(str(v)[:19], "%Y-%m-%dT%H:%M:%S")
        )  # the stamps are UTC; mktime would be off an hour in DST
    except (ValueError, TypeError):
        return None


_ANS_LOCK = threading.Lock()
