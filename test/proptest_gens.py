"""Property-test harness: hypothesis profiles and the shared generators (dev-only dependency).

Import this module BEFORE using `@given`: it registers and loads the profile.

PROFILES (pick with HYPOTHESIS_PROFILE, else CCT_PROP_PROFILE, default `gate`):
  gate  derandomized, no example database, no deadline, 25 examples: the same examples on every
        run and host, so the 100 % coverage gate stays deterministic and nothing is written to disk.
        Every past bug is a pinned `@example(...)` on its property, run first.
  deep  random seed (printed on failure), 3,000 examples: weekly / before a STABLE tag, with
        `-m deep` (the `deep` marker is deselected by pyproject's addopts everywhere else).
  nightly  random seed, 5,000 examples of every property: `HYPOTHESIS_PROFILE=nightly`.

RULES that keep this safe for the gate: never draw a value whose range depends on a file size, a
pid or the clock (hypothesis raises FlakyStrategyDefinition); no fixture-scoped state inside
`@given` unless the test tidies at the start of each example.
"""

import os

from hypothesis import settings
from hypothesis import strategies as st

settings.register_profile(
    "gate", derandomize=True, database=None, deadline=None, max_examples=25, print_blob=True
)
settings.register_profile("deep", database=None, deadline=None, max_examples=3000, print_blob=True)
settings.register_profile(
    "nightly", database=None, deadline=None, max_examples=5000, print_blob=True
)
settings.load_profile(
    os.environ.get("HYPOTHESIS_PROFILE") or os.environ.get("CCT_PROP_PROFILE", "gate")
)

# -- protocol atoms: bytes a TERMINAL sends on its own, never a human keystroke -----------------
FOCUS = st.sampled_from([b"\x1b[I", b"\x1b[O"])
CPR = st.builds(lambda r, c: b"\x1b[%d;%dR" % (r, c), st.integers(1, 300), st.integers(1, 300))
DA = st.sampled_from([b"\x1b[?1;2c", b"\x1b[?62;22c", b"\x1b[>0;276;0c"])
X10_MOUSE = st.builds(
    lambda a, b, c: b"\x1b[M" + bytes([a, b, c]),
    st.integers(32, 126),
    st.integers(33, 126),
    st.integers(33, 126),
)
SGR_MOUSE = st.builds(
    lambda b, x, y, f: b"\x1b[<%d;%d;%d%s" % (b, x, y, f),
    st.integers(0, 66),
    st.integers(1, 300),
    st.integers(1, 300),
    st.sampled_from([b"M", b"m"]),
)
OSC_REPLY = st.builds(
    lambda n, body, end: b"\x1b]%d;%s%s" % (n, body, end),
    st.sampled_from([10, 11, 4]),
    st.sampled_from([b"rgb:1e1e/1e1e/1e1e", b"?"]),
    st.sampled_from([b"\x07", b"\x1b\\"]),
)
KEY_RELEASE = st.builds(lambda c: b"\x1b[%d;1:3u" % c, st.integers(97, 122))
PROTOCOL = st.one_of(FOCUS, CPR, DA, X10_MOUSE, SGR_MOUSE, OSC_REPLY, KEY_RELEASE)

# -- human atoms -------------------------------------------------------------------------------
TEXT = st.text(
    st.characters(codec="utf-8", exclude_categories=["Cc", "Cs"]), min_size=1, max_size=6
).map(lambda s: s.encode())
TRICKY = st.sampled_from([b"[", b"O", b"I", b"[O", b"[I", b"M", b"]", b"~", b"200~", b";"])
EDIT = st.sampled_from([b"\x7f", b"\x08"])
SUBMIT = st.sampled_from([b"\r", b"\n", b"\x15", b"\x03"])
PASTE = st.builds(
    lambda t: b"\x1b[200~" + t + b"\x1b[201~",
    st.binary(max_size=12).filter(lambda b: b"\x1b" not in b),
)
HUMAN = st.one_of(TEXT, TRICKY, EDIT, SUBMIT, PASTE)


@st.composite
def chunked(draw, atoms, min_atoms=0, max_atoms=12):
    """(stream, cuts): a byte stream built of atoms plus a sorted list of read boundaries."""
    parts = draw(st.lists(atoms, min_size=min_atoms, max_size=max_atoms))
    data = b"".join(parts)
    cuts = sorted(draw(st.sets(st.integers(0, len(data)), max_size=8))) if data else []
    return data, cuts


def split(data, cuts):
    """The stream cut at the given read boundaries (empty reads dropped)."""
    out, last = [], 0
    for c in [*cuts, len(data)]:
        if c > last:
            out.append(data[last:c])
            last = c
    return out


# -- bug-class properties (test/test_prop_<area>.py): one property per CLASS of fixed bug --------
# Explicit settings, so a bug property costs the same under every profile: derandomized, nothing
# written, a bounded example count and a per-example deadline far above the pure code under test.
BUGPROP = settings(derandomize=True, database=None, deadline=2000, max_examples=60)

# -- send bodies: text that looks like cct's own pane markup -----------------------------------
AGENT = st.from_regex(r"[a-z][a-z0-9-]{0,11}", fullmatch=True)
PLAIN = st.text(st.characters(codec="utf-8", exclude_categories=["Cc", "Cs"]), max_size=8)
MARKUP = st.sampled_from(["[from ", "[from human]", "[", "]", "\\", "\n", "\t", " ", "\n[from "])
STAMP = AGENT.map(lambda name: f"[from {name}] ")
BODY = st.lists(st.one_of(PLAIN, MARKUP, STAMP), min_size=1, max_size=8).map("".join)
BODY = BODY.filter(str.strip)
# what a paste must never carry: C0 / DEL other than tab and newline, and a non-UTF-8 argv byte
# (Python hands it over as a lone surrogate)
CTRL = st.sampled_from([chr(c) for c in [*range(32), 127] if chr(c) not in "\t\n"])
BAD_BYTE = st.integers(0xDC80, 0xDCFF).map(chr)

# -- queues: a backlog of rows for a few targets, some of which refuse (transient) --------------
TARGETS = st.sampled_from(["a", "b", "c"])
BACKLOG = st.lists(TARGETS, min_size=2, max_size=9)
REFUSING = st.sets(TARGETS, max_size=2)
