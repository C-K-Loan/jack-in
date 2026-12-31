"""M22 (queuewatch/outbox lane): a stuck pane's parked mail must neither stall nor lose a twin."""

import io
import os
import time

from cct import outbox
from cct.errors import CctError, failed
from cct.messaging import _bounced
from cct.resolve import World

_DEAD = 2**30  # a pid no process has: the row's writer is provably gone


def _park(cfg, name, text, *, pid=_DEAD, t=None):
    """A journal row whose sender died (the shape `_refused_residue` leaves behind)."""
    msg_id = outbox.sendledger.claim_id()
    now = time.time() if t is None else t
    outbox._append(
        cfg,
        name,
        {
            "op": outbox.OP_OPEN,
            "id": msg_id,
            "t": now,
            "from": "boss",
            "to": name,
            "kind": "send",
            "text": text,
            "pane_text": f"[from boss] {text}",
            "pid": pid,
            "pid_start": "",
        },
        sync=False,
    )
    return msg_id


def _state(cfg, name, msg_id):
    return next(r["state"] for r in outbox.inflight(cfg, name) if r["id"] == msg_id)


def _refuse(_t):
    raise _bounced(failed("input line busy"), "human-draft")


def test_m22a_a_guard_refusal_in_the_carrier_leaves_the_row_open_not_entered(iso):
    """M22 A: replay marked the row ENTERED before the carrier ran, and a refusal (nothing typed)
    left it that way, so every later send waited out a fresh verify window (~7 s) on a row that
    never ran. A guard refusal now puts it back to `open`; replay stops, the row is kept.
    FIX-REVERT: drop `unenter(...)` -> the row reads `entered` -> RED.
    """
    name = iso.name("stuck")
    mid = _park(iso.cfg, name, "hello")
    out = io.StringIO()
    got = outbox.replay(iso.cfg, World(iso.cfg), name, "claude", deliver=_refuse, out=out)
    assert got == []
    assert _state(iso.cfg, name, mid) == "open"
    assert "row kept" in out.getvalue()


def test_m22a_an_unmarked_carrier_failure_stays_entered(iso):
    """A carrier that dies without a guard reason may have typed: the row stays `entered`."""
    name = iso.name("maybe")
    mid = _park(iso.cfg, name, "hello")

    def boom(_t):
        raise CctError("pen died mid-write", 1)

    outbox.replay(iso.cfg, World(iso.cfg), name, "claude", deliver=boom)
    assert _state(iso.cfg, name, mid) == "entered"


def test_m22a_an_open_row_is_not_waited_on(iso, monkeypatch):
    """What this removes: an `entered` row WAITS out the verify window; an `open` one does not."""
    name = iso.name("nowait")
    _park(iso.cfg, name, "hello")
    outbox.replay(iso.cfg, World(iso.cfg), name, "claude", deliver=_refuse)
    waited = []
    monkeypatch.setattr(outbox, "_wait_window", lambda *a: waited.append(1))
    outbox.replay(iso.cfg, World(iso.cfg), name, "claude", deliver=_refuse)
    assert waited == []


def test_m22a_unenter_is_ignored_by_a_row_that_is_gone(iso):
    name = iso.name("gone")
    outbox.unenter(iso.cfg, name, "nosuchid")
    assert outbox.inflight(iso.cfg, name) == []
    assert os.path.exists(outbox.path(iso.cfg, name))
