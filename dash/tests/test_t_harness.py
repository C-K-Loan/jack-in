#!/usr/bin/env python3
"""The shared `check` (dash/tests/_t.py) prints exactly what the per-script copies printed, and exits
like them. Pins the two output families byte for byte. Run: python3 tests/test_t_harness.py"""
import _bootstrap  # noqa: F401  (sandbox paths and HOME)
import contextlib
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _t

bad = 0


def say(label, got, want):
    global bad
    ok = got == want
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {got!r} expected {want!r}")


def out(fn, *a):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(*a)
    return buf.getvalue()


gw = _t.checker("gw", width=10, cut=40)
say("gw pass line", out(gw, "lab", 1, 1), "ok   lab        -> 1\n")
say("gw fail line", out(gw, "lab", 1, 2), "FAIL lab        -> 1   expected 2\n")
say("gw cut applies to the got part only", out(gw, "lab", "x" * 99, "x" * 99), "ok   lab        -> '" + "x" * 20 + "\n")
say("gw want defaults to True", out(gw, "t", True), "ok   t          -> True\n")
req = _t.checker("gw", width=3, want_default=False)
try:
    req("t", True)
    say("a required want is required", "accepted", "TypeError")
except TypeError:
    say("a required want is required", "TypeError", "TypeError")
oe = _t.checker("oe")
say("oe pass", out(oe, "lab", True), "ok   lab \n")
say("oe fail shows the extra", out(oe, "lab", False, "why"), "FAIL lab why\n")
arrow = _t.checker("oe", extra="arrow")
say("oe arrow", out(arrow, "lab", 0, "why"), "FAIL lab -> why\n")
rep = _t.checker("oe", extra="repr", n=6, coerce=True)
say("oe repr is cut to n", out(rep, "lab", [], "abcdefghij"), "FAIL lab 'abcde\n")
fv = _t.checker("fv")
say("fv fail", out(fv, "lab", 1, 2), "FAIL lab -> 1 expected 2\n")
say("the counter counts failures", (gw.bad, oe.bad, fv.bad), (1, 1, 1))
try:
    gw.finish()
    say("finish exits 1 after a failure", "returned", "SystemExit(1)")
except SystemExit as e:
    say("finish exits 1 after a failure", e.code, 1)
try:
    _t.checker("gw", width=1).finish()
    say("finish exits 0 when clean", "returned", "SystemExit(0)")
except SystemExit as e:
    say("finish exits 0 when clean", e.code, 0)
print("\nall passed" if not bad else f"\n{bad} FAILED")
sys.exit(1 if bad else 0)
