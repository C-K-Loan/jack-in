"""A dialog is never a draft; a stale stash over an empty box never blocks; a long hold alerts."""

import dataclasses
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_pds import connection, flush, reply, tx  # noqa: F401  (the `tx` face fixture)

from cct import boxstuck, engines, messaging, prompts, ptydraft

DIALOG = "\n".join(
    [
        "  Which option should I use?",
        "",
        "❯ 1. Alpha (current)",
        "  2. Beta",
        "  3. Gamma",
        "",
        "  ↑/↓ to navigate · Enter to continue · Esc to cancel",
    ]
)
READY = "─" * 40 + "\n❯ \n" + "─" * 40


def test_dd_01_dialog_chrome_is_never_input_text():
    assert engines.input_line_text("claude", DIALOG) is None
    # the footer alone, and an option list with the cursor but no footer, are menus too
    assert engines.input_line_text("claude", "❯ \n  ↑/↓ to navigate") is None
    opts = "❯ 1. Alpha\n  2. Beta\n  3. Gamma"
    assert engines.input_line_text("claude", opts) is None
    # a human draft that merely looks like one option is still a draft
    assert engines.input_line_text("claude", "❯ 1. buy milk") == "1. buy milk"
    assert engines.input_line_text("claude", READY) == ""


def test_dd_02_the_screen_reader_says_unreadable_for_a_dialog():
    class Tmux:
        def capture_pane(self, name, **kw):
            return DIALOG

        def cursor(self, name):
            return None

        def capture_pane_esc(self, name):
            return DIALOG

    assert ptydraft.screen(Tmux(), "x", "claude") is None


def _age(path, seconds):
    t = time.time() - seconds
    os.utime(path, (t, t))


def _failed_stash(f, s):
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.finish("boom")
    reply(b)
    assert s.active and not s.holding


def test_dd_03_a_stale_stash_over_an_empty_box_is_parked_and_the_send_goes_through(tx):  # noqa: F811
    f, s = tx, tx.stash
    _failed_stash(f, s)
    s.current = ""
    a, b = connection()
    assert not s.start(a, {"text": "fresh"})  # young: still "draft recovery pending"
    assert not reply(b)["ok"]
    _age(s.path, 700)
    a, b = connection()
    assert s.start(a, {"text": "fresh"})  # >10 min old, empty box: parked, the send proceeds
    assert s.holding  # a new transaction owns the cache now
    parked = [n for n in os.listdir(os.path.dirname(s.path)) if ".parked-" in n]
    assert parked and any(r[0] == "draft-park" for r in s.audit_rows)


def test_dd_04_a_stale_stash_is_kept_when_the_box_is_not_provably_empty(tx, monkeypatch):  # noqa: F811
    f, s = tx, tx.stash
    _failed_stash(f, s)
    _age(s.path, 700)
    for seen in ("typing", None):
        s.current = seen
        a, b = connection()
        assert not s.start(a, {"text": "fresh"})
        assert reply(b)["reason"] == "draft recovery pending"
    s.current = ""
    f.cfg.env["CCT_PTY_STASH_STALE"] = "nonsense"  # a bad knob keeps the old behaviour
    a, b = connection()
    assert not s.start(a, {"text": "fresh"})
    reply(b)
    f.cfg.env["CCT_PTY_STASH_STALE"] = "600"
    os.unlink(s.path)  # the cache file vanished under us
    a, b = connection()
    assert not s.start(a, {"text": "fresh"})
    reply(b)


def test_dd_05_dialog_then_close_then_the_queued_send_is_delivered(tx):  # noqa: F811
    """The incident: the dialog is up when the send arrives (screen unreadable, tracker lost):
    the capture is refused with NOTHING stashed; when the dialog closes the same send goes in."""
    f, s = tx, tx.stash
    f.tracker.feed(b"\x01")  # an edit the tracker cannot follow (the dialog's keys)
    s.current = None  # the dialog is on screen: no input line to read
    a, b = connection()
    assert s.start(a, {"text": "queued message"})
    s.tick()
    s.tick()
    rep = reply(b)
    assert not rep["ok"] and "disagrees" in rep["reason"]
    assert not s.active and not os.path.exists(s.path)  # nothing was stashed: no recovery pending
    f.tracker.reset()
    s.current = ""  # the dialog closed
    a, b = connection()
    assert s.start(a, {"text": "queued message"})
    s.tick()  # capture: empty box
    s.tick()
    flush(f)
    s.tick()
    assert s.saved["phase"] == "sending" and f.inject is not None  # the message is being typed


def test_dd_06_inbound_held_for_a_long_time_alerts_the_owner_once(tmp_path, monkeypatch):
    told = []
    monkeypatch.setattr(boxstuck, "_tell_owner", lambda cfg, world, name, text: told.append(text))
    cfg = SimpleNamespace(cct_dir=str(tmp_path), env={})
    monkeypatch.setattr(
        boxstuck.errlog, "swallow", lambda *a, **k: __import__("contextlib").nullcontext()
    )
    boxstuck.note_held(cfg, None, "m")
    assert told == []  # a first refusal is not an incident yet
    p = boxstuck._held_path(cfg, "m")
    import json

    rec = json.load(open(p))
    rec["first"] -= 901
    json.dump(rec, open(p, "w"))
    boxstuck.note_held(cfg, None, "m")
    boxstuck.note_held(cfg, None, "m")
    assert len(told) == 1 and "refused for 15 min" in told[0]  # once per incident
    boxstuck.held_clear(cfg, "m")
    boxstuck.held_clear(cfg, "m")  # idempotent
    assert not os.path.exists(p)


def test_dd_07_the_owner_alert_falls_back_to_the_alert_target_for_a_dormant_manager(
    iso, monkeypatch
):
    from cct import alerts
    from cct.resolve import World

    sent = []
    cfg = dataclasses.replace(iso.cfg, alert_target="boss")
    monkeypatch.setattr(boxstuck, "_manager", lambda c, n: "sleepy")
    routes = {"sleepy": "park", "boss": "live"}
    monkeypatch.setattr(alerts, "_route", lambda c, w, dest: routes.get(dest, ""))
    monkeypatch.setattr(
        alerts, "_deliver", lambda c, w, dest, route, text: sent.append((dest, route))
    )
    boxstuck._tell_owner(cfg, World(cfg), "m", "hello")
    assert sent == [("boss", "live")]
    routes["boss"] = ""  # nobody reachable: nothing delivered, nothing raised
    boxstuck._tell_owner(cfg, World(cfg), "m", "hello")
    assert len(sent) == 1


# ── URGENT fix-forward of #1076: an OPEN FORM holds every send (cct-master rolled prod back) ──────
# USER's 2 queued sends were typed into home-project-manager's open multi-tab AskUserQuestion. "Not
# a draft" must mean "a question is open", never "free to type".
from test_prm import pane as form_pane  # noqa: E402

from cct.errors import CctError  # noqa: E402

FORMS = [
    ("claude-ask-multi-tab.txt", "multi-tab"),
    ("claude-ask-single.txt", "single-select"),
    ("claude-ask-multi.txt", "multi-select"),
    ("claude-ask-free-text.txt", "free-text"),
    ("claude-permission.txt", "permission"),
    ("claude-plan-approval.txt", "plan-approval"),
]


def _show(monkeypatch, s, text):
    monkeypatch.setattr(s.tmux, "capture_pane", lambda name, **kw: text)


def test_dd_08_an_open_form_holds_the_send_nothing_typed_nothing_parked(tx, monkeypatch):  # noqa: F811
    f, s = tx, tx.stash
    _failed_stash(f, s)
    _age(s.path, 700)  # the stale-stash park (#1076 fix 2) would otherwise deliver
    s.current = ""  # and the box even reads as empty
    for fname, form in FORMS:
        _show(monkeypatch, s, form_pane(fname))
        a, b = connection()
        assert not s.start(a, {"text": "queued message"}), fname
        assert reply(b)["reason"] == "form-open:" + form
        assert os.path.exists(s.path), "the stale stash must NOT be parked while a form is open"
        assert not [n for n in os.listdir(os.path.dirname(s.path)) if ".parked-" in n]
        assert bytes(f.to_engine.buf) == b"" and f.inject is None  # not one byte typed
    assert any(r[0] == "draft-form" for r in s.audit_rows)


def test_dd_09_the_multi_tab_form_closes_then_the_same_send_is_delivered(tx, monkeypatch):  # noqa: F811
    f, s = tx, tx.stash
    s.current = ""
    _show(monkeypatch, s, form_pane("claude-ask-multi-tab.txt"))
    a, b = connection()
    assert not s.start(a, {"text": "mid level"})
    assert reply(b)["reason"] == "form-open:multi-tab"
    assert bytes(f.to_engine.buf) == b"" and not s.active
    _show(monkeypatch, s, READY)  # the human answered: the form is gone
    a, b = connection()
    assert s.start(a, {"text": "mid level"})
    s.tick()
    s.tick()
    flush(f)
    s.tick()
    assert s.saved["phase"] == "sending" and f.inject is not None


def test_dd_10_unsure_holds_an_unreadable_pane_is_treated_as_a_form(tx, monkeypatch):  # noqa: F811
    s = tx.stash

    def boom(name, **kw):
        raise CctError("tmux timed out", 3)

    monkeypatch.setattr(s.tmux, "capture_pane", boom)
    a, b = connection()
    assert not s.start(a, {"text": "x"})
    assert reply(b)["reason"] == "form-open:unreadable"


def test_dd_11_form_open_names_every_form_and_never_a_ready_prompt():
    for fname, form in FORMS:
        assert engines.form_open("claude", form_pane(fname)) == form
    assert engines.form_open("claude", READY) == ""
    assert engines.form_open(None, "") == ""
    # the footer alone (no catalogued dialog) is still a form: the second net holds
    assert engines.form_open("claude", "something\n  ↑/↓ to navigate · Esc to cancel") == "dialog"
    # and an open form is never an "empty" box, whatever the cursor says
    assert engines.input_is_empty("claude", form_pane("claude-ask-multi-tab.txt"), (2, 5)) is None


def test_dd_12_sends_held_by_a_form_show_on_the_prompts_row_for_the_dash(tmp_path, monkeypatch):
    from cct import promptcli, prompts

    cfg = SimpleNamespace(cct_dir=str(tmp_path), env={}, host_label="h")
    det = prompts.detect("claude", form_pane("claude-ask-multi-tab.txt"))
    plain = promptcli._row(cfg, "m", "claude", None, det)
    assert "held_since" not in plain and plain["form"] == "multi-tab"  # nothing waiting yet
    boxstuck.note_held(cfg, None, "m", "form-open:multi-tab")
    boxstuck.note_held(cfg, None, "m", "form-open:multi-tab")
    row = promptcli._row(cfg, "m", "claude", None, det)
    assert row["held_sends"] == 2 and row["held_since"] > 0  # the dash: "2 sends wait for you"
    boxstuck.held_clear(cfg, "m")
    boxstuck.note_held(cfg, None, "m", "draft recovery pending")  # a draft hold is another thing
    assert "held_since" not in promptcli._row(cfg, "m", "claude", None, det)
    assert boxstuck.held_info(cfg, "nobody") is None


def test_dd_13_the_send_carrier_refuses_and_counts_a_form_hold(tmp_path, monkeypatch):
    from cct import mapping, netoutbox, ptyhost

    cfg = SimpleNamespace(cct_dir=str(tmp_path), env={})
    world = SimpleNamespace(cfg=cfg)
    monkeypatch.setattr(mapping, "load", lambda cfg, name: {"engine": "claude"})
    monkeypatch.setattr(netoutbox, "typing_started", lambda: None)
    monkeypatch.setattr(ptyhost, "request", lambda *a, **k: {"ok": False, "reason": "form-open:x"})
    monkeypatch.setattr(ptydraft, "defer_unlocked", lambda fn: fn())
    monkeypatch.setattr(boxstuck, "note_refusal", lambda *a: None)
    with pytest.raises(ptyhost.PenRefusedError, match="NOT typed"):
        ptydraft.send_stashed(world, "m", "sock", "hello")
    assert boxstuck.held_info(cfg, "m")["by"] == "form-open:x"


def test_dd_14_the_faces_inject_choke_refuses_while_a_form_is_open(tx, monkeypatch):  # noqa: F811
    """Found LIVE on the bench: a plain (no stash) send was typed into an open AskUserQuestion."""
    f, s = tx, tx.stash
    _show(monkeypatch, s, form_pane("claude-ask-multi-tab.txt"))
    a, b = connection()
    assert not f._start_inject(a, {"text": "queued message"})
    assert reply(b) == {"ok": False, "reason": "human-pending", "form_open": "multi-tab"}
    assert bytes(f.to_engine.buf) == b"" and f.inject is None
    assert any(r[0] == "draft-form" for r in s.audit_rows)
    f.tracker.reset()  # (the fixture preloads a draft)
    _show(monkeypatch, s, READY)  # closed: the same send is typed
    a, b = connection()
    assert f._start_inject(a, {"text": "queued message"})
    assert b"queued message" in bytes(f.to_engine.buf)


def test_dd_17_a_stale_released_stash_cannot_block_a_plain_send(tx):  # noqa: F811
    """cct-master: a Dec-10 failed+released stash refused every PLAIN send (the park only ran on
    the draft-send path). The plain inject path parks it (never deletes) and goes ahead."""
    f, s = tx, tx.stash
    _failed_stash(f, s)
    f.tracker.reset()  # (the fixture preloads a draft)
    s.current = ""  # the box is provably empty
    a, b = connection()
    assert not f._start_inject(a, {"text": "queued message"})  # young: still pending
    assert reply(b)["reason"] == "draft recovery pending" and os.path.exists(s.path)
    _age(s.path, 700)
    a, b = connection()
    assert f._start_inject(a, {"text": "queued message"})  # old + empty box: parked, typed
    assert b"queued message" in bytes(f.to_engine.buf)
    parked = [n for n in os.listdir(os.path.dirname(s.path)) if ".parked-" in n]
    assert parked and not os.path.exists(s.path)  # renamed, not deleted


def test_dd_18_a_stale_stash_over_a_real_draft_still_refuses_the_plain_send(tx):  # noqa: F811
    f, s = tx, tx.stash
    _failed_stash(f, s)
    _age(s.path, 700)
    s.current = "half a sentence the human typed"  # not provably empty
    a, b = connection()
    assert not f._start_inject(a, {"text": "queued message"})
    assert reply(b)["reason"] == "draft recovery pending"
    assert os.path.exists(s.path) and bytes(f.to_engine.buf) == b""


def _unreadable_exact(f, s, idle):
    """nova-research: an exact 475-byte human compose, the screen unreadable, idle `idle` s."""
    f.tracker.reset()
    f.tracker.feed(b"ok btw so I am checking the small ablations")
    f.tracker.last_ts -= idle
    s.current = None  # the box cannot be read
    return bytes(f.tracker.raw)


def test_dd_19_an_unreadable_box_over_an_exact_draft_goes_around_it_after_the_idle(tx):  # noqa: F811
    """A human draft must never block delivery and never be lost: after N min idle the exact bytes
    are stashed, the line cleared, the message typed, and the draft restored byte-for-byte."""
    f, s = tx, tx.stash
    raw = _unreadable_exact(f, s, 700)
    a, b = connection()
    assert s.start(a, {"text": "queued message"})
    s.tick()  # capture: blind, clear queued
    assert s.blind and s.saved["phase"] == "clearing"
    assert bytes(f.to_engine.buf) == b"\x15"
    flush(f)
    s.tick()  # cleared (unreadable, trusted): the message goes in
    assert s.saved["phase"] == "sending" and f.inject is not None
    assert bytes.fromhex(s.saved["draft"]) == raw
    flush(f)
    s.output = True
    s.receipt = {"ok": True, "queued": 0}
    s.tick()  # delivered: restore from the exact bytes, no screen needed
    assert s.saved["phase"] == "restoring" and bytes(f.to_engine.buf) == raw
    flush(f)
    s.tick()  # restored (unverifiable by screen, trusted)
    flush(f)
    s.tick()
    assert reply(b)["ok"] and not os.path.exists(s.path)
    assert f.tracker.raw == raw  # the draft is back, identical


def _drain(f, s):
    """Tick a refused capture through its release to the reply."""
    for _ in range(4):
        flush(f)
        s.tick()


def test_dd_20_mid_typing_over_an_unreadable_box_is_still_held_and_says_why(tx):  # noqa: F811
    f, s = tx, tx.stash
    _unreadable_exact(f, s, 5)
    a, b = connection()
    assert s.start(a, {"text": "queued message"})
    _drain(f, s)
    rep = reply(b)
    assert not rep["ok"] and "delivers after 600s idle, idle 5s" in rep["reason"]
    assert bytes(f.to_engine.buf) == b"" and not s.blind


def test_dd_21_an_inexact_or_chip_draft_or_an_open_form_is_never_gone_around(tx, monkeypatch):  # noqa: F811
    f, s = tx, tx.stash
    _unreadable_exact(f, s, 700)
    f.tracker.feed(b"\x01")  # an edit the tracker cannot follow: not exact
    a, b = connection()
    assert s.start(a, {"text": "queued message"})
    _drain(f, s)
    assert reply(b)["reason"] == "draft capture disagrees with screen" and not s.blind
    f.tracker.reset()
    f.tracker.feed(b"see [Pasted text #1 +30 lines]")
    f.tracker.last_ts -= 700
    a, b = connection()
    assert s.start(a, {"text": "queued message"})
    _drain(f, s)
    assert not reply(b)["ok"] and not s.blind  # a chip is never gone around
    f.tracker.reset()
    f.tracker.feed(b"[Pasted 1279 characters]")  # vibe's marker (P1 2026-12-21): same class
    f.tracker.last_ts -= 700
    a, b = connection()
    assert s.start(a, {"text": "queued message"})
    _drain(f, s)
    assert not reply(b)["ok"] and not s.blind  # a vibe marker is never gone around either
    _unreadable_exact(f, s, 700)
    a, b = connection()
    assert s.start(a, {"text": "queued message"})
    _show(monkeypatch, s, form_pane(FORMS[0][0]))  # a form opens while the capture waits
    _drain(f, s)
    assert not reply(b)["ok"] and not s.blind and bytes(f.to_engine.buf) == b""


def test_dd_22_a_vibe_marker_is_never_adopted_from_the_screen(tx, monkeypatch):  # noqa: F811
    """P1 2026-12-21: a box that renders "[Pasted N characters]" holds a chip, not the draft's
    content. The screen-adopt path (cct-38) must refuse it exactly like claude's chip: the
    bytes the tracker lost cannot be reconstructed from a marker."""
    f, s = tx, tx.stash
    f.tracker.feed(b"\x1b[D")  # Left arrow: the tracker no longer knows the box
    assert not f.tracker.exact
    s.current = "[Pasted 1279 characters]"  # what the box really shows
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.tick()
    s.tick()
    assert not f.to_engine.buf and f.inject is None  # never adopted, never cleared
    rep = reply(b)
    assert not rep["ok"] and "disagrees" in rep["reason"]


def test_dd_22_a_bad_idle_setting_falls_back_to_ten_minutes(tx):  # noqa: F811
    f = tx
    f.cfg.env["CCT_PTY_DRAFT_IDLE"] = "soon"
    assert ptydraft._draft_idle(f.cfg) == 600.0
    f.cfg.env["CCT_PTY_DRAFT_IDLE"] = "30"
    assert ptydraft._draft_idle(f.cfg) == 30.0


# ── S4: the codex and opencode COMPOSERS are human-draft surfaces too ───────────────────────
# G5 (ENGINE-PARITY-2026-12-20): `prompt_is_input` covered claude/aider/vibe/crush only, so a
# codex or opencode pane counted as "nothing to protect": `cct send` C-u'd and typed over whatever
# a human had half-typed in it. Fixtures only — the captures are synthetic except where a real one
# is named, and no real pane is ever opened here.
HERE = Path(__file__).resolve().parent
DASH_FIX = HERE.parent / "dash" / "tests" / "fixtures"
DRAFT = "fix the flaky test in test_snd"


def _fx(name: str, where: Path = HERE / "fixtures") -> str:
    """A committed fixture's pane text (`# ` header lines are comments, not screen)."""
    text = (where / name).read_text(encoding="utf-8")
    return "".join(ln for ln in text.splitlines(True) if not ln.startswith("# "))


class _Pane:
    """The three reads `_draft_present` takes, answered from a fixture."""

    def __init__(self, text: str, cursor: tuple[int, int] | None, esc: str | None = None):
        self.text, self.cursor_at, self.esc = text, cursor, text if esc is None else esc

    def capture_pane(self, name, **kw):
        return self.text

    def cursor(self, name):
        return self.cursor_at

    def capture_pane_esc(self, name):
        return self.esc


def _row_of(pane: str, start: str) -> int:
    return next(i for i, ln in enumerate(pane.splitlines()) if ln.startswith(start))


def test_dd_23_a_half_typed_codex_draft_is_read_and_protected():
    """The composer holds the human's text: it is INPUT, never an empty line to C-u."""
    pane, esc = _fx("codex-draft.txt"), _fx("codex-draft.ansi")
    row = _row_of(pane, "›")
    col = engines.input_start_col("codex", pane.splitlines()[row])
    assert col is not None
    assert engines.input_line_text("codex", pane) == DRAFT
    assert engines.classify("codex", pane) == "input_busy"
    # cursor AFTER the text: the same verdict from the cursor, the dim read and the text alone
    assert engines.input_is_empty("codex", pane, (col + len(DRAFT), row), esc) is False
    assert engines.input_is_empty("codex", pane, (col + len(DRAFT), row)) is False
    assert messaging._draft_present(_Pane(pane, (col + len(DRAFT), row), esc), "x", "codex", pane)


def test_dd_24_a_half_typed_opencode_draft_in_the_box_is_read_and_protected():
    """The box's editor rows are the draft; its status line and right-aligned badge are not."""
    pane = _fx("opencode-draft.txt")
    assert engines.input_line_text("opencode", pane) == DRAFT
    assert engines.classify("opencode", pane) == "input_busy"
    assert engines.input_is_empty("opencode", pane, (5, 7)) is False
    assert messaging._draft_present(_Pane(pane, (5, 7)), "x", "opencode", pane)
    # a draft that wraps onto a SECOND editor row is one draft, not half of one
    wrapped = pane.replace(f"  ┃  {DRAFT}", f"  ┃  {DRAFT}\n  ┃  and then the whole suite")
    assert engines.input_line_text("opencode", wrapped) == DRAFT + " and then the whole suite"
    # the REAL idle cell: a right-aligned path badge and the `Build · model` status line above the
    # border are furniture — read as a draft they would hold every send to a cell for ever
    cell = _fx("opencode-cell-idle.txt")
    assert engines.input_line_text("opencode", cell) == ""
    assert engines.classify("opencode", cell) == "idle"


def test_dd_25_an_empty_composer_is_nothing_to_protect():
    """CLAUDE's own hint rule, for the two engines that paint a composer too."""
    hint, hint_esc = _fx("codex-hint.txt"), _fx("codex-hint.ansi")
    row = _row_of(hint, "›")
    assert engines.input_line_text("codex", hint) == ""  # the placeholder is not a draft
    assert engines.classify("codex", hint) == "idle"
    assert engines.input_is_empty("codex", hint, (2, row), hint_esc) is True
    assert engines.input_is_empty("codex", hint, (2, row)) is True
    assert not messaging._draft_present(_Pane(hint, (2, row), hint_esc), "x", "codex", hint)
    # opencode's empty box: bars and the status line only
    idle = _fx("opencode-idle.txt", DASH_FIX)
    assert engines.input_line_text("opencode", idle) == ""
    assert engines.classify("opencode", idle) == "idle"
    assert engines.input_is_empty("opencode", idle, (5, 30)) is True
    assert not messaging._draft_present(_Pane(idle, (5, 30)), "x", "opencode", idle)
    # the new-session box paints a ROTATING sample prompt after a stable prefix (REAL capture)
    home = _fx("opencode-home.txt", DASH_FIX)
    assert engines.classify("opencode", home) == "idle"
    assert engines.input_line_text("opencode", home) == ""
    rotated = home.replace("What is the tech stack of this project?", "summarise the last commit")
    assert engines.input_line_text("opencode", rotated) == ""


def test_dd_26_a_dialog_or_modal_is_never_a_draft():
    """The dialog's own rows are not a composer: nothing may be typed, nothing is a draft."""
    for name in ("codex-trust-dialog.txt", "codex-hooks-dialog.txt", "codex-update-dialog.txt"):
        pane = _fx(name, DASH_FIX)
        # a numbered `1. Yes, continue` row follows the same glyph the composer uses
        assert engines.input_line_text("codex", pane) is None, name
        assert engines.classify("codex", pane) == "blocked", name
        assert not messaging._draft_present(_Pane(pane, None), "x", "codex", pane), name
    perms = ("opencode-perm-bash.txt", "opencode-question-single.txt", "opencode-modal-help.txt")
    for name in perms:
        pane = _fx(name, DASH_FIX)
        assert not engines.input_line_text("opencode", pane), name  # no composer on screen
        assert engines.classify("opencode", pane) == "blocked", name
        assert engines.form_open("opencode", pane), name
        assert not messaging._draft_present(_Pane(pane, None), "x", "opencode", pane), name


def test_dd_28_the_stash_cache_is_the_humans_draft_for_both_engines():
    """What a stash CACHES (and later restores) is this read: exact text, '' when empty."""
    codex = _fx("codex-draft.txt")
    row = _row_of(codex, "›")
    col = engines.input_start_col("codex", codex.splitlines()[row]) + len(DRAFT)
    assert ptydraft.screen(_Pane(codex, (col, row)), "x", "codex") == DRAFT
    assert ptydraft.screen(_Pane(_fx("opencode-draft.txt"), (5, 7)), "x", "opencode") == DRAFT
    # nothing to stash on an empty composer, and never a stash over a dialog
    assert ptydraft.screen(_Pane(_fx("codex-hint.txt"), (2, 1)), "x", "codex") == ""
    trust = _fx("codex-trust-dialog.txt", DASH_FIX)
    assert ptydraft.screen(_Pane(trust, None), "x", "codex") is None
    # a restore leaves the cursor where retyping does unless it can be proven (multi-row reads)
    assert engines.input_cursor_back("codex", codex, (col, row), DRAFT) == 0
    assert engines.input_cursor_back("opencode", _fx("opencode-draft.txt"), (5, 7), DRAFT) == 0


def test_dd_27_the_box_reader_refuses_a_pane_with_no_input_box():
    """No border mark on the engine, or no border on the screen, is UNDECIDABLE not EMPTY."""
    rows = (f"  ┃  {DRAFT}\n  ┃  Build · fake-m\n  ┃  ╹▀▀▀\n").splitlines()
    assert engines._composer_rows(rows, engines.ENGINES["claude"]) is None
    assert engines._composer_rows(rows, engines.ENGINES["opencode"]) == [DRAFT]
    assert engines._composer_rows(["no box here"], engines.ENGINES["opencode"]) is None
    # a pane where a dialog replaced the box
    assert engines.input_is_empty("opencode", "no box here\n", (0, 0)) is None
    # an engine with NO composer of its own answers None (nothing to read, nothing to protect)
    assert engines.input_line_text("agy", " ? for shortcuts\n") is None
    # an in-box CONTINUATION row below an empty prompt row is still input for an engine that has
    # one (claude); codex paints status rows there instead, so its rows are never composer content
    assert engines.classify("claude", " ❯ \n   wrapped draft\n") == "input_busy"
    assert engines.classify("codex", "› \n  gpt-5.5 medium · ~/Agent/x\n") == "idle"


def test_dd_29_a_codex_draft_that_starts_with_a_number_is_still_a_draft():
    """r1 finding 1: the NUMBER cannot decide a picker — a human drafting a list types `1. `.

    Codex's dialogs paint their choices as a consecutive numbered LIST, so refusing any numbered
    prompt row read "1. fix the parser" as "no input line": classify said idle and a send C-u'd
    the human's text. The row below is what separates the two.
    """
    numbered, esc = _fx("codex-draft-numbered.txt"), _fx("codex-draft-numbered.ansi")
    row = _row_of(numbered, "›")
    text = "1. fix the flaky test in test_snd"
    col = engines.input_start_col("codex", numbered.splitlines()[row])
    assert engines.input_line_text("codex", numbered) == text
    assert engines.classify("codex", numbered) == "input_busy"  # was idle before the fix
    assert engines.form_open("codex", numbered) == ""  # and not a one-option menu either
    assert engines.input_is_empty("codex", numbered, (col + len(text), row), esc) is False
    assert messaging._draft_present(
        _Pane(numbered, (col + len(text), row), esc), "x", "codex", numbered
    )
    # the same for opencode's box, whose editor row is not a menu row in the first place
    box = _fx("opencode-draft.txt").replace(DRAFT, "1. fix the flaky test in test_snd")
    assert engines.input_line_text("opencode", box) == "1. fix the flaky test in test_snd"
    assert engines.classify("opencode", box) == "input_busy"


def test_dd_30_a_picker_is_a_consecutive_list_a_quoted_one_is_not():
    """The other half of finding 1: a real menu must still be a menu (nothing typed into it)."""
    # a neutral-title picker (no catalog wording at all): the SHAPE has to carry it, and the
    # frame is the absence of the COMPOSER status block under the options
    picker = (
        "  Pick a model\n\n› 1. gpt-5.5\n  2. gpt-6-astra\n  3. skip\n  Press enter to continue\n"
    )
    assert engines.classify("codex", picker) == "blocked"
    assert engines.input_line_text("codex", picker) is None
    assert engines.form_open("codex", picker)  # a real list is a form: held, never typed into
    # the selection may sit LAST or in the middle, not only first
    last = "  Pick a model\n  1. gpt-5.5\n  2. gpt-6-astra\n› 3. skip\n"
    assert (
        engines.classify("codex", last) == "blocked"
        and engines.input_line_text("codex", last) is None
    )
    # NON-consecutive numbers are a transcript quoting a list above the composer, not a menu
    quoted = (
        "  2. the reply's second point\n› 1. fix the flaky test\n  gpt-5.5 medium · ~/Agent/x\n"
    )
    assert engines.input_line_text("codex", quoted) == "1. fix the flaky test"
    assert engines.classify("codex", quoted) == "input_busy"
    # a menu whose hint has not painted yet is still a menu (no composer block under it)
    early = "› 1. gpt-5.5\n  2. gpt-6-astra\n"
    assert engines.classify("codex", early) == "blocked"
    assert engines.input_line_text("codex", early) is None
    # a lone numbered row, and the same rows under a COMPOSER block (see dd_33)
    assert engines._picker(["› 1. draft"], 0, engines.ENGINES["codex"]) is False
    assert engines._picker(["› 1. a", "  2. b"], 1, engines.ENGINES["codex"]) is True
    assert engines._picker(["› 1. a", "  2. b"], 0, engines.ENGINES["claude"]) is False
    # the FRAME is what decides: the same two rows under the composer status block are a DRAFT
    framed = ["› 1. a", "  2. b", "  m · ~/Agent/x", "  ← for agents · ? for shortcuts"]
    assert engines._picker(framed, 0, engines.ENGINES["codex"]) is False
    assert engines.composer_below("codex", framed, 1) is True
    assert engines.composer_below("claude", framed, 1) is False  # no footer marks: unchanged


def test_dd_31_the_engine_placeholder_is_matched_in_full():
    """r1 nit 3: a human typing a sentence that BEGINS with the placeholder is composing."""
    hint = _fx("codex-hint.txt")
    assert engines.input_line_text("codex", hint) == ""  # the placeholder itself: empty
    typed = hint.replace("Ask Codex to do anything", "Ask Codex to do anything else please")
    assert engines.input_line_text("codex", typed) == "Ask Codex to do anything else please"
    assert engines.classify("codex", typed) == "input_busy"
    # opencode's placeholder keeps its ROTATING sample prompt (quoted) and nothing beyond it
    home = _fx("opencode-home.txt", DASH_FIX)
    assert engines.input_line_text("opencode", home) == ""
    # text BEYOND the closing quote is the human's, not the sample: a draft, not empty
    beyond = home.replace('project?"', 'project?" then explain the tests')
    assert engines.input_line_text("opencode", beyond).endswith("then explain the tests")
    assert engines.classify("opencode", beyond) == "input_busy"


def test_dd_32_the_composer_status_block_closes_the_read_region():
    """r2: the codex status block is where the composer ENDS — above it is the human's text.

    `prompt_footer_below` marks the block (`← for agents · ? for shortcuts` plus the
    model/effort/cwd row above it), `prompt_footer_rows` says how many rows it is. Nothing above
    it is furniture, so a draft that spills onto the rows below the prompt is read AND protected;
    an idle pane has nothing above the block and stays empty.
    """
    foot = "  gpt-5.5 medium · ~/Agent/example-project\n  ← for agents · ? for shortcuts\n"
    wrapped = "› \n  a draft the composer wrapped\n" + foot
    assert engines.input_line_text("codex", wrapped) == "a draft the composer wrapped"
    assert engines.classify("codex", wrapped) == "input_busy"
    assert engines.input_is_empty("codex", wrapped, (2, 0)) is False
    # the residual limit: a pane whose block is NOT on screen has only the row COUNT to go on,
    # which can drop a row from the read (it never invents content)
    nofoot = "› \n  a draft the composer wrapped\n  gpt-5.5 medium · ~/Agent/x\n"
    assert engines.input_line_text("codex", nofoot) == ""


def test_dd_33_a_multi_line_numbered_draft_is_a_draft_not_a_picker():
    """r2 MUST: counting numbered rows read a human's 2-line list as a 2-option menu.

    Same numbers, different frame: a menu REPLACES the composer (no composer status block under
    it), a draft sits right above that block. So the draft is read in full, protected, and
    `prompts.detect` offers no choice to answer into it.
    """
    foot = "  gpt-5.5 medium · ~/Agent/example-project\n  ← for agents · ? for shortcuts\n"
    for pane, want in (
        ("› 1. foo\n  2. bar\n" + foot, "1. foo 2. bar"),
        ("› 1. foo\n  2. bar\n  3. baz\n" + foot, "1. foo 2. bar 3. baz"),
        ("› 2. foo\n  3. bar\n" + foot, "2. foo 3. bar"),
    ):
        lines = pane.splitlines()
        assert engines.input_line_text("codex", pane) == want
        assert engines.classify("codex", pane) == "input_busy"
        assert engines.form_open("codex", pane) == ""  # no choice for `cct answer` to press 1 into
        assert prompts.detect("codex", pane) is None
        # a cursor on the FIRST and on a CONTINUATION row both prove a draft, never "empty"
        assert engines.input_is_empty("codex", pane, (3 + len(lines[0]) - 2, 0)) is False
        # cursor on a CONTINUATION row: off the prompt row, so the read is UNDECIDABLE and
        # protects (the sensor clears only on a proven-empty box, never on a guess)
        assert engines.input_is_empty("codex", pane, (7, 1)) is not True
        assert messaging._draft_present(_Pane(pane, (7, 1)), "x", "codex", pane)
    # opencode: the box reads its editor rows as one draft, numbered or not
    box = _fx("opencode-draft.txt").replace(f"  ┃  {DRAFT}", "  ┃  1. foo\n  ┃  2. bar")
    assert engines.input_line_text("opencode", box) == "1. foo 2. bar"
    assert engines.classify("opencode", box) == "input_busy"
    assert prompts.detect("opencode", box) is None


def test_dd_34_claude_and_aider_generic_choice_detection_is_unchanged():
    """r2: the frame test must not touch the engines that declare no composer footer."""
    # ONE option is still a generic choice for claude, exactly as before this PR
    assert prompts.detect("claude", " Which? \n ❯ 1. Only option\n").kind == "choice"
    assert prompts.detect("claude", " Which? \n ❯ 1. Alpha\n   2. Beta\n").kind == "choice"
    # aider's glyph is `>` and it declares no composer block: numbered screens unchanged too
    assert prompts.detect("aider", " Pick one\n > 1. alpha\n   2. beta\n").kind == "choice"
    assert prompts.detect("aider", " Pick one\n > 1. alpha\n").kind == "choice"
    # and the engine-level frame is False for them, so nothing else moved
    assert engines.composer_below("aider", ["› 1. a", "  ? for shortcuts"], 0) is False
    assert engines.composer_below("codex", ["› 1. a", "  ? for shortcuts"], 0) is True
