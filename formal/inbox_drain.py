"""Parked inbox (`cct send --on-wake`, cct/inbox.py drain): "a parked message is deleted only after
it was submitted". MODEL of the drain loop (inbox.py:247-286) and the residue guard it calls
(`messaging._inject(..., own=typed)` -> `_clear_or_recover_residue` -> `_own_remnant`,
messaging.py:673-750): text in the box that equals something THIS drain typed is "our own echo"
and is cleared before the next paste.

The drain runs right after a wake, the one moment the code itself documents a swallowed Enter
("WAKE-SUBMIT ... measured twice", messaging.py:2509-2515). The send path re-Enters its own
payload (layer 5); the drain has no such step and no look at the box before `clear()`.

  per row   residue check (own text is cleared), paste, Enter (may be EATEN: the text stays in
            the box, nothing is submitted), row counted as gone
  the end   `clear()` unlinks the inbox file

Property: delivered_or_kept   when the drain is over, every parked row was submitted or is still
                              in the file
FIX (work order W4): after each Enter look at the box; if the payload is still there re-Enter
once; if it still is, stop: that row and the later ones stay parked.

Run: python3 -m formal.inbox_drain
"""

from __future__ import annotations

from typing import NamedTuple

from formal import mc

ROWS = 2


class St(NamedTuple):
    i: int = 0  # next row
    pc: str = "residue"  # residue | paste | enter | check | done
    box: int = -1  # the row whose text sits in the input box (-1 empty)
    submitted: tuple = ()
    kept: tuple = ()  # rows still in the file after the drain
    eaten: int = 1  # how many Enters the just-woken pane may swallow
    retried: bool = False


def make_step(fix: bool):
    def step(s: St):
        if s.pc == "done":
            return
        if s.i >= ROWS:
            yield "clear(): the inbox file is unlinked", s._replace(pc="done")
        elif s.pc == "residue":
            if s.box >= 0:
                yield f"row {s.i}: box holds row {s.box}'s text: our own echo, cleared", s._replace(box=-1, pc="paste")
            else:
                yield f"row {s.i}: box empty", s._replace(pc="paste")
        elif s.pc == "paste":
            yield f"row {s.i}: paste", s._replace(box=s.i, pc="enter")
        elif s.pc == "enter":
            nxt = "check" if fix else "residue"
            adv = 0 if fix else 1
            yield f"row {s.i}: Enter, submitted", s._replace(box=-1, submitted=s.submitted + (s.i,), pc=nxt, i=s.i + adv)
            if s.eaten:
                yield f"row {s.i}: Enter EATEN", s._replace(eaten=s.eaten - 1, pc=nxt, i=s.i + adv)
        elif s.pc == "check":  # fix only
            if s.box < 0:
                yield f"row {s.i}: box is empty, row gone", s._replace(i=s.i + 1, pc="residue", retried=False)
            elif not s.retried:
                yield f"row {s.i}: still in the box, re-Enter", s._replace(pc="enter", retried=True)
            else:
                yield f"row {s.i}: still in the box: stop, keep rows {s.i}..", s._replace(kept=tuple(range(s.i, ROWS)), pc="done")

    return step


def delivered_or_kept(s: St) -> bool:
    return s.pc != "done" or all(r in s.submitted or r in s.kept for r in range(ROWS))


def test_today() -> None:
    """COUNTEREXAMPLE today (work order W4)."""
    r = mc.check([St()], make_step(False), {"delivered_or_kept": delivered_or_kept})
    mc.must_fail("inbox_drain today", r, "delivered_or_kept")
    print("   " + " ; ".join(label for label, _ in r.trace[1:]))


def test_fixed() -> None:
    """PROOF that the box check closes it, for one and for two swallowed Enters."""
    for eaten in (1, 2):
        mc.must_hold(f"inbox_drain with W4, {eaten} eaten", mc.check([St(eaten=eaten)], make_step(True), {"delivered_or_kept": delivered_or_kept}))


if __name__ == "__main__":
    test_today()
    test_fixed()
