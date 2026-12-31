"""Sweep 2026-12-24 (prompts), the FALSE reads: a dialog is known by its frame, never by words.

While the engine's own input box is the bottom of the screen no dialog is up, whatever the reply
above it, the human's own message, or the text typed into the box says.
"""

import pytest
import test_inject_form_enter as tife
from test_formsend import NAVIGATING, READY, TYPING
from test_prm import pane as form_pane
from test_wedge import MODAL

from cct import engines, prompts
from cct.errors import CctError

RULE = "─" * 60
MODE = "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
SHORT = "  ? for shortcuts\n"
# live 2026-12-23: an idle agent with this footer bounced every send as "a dialog is up"
MANAGE = "  ⏵⏵ bypass permissions on · 1 shell · ← 7 agents · ↓ to manage\n"
CODEX_FOOT = "\n  gpt-5.5 medium · ~/project\n  ← for agents · ? for shortcuts\n"
ASKS = "● Pushed the branch.\n\n  Do you want me to open a PR as well?\n\n✻ Baked for 12s\n\n"
ECHO = "❯ 1. fix the flake\n  2. then rebase\n\n● Done, both.\n\n"


def box(draft="", foot=MODE):
    return f"{RULE}\n❯ {draft}\n{RULE}\n{foot}"


def seen(engine, pane):
    """What `cct prompts` lists for a pane that has been quiet for a minute."""
    return prompts.detect(engine, pane, quiet=60, idle=True)


# ── B1: cct's own typed line does not turn the prose above it into a form ─────────────────────────
@pytest.mark.parametrize("foot", [MODE, MANAGE, SHORT, ""])
@pytest.mark.parametrize(
    "draft",
    [
        "",
        "[from cct-master] yes, open it",
        "[Pasted text #1 +12 lines]",
        "2 things first",
        "1. first\n  2. second",
        "[from a] do you want to merge?\n  ❯ 1. Yes\n    2. No",
        f"[from a] a report\n  {RULE}\n  would you like to proceed?",
    ],
)
def test_dfr_01_prose_above_the_input_box_is_never_a_form(draft, foot):
    pane = ASKS + box(draft, foot)
    assert engines.form_open("claude", pane) == ""
    assert seen("claude", pane) is None
    assert engines.input_line_text("claude", pane) is not None


@pytest.mark.parametrize(
    "said",
    [
        "Would you like to proceed with the merge?",
        "It is ready to code against now.",
        "I added a new MCP server entry.",
        "Press Enter to continue is what the installer printed.",
        "Paste the authorization code into the form.",
        "do you trust the contents of this repo?",
    ],
)
def test_dfr_02_every_catalog_phrase_is_prose_above_a_typed_line(said):
    assert engines.form_open("claude", f"● {said}\n\n" + box("[from a] ok")) == ""


@pytest.mark.parametrize("typed", ["[from a] ok", "[Pasted text #1 +3 lines]", "2 things first"])
def test_dfr_03_an_unframed_line_that_starts_with_a_bracket_or_digit_is_a_prompt_row(typed):
    """The capture may miss the frame: then the row's own shape decides, options stay options."""
    assert engines.form_open("claude", f"{ASKS}❯ {typed}\n") == ""
    assert engines.form_open("codex", f"• Allow command? is asked.\n\n› {typed}\n") == ""
    for option in ("1. Yes", "[ ] Auth", "[✔] Auth", "☐ Auth"):
        assert engines.form_open("claude", f"{ASKS}❯ {option}\n") == "permission"


def test_dfr_04_enter_is_pressed_after_cct_typed_below_a_question_in_prose(tmp_path, monkeypatch):
    class Prose(tife.Tmux):
        def capture_pane(self, name, scrollback=0):
            return ASKS + (box("[from cct-master] hello") if self.pasted else READY)

    tmux = Prose()
    tife._inject(tmp_path, monkeypatch, tmux)
    assert tmux.enters == 1


# ── B3 / B4: the human's numbered message and a quoted footer ─────────────────────────────────────
@pytest.mark.parametrize(
    "above",
    [
        ECHO,
        "❯ 1) status?\n\n● 1. gate is green\n  2. deploy waits\n\n",
        "● Two shapes:\n  1. the ❯ row is the prompt\n  2. the footer is below\n\n",
        "● The picker footer reads ↑/↓ to navigate and nothing else.\n\n",
        "● grep:\n  Enter to select · Esc to cancel\n\n",
    ],
)
@pytest.mark.parametrize("draft", ["", "2 more things: also bump the version", "[from a] hi"])
@pytest.mark.parametrize("foot", [MODE, MANAGE])
def test_dfr_05_lists_and_quoted_footers_above_the_box_are_history(above, draft, foot):
    pane = above + box(draft, foot)
    assert engines.form_open("claude", pane) == ""
    assert seen("claude", pane) is None  # B4: nothing to pick, so no key goes to the composer
    assert engines.input_line_text("claude", pane) == draft


def test_dfr_06_without_a_box_a_footer_or_a_cursor_on_an_option_holds():
    assert engines._dialog_chrome(["● The footer reads ↑/↓ to navigate."])  # unsure: held
    assert engines._dialog_chrome(["│ ↑↓/jk navigate  Enter select │"])
    assert not engines._dialog_chrome(["  1. the ❯ row", "  2. the footer"])
    assert engines._dialog_chrome(["  Pick", "❯ 1. Alpha", "  2. Beta"])  # no box: held


MENU_HINTS = [
    "  Enter to select · ↑/↓ to navigate · Esc to cancel",
    "  Enter to select · ↑/↓ to navigate ·\n  Esc to cancel",  # wrapped by a narrow pane
    "  Enter to select · ↑/↓ to navigate · Es",  # cut by it
    "  Type to search · ↑/↓ to navigate · Esc to close",
    "  Press ↑↓ to navigate · Enter to select · Esc to go back",
]


@pytest.mark.parametrize("hint", MENU_HINTS)
@pytest.mark.parametrize("cursor", ["❯ Dark", "  Dark"])
def test_dfr_12_a_menu_without_numbers_holds_by_its_hint(hint, cursor, tmp_path, monkeypatch):
    """#1503 review: only the footer tells such a menu, wherever in the row its words are."""
    menu = f"{RULE}\n   Select\n\n {cursor}\n   Light\n\n{hint}\n"

    class Menu(tife.Tmux):
        def capture_pane(self, name, scrollback=0):
            return menu if self.pasted else READY

    tmux = Menu()
    with pytest.raises(CctError):
        tife._inject(tmp_path, monkeypatch, tmux)
    assert tmux.enters == 0
    for pane in (
        menu,
        f"{menu}{RULE}\n",  # closed by a rule
        box("an old line") + menu,  # history above
        f"{RULE}\n❯ Dark\n  Light\n\n{hint}\n{RULE}\n",  # no title: nearest to a draft
        f"{RULE}\n❯ /theme\n{menu}",  # the echo of the command that opened it
    ):
        assert engines.form_open("claude", pane) == "dialog"


def test_dfr_13_a_typed_message_that_quotes_a_hint_is_a_draft():
    """Lanes' own review note, typed into an idle box: it must not hold its own Enter."""
    note = (
        '[from cct-lanes-master] the footer wraps ("↑/↓ to navigate" mid-row;\n  "Enter to select"'
    )
    pane = "● ok\n\n" + box(note + " without Esc to cancel), fix as\n  the review says", MANAGE)
    assert engines.form_open("claude", pane) == ""


# ── the frame itself ──────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("fname", TYPING + NAVIGATING)
def test_dfr_07_no_real_dialog_reads_as_an_input_box(fname):
    history = "● Earlier.\n" + box("an old line") + "● More.\n"
    for pane in (form_pane(fname), history + form_pane(fname)):
        assert engines.live_composer("claude", pane.splitlines()) is None
        assert engines.form_open("claude", pane)


@pytest.mark.parametrize(
    "pane",
    [
        "❯ \n",  # no frame at all
        f"{RULE}\n{RULE}\n",  # nothing between the rules
        f"{RULE}\n Bash command\n{RULE}\n",  # a dialog's title
        f"{RULE}\n❯ /login\n● Opening\n{RULE}\n",  # output between the rules: history
        f"{RULE}\n❯ 4. Chat about this\n  Enter to select · Esc to cancel\n{RULE}\n",
        box(foot=" Paste code here if prompted >\n"),  # a dialog that draws only its top rule
        box(foot=" ❯ fix the login bug\n   add dark mode\n"),
        box(foot="  1. Yes\n  2. No\n"),
        box(foot=" Login successful. Press Enter to continue\n"),
    ],
)
def test_dfr_08_an_unproven_box_is_none(pane):
    assert engines.live_composer("claude", pane.splitlines()) is None


def test_dfr_09_the_box_is_found_per_engine():
    assert engines.live_composer("claude", ("ok\n\n" + box("x")).splitlines()) == 3
    assert engines.live_composer(None, box().splitlines()) == 1
    assert engines.live_composer("gemini", box().splitlines()) is None
    typed = "• Allow command? is what it asks.\n\n› [from a] ok\n  and more" + CODEX_FOOT
    assert engines.live_composer("codex", typed.splitlines()) == 2
    assert engines.form_open("codex", typed) == ""
    assert engines.live_composer("codex", ["› 1. Yes", "  2. No", "  Press enter"]) is None
    for no_input in ("• Working", "  indented"):
        assert engines.live_composer("codex", (no_input + CODEX_FOOT).splitlines()) is None


# ── B5: the mode's words in a draft or an option are not the status footer ────────────────────────
def test_dfr_10_only_a_row_that_starts_with_the_mode_is_the_footer():
    draft = "please restart it with bypass permissions"
    pane = "● ok\n\n" + box(draft, SHORT)
    assert engines.input_line_text("claude", pane) == draft
    assert engines.classify("claude", pane) == "input_busy"
    assert engines.classify("claude", form_pane("claude-plan-approval.txt")) == "blocked"
    vim = "  -- INSERT -- ⏵⏵ bypass permissions on · 1 shell · esc to interrupt"
    for row in (MODE, "  bypass permissions on (shift+tab to cycle)", "│ ⏵⏵ auto mode on", vim):
        assert engines._is_status_footer(row)
    for typed in ("❯ what does ⏵⏵ mean", "  ❯ what does ⏵⏵ mean", "│ ❯ bypass permissions on"):
        assert not engines._is_status_footer(typed)
    assert engines.classify("claude", "ok\n" + box(foot=vim), input_empty=True) == "idle_bg"


# ── B9: a numbered answer in the history is not a modal over the input box ────────────────────────
@pytest.mark.parametrize("row", ["● Merged.", "  ⎿  Interrupted by user", "✻ Baked for 12s"])
def test_dfr_11_output_below_a_yes_row_means_it_was_answered(row):
    hint = box('Try "refactor <filepath>"')
    assert not engines.open_modal("claude", f"❯ 1. yes, merge it\n\n{row}\n\n{hint}")
    assert engines.open_modal("claude", MODAL + box("a stranded draft"))  # the wedge still shows
    assert engines.open_modal("claude", f"{row}\n{MODAL}")


# ── a list on an unframed screen: the composer's own signs decide, and an open menu has no draft ──
def test_dfr_14_a_named_picker_over_an_unframed_composer_is_history():
    named = "Resume session\n  is what I ran, then:\n❯ fix the login bug\n\n● Done.\n"
    for composer in (MODE, "❯\n"):
        pane = named + composer
        assert seen("claude", pane) is None
        assert engines.form_open("claude", pane) == ""
    assert seen("claude", named).kind == "resume-picker"  # neither footer nor composer: held
    assert engines.form_open("claude", named) == "resume-picker"


def test_dfr_15_an_open_menu_has_no_input_line_and_a_plain_prompt_row_has_one():
    assert engines.input_line_text("claude", "  Pick\n❯ 1. Alpha\n  2. Beta\n") is None
    assert engines.input_line_text("claude", "● ok\n\n❯ fix it\n") == "fix it"


# ── codex 0.179 draws the box between two rules (captures of #1407, trimmed) ──────────────────────
CX_HEAD = "  >_ OpenAI Codex (v0.179.0)\n     /tmp/cxlive-fakeroot/work/proj\n\n"
CX_ROW = "  fake-m default · /tmp/cxlive-fakeroot/work/proj"
CX_MARKS = "  ← for agents · ? for shortcuts"
CX_WARN = CX_MARKS + " " * 40 + "⚠ 1 warning · f2 to view"
CX_QUOTE = "• The picker footer reads ↑/↓ to navigate and nothing else.\n\n"


def ruled(draft="Ask Codex to do anything", status=f"{CX_ROW}\n{CX_MARKS}", above=""):
    return f"{CX_HEAD}{above}{RULE}\n› {draft}\n{RULE}\n{status}\n"


@pytest.mark.parametrize(
    "pane",
    [
        ruled(),  # home
        ruled("a half typed line", CX_ROW),  # draft: the marked row is gone
        ruled(above="• fake reply: done.\n\n", status=f"{CX_ROW} · why red?\n{CX_WARN}"),  # reply
        ruled(above="› SLOW please\n\n• Working (1s • esc to interrupt)\n\n"),  # busy
        ruled(above="■ Conversation interrupted - use /feedback\n\n"),  # interrupted, denied
        ruled(above="■ You’ve hit your usage limit. Try again later.\n\n"),
        ruled("1. first\n  2. second", CX_ROW),
        ruled(above=CX_QUOTE),
        ruled(above=f"› 1. Yes\n  2. No\n{RULE}\n"),  # an older rule in the history
    ],
)
def test_dfr_16_the_ruled_codex_box_is_the_composer(pane):
    rows = pane.splitlines()
    at = engines.live_composer("codex", rows)
    assert rows[at - 1] == RULE and rows[at].startswith("› ")
    assert engines.form_open("codex", pane) == ""


CX_ASK = "  Would you like to run the following command?\n\n"
CX_LIST = "› 1. Yes, proceed (y)\n  2. No (esc)"
CX_ENTER = "  Press enter to confirm or esc to cancel"


@pytest.mark.parametrize(
    "pane",
    [
        f"{CX_HEAD}{CX_ASK}{CX_LIST}\n\n{CX_ENTER}\n",  # exec approval as captured
        f"{CX_HEAD}{CX_ASK}{RULE}\n{CX_LIST}\n{RULE}\n{CX_ENTER}\n",
        f"{CX_HEAD}{RULE}\n{CX_LIST}\n{RULE}\n  enter select · esc back\n",
        f"{RULE}\n{CX_LIST}\n{CX_ENTER}\n{RULE}\n{CX_ROW}\n",  # hint closes the box
        f"{RULE}\n{CX_LIST}\n  enter continue · esc back · ^c quit\n{RULE}\n{CX_ROW}\n",
        f"{RULE}\n› Add notes\n  tab or esc to clear notes | enter\n{RULE}\n{CX_ROW}\n",
        ruled(status=f"{CX_ROW}\n{CX_ENTER}"),  # a second row without a mark
        ruled(status=f"{CX_ROW}\n{CX_MARKS}\n{CX_ENTER}"),  # more than the status block
        ruled(status=""),
        f"{RULE}\n{RULE}\n{CX_ROW}\n",  # nothing between the rules
        f"{RULE}\n Pick\n{RULE}\n{CX_ROW}\n",  # no prompt row
        f"{RULE}\n› a\n● output\n{RULE}\n{CX_ROW}\n",  # output between the rules
    ],
)
def test_dfr_17_a_ruled_codex_dialog_or_an_unproven_box_is_none(pane):
    assert engines.live_composer("codex", pane.splitlines()) is None


@pytest.mark.parametrize("hint", [CX_ENTER, "  ↑/↓ to navigate · enter to select"])
def test_dfr_18_a_framed_codex_dialog_is_still_a_dialog(hint):
    pane = f"{CX_HEAD}{CX_ASK}{RULE}\n{CX_LIST}\n{RULE}\n{hint}\n"
    assert engines.form_open("codex", pane)
