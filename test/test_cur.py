"""CUR section — the cursor decides whether the input line is empty (§35; #15 commit-2).

WHY NOT DIMNESS: measured on real claude, typed input renders BRIGHT with the
cursor AFTER it, while the engine's own contextual hint renders DIM with the
cursor still at the input start — and a real human draft was ALSO captured dim,
on the same escape code. A field sweep found 18 of 55 live panes painting such
a hint, every one with cursor_x at the input start. Dimness therefore cannot
discriminate, and the hints are generated per session ("did it finish?",
'Try "write a test for <filepath>"', and 18 distinct project-specific ones), so
no pinned literal list can enumerate them either.

WHAT DOES: the CURSOR, structurally. Input begins at a per-engine column
derived from the prompt prefix — never a hardcoded 2, which would be right for
claude and silently wrong for codex/opencode/agy. Undecidable (no cursor data,
cursor off the prompt row, no prompt row) returns None and the caller REFUSES
rather than guessing.

FIXTURES: test/fixtures/x15c2/ holds SYNTHETIC panes: made-up text with the row
geometry, escape codes and cursor position measured on real ones.
"""

import os
import re

import pytest
from conftest import attached, human_clients, wait_for

from cct.engines import (
    classify,
    input_is_empty,
    input_line_text,
    input_start_col,
    nondim_after_prefix,
)

pytestmark = pytest.mark.integration

FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · gh auth login for PR status · esc…"
BAR = "─" * 76

# ── synthetic panes with the escapes + cursor coordinates of real ones ──
# The text is made up. Each file's header states the pane width, the state it
# shows and the cursor. Never commit a real capture here: rebuild the shape.
FIXDIR = os.path.join(os.path.dirname(__file__), "fixtures", "x15c2")
FIX = {
    "cooking": "cooking-empty-box-164col.txt",
    "empty": "cooking-empty-box-162col.txt",
    "suggestion": "dim-suggestion-141col.txt",
    "realdraft": "typed-draft-162col.txt",
    # DRAFT-MERGE 2026-10-30: composers that hold an image chip
    "imageinline": "composer-image-inline-20261030T045600Z.txt",
    "imageonly": "composer-image-only-20261030T045900Z.txt",
}


def load(key):
    """(pane_with_escapes, plain_pane, (cursor_x, cursor_y)) from a capture file."""
    raw = open(os.path.join(FIXDIR, FIX[key]), encoding="utf-8").read()
    cur = re.search(r"# cursor: x=(\d+) y=(\d+)", raw)
    body = raw.split("---- capture WITH escapes ----\n", 1)[1]
    plain = re.sub(r"\x1b\[[0-9;]*m", "", body)
    return body, plain, (int(cur.group(1)), int(cur.group(2)))


def verdict(key):
    """What the runtime decides for a fixture pane."""
    esc, plain, cursor = load(key)
    return input_is_empty("claude", plain, cursor, esc)


def test_cur_01_the_false_refusal_sites_read_empty():
    # THE regression that wedged real panes: an attached session showing
    # claude's own painted suggestion was refused as a "human draft".
    # "empty" has that site's shape (a cooking pane, nothing in the box);
    # "suggestion" is an idle pane with the engine's own dim text in the box.
    # FIX-REVERT: decide on painted text instead of cursor+dim -> RED.
    assert verdict("empty") is True
    assert verdict("suggestion") is True


def test_cur_02_a_real_typed_draft_is_protected():
    # 'asdasdas' stands for a human's typed text, the controlled A/B against
    # "suggestion". Both signals agree here — cursor x=10 = the
    # input start plus the 8 typed chars, and the text carries no dim wrapper.
    assert verdict("realdraft") is False
    esc, plain, cursor = load("realdraft")
    assert nondim_after_prefix("claude", esc.splitlines()[cursor[1]]) == "asdasdas"


@pytest.mark.parametrize(
    "shift",
    [
        pytest.param(9, id="cursor-vetoes"),
        # cur_10: dimness is only ever a NEGATIVE signal. It can decline to veto (dim text does not
        # make a line a draft) but never by itself declare EMPTY: rule 1 still requires the cursor,
        # which keeps the discarded literal-list reasoning out of the runtime.
        pytest.param(5, id="dim-alone-cannot-save-it"),
    ],
)
def test_cur_03_either_signal_alone_vetoes_empty(shift):
    # DOUBLY REDUNDANT (architect correction #2). Same captured pane, one
    # signal flipped at a time: moving the cursor past the prefix vetoes EMPTY
    # even though the painted text is dim, and (cur_05b) non-dim text vetoes it
    # even with the cursor at the start. Only both agreeing means empty.
    esc, plain, cursor = load("suggestion")
    assert input_is_empty("claude", plain, cursor, esc) is True  # both agree: empty
    moved = (cursor[0] + shift, cursor[1])
    assert input_is_empty("claude", plain, moved, esc) is False  # the moved cursor vetoes


def test_cur_04_input_start_is_per_engine_never_hardcoded():
    # A fixed column would be right for claude and wrong for everything else.
    # FIX-REVERT: hardcode 2 -> the indented-row and non-claude arms go RED.
    assert input_start_col("claude", "❯ ") == 2  # glyph at col 0
    assert input_start_col("claude", "  ❯ ") == 4  # indented row: derived, not fixed
    assert input_start_col("codex", " Tip: use /help") is None  # status hint, not an input row
    assert input_start_col("agy", " ? for shortcuts") is None
    assert input_start_col("opencode", "tab agents  ctrl+p commands") is None


def test_cur_05_undecidable_returns_none_so_callers_refuse():
    # No cursor data, cursor off the prompt row, or no prompt row at all: the
    # decision is NOT ours to guess, and None makes the caller fall back to the
    # conservative path rather than to "probably empty".
    _esc, plain, cursor = load("empty")
    assert input_is_empty("claude", plain, None) is None  # e.g. older tmux
    assert input_is_empty("claude", plain, (cursor[0], 0)) is None  # cursor off the prompt row
    assert input_is_empty("claude", "no prompt row here\n", (2, 0)) is None


def test_cur_06_cursor_never_overrides_a_busy_or_blocked_pane():
    # READY-gating: mid-cook the cursor means nothing, and a dialog is still a
    # dialog. classify resolves busy/dialog BEFORE the prompt row, so an
    # "empty" cursor can never turn a cooking pane idle or unblock a dialog.
    cooking = f"✽ Working… (12s)\n{BAR}\n❯ \n{BAR}\n{FOOTER} · esc to interrupt"
    assert classify("claude", cooking, input_empty=True) == "cooking"
    dialog = " Continue this conversation?\n ❯ Resume from summary\n Enter to confirm · Esc"
    assert classify("claude", dialog, input_empty=True) == "blocked"


def test_cur_07_queue_placeholder_still_refuses_regardless_of_cursor():
    # The queued-messages placeholder is painted with the cursor at the start
    # too, but C-u must never gamble with claude's queue — the send path keeps
    # its own conservative refusal for that text (DLG-06), independent of this.
    from cct.engines import QUEUE_PLACEHOLDER, input_line_text

    pane = f"{BAR}\n❯ Press up to edit queued messages\n{BAR}\n{FOOTER}"
    esc = f"{BAR}\n\x1b[39m❯ \x1b[2mPress up to edit queued messages\x1b[0m\n{BAR}\n{FOOTER}"
    assert input_is_empty("claude", pane, (2, 1), esc) is True  # painted, not typed
    assert (input_line_text("claude", pane) or "").lower() == QUEUE_PLACEHOLDER  # still detected


def test_cur_08_unreadable_cursor_is_none_not_a_guess(iso):
    """tmuxctl.cursor: anything that is not two integers means NO DATA.

    A dead pane, an older tmux, or a format that comes back empty must yield
    None so the caller stays conservative — parsing junk into a number would
    turn "I cannot tell" into a confident wrong answer about someone's draft.
    """

    from cct.tmuxctl import Tmux

    t = Tmux(iso.cfg)
    t.display = lambda name, fmt: "12,7"  # type: ignore[method-assign]
    assert t.cursor("x") == (12, 7)
    for junk in ("", "no-such-pane", ",", "12,", ",7", "a,b"):
        t.display = lambda name, fmt, _j=junk: _j  # type: ignore[method-assign]
        assert t.cursor("x") is None, junk
    # and the real path: a session that does not exist reads as no data
    assert Tmux(iso.cfg).cursor(iso.name("never-existed")) is None


def test_cur_09_nondim_text_with_cursor_at_home_is_a_draft():
    """THE EDGE cursor-only cannot see (architect correction #2, 5th pin).

    A human can leave typed text on the line with the cursor back at the input
    start — Home, or an editor keybinding. Cursor-only would call that EMPTY
    and C-u it away, which is the data-loss this whole guard exists to prevent.
    Non-dim content is therefore an INDEPENDENT veto: it makes the line a draft
    regardless of where the cursor sits.
    FIX-REVERT: drop the non-dim second signal -> this resolves EMPTY -> RED.
    """
    esc, plain, cursor = load("realdraft")
    home = (2, cursor[1])  # same real draft, cursor moved back to the input start
    assert input_is_empty("claude", plain, home, esc) is False  # still a DRAFT
    # and WITHOUT the dim signal the cursor alone cannot tell — which used to
    # read as "empty". It is now UNDECIDABLE, and _draft_present protects it.
    assert input_is_empty("claude", plain, home, None) is None


def test_cur_11_unreadable_escapes_fall_back_to_the_cursor():
    """No escape capture (older tmux, capture failure) must not crash or guess.

    The decision degrades to the cursor signal alone, which is strictly weaker
    but still conservative — and _draft_present treats anything short of
    PROVEN-empty as a draft.
    """
    _esc, plain, cursor = load("realdraft")
    assert input_is_empty("claude", plain, cursor, "") is False  # cursor alone still vetoes
    assert nondim_after_prefix("claude", "") is None
    assert nondim_after_prefix("codex", "\x1b[2mTip: x\x1b[0m") is None  # non-prompt engine


def test_cur_12_parser_and_wiring_edges(iso):
    """The escape parser's undecidable arms, and the no-text short-circuit.

    Each must degrade quietly: a prompt marker that is itself inside a dim run
    is not readable as a prefix, an escape capture shorter than the prompt row
    tells us nothing, and a line with nothing painted is simply not a draft.
    """
    from cct.messaging import _draft_present

    # the marker itself dim -> the prefix cannot be located -> undecidable
    assert nondim_after_prefix("claude", "\x1b[2m❯ hidden prefix\x1b[0m") is None
    # escape capture too short for the prompt row -> fall back to the cursor
    esc, plain, cursor = load("realdraft")
    assert input_is_empty("claude", plain, cursor, "one row only\n") is False
    # a row whose non-dim read is undecidable -> the cursor's veto still stands
    assert input_is_empty("claude", plain, cursor, "\x1b[2m❯ all dim\x1b[0m\n" * 80) is False

    calls = []

    class _T:
        def capture_pane(self, name, scrollback=None):
            calls.append("pane")
            return "─────\n❯ typed\n─────\n"

        def cursor(self, name):
            calls.append("cursor")
            return (2, 1)

        def capture_pane_esc(self, name):
            calls.append("esc")
            return ""

    # nothing painted at all: not a draft, and tmux is never consulted for it
    assert _draft_present(_T(), "x", "claude", "─────\n❯ \n─────\n") is False
    assert calls == []  # the short-circuit really short-circuits
    # painted text with NO escape capture: the dim signal is unreadable, so we
    # cannot rule out a home-cursor draft -> undecidable -> PROTECT the text.
    assert _draft_present(_T(), "x", "claude", "─────\n❯ typed\n─────\n") is True
    assert calls == ["pane", "cursor", "esc"]  # all three reads, one frame
    # review 3 #10: the queued-messages hint is the engine's, not a draft, even when its dim
    # attribute cannot be read (an attached client used to get an instant rc 3 here)
    calls.clear()
    hint = "─────\n❯ Press up to edit queued messages\n─────\n"
    assert _draft_present(_T(), "x", "claude", hint) is False
    assert calls == []


@pytest.mark.integration
def test_cur_13_a_hint_no_longer_blocks_a_send(iso):
    """END TO END: the false refusal is gone.

    A live engine painting its own dim suggestion with the cursor at the input
    start used to read as a human draft — that is what wedged the architect's
    pane and blocked real coordination traffic. The send must now go straight
    through and deliver, without waiting and without clearing anything.
    FIX-REVERT: drop the hint short-circuit in _settle -> the send waits on a
    phantom draft and fails -> RED.
    """
    name = iso.name("curhint")
    iso.run(name, "--detach", "--new", env={"DUMMY_DIM_HINT": "1"}, check=0)
    uuid = iso.read_mapping(name)["uuid"]
    wait_for(lambda: "did it finish?" in iso.pane_text(name), desc="hint painted")
    r = iso.run(
        "send",
        name,
        "delivers past the hint",
        env={
            "CCT_SEND_SETTLE_TIMEOUT": "4",
            "CCT_SEND_TOTAL_TIMEOUT": "8",
            "CCT_SEND_VERIFY_TIMEOUT": "3",
            "CCT_SEND_MAX_ATTEMPTS": "2",
        },
        timeout=40,
    )
    assert r.returncode == 0, r.stderr
    got = [x for x in iso.dummy_received(uuid) if "delivers past the hint" in x["text"]]
    assert len(got) == 1


def test_cur_14_the_decision_is_read_in_the_cursors_frame(iso):
    """THE FRAME LAW: cursor coordinates and pane rows must be the same capture.

    `#{cursor_y}` counts rows of the VISIBLE pane. The send path's state text is
    a SCROLLBACK capture (`capture-pane -S 50`), whose row indices are shifted
    by however much history the pane holds — so anchoring the cursor's row in
    one fails on every pane that has ever scrolled, and the verdict silently
    degrades to undecidable (measured live at rest, hint painted: cursor=(2,23),
    True from the 24-row visible capture, None from the 54-row scrollback one).
    That is not a conservative fallback here: it puts the whole c2 rule back to
    reading painted text, which is the false refusal it exists to remove.

    FIX-REVERT: decide from the caller's pane instead of a visible-frame
    capture -> undecidable -> the hint reads as a draft -> RED.
    """
    from cct.messaging import _draft_present, _input_empty

    esc, plain, cursor = load("suggestion")  # a real hinted pane: EMPTY
    history = "".join(f"scrolled-off history line {i}\n" for i in range(30))

    class _T:
        def capture_pane(self, name, scrollback=None):
            return history + plain if scrollback else plain

        def cursor(self, name):
            return cursor

        def capture_pane_esc(self, name):
            return esc  # `capture-pane -e` has no -S: always the visible frame

    # the trap itself, on a real capture: same pane, same cursor, wrong frame
    assert input_is_empty("claude", plain, cursor, esc) is True
    assert input_is_empty("claude", history + plain, cursor, esc) is None

    t = _T()
    assert _input_empty(t, "x", "claude") is True  # reads its own visible frame
    # and the guard holds even though its CALLER is holding a scrollback pane
    assert _draft_present(t, "x", "claude", t.capture_pane("x", scrollback=50)) is False


# ── the ATTACHED sites: where the guards actually fire (reviewer, 9ac1189) ───
# R1's draft guards are gated on has_human_client — an ATTACHED pane is the
# only shape that reaches them, and it is also the shape that was wedging in
# the field. Detached coverage of the same lines proves nothing about them:
# _settle returns early for a detached remnant, so the whole guard is skipped.
FAST_ENV = {
    "CCT_SEND_SETTLE_TIMEOUT": "4",
    "CCT_SEND_TOTAL_TIMEOUT": "8",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_MAX_ATTEMPTS": "2",
}


@pytest.mark.integration
def test_cur_15_attached_pane_with_history_delivers_past_its_hint(iso):
    """THE FIELD SHAPE, end to end: attached + scrolled + painting a hint.

    This is the architect's pane. Every earlier e2e ran DETACHED against a
    freshly spawned engine, which is two accidents in one: the send never
    reaches the attached guards at all, and a pane that has never scrolled
    hides the frame mismatch, because with no history the scrollback capture
    and the visible one are the same rows.

    FIX-REVERT (independently RED): decide emptiness from the caller's
    scrollback pane -> undecidable -> input_busy -> attached -> refuse. Revert
    _inject's guard to painted-text truthiness -> "human draft" -> refuse.
    """
    from cct.resolve import World

    name = iso.name("curattach")
    iso.run(name, "--detach", "--new", env={"DUMMY_DIM_HINT": "1"}, check=0)
    uuid = iso.read_mapping(name)["uuid"]
    wait_for(lambda: "did it finish?" in iso.pane_text(name), desc="hint painted")
    for i in range(8):  # scroll the pane the way a working agent does
        r = iso.run("send", name, f"scroll filler {i}", env=FAST_ENV, timeout=40)
        assert r.returncode == 0, r.stderr
    wait_for(
        lambda: iso.pane_text(name).rstrip().endswith("did it finish?"),
        desc="hint repainted at rest",
    )

    # PRECONDITION: the pane must really have scrolled, or this pin is the same
    # no-op as the detached one it replaces.
    w = World(iso.cfg)
    visible = len(w.tmux.capture_pane(name).splitlines())
    scrolled = len(w.tmux.capture_pane(name, scrollback=50).splitlines())
    assert scrolled > visible, f"no scrollback ({scrolled} vs {visible}): pin proves nothing"

    with attached(iso, name):
        assert human_clients(iso, name) > 0  # PRECONDITION: the guards are live
        assert iso.pane_text(name).rstrip().endswith("did it finish?")  # attach didn't reflow
        r = iso.run("send", name, "delivers past the hint", env=FAST_ENV, timeout=40)
    assert r.returncode == 0, r.stderr
    assert len([x for x in iso.dummy_received(uuid) if "delivers past the hint" in x["text"]]) == 1


COOKING_HINT_PANE = (
    "✽ Simmering… (12s · ↓ 1.2k tokens)\n"
    "❯ \x1b[2mdid it finish?\x1b[0m\n"
    "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt · ← 6 agents\n"
    "\x1b[2A\r\x1b[2C"  # park the cursor on the input row, at the input start
)


@pytest.mark.integration
def test_cur_16_high_delivers_into_a_cooking_pane_over_its_own_hint(iso):
    """--high on the OTHER attached site (messaging.py R3).

    Same layout as HTY-06b's refusal — a cooking pane whose busy marker lives
    on the status footer BELOW the input box — but the input row holds the
    ENGINE's dim suggestion with the cursor still at the input start instead of
    a typed draft. HTY-06b pins that a real draft stops --high before any key;
    this pins that a hint does not.

    PROOF IT PASSED, not merely that it did not say no: the pane is a painted
    replica with echo OFF, so nothing our keystrokes do ever shows up on the
    input line — the send therefore runs all the way to R2's verify-before-
    Enter and refuses THERE, contested (rc 6). Reaching that stage at all is
    only possible through the draft guard.

    FIX-REVERT: revert _inject's guard -> "human draft", rc 3, nothing typed.
    """
    name = iso.name("curhigh")
    fx = os.path.join(iso.state_dir, "curhigh.pane")
    with open(fx, "w", encoding="utf-8") as fh:
        fh.write(COOKING_HINT_PANE)
    iso.raw_session(name, f'stty -echo; printf %s "$(cat {fx})"; sleep 300')
    iso.write_mapping(name, uuid="44444444-4444-4444-8444-444444444444")
    wait_for(lambda: "did it finish?" in iso.pane_text(name), desc="cooking pane painted")

    with attached(iso, name):
        assert human_clients(iso, name) > 0  # PRECONDITION: the guards are live
        before = iso.pane_snapshot(name)
        r = iso.run("send", "--high", name, "urgent past the hint", env=FAST_ENV, timeout=40)
        after = iso.pane_snapshot(name)
    out = r.stderr + r.stdout
    assert "human draft" not in out  # _inject's pre-C-u gate let it by
    assert r.returncode == 6 and "contested input line" in out  # it reached the paste
    assert after == before  # and the hint itself was never touched


# ── FOOTER PROVENANCE: the status row is a FAMILY, not one variant's words ───
FOOTERS = os.path.join(
    os.path.dirname(__file__), "fixtures", "footers", "claude-status-footers-20260803T0620Z.txt"
)


def live_footers():
    """The status-footer shapes in the fixture (synthetic rows, made-up counts)."""
    out = []
    for ln in open(FOOTERS, encoding="utf-8"):
        if ln.startswith("#") or not ln.strip():
            continue
        count, row, _ = ln.split("\t", 2)
        out.append((int(count), row))
    return out


def test_cur_17_every_live_footer_shape_is_recognised_as_the_footer():
    """The footer key must cover the FAMILY, not the variant we happened to see.

    Swept read-only across 63 live panes: every shape carries the permission-mode
    glyph, and one of them ('auto mode on …') does NOT contain "bypass
    permissions" — which is the literal this was keyed on at five call sites.
    Today nothing visibly breaks, because claude draws a border between the input
    box and the footer and the border stops the row walks first. That is a MASKED
    dependency: the moment a pane paints no border (or a wrapped draft reaches the
    bottom row), an unrecognised footer is read as input-line content.

    FIX-REVERT: key on "bypass permissions" alone -> the auto-mode arm goes RED.
    """
    from cct.engines import _is_status_footer

    shapes = live_footers()
    assert len(shapes) >= 10, "fixture looks truncated"
    for _count, row in shapes:
        assert _is_status_footer(row), row  # world-truth: all of them
    odd = [r for _c, r in shapes if "bypass permissions" not in r.lower()]
    assert odd, "the fixture must keep at least one non-'bypass permissions' shape"
    for row in odd:  # THE falsifying arm
        assert _is_status_footer(row), row

    # and it stays a NEGATIVE test too: ordinary content is not a footer
    assert not _is_status_footer("❯ auto mode is what I typed about")
    assert not _is_status_footer("")


def test_cur_18_an_unrecognised_footer_would_be_read_as_input(iso):
    """WHY it matters — the consequence, not just the predicate.

    A borderless pane whose footer is the auto-mode variant: if the footer is not
    recognised, classify's continuation walk runs straight off the input row onto
    it and calls an EMPTY prompt 'input_busy' (a send then waits, then refuses).
    Recognised, the same pane is idle.
    FIX-REVERT: key on "bypass permissions" alone -> input_busy -> RED.
    """
    from cct.engines import classify, input_line_text

    odd = next(r for _c, r in live_footers() if "bypass permissions" not in r.lower())
    borderless = f"● done\n❯ \n{odd}"
    assert classify("claude", borderless) == "idle"
    assert not input_line_text("claude", borderless)
    # the legacy variant must behave identically — same pane, footer swapped
    legacy = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 6 agents"
    assert classify("claude", f"● done\n❯ \n{legacy}") == "idle"
    # and a REAL draft on that same borderless pane still reads as input
    assert classify("claude", f"● done\n❯ half typed\n{odd}") == "input_busy"


def test_cur_19_an_inline_attachment_chip_reads_as_a_draft():
    """A composer carrying an image chip is a DRAFT, and already was.

    The two fixtures above are synthetic. MEASURED on real composers: the chip paints at
    SGR 39 (DEFAULT), not dim 2, and the cursor sits AFTER it.
    So the cursor signal alone already protects an INLINE chip.

    This arm exists to pin the refutation: DRAFT-MERGE was first hypothesised as
    "[Image #N] is not special-cased the way [Pasted text #N] is", and that hypothesis is
    WRONG — no image literal is needed or wanted here. If someone later adds one, this arm
    keeps passing while test_cur_20 is the one that actually holds the fix.

    FIX-REVERT: none — this is current, correct behaviour, captured so it cannot silently
    regress into the hint path.
    """
    for key in ("imageinline", "imageonly"):
        esc, plain, cursor = load(key)
        assert "[Image #" in (input_line_text("claude", plain) or ""), key
        assert verdict(key) is False, key  # a DRAFT, decisively, not None and not True
        # and the chip is NOT dim: the dim signal must see non-dim content on that row
        row = [r for r in esc.splitlines() if "[Image #" in r][-1]
        assert nondim_after_prefix("claude", row), key

    # The image-only pane belongs to a session that is not logged in: it carries login error
    # rows, and classify's ERROR states are position-INDEPENDENT by design — needs_login
    # outranks the input-row reading. The sensor verdict above holds for both.
    _, inline_plain, _ = load("imageinline")
    assert classify("claude", inline_plain, input_empty=verdict("imageinline")) == "input_busy"
    _, only_plain, _ = load("imageonly")
    assert classify("claude", only_plain, input_empty=verdict("imageonly")) == "needs_login"


def test_cur_20_content_on_a_continuation_row_is_not_an_empty_box(iso):
    """DRAFT-MERGE (HIGH, safety): the box is the PROMPT ROW PLUS ITS CONTINUATION ROWS.

    THE INCIDENT: a peer's `cct send` was appended to USER's parked draft on an ATTENDED
    pane and submitted with it, twice. R1/R2 were present and correct in shape; the SENSOR
    under them returned a false True, which defeats both at once.

    THE CAUSE WAS A REGION MISMATCH, not an attachment: `input_line_text` reads the prompt
    row plus its in-box continuation rows, while `input_is_empty` judged the prompt row
    ALONE. Composer content living on a continuation row was therefore visible to the text
    reader and invisible to the emptiness sensor, so `_draft_present` cleared and
    `_clear_input` pressed no C-u — which is why the human's draft SURVIVED and the payload
    landed after it rather than replacing it.

    PRODUCTION EVIDENCE (why this shape, not a guessed one): the merging send's own bus row
    carries `target_state=idle` at typing time — 2026-10-30T02:55:52Z, worker -> master —
    and classify says idle only when the sensor returned True. The arm below reproduces
    exactly that verdict on the unfixed sensor.

    SYNTHETIC, and labelled so: nobody captured the attended pane at merge time, and a real
    capture is not constructible after the fact. The geometry is the measured one (chip on
    an in-box row, prompt row empty after its prefix, cursor parked at the input start).

    FIX-REVERT: let `input_is_empty` judge `rows[row_idx]` alone -> it returns True,
    classify reads 'idle', and this arm goes RED on all three assertions.
    """
    pane = "\n".join(
        [
            "  some earlier transcript output",
            "",
            BAR,
            "❯ ",
            "  [Image #185]",
            BAR,
            FOOTER,
        ]
    )
    prompt_row = pane.splitlines().index("❯ ")
    cursor = (2, prompt_row)  # parked at the input START: the lethal half of the pair

    # the text reader has always seen it ...
    assert input_line_text("claude", pane) == "[Image #185]"
    # ... and now the emptiness sensor must not contradict it
    sensor = input_is_empty("claude", pane, cursor, pane)
    assert sensor is not True
    # which is what the send path actually consults
    assert classify("claude", pane, input_empty=sensor) != "idle"

    # a genuinely empty box must STILL read empty: no false refusals
    empty_pane = "\n".join(["  output", "", BAR, "❯ ", BAR, FOOTER])
    empty_row = empty_pane.splitlines().index("❯ ")
    assert input_is_empty("claude", empty_pane, (2, empty_row), empty_pane) is True


# ── P1 2026-12-21: vibe's collapsed-paste marker, the ONE shared shape ────────────────
def test_cur_vibe_chip_shape_is_exact_and_bare():
    """vibe collapses a long paste into "[Pasted N characters]" (measured on the
    vibe-humangate-g wedge: a 1279-char cct paste -> "[Pasted 1279 characters]"). The count
    is what proves a marker OURS, so the ONE shared reader must parse it exactly: bare
    markers only (a marker with words around it is a human draft quoting a chip), either
    number spelling, any case, and the anywhere-reader for the box guards."""
    from cct.engines import vibe_chip_count, vibe_chip_visible

    assert vibe_chip_count("[Pasted 1279 characters]") == 1279
    assert vibe_chip_count("  [pasted 1279 characters]  ") == 1279  # case + padding
    assert vibe_chip_count("[Pasted 1 character]") == 1  # the singular spelling
    assert vibe_chip_count("[Pasted1279characters]") == 1279  # the box readers squash spaces
    assert vibe_chip_count("[Pasted 1279 characters] and words") is None  # a draft, not a chip
    assert vibe_chip_count("[Pasted text #1 +5 lines]") is None  # claude's chip has no count
    assert vibe_chip_count("") is None and vibe_chip_count(None) is None
    assert vibe_chip_visible("see [Pasted 1279 characters] typed around") is True
    assert vibe_chip_visible("[Pasted text #1 +5 lines]") is False  # not vibe's shape
    assert not vibe_chip_visible("the paste held 1279 characters of prose")
