"""Claude Code's own transcript cleanup, switched off in every config home cct makes.

The engine deletes transcripts that were idle for more than `cleanupPeriodDays` (30 when unset)
the next time it starts. cct resumes agents that slept for months, so each Claude config home
gets `"cleanupPeriodDays": 3650` in its `settings.json`: a larger value stays, every other key
stays, and a file that cannot be read as a JSON object is refused, never replaced.

STANDARD LIBRARY ONLY, and no import from cct: `ContainerRunner.keep_history` runs this file's
text with the cell's own python3, so a cell and an account share one implementation.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile

TYPE_CHECKING = False  # not typing's: this text also runs in a cell, see above
if TYPE_CHECKING:
    from typing import Any, NoReturn

__all__ = ["DAYS", "FILE", "KEY", "RefusedError", "ensure", "main", "problem"]

KEY = "cleanupPeriodDays"
DAYS = 3650
FILE = "settings.json"


class RefusedError(Exception):
    """The settings file cannot be read or written safely; it was left as it is."""


def _not_json(token: str) -> NoReturn:
    raise ValueError(f"{token} is not JSON")  # python reads NaN/Infinity, the engine does not


def _mark(path: str) -> tuple[int, int, int] | None:
    """What tells one version of the file from the next; None when it cannot be looked at."""
    try:
        st = os.stat(path)
    except OSError:  # no file yet; any other trouble is `_load`'s to name
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def _still(path: str, before: tuple[int, int, int] | None) -> None:
    """Raise when `path` is not the version `before` marked: replacing it would lose a save."""
    if _mark(path) != before:
        raise OSError("another program changed it just now; run this again")


def _load(path: str, *, follow: bool = True) -> dict[str, Any] | None:
    """The settings object, None when there is no file. Never blocks on a FIFO or a device.

    `follow=False` is for a file a contained agent controls: a symlink there is refused.
    """
    flags = os.O_RDONLY | os.O_NONBLOCK | (0 if follow else os.O_NOFOLLOW)
    try:
        with open(os.open(path, flags), encoding="utf-8") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise RefusedError(f"{path} is not a regular file")
            doc = json.load(fh, parse_constant=_not_json)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as e:  # the last: nested too deeply
        raise RefusedError(f"cannot read {path} as JSON ({e})") from e
    if not isinstance(doc, dict):
        raise RefusedError(f"{path} is not a JSON object")
    return doc


def _enough(doc: dict[str, Any]) -> bool:
    days = doc.get(KEY)
    return isinstance(days, (int, float)) and not isinstance(days, bool) and days >= DAYS


def problem(home: str, *, follow: bool = True) -> str:
    """Why the engine may delete old transcripts of config home `home`; "" when it will not."""
    if not follow and os.path.islink(home):  # O_NOFOLLOW covers the last part only
        return f"{home} is a link, not read"
    path = os.path.join(home, FILE)
    try:
        doc = _load(path, follow=follow)
    except RefusedError as e:
        return str(e)
    if doc is None or KEY not in doc:
        return f"{path} has no {KEY}"
    if _enough(doc):
        return ""
    value = doc[KEY]  # a list or object is not printed: dumping a deep one can fail
    shown = "not a number" if isinstance(value, (dict, list)) else json.dumps(value)
    return f"{path} has {KEY} {shown}, below {DAYS}"


def ensure(home: str) -> bool:
    """Make `home` keep transcripts for DAYS; True when the file was written.

    Raises `RefusedError`, with the file untouched, when it cannot be read or written, or
    another program changed it while this ran.
    """
    # the real file: a settings.json linked into a dotfiles folder stays a link
    path = os.path.realpath(os.path.join(home, FILE))
    before = _mark(path)  # before the read: any later save must show
    doc = _load(path)
    if doc is not None and _enough(doc):
        return False
    try:
        os.makedirs(home, 0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{FILE}.", dir=os.path.dirname(path))
        try:
            with open(fd, "w", encoding="utf-8") as fh:
                if doc is not None:
                    os.fchmod(fd, stat.S_IMODE(os.stat(path).st_mode))
                merged = {**(doc or {}), KEY: DAYS}
                # a huge number (1e400) reads as infinity, which the engine cannot read back
                json.dump(merged, fh, indent=2, ensure_ascii=False, allow_nan=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fd)
            _still(path, before)  # as late as it can be, like `trust._swap`
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise
    except (OSError, ValueError, RecursionError) as e:
        raise RefusedError(f"cannot write {path} ({e})") from e
    return True


def main(argv: list[str]) -> int:
    """`ensure` for each home in `argv` (`~` is expanded); 1 and one line at a refusal."""
    try:
        for home in argv:
            ensure(os.path.expanduser(home))
    except RefusedError as e:
        print(e, file=sys.stderr)
        return 1
    return 0
