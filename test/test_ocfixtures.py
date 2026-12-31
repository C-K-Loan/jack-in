"""Every REAL opencode capture (test/oc_live_harness.py) reads the way the live screen means.

The `opencode-*.txt` fixtures headed `# REAL capture: ... installed binary ...` were taken from the
INSTALLED opencode 1.19.6 in a throwaway tmux against a loopback fake model (no network, no paid
model). This table pins what cct makes of each: the lifecycle state, `form_open` (what holds an
agent `cct send`), and the kind `cct prompts` shows. The opt-in live test (CCT_LIVE_OC=1,
test_oc_live.py) re-captures them all and fails when a new opencode moves a surface, so drift is a
red run, not a send typed into a dialog.

Where a capture disagreed with a detector, the detector was fixed in the same PR (see the PR body):
- the busy row after the first Esc reads `esc again to interrupt`, which is not `esc interrupt`;
- a lone `multiple` question still draws the tab row (`Toppings  Confirm`), and with two tabs the
  odd-one-out colour rule could not name the tab on show, so no answer was possible.
"""

from pathlib import Path

import pytest

from cct import engines, prompts

FIX = Path(__file__).resolve().parent.parent / "dash" / "tests" / "fixtures"
REAL = "# REAL capture: opencode 1.19.6, tmux 120x40, installed"

# fixture -> (engines.classify, engines.form_open, prompts.detect kind)
VERDICTS = {
    "opencode-home.txt": ("idle", "", None),
    "opencode-idle.txt": ("idle", "", None),
    "opencode-busy.txt": ("cooking", "", None),
    "opencode-busy-esc-armed.txt": ("cooking", "", None),
    "opencode-perm-bash.txt": ("blocked", "permission", "permission"),
    "opencode-perm-edit.txt": ("blocked", "permission", "permission"),
    "opencode-perm-extdir.txt": ("blocked", "permission", "permission"),
    "opencode-perm-webfetch.txt": ("blocked", "permission", "permission"),
    "opencode-perm-sub.txt": ("blocked", "permission", "permission"),
    "opencode-perm-always.txt": ("blocked", "permission", "permission-always"),
    "opencode-perm-always-star.txt": ("blocked", "permission", "permission-always"),
    "opencode-perm-always-cancel.txt": ("blocked", "permission", "permission"),
    "opencode-perm-reject-sub.txt": ("blocked", "free-text", "permission-reject"),
    "opencode-plan-exit.txt": ("blocked", "single-select", "opencode-question"),
    "opencode-question-single.txt": ("blocked", "single-select", "opencode-question"),
    "opencode-question-single-down.txt": ("blocked", "single-select", "opencode-question"),
    "opencode-question-custom-edit.txt": ("blocked", "single-select", "opencode-question"),
    "opencode-question-single-after.txt": ("idle", "", None),
    "opencode-question-multi.txt": ("blocked", "multi-tab", "opencode-question"),
    "opencode-question-multi-picked.txt": ("blocked", "multi-tab", "opencode-question"),
    "opencode-question-tabs.txt": ("blocked", "multi-tab", "opencode-question"),
    "opencode-question-tabs-2.txt": ("blocked", "multi-tab", "opencode-question"),
    "opencode-question-tabs-review.txt": ("blocked", "multi-tab", "opencode-question"),
}
# real captures that are not screens of a live pane (the shell after `/exit`: a dead pane is
# `Frame.dead`, never judged by its text), kept for the session id that revive resumes
NOT_A_PANE = {"opencode-exited.txt"}


def real_fixtures():
    return sorted(p.name for p in FIX.glob("opencode-*.txt") if p.read_text().startswith(REAL))


def screen(name):
    path = FIX / name
    plain = "".join(ln for ln in path.read_text().splitlines(True) if not ln.startswith("# "))
    ansi = path.with_suffix(".ansi")
    return plain, ansi.read_text() if ansi.exists() else plain


def test_ocfx_01_every_real_capture_is_in_the_table():
    assert set(real_fixtures()) - NOT_A_PANE == set(VERDICTS)
    assert set(real_fixtures()) >= NOT_A_PANE


@pytest.mark.parametrize("name", sorted(VERDICTS))
def test_ocfx_02_the_verdict_of_each_real_capture(name):
    plain, esc = screen(name)
    d = prompts.detect("opencode", esc, esc=esc)
    assert (
        engines.classify("opencode", plain),
        engines.form_open("opencode", plain),
        d.kind if d else None,
    ) == VERDICTS[name], name


@pytest.mark.parametrize("name", real_fixtures())
def test_ocfx_03_no_real_path_or_host_in_a_capture(name):
    for text in screen(name):
        assert "/home/" not in text and "ocrig" not in text and "host-a-os" not in text, name


def test_ocfx_04_a_held_form_never_reads_as_a_prompt_box():
    """A dialog capture hides the input box; a non-dialog one shows it (the structural net)."""
    for name, (state, held, _kind) in VERDICTS.items():
        plain, _ = screen(name)
        if held:
            assert "╹▀" not in plain, name
        elif state in ("idle", "cooking") and name != "opencode-home.txt":
            assert "╹▀" in plain, name


def test_ocfx_05_the_session_id_to_resume_is_on_the_exit_screen():
    plain, _ = screen("opencode-exited.txt")
    assert "Continue  opencode -s ses_" in plain
