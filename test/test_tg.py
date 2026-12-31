"""TG section — TITLER-GUARD: the titler injects only into an IDLE pane (TEST_SPEC §44).

`set_title` types `/rename <name>` AND PRESSES ENTER. `_pane_takes_keys` is the single gate on
that, for both the immediate path and the deferred rename-when-ready titler, and it used to
read `!= "cooking"` — a denylist of one. Every other non-idle state is a pane where free text
plus an Enter does something nobody asked for.
"""

import pathlib

import pytest
from conftest import wait_for

from cct import rename
from cct.engines import ENGINES

CLAUDE = ENGINES["claude"]

# The real resume picker: its selection glyph IS the ready marker, which is exactly why the
# old gate let it through. Measured in the field with `/rename <name>` sitting inside it.
PICKER = "\n".join(
    [
        " This session is 21d 4h old and 187k tokens.",
        " Resuming the full session will consume a substantial portion of your usage limits.",
        " ❯ 1. Resume from summary (recommended)",
        "   2. Resume full session as-is",
        "   3. Don't ask me again",
        " Enter to confirm · Esc to cancel",
    ]
)
HUMAN_DRAFT = "─────────────\n ❯ fix the flaky test in\n─────────────\n"
IDLE = "─────────────\n ❯ \n─────────────\n"


class _Pane:
    def __init__(self, text):
        self.text = text

    def capture_pane(self, name, *a, **k):
        # No `cursor`: the gate reads the pane and nothing else. A stub method nothing calls
        # is dead weight in the harness, and the coverage gate says so about test code too.
        return self.text


class _World:
    def __init__(self, text):
        self.tmux = _Pane(text)


def test_tg_01_a_dialog_pane_is_refused_even_though_it_carries_the_ready_marker():
    """The picker's selection glyph IS the engine's ready marker. The old `!= "cooking"` gate
    saw a ready marker and
    a non-cooking state and said yes — and the Enter that follows CONFIRMS the selected row,
    which is the default, which is the lossy one."""
    assert rename._pane_takes_keys(_World(PICKER), CLAUDE, "s") is False


def test_tg_02_a_human_draft_is_refused_because_our_enter_would_submit_it():
    """The data-destroying case, and it stands on its own account: text on the prompt row is
    someone's unsent message, and `send_enter` sends it."""
    assert rename._pane_takes_keys(_World(HUMAN_DRAFT), CLAUDE, "s") is False


def test_tg_03_an_idle_pane_still_gets_its_title():
    """POSITIVE CONTROL. Without this, a gate that refused EVERYTHING would pass every case
    above — 'refused everything' must not read as success."""
    assert rename._pane_takes_keys(_World(IDLE), CLAUDE, "s") is True


def test_tg_03b_a_pane_with_no_ready_marker_defers_as_it_always_did():
    assert rename._pane_takes_keys(_World("still loading…"), CLAUDE, "s") is False


@pytest.mark.integration
def test_tg_04_the_titler_leaves_a_live_picker_untouched(iso):
    """End to end against a LIVE picker that answers arrow keys, so 'the titler did not
    interact' is measured on the dialog's own state rather than on our restraint.

    The load-bearing assertion is the LAST one: the picker made no choice. A titler that
    injected would have typed `/rename` and pressed Enter, and the picker would have recorded
    the DEFAULT row — the in-the-wild summary-resume this unit exists to stop.
    """
    from test_ar import LIVE_PICKER

    name = iso.name("titler")
    script = pathlib.Path(iso.state_dir) / "tg_picker.py"
    script.write_text(LIVE_PICKER)
    choice = pathlib.Path(iso.state_dir) / "tg_picked.txt"
    iso.raw_session(name, f"python3 {script} {choice}")
    iso.write_mapping(name, uuid="55555555-5555-4555-8555-555555555555")
    wait_for(lambda: "Resume full session as-is" in iso.pane_text(name), desc="picker up")

    from cct.resolve import World

    rename.set_title(iso.cfg, World(iso.cfg), name, "claude")
    pane = iso.pane_text(name)
    assert "/rename" not in pane  # nothing was typed at the dialog
    assert "❯ 1. Resume from summary" in pane  # selection never moved
    assert not choice.exists() or not choice.read_text()  # AND no choice was confirmed
