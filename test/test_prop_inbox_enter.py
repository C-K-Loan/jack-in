"""Bug-class properties: the inbox drain never presses Enter on text it did not type (#1126).

After the drain types a parked message it checks whether the Enter was swallowed, and presses
Enter once more when its own text is still in the input box. Before #1126 "its own text" meant any
SUBSTRING of the payload, so a human's `ok` in the box of an agent that had just been sent a
message with "ok" in it was submitted for them (#1120).

The real `_swallowed` and the real `drain` run here against a fake pane whose input box holds a
generated text: the payload itself (as typed, re-wrapped by the pane, or only its visible tail),
a collapsed-paste chip, or text the drain never typed (a human's words, a piece of the payload,
the payload with keystrokes after it, a paste chip that counts another length):

  E1  text the drain did not type gets no Enter, with or without a human attached, and is left
      in the box as it was
  E2  with a human attached only a box that is EXACTLY the payload (or its chip) is re-Entered:
      a visible tail alone is not proof enough
  E3  the drain's own unsubmitted text gets exactly ONE more Enter, and the answer is whether it
      is still in the box afterwards
  E4  a drain whose target's box holds foreign text after each typed row presses nothing, and
      still counts its rows as delivered
"""

import itertools
import types
from unittest.mock import patch

import pytest
from conftest import Iso
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st

from cct import inbox, messaging

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=80)

WORD = st.text("abcdefghijklmnopqrstuvwxyz0123456789.,:!?", min_size=1, max_size=9)
BODY = st.lists(WORD, min_size=1, max_size=14).map(" ".join)
PAYLOAD = BODY.map(lambda body: f"[from peer] {body}")
HUMAN = st.lists(st.text("ABCDEFGHIJKLMNOPQRSTUVWXYZ", min_size=1, max_size=6), min_size=1).map(
    " ".join
)
CLAUDE_CHIP = st.builds(
    lambda n, lines: f"[Pasted text #{n}{lines}]",
    st.integers(1, 99),
    st.sampled_from(["", " +1 line", " +12 lines"]),
)

_names = itertools.count()


class Pane:
    """An idle pane whose input box holds `box`; the first `eats` Enters are swallowed."""

    def __init__(self, box, *, eats=0, human=False, vibe=False):
        self.box, self.eats, self.human, self.vibe = box, eats, human, vibe
        self.enters = 0

    def has_human_client(self, _name):
        return self.human

    def capture_pane(self, _name, scrollback=0):
        if self.vibe:
            rule = "─" * 40
            return f"  Done.\n{rule} Mistral Large 4[high] |\n> {self.box}\n{rule}\n← sessions\n"
        return f"─────\n ❯ {self.box}\n─────\n"

    def send_enter(self, _name):
        self.enters += 1
        self.eats -= 1
        if self.eats < 0:
            self.box = ""
        return True


def _no_sleep(_seconds):
    """The settle waits of the real code take no time here."""


def _swallowed(pane, payload, engine="claude"):
    with patch.object(inbox.time, "sleep", _no_sleep):
        return inbox._swallowed(types.SimpleNamespace(tmux=pane), "agent", engine, payload)


def _rewrap(text, cuts):
    """`text` as a pane shows it after wrapping: a break (also mid-word) at each cut."""
    for cut in sorted({c % (len(text) + 1) for c in cuts}, reverse=True):
        text = text[:cut] + "  " + text[cut:]
    return text.strip()


def _tail(payload):
    return messaging._squash(payload)[-32:]


@st.composite
def foreign_box(draw, payload):
    """Text the drain did not type, made FROM the payload where that is the trap."""
    kind = draw(st.sampled_from(["human", "piece", "ours_then_keys", "keys_inside"]))
    squashed = messaging._squash(payload)
    if kind == "human":
        box = draw(HUMAN)
    elif kind == "piece":
        end = draw(st.integers(1, len(squashed) - 1))
        box = squashed[draw(st.integers(0, end - 1)) : end]
    elif kind == "ours_then_keys":
        box = f"{payload} {draw(HUMAN)}"
    else:
        cut = draw(st.integers(0, len(payload) - 1))
        box = payload[:cut] + draw(HUMAN) + payload[cut:-1]
    assume(not messaging._squash(box).endswith(_tail(payload)))
    return box


FOREIGN = PAYLOAD.flatmap(lambda payload: st.tuples(st.just(payload), foreign_box(payload)))
DRAIN = st.lists(BODY, min_size=1, max_size=4).flatmap(
    lambda bodies: st.tuples(
        st.just(bodies), st.tuples(*(foreign_box(f"[from peer] {body}") for body in bodies))
    )
)


@BUGPROP
@given(FOREIGN, st.booleans(), st.integers(0, 2))
@example(("[from peer] look at the tokens now ok", "ok"), False, 0).via("#1120")
def test_e1_text_the_drain_did_not_type_gets_no_enter(case, human, eats):
    payload, box = case
    pane = Pane(box, eats=eats, human=human)

    assert _swallowed(pane, payload) is False
    assert (pane.enters, pane.box) == (0, box)


@BUGPROP
@given(PAYLOAD, st.integers(1, 9), st.integers(0, 2))
def test_e1_a_paste_chip_that_counts_another_length_gets_no_enter(payload, off_by, eats):
    box = f"[Pasted {len(payload) + off_by} characters]"
    pane = Pane(box, eats=eats, vibe=True)

    assert _swallowed(pane, payload, "vibe") is False
    assert (pane.enters, pane.box) == (0, box)


@BUGPROP
@given(PAYLOAD, st.integers(1, 40), st.integers(0, 2))
@example("[from peer] " + "x" * 40 + " tail text that needs a tail match", 20, 1)
def test_e2_with_a_human_attached_a_visible_tail_alone_is_not_re_entered(payload, shown, eats):
    squashed = messaging._squash(payload)
    box = squashed[-max(32, min(shown + 31, len(squashed) - 1)) :]
    assume(box != squashed)  # a payload this short is shown whole: E3
    without_human = Pane(box, eats=eats)
    with_human = Pane(box, eats=eats, human=True)

    assert _swallowed(with_human, payload) is False
    assert (with_human.enters, with_human.box) == (0, box)
    assert _swallowed(without_human, payload) is (eats > 0)  # nobody else can have typed it
    assert without_human.enters == 1


@BUGPROP
@given(
    PAYLOAD,
    st.lists(st.integers(0, 200), max_size=4),
    st.one_of(st.none(), CLAUDE_CHIP),
    st.booleans(),
    st.integers(0, 2),
)
@example("[from peer] one", [], None, True, 2)
@example("[from peer] one", [3], "[Pasted text #1 +3 lines]", False, 0)
def test_e3_the_drains_own_unsubmitted_text_gets_exactly_one_more_enter(
    payload, cuts, chip, human, eats
):
    box = chip or _rewrap(payload, cuts)
    pane = Pane(box, eats=eats, human=human)

    assert _swallowed(pane, payload) is (eats > 0)
    assert pane.enters == 1  # one repair, never a second
    assert pane.box == (box if eats else "")


@BUGPROP
@given(PAYLOAD, st.integers(0, 2))
def test_e3_the_drains_own_counted_paste_chip_gets_exactly_one_more_enter(payload, eats):
    pane = Pane(f"[Pasted {len(payload)} characters]", eats=eats, vibe=True)

    assert _swallowed(pane, payload, "vibe") is (eats > 0)
    assert pane.enters == 1


@pytest.fixture(scope="module")
def cfg():
    box = Iso()
    yield box.cfg
    box.kill_server()


@BUGPROP
@given(DRAIN, st.booleans())
@example((["look at the tokens now ok"], ("ok",)), False).via("#1120")
def test_e4_a_drain_never_enters_foreign_text_left_in_the_box(cfg, case, human):
    bodies, boxes = case
    name = f"enter{next(_names)}"
    for body in bodies:
        inbox.park(cfg, name, "peer", body)
    pane = Pane("", human=human)
    typed = []

    def type_then_someone_else(_cfg, _world, _name, _engine, payload, *_a, **_kw):
        typed.append(payload)  # the Enter was accepted; then text that is not ours appears
        pane.box = boxes[len(typed) - 1]

    with (
        patch.object(messaging, "_inject", type_then_someone_else),
        patch.object(inbox.time, "sleep", _no_sleep),
    ):
        drained = inbox.drain(cfg, types.SimpleNamespace(tmux=pane), name, "claude")

    assert typed == [f"[from peer] {body}" for body in bodies]
    assert pane.enters == 0
    assert drained == len(bodies) and inbox.rows(cfg, name) == []
