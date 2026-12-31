"""Bug-class properties: a value set in a session's environment arrives as it was given (#1203).

#1203 moved secrets off the tmux command line: `set_session_env` hands a secret to tmux as a
quoted command on stdin (`tmuxctl._tq` does the quoting) and anything else as an argv word. Both
ways pass through a tmux parser, and that is the part a generated value can break: a `$`, a
quote, a backslash or a `#{...}` in a token must reach the process a respawn starts exactly as
it went in.

Against a real tmux server and session (the test's own socket), for a generated value that is a
secret by its variable's name, by its prefix, or not at all, read back by a process started in
that session:

  T1  a value reads back byte for byte on either path, outside the shape below
  N3  a secret with a newline in it, a PEM key for one, keeps its lines
  N5  (expected failure) a secret that starts with `~`. tmux expands a leading tilde inside
      the double quotes `_tq` writes: `~/keys/id` arrives as a path under the server's home.
  N6  a value on the argv path that ends in `;` keeps it
"""

import os
import shlex

import pytest
from conftest import Iso
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import tmuxctl
from cct.tmuxctl import Tmux

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=120)
FEW = settings(derandomize=True, database=None, deadline=None, max_examples=20)

SESSION = "envprop"
TRAPS = st.sampled_from(
    ['"', "\\", "$", "$HOME", "${HOME}", "#{pane_id}", "#(date)", ";", "~", "%", "'", "\\n", "\t"]
)
PLAIN = st.text(st.characters(min_codepoint=32, max_codepoint=0x2FFF), max_size=6)
LINE = st.lists(st.one_of(TRAPS, PLAIN), max_size=6).map("".join)
PREFIX = st.sampled_from(["", "sk-", "ghp_", "eyJ"])
KEY = st.sampled_from(["PROP_PLAIN", "PROP_API_TOKEN"])


def _known_gap(key, value):
    """The shape recorded as N5: T1 leaves it out, it has its own test."""
    return tmuxctl.is_secret_env(key, value) and value.startswith("~")


VALUE = st.tuples(KEY, st.builds(str.__add__, PREFIX, LINE)).filter(lambda kv: not _known_gap(*kv))


@pytest.fixture(scope="module")
def tmux():
    box = Iso()
    server = Tmux(box.cfg)
    server.new_session_detached(SESSION, box.cfg.cct_dir, "sleep 600")
    yield server
    box.kill_server()


def _round_trip(tmux, key, value):
    """Set `key` in the session -> what a process started in that session finds there."""
    seen = os.path.join(tmux.cfg.cct_dir, "seen-by-a-process")
    tmux.set_session_env(SESSION, key, None)  # no value of an earlier example stays behind
    tmux.set_session_env(SESSION, key, value)
    tmux.run("run-shell", "-t", SESSION, f"printenv {key} > {shlex.quote(seen)}")
    with open(seen, encoding="utf-8") as fh:
        return fh.read().removesuffix("\n")


@BUGPROP
@given(VALUE)
@example(("PROP_API_TOKEN", 'a"b$c\\d'))
@example(("PROP_PLAIN", "sk-#{pane_id} ${HOME} ~ ; '"))
@example(("PROP_PLAIN", "$HOME ~ a;b \\; x"))
@example(("PROP_PLAIN", "two\nlines")).via("the argv path carries a newline")
@example(("PROP_API_TOKEN", ""))
def test_t1_a_value_reads_back_exactly(tmux, key_value):
    key, value = key_value

    assert _round_trip(tmux, key, value) == value


@FEW
@given(st.lists(LINE, min_size=2, max_size=4).map("\n".join))
@example("-----BEGIN KEY-----\nAAAA\n-----END KEY-----")
def test_n3_a_secret_with_a_newline_reads_back_exactly(tmux, value):
    assert _round_trip(tmux, "PROP_API_TOKEN", value) == value


@pytest.mark.xfail(strict=True, reason="N5: tmux expands a leading ~ inside the quotes of _tq")
@FEW
@given(st.sampled_from(["~", "~/keys/id", "~root/.ssh/id"]))
@example("~/keys/id")
def test_n5_a_secret_that_starts_with_a_tilde_reads_back_exactly(tmux, value):
    assert _round_trip(tmux, "PROP_API_TOKEN", value) == value


@FEW
@given(st.sampled_from(["a;", ";", "a;b;", "a\\;"]))
@example("a;")
def test_n6_a_plain_value_that_ends_in_a_semicolon_reads_back_exactly(tmux, value):
    assert _round_trip(tmux, "PROP_PLAIN", value) == value
