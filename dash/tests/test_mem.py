#!/usr/bin/env python3
"""Dash memory: the transcript window is streamed (never held twice), the anchor window and the per-agent chat cache are bounded,
and the poller hands freed heap back. Run: python3 tests/test_mem.py"""

import _bootstrap  # isolate the host profile/DB before importing the app
import os, random, sys, tempfile, time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app, chat

bad = 0


def check(label, got, want):
    global bad
    ok = got == want
    bad += not ok
    print(
        f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}" + ("" if ok else f"  expected {want!r}")
    )


p = os.path.join(tempfile.mkdtemp(), "t.jsonl")
random.seed(3)
lines = [("x" * random.randint(0, 50) + str(i)).encode() for i in range(5000)]
open(p, "wb").write(b"\n".join(lines) + b"\n")
same = all(
    list(chat.iter_tail_lines(p, cap, blk)) == chat.tail_lines(p, cap)
    for cap in (700, 5000, 123457, 10**9)
    for blk in (7, 4096, 4 << 20)
)
check(
    "iter_tail_lines yields exactly tail_lines' lines for every window and block size", same, True
)
open(p, "wb").write(b"a\r\nb\r\nlast")
check(
    "CRLF and a final line without newline",
    list(chat.iter_tail_lines(p, 10**9, 2)),
    [b"a", b"b", b"last"],
)
open(p, "wb").write(b"")
check("an empty file yields nothing", list(chat.iter_tail_lines(p, 100)), [])

# the anchor window is dropped once idle; a fresh one stays
app._ACH.clear()
app._ACH[("old", 1, 1)] = (100.0, ["x"])
app._ACH[("new", 1, 1)] = (190.0, ["y"])
app.release_memory(now=200.0)
check(
    "release_memory drops an anchor window idle past ACH_TTL_S, keeps a warm one",
    sorted(k[0] for k in app._ACH),
    ["new"],
)
real = __import__("ctypes").CDLL


def nolibc(*a, **k):
    raise OSError("no glibc")


__import__("ctypes").CDLL = nolibc
try:
    app.release_memory(now=200.0)
    ok = True
except Exception:
    ok = False
finally:
    __import__("ctypes").CDLL = real
check("a libc without malloc_trim is not an error", ok, True)

# per-agent chat cache is bounded: simulate the insertion rule chat_payload uses
app._CHATC.clear()
for i in range(app.CHATC_MAX + 10):
    app._chatc_put(f"a{i}", (i, [], False))
app._chatc_put("a20", (0, [], False))  # re-stored: the youngest again
check("the per-agent chat cache holds at most CHATC_MAX entries", len(app._CHATC), app.CHATC_MAX)
check(
    "... the oldest stored are the ones evicted, a re-stored one survives",
    ("a0" in app._CHATC, "a20" in app._CHATC, f"a{app.CHATC_MAX + 9}" in app._CHATC),
    (False, True, True),
)
sys.exit(1 if bad else 0)
