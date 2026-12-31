"""AR section — AUTO-RESUME: answer the resume picker with FULL context (TEST_SPEC §43).

The picker is driven by a SIMULATOR rather than a list of scripted pane strings: the whole
point of this unit is that the selection MOVES and we confirm only once it has landed, and a
fixed script would let a test pass while never modelling the move at all. The fake advances
its own selection on Down exactly as the TUI does, and records what was confirmed — so
"confirmed the right row" is an assertion about the row, not about the keystrokes we sent.
"""

import pathlib

import pytest
from conftest import wait_for

from cct import autoresume, privacy

OPTIONS = (
    "1. Resume from summary (recommended)",
    "2. Resume full session as-is",
    "3. Don't ask me again",
)


class FakePicker:
    """A resume picker that moves when told to, or refuses to (the stuck case)."""

    def __init__(
        self,
        sel=0,
        moves=True,
        accept_key=True,
        accept_enter=True,
        body=None,
        scrollback=(),
        attached=(),
    ):
        self.attached = list(attached)  # one answer per ask, then nobody
        self.sel, self.moves, self.scrollback = sel, moves, tuple(scrollback)
        self.accept_key, self.accept_enter = accept_key, accept_enter
        self.keys: list[str] = []
        self.calls: list[str] = []  # every tmux op in order — lets a test see where we STOPPED
        self.confirmed = ""
        self.body = body

    def capture_pane(self, name, scrollback=None):
        self.calls.append("capture")
        if self.body is not None:
            return self.body
        rows = [
            *self.scrollback,
            " This session is 21d 4h old and 187k tokens.",
            " Resuming the full session will consume a substantial portion of your usage limits.",
        ]
        rows += [("  ❯ " if i == self.sel else "    ") + o for i, o in enumerate(OPTIONS)]
        rows.append(" Enter to confirm · Esc to cancel")
        return "\n".join(rows)

    def send_key(self, name, key):
        self.calls.append("send_key")
        self.keys.append(key)
        if self.accept_key and self.moves and key == "Down":
            # WRAPS, like the shipped picker. A CLAMPING fake made a hardcoded _MAX_STEPS=3
            # look sufficient when it was only ever an arithmetic coincidence.
            self.sel = (self.sel + 1) % len(OPTIONS)
        return self.accept_key

    def has_human_client(self, name, *, unsure=False):
        assert unsure  # a tmux that cannot list its clients counts as someone attached
        self.calls.append("attached?")
        return self.attached.pop(0) if self.attached else False

    def send_enter(self, name):
        self.calls.append("send_enter")
        self.keys.append("Enter")
        if self.accept_enter:
            self.confirmed = OPTIONS[self.sel] if 0 <= self.sel < len(OPTIONS) else ""
        return self.accept_enter


class FakeWorld:
    def __init__(self, tmux):
        self.tmux = tmux


class FakeCfg:
    def __init__(self, mode="full"):
        self.auto_resume = mode


_SHIPPED_STEP_TIMEOUT = autoresume._STEP_TIMEOUT  # read before _fast_steps patches it


@pytest.fixture(autouse=True)
def _fast_steps(monkeypatch):
    """The real 2s-per-move budget is for a repainting TUI, not for a test's deadline."""
    monkeypatch.setattr(autoresume, "_STEP_TIMEOUT", 0.05)
    real = privacy.may_be_private  # a FakeCfg has no store to read: public, unless a test says so
    monkeypatch.setattr(
        privacy, "may_be_private", lambda c, n: False if type(c) is FakeCfg else real(c, n)
    )


def test_ar_01_the_signature_needs_both_labels():
    """One label is not the picker.

    A single-string match would fire on any pane that merely QUOTES a label — a transcript
    discussing resume, this source open in an editor, cct's own output scrolled by. Both
    labels come from the same option list, so their co-occurrence is a shape nothing else has.
    """
    both = "\n".join(OPTIONS)
    assert autoresume.is_resume_picker(both)
    assert not autoresume.is_resume_picker("2. Resume full session as-is")
    assert not autoresume.is_resume_picker("1. Resume from summary (recommended)")
    assert not autoresume.is_resume_picker("")


def test_ar_02_full_context_is_confirmed_on_the_row_it_names():
    """The default row is the LOSSY one, so answering FULL means moving first."""
    p = FakePicker(sel=0)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "answered"
    assert p.confirmed == "2. Resume full session as-is"  # the ROW, not the keystrokes
    assert p.keys == ["Down", "Enter"]  # Enter LAST, and only after the move


def test_ar_02b_summary_costs_a_full_lap_because_liveness_is_not_free():
    """The target is already selected, and we move anyway — all the way round.

    Liveness is a PRECONDITION for Enter, so "already on the right row" cannot be confirmed:
    a picture of the dialog is also always on whatever row it depicts. The picker WRAPS, so
    proving the TUI is listening and returning to row 1 costs one lap. That is the price of
    the guarantee, and it is why _MAX_STEPS is derived from the option list.
    """
    p = FakePicker(sel=0)
    assert autoresume.answer_resume_picker(FakeCfg("summary"), FakeWorld(p), "s") == "answered"
    assert p.confirmed == "1. Resume from summary (recommended)"
    assert p.keys == ["Down", "Down", "Down", "Enter"]  # a lap, then confirm


def test_ar_03_a_selection_that_never_moves_is_never_confirmed():
    """The safety line. One row below our target sits 'Don't ask me again' — a GLOBAL
    preference. If the selection will not land where we aimed, we send NO Enter and leave
    the dialog up, which is the failure mode we already had and a safe one."""
    p = FakePicker(sel=0, moves=False)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "unverified"
    assert "Enter" not in p.keys  # nothing was confirmed
    assert p.confirmed == ""


def test_ar_03b_a_pane_with_no_marked_option_is_refused_before_any_keystroke():
    """The dialog's TEXT is present but nothing is selected on an option row: refuse at once
    rather than start typing to find out."""
    p = FakePicker(sel=-1, moves=False)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "unverified"
    assert p.keys == []


def test_ar_03c_a_refused_keystroke_stops_the_whole_thing():
    """tmux refusing Down leaves the selection where it was, so we STOP rather than walk on.

    The assertion is the ATTEMPT COUNT, and it has to be: the outcome is `unverified` whether
    or not the refusal is checked, because a selection that never moved never verifies either
    way. Only "we stopped after ONE refused keystroke" instead of hammering Down for every
    step distinguishes the guard from its absence. Measured: asserting the outcome alone let
    the `ar-05` mutation SURVIVE.
    """
    p = FakePicker(sel=0, accept_key=False)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "unverified"
    assert "Enter" not in p.keys
    assert p.keys.count("Down") == 1  # stopped on the refusal, never retried into the dark
    # AND we stopped THERE: the liveness poll would also catch a refused key, one whole
    # step-timeout later, so "unverified" alone no longer distinguishes the guard from its
    # absence. The last thing we did is the refused keystroke — no polling after it.
    assert p.calls[-1] == "send_key"


def test_ar_03d_a_refused_enter_is_reported_not_assumed():
    p = FakePicker(sel=1, accept_enter=False)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "unverified"
    assert p.confirmed == ""


def test_ar_01b_scrollback_prompt_rows_do_not_masquerade_as_the_selection():
    """AR1, and it was fatal: the engine's ready marker IS the selection glyph.

    A top-down scan finds the session's OWN prompt rows out of the scrollback and calls one of
    them the selection. Every real dormant session has scrollback, so the first version worked
    only on sessions with nothing to resume — the ca8af31 spatial lesson, re-derived wrongly
    two modules away from the classifier that was rebuilt around it. Bottom-up, and the marked
    row must itself carry an option label.
    """
    stale = (
        "❯ fix the flaky test in test_snd",
        "❯ ",
        # AND A STALE FRAME OF THE PICKER ITSELF. capture-pane returns scrollback, so an
        # earlier repaint is sitting right there with its marker on a DIFFERENT option. This
        # is the row a top-down scan finds, and the plain prompt rows above are not enough to
        # prove direction — the label filter would skip those on its own.
        "   1. Resume from summary (recommended)",
        "  ❯ 3. Don't ask me again",
        "  ─────────────────────────",
    )
    p = FakePicker(sel=0, scrollback=stale)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "answered"
    assert p.confirmed == "2. Resume full session as-is"  # the LIVE frame, not the stale one


def test_ar_01c_an_answered_dialog_in_scrollback_never_attracts_keystrokes():
    """The other half of AR2: the marked row must ITSELF carry an option label.

    The realistic and dangerous shape — the picker was already answered, the session is back
    at a live prompt, and the dialog's text is still in the scrollback above. The bottom-most
    marked row is now the PROMPT. Without the label filter that prompt is read as "the
    selection", and cct starts pressing Down at a session that is waiting for a human.
    """
    answered = "\n".join(
        [
            " This session is 21d 4h old and 187k tokens.",
            "   1. Resume from summary (recommended)",
            "  ❯ 2. Resume full session as-is",
            "   3. Don't ask me again",
            " ─────────────────────────",
            " ❯ ",  # the live prompt: marked, and carrying no option
        ]
    )
    p = FakePicker(body=answered)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "unverified"
    assert p.keys == []  # not one keystroke at a session that is waiting for a human


def test_ar_02c_a_picture_of_the_dialog_is_never_confirmed():
    """AR2, and it was the other fatal one: containment is not liveness.

    Three files in this repo render a keystroke-attracting pane merely by being open in an
    editor, and a static pane can sit with its marker on the target row forever. Being on the
    right row is not enough — we confirm only a selection we OBSERVED MOVE in response to our
    own keystroke, and a picture cannot move.
    """
    picture = "\n".join(
        [
            " This session is 21d 4h old and 187k tokens.",
            " Resuming the full session will consume a substantial portion of your usage limits.",
            "   1. Resume from summary (recommended)",
            "  ❯ 2. Resume full session as-is",  # marker ALREADY on our target
            "   3. Don't ask me again",
        ]
    )
    p = FakePicker(body=picture)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "unverified"
    assert "Enter" not in p.keys  # NOTHING was confirmed
    assert p.confirmed == ""


def test_ar_03e_a_live_picker_that_never_offers_our_row_runs_out_of_steps():
    """The step budget is a real bound, not decoration.

    A picker that MOVES on every keystroke proves liveness, so the picture guard is satisfied
    — but if it never presents our target row (a variant whose option set has changed under
    us) we must run out of steps and refuse, not walk it forever. The budget is derived from
    the option list, so "a full lap plus the liveness move" is exactly what it allows.
    """

    class _NeverOffersTarget(FakePicker):
        seen = 0

        def capture_pane(self, name, scrollback=None):
            # A DIFFERENT OPTION every step, alternating between the two non-target ones, so
            # the selection is provably alive and never repeats. It must differ by IDENTITY,
            # not by pixels: since AR-R1 a changed suffix on the SAME option is not movement,
            # which is what the first version of this fake was relying on.
            rows = [
                "1. Resume from summary (recommended)",
                "2. Resume full session as-is",
                "3. Don't ask me again",
            ]
            hit = 0 if self.seen % 2 else 2  # alternate between the two NON-target options
            return "\n".join(("  ❯ " if i == hit else "    ") + r for i, r in enumerate(rows))

        def send_key(self, name, key):
            self.seen += 1
            return super().send_key(name, key)

    p = _NeverOffersTarget(sel=0)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "unverified"
    assert "Enter" not in p.keys
    assert p.keys.count("Down") == autoresume._MAX_STEPS  # spent the budget, then stopped
    # AND the budget is one lap plus the liveness move, read off the TEST's option list: the
    # line above compares the module to itself, so a widened budget (len + 3) kept it green.
    assert p.keys.count("Down") == len(OPTIONS) + 1


def test_ar_02d_a_spinner_on_the_marked_row_is_not_movement():
    """AR-R1: liveness compares WHICH OPTION is marked, not the row's pixels.

    A repaint (here the "(recommended)" tag coming and going) changes the marked row's text
    without moving the selection anywhere. Comparing raw text reads that as movement, so
    liveness gets "proven" by an animation and the Enter lands on a row the selection never
    left. That is the picture problem wearing a costume, and it made the module's own promise false.
    """

    class _Spinner(FakePicker):
        frames = ("", " (recommended)")

        def capture_pane(self, name, scrollback=None):
            self.tick = getattr(self, "tick", 0) + 1
            spin = self.frames[self.tick % len(self.frames)]
            return "\n".join(
                [
                    " This session is 21d 4h old and 187k tokens.",
                    " Resuming the full session will consume a substantial portion of usage.",
                    f"  ❯ 1. Resume from summary{spin}",  # pixels move, row does not
                    "    2. Resume full session as-is",
                ]
            )

    p = _Spinner(sel=0, moves=False)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "unverified"
    assert "Enter" not in p.keys
    assert p.confirmed == ""
    # THE DISCRIMINATOR is the step count, not the outcome. Comparing raw text also ends in
    # `unverified` here — it just gets there having believed the spinner, proven liveness and
    # spent the whole budget. Identity sees no movement and stops on the FIRST keystroke.
    assert p.keys.count("Down") == 1


def test_ar_02e_a_spinner_on_the_target_row_is_not_movement_either():
    """AR-R1, the reviewer's original shape: the repaint is on the row we WANT.

    ar_02d's marker is on the summary row while the mode is `full`, so raw-text comparison
    also ends in `unverified` and only the STEP COUNT separates the two. Here the marker is
    on the target row, which is the case the reviewer actually reported: raw text reads the
    spinner as movement, proves liveness, matches the row and CONFIRMS — measured `answered`
    at the pre-fix sha. So this fixture discriminates on the OUTCOME itself, for free.
    """

    class _SpinnerOnTarget(FakePicker):
        frames = ("", " (recommended)")

        def capture_pane(self, name, scrollback=None):
            self.tick = getattr(self, "tick", 0) + 1
            spin = self.frames[self.tick % len(self.frames)]
            return "\n".join(
                [
                    " This session is 21d 4h old and 187k tokens.",
                    "   1. Resume from summary (recommended)",
                    f"  ❯ 2. Resume full session as-is{spin}",  # OUR row, repainting
                    "   3. Don't ask me again",
                ]
            )

    p = _SpinnerOnTarget(sel=1, moves=False)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "unverified"
    assert p.confirmed == ""  # the OUTCOME discriminates here, not the step count


@pytest.mark.parametrize(
    "below",
    [
        pytest.param("  - 1. Resume from summary (recommended)", id="bullet-below-the-selection"),
        # ar_13: the marker must START the stripped row. A `>` inside an option's text (an arrow,
        # a quote) is not a selection, so this bottom-most row is skipped and the real one wins.
        pytest.param(
            "    1. Resume from summary (recommended) -> faster", id="marker-inside-a-row"
        ),
    ],
)
def test_ar_11_the_selection_marker_set_stays_narrow(below):
    """W4: widen `_SELECTION_MARKERS` and a bullet becomes a selection.

    Bulleted or dashed renderings of the option list are ordinary output — a transcript, a
    doc, cct's own help. If `-` or `*` counted as a selection marker, the bottom-most "marked"
    row would be the bullet and we would answer the wrong option. Liveness contains the damage
    but does not make the read correct, and this is the fourth arm of the shape that earned
    the standing-widening rule, so it gets its own pin rather than a note.
    """
    first = "    1. Resume from summary (recommended)"
    pane = "\n".join([first, "  ❯ 2. Resume full session as-is", below])
    assert autoresume._marked_option(pane) == "resume full session as-is"


def test_ar_12_an_ascii_marker_is_a_selection_too():
    """The marker set is NARROW but not single: `>` counts as well as the heavy glyph.

    Dropping `>` survived every test before this one. A picker painted with the ASCII marker
    must still be answered on the row it names, with the same keys.
    """

    class _AsciiPicker(FakePicker):
        def capture_pane(self, name, scrollback=None):
            return super().capture_pane(name, scrollback).replace("❯", ">")

    p = _AsciiPicker(sel=0)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "answered"
    assert p.confirmed == "2. Resume full session as-is"
    assert p.keys == ["Down", "Enter"]


def test_ar_14_a_blank_repaint_frame_is_not_movement():
    """A capture taken mid-repaint can show NO marked row. That is not a move to anywhere:
    the poll waits for the next frame, and the answer costs exactly one Down and one Enter."""

    class _BlankAfterKey(FakePicker):
        blank_next = False

        def capture_pane(self, name, scrollback=None):
            if self.blank_next:
                self.blank_next = False
                self.calls.append("capture")
                return " This session is 21d 4h old and 187k tokens."  # mid-repaint
            return super().capture_pane(name, scrollback)

        def send_key(self, name, key):
            self.blank_next = True
            return super().send_key(name, key)

    p = _BlankAfterKey(sel=0)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "answered"
    assert p.confirmed == "2. Resume full session as-is"
    assert p.keys == ["Down", "Enter"]


def test_ar_15_the_liveness_poll_sleeps_between_captures():
    """The poll is 10 Hz, not a spin: over one 0.05 s step timeout it captures a handful of
    times (measured 3 including the first read), never hundreds."""
    p = FakePicker(sel=0, moves=False)
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "unverified"
    assert p.calls.count("capture") <= 5


def test_ar_16_the_shipped_step_timeout_is_two_seconds():
    """Every other test here shortens the step timeout; this pins the SHIPPED value, read at
    import before the autouse fixture patches it. Wider stalls a monitor sweep or a send for
    longer per step; narrower can read a TUI that has not repainted yet as not listening."""
    assert _SHIPPED_STEP_TIMEOUT == 2.0


def test_ar_04_the_knob_off_touches_nothing():
    p = FakePicker(sel=0)
    assert autoresume.answer_resume_picker(FakeCfg("off"), FakeWorld(p), "s") == "off"
    assert p.keys == []  # not even a pane capture's worth of interference


def test_ar_05_any_other_dialog_is_left_alone():
    """'not-a-picker' is the common case and must cost nothing."""
    p = FakePicker(body=" Do you want to make this edit?\n ❯ 1. Yes\n   2. No\n")
    assert autoresume.answer_resume_picker(FakeCfg("full"), FakeWorld(p), "s") == "not-a-picker"
    assert p.keys == []


def test_ar_06_the_never_row_is_never_reachable_as_a_target():
    """'Don't ask me again' persists a GLOBAL preference whose subsequent behaviour we have
    not measured. No knob value can aim at it."""
    assert set(autoresume.ANSWER_TARGETS) == {"full", "summary"}
    for target in autoresume.ANSWER_TARGETS.values():
        assert "ask me again" not in target


# ── AR-07 — the monitor arm (MON-11) ───────────────────────────────────────


class _PickerTmux(FakePicker):
    """A FakePicker wearing the rest of the tmux surface monitor_pass touches."""

    def pane_dead(self, name):
        return False  # #112: a live pane -- classify asks this before it reads the text

    def capture_pane_esc(self, name):
        return ""  # no styled input in this double; preserve conservative classification

    def cursor(self, name):
        return None

    def list_session_names(self):
        return [self._name]

    def __init__(self, name, now, **kw):
        # No window_activity / is_attached: the pass runs with reap="off",
        # so it never asks. Stub methods nothing calls are dead weight in the harness — and
        # the coverage gate says so, which is the gate doing exactly its job on test code.
        super().__init__(**kw)
        self._name, self._now = name, now


class _StubWorld:
    def __init__(self, cfg, tmux):
        self.cfg, self.tmux = cfg, tmux


def _run_pass(iso, tmux):
    import io

    from cct import monitor as M

    now = 1_000_000.0
    return M.monitor_pass(
        iso.cfg, _StubWorld(iso.cfg, tmux), reap="off", after=1e9, now=now, out=io.StringIO()
    )


def test_ar_07_the_monitor_arm_answers_a_blocked_picker(iso, capsys):
    """MON-11 wiring: a session classified BLOCKED by the real classifier, on the real
    picker text, gets answered with FULL context and the pass says so."""
    name = iso.name("arm")
    iso.write_mapping(name, uuid="", engine="claude")
    tmux = _PickerTmux(name, 1_000_000.0, sel=0)
    res = _run_pass(iso, tmux)
    assert res[name] == "blocked"  # the REAL classifier, on the REAL dialog text
    assert tmux.confirmed == "2. Resume full session as-is"
    assert "auto-resume" in capsys.readouterr().err


def test_ar_07b_an_unverifiable_selection_is_reported_and_left_up(iso, capsys):
    name = iso.name("armstuck")
    iso.write_mapping(name, uuid="", engine="claude")
    tmux = _PickerTmux(name, 1_000_000.0, sel=0, moves=False)
    _run_pass(iso, tmux)
    err = capsys.readouterr().err
    assert "left up for a human" in err
    assert tmux.confirmed == ""  # NOTHING was confirmed


@pytest.mark.parametrize(("mode", "confirmed"), [("full", OPTIONS[1]), ("off", "")])
def test_wed_07_stale_on_wake_mail_preserves_resume_picker_handling(iso, capsys, mode, confirmed):
    """A real classifier + moving picker + stale parked mail must still reach MON-11.

    FIX-REVERT: restore the blocked-only monitor gate -> the full-context case never
    answers the picker. The off control preserves the existing AUTO-RESUME knob.
    """
    import io
    import json
    import time
    from dataclasses import replace
    from datetime import datetime, timezone

    from cct import engines, inbox, monitor

    name = iso.name("parked-picker")
    iso.write_mapping(name, uuid="", engine="claude")
    inbox.park(iso.cfg, name, "sender", "brief waiting for revival")
    row = inbox.rows(iso.cfg, name)[0]
    row["ts"] = datetime.fromtimestamp(time.time() - 700, timezone.utc).isoformat()
    pathlib.Path(inbox.path(iso.cfg, name)).write_text(json.dumps(row) + "\n")
    cfg = replace(iso.cfg, auto_resume=mode)
    tmux = _PickerTmux(name, time.time(), sel=0)
    world = _StubWorld(cfg, tmux)
    assert (
        engines.input_line_text("claude", tmux.capture_pane(name).split("Enter to confirm")[1])
        is None
    )
    assert monitor.classify(cfg, world, name) == "wedged"
    assert len(inbox.rows(cfg, name)) == 1
    result = monitor.monitor_pass(cfg, world, reap="off", out=io.StringIO())
    assert result[name] == "wedged"  # the pre-answer observation, like the existing blocked case
    assert tmux.confirmed == confirmed
    assert bool(tmux.keys) == bool(confirmed)
    assert ("answered the resume picker" in capsys.readouterr().err) == bool(confirmed)
    assert inbox.rows(cfg, name) == [row]  # answering never discards the parked brief


# ── #1515 security review: whose menu is it? No key on any doubt ─────────────────────────────────
MENU = "\n".join(
    [
        " This session is 21d 4h old and 187k tokens.",
        "  ❯ 1. Resume from summary (recommended)",
        "    2. Resume full session as-is",
        "    3. Don't ask me again",
    ]
)


def _answer(p, cfg=None):
    return autoresume.answer_resume_picker(cfg or FakeCfg("full"), FakeWorld(p), "s")


def test_ar_17_a_person_at_the_menu_keeps_it():
    p = FakePicker(attached=[True])
    assert _answer(p) == "attended"
    assert p.keys == []


def test_ar_18_a_person_who_attaches_after_the_move_stops_the_enter():
    """The Down is already sent, nothing goes after it: their Up would make Enter pick the lossy
    row, which compacts the session."""
    p = FakePicker(attached=[False, True])
    assert _answer(p) == "attended"
    assert p.keys == ["Down"] and p.confirmed == ""
    # and right before the Enter is really where it is asked: nothing sits between the two
    q = FakePicker()
    assert _answer(q) == "answered"
    assert q.calls[-3:] == ["capture", "attached?", "send_enter"]


def test_ar_19_an_unreadable_client_list_counts_as_a_person():
    class _Broken(FakePicker):
        def has_human_client(self, name, *, unsure=False):
            raise OSError("no tmux")

    p = _Broken()
    assert _answer(p) == "attended"
    assert p.keys == []


def test_ar_20_a_selection_moved_back_before_enter_is_not_confirmed():
    """Someone pressed Up and left again: the last read shows it, whoever it was."""

    class _MovedBack(FakePicker):
        def capture_pane(self, name, scrollback=None):
            if self.keys and self.calls.count("capture") == 2:
                self.sel = 0
            return super().capture_pane(name, scrollback)

    p = _MovedBack()
    assert _answer(p) == "unverified"
    assert p.keys == ["Down"] and p.confirmed == ""


def test_ar_21_a_private_agent_gets_no_key_and_no_read(monkeypatch):
    monkeypatch.setattr(privacy, "may_be_private", lambda c, n: True)
    p = FakePicker()
    assert _answer(p) == "private"
    assert p.keys == [] and p.calls == []


def test_ar_22_the_private_answer_is_yes_whenever_it_cannot_be_read(iso, monkeypatch):
    name, other = iso.name("priv"), iso.name("pub")
    iso.write_mapping(name, uuid="", engine="claude", fleet="hidden")
    iso.write_mapping(other, uuid="", engine="claude", fleet="open")
    may = privacy.may_be_private
    assert may(iso.cfg, name) is False  # no private fleet on this host
    monkeypatch.setattr(privacy, "_fleets", lambda c: frozenset({"hidden"}))
    assert may(iso.cfg, name) is True
    assert may(iso.cfg, other) is False
    assert may(iso.cfg, iso.name("no-mapping")) is True

    def unreadable(cfg):
        raise OSError("settings store")

    monkeypatch.setattr(privacy, "_fleets", unreadable)
    p = _PickerTmux(name, 1_000_000.0)
    assert _run_pass(iso, p)[name] == "blocked"  # the state stays, and no key goes
    assert p.keys == []


RULE = "─" * 40


@pytest.mark.parametrize(
    "draft",
    [
        "❯ half typed line",
        "❯ resume full session as-is or not",
        "❯ resume full session as-is",
        "❯ 1. Resume from summary",
        f"{RULE}\n❯ half typed line\n{RULE}\n  ? for shortcuts",
        f"{RULE}\n❯ 2. Resume full session as-is\n{RULE}\n  ? for shortcuts",
    ],
)
@pytest.mark.parametrize(
    "gap", ["\n", "\n       a description\n\n", "\n Enter to confirm · Esc to cancel\n\n"]
)
def test_ar_23_a_draft_below_the_menu_gets_no_key(draft, gap):
    p = FakePicker(body=MENU + gap + draft)
    assert _answer(p) == "unverified"
    assert p.keys == []


def test_ar_24_a_label_with_words_behind_it_is_no_option():
    unnumbered = MENU.replace("1. ", "").replace("2. ", "").replace("3. ", "")
    assert autoresume._marked_option(MENU) == "resume from summary"
    assert autoresume._marked_option(unnumbered) == "resume from summary"
    assert autoresume._marked_option(unnumbered + "\n❯ resume full session as-is") == ""
    please = MENU.replace("  ❯ 1.", "    1.").replace("    2.", "  ❯ 2.")
    assert autoresume._marked_option(please) == "resume full session as-is"
    assert autoresume._marked_option(please.replace("as-is", "as-is please")) == ""
    twice = please.replace("3. Don't", "2. Don't")  # numbers that do not count up: not this menu
    assert autoresume._marked_option(twice) == ""


def _menu_shape(shape, sel):
    """The live menu as the newly blocked screens draw it."""
    rows = [("  ❯ " if i == sel else "    ") + o for i, o in enumerate(OPTIONS)]
    if shape == "described":
        rows = [r for o in rows for r in (o, "       what this choice does")]
    head = [" This session is 21d 4h old and 187k tokens."]
    return "\n".join(([RULE] if shape == "ruled" else []) + head + rows)


@pytest.mark.parametrize("shape", ["plain", "ruled", "described"])
@pytest.mark.parametrize(
    ("sel", "keys"),
    [(0, ["Down", "Enter"]), (1, ["Down"] * 3 + ["Enter"]), (2, ["Down"] * 2 + ["Enter"])],
)
def test_ar_25_the_keys_the_monitor_sends_on_a_menu_without_its_hint(iso, shape, sel, keys):
    """These read `input_busy` before #1515 and got no key; now exactly these, on the full row."""

    class _Shaped(_PickerTmux):
        def capture_pane(self, name, scrollback=None):
            self.calls.append("capture")
            return _menu_shape(shape, self.sel)

    name = iso.name("shaped")
    iso.write_mapping(name, uuid="", engine="claude")
    tmux = _Shaped(name, 1_000_000.0, sel=sel)
    assert _run_pass(iso, tmux)[name] == "blocked"
    assert tmux.keys == keys
    assert tmux.confirmed == "2. Resume full session as-is"
    watched = _Shaped(name, 1_000_000.0, sel=sel, attached=[True])
    assert _run_pass(iso, watched)[name] == "blocked"
    assert watched.keys == []


def test_ar_26_the_real_client_list_says_unsure_when_tmux_fails(iso, monkeypatch):
    from types import SimpleNamespace

    from cct.tmuxctl import Tmux

    gone = iso.name("no-such-session-here")
    assert Tmux(iso.cfg).has_human_client(gone) is False
    assert Tmux(iso.cfg).has_human_client(gone, unsure=True) is True
    for listed, human in (("1\n0\n", True), ("1\n", False), ("", False)):  # 1 = cct's own client
        got = SimpleNamespace(returncode=0, stdout=listed)
        monkeypatch.setattr(Tmux, "run", lambda self, *a, _got=got, **k: _got)
        assert Tmux(iso.cfg).has_human_client(gone, unsure=True) is human


@pytest.mark.integration
def test_ar_08_send_key_reaches_a_real_pane(iso):
    """The REAL tmuxctl primitive, against a REAL pane — the simulator cannot prove this.

    Everything above drives a fake, which is right for the selection logic and says nothing
    about whether tmux takes a NAMED key at all. `send_key` also has to report its outcome:
    a Down that tmux refused leaves the selection where it was, and the answerer's whole
    safety argument rests on noticing that.
    """
    from cct.tmuxctl import Tmux

    name = iso.name("sendkey")
    iso.raw_session(name)
    tmux = Tmux(iso.cfg)
    assert tmux.send_key(name, "Down") is True
    assert tmux.send_key(iso.name("no-such-session-here"), "Down") is False


def test_ar_09_the_arm_fires_only_on_blocked(iso, capsys):
    """W1/W4: only `blocked` and its `wedged` overlay may reach the picker answerer.

    The pane below IS picker-shaped — `is_resume_picker` says True — but it is a quote above
    claude's own input box, so the state is `idle`, not `blocked`. So the arm must not run:
    without the state guard it would reach a pane it has no business typing into, which is
    exactly the AR2 exposure. The
    assertion discriminates because a picker-shaped pane is the only input for which "the arm
    never ran" and "the arm ran and declined" differ.
    """
    name = iso.name("notblocked")
    iso.write_mapping(name, uuid="", engine="claude")
    body = "\n".join(
        [
            " This session is 21d 4h old and 187k tokens.",
            "   1. Resume from summary (recommended)",
            "  ❯ 2. Resume full session as-is",
            "   3. Don't ask me again",
            "─" * 40,
            "❯ ",
            "─" * 40,
            "  ? for shortcuts",
        ]
    )
    assert autoresume.is_resume_picker(body)
    tmux = _PickerTmux(name, 1_000_000.0, body=body)
    res = _run_pass(iso, tmux)
    assert res[name] == "idle"  # picker-SHAPED, but not a live dialog
    assert tmux.keys == []  # the arm never ran
    assert "auto-resume" not in capsys.readouterr().err


class _SendWorld:
    class tmux:  # noqa: N801 the attribute name _settle reads
        @staticmethod
        def has_session(_name):
            return True


def _settle_with(monkeypatch, states, answer):
    """Drive messaging._settle over a scripted state sequence with a stub answerer."""
    from cct import messaging

    seq = iter(states)
    monkeypatch.setattr(messaging, "_classify", lambda *a, **k: next(seq))
    monkeypatch.setattr(autoresume, "answer_resume_picker", answer)
    messaging._settle(FakeCfg("full"), _SendWorld(), "s", "claude", None, None, None)


def test_ar_10c_send_answers_the_picker_at_most_once_per_send(monkeypatch):
    """ONE attempt per send: a picker that is back after an `answered` is refused (rc 2),
    not answered again. Without the guard a picker that keeps coming back is a loop."""
    from cct.errors import EXIT_BLOCKED, CctError

    calls = []

    def answer(cfg, world, name):
        calls.append(name)
        assert len(calls) == 1, "answered the picker a second time in one send"
        return "answered"

    with pytest.raises(CctError) as ei:
        _settle_with(monkeypatch, ["blocked", "blocked"], answer)
    assert ei.value.exit_code == EXIT_BLOCKED
    assert calls == ["s"]


def test_ar_10d_send_tries_the_picker_only_on_blocked(monkeypatch):
    """The other block states (rate limit, usage cap, login) refuse without touching the
    pane: the answerer is never called for them."""
    from unittest.mock import Mock

    from cct.errors import EXIT_BLOCKED, CctError

    answer = Mock(return_value="answered")
    with pytest.raises(CctError) as ei:
        _settle_with(monkeypatch, ["rate_limited"], answer)
    assert ei.value.exit_code == EXIT_BLOCKED
    assert answer.call_count == 0


LIVE_PICKER = r"""
import os, sys, termios, time, tty
# RAW MODE, like a real TUI. In cooked mode os.read blocks for a newline and the terminal
# ECHOES an arrow key as the literal text "^[[B" — measured: the fixture then never moved, and
# the answerer correctly reported `unverified` for a picker that genuinely was not listening.
# A fixture that cannot receive the keystroke tests nothing.
tty.setraw(sys.stdin.fileno())
def w(line):
    sys.stdout.write(line + "\r\n")
    sys.stdout.flush()
opts = ["1. Resume from summary (recommended)",
        "2. Resume full session as-is",
        "3. Don't ask me again"]
sel = 0
def draw():
    w("This session is 21d 4h old and 187k tokens.")
    w("Resuming the full session will consume a substantial portion of your usage limits.")
    for i, o in enumerate(opts):
        w(("  \u276f " if i == sel else "    ") + o)
    w("Enter to confirm \u00b7 Esc to cancel")
draw()
fd, chosen = sys.stdin.fileno(), None
while chosen is None:
    ch = os.read(fd, 1)
    if not ch:
        break
    if ch == b"\x1b":
        seq = os.read(fd, 2)
        if seq.endswith(b"B"):
            sel = (sel + 1) % len(opts); draw()      # WRAPS, like the shipped picker
        elif seq.endswith(b"A"):
            sel = (sel - 1) % len(opts); draw()
    elif ch in (b"\r", b"\n"):
        chosen = opts[sel]
open(sys.argv[1], "w").write(chosen or "")
w("resumed: " + (chosen or ""))
time.sleep(300)
"""


@pytest.mark.integration
def test_ar_10_send_answers_a_live_picker(iso):
    """AR-10, the SEND path: a DM to a stuck agent answers the picker on the way through.

    A dormant revive parks on the picker, and the monitor would clear it at the next sweep —
    but the use case is a human messaging a stuck agent, so a sweep's latency is the wrong
    answer.

    The target is a LIVE picker that moves only for a real arrow key and WRAPS like the
    shipped one, so liveness is a property of the fixture rather than an assumption in a
    double. It is built with `raw_session` rather than a spawn ON PURPOSE: a spawn runs the
    TITLER, which injects `/rename` AND AN ENTER into whatever is on screen — measured, it
    answers the picker itself and the race makes the test meaningless. (That collision is
    real and is reported separately; the titler treats the picker's selection glyph as a ready
    marker, which is AR1's defect in a different module.)

    The assertion is that the picker got ANSWERED on the target row. Whether the subsequent
    delivery completes is the SND suite's business, not this arm's — a bare script cannot
    satisfy content verification, and asserting on it would test the fixture, not the feature.
    """
    name = iso.name("arsend")
    script = pathlib.Path(iso.state_dir) / "live_picker.py"
    script.write_text(LIVE_PICKER)
    choice = pathlib.Path(iso.state_dir) / "picked.txt"
    iso.raw_session(name, f"python3 {script} {choice}")
    iso.write_mapping(name, uuid="44444444-4444-4444-8444-444444444444")
    wait_for(lambda: "Resume full session as-is" in iso.pane_text(name), desc="picker up")
    r = iso.run(
        "send",
        name,
        "hello after the picker",
        env={"CCT_SEND_SETTLE_TIMEOUT": "3", "CCT_SEND_TOTAL_TIMEOUT": "8"},
    )  # rc is deliberately unchecked: the ARM is "the picker got answered", not the delivery
    wait_for(
        lambda: choice.exists() and choice.read_text(),
        desc="picker answered",
        diag=lambda: f"rc={r.returncode} err={r.stderr!r}\nPANE:\n{iso.pane_text(name)}",
    )
    assert choice.read_text() == "2. Resume full session as-is"


@pytest.mark.integration
def test_ar_10b_a_static_picker_is_probed_once_then_still_refused(iso):
    """AR-10b, the other half of DLG-05: knob ON, but the picker is a PICTURE.

    A static pane cannot move, so liveness is never proven and NOTHING is confirmed — the
    send falls through to the same rc 2 refusal it always gave. What byte-identity costs is
    one probe keystroke, which is the price of being able to tell a live dialog from a
    picture of one at all. The message itself is still not typed, which is what the keystone
    was protecting.
    """
    from test_dlg import DLG_RESUME, _static_target

    name = _static_target(iso, "arstatic", DLG_RESUME)
    r = iso.run(
        "send",
        name,
        "please do not compact me",
        env={"CCT_SEND_SETTLE_TIMEOUT": "3", "CCT_SEND_TOTAL_TIMEOUT": "8"},
    )
    assert r.returncode == 2 and "dialog" in r.stderr
    assert "please do not compact me" not in iso.pane_text(name)  # the MESSAGE never landed
