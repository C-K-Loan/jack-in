"""A tiny full-screen viewer for the fleet report: no `less`, no modes, five keys.

A top line (the title), the body, and a bottom bar that is always visible. Only
q/Esc (close), the arrow and PageUp/PageDown keys (scroll) and r (refresh) do anything; every
other key is ignored. It re-renders when the terminal is resized and refreshes by itself every
`REFRESH_SECS`. Plain termios and ANSI, stdlib only; `view` takes its keys, size and output as
arguments so it runs against a pty in tests.
"""

from __future__ import annotations

import contextlib
import os
import select
import shutil
import sys
import termios
import time
import tty
from collections.abc import Callable, Iterator
from typing import TextIO

__all__ = ["BAR", "REFRESH_SECS", "parse_key", "run", "tty_keys", "view"]

BAR = "q/Esc close · ↑↓ PgUp/PgDn scroll · r refresh · Alt+Shift+R split view"
REFRESH_SECS = 10.0
_TICK = 0.25  # how often a quiet loop looks at the clock and the terminal size
_ESC_WAIT = 0.05  # a lone Esc is a key; Esc + more bytes inside this is one escape sequence
_KEYS = {
    b"q": "q",
    b"r": "r",
    b"\x1b[A": "up",
    b"\x1b[B": "down",
    b"\x1bOA": "up",
    b"\x1bOB": "down",
    b"\x1b[5~": "pgup",
    b"\x1b[6~": "pgdn",
    b"\x1b": "esc",
}
Source = Callable[[int, bool], "tuple[str, str]"]  # (width, force) -> (title, body)


def parse_key(raw: bytes) -> str:
    """The name of the key `raw` spells; '' for anything the viewer ignores."""
    return _KEYS.get(raw, "")


def tty_keys(fd: int) -> Callable[[float], str | None]:
    """A key reader on `fd`: name, '' (ignored key), None (timeout) or 'eof'."""

    def read(timeout: float) -> str | None:
        if not select.select([fd], [], [], timeout)[0]:
            return None
        raw = os.read(fd, 32)
        if not raw:
            return "eof"
        if raw == b"\x1b" and select.select([fd], [], [], _ESC_WAIT)[0]:
            raw += os.read(fd, 32)
        return parse_key(raw)

    return read


def _fit(text: str, width: int) -> str:
    return text[:width].ljust(width)


def _draw(out: TextIO, title: str, lines: list[str], top: int, size: tuple[int, int]) -> int:
    """Paint one frame; returns the (clamped) first visible line."""
    cols, rows = size
    height = max(1, rows - 2)
    top = max(0, min(top, len(lines) - height))
    parts = [f"\x1b[1;1H\x1b[7m{_fit(title, cols)}\x1b[0m"]
    for i in range(height):
        row = lines[top + i] if top + i < len(lines) else ""
        parts.append(f"\x1b[{i + 2};1H{row}\x1b[0m\x1b[K")
    parts.append(f"\x1b[{rows};1H\x1b[7m{_fit(BAR, cols)}\x1b[0m")
    out.write("".join(parts))
    out.flush()
    return top


def view(
    source: Source,
    keys: Callable[[float], str | None],
    out: TextIO,
    size: Callable[[], tuple[int, int]],
    clock: Callable[[], float] = time.monotonic,
    stamp: Callable[[], float] = lambda: 0.0,
) -> None:
    """Show `source(width, force)` until q/Esc; see the module docstring for the keys.

    `stamp()` is polled every tick: when it moves (the cache was refreshed behind the view) the
    view re-reads the source, so an update shows without a key press.
    """
    seen = stamp()
    cur = size()
    title, body = source(cur[0], False)
    lines, top, last = body.split("\n"), 0, clock()
    out.write("\x1b[2J")
    while True:
        top = _draw(out, title, lines, top, cur)
        key = keys(_TICK)
        now, new = clock(), size()
        if key in ("q", "esc", "eof"):
            return
        step = max(1, new[1] - 3)
        top += {"up": -1, "down": 1, "pgup": -step, "pgdn": step}.get(key or "", 0)
        moved = stamp()
        if key == "r" or new != cur or moved != seen or now - last >= REFRESH_SECS:
            if new != cur:
                out.write("\x1b[2J")
            cur, last, seen = new, now, moved
            title, body = source(cur[0], key == "r")
            lines = body.split("\n")


@contextlib.contextmanager
def _raw(fd: int, out: TextIO) -> Iterator[None]:
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    out.write("\x1b[?1049h\x1b[?25l")  # own screen, no cursor
    out.flush()
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        out.write("\x1b[?25h\x1b[?1049l")
        out.flush()


def _term_size() -> tuple[int, int]:
    s = shutil.get_terminal_size((100, 24))
    return s.columns, s.lines


def run(
    source: Source,
    fd: int = 0,
    out: TextIO | None = None,
    stamp: Callable[[], float] = lambda: 0.0,
) -> bool:
    """Run the viewer on the terminal `fd`; False (nothing shown) when `fd` is not a terminal."""
    out = sys.stdout if out is None else out
    try:
        with _raw(fd, out):
            view(source, tty_keys(fd), out, _term_size, stamp=stamp)
    except termios.error:
        return False
    return True
