"""The orders a call sent with `route_to`, and whether a reply came.

One file, `calls-orders.jsonl`, that only grows. An order has two rows with one id: the first while
the message goes out (who sent it, to whom, when), the second with the exit code of the send. Never
the words. Who may be named is asked when the rows are READ: an agent that is private now, or that
nobody can place, is left out without a trace.

A reply answers the oldest open order to its sender. Nothing links the two for certain, so a tool
says that a reply came, not that the work is done.
"""

from __future__ import annotations

import os
import time
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from cct import privdirs

from . import clonefile
from .native import ACT_S, NOT_SENT

if TYPE_CHECKING:
    from collections.abc import Iterable

    from cct.config import Config

TAIL = 256 * 1024  # bytes that are read: the file is never pruned
WINDOW_S = 24 * 3600
MOST = 8  # orders of one answer
RUNS_S = ACT_S + 15  # the longest send, its stop and its second row


def path(cfg: Config) -> str:
    """The file of all orders, of every caller."""
    return os.path.join(cfg.cct_dir, "calls-orders.jsonl")


def _add(cfg: Config, row: dict[str, Any]) -> bool:
    """Whether the row was written. It never raises: the message goes out without it too."""
    try:
        privdirs.makedirs(cfg.cct_dir)
        clonefile.append(path(cfg), row, stamp=True)
    except OSError:
        return False
    return True


def begin(cfg: Config, by: tuple[str, str], to: tuple[str, str], oid: str, call: str) -> bool:
    """`by` sends an order to `to`, each a (name, cct_uuid); one without an id is not noted."""
    if not (oid and by[1] and to[1]):
        return False
    row = {"id": oid, "call": call, "by": by[0], "by_id": by[1], "to": to[0], "to_id": to[1]}
    return _add(cfg, row)


def end(cfg: Config, oid: str, code: object) -> bool:
    """The send of this order ended with this exit code; None: it was stopped."""
    return _add(cfg, {"id": oid, "rc": code})


def _file_rows(cfg: Config) -> list[dict[str, Any]] | None:
    """The last rows of the file; None when it is there and cannot be read."""
    try:
        os.close(clonefile._open(path(cfg), os.O_RDONLY))  # noqa: SLF001 -- it refuses a link
    except FileNotFoundError:
        return []
    except OSError:
        return None
    return clonefile.rows(path(cfg), TAIL)


def _sound(row: dict[str, Any], now: float) -> bool:
    texts = (row.get(k) for k in ("id", "by", "by_id", "to", "to_id"))
    stamp = row.get("ts")
    return (
        all(isinstance(t, str) and t for t in texts)
        and type(stamp) is int
        and now - WINDOW_S <= stamp <= now
    )


def _status(row: dict[str, Any], codes: dict[str, object], now: float) -> str:
    """The word for how the send of this order ended, or that it has not yet."""
    if row["id"] not in codes and now - row["ts"] < RUNS_S:
        return "on its way"
    code = codes.get(row["id"])  # none, or null: the dash died, or the send was stopped
    if type(code) is not int:
        return "not confirmed"
    return "open" if code == 0 else "not sent" if code in NOT_SENT else "not confirmed"


def listed(
    cfg: Config,
    by: tuple[str, str],
    agents: dict[str, dict[str, Any]],
    replies: Iterable[tuple[int, str, float]],
) -> list[dict[str, Any]] | None:
    """The caller's orders of the last day, unanswered ones first: order, to, ts, status, reply.

    `agents` are those a call may know; `replies` are (id, sender, time) of the caller's inbox,
    oldest first. None when the file cannot be read.
    """
    rows = _file_rows(cfg)
    if rows is None:
        return None
    now = time.time()
    names = {str(m["cct_uuid"]): n for n, m in agents.items() if m.get("cct_uuid")}
    codes = {str(r.get("id")): r["rc"] for r in rows if "rc" in r}
    mine = [
        {"order": r["id"], "to": names[r["to_id"]], "ts": r["ts"], "status": _status(r, codes, now)}
        for r in rows
        if _sound(r, now) and (r["by"], r["by_id"]) == by and r["to_id"] in names
    ]
    waits: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for order in mine:
        if order["status"] != "not sent":
            waits[order["to"]].append(order)
    for rid, sender, then in replies:
        # the sender is a claim: only the exact name counts, no `x (as y)` and no `x@host`
        for order in waits.get(sender, []):
            if order["ts"] <= then:
                waits[sender].remove(order)
                order.update(status="answered", reply=rid)
                break
    mine.sort(key=lambda o: ("reply" in o, -o["ts"]))
    return mine
