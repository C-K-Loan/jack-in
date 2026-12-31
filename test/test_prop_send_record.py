"""W6 property: whatever order the writers and `--status` come in, a send record only moves
forward, a done record keeps its rc, and a dead sender's record ends with an rc."""

import io
import os
import shutil
import tempfile
from contextlib import nullcontext, redirect_stdout

import proptest_gens  # noqa: F401  -- loads the hypothesis profile
from hypothesis import example, given
from hypothesis import strategies as st

from cct import outbox, sendasync, sendledger
from cct.config import Config

DEAD = 2**22 + 12345
ORDER = ("queued", "open", "entered", "closed", "done")
OPS = ("enter", "park", "interrupted", "close", "replayed", "giveup", "finish", "kill", "status")


def _apply(cfg, mid, op, cli):
    wrap = sendledger.wrapped if cli else nullcontext
    if op == "enter":
        outbox.mark_entered(cfg, "t", mid)
    elif op == "park":
        with wrap():
            outbox.park(cfg, "t", mid)
    elif op == "interrupted":
        with wrap():
            outbox.interrupted(cfg, mid)
    elif op == "close":
        with wrap():
            outbox.close(cfg, "t", mid, "confirmed", 0)
    elif op == "replayed":
        outbox.close(cfg, "t", mid, outbox.CONFIRMED, replay=True)
    elif op == "giveup":
        outbox.close(cfg, "t", mid, "undelivered-final", 3, replay=True)
    elif op == "finish":
        sendledger.finish(cfg, mid, 5)
    elif op == "kill":
        sendledger._update(cfg, mid, pid=DEAD)
    else:
        with redirect_stdout(io.StringIO()):
            sendasync.status(cfg, mid, [])


@example(ops=["kill", "enter", "replayed"], cli=True)  # replayed, never got an rc
@example(ops=["park", "finish", "giveup"], cli=True)  # done walked back to closed
@example(ops=["park", "kill", "status"], cli=False)  # parked in-process: no rc
@given(ops=st.lists(st.sampled_from(OPS), max_size=7), cli=st.booleans())
def test_records_only_move_forward_and_end_with_an_rc(ops, cli):
    tmp = tempfile.mkdtemp()
    try:
        cfg = Config.from_env({"HOME": tmp, "CCT_DIR": os.path.join(tmp, "cct")})
        mid = sendledger.plan()
        outbox.open_row(cfg, "t", sender="s", text="m", pane_text="m")
        seen = [sendledger.load(cfg, mid)]
        for op in ops:
            _apply(cfg, mid, op, cli)
            seen.append(sendledger.load(cfg, mid))
        for a, b in zip(seen, seen[1:]):
            assert ORDER.index(b["state"]) >= ORDER.index(a["state"])
            assert a["state"] != "done" or (b["state"], b["rc"]) == ("done", a["rc"])
        # the sender is gone and whatever was in flight has been replayed
        for op in ("kill", "replayed", "status"):
            _apply(cfg, mid, op, cli)
        last = sendledger.load(cfg, mid)
        assert last["state"] == "done" and isinstance(last["rc"], int)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
