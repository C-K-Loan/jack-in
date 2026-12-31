"""#1189: a pen refusal that typed NOTHING must leave the replayed row queued, never `entered`."""

import pytest

from cct import outbox, ptyhost


def test_carry_leaves_a_never_typed_row_open(iso):
    cfg = iso.cfg
    mid = outbox.open_row(cfg, "t", sender="a", text="hi", pane_text="[from a] hi")

    def deliver(_text):  # the face refused before any byte: nothing was typed
        raise ptyhost.PenRefusedError("pen refused (inject-busy)", "inject-busy")

    with pytest.raises(ptyhost.PenRefusedError):
        outbox._carry(cfg, "t", mid, "[from a] hi", deliver)
    (row,) = outbox.inflight(cfg, "t")
    assert row["state"] == outbox.OP_OPEN, "journal claims the payload MAY be in the engine"


def test_carry_keeps_an_unknown_failure_entered(iso):
    """Any other error may have typed: the row stays `entered` (no false 'nothing typed')."""
    cfg = iso.cfg
    mid = outbox.open_row(cfg, "t", sender="a", text="hi", pane_text="[from a] hi")

    def deliver(_text):
        raise outbox.CctError("boom", 3)

    with pytest.raises(outbox.CctError, match=r"^boom$"):
        outbox._carry(cfg, "t", mid, "[from a] hi", deliver)
    (row,) = outbox.inflight(cfg, "t")
    assert row["state"] == outbox.OP_ENTERED
