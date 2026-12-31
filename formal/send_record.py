"""W6: every send record (`<cct_dir>/sends/<id>.json`) ends with an rc and never goes back.

A record only moves forward, `done` is final, and `cct send --status` answers what the record
holds. Checked on the REAL `cct.outbox` + `cct.sendledger` over every way the callers drive them.

The callers:
  cli     `cct send`: sendasync.run_recorded wraps the send and ALWAYS calls finish(rc)
  inproc  messaging.send inside another process (reaper ask, ttl warning, alert, broadcast):
          nobody calls finish
  replay  another process, after the sender is gone, types a row it left in flight, or gives it up
          (messaging._give_up_head)
The sender can be killed between any two of its calls; `--status` (sendledger.settle) is asked at
the end of every ordering. A record has one writer at a time.

Run: python3 -m formal.send_record
"""

from __future__ import annotations

import shutil
import tempfile
from typing import TYPE_CHECKING, Any, NamedTuple

from formal import mc

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from cct.config import Config

DEAD = 2**22 + 12345  # above pid_max: no such process
ORDER = ("open", "entered", "closed", "done")


class St(NamedTuple):
    """One ordering so far."""

    kind: str = ""  # cli | inproc
    ops: tuple = ()  # the calls so far
    sender: str = "new"  # new | ledger-only | open | entered | closed | parked | exited | killed
    row: bool = False  # the outbox row is still in flight
    replay: str = ""  # "" | entered | closed


def _then(s: St, who: str, op: tuple, **to: object) -> tuple[str, St]:
    return who, s._replace(ops=(*s.ops, op), **to)


def step(s: St) -> Iterator[tuple[str, St]]:
    """Every call the sender, a replayer or a giving-up sender can make next."""
    if s.sender == "new":
        for kind in ("cli", "inproc"):
            # killed between the ledger record and the journal row
            yield f"{kind}: record", s._replace(kind=kind, ops=(("record",),), sender="ledger-only")
            yield f"{kind}: open", s._replace(kind=kind, ops=(("open",),), sender="open", row=True)
        return
    cli = s.kind == "cli"
    if s.sender not in ("exited", "killed"):
        yield _then(s, "sender SIGKILL", ("kill",), sender="killed")
    if s.sender == "open":
        yield _then(s, "sender: Enter", ("entered",), sender="entered")
        yield _then(s, "sender: parked", ("park",), sender="parked")
    if s.sender == "entered":
        yield _then(s, "sender: verdict", ("close",), sender="closed", row=False)
    if s.sender in ("open", "entered"):
        yield _then(s, "sender: crashed", ("interrupted",), sender="closed")
    if s.sender in ("parked", "closed"):
        rc = 5 if s.sender == "parked" else 0
        yield _then(s, "sender: returns", ("finish", rc) if cli else ("noop",), sender="exited")
    if s.sender in ("exited", "killed") and s.row:
        if s.replay == "":
            yield _then(s, "replay: Enter", ("entered",), replay="entered")
            yield _then(s, "another sender: give up", ("giveup",), replay="closed", row=False)
        elif s.replay == "entered":
            yield _then(s, "replay: verdict", ("replayed",), replay="closed", row=False)


class Seen(NamedTuple):
    """What is observable after one call."""

    state: str | None
    rc: int | None
    outcome: str | None
    status: int  # what `cct send --status` exits with now
    replay: str | None


_cache: dict[tuple, tuple] = {}


def _call(cfg: Config, mid: str, op: tuple, wrapped: Callable[[], Any]) -> None:
    """One caller step on the real code; "noop" is a sender returning with nothing to write."""
    from cct import outbox, sendledger

    if op[0] in ("park", "interrupted", "close"):  # the sender's own, inside its CLI wrapper
        with wrapped():
            if op[0] == "park":
                outbox.park(cfg, "t", mid)
            elif op[0] == "interrupted":
                outbox.interrupted(cfg, mid)
            else:
                outbox.close(cfg, "t", mid, "confirmed", 0)
    elif op[0] == "record":
        sendledger.unplan()
        sendledger.open_(cfg, mid, target="t", sender="s", kind="send", priority="normal")
    elif op[0] == "open":
        sendledger.plan(mid)
        outbox.open_row(cfg, "t", sender="s", text="m", pane_text="m")
    elif op[0] == "kill":
        sendledger._update(cfg, mid, pid=DEAD)  # noqa: SLF001
    elif op[0] == "entered":
        outbox.mark_entered(cfg, "t", mid)
    elif op[0] == "giveup":
        outbox.close(cfg, "t", mid, "undelivered-final", 3, replay=True)
    elif op[0] == "replayed":
        outbox.close(cfg, "t", mid, outbox.CONFIRMED, replay=True)
    elif op[0] == "finish":
        sendledger.finish(cfg, mid, op[1])


def records(ops: tuple, *, cli: bool) -> tuple:
    """What the real code shows after each prefix of `ops`: the record and `--status`."""
    if (ops, cli) in _cache:
        return _cache[ops, cli]
    import contextlib
    import io

    from cct import sendasync, sendledger
    from cct.config import Config

    tmp = tempfile.mkdtemp(prefix="formal-rec-")
    out = []
    try:
        cfg = Config.from_env(
            {"HOME": tmp, "CCT_DIR": tmp + "/cct", "CCT_PROFILE": tmp + "/none", "CCT_HOST": "box"}
        )
        mid = sendledger.plan()
        wrapped = sendledger.wrapped if cli else contextlib.nullcontext
        for op in ops:
            _call(cfg, mid, op, wrapped)
            with contextlib.redirect_stdout(io.StringIO()):
                status = sendasync.status(cfg, mid, [])
            # --status is what settles a dead sender's record, so it is read AFTER it
            rec = sendledger.load(cfg, mid) or {}
            sub = (rec.get("replay") or {}).get("outcome")
            out.append(Seen(rec.get("state"), rec.get("rc"), rec.get("outcome"), status, sub))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    _cache[ops, cli] = tuple(out)
    return _cache[ops, cli]


def _seen(s: St) -> tuple:
    return records(s.ops, cli=s.kind == "cli") if s.ops else ()


def closes_with_rc(s: St) -> bool:
    """Once the sender is gone and nothing is left in flight, the record is done with an rc."""
    if s.sender not in ("exited", "killed") or s.row:
        return True
    last = _seen(s)[-1]
    return last.state == "done" and last.rc is not None


def never_regresses(s: St) -> bool:
    """States only move forward, and a done record keeps its rc."""
    seen = _seen(s)
    for a, b in zip(seen, seen[1:]):
        if ORDER.index(b.state) < ORDER.index(a.state):
            return False
        if a.state == "done" and b.rc != a.rc:
            return False
    return True


def status_is_true(s: St) -> bool:
    """`--status` is the record's rc once done, else 9; never 9 once a delivered send is over."""
    seen = _seen(s)
    if any(r.status != (r.rc if r.state == "done" else 9) for r in seen):
        return False
    if s.sender not in ("exited", "killed") or not seen:
        return True
    last = seen[-1]
    delivered = {"confirmed", "replayed-confirmed"} & {last.outcome, last.replay}
    return not (delivered and last.status == 9)


def test_fixed() -> None:
    """The three W6 invariants hold in every ordering."""
    props = {
        "closes_with_rc": closes_with_rc,
        "never_regresses": never_regresses,
        "status_is_true": status_is_true,
    }
    mc.must_hold("send_record", mc.check([St()], step, props))


if __name__ == "__main__":
    test_fixed()
