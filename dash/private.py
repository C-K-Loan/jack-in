"""Private fleets, dash side: which fleets' agents the dash must not show any pane or transcript text of.

The dash imports nothing from cct, so it reads the mirror `~/.cct/private-fleets.json` that `cct org set-private` writes
({"v": 1, "fleets": [...]}). A missing file means no private fleet (the default). One that is there but cannot be read
hides EVERY fleet's text until it is fixed (any `cct org set-private` rewrites it). Read-only; cached by mtime.
"""
import json
import os

STUB = "private agent: content not shown"


class _Every(frozenset):
    """The fleets when the list cannot be read: any of them, so `fleet in fleets()` hides it. Always true."""

    def __contains__(self, fleet):
        return True

    def __bool__(self):
        return True


_C = {"key": None, "fleets": frozenset()}


def path():
    return os.environ.get("CCT_DASH_PRIVATE") or os.path.expanduser("~/.cct/private-fleets.json")


def fleets():
    p = path()
    try:
        st = os.stat(p)
    except FileNotFoundError:
        _C.update(key=None, fleets=frozenset())
        return _C["fleets"]
    except OSError:
        _C.update(key=None, fleets=_Every())
        return _C["fleets"]
    key = (p, st.st_mtime_ns, st.st_size)
    if _C["key"] != key:
        try:
            with open(p, encoding="utf-8") as fh:
                listed = json.load(fh)["fleets"]
            got = frozenset(str(f) for f in listed) if isinstance(listed, list) else _Every()
        except (OSError, ValueError, KeyError, TypeError):
            got = _Every()
        _C.update(key=key, fleets=got)
    return _C["fleets"]


def is_private_row(row):
    """True when a dash agent row belongs to a private fleet, or when that cannot be known."""
    return bool(row) and str(row.get("fleet") or "") in fleets()
