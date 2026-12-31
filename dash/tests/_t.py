"""Shared preamble for the dash test scripts: ONE `check()` that prints byte-for-byte what each
script's own copy printed (WO-T1, 2026-12-08).

The scripts are standalone (`python3 tests/test_x.py`), print `ok ...` / `FAIL ...` per check and
exit 1 on any failure; the gate scripts and `run_sharded.py` grep those lines, so the formats below
are kept EXACTLY as the 200-odd copies had them. Two families:

  checker("oe", extra=...)   check(label, ok, extra="")        prints `ok   label` / `FAIL label extra`
  checker("gw", width=W, ...) check(label, got, want=True)     prints `ok   label:W -> got!r` ...

    check = _t.checker("gw", width=84, cut=210)   # replaces the def + the `bad = 0`
    ...
    check.finish()                                # exits 1 when any check failed
"""

from __future__ import annotations

import sys
from typing import Any, Callable


class _Check:
    """A check function with a failure counter (`.bad`) and the standard footer (`.finish()`)."""

    def __init__(self, fn: Callable[..., None]) -> None:
        self.fn = fn
        self.bad = 0

    def __call__(self, *args: Any, **kw: Any) -> None:
        self.fn(self, *args, **kw)

    def finish(self) -> None:
        """Exit 1 when any check failed, else 0 (the footer most scripts had)."""
        sys.exit(1 if self.bad else 0)


def checker(
    kind: str,
    *,
    extra: str = "raw",
    n: int = 300,
    coerce: bool = False,
    width: int = 0,
    cut: int = 0,
    sep: str = "   expected ",
    want_default: bool = True,
) -> _Check:
    """A `check` with the exact output format of one of the scripts' former local definitions.

    kind "oe": `check(label, ok, extra="")`; `extra` is how a failure shows it: "raw" (as is),
    "arrow" (`-> {extra}`), "repr" (`repr(extra)[:n]`); `coerce` = `ok = bool(ok)` first.
    kind "fv": `check(label, got, want)` printing `-> got expected want` after a failing label.
    kind "gw": `check(label, got, want=True)` (`want_default=False`: want is required); the line is
    `ok  ` / `FAIL` + label padded to `width` + ` -> got!r`, cut to `cut` chars when `cut`, then on a
    failure `sep` + `want!r`.
    """
    if kind == "fv":  # check(label, got, want): `ok   label` / `FAIL label -> got expected want`

        def fv(self: _Check, label: str, got: Any, want: Any) -> None:
            ok = got == want
            self.bad += not ok
            print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {got!r} expected {want!r}")

        return _Check(fv)
    if kind == "oe":

        def oe(self: _Check, label: str, ok: Any, extra_: Any = "") -> None:
            if coerce:
                ok = bool(ok)
            self.bad += not ok
            shown = {"raw": extra_, "arrow": f"-> {extra_}", "repr": repr(extra_)[:n]}[extra]
            print(("ok   " if ok else "FAIL ") + label, "" if ok else shown)

        return _Check(oe)

    def gw(self: _Check, label: str, got: Any, want: Any = True) -> None:
        ok = got == want
        self.bad += not ok
        line = f"{'ok  ' if ok else 'FAIL'} {label:{width}} -> {got!r}"
        print((line[:cut] if cut else line) + ("" if ok else f"{sep}{want!r}"))

    def gw_required(self: _Check, label: str, got: Any, want: Any) -> None:
        gw(self, label, got, want)

    return _Check(gw if want_default else gw_required)
