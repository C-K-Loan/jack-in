"""DRF section — #49 stuck-draft recovery: classify, and never touch a human's work."""

import json
import os
import types

import pytest
from conftest import wait_for

from cct import engines
from cct.drafts import (
    EMPTY,
    HUMAN_ATTACHED,
    PLACEHOLDER,
    REMNANT,
    UNDECIDABLE,
    classify,
    drafts_dir,
    has_placeholder,
    recover,
)

pytestmark = pytest.mark.integration

_BOX = "─" * 40


def _pane(rows):
    """A claude input box around `rows` — same real geometry as the x37 fixtures."""
    body = [f" ❯ {rows[0]}"] + [f"   {r}" for r in rows[1:]]
    return "\n".join(["", _BOX, *body, _BOX, "  ⏵⏵ bypass permissions on (shift+tab to cycle)"])


class _Pane:
    """A pane holding `rows`, attached or not; each C-u drops one row, as the TUI does."""

    def __init__(self, rows, *, attached=False, blind=False, probe=None):
        self.rows, self.attached, self.blind, self.probe = list(rows), attached, blind, probe
        self.clears = 0
        self.saved_when_cleared = None

    def capture_pane(self, name, scrollback=0):
        return _pane(self.rows) if self.rows else " ❯ \n"

    def capture_pane_esc(self, name):
        return self.capture_pane(name)

    def cursor(self, name):
        """(col, ROW INDEX) — DERIVED from the product's own input_start_col, not hardcoded.

        input_is_empty anchors the cursor to the prompt ROW and compares the column against
        that row's input start; a hand-picked pair silently reads as "undecidable" the moment
        the box shape changes. Deriving it means this fake tracks the parser instead of a
        guess about it. `blind` returns None, which is the genuine undecidable input.
        """
        if self.blind:
            return None
        rows = self.capture_pane(name).splitlines()
        # next() without a default: if these fixtures ever stop rendering a prompt row that is
        # a LOUD failure, not a silent None that would read as "undecidable" and hide the bug.
        idx = next(
            i for i in reversed(range(len(rows))) if engines.input_start_col("claude", rows[i])
        )
        col = engines.input_start_col("claude", rows[idx])
        # empty -> cursor parked AT the input start; a draft -> cursor past its text
        return (col, idx) if not self.rows else (col + len(self.rows[0]), idx)

    def has_human_client(self, name):
        return self.attached

    def run(self, *args, **_kw):
        self.clears += 1
        if self.saved_when_cleared is None and self.probe is not None:
            self.saved_when_cleared = self.probe()  # ordering evidence, captured AT the clear
        self.rows = self.rows[:-1]
        return types.SimpleNamespace(returncode=0, stderr="")


def _world(tmux):
    return types.SimpleNamespace(tmux=tmux)


def test_drf_01_classify_separates_the_three_states(iso):
    """ "Non-empty" is not actionable — the three states are the whole feature.

    A human mid-sentence and a leftover remnant look identical on screen; treating them alike
    is how a "recovery" destroys someone's unsent work. Undecidable is its own answer, not a
    lean either way (#15 c2).
    """
    nm = iso.name("drfcls")
    assert classify(_world(_Pane([])), nm, "claude")[0] is EMPTY
    assert classify(_world(_Pane(["a leftover"])), nm, "claude")[0] is REMNANT
    attached = _Pane(["a human is mid-sentence"], attached=True)
    assert classify(_world(attached), nm, "claude")[0] is HUMAN_ATTACHED
    # cursor unreadable -> _input_empty returns None -> undecidable, and we say so
    undec = _Pane(["something"], blind=True)
    assert classify(_world(undec), nm, "claude")[0] is UNDECIDABLE


def test_drf_02_never_touches_an_attached_humans_draft(iso):
    """THE GUARD THAT MATTERS: a person may be mid-sentence, so we do not get to be clever.

    Not theoretical — this same guard correctly refused one of my own hand-off sends while a
    human typed in the target's pane.
    FIX-REVERT: let recover() act on HUMAN_ATTACHED -> the draft is cleared -> RED.
    """
    nm = iso.name("drfhum")
    tmux = _Pane(["a human is mid-sentence"], attached=True)
    state, path = recover(iso.cfg, _world(tmux), nm, "claude")
    assert state is HUMAN_ATTACHED and path is None
    assert tmux.clears == 0 and tmux.rows  # not cleared, not saved, not touched
    assert not os.path.isdir(drafts_dir(iso.cfg))


def test_drf_03_undecidable_is_surfaced_not_acted_on(iso):
    """Absence of proof is not proof — the rule #15 c2 set and #37 broke."""
    nm = iso.name("drfund")
    tmux = _Pane(["something"], blind=True)
    state, path = recover(iso.cfg, _world(tmux), nm, "claude")
    assert state is UNDECIDABLE and path is None
    assert tmux.clears == 0


def test_drf_04_remnant_is_saved_before_it_is_cleared(iso):
    """SAVE BEFORE CLEAR — a recovery that clears first is data loss wearing a fix's clothes.

    The ordering is pinned by EVIDENCE CAPTURED AT THE CLEAR ITSELF: the fake records whether
    the saved file already existed the moment C-u fired. Asserting only "the file exists
    afterwards" would pass just as happily for a clear-then-save implementation, which is the
    bug this test is for.
    FIX-REVERT: clear before writing -> saved_when_cleared is False -> RED.
    """
    nm = iso.name("drfrem")
    iso.write_mapping(nm, cct_uuid="uuid-drf-04")
    probe = lambda: os.path.isdir(drafts_dir(iso.cfg)) and bool(os.listdir(drafts_dir(iso.cfg)))  # noqa: E731
    tmux = _Pane(["draft row one", "draft row two"], probe=probe)
    state, path = recover(iso.cfg, _world(tmux), nm, "claude")

    assert state is REMNANT and path
    assert tmux.saved_when_cleared is True  # the save had LANDED before the first C-u
    assert tmux.clears >= 2  # and the multiline remnant was cleared per row
    rec = json.load(open(path))
    assert "draft row one" in rec["text"] and "draft row two" in rec["text"]
    assert rec["name"] == nm  # the human-readable name is IN the file...


def test_drf_05_recovered_drafts_are_keyed_by_uuid_not_name(iso):
    """Keyed by cct_uuid so a RENAME cannot strand them.

    A name-keyed file would be a new name-keyed satellite, and rename's sweep only moves the
    ones it knows about — so a rename would orphan the very evidence this feature preserves.
    That is exactly the mistake HB-UNLINK's orphan marker made in another namespace.
    FIX-REVERT: key the filename by `name` -> the filename tracks the name -> RED.
    """
    nm = iso.name("drfuid")
    iso.write_mapping(nm, cct_uuid="uuid-drf-05")
    tmux = _Pane(["stranded text"])
    _state, path = recover(iso.cfg, _world(tmux), nm, "claude")
    base = os.path.basename(path)
    assert base.startswith("uuid-drf-05-") and base.endswith(".json")  # identity, not display
    assert nm not in base


def test_drf_11_a_second_recovery_never_overwrites_the_first(iso, monkeypatch):
    """#18: the file was keyed `{ident}.json`, so recovering twice for one session kept only
    the second draft -- PAINPOINTS §1's "a second draft was lost entirely". Timestamped, and
    suffixed inside one second, so every recovery that ever landed is still on disk."""
    nm = iso.name("drftwice")
    iso.write_mapping(nm, cct_uuid="uuid-drf-11")
    from cct import drafts as D

    monkeypatch.setattr(D.time, "time", lambda: 1_700_000_000)  # one frozen second
    _s1, p1 = recover(iso.cfg, _world(_Pane(["the first draft"])), nm, "claude")
    _s2, p2 = recover(iso.cfg, _world(_Pane(["the second draft"])), nm, "claude")
    assert p1 != p2 and os.path.isfile(p1) and os.path.isfile(p2)
    assert os.path.basename(p1) == "uuid-drf-11-20231114T221320Z.json"
    assert os.path.basename(p2) == "uuid-drf-11-20231114T221320Z-2.json"
    assert json.load(open(p1))["text"] == "the first draft"
    assert json.load(open(p2))["text"] == "the second draft"
    monkeypatch.setattr(D.time, "time", lambda: 1_700_000_001)
    _s3, p3 = recover(iso.cfg, _world(_Pane(["the third draft"])), nm, "claude")
    assert os.path.basename(p3) == "uuid-drf-11-20231114T221321Z.json"
    assert len(os.listdir(drafts_dir(iso.cfg))) == 3


def test_drf_12_a_collapsed_paste_chip_is_saved_but_never_cleared(iso):
    """#18: claude shows '[Pasted text #N +M lines]' for a long paste; the pane holds the CHIP,
    the TUI holds the content. Clearing would save eleven characters and lose the draft, so the
    recover refuses the clear, saves what was visible (flagged), and says so.
    FIX-REVERT: clear anyway -> tmux.clears > 0 -> RED."""
    nm = iso.name("drfchip")
    iso.write_mapping(nm, cct_uuid="uuid-drf-12")
    for rows in (
        ["[Pasted text #3 +41 lines]"],
        ["please review this: [Pasted text #1 +12 lines]", "and reply"],
        ["[Image #185]"],
    ):
        tmux = _Pane(rows)
        state, path = recover(iso.cfg, _world(tmux), nm, "claude")
        assert state is PLACEHOLDER and path, rows
        assert tmux.clears == 0 and tmux.rows == rows  # the box is untouched
        rec = json.load(open(path))
        assert rec["placeholder"] is True and rows[0].split(" ")[0] in rec["text"]
    # a plain remnant is still recovered and cleared; the chip detector is case-insensitive
    # and anchored on the bracket shape, not on the words alone
    assert has_placeholder("[pasted text #2]") and not has_placeholder("pasted text #2")
    assert not has_placeholder("I said [Image] earlier")
    tmux = _Pane(["an ordinary remnant"])
    state, _path = recover(iso.cfg, _world(tmux), nm, "claude")
    assert state is REMNANT and tmux.clears >= 1


# ── the CLI verb (ruled standalone: doctor is read-only by law, DOC-04) ──────
def test_drf_06_cli_reads_a_real_pane_and_refuses_without_clearing(iso):
    """End-to-end through the verb against a REAL pane — and the REFUSAL is the valuable half.

    ⚠ HARNESS LIMIT, stated rather than worked around: on the dummy engine `_input_empty`
    always answers UNDECIDABLE, because the dummy's prompt does not give input_is_empty an
    anchorable cursor row — it reads that way with a remnant seeded and without. So REMNANT
    recovery cannot be driven end-to-end here; it is pinned in DRF-04/05 against a cursor
    modelled on real claude (the #15 c2 resolver was validated against 55 live panes).

    What this DOES pin end-to-end, and what matters most: an undecidable read REFUSES, exits
    2, writes nothing, and — the assertion I care about — LEAVES THE DRAFT WHERE IT WAS. A
    recovery tool whose refusal path still clears is worse than no tool.
    """
    name = iso.name("drfcli")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    # cct types its own `/rename <name>` at spawn, so a merely-"ready" pane still holds cct's
    # keystrokes; every other suite waits for the titler and so must this one.
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler done")

    first = iso.run("draft", name, check=0)
    assert name in first.stderr
    assert not os.path.isdir(os.path.join(iso.cct_dir, "drafts"))  # SHOW created nothing

    iso.tmux("send-keys", "-t", f"={name}:", "-l", "a stranded draft")  # typed, never submitted
    wait_for(lambda: "a stranded draft" in iso.pane_text(name), desc="remnant painted")

    shown = iso.run("draft", name, check=0)
    assert "a stranded draft" in shown.stdout  # the text goes to stdout, pipeable

    refused = iso.run("draft", name, "--recover", check=2)
    assert "REFUSED" in refused.stderr
    assert not os.path.isdir(os.path.join(iso.cct_dir, "drafts"))  # refusing wrote nothing...
    assert "a stranded draft" in iso.pane_text(name)  # ...and cleared nothing


def test_drf_07_cli_is_a_subcommand_not_a_spawn(iso):
    """`draft` must be a KNOWN subcommand, or `cct draft` would SPAWN a session called 'draft'.

    Not hypothetical: before this verb existed, a stray `cct draft` inside a shell string did
    exactly that — a real engine came up under that name. Registering the word is what makes
    the mistake impossible rather than merely unlikely.
    """
    from cct.cli import _KNOWN_SUBCOMMANDS

    assert "draft" in _KNOWN_SUBCOMMANDS
    r = iso.run("draft", iso.name("no-such-session-here"), check=3)  # refuses, does not spawn
    assert "no live session" in r.stderr
    assert iso.live_sessions() == []  # and nothing was created


def test_drf_08_cli_reports_each_state_it_can_be_handed(iso, monkeypatch, capsys):
    """The verb's REPORTING branches, driven by faking the classifier at its one seam.

    The dummy engine can only ever produce UNDECIDABLE (DRF-06 explains why), so empty /
    attached / recovered are unreachable end-to-end here. Faking `drafts.classify` and
    `drafts.recover` — the single seam the CLI consumes — exercises what the CLI is actually
    responsible for: what it PRINTS and what it RETURNS for each state. It does not pretend
    the harness can render those panes, and the classifier's own logic is pinned in DRF-01..05
    against real geometry.
    """
    from cct import drafts as D
    from cct.cli import cmd_draft
    from cct.errors import EXIT_BLOCKED, EXIT_OK

    name = iso.name("drfrep")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)

    monkeypatch.setattr(D, "classify", lambda w, n, e: (D.EMPTY, ""))
    assert cmd_draft(iso.cfg, [name]) == EXIT_OK
    assert "input line is empty" in capsys.readouterr().err

    monkeypatch.setattr(D, "classify", lambda w, n, e: (D.HUMAN_ATTACHED, "someone's words"))
    assert cmd_draft(iso.cfg, [name]) == EXIT_OK
    shown = capsys.readouterr()
    assert "someone's words" in shown.out  # the text still goes to stdout...
    assert "ATTACHED" in shown.err and "will refuse it" in shown.err  # ...with the warning

    monkeypatch.setattr(D, "recover", lambda c, w, n, e: (D.REMNANT, "/tmp/saved.json"))
    assert cmd_draft(iso.cfg, [name, "--recover"]) == EXIT_OK
    assert "recovered" in capsys.readouterr().err

    monkeypatch.setattr(D, "recover", lambda c, w, n, e: (D.EMPTY, None))
    assert cmd_draft(iso.cfg, [name, "--recover"]) == EXIT_OK
    assert "nothing to recover" in capsys.readouterr().err

    monkeypatch.setattr(D, "recover", lambda c, w, n, e: (D.HUMAN_ATTACHED, None))
    assert cmd_draft(iso.cfg, [name, "--recover"]) == EXIT_BLOCKED  # refusal is exit 2
    assert "mid-sentence" in capsys.readouterr().err

    # #18: a chip is saved-but-not-cleared, reported as a refusal that names the file
    monkeypatch.setattr(D, "recover", lambda c, w, n, e: (D.PLACEHOLDER, "/tmp/chip.json"))
    assert cmd_draft(iso.cfg, [name, "--recover"]) == EXIT_BLOCKED
    err = capsys.readouterr().err
    assert "NOT on screen" in err and "/tmp/chip.json" in err and "nothing was cleared" in err
    monkeypatch.setattr(D, "classify", lambda w, n, e: (D.REMNANT, "[Pasted text #4 +9 lines]"))
    assert cmd_draft(iso.cfg, [name]) == EXIT_OK
    shown = capsys.readouterr()
    assert "[Pasted text #4" in shown.out and "chip" in shown.err and "refuse to clear" in shown.err
    # P1 2026-12-21: a vibe marker PROVEN ours flips the advice -- --recover clears it
    from cct import engines as engines_mod
    from cct import messaging as messaging_mod

    monkeypatch.setattr(
        D, "classify", lambda w, n, e: (D.UNDECIDABLE, "screen='[Pasted 1279 characters]' ...")
    )
    monkeypatch.setattr(engines_mod, "input_line_text", lambda *a: "[Pasted 1279 characters]")
    monkeypatch.setattr(messaging_mod, "own_vibe_chip", lambda *a, **k: True)
    assert cmd_draft(iso.cfg, [name]) == EXIT_OK
    shown = capsys.readouterr()
    assert "OWN collapsed paste" in shown.err and "clear the box" in shown.err


def test_drf_09_cli_usage_without_a_name(iso):
    """`cct draft` with no target is usage (1), not a spawn and not a crash."""
    r = iso.run("draft", check=1)
    assert "usage: cct draft" in r.stderr


def test_drf_10_identity_comes_from_the_one_shared_resolver(iso):
    """DRF-05 says drafts are keyed by identity; this says WHICH identity — the one
    `mapping.session_ident` resolves, which uuid-keyed briefs also use. drafts carried its
    own hand-written copy of that expression until the second identity-keyed namespace
    landed, and two copies of a rule are how the two namespaces start disagreeing.

    Driven on the case where the copies DIFFER: a blank cct_uuid. The shared resolver treats
    a whitespace-only id as no identity and falls through to the engine uuid; the old copy
    took it literally and keyed the file on spaces.
    FIX-REVERT: restore `str(m.get("cct_uuid") or m.get("uuid") or name)` here -> the draft
    is saved as "   .json" -> RED.
    """
    nm = iso.name("drfblank")
    iso.write_mapping(nm, cct_uuid="   ", uuid="uuid-drf-10")
    _state, path = recover(iso.cfg, _world(_Pane(["stranded text"])), nm, "claude")
    assert os.path.basename(path).startswith(
        "uuid-drf-10-"
    )  # timestamped since #18  # fell through to the real identity


def test_drf_13_recovery_keeps_the_pane_with_scrollback(iso):
    """#18: the box shows only the visible rows of a tall draft. The recovery file also carries
    the pane captured WITH scrollback, bounded. Revert the capture -> no 'pane' key -> RED."""
    from cct import drafts

    nm = iso.name("tall")
    iso.write_mapping(nm, uuid="u-tall")
    seen = []

    class Tall(_Pane):
        def capture_pane(self, name, scrollback=0):
            seen.append(scrollback)
            return "old output line\n" * 5000 + super().capture_pane(name)

    state, path = recover(iso.cfg, _world(Tall(["row one", "row two"])), nm, "claude")
    assert state is REMNANT
    rec = json.load(open(path))
    assert "row two" in rec["pane"] and "old output line" in rec["pane"]
    assert len(rec["pane"]) <= drafts._PANE_CHARS
    assert drafts._PANE_LINES in seen  # scrollback was actually requested


# ── P1 2026-12-21: vibe's collapsed-paste marker, our own vs a human's ─────────────────
class _VibePane:
    """A vibe idle pane whose composer row holds `text` (measured shape, 3.2.3: a bare ``>``
    row above the footer, the model row above it). Each C-u clears the row, as the TUI does."""

    def __init__(self, text, *, attached=False, blind=False):
        self.text, self.attached, self.blind = text, attached, blind
        self.clears = 0

    def capture_pane(self, name, scrollback=0):
        mid = f"> {self.text}" if self.text else ">"
        return "\n".join(
            [
                "  Done. The addendum is applied.",
                "─" * 40 + " Mistral Large 4[high] · auto approve |",
                mid,
                "─" * 40,
                "← sessions · ~/Agent/x  usage ▏  0% · ctx ███▏  95.2k/400k",
            ]
        )

    def capture_pane_esc(self, name):
        return self.capture_pane(name)

    def cursor(self, name):
        if self.blind:
            return None
        rows = self.capture_pane(name).splitlines()
        idx = next(
            i for i in reversed(range(len(rows))) if engines.input_start_col("vibe", rows[i])
        )
        col = engines.input_start_col("vibe", rows[idx])
        return (col, idx) if not self.text else (col + len(self.text), idx)

    def has_human_client(self, name):
        return self.attached

    def run(self, *args, **_kw):
        self.clears += 1
        self.text = ""
        return types.SimpleNamespace(returncode=0, stderr="")


VIBE_MARKER = "[Pasted 1279 characters]"
VIBE_TEXT = "v" * 1279  # the incident's own shape: one 1279-char line, one marker


def test_drf_14_our_own_vibe_marker_is_saved_and_cleared(iso):
    """P1 2026-12-21 (vibe-humangate-g): cct's own paste collapsed into a bare
    "[Pasted N characters]" marker whose Enter never submitted; the box held it ~20 min,
    `cct draft` read [undecidable] and `--recover` refused, so every later send bounced as a
    "foreign human draft". The marker's EXACT count proves the paste cct's own (the typed
    journal vouches here; an in-flight outbox row vouches in messaging's own tests), so
    --recover SAVES the marker and CLEARS the box.
    FIX-REVERT: drop the own-chip arm of recover -> PLACEHOLDER (saved, not cleared) -> RED."""
    from cct import messaging

    nm = iso.name("drfvibe")
    iso.write_mapping(nm, cct_uuid="uuid-drf-14")
    messaging._note_typed(iso.cfg, nm, VIBE_TEXT)
    tmux = _VibePane(VIBE_MARKER)
    state, path = recover(iso.cfg, _world(tmux), nm, "vibe")
    assert state is REMNANT and path
    assert tmux.clears >= 1  # OUR OWN marker: cleared, unlike a foreign chip
    rec = json.load(open(path))
    assert rec["text"] == VIBE_MARKER and rec["placeholder"] is True
    assert rec["own_paste"] is True and "pane" in rec


def test_drf_15_a_foreign_vibe_marker_stays_a_chip_nobody_clears(iso):
    """The other arm: a count nothing of ours ever matched is a HUMAN's paste. It keeps the
    #18 rule — saved (flagged) but NOT cleared, the box left for a human to expand."""
    nm = iso.name("drfvibef")
    iso.write_mapping(nm, cct_uuid="uuid-drf-15")
    messaging_text = "[Pasted 42 characters]"  # nothing cct typed is 42 long
    tmux = _VibePane(messaging_text)
    state, path = recover(iso.cfg, _world(tmux), nm, "vibe")
    assert state is PLACEHOLDER and path
    assert tmux.clears == 0 and tmux.text == messaging_text
    rec = json.load(open(path))
    assert rec["text"] == messaging_text and rec["placeholder"] is True
    assert "own_paste" not in rec


def test_drf_16_an_undecidable_read_still_clears_our_own_marker(iso):
    """The pty shape of the incident: the collapse is engine-side, the tracker never saw the
    bytes, so classify says UNDECIDABLE — the exact reason --recover used to refuse. The
    count is the proof that outranks the unreadable probe."""
    from cct import messaging

    nm = iso.name("drfvibeu")
    iso.write_mapping(nm, cct_uuid="uuid-drf-16")
    messaging._note_typed(iso.cfg, nm, VIBE_TEXT)
    tmux = _VibePane(VIBE_MARKER, blind=True)  # cursor unreadable -> UNDECIDABLE
    state, text = classify(_world(tmux), nm, "vibe")
    assert state is UNDECIDABLE  # the read alone still cannot decide (pinned)
    state, path = recover(iso.cfg, _world(tmux), nm, "vibe")
    assert state is REMNANT and path and tmux.clears >= 1  # the count outranks the probe


def test_drf_17_an_attached_human_keeps_even_our_own_marker(iso):
    """THE GUARD THAT MATTERS, unchanged: a person at the pane may be mid-work with our
    marker in the box; the own-chip clear never fires under an attached client."""
    from cct import messaging

    nm = iso.name("drfvibea")
    iso.write_mapping(nm, cct_uuid="uuid-drf-17")
    messaging._note_typed(iso.cfg, nm, VIBE_TEXT)
    tmux = _VibePane(VIBE_MARKER, attached=True)
    state, path = recover(iso.cfg, _world(tmux), nm, "vibe")
    assert state is HUMAN_ATTACHED and path is None
    assert tmux.clears == 0 and tmux.text == VIBE_MARKER
    assert not os.path.isdir(drafts_dir(iso.cfg))


def test_drf_18_the_vibe_marker_is_a_placeholder_in_show_too(iso):
    """`has_placeholder` must know the vibe shape: a draft typed around one is still a draft
    whose content is not on screen (#18's rule, extended to the second engine that collapses)."""
    assert has_placeholder(VIBE_MARKER) and has_placeholder("see " + VIBE_MARKER + " typed")
    assert not has_placeholder("I pasted 1279 characters earlier")
