"""Answer Claude Code's resume picker on the row the knob names (feature 12; messaging, monitor).

is_resume_picker(pane): True iff "resume from summary" and "resume full session as-is" both
appear, case-insensitively. answer_resume_picker(cfg, world, name) returns one outcome and raises
nothing of its own: "off" when cfg.auto_resume is not a key of ANSWER_TARGETS (nothing read or
sent), "private" (its fleet is private, or that cannot be read: the pane is not even captured),
"not-a-picker", "attended" (a person is attached, or that cannot be read), "unverified" (nothing
confirmed, dialog left up for a human), "answered".
ANSWER_TARGETS: "full" -> "Resume full session as-is" (row 2), "summary" -> "Resume from summary"
(row 1, preselected, so a bare Enter picks it). "Don't ask me again", a global preference, is
never a target. The selection is the bottom-most row whose stripped text starts with U+276F or
">"; if that row is not exactly one option of the menu (a draft below it, even one that holds a
label), or the input box is on screen, there is none: "unverified" before any key is sent.
Keys: only send_key("Down") and send_enter, never a blind Enter. Each Down waits up to 2.0 s,
polling every 0.1 s, for a DIFFERENT option to be marked; no move, or a refused Down or Enter,
is "unverified". Before EVERY key the attached check is asked again: a person's Up between our
Down and our Enter would confirm the lossy row. Enter goes only after an observed move, with the
target still marked on one last read, so an already-selected target costs a full lap (summary from
row 1: Down x3, Enter). At most len(options) + 1 = 4 Downs, then "unverified". No retry here.
Callers: monitor_pass calls it on state "blocked" or its "wedged" health overlay and prints the
outcome to stderr; send calls it at most once per send, only on "blocked", re-classifies after
"answered", else raises rc 2.
"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING

from . import engines, privacy

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = ["ANSWER_TARGETS", "answer_resume_picker", "is_resume_picker"]

# The picker's option list, in its shipped order.
_OPTION_LABELS = (
    "resume from summary",
    "resume full session as-is",
    "don't ask me again",
)

# Containment only, a cheap prefilter: a pane quoting the dialog (an editor, a transcript) has
# it too. What earns an Enter is a marked option row AND the selection observed to MOVE.
_SIGNATURE = ("resume from summary", "resume full session as-is")

ANSWER_TARGETS = {"full": "resume full session as-is", "summary": "resume from summary"}

# A whole option row after its marker: an optional number, the label, nothing but the tag behind it.
_OPTION_ROW = re.compile(
    r"(?:(\d+)[.)]\s*)?(" + "|".join(map(re.escape, _OPTION_LABELS)) + r")(?:\s*\(recommended\))?"
)

_MENU_END = re.compile(r"─{4}|enter to |esc to ")

_SELECTION_MARKERS = ("❯", ">")  # noqa: RUF001 the TUI's own selection glyph
# The picker wraps, so any row is reachable within one lap plus the liveness move.
_MAX_STEPS = len(_OPTION_LABELS) + 1
_STEP_TIMEOUT = 2.0  # per move, for the TUI to repaint


def is_resume_picker(pane: str) -> bool:
    """True only for THE resume picker: both option labels present in one pane."""
    low = (pane or "").lower()
    return all(label in low for label in _SIGNATURE)


def _option(row: str) -> re.Match[str] | None:
    """`row` (stripped, lower case) read as one option row, marked or not."""
    return _OPTION_ROW.fullmatch(row[1:].strip() if row.startswith(_SELECTION_MARKERS) else row)


def _siblings(rows: list[str], step: int) -> list[str]:
    """The option rows of one menu, walking `rows` from the marked one outwards.

    Up to two description rows may stand between two options; a rule or a key hint ends the menu.
    """
    out: list[str] = []
    gap = 0
    for row in rows[::step]:
        if _option(row):
            out.append(row)
            gap = 0
            continue
        gap += 1
        if gap > 2 or _MENU_END.search(row):
            break
    return out


def _fits_menu(rows: list[str], i: int) -> bool:
    """Is the marked option row `i` one of a menu's rows, in its place, and the only marked one?

    A draft that is exactly an option label is not: it stands alone below the menu's end, or the
    menu's own marker is among the rows above it, or its number does not continue theirs.
    """
    above, below = _siblings(rows[:i], -1), _siblings(rows[i + 1 :], 1)
    menu = [*reversed(above), rows[i], *below]
    if len(menu) < 2 or any(r.startswith(_SELECTION_MARKERS) for r in (*above, *below)):
        return False
    numbers = [opt[1] for r in menu if (opt := _option(r))]
    if not any(numbers):
        return True
    return all(numbers) and [int(n) for n in numbers] == sorted({int(n) for n in numbers})


def _marked_option(pane: str) -> str:
    """The selected option's label, or '' if none.

    The label, not the row text, so a repaint on the same row (a spinner) is not movement.
    Bottom-up, because the engine's prompt marker is the same glyph and scrollback holds
    prompt rows and stale picker frames above the live one. None while claude's input box is the
    bottom of the screen: then no menu is up, and what is marked is a draft.
    """
    if engines.live_composer("claude", (pane or "").splitlines()) is not None:
        return ""
    rows = [row for raw in (pane or "").splitlines() if (row := raw.strip().lower())]
    for i, row in reversed(list(enumerate(rows))):
        if not row.startswith(_SELECTION_MARKERS):
            continue
        # The bottom-most marked row decides. If it is not an option there is no selection:
        # climbing on would read an answered dialog in the scrollback above a live prompt.
        opt = _option(row)
        return opt[2] if opt and _fits_menu(rows, i) else ""
    return ""


def _wait_moved(world: World, name: str, previous: str, deadline: float) -> str:
    """Poll until a marked option DIFFERS from `previous`; `previous` at the deadline."""
    while True:
        marked = _marked_option(world.tmux.capture_pane(name))
        if marked and marked != previous:
            return marked
        if time.time() >= deadline:
            return previous
        time.sleep(0.1)


def _attended(world: World, name: str) -> bool:
    """Is a person attached to `name`? True as well when that cannot be read: then no key goes."""
    try:
        return world.tmux.has_human_client(name, unsure=True)
    except Exception:  # noqa: BLE001 an unreadable answer is "someone may be there"
        return True


def answer_resume_picker(  # noqa: PLR0911 a refusal ladder: each return is one named way to NOT confirm
    cfg: Config, world: World, name: str
) -> str:
    """Answer the resume picker for `name`; the outcomes are in the module header."""
    want = ANSWER_TARGETS.get(cfg.auto_resume, "")
    if not want:
        return "off"
    if privacy.may_be_private(cfg, name):
        return "private"
    pane = world.tmux.capture_pane(name)
    if not is_resume_picker(pane):
        return "not-a-picker"
    marked = _marked_option(pane)
    if not marked:
        return "unverified"  # the text is there, but nothing is SELECTED on an option row

    # Liveness before Enter: a static pane can show the marker on the target row forever,
    # so only a selection observed to move in response to our own Down is confirmed.
    proven_live = False
    for _ in range(_MAX_STEPS):
        if proven_live and want == marked:
            if _marked_option(world.tmux.capture_pane(name)) != want:
                return "unverified"  # someone or something moved it since: not ours to confirm
            if _attended(world, name):
                return "attended"
            return "answered" if world.tmux.send_enter(name) else "unverified"
        if _attended(world, name):
            return "attended"
        if not world.tmux.send_key(name, "Down"):
            return "unverified"
        moved = _wait_moved(world, name, marked, time.time() + _STEP_TIMEOUT)
        if moved == marked:
            return "unverified"  # it did not move: a picture, or a TUI that is not listening
        proven_live, marked = True, moved
    return "unverified"
