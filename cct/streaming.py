"""Busy-while-streaming for engines whose reply paints no marker (`Engine.silent_stream`).

goose and aider show a spinner only BEFORE the first token. While the reply streams the pane is
plain text: no busy word, no composer row. The marker ladder in `engines.classify` therefore
reads `blocked` (no composer) or `input_busy` (the echoed `> prompt` row) for the whole stream,
and a human or a dashboard sees a working agent as stuck.

The extra signal is the pane itself: tmux's `window_activity` (the epoch of the last output),
the same clock the reaper uses. MEASURED on goose 1.60.2 and aider 0.86.2 against a loopback
model that streams one word every ~4 s: during a stream the activity age stayed at 0-3 s, idle
panes aged without bound (14 s, 18 s ...). Their stores are no help: aider's history file and
goose's sqlite WAL are written only when the turn ends (both measured, ~25 s into a 25 s reply).

Only a pane the ladder already calls `blocked` / `input_busy` is promoted, so a finished turn
(composer painted, `idle`), a dialog that stopped changing and a dead pane keep their verdict.
A human typing into a box also moves the pane: the answer is then `cooking` for a few seconds,
which makes cct wait, never type.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from . import engines

if TYPE_CHECKING:
    from .tmuxctl import Tmux

# Seconds of pane silence after which a stream is over. Above the slowest measured gap between
# streamed words (~4 s), below a human's patience; tmux reports whole seconds.
STREAM_WINDOW_S = 6.0
_PROMOTED = ("blocked", "input_busy")


def promote(tmux: Tmux, name: str, engine_name: str, state: str, now: float | None = None) -> str:
    """`cooking` for a silent-stream engine whose pane printed in the last STREAM_WINDOW_S."""
    eng = engines.ENGINES.get(engine_name or "")
    if not (eng and eng.silent_stream) or state not in _PROMOTED:
        return state
    act = getattr(tmux, "window_activity", lambda _n: None)(name)
    if act is None:
        return state
    return "cooking" if (time.time() if now is None else now) - act < STREAM_WINDOW_S else state
