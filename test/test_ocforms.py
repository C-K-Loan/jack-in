"""S1 (P0): every inline opencode form is HELD, so an agent `cct send` never types into it.

opencode hides its input box while a permission or question waits, and its keys are live: a digit
picks (and on a single question SUBMITS) an option, Enter grants "Always allow". Fixtures: the
question capture is REAL (1.19.6, loopback fake model); the second-stage and multi/tab screens are
SYNTHETIC from the 1.19.6 TUI source (labelled in each file's first line).
"""

import dataclasses
import types

import pytest
from test_prm import FakeTmux, answer, audit, hash_of, oc_ansi, real

from cct import engines, messaging, promptcli, prompts
from cct.errors import CctError
from cct.tmuxctl import Frame

# fixture -> (kind, form)
FORMS = {
    "opencode-approval.txt": ("permission", "permission"),
    "opencode-perm-always.txt": ("permission-always", "permission"),
    "opencode-perm-always-star.txt": ("permission-always", "permission"),
    "opencode-perm-reject-sub.txt": ("permission-reject", "free-text"),
    "opencode-question-single.txt": ("opencode-question", "single-select"),
    "opencode-question-multi.txt": (
        "opencode-question",
        "multi-tab",
    ),  # REAL: a lone `multiple` question still draws the tab row (Toppings, Confirm)
    "opencode-question-tabs.txt": ("opencode-question", "multi-tab"),
    "opencode-question-tabs-review.txt": ("opencode-question", "multi-tab"),
    "opencode-nobox-unknown.txt": ("opencode-form", ""),
}
NEGATIVES = ["opencode-idle.txt", "opencode-busy.txt", "opencode-home.txt"]


def _state(pane):
    fr = Frame(dead=False, cursor=None, scroll=pane, plain=pane, esc=pane)
    cfg = types.SimpleNamespace(
        tmux_socket="", tmux_bin="tmux", send_settle_timeout=5, send_total_timeout=5
    )
    world = types.SimpleNamespace(tmux=None)  # any tmux touch (a keystroke) would raise
    obs = types.SimpleNamespace(pane_text=lambda: pane)
    return messaging._classify(cfg, None, "opencode", obs, world, "n", fr)


@pytest.mark.parametrize("fname", FORMS)
def test_ocf_01_every_form_is_open_and_the_send_state_is_blocked(fname):
    pane = real(fname)
    kind, form = FORMS[fname]
    assert engines.form_open("opencode", pane) == (form or kind), fname
    assert _state(pane) == "blocked", fname


@pytest.mark.parametrize("fname", [f for f in FORMS if f != "opencode-nobox-unknown.txt"])
def test_ocf_02_the_ladder_itself_is_not_idle_on_a_named_form(fname):
    assert engines.classify("opencode", real(fname)) == "blocked", fname


@pytest.mark.parametrize("fname", NEGATIVES)
def test_ocf_03_a_normal_pane_is_no_form_and_still_takes_sends(fname):
    pane = real(fname)
    assert engines.form_open("opencode", pane) == "", fname
    assert prompts.detect("opencode", pane) is None
    assert _state(pane) != "blocked", fname


def test_ocf_04_the_question_capture_reads_like_the_screen():
    d = prompts.detect("opencode", real("opencode-question-single.txt"))
    assert (d.kind, d.form, d.question) == (
        "opencode-question",
        "single-select",
        "Which colour for the fake chart?",
    )
    assert [(o["n"], o["label"], o["key"]) for o in d.options] == [
        (1, "Red", "1"),
        (2, "Blue", "2"),
        (3, "Type your own answer", "3"),
    ]
    assert [bool(o.get("free")) for o in d.options] == [False, False, True]
    assert not any(t in d.tail + d.question for t in ("┃", "esc dismiss", "↑↓"))
    assert d.tail == d.tail.strip() and d.keys == prompts.DIGIT_KEYS


def test_ocf_05_multi_select_reads_the_ticks_and_drops_the_hint():
    d = prompts.detect("opencode", real("opencode-question-multi.txt"))
    assert d.multi and d.question == "Pick fake toppings"  # "(select all that apply)" dropped
    assert [(o["n"], o.get("checked")) for o in d.options] == [(1, False), (2, False), (3, False)]
    ticked = prompts.detect("opencode", real("opencode-question-multi-picked.txt"))
    assert [o["checked"] for o in ticked.options] == [True, False, False]


def test_ocf_06_tabs_and_the_review_tab():
    d = prompts.detect("opencode", real("opencode-question-tabs.txt"))
    assert d.tabs == ["Size", "Speed", "Confirm"] and d.question == "Fake size?"
    assert [o["label"] for o in d.options] == ["Small", "Large", "Type your own answer"]
    r = prompts.detect("opencode", real("opencode-question-tabs-review.txt"))
    assert r.tabs == ["Size", "Speed", "Confirm"] and r.options == []
    assert (d.tab, r.tab) == (None, None)  # a plain capture carries no highlight
    assert r.question == "Review Size: Small Speed: Fast"
    second = prompts.detect("opencode", real("opencode-question-tabs-2.txt"))
    assert second.question == "Fake speed?" and [o["label"] for o in second.options][:2] == [
        "Fast",
        "Slow",
    ]


def test_ocf_07_always_allow_stage_names_the_patterns_and_both_buttons():
    d = prompts.detect("opencode", real("opencode-perm-always.txt"))
    assert (d.kind, d.axis) == ("permission-always", "h")
    assert [o["label"] for o in d.options] == ["Confirm", "Cancel"]
    assert "- touch *" in d.question and "⇆" not in d.question
    star = prompts.detect("opencode", real("opencode-perm-always-star.txt"))
    assert star.question == "Always allow:\nThis will allow webfetch until OpenCode is restarted."
    # a stage whose choices row is missing still holds, with no buttons
    bare = prompts.detect("opencode", "  ┃  △ Always allow\n  ┃  This will allow x\n")
    assert (bare.kind, bare.options, bare.form, bare.axis) == ("permission-always", [], "", "")


def test_ocf_08_reject_textarea_is_free_text():
    d = prompts.detect("opencode", real("opencode-perm-reject-sub.txt"))
    assert (d.kind, d.form, d.free_text, d.options) == ("permission-reject", "free-text", True, [])
    assert "tell opencode what to do differently" in d.question


HELD = ["opencode-nobox-unknown.txt"]


@pytest.mark.parametrize("fname", HELD)
def test_ocf_09_cct_answer_refuses_picks_and_text_on_every_held_kind(fname):
    d = prompts.detect("opencode", real(fname))
    for call in (lambda: promptcli.plan_pick(d, [1]), lambda: promptcli.plan_text(d)):
        with pytest.raises(CctError, match="held, not answerable here yet"):
            call()


def test_ocf_10_the_net_needs_a_session_screen_and_no_box():
    assert prompts.opencode_detect(["  ┃  hello", "  ┃  build · model"]) is None  # no ▣ row
    unknown = real("opencode-nobox-unknown.txt")
    d = prompts.detect("opencode", unknown)
    assert (d.kind, d.form, d.options) == ("opencode-form", "", [])
    assert "cannot read" in d.question
    # the same screen WITH the box back is a normal pane
    assert prompts.detect("opencode", unknown + "  ╹▀▀▀▀\n   /tmp  ctrl+p commands\n") is None


def test_ocf_11_answered_history_above_the_box_is_not_a_form():
    pane = real("opencode-question-single.txt") + real("opencode-idle.txt")
    assert engines.form_open("opencode", pane) == ""


@pytest.mark.parametrize("marker", ["ctrl+p commands", "tab agents", "esc interrupt"])
def test_ocf_12_a_footer_or_busy_marker_alone_keeps_a_session_screen_free(marker):
    pane = f"     ▣  Build · Fake Model\n\n  ┃\n  ┃  next\n   {marker}\n"
    assert prompts.opencode_detect(prompts.tail_rows(pane)) is None


def test_ocf_13_a_question_block_that_starts_at_the_top_or_is_empty():
    top = "  ┃  Pick one?\n  ┃  1. A\n  ┃  enter submit  esc dismiss\n"
    d = prompts.detect("opencode", top)
    assert (d.question, [o["label"] for o in d.options]) == ("Pick one?", ["A"])
    only = prompts.detect("opencode", "  ┃  enter submit  esc dismiss\n")
    assert (only.kind, only.question, only.options, only.tabs) == ("opencode-question", "", [], [])


# ── S3: the permission's second stages are answerable (human click only) ────────────────────────
@pytest.fixture
def acfg(tmp_path, monkeypatch):
    monkeypatch.setenv("CCT_ANSWER_GAP_S", "0")
    env = {"CCT_ANSWER_GAP_S": "0", "CCT_ANSWER_SETTLE_S": "0"}
    return types.SimpleNamespace(host_label="hh", env=env, cct_dir=str(tmp_path / "cct"))


ALWAYS = real("opencode-perm-always.txt")
REJECT = real("opencode-perm-reject-sub.txt")


def _always_ansi(sel):
    """The Confirm/Cancel row as opencode paints it: the selected label on its own background."""
    lab = [
        f"\x1b[48;5;215m Confirm \x1b[48;5;234m  \x1b[38;5;8mCancel\x1b[48;5;234m{' ' * 40}",
        f"\x1b[48;5;234m Confirm  \x1b[48;5;215m Cancel \x1b[48;5;234m{' ' * 40}",
    ][sel]
    return ALWAYS.replace("   Confirm   Cancel", "\x00").split("\x00")[0] + lab + "\n"


@pytest.mark.parametrize("sel", [0, 1])
def test_ocf_13_the_always_stage_reads_the_highlight_off_the_colour_capture(sel):
    esc = _always_ansi(sel)
    d = prompts.opencode_detect(prompts.tail_rows(ALWAYS), esc)
    assert d.kind == "permission-always" and d.keys == prompts.OC_KEYS
    assert [o["selected"] for o in d.options] == [sel == 0, sel == 1]
    assert prompts.opencode_detect(prompts.tail_rows(ALWAYS)).options[0]["selected"] is False


def test_ocf_14_always_stage_picks_are_planned_from_the_highlight():
    rows = prompts.tail_rows(ALWAYS)
    on_confirm = prompts.opencode_detect(rows, _always_ansi(0))
    on_cancel = prompts.opencode_detect(rows, _always_ansi(1))
    assert promptcli.plan_pick(on_confirm, [1]) == ["Enter"]
    assert promptcli.plan_pick(on_confirm, [2]) == ["Right", "Enter"]
    assert promptcli.plan_pick(on_cancel, [1]) == ["Right", "Enter"]
    blind = prompts.opencode_detect(rows)  # no colour: Confirm may not be the highlighted one
    with pytest.raises(CctError, match="cannot tell which choice is highlighted"):
        promptcli.plan_pick(blind, [1])


def test_ocf_15_reject_text_types_then_enter_and_a_pick_has_nothing_to_pick():
    d = prompts.detect("opencode", REJECT)
    assert d.keys == prompts.OC_REJECT_KEYS
    assert promptcli.plan_text(d) == ([], ["Enter"])
    with pytest.raises(CctError, match="no options"):
        promptcli.plan_pick(d, [1])


def test_ocf_16_the_two_click_flow_allow_always_then_confirm(acfg):
    tm = FakeTmux({"oc": real("opencode-approval.txt")}, act={"oc": 1})
    tm.esc = {"oc": oc_ansi(0)}  # Allow once highlighted
    tm.after["oc"] = ALWAYS  # Enter on "Allow always" opens the confirm stage
    eng = {"oc": "opencode"}
    args = ["oc", "--hash", hash_of(real("opencode-approval.txt")), "--pick", "2", "--from", "user"]
    assert answer(acfg, tm, args, eng) == 0
    assert tm.keys == ["Right", "Enter"]  # ONE click only reached the confirm stage
    assert tm.panes["oc"] == ALWAYS  # nothing confirmed it
    tm.esc = {"oc": _always_ansi(0)}
    tm.after["oc"] = real("opencode-idle.txt")
    assert (
        answer(acfg, tm, ["oc", "--hash", hash_of(ALWAYS), "--pick", "1", "--from", "user"], eng)
        == 0
    )
    assert tm.keys == ["Right", "Enter", "Enter"]
    assert [r["kind"] for r in audit(acfg)] == ["permission", "permission-always"]


def test_ocf_17_reject_reason_is_typed_by_a_human_and_a_stale_screen_is_refused(acfg):
    tm = FakeTmux({"oc": REJECT}, act={"oc": 1})
    eng = {"oc": "opencode"}
    with pytest.raises(CctError, match="changed"):
        answer(acfg, tm, ["oc", "--hash", "0" * 16, "--text", "use rg instead"], eng)
    assert tm.keys == [] and tm.lit == []
    assert (
        answer(
            acfg, tm, ["oc", "--hash", hash_of(REJECT), "--text", "use rg", "--from", "user"], eng
        )
        == 0
    )
    assert tm.lit == ["use rg"] and tm.keys == ["Enter"]
    assert audit(acfg)[0]["kind"] == "permission-reject"


def test_ocf_18_two_labels_need_a_base_background_to_name_the_highlight():
    lab = ["A", "B"]
    one = "\x1b[48;5;1m A \x1b[48;5;2m B \x1b[48;5;2m" + " " * 30
    assert prompts._oc_selected(one, lab) == 0
    flat = "\x1b[48;5;2mA B" + " " * 30  # nobody stands out
    assert prompts._oc_selected(flat, lab) is None
    both = "\x1b[48;5;1mA \x1b[48;5;3mB\x1b[48;5;2m" + " " * 30  # both differ from the row
    assert prompts._oc_selected(both, lab) is None


@pytest.mark.parametrize("fname", ["opencode-modal-models.txt", "opencode-modal-sessions.txt"])
def test_ocf_modal_overlay_reads_blocked_never_idle(fname):
    """S5: the box stays drawn behind an overlay, so only its `esc` title row blocks the send."""
    pane = real(fname)
    assert engines.classify("opencode", pane) == "blocked"
    assert _state(pane) == "blocked"
    assert engines.classify("opencode", real("opencode-idle.txt")) != "blocked"


def test_ocf_modal_check_is_opencode_only():
    """Other engines skip the title-row net: one with marks (goose), one with none."""
    marked = next(e for n, e in engines.ENGINES.items() if n != "opencode" and e.dialog_marks)
    bare = next(e for e in engines.ENGINES.values() if not (e.dialog_marks or e.dialog_bottom))
    assert engines._engine_dialog(marked, "select model        esc") is False
    assert engines._engine_dialog(bare, "select model        esc") is False


def test_a_dialog_footer_that_ends_in_the_busy_marker_is_a_dialog():
    eng = dataclasses.replace(engines.ENGINES["codex"], dialog_marks=(), dialog_bottom=())
    tail = f"{eng.dialog_footer[0]} | {eng.busy_marker.lower()}"
    assert engines._engine_dialog(eng, tail) is True
