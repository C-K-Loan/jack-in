"""When an ask of the human was raised, sent and answered: a log of moments, never of words.

`<cct_dir>/asktimes.jsonl` (0600, append only, never pruned, no backup, export or sync takes it).
An ask is an inbox item of kind q, review or hard, or a fleet report's `needs_human` row. SENT means
served to a dashboard page poll, not seen.

A PRIVATE ask writes NOTHING (private or isolated party, or the privacy list `undecided`, or any
error while checking). `try`, `sent` and `answered` rows are written only for a key that has a
`raised` row, and privacy is checked again each time.

Every write is best effort: it never breaks a post, a close, a report or a page.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import TYPE_CHECKING, Any

from . import jsonlappend, privdirs

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .config import Config

__all__ = ["ASKS", "answered", "fold", "need_key", "path", "private", "raised", "sent", "tried"]

ASKS = ("q", "review", "hard")  # an fyi asks nothing
_CACHE: dict[str, tuple[tuple[int, int, int, int], dict[str, list[dict[str, Any]]]]] = {}


def path(cfg: Config) -> str:
    """The one file."""
    return os.path.join(cfg.cct_dir, "asktimes.jsonl")


def need_key(fleet: str, item: str) -> str:
    """The key of a `needs_human` row: the report gives it no id, and its words are not stored."""
    return "n-" + hashlib.sha256(f"{fleet}\0{item}".encode("utf-8", "replace")).hexdigest()[:16]


def private(cfg: Config, names: Iterable[object], fleet: str) -> bool:
    """True when nothing may be written or counted for these parties. An error is private."""
    try:
        from . import privacy  # local: the writers of asks must stay light to import

        if privacy.undecided(cfg) or (fleet and privacy.is_private_fleet(cfg, fleet)):
            return True
        return privacy.row_hidden(cfg, {}, tuple(names), (fleet,), "")
    except Exception:  # noqa: BLE001 -- cannot tell = private
        return True


def _read(cfg: Config) -> dict[str, list[dict[str, Any]]]:
    p = path(cfg)
    try:
        fd = jsonlappend.open_read(p)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        stat = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        hit = _CACHE.get(p)
        if hit and hit[0] == stat:
            return hit[1]
        out: dict[str, list[dict[str, Any]]] = {}
        for raw in f:
            _line(out, raw)
    _CACHE[p] = (stat, out)
    return out


def _line(out: dict[str, list[dict[str, Any]]], raw: bytes) -> None:
    try:
        _apply(out, json.loads(raw))
    except (ValueError, RecursionError, KeyError, TypeError, AttributeError):
        return  # one bad line must not break the log


def _apply(out: dict[str, list[dict[str, Any]]], row: dict[str, Any]) -> None:
    ev, key, ts = row["ev"], str(row["key"]), int(row["ts"])
    rounds = out.get(key, [])
    last = rounds[-1] if rounds else None
    if ev == "raised":
        if last is None or last["answered"] is not None:  # the same words asked again
            out.setdefault(key, []).append(
                {
                    "kind": str(row["kind"]),
                    "from": str(row["from"]),
                    "fleet": str(row["fleet"]),
                    "raised": ts,
                    "sent": None,
                    "answered": None,
                    "by": "",
                }
            )
    elif last is None:
        return
    elif ev == "sent" and row["ok"] is True and last["sent"] is None:
        last["sent"] = ts
    elif ev == "answered" and last["answered"] is None:
        last["answered"], last["by"] = ts, str(row["by"])


def fold(cfg: Config) -> dict[str, list[dict[str, Any]]]:
    """Each key with its rounds, oldest first (one round = raised, then sent, then answered)."""
    return _read(cfg)


def _append(cfg: Config, row: dict[str, Any]) -> None:
    privdirs.makedirs(cfg.cct_dir)
    jsonlappend.append(path(cfg), row)


def raised(cfg: Config, key: str, kind: str, names: Iterable[str], fleet: str) -> None:
    """The ask was made. `names`: who asked first, then every other party to check."""
    try:
        parties = list(names)
        if not private(cfg, parties, fleet):
            _append(
                cfg, {"ev": "raised", "key": key, "kind": kind, "from": parties[0], "fleet": fleet}
            )
    except Exception:  # noqa: BLE001 -- best effort
        return


def _open_round(cfg: Config, key: str, field: str) -> bool:
    """True for a logged key whose latest round has no `field` yet and is still not private."""
    rounds = _read(cfg).get(key)
    if not rounds or rounds[-1][field] is not None:
        return False  # the cheap answer first: the page polls every few seconds
    return not private(cfg, (rounds[-1]["from"],), rounds[-1]["fleet"])


def answered(cfg: Config, key: str, by: str) -> None:
    """`by`: "human" (USER answered or closed it) or "owner" (withdrawn by the one who asked)."""
    try:
        if _open_round(cfg, key, "answered"):
            _append(cfg, {"ev": "answered", "key": key, "by": by})
    except Exception:  # noqa: BLE001 -- best effort
        return


def tried(cfg: Config, keys: Iterable[str]) -> list[str]:
    """Before the answer is written: a `try` row for each key not sent yet. Returns those keys."""
    out = []
    try:
        for key in keys:
            if _open_round(cfg, key, "sent"):
                _append(cfg, {"ev": "try", "key": key})
                out.append(key)
    except Exception:  # noqa: BLE001 -- best effort
        return out
    return out


def sent(cfg: Config, keys: Iterable[str], ok: bool) -> None:
    """The outcome of a `tried`."""
    try:
        for key in keys:
            _append(cfg, {"ev": "sent", "key": key, "ok": ok})
    except Exception:  # noqa: BLE001 -- best effort
        return
