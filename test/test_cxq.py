"""CXQ (M18 wave 2.2): a send to a BUSY codex is proven accepted by its pending-submission block.

codex writes no queue record, so the verify loop used to wait out the whole window (27-31 s, rc 5).
Its pane paints "Messages to be submitted after next tool call" with one "↳ [from ...]" row per
queued message (synthetic panes: fixtures/codex-busy-misread.txt); that row is the proof.
"""

import dataclasses
import pathlib
import types

from cct import config, engines, messaging
from cct.messaging import QUEUED, UNKNOWN

PAYLOAD = (
    "[from agent-a@host-a] SAMPLE NOTICE (made up): save the open file, list what is "
    "left in the scratch folder, and wait for a word from agent-b before the next sample step."
)


def _capture(section):
    body = pathlib.Path(__file__).parent.joinpath("fixtures/codex-busy-misread.txt").read_text()
    block = body.split(f"## {section}")[1].split("\n##")[0]
    return "\n".join(ln for ln in block.splitlines()[1:] if ln.strip()) + "\n"


def test_cxq_01_queued_rows_are_read_from_the_real_pending_block():
    rows = engines.codex_queued_rows(_capture("QUEUED-PERF"))
    assert len(rows) == 2
    assert rows[0].startswith("[from agent-a@host-a] SAMPLE NOTICE (made up)")
    assert rows[1].startswith("[from agent-c] FINISHED the second sample list")
    assert engines.codex_queued_rows(None) == []


def test_cxq_02_our_payload_is_held_when_its_first_row_is_in_the_block():
    pane = _capture("QUEUED-PERF")
    assert engines.codex_holds(pane, PAYLOAD) is True
    assert engines.codex_holds(pane, "[from agent-a@host-a] a different message") is False


def test_cxq_03_a_consumed_row_is_not_proof_and_neither_is_an_empty_pane():
    # CONSUMED-IDLE carries consumed "[from ...]" history rows and no pending block at all
    consumed = _capture("CONSUMED-IDLE")
    assert engines.codex_queued_rows(consumed) == []
    assert "[from agent-d] ACCEPT the sample review" in consumed
    assert engines.codex_holds(consumed, "[from agent-d] ACCEPT the sample review") is False
    assert engines.codex_holds("", PAYLOAD) is False


def test_cxq_04_a_stray_short_row_cannot_vouch_for_a_long_payload():
    pane = "• Messages to be submitted after next tool call\n  ↳ ok\n"
    assert engines.codex_holds(pane, "ok then please do the whole long thing") is False
    assert engines.codex_holds(pane, "ok") is True  # the whole (short) payload: equal, not a prefix


def test_cxq_05_a_wrapped_and_elided_row_still_matches_its_payload_prefix():
    pane = "  ↳ [from a] long text that codex cut off with an ellipsis at the…\n"
    assert (
        engines.codex_holds(
            pane, "[from a] long text that codex cut off with an ellipsis at the end"
        )
        is True
    )


class _Obs:
    def __init__(self, pane):
        self.pane = pane

    def pane_text(self):
        return self.pane


class _Ticker:
    def tick(self, jf):
        pass


def _verify(iso, monkeypatch, pane, engine, grace=0.0, window=0.4):
    cfg = dataclasses.replace(
        config.Config.from_env(dict(iso.env)), send_verify_timeout=window, send_queued_grace=grace
    )
    monkeypatch.setattr(messaging, "_die_if_dead", lambda *a: None)
    monkeypatch.setattr(messaging, "_transcript_file", lambda *a: None)
    world = types.SimpleNamespace()
    return messaging._verify_loop(
        cfg, world, "t", _Obs(pane), None, PAYLOAD, 0.0, {"engine": engine}, ticker=_Ticker()
    )


def test_cxq_06_a_held_payload_is_a_queued_verdict_without_the_verify_window(iso, monkeypatch):
    import time

    t0 = time.monotonic()
    out, _ = _verify(iso, monkeypatch, _capture("QUEUED-PERF"), "codex", window=30)
    assert out == QUEUED
    assert time.monotonic() - t0 < 10  # far under the 30 s window, on a loaded box too


def test_cxq_07_without_the_block_or_for_another_engine_nothing_is_proven(iso, monkeypatch):
    assert _verify(iso, monkeypatch, _capture("CONSUMED-IDLE"), "codex")[0] == UNKNOWN
    # claude has no pending block: the same pane text proves nothing there
    assert _verify(iso, monkeypatch, _capture("QUEUED-PERF"), "claude")[0] == UNKNOWN
