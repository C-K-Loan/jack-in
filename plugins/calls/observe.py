"""What the panes of live agents show, as ONE word each, within a time budget.

An agent's own status is a note it wrote, often hours ago; its pane is what it does now. This
module only reads: the frames `cct who` takes and the classifier the monitor uses. Its caller hands
it the names a call may know, so the pane of a private agent is never captured.
"""

from __future__ import annotations

import contextlib
import threading
import time
from typing import TYPE_CHECKING

from cct import framed, monitor
from cct.resolve import World

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cct.config import Config

BUDGET_S = 3.0  # what one answer may spend on panes; the dash gives the whole command RUN_S
GROUP = 8  # frames of one tmux command: a batch of all panes is refused, and one bad pane spoils it
UNKNOWN = "unknown"
GONE = "gone"
# The classifier's words in the five a call hears. Any other, a new one too, is `unknown`, and the
# word itself goes nowhere.
WORDS = {
    "cooking": "working",
    "compacting": "working",
    "idle": "idle",
    "idle_bg": "idle",
    "input_busy": "idle",
    "blocked": "blocked",
    "wedged": "blocked",
    "needs_login": "blocked",
    "usage_capped": "blocked",
    "rate_limited": "blocked",
    "dead-pane": GONE,
}


def states(cfg: Config, names: Sequence[str], budget_s: float = BUDGET_S) -> dict[str, str]:
    """{agent: its word} for as many of `names`, in this order, as the budget allows.

    A name that is not in the answer was not read in time. One pane can hang, so a thread reads;
    once the time is up it starts nothing more, and what it still finds is dropped.
    """
    end = time.monotonic() + budget_s
    seen: dict[str, str] = {}
    lock = threading.Lock()

    def read() -> None:
        world = World(cfg)
        with contextlib.suppress(Exception):  # without it each pane is read on its own
            world = framed.framed_world(world)
        for i in range(0, len(names), GROUP):
            if time.monotonic() >= end:
                return
            group = list(names[i : i + GROUP])
            if isinstance(world.tmux, framed.FrameTmux):
                # its error may quote a pane, so it goes nowhere; the group is read pane by pane
                with contextlib.suppress(Exception):
                    world.tmux.prefetch(group)
            for name in group:
                if time.monotonic() >= end:
                    return
                word = _word(cfg, world, name)
                with lock:
                    seen[name] = word

    reader = threading.Thread(target=read, name="calls-observe", daemon=True)
    reader.start()
    reader.join(budget_s)
    with lock:
        return dict(seen)


def _word(cfg: Config, world: World, name: str) -> str:
    try:
        return WORDS.get(monitor.classify(cfg, world, name), UNKNOWN)
    except Exception:  # noqa: BLE001 one unreadable pane is unknown, and its error may quote the pane
        return UNKNOWN
