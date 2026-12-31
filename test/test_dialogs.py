"""Tool-permission dialogs of gemini, crush, goose, aider and opencode (and pi, which has none).

test/fixtures/*approval*.txt are REAL captures (2026-12-08, tmux pane, loopback fake model
that asks for one `touch` tool call): gemini 0.70.0 default approval mode, crush 0.102.0 (80 and
120 cols), goose 1.60.2 with GOOSE_MODE=approve, aider 0.86.2 with the diff edit format, opencode
1.19.6 with permission.bash=ask.

Before these markers crush read `cooking` (its busy footer stays on the bottom row), opencode read
`idle` (its footer's ready row stays on screen: a send would have typed into the modal) and aider
`input_busy`. pi has no approval mode at all: the same tool call ran with no dialog. qwen's dialog
needs no marker (test_qwen.py: the generic ladder reads it).
"""

import pathlib

import pytest

from cct.engines import classify


def _pane(name):
    body = pathlib.Path(__file__).parent.joinpath("fixtures", name).read_text()
    return "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))


def _tail(pane):
    """What monitor / messaging actually classify: the last 6 non-blank rows."""
    return "\n".join([ln for ln in pane.splitlines() if ln.strip()][-6:])


@pytest.mark.parametrize(
    ("engine", "fixture"),
    [
        ("gemini", "gemini-approval.txt"),
        ("crush", "crush-approval.txt"),
        ("goose", "goose-approval.txt"),
        ("aider", "aider-approval.txt"),
        ("opencode", "opencode-approval.txt"),
    ],
)
def test_dlgs_01_a_live_permission_dialog_is_blocked(engine, fixture):
    pane = _pane(fixture)
    assert classify(engine, pane) == "blocked"
    assert classify(engine, _tail(pane)) == "blocked"


def test_dlgs_02_crush_in_a_wide_pane_hides_the_modal_from_the_tail():
    # KNOWN LIMIT (docs C7k): at ~120 columns crush's sidebar fills the last 6 rows, so the
    # six-row tail carries only the busy footer. The whole pane is blocked, the tail reads
    # cooking. This pins the limit so a fix (a wider tail for crush) is noticed.
    pane = _pane("crush-approval-wide.txt")
    assert classify("crush", pane) == "blocked"
    assert classify("crush", _tail(pane)) == "cooking"


@pytest.mark.parametrize(
    ("engine", "fixture"),
    [("goose", "goose-approval-answered.txt"), ("aider", "aider-approval-answered.txt")],
)
def test_dlgs_03_an_answered_question_is_idle_again(engine, fixture):
    # goose repaints the open question as a closed one (the diamond turns hollow); aider leaves
    # `Run shell command? (Y)es/(N)o ... [Yes]: n` in the scrollback above its prompt.
    pane = _pane(fixture)
    assert classify(engine, pane) == "idle"
    assert classify(engine, _tail(pane)) == "idle"


def test_dlgs_04_aider_counts_only_the_bottom_row_as_the_question():
    idle = _pane("aider-approval-answered.txt")
    assert "(Y)es/(N)o" in idle
    quoted = "I will ask you (Y)es/(N)o soon\n" + _pane("aider-idle.txt")
    assert classify("aider", quoted) == "idle"


def test_dlgs_05_quoting_a_dialog_in_prose_does_not_block_an_engine_without_that_marker():
    # the markers are per engine: opencode's words in a claude pane are only words
    pane = "Allow once   Allow always   Reject\n❯ \n"
    assert classify("claude", pane) == "idle"
    assert classify("opencode", pane) == "blocked"


@pytest.mark.parametrize(
    "fixture", ["codex-hooks-dialog.txt", "codex-update-dialog.txt", "codex-trust-dialog.txt"]
)
def test_dlgs_06_a_codex_startup_dialog_is_blocked_not_idle(fixture):
    # G9: the numbered choice row passed for a prompt, so `cct ls`, the reaper and peek read these
    # `idle`. The REAL captures live with the dash fixtures (its parity test reads the same panes).
    path = pathlib.Path(__file__).parents[1] / "dash" / "tests" / "fixtures" / fixture
    body = path.read_text()
    pane = "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))
    assert classify("codex", pane) == "blocked"
    assert classify("codex", _tail(pane)) == "blocked"
