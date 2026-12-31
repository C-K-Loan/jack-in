"""Claude Code 2.1.339/2.1.340 prompts a spawned pane can sit behind: all are BLOCKED, and named.

(a) account/organization change before a conversation continues, (b) the Remote Control opt-in
at startup, (c) accept-edits asking before `mv`, (d) a permission prompt waiting while an unsent
message sits in the box. Fixture provenance: API_KEY is a REAL capture from claude 2.1.340 (the
selector widget every claude startup dialog uses); the rest are BUILT in that widget's shape with
the option words the 2.1.340 binary carries ("in a copy", "Enable Remote Control for all
sessions", the numbered Yes/No tool prompt). The exact wording of (a) and (b) was not reachable
without a subscription login: what is pinned is the widget shape and the readable title.
(e) is the 2.1 dangerous-removal permission variant (SYNTHETIC, from the live P0 report
2026-12-21: the auto-block countdown, the scrolled "↑ 9 more lines", the "tab to amend" footer;
the exact TUI glyphs may differ).
"""

import types

import pytest

from cct import engines, messaging
from cct.errors import CctError

API_KEY = """\
  Detected a custom API key in your environment
  ANTHROPIC_API_KEY: sk-ant-...sk-ant-x
  Do you want to use this API key?
    Yes
  ❯ No (recommended)
  Enter to confirm · Esc to cancel
"""
ACCOUNT = """\
  This conversation was started on a different account or organization. Continue anyway?
  ❯ 1. Exit and change login
    2. Continue in a copy
    3. Continue here
  Enter to confirm · Esc to cancel
"""
REMOTE = """\
  Enable Remote Control for all sessions?
  ❯ 1. Yes
    2. No, not now
  Enter to confirm · Esc to cancel
"""
MV = """\
 Bash command
   mv notes.txt archive/notes.txt
 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and don't ask again for mv commands
   3. No, and tell Claude what to do differently (esc)
"""
DRAFT = (
    " ❯ remember to also update the readme\n" + MV
)  # (d) an unsent message in the box, a prompt on top
COUNTDOWN = """\\
 Bash command
   <command text, 9+ lines; the top is scrolled away>
   ↑ 9 more lines
 Claude Code can't be sure it read this command the way the shell will, so it can't rule out
 a dangerous removal...
 ⚠ Claude Code will automatically block this request in 1:41
 Do you want to proceed?
 ❯ 1. Yes
   2. No
 tab to amend · ctrl+x r to report unwanted prompt · esc to cancel
"""  # (e) the dangerous-removal variant: blocked like every permission dialog

CASES = [
    (API_KEY, "Do you want to use this API key?"),
    (ACCOUNT, "Continue anyway?"),
    (REMOTE, "Enable Remote Control for all sessions?"),
    (MV, "Do you want to proceed?"),
    (DRAFT, "Do you want to proceed?"),
    (COUNTDOWN, "Do you want to proceed?"),
]


@pytest.mark.parametrize(("pane", "title"), CASES)
def test_cbp_01_each_prompt_is_blocked_whatever_the_input_box_holds(pane, title):
    for empty in (True, False):
        assert engines.classify("claude", pane, input_empty=empty) == "blocked"


@pytest.mark.parametrize(("pane", "title"), CASES)
def test_cbp_02_each_prompt_names_its_question(pane, title):
    assert title in engines.dialog_title(pane)
    assert engines.dialog_title(pane) != ""


def test_cbp_03_no_title_without_a_question_or_an_option_row():
    assert engines.dialog_title("") == ""
    assert engines.dialog_title("just some output\nmore output") == ""
    assert engines.dialog_title("❯ 1. Yes\n  2. No") == ""  # options with no question above


@pytest.mark.parametrize(("pane", "title"), CASES[:4])
def test_cbp_04_a_send_to_a_pane_behind_it_is_refused_rc2_with_the_reason(
    pane, title, monkeypatch, iso
):
    obs = types.SimpleNamespace(pane_text=lambda: pane)
    monkeypatch.setattr(messaging, "_classify", lambda *a, **k: "blocked")
    monkeypatch.setattr(messaging, "_die_if_dead", lambda *a: None)
    cfg = iso.cfg
    world = types.SimpleNamespace(tmux=types.SimpleNamespace(capture_pane=lambda n: pane))
    with pytest.raises(CctError) as ei:
        messaging._settle(cfg, world, "t", "claude", obs, None, {"engine": "claude"})
    assert ei.value.exit_code == messaging.EXIT_BLOCKED
    assert "message NOT typed" in str(ei.value) and "[dialog: " in str(ei.value)
    assert engines.dialog_title(pane) in str(ei.value)


@pytest.mark.parametrize(
    ("state", "pane"), [("usage_capped", MV), ("blocked", "a dialog with no question\n")]
)
def test_cbp_05_no_dialog_reason_unless_a_dialog_with_a_question_is_up(
    state, pane, monkeypatch, iso
):
    obs = types.SimpleNamespace(pane_text=lambda: pane)
    monkeypatch.setattr(messaging, "_classify", lambda *a, **k: state)
    monkeypatch.setattr(messaging, "_die_if_dead", lambda *a: None)
    world = types.SimpleNamespace(tmux=types.SimpleNamespace(capture_pane=lambda n: pane))
    with pytest.raises(CctError) as ei:
        messaging._settle(iso.cfg, world, "t", "claude", obs, None, {"engine": "claude"})
    assert "[dialog: " not in str(ei.value)
