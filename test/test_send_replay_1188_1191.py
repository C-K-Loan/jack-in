"""review-1216 (#1188, #1191): the revive carrier keeps the residue guard; a replayed twin row is
verified from its OWN keystroke, never closed `confirmed` on the other twin's run."""

import dataclasses
import json
import time
import types

import pytest

from cct import messaging, outbox, ptyhost, transcripts
from cct.errors import CctError

BOX = "─" * 40 + "\n❯ half-written human reply\n" + "─" * 40 + "\n"
PAY = "[from a] status?"


class Tmux:
    def has_human_client(self, name):
        return False  # detached: no human client

    def capture_pane(self, name, scrollback=0):
        return BOX


def _pen(monkeypatch, typed):
    monkeypatch.setattr(ptyhost, "probe", lambda sock: {"human_pending": 0})
    monkeypatch.setattr(
        ptyhost, "typed", lambda sock, text, **k: typed.append(text) or {"ok": True}
    )
    monkeypatch.setattr(messaging, "_input_empty", lambda *a: False)  # the box is NOT empty
    monkeypatch.setattr(messaging.boxstuck, "note_refusal", lambda *a, **k: None)


def test_revive_carrier_refuses_foreign_box_text(iso, monkeypatch):
    """#1188: the carrier lifecycle._revive_carrier builds refuses a box it cannot prove its own."""
    from cct import lifecycle

    typed = []
    _pen(monkeypatch, typed)
    monkeypatch.setattr(ptyhost, "wanted", lambda cfg, m, x: True)
    monkeypatch.setattr(ptyhost, "wait_for_socket", lambda *a: "sock")
    world = types.SimpleNamespace(tmux=Tmux())
    carrier = lifecycle._revive_carrier(iso.cfg, world, "t", {"uuid": "u", "engine": "claude"})
    with pytest.raises(CctError, match="cannot prove is its own"):
        carrier("[from a] replayed")
    assert typed == []  # nothing typed, nothing fused: the row/backlog stays parked


def test_twin_not_closed_confirmed_on_the_first_twins_run(iso, monkeypatch, tmp_path):
    """#1191: B's verify window opens at B's keystroke, so A's run cannot confirm B."""
    cfg = dataclasses.replace(iso.cfg, send_verify_timeout=0.6)  # B's unproven verify is short
    a = outbox.open_row(cfg, "t", sender="a", text="status?", pane_text=PAY)
    b = outbox.open_row(cfg, "t", sender="a", text="status?", pane_text=PAY)
    monkeypatch.setattr(outbox, "writer_alive", lambda *a, **k: False)
    jf = tmp_path / "t.jsonl"
    jf.write_text("")
    monkeypatch.setattr(transcripts, "locate", lambda cfg, m, **k: str(jf))
    typed = []

    def deliver(text):  # the pen: only the FIRST copy starts a turn; the second never runs
        typed.append(text)
        if len(typed) == 1:
            time.sleep(0.05)
            now = time.time()
            ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + ".%03dZ" % int(
                now % 1 * 1000
            )
            with open(jf, "a") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "user",
                            "timestamp": ts,
                            "message": {"role": "user", "content": PAY},
                        }
                    )
                    + "\n"
                )

    tmux = types.SimpleNamespace(
        capture_pane=lambda *a, **k: "", pane_dead=lambda n: False, has_session=lambda n: True
    )
    world = types.SimpleNamespace(tmux=tmux, mapping=lambda n: {"uuid": "u", "engine": "claude"})
    got = dict(outbox.replay(cfg, world, "t", "claude", deliver=deliver))
    assert len(typed) == 2
    assert got[a] == outbox.CONFIRMED
    assert got[b] != outbox.CONFIRMED, "B never ran, but was closed confirmed on A's run"
