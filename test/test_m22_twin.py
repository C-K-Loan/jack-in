"""M22 (queuewatch/outbox lane): a stuck pane's parked mail must neither stall nor lose a twin."""

import json
import os
import time

import pytest
from test_m22 import _park

from cct import messaging, outbox, transcripts
from cct.errors import failed
from cct.messaging import _bounced
from cct.resolve import World

_DEAD = 2**30  # a pid no process has: the row's writer is provably gone


def _refuse(_t):
    raise _bounced(failed("input line busy"), "human-draft")


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


def _typer(jf, typed):
    """A carrier that 'types' the text: it lands in the transcript as a user message."""

    def deliver(text):
        typed.append(text)
        with open(jf, "a", encoding="utf-8") as fh:
            row = {
                "type": "user",
                "timestamp": _iso(time.time() + 0.01),
                "message": {"content": text},
            }
            fh.write(json.dumps(row) + "\n")

    return deliver


@pytest.fixture
def twin(iso, monkeypatch, tmp_path):
    jf = str(tmp_path / "t.jsonl")
    open(jf, "w").close()
    monkeypatch.setattr(transcripts, "locate", lambda cfg, m: jf)
    monkeypatch.setattr(outbox, "_entered_deadline", lambda cfg, row: 0.0)  # no window to wait out
    monkeypatch.setattr(messaging, "_verify_turn", lambda *a, **k: (messaging.CONFIRMED, jf))
    return jf


def test_m22b_two_identical_parked_messages_are_both_typed(iso, twin):
    """M22 B: the first replayed row's typing satisfied the SECOND row's already-ran check (its
    window starts when it was written), so it was closed `found` and never typed (2 of 19 in the
    bench). Each row now only counts evidence older than a twin's replay keystroke.
    FIX-REVERT: drop `_mark_twins(...)` -> the second is `replayed-found`, typed once -> RED.
    """
    name = iso.name("twins")
    now = time.time()
    a = _park(iso.cfg, name, "ping", t=now - 30)
    b = _park(iso.cfg, name, "ping", t=now - 29)
    typed = []
    got = outbox.replay(iso.cfg, World(iso.cfg), name, "claude", deliver=_typer(twin, typed))
    assert got == [(a, "replayed-confirmed"), (b, "replayed-confirmed")]
    assert typed == ["[from boss] ping"] * 2


def test_m22b_the_ceiling_outlives_the_pass_that_set_it(iso, twin):
    """The sweep may replay one twin now and the other a tick later: the ceiling is JOURNALED.
    FIX-REVERT: keep the ceiling only in memory (no OP_TWIN row) -> the late twin is `found`.
    """
    name = iso.name("late")
    now = time.time()
    a = _park(iso.cfg, name, "ping", t=now - 30)
    b = _park(iso.cfg, name, "ping", t=now - 29)
    typed, calls = [], []
    ok = _typer(twin, typed)

    def one_then_refuse(text):
        calls.append(text)
        if len(calls) == 2:
            _refuse(text)
        ok(text)

    got = outbox.replay(iso.cfg, World(iso.cfg), name, "claude", deliver=one_then_refuse)
    assert got == [(a, "replayed-confirmed")]  # b was refused and stays parked
    assert next(r for r in outbox.inflight(iso.cfg, name) if r["id"] == b)["twin_t"] > now
    got = outbox.replay(iso.cfg, World(iso.cfg), name, "claude", deliver=ok)
    assert got == [(b, "replayed-confirmed")]
    assert typed == ["[from boss] ping"] * 2


def test_m22b_different_texts_are_not_twins(iso, twin):
    name = iso.name("distinct")
    now = time.time()
    _park(iso.cfg, name, "one", t=now - 30)
    b = _park(iso.cfg, name, "two", t=now - 29)
    outbox.replay(iso.cfg, World(iso.cfg), name, "claude", deliver=_typer(twin, []))
    assert not any(r["id"] == b for r in outbox.inflight(iso.cfg, name))
    assert not os.path.exists(outbox.path(iso.cfg, name))  # nothing was written for a non-twin


def test_m22b_evidence_after_the_ceiling_is_not_the_rows_own(tmp_path):
    jf = str(tmp_path / "e.jsonl")
    t0 = time.time()
    rec = {"type": "user", "timestamp": _iso(t0 + 10), "message": {"content": "[from boss] x"}}
    qop = {
        "type": "queue-operation",
        "operation": "enqueue",
        "content": "[from boss] x",
        "timestamp": _iso(t0 + 10),
    }
    nots = {"type": "user", "message": {"content": "[from boss] x"}}
    with open(jf, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n" + json.dumps(qop) + "\n" + json.dumps(nots) + "\n")
    assert transcripts.payload_ran(jf, "[from boss] x", t0)  # no ceiling: it ran
    assert not transcripts.payload_ran(jf, "[from boss] x", t0, t0 + 5)  # newer than the ceiling
    assert transcripts.payload_ran(jf, "[from boss] x", t0, t0 + 20)
    assert len(transcripts.queue_events(jf, "[from boss] x", t0)) == 1
    assert transcripts.queue_events(jf, "[from boss] x", t0, t0 + 5) == []
    assert not transcripts.payload_ran(jf, "[from boss] x", 0.0, t0 + 5)  # an undated row: unproven
