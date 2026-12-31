"""One snapshot's read-only tmux view (`FrameTmux`): each question is asked of tmux once.

Moved verbatim out of `cct/top.py` (which still uses it under its old names), so that `cct who`
can use it without importing the curses dashboard. Nothing here knows about a verb: a caller
wraps its `World` with `framed_world` for ONE pass over the panes and drops it afterwards.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any, cast

from .tmuxctl import Frame, Tmux

if TYPE_CHECKING:
    from collections.abc import Callable

    from .resolve import World

__all__ = ["FrameTmux", "framed_world"]

_FMT_DEAD = "#{pane_dead}"
_FMT_CURSOR = "#{cursor_x},#{cursor_y}"
_FMT_PID = "#{pane_pid}"  # `inbound.detect` reads these two of every live row
_FMT_PATH = "#{pane_current_path}"
_FRAMED_FMTS = (_FMT_DEAD, _FMT_CURSOR, _FMT_PID, _FMT_PATH)


class FrameTmux:
    """One snapshot's read-only tmux view: the same question is asked of tmux once.

    Classifying one live row asked tmux the same things several times over (`pane_dead` twice,
    `capture-pane` three times, `has-session` and a display each: ~9 spawns, ~380 per
    `cct top --json` on a 42-session box). The rows are classified within the same instant, so
    one answer per (question, session) per snapshot is what a single pass should see anyway.
    Only plain reads are cached; anything else (send-keys, kill, ...) passes straight through, and
    the object lives for ONE snapshot, never across ticks.
    """

    def __init__(self, tmux: Tmux) -> None:
        """Wrap `tmux` for one snapshot: an empty memo that is never reused."""
        self._tmux = tmux
        self._memo: dict[tuple[Any, ...], Any] = {}

    def __getattr__(self, attr: str) -> Any:
        """Everything that is not a plain read goes to the wrapped Tmux, unmemoised."""
        return getattr(self._tmux, attr)

    def _once(self, key: tuple[Any, ...], read: Callable[[], Any]) -> Any:
        if key not in self._memo:
            self._memo[key] = read()
        return self._memo[key]

    def has_session(self, name: str) -> bool:
        """Is `name` a live session, from the snapshot's one session list."""
        # ONE `list-sessions` answers every row's `has-session -t =name` (an exact name match).
        sessions = self._once(("sessions",), lambda: set(self._tmux.list_session_names()))
        return name in sessions

    def prefetch(self, names: list[str]) -> None:
        """Take every named pane's frame in ONE tmux exec (None: each pane reads its own)."""
        got = self._tmux.frames(names)
        for name, fr in (got or {}).items():
            self._memo[("frame", name)] = fr

    def _frame(self, name: str) -> Frame | None:
        """The pane's whole classify read (dead, cursor, visible, visible+SGR) in ONE tmux exec.

        Finding 4: 4-5 spawns per live row became one. None (session gone, odd output) sends each
        question down its own single read below, so a failure keeps the behaviour it always had.
        """
        return cast("Frame | None", self._once(("frame", name), lambda: self._tmux.frame(name)))

    def frame(self, name: str, scrollback: int | None = None) -> Frame | None:
        """`classify` asks for the frame by this name: it gets the snapshot's (prefetched) one.

        Without this the wrapper handed `frame` straight to the real tmux, so a snapshot paid
        the one batch exec AND one exec per live row. A scrollback frame is not in the batch
        and keeps its own read.
        """
        if scrollback:
            return self._tmux.frame(name, scrollback)
        return self._frame(name)

    def capture_pane(self, name: str, scrollback: int | None = None) -> str:
        """The visible pane from the frame; a scrollback capture keeps its own read."""
        fr = None if scrollback else self._frame(name)
        if fr is not None:
            return fr.plain
        return str(
            self._once(("cap", name, scrollback), lambda: self._tmux.capture_pane(name, scrollback))
        )

    def capture_pane_esc(self, name: str) -> str:
        """The visible pane with SGR escapes, from the frame."""
        fr = self._frame(name)
        if fr is not None:
            return fr.esc
        return str(self._once(("esc", name), lambda: self._tmux.capture_pane_esc(name)))

    def display(self, name: str, fmt: str) -> str:
        """A format the frame carries is answered from it; any other is one read per snapshot."""
        fr = self._frame(name) if fmt in _FRAMED_FMTS else None
        if fr is not None:
            if fmt == _FMT_PID:
                return fr.pid
            if fmt == _FMT_PATH:
                return fr.path
            if fmt == _FMT_DEAD:
                return "1" if fr.dead else "0"
            return f"{fr.cursor[0]},{fr.cursor[1]}" if fr.cursor else ","
        return str(self._once(("disp", name, fmt), lambda: self._tmux.display(name, fmt)))

    # These two are defined on Tmux in terms of `self.display`; rebinding them to this object
    # makes them share the display memo above instead of spawning their own.
    def pane_dead(self, name: str) -> bool:
        """`Tmux.pane_dead` over this object's `display`."""
        return Tmux.pane_dead(self, name)  # type: ignore[arg-type]

    def cursor(self, name: str) -> tuple[int, int] | None:
        """`Tmux.cursor` over this object's `display`."""
        return Tmux.cursor(self, name)  # type: ignore[arg-type]


def framed_world(world: World) -> World:
    """`world` with its tmux reads memoised for ONE snapshot (real Tmux only; fakes keep theirs)."""
    if not isinstance(world.tmux, Tmux):
        return world
    framed = copy.copy(world)
    framed.tmux = FrameTmux(world.tmux)  # type: ignore[assignment]
    return framed
