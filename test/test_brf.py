"""BRF section — uuid-keyed briefs: a pending --brief is keyed by IDENTITY, not by name.

A name-keyed brief is a SATELLITE, and satellites are the recurring hazard: `cct rename` has
to know to move each one, a decline strands it under a name nothing will look under again,
and the async delivery racing that decline DELETES the very file the rename just told the
operator to go find by hand (the NAM-RACE brief-unlink bug). Keyed by identity there is
nothing to move, so nothing to strand and nothing to race.

The migration is ADDITIVE: briefs an OLDER binary wrote under the name are still read from
the legacy path, so upgrading mid-flight never silently swallows a pending brief. Every test
below drives one half of that contract — the new key, the legacy read, or the precedence
between them — and each names the fix-revert that reddens it.
"""

import dataclasses
import glob
import os

import pytest
from conftest import wait_for

from cct import codexstart, lifecycle, mapping

pytestmark = pytest.mark.integration


class _Clock:
    """Stands in for `time`: a sleep advances it, so a verify window costs no wall time."""

    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now

    def time(self):
        return self.now


def _fake_time(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(lifecycle, "time", clock)
    monkeypatch.setattr(codexstart, "time", clock)
    return clock


def _briefs(iso):
    d = os.path.join(iso.cct_dir, "briefs")
    os.makedirs(d, exist_ok=True)
    return d


class _RecordingTmux:
    """A live pane already showing codex's ready marker, recording everything typed into it.

    codex has set_title_line="" so rename_when_ready's titler block is skipped and the poll
    goes STRAIGHT from ready to the brief check — which is the only window these tests are
    about. Recording the sends is what lets a test assert which brief was delivered, not just
    which file disappeared.
    """

    def __init__(self):
        self.sent = []

    def has_session(self, name):
        return True

    def capture_pane(self, name, scrollback=None):
        # CODEX-BUSY: this used to be "Tip: press enter to continue", i.e. it asserted
        # readiness through the very row that made 15 of 16 busy codex workers read
        # idle. codex's ready row is the PROMPT row, present in busy and idle panes
        # alike; "Tip:" appears only while a turn runs.
        return "› Ask Codex to do anything"  # codex's ready row (the prompt)

    def send_literal(self, name, text):
        self.sent.append(text)

    def send_enter(self, name):
        self.sent.append("<enter>")


class _World:
    """World whose mapping() yields the given identities across successive reads — the one
    seen at rename_when_ready's ENTRY vs the one at its pre-delivery RE-CHECK. A `None` models
    the name having been renamed away entirely.
    """

    def __init__(self, tmux, *idents):
        self.tmux = tmux
        self._seq, self._i = list(idents), 0

    def mapping(self, name):
        ident = self._seq[min(self._i, len(self._seq) - 1)]
        self._i += 1
        return None if ident is None else {"engine": "codex", "cct_uuid": ident}


def _pending(iso, suffix, brief, **env):
    """Spawn with a --brief that STAYS pending, and return (name, identity-path, name-path).

    NEVER_READY means the detached titler can never reach the ready marker, so nothing can
    consume the file while the test looks at it — the window is the whole test, not a race
    against the async delivery.

    ⚠ NEVER_READY IS LOAD-BEARING, not scenery (BRF-RACE, 2026-10-12, reviewer's guard). It makes
    the DELIVERY path unreachable here, not merely unexercised: since rename_session hands the
    pane to the rename-when-ready titler whenever a brief is pending, a fixture that DID reach the
    ready marker would authorise that titler to deliver and unlink these files mid-test. That is
    why BRF-02 owns only the sweep's no-op and defers the end state to NAM-10 and the delivery
    pass to NAM-20. If you ever make this fixture reach the marker, those cases start covering a
    property they were never designed to pin, and their green stops meaning what their docstrings
    say — so change their scope in the same commit, deliberately.
    """
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", "--brief", brief, env={"NEVER_READY": "1", **env}, check=0)
    ident = iso.read_mapping(name)["cct_uuid"]
    assert ident and ident != name  # the mapping really carries a stable id to key by
    briefs = _briefs(iso)
    return name, os.path.join(briefs, ident + ".txt"), os.path.join(briefs, name + ".txt")


def test_brf_01_spawn_brief_is_identity_keyed_never_name_keyed(iso):
    """`--brief` writes briefs/<cct_uuid>.txt and creates NO name-keyed file at all.

    FIX-REVERT: write through brief_path(cfg, name) again -> the identity path is absent.
    """
    name, idp, namep = _pending(iso, "brf1", "identity keyed")
    assert os.path.isfile(idp)
    with open(idp, encoding="utf-8") as fh:
        assert fh.read() == "identity keyed"
    assert not os.path.exists(namep)  # no satellite is created, so none can be stranded


def test_brf_02_rename_does_not_move_report_or_strand_a_pending_brief(iso):
    """THE UNIT'S POINT. A rename with a brief pending must be a NO-OP for that brief: not
    moved, not reported as stranded, and still deliverable under the NEW name — because the
    file was never addressed by the name in the first place.

    FIX-REVERT: name-key the write -> the sweep MOVES it to briefs/<new>.txt, so the identity
    path is gone and pending_brief no longer resolves to it.

    SCOPE, DECIDED RATHER THAN DISCOVERED (BRF-RACE, 2026-10-12, reviewer's convergence note):
    this case owns ONLY the sweep's no-op — nothing moved, nothing declined, the identity path
    still resolving. The END STATE of a brief across a rename ("moved OR delivered, never
    neither") is owned by NAM-10, and the delivery pass itself by NAM-20; this case cannot own
    that invariant even in principle, because `_pending` sets NEVER_READY so the pane never
    reaches the ready marker and NO delivery can happen inside it — which is also why the titler
    that `rename_session` now hands the pane to cannot consume this file either: it polls the same
    unreachable marker and times out. Measured, not assumed: 11 of 11 green with the fix in.
    """
    old, idp, _ = _pending(iso, "brf2-old", "survives the rename")
    new = iso.name("brf2-new")
    r = iso.run("rename", old, new, check=0)
    assert "satellite NOT moved" not in r.stderr  # nothing to move -> nothing to decline
    assert "move them by hand" not in r.stderr  # ...and no cue pointing at a doomed file
    assert os.path.isfile(idp)  # exactly where it was
    with open(idp, encoding="utf-8") as fh:
        assert fh.read() == "survives the rename"  # same file, not moved-and-rewritten
    cfg = iso.cfg  # and the renamed session still FINDS it: identity, not filename
    assert lifecycle.pending_brief(cfg, mapping.load(cfg, new), new) == idp


def test_brf_03_a_legacy_name_keyed_brief_still_delivers(iso):
    """ADDITIVE MIGRATION: a brief left by an OLDER binary is name-keyed. The upgraded
    reader must still find, deliver and consume it — a reader that only knew the new path
    would swallow every brief already pending at deploy time, silently.

    FIX-REVERT: drop the legacy leg from pending_brief -> never read, never delivered.
    """
    name = iso.name("brf3")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    uuid = iso.read_mapping(name)["uuid"]
    legacy = os.path.join(_briefs(iso), name + ".txt")
    with open(legacy, "w", encoding="utf-8") as fh:
        fh.write("written by the old binary")
    iso.run("_rename-when-ready", "--cct-dir", iso.cct_dir, name, check=0)
    assert not os.path.exists(legacy)  # consumed exactly once (FLT-08)
    recs = wait_for(
        lambda: [x for x in iso.dummy_received(uuid) if "old binary" in x["text"]],
        desc="legacy brief delivered",
    )
    assert len(recs) == 1


def test_brf_04_identity_brief_wins_over_a_legacy_leftover(iso, monkeypatch):
    """With BOTH present the CURRENT (identity-keyed) brief is the one DELIVERED, and the
    stale leftover is left alone rather than delivered in its place — order is behaviour
    here, not taste: a session renamed across the upgrade can genuinely have both.

    Driven in-process against a recording pane. The end-to-end form is NOT usable for this
    one: the spawn's own titler and the test's `_rename-when-ready` race for the same pair of
    files, and whichever wins consumes one — so a green e2e run would prove only that SOME
    consumer ran. Mocking the race is the house rule for exactly this (see test_nam's
    NAM-RACE fakes, test_cov_life's trust-gate driver).

    FIX-REVERT: swap pending_brief's two candidates -> the leftover is delivered instead.
    """
    name = iso.name("brf4")
    briefs = _briefs(iso)
    idp = os.path.join(briefs, "IDENT-04.txt")
    legacy = os.path.join(briefs, name + ".txt")
    with open(idp, "w", encoding="utf-8") as fh:
        fh.write("the current brief")
    with open(legacy, "w", encoding="utf-8") as fh:
        fh.write("a stale leftover")
    _fake_time(monkeypatch)
    monkeypatch.setattr("cct.messaging.send", lambda *_a, **_k: 0)  # the unverified brief resends
    tmux = _RecordingTmux()
    assert lifecycle.rename_when_ready(iso.cfg, _World(tmux, "IDENT-04"), name) == 0
    assert not os.path.exists(idp)  # the identity-keyed one was consumed...
    assert os.path.isfile(legacy)  # ...and the leftover was NOT touched
    assert "the current brief" in tmux.sent  # ...and the identity one is what got typed
    assert "a stale leftover" not in tmux.sent


def test_brf_05_kill_switch_rolls_back_to_name_keying(iso):
    """CCT_BRIEF_UUID=off puts NEW briefs back on the legacy name-keyed path, so a bad
    surprise in the field is one env var away from the old behaviour. The switch is
    write-only by design — test_brf_10 pins the read staying dual.

    FIX-REVERT: make brief_write_ident ignore the env -> still identity-keyed, switch inert.
    """
    _name, idp, namep = _pending(iso, "brf5", "rolled back", CCT_BRIEF_UUID="off")
    assert os.path.isfile(namep)
    with open(namep, encoding="utf-8") as fh:
        assert fh.read() == "rolled back"
    assert not os.path.exists(idp)


def test_brf_06_kill_switch_honours_the_profile_not_just_the_env(iso):
    """CFG-08: the knob is on the profile allowlist, so the rollback also works from a
    Tracker profile — on a box whose environment nobody controls, that is the ONLY lever.

    FIX-REVERT: drop CCT_BRIEF_UUID from _KNOWN_PROFILE_KEYS -> the value never merges into
    cfg.env, cct prints "unknown key(s)", and the rollback silently does nothing.
    """
    prof = os.path.join(iso.cct_dir, "brf-profile")
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(prof, "w", encoding="utf-8") as fh:
        fh.write("CCT_BRIEF_UUID=off\n")
    name = iso.name("brf6")
    r = iso.run(
        name,
        "--detach",
        "--new",
        "--brief",
        "profile rollback",
        env={"NEVER_READY": "1", "CCT_PROFILE": prof},
        check=0,
    )
    assert "unknown key" not in r.stderr  # the allowlist genuinely carries the knob
    ident = iso.read_mapping(name)["cct_uuid"]
    briefs = _briefs(iso)
    assert os.path.isfile(os.path.join(briefs, name + ".txt"))
    assert not os.path.exists(os.path.join(briefs, ident + ".txt"))


def test_brf_07_session_ident_is_the_one_resolver(iso):
    """ONE resolver for "who is this session", so per-feature copies cannot drift. Briefs
    and DRAFT-RESCUE's recovered drafts both key their files through this function.

    FIX-REVERT: restore the un-stripped one-liner -> a whitespace id keys a file on spaces.
    """
    assert mapping.session_ident({"cct_uuid": "c", "uuid": "u"}, "n") == "c"  # id wins
    assert mapping.session_ident({"uuid": "u"}, "n") == "u"  # then the engine uuid
    assert mapping.session_ident({}, "n") == "n"  # the name is the LAST resort
    assert mapping.session_ident(None) == ""  # no mapping, no fallback -> no identity
    # blank and whitespace-only ids are not an identity: keying a file on " " would create
    # a satellite named after a space, so each candidate is stripped before it is accepted.
    assert mapping.session_ident({"cct_uuid": "   ", "uuid": "u"}, "n") == "u"
    assert mapping.session_ident({"cct_uuid": "", "uuid": "  "}, "n") == "n"
    # DRAFT-RESCUE consuming this same resolver (rather than its own copy) is pinned
    # behaviourally, on the case where the two spellings differ — see test_drf_10.


def test_brf_08_identity_keyed_brief_still_obeys_the_pane_guard(iso, monkeypatch):
    """Identity-keying settles whose FILE this is; it does NOT settle whose PANE `name` is.
    Once the name has changed hands the delivery must still stand down — otherwise the brief
    is TYPED INTO A STRANGER'S pane, which is worse than the unlink it replaced. So the
    NAM-RACE re-check survives the migration and now guards the pane, not the filename.

    FIX-REVERT: drop the pre-delivery identity re-check -> consumed and typed -> RED.
    """
    cfg = iso.cfg
    name = iso.name("brf8")
    bp = lifecycle.brief_path_for(cfg, "A")  # session A's OWN brief, keyed by A's identity
    os.makedirs(os.path.dirname(bp), exist_ok=True)
    with open(bp, "w", encoding="utf-8") as fh:
        fh.write("A's brief, for A's pane")
    monkeypatch.setattr(lifecycle.time, "sleep", lambda *_a, **_k: None)
    tmux = _RecordingTmux()
    # entry sees identity 'A'; the pre-delivery re-check sees 'B' — the name changed hands
    assert lifecycle.rename_when_ready(cfg, _World(tmux, "A", "B"), name) == 0
    assert tmux.sent == []  # nothing was typed into the pane that is no longer ours
    assert os.path.isfile(bp)  # and the brief is untouched, not consumed
    with open(bp, encoding="utf-8") as fh:
        assert "for A's pane" in fh.read()


def test_brf_08b_no_over_skip_and_nothing_pending_is_a_no_op(iso, monkeypatch):
    """The other two arms of the same block: with nothing pending the reader falls through
    both candidates and does nothing, and with the identity UNCHANGED the identity-keyed
    brief is still consumed exactly once. A guard that always skipped would strand every
    real --brief, and a reader that never fell through would act on a file that is not there.
    """
    cfg = iso.cfg
    name = iso.name("brf8b")
    monkeypatch.setattr(lifecycle.time, "sleep", lambda *_a, **_k: None)
    quiet = _RecordingTmux()
    assert lifecycle.rename_when_ready(cfg, _World(quiet, "SAME"), name) == 0  # nothing pending
    assert quiet.sent == []
    bp = lifecycle.brief_path_for(cfg, "SAME")
    os.makedirs(os.path.dirname(bp), exist_ok=True)
    with open(bp, "w", encoding="utf-8") as fh:
        fh.write("   \n")  # whitespace-only: consumed, but blank bodies are never delivered
    tmux = _RecordingTmux()
    assert lifecycle.rename_when_ready(cfg, _World(tmux, "SAME"), name) == 0
    assert not os.path.isfile(bp)  # matched identity -> consumed exactly once
    assert tmux.sent == []  # ...and a blank body is still never typed


def test_brf_09_branch_writes_its_question_identity_keyed(iso):
    """`cct branch` delivers its opening question through the SAME brief path, so it inherits
    the hazard and must inherit the fix: the question is keyed by the BRANCH's own identity,
    which its mapping already carries because the upsert happens before the write.

    FIX-REVERT: write through brief_path(cfg, bname) -> the identity path is absent. The
    existing delivery test (BR-04) would NOT catch that: the legacy read leg finds a
    name-keyed file and delivers it perfectly happily. So this pin asserts the KEY, which is
    the thing a rename can strand, not the delivery, which survives either way.
    """
    parent = iso.name("brf9")
    iso.run(parent, "--detach", "--new", check=0)
    iso.wait_ready(parent)
    # NEVER_READY rides into the BRANCH session (CCT_TEST_FORWARD_ENV), so its titler can
    # never reach ready and the question stays on disk for the length of the test.
    iso.run_in(parent, "branch", "topic", "the branch question", env={"NEVER_READY": "1"}, check=0)
    bname = f"{parent}-branch-topic"
    briefs = _briefs(iso)
    idp = os.path.join(briefs, iso.read_mapping(bname)["cct_uuid"] + ".txt")
    assert os.path.isfile(idp)
    with open(idp, encoding="utf-8") as fh:
        assert fh.read() == "the branch question"
    assert not os.path.exists(os.path.join(briefs, bname + ".txt"))


def test_brf_10_the_rollback_does_not_swallow_a_brief_already_written(iso, monkeypatch):
    """DUAL-READ, SWITCHED WRITE. CCT_BRIEF_UUID=off stops cct WRITING identity-keyed briefs;
    it must not make cct BLIND to the ones it already wrote. A rollback that also stopped
    reading them would strand every brief in flight the moment it was thrown — the same defect
    the legacy read leg exists to prevent, pointed the other way. An emergency lever that
    quietly eats work is not a lever anyone can afford to pull.

    FIX-REVERT: key the READ through brief_write_ident too -> with the switch on, the
    identity-keyed brief is never looked for, never consumed, never delivered -> RED.
    """
    from cct.config import Config

    cfg = Config.from_env({**iso.env, "CCT_BRIEF_UUID": "off"})  # the rollback is in force
    name = iso.name("brf10")
    bp = lifecycle.brief_path_for(cfg, "IDENT-10")  # ...but this was written BEFORE it was
    os.makedirs(os.path.dirname(bp), exist_ok=True)
    with open(bp, "w", encoding="utf-8") as fh:
        fh.write("written before the rollback")
    _fake_time(monkeypatch)
    monkeypatch.setattr("cct.messaging.send", lambda *_a, **_k: 0)  # the unverified brief resends
    tmux = _RecordingTmux()
    assert lifecycle.rename_when_ready(cfg, _World(tmux, "IDENT-10"), name) == 0
    assert not os.path.isfile(bp)  # found and consumed despite the switch
    assert "written before the rollback" in tmux.sent  # ...and actually delivered


def test_brf_30_not_ready_parks_the_brief_and_says_so(iso, monkeypatch, capsys):
    """A titler that gives up (pane never idle) must not leave the brief to fire on a later
    attach: it moves to briefs/undelivered-<name>-<ts>.txt and the bus + stderr carry the
    `cct send --file` cue.

    FIX-REVERT: drop the _brief_not_delivered call -> brief stays in briefs/, no message.
    """
    name = iso.name("brf30")
    idp = os.path.join(_briefs(iso), "IDENT-30.txt")
    with open(idp, "w", encoding="utf-8") as fh:
        fh.write("never typed")
    monkeypatch.setattr(lifecycle.time, "sleep", lambda *_a, **_k: None)

    class _Blocked(_RecordingTmux):
        def capture_pane(self, name, scrollback=None):
            return "Allow rule Read(*)? (no prompt glyph)"

    tmux = _Blocked()
    cfg = dataclasses.replace(iso.cfg, ready_timeout=0.05)
    assert lifecycle.rename_when_ready(cfg, _World(tmux, "IDENT-30"), name) == 0
    (dest,) = glob.glob(os.path.join(cfg.cct_dir, "briefs", f"undelivered-{name}-*.txt"))
    assert not os.path.exists(idp)
    assert open(dest, encoding="utf-8").read() == "never typed"
    assert "never typed" not in tmux.sent
    err = capsys.readouterr().err
    assert "brief NOT delivered" in err
    assert f"cct send --file {dest} {name}" in err


_BANNER_PANE = """\
 ▝▝   ▝▝   ~/Agent/demos/nova-hackathon
⚠ Allow rule "Read(*)" adds nothing to Read's default, which already runs without asking in the
  working directories. "Read" alone allows every path. Older versions of Claude Code treat "Read(*)"
  as "Read", and this version will too if Anthropic turns this change off.
──────────────────────────────────────────────────
❯ Try "refactor <filepath>"
──────────────────────────────────────────────────
  ⏵⏵ bypass permissions on (shift+tab to cycle)"""


class _BannerTmux:
    def __init__(self, cursor):
        self._cursor = cursor

    def capture_pane(self, name, scrollback=None):
        return _BANNER_PANE

    def capture_pane_esc(self, name):
        return _BANNER_PANE.replace("❯ Try", "❯ \x1b[2mTry") + "\x1b[0m"

    def cursor(self, name):
        return self._cursor


def test_brf_31_hint_placeholder_under_a_warning_banner_is_idle():
    """The nova repro: claude's own `Try "..."` hint below a settings warning banner. Read by
    text alone it is a draft (input_busy) and the titler gave up; the cursor at the input
    start proves it empty.

    FIX-REVERT: drop input_empty from _pane_takes_keys -> False -> RED.
    """
    from cct import engines, rename

    class W:
        tmux = _BannerTmux((2, 5))

    assert rename._pane_takes_keys(W(), engines.get(None, "claude"), "x") is True
    W.tmux = _BannerTmux((10, 5))  # cursor after text: a typed draft, not a hint
    assert rename._pane_takes_keys(W(), engines.get(None, "claude"), "x") is False


def test_brf_10_a_brief_into_a_resumed_conversation_names_its_writer(iso):
    """Typed unstamped into a conversation that already exists, it would read as the person's."""
    name = iso.name("brf10")
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    uuid = iso.read_mapping(name)["uuid"]
    iso.tmux("kill-session", "-t", "=" + name)
    argv = (name, "--detach", "--brief", "stop and push")
    iso.run_under_server(*argv, env={"NEVER_READY": "1"}, check=0)
    m = iso.read_mapping(name)
    assert m["uuid"] == uuid and m["resume_status"] == "resumed"
    with open(os.path.join(_briefs(iso), m["cct_uuid"] + ".txt"), encoding="utf-8") as fh:
        text = fh.read()
    assert text.startswith("[from inpane-") and text.endswith("] stop and push")
