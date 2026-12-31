"""S5: opencode modal overlays are HELD (never answered): `opencode-modal`, Escape only on pickers.

The input box stays drawn behind an overlay, so an idle-looking pane would take an agent send and
a digit/letter/Enter would act inside the dialog. Fixtures are SYNTHETIC from the 1.19.6 TUI
source (`ui/dialog.tsx`: bold title row, `esc` at its right end), labelled in each file.
"""

import types

import pytest
from test_ocforms import _state
from test_prm import real

from cct import engines, promptcli, prompts
from cct.errors import CctError

# fixture -> (title, secret, escape offered)
MODALS = {
    "opencode-modal-models.txt": ("Select model", False, True),
    "opencode-modal-agents.txt": ("Select agent", False, True),
    "opencode-modal-help.txt": ("Help", False, True),
    "opencode-modal-sessions.txt": ("Sessions", False, False),
    "opencode-modal-commands.txt": ("Commands", False, False),
    "opencode-modal-update.txt": ("Update available", False, False),
    "opencode-modal-connect.txt": ("Connect a provider", True, False),
}


@pytest.mark.parametrize("fname", MODALS)
def test_ocm_01_every_modal_is_a_held_form_and_the_send_state_is_blocked(fname):
    pane = real(fname)
    title, secret, esc_ok = MODALS[fname]
    d = prompts.detect("opencode", pane)
    assert (d.kind, d.form, d.options, d.secret) == ("opencode-modal", "", [], secret)
    assert engines.form_open("opencode", pane) == "opencode-modal"
    assert engines.classify("opencode", pane) == "blocked"
    assert _state(pane) == "blocked"
    want = "needs a provider key" if secret else f"{title} dialog open"
    assert want in d.question and "┃" not in d.question
    assert (d.keys == prompts.OC_ESC_KEYS) is esc_ok


@pytest.mark.parametrize("fname", ["opencode-idle.txt", "opencode-busy.txt", "opencode-home.txt"])
def test_ocm_02_a_normal_pane_is_not_a_modal(fname):
    assert prompts.detect("opencode", real(fname)) is None


@pytest.mark.parametrize("row", ["esc", "see ctrl+x   esc dismiss", "a   esc more", "   esc"])
def test_ocm_03_only_a_title_with_esc_at_the_end_counts(row):
    assert prompts.oc_modal([row]) is None


@pytest.mark.parametrize("fname", MODALS)
def test_ocm_04_cct_answer_refuses_picks_and_text_on_every_modal(fname):
    d = prompts.detect("opencode", real(fname))
    for call in (lambda: promptcli.plan_pick(d, [1]), lambda: promptcli.plan_text(d)):
        with pytest.raises(CctError, match="held, not answerable here yet"):
            call()


def _answer(fname, keys, monkeypatch, tmp_path):
    pane = real(fname)
    rows = prompts.tail_rows(pane)
    sent = []
    tmux = types.SimpleNamespace(capture_pane=lambda t: pane, capture_pane_esc=lambda t: pane)
    world = types.SimpleNamespace(
        tmux=tmux, has_live=lambda t: True, mapping=lambda t: {"engine": "opencode"}
    )
    cfg = types.SimpleNamespace(
        cct_dir=str(tmp_path), tmux_socket="", tmux_bin="tmux", host_label="h", env={}
    )
    monkeypatch.setattr(promptcli, "_press", lambda c, w, n, k: sent.append(list(k)))
    monkeypatch.setattr(promptcli, "human_name", lambda c: "t")
    monkeypatch.setattr(promptcli.time, "sleep", lambda s: None)
    a = {"picks": [], "text": None, "keys": keys, "device": "d", "hash": prompts.screen_hash(rows)}
    try:
        promptcli.answer_local(cfg, world, a, "t", "test")
    except CctError as e:
        return sent, str(e)
    return sent, ""


def test_ocm_05_escape_closes_a_picker_and_nothing_else_is_pressed(monkeypatch, tmp_path):
    sent, err = _answer("opencode-modal-models.txt", ["Escape"], monkeypatch, tmp_path)
    assert sent[:1] == [["Escape"]], err
    for fname, keys in (
        ("opencode-modal-models.txt", ["Enter"]),
        ("opencode-modal-models.txt", ["Escape", "Enter"]),
        ("opencode-modal-sessions.txt", ["Escape"]),
    ):
        sent, err = _answer(fname, keys, monkeypatch, tmp_path)
        assert sent == [] and "takes only Escape" in err, (fname, keys)


def test_ocm_06_a_provider_dialog_takes_no_digit_or_letter(monkeypatch, tmp_path):
    sent, err = _answer("opencode-modal-connect.txt", ["1"], monkeypatch, tmp_path)
    assert sent == [] and "secret" in err
