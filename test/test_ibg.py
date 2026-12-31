"""IBG section — idle-bg: a background task is not a turn (TEST_SPEC §50).

Claude paints `… · esc to interrupt · …` on its status footer in states that are NOT a running
turn, and a live background task is one of them. What it is NOT is "whenever a background task is
alive": two real panes (their shapes are in the fixture set) carry a shell count
(`· 2 shells ·`, "2 shells still running") with NO marker, and
cct-rev-lastact's live sampling found 54 more captures the same way.
The sufficient condition is unknown; only the consequence is measured. classify() read that
footer as decisive, so an agent
sitting at an empty prompt with a gate watcher running was `cooking` indefinitely and `cct send`
waited out its hard timeout against a pane that was ready the whole time.

THE UNCONFIRMED-SEND RATE IS NOT THIS UNIT'S BEFORE-NUMBER, though it was filed as one. Those
figures (65 of 71 to cct-architect, 91.5%) measure a DIFFERENT failure: every bus row they count, on
both sides of the fraction, is a send whose text WAS typed, i.e. one where _settle returned
and classify did not say cooking. The failure fixed here refused inside _Progress.tick(), which
wrote no
ledger row and no bus row, so it was recorded in no store at all (cct-rev-lastact traced the path
and
then checked the live bus: 23,806 rows, three shapes, no bounce). It was also confounded in the
flattering direction, since a previously-bouncing send that now goes through lands as a confirmed
no-status row and inflates the denominator. IBG-09 marks both refusals as bounces so the right
quantity starts being recorded; the WINDOW argument in _scripts/bus_unconfirmed_rate.py survives and
still applies to anything measured from the bus.

THE TRAP THIS SECTION EXISTS TO HOLD: a COOKING pane looks the same as an idle-bg one in the
features the obvious rule uses. Claude keeps the input box drawn and EMPTY while a turn runs, so
"ready prompt + empty input + busy footer" describes both. The first version of this fix shipped
that rule and test_dlg_09 caught it — it would have made `send` type into mid-turn sessions, the
double-queue hazard. The SPINNER ROW is what separates them.
"""

import io
import os
import time

import pytest

from cct import engines
from cct import messaging as M2
from cct import monitor as M
from cct.errors import CctError

# IN-REPO, and it was not: this read four UNTRACKED files in another agent's worktree
# (cct-clean/dash/tests/fixtures, branch last committed 2026-08-09), so the same sha could pass
# today and fail tomorrow with no commit to blame — and arm ibg-01 rode on them too.
# cct-rev-lastact caught it and had to sha256-stamp a directory outside the repo to make their
# own legs reproducible. Vendored and committed; same rule as the _scripts allowlist.
FIX = os.path.join(os.path.dirname(__file__), "fixtures")
FOOTER_BUSY = "  ⏵⏵ bypass permissions on · 1 shell · esc to interrupt · ← for agents"


def pane(path):
    """A saved fixture's rows, comment header stripped."""
    with open(os.path.join(FIX, path), encoding="utf-8") as fh:
        rows = [r for r in fh.read().splitlines() if r.strip() and not r.startswith("#")]
    return "\n".join(rows[-8:])


def test_ibg_01_the_saved_panes_classify_as_the_dashboard_agent_captured_them():
    """Four idle panes: made-up text in the shapes of two real and two derived panes.

    ONE OF THE TWO DERIVED FIXTURES IS NOT AN IDLE-BG PANE, and finding that out produced the
    footer-shells rule. The clone's transcribed footer names a background task (`· 1 shell ·`), so
    its
    busy marker has an explanation other than a turn, and it is the state this unit exists for. The
    REVIEWER's transcribed footer names NO background task: `bypass permissions on (shift+tab to
    cycle) · esc to interrupt · ← 7 agents`. On such a footer the only interruptible thing is the
    TURN, so it reads `cooking`, and the defect note's reading of that one pane as "idle, no turn
    running" does not survive measurement.

    WHAT THE MEASUREMENT WAS, because this reverses a written observation and should not rest on my
    opinion: of every busy-footer capture taken across this fleet with NO shell count in the footer,
    four carried a live spinner and two carried `waiting for api response · will retry in 2m 36s` —
    zero were genuinely idle. The api-retry shape is the trap: it has no spinner, so a pane in it
    LOOKS idle by exactly the heuristic a human reading the pane would use, which is the most likely
    way the original note came to describe the reviewer's pane that way.

    The two-shells and after-turn panes carry no marker at all, so they are plain `idle` and
    were never undeliverable, which narrows the defect's population further.
    """
    assert engines.classify(
        "claude", pane("claude-idle-busy-footer-one-shell.txt"), input_empty=True
    ) == ("idle_bg")
    assert (
        engines.classify("claude", pane("claude-idle-busy-footer-no-shells.txt"), input_empty=True)
        == "cooking"
    )
    # a finished turn, with or without background shells, and NO marker -> plain idle
    assert engines.classify("claude", pane("claude-idle-two-shells.txt"), input_empty=True) == (
        "idle"
    )
    assert engines.classify("claude", pane("claude-idle-after-turn.txt"), input_empty=True) == (
        "idle"
    )


def test_ibg_08_a_busy_footer_naming_no_background_task_is_the_turn():
    """The footer marker is only ignorable when the footer itself explains it.

    Two footers, identical but for the shell count, must decide OPPOSITE ways on the same body. This
    is the guard that keeps the fix from regressing the common case: a pane with no background
    shells
    that is STREAMING TEXT paints no spinner row, so without this rule it reads deliverable and send
    types into a live turn — which prod got right by treating the footer as decisive.

    The second case is a real row, not a constructed one: `waiting for api response · will retry in
    2m 36s` was live on cct-rev-lastact, with a busy footer carrying no shell count and no spinner.
    """
    body = "some output\n \u276f \n"
    with_shell = "  \u23f5\u23f5 bypass permissions on \u00b7 1 shell \u00b7 esc to interrupt \u00b7 \u2190 for agents"  # noqa: E501 a real pane row, kept verbatim
    no_shell = "  \u23f5\u23f5 bypass permissions on (shift+tab to cycle) \u00b7 esc to interrupt \u00b7 \u2190 7 agents"  # noqa: E501 a real pane row, kept verbatim
    assert engines.classify("claude", body + with_shell, input_empty=True) == "idle_bg"
    assert engines.classify("claude", body + no_shell, input_empty=True) == "cooking"
    retry = "\u273b waiting for api response \u00b7 will retry in 2m 36s \u00b7 check your network\n \u276f \n"  # noqa: E501 a real pane row, kept verbatim
    assert engines.classify("claude", retry + no_shell, input_empty=True) == "cooking"
    # AND THE SAME RULE ON WHOLE PANES (synthetic text, shapes of two real ones): both carry the
    # busy marker with NO shell count, one mid-spinner and one in the api-retry shape that
    # paints no spinner at all. Each is a pane that LOOKS idle to the heuristic a
    # human reading it would use.
    for real in (
        "claude-busy-footer-no-shells-spinner-real.txt",
        "claude-busy-footer-no-shells-apiretry-real.txt",
    ):
        assert engines.classify("claude", pane(real), input_empty=True) == "cooking", real


def test_ibg_02_a_cooking_pane_is_still_cooking_in_every_shape():
    """THE REGRESSION THAT MATTERS, and the one my first implementation broke.

    Three shapes, all of which must stay `cooking`: a spinner carrying the marker, a spinner
    carrying NONE (the 2026-07 layout where the footer is the only busy signal), and no prompt row
    at all. Getting any of these wrong means typing into a live turn.
    """
    assert engines.classify("claude", "✽ Scampering… (4m 53s)\n ❯ \n" + FOOTER_BUSY) == "cooking"
    assert engines.classify(
        "claude", "✽ Scampering… (4m 53s · esc to interrupt)\n" + FOOTER_BUSY
    ) == ("cooking")
    assert engines.classify("claude", "working on it\n" + FOOTER_BUSY) == "cooking"
    # and the precedence above/below the prompt is unchanged
    assert engines.classify("claude", "done\n ❯ draft\n" + FOOTER_BUSY, input_empty=False) == (
        "input_busy"
    )
    dialog = " ❯ \n ❯ 1. Yes\n   2. No\n" + FOOTER_BUSY
    assert engines.classify("claude", dialog, input_empty=True) == "blocked"


def test_ibg_03_the_spinner_discriminator_is_derived_from_real_rows():
    """Active spinner vs completed-turn summary, on rows captured from the fleet.

    The obvious test — "the row contains an ellipsis" — fires on ordinary prose: three of the five
    real assistant lines below would read BUSY under it. A false busy delays exactly the deliveries
    this unit unblocks, so the anchored form (leading glyph, one word, then the ellipsis) is the
    one that ships.
    """
    active = [
        "✽ Scampering… (4m 53s · ↓ 17.0k tokens · thought for 29s)",
        "✻ Perambulating…",
        "✻ Frolicking… (8s · ↑ 1.2k tokens)",
        "  ✶ Thinking… (2s)",
    ]
    finished = [
        "✻ Cooked for 17s · done 12:49 AM · 2 shells still running",
        "✽ Sautéed for 24s · done 8:47 PM · 1 shell still running",
        "✽ Crunched for 21m 35s · done 11:25 PM",
    ]
    prose = [
        "  I'll look at the trade-offs… then decide",
        "  the comment says 'esc to interrupt'… which is the bug",
        "  Rough sketches welcome.",
        "❯ what about the … case",
        "  ⎿  Kept model as Fable 5.1",
    ]
    for row in active:
        assert engines._is_active_spinner(row), row
    for row in finished + prose:
        assert not engines._is_active_spinner(row), row


def test_ibg_04_send_accepts_idle_bg_and_still_waits_on_cooking():
    """The deliverability half, pinned at the STATE level, which is where the mechanism lives:
    send's ready-wait classifies and returns on idle or idle_bg.

    An earlier version of this test asserted `"idle_bg" in open(messaging.__file__).read()` — a grep
    wearing a behavioural test's clothes, which would pass for the string in a comment. Deleted, and
    the consequence stated rather than hidden: messaging's acceptance of idle_bg is executed by the
    coverage leg but is NOT mutation-pinned, because driving send's wait loop needs a live pane that
    paints a busy footer and the dummy engine cannot.
    """
    ready = engines.classify("claude", "done\n ❯ \n" + FOOTER_BUSY, input_empty=True)
    busy = engines.classify("claude", "✽ Scampering… (1s)\n ❯ \n" + FOOTER_BUSY, input_empty=True)
    assert (ready, busy) == ("idle_bg", "cooking")


class _IdleBgTmux:
    """A tmux double whose pane reads idle-bg, with NO activity or attachment methods.

    Their absence is the evidence, not an omission. The reap gate is `state == "idle"`, so an
    idle_bg session is rejected BEFORE anything asks how old its activity is or whether a human is
    attached; a double carrying those methods left 5 statements uncovered because monitor never
    called them. Deleting them proves the short-circuit by deletion rather than asserting it.
    """

    def __init__(self, name):
        self._name = name

    def pane_dead(self, name):
        return False  # #112: a live pane -- classify asks this before it reads the text

    def capture_pane_esc(self, name):
        return ""  # no styled input in this double; preserve conservative classification

    def cursor(self, name):
        return None

    def list_session_names(self):
        return [self._name]

    def capture_pane(self, name, *a, **k):
        return "done\n ❯ \n" + FOOTER_BUSY

    def kill_session(self, name):  # pragma: no cover  # defensive-unreachable
        raise AssertionError("an idle_bg session must never be reaped: its background work is live")


class _StubWorld:
    """cfg + tmux only: monitor never reaches mapping() or has_live() for an idle_bg session."""

    def __init__(self, cfg, tmux):
        self.cfg, self.tmux = cfg, tmux


def test_ibg_05_the_reaper_never_touches_an_idle_bg_session(iso):
    """WHY idle_bg IS A SEPARATE STATE, and it is not about labelling.

    monitor's reap gate is `state == "idle"`. Folding idle-bg into plain `idle` would have made a
    session with a LIVE background shell reap-eligible — killing a gate watcher or a dashboard
    server mid-run, which is worse than the bug being fixed. A distinct name keeps it unreapable by
    construction rather than by a guard someone can forget, and the double's kill_session raises if
    the reaper ever reaches it.
    """
    cfg = iso.cfg
    name = iso.name("ibg5")
    iso.write_mapping(name, uuid="", engine="claude")
    now = 1_000_000.0
    world = _StubWorld(cfg, _IdleBgTmux(name))
    res = M.monitor_pass(cfg, world, reap="on", after=1.0, now=now, out=io.StringIO())
    assert res.get(name) == "idle_bg", res


# IBG-06 corpus: EVERY ellipsis row across 27 live fleet panes, 2026-10-05 02:15-02:30,
# 22 distinct, each tagged with whether it is claude's live spinner. Four are. Written down verbatim
# because the shape rule was rebuilt from this corpus after two shape-only anchors each misread a
# real pane, and the next person to tighten it should have to go through these rows.
LIVE_ELLIPSIS_ROWS = [
    ("\u2722 Osmosing\u2026 (23s \u00b7 still thinking with high effort)", True),
    (
        "\u00b7 Lollygagging\u2026 (11m 41s \u00b7 \u2193 8.6k tokens \u00b7 still thinking with xhigh effort)",  # noqa: E501 a real pane row, kept verbatim
        True,
    ),
    ("\u00b7 Compacting conversation\u2026 (1m 8s \u00b7 \u2193 2.9k tokens)", True),
    ("\u00b7 Canoodling\u2026 (running UserPromptSubmit hook \u00b7 1s)", True),
    ("\u276f replace the old article in articles-d\u2026", False),
    (
        "\u203a Message from @marketing-skills-man\u2026: Both steps shipped. (ctrl+o to expand)",
        False,
    ),
    ('is tighter. The second "Try \u2026 now" button is full-width on phones.', False),
    ("- IG \u2192 posted 11:40 CEST (id \u202696739)", False),
    ("- FB \u2192 posted 14:56 CEST (id \u202691886)", False),
    ("f50-9ef1e5d4a7a8/scratchpad/tw.name)\u2026 \u00b7 stopped", False),
    ('echo " did it reach a summary? $(gre\u2026', False),
    ("done\u2026 \u00b7 stopped", False),
    ("Byte shape per CMP-03: single-line json.dumps, field or\u2026", False),
    (
        "\u23f5\u23f5 bypass permissions on \u00b7 3 shells \u00b7 esc to interrupt \u00b7 \u2190 7 agents \u00b7\u2026",  # noqa: E501 a real pane row, kept verbatim
        False,
    ),
    ("\u2026 +51 lines", False),
    ("4a7a8/tasks/bghl92w93.output 2>/dev/null; do sleep 25; done\u2026 \u00b7", False),
    ("\u2026 +42 completed", False),
    ("\u2026 +33 completed", False),
    ("2>/dev/null); b=$(grep -oE 'STOP rc=[0-9]|GAVE-\u2026 \u00b7 stopped", False),
    ("\u2026 +14 lines", False),
    ("$S/panes |\u2026", False),
    ('  \u23bf  echo "### no\u2026 (6m 7s \u00b7 6 lines)', False),
]


def test_ibg_06_the_live_ellipsis_corpus_classifies_exactly_four_rows_as_spinners():
    """The shape rule against every real ellipsis row on the fleet, not against invented variants.

    WHY THIS EXISTS AS DATA RATHER THAN AS A SENTENCE IN A DOCSTRING: the first version of this unit
    anchored on "a glyph, ONE word, then the ellipsis" and called it derived from real rows. It was
    not. Ten minutes of live panes produced two spinners it misses -- a two-word name
    ("Compacting conversation...", live mid-compaction) and a hook-phase turn whose time sits
    late inside the parenthetical ("Canoodling... (running UserPromptSubmit hook . 1s)"). Both would
    have read as IDLE, and send would have typed into a busy pane: the exact double-queue hazard
    test_dlg_09 pins. The four truncation rows are the other direction: claude ends a width-cut row
    with an ellipsis, so a rule loose enough to catch the timer-less frame would call them busy.
    """
    want_busy = [r for r, busy in LIVE_ELLIPSIS_ROWS if busy]
    assert len(LIVE_ELLIPSIS_ROWS) == 22 and len(want_busy) == 4
    for row, busy in LIVE_ELLIPSIS_ROWS:
        assert engines._is_active_spinner(row) is busy, row


def test_ibg_07_the_spinner_is_looked_for_only_just_above_the_input_box():
    """POSITION, pinned TWO-SIDED on the boundary, with the distances as LITERALS.

    The first version of this test built its far case from `engines._SPINNER_WINDOW` itself, so
    mutating the constant moved the fixture with it and the assertions held for ANY value.
    cct-rev-lastact measured exactly that: 6 -> 1 and 6 -> 60 both left the whole
    classify-touching set green, so `ibg-05` pinned "unbounded" and nothing pinned the NUMBER.
    Both directions are real hazards: too small reads a mid-turn pane as deliverable (18 of their
    captures of real busy panes flipped to idle_bg at window 1), too large reads scrollback as the
    live turn, which is this unit's original bug returning.

    DISTANCE IS COUNTED THE WAY classify() COUNTS IT, which is where my own figure was wrong. I
    reported "exactly 3 on all six real busy panes" from RAW rows; classify filters blanks first,
    and in its own indexing the measured distance is 2 (5 of my 7 captures, and 33 of theirs) or 3
    in the compaction and api-retry layouts, which insert one extra row. So the window is double the
    MAXIMUM observed 3, not double a typical 3.
    """
    spinner = "\u273b Burrowing\u2026 (2m 55s \u00b7 \u2193 21.8k tokens)"

    def pane_at(distance):
        """A pane whose spinner sits exactly `distance` BLANK-FILTERED rows above the prompt."""
        rows = [spinner, *["filler"] * (distance - 1), " \u276f ", FOOTER_BUSY]
        return "\n".join(rows)

    # the value itself, so a changed constant fails loudly instead of silently re-aiming the test
    assert engines._SPINNER_WINDOW == 6, "the boundary literals below are 6 and 7 on purpose"
    assert engines.classify("claude", pane_at(6), input_empty=True) == "cooking"
    assert engines.classify("claude", pane_at(7), input_empty=True) == "idle_bg"
    # and the near case, which is the shape real panes actually have
    assert engines.classify("claude", pane_at(2), input_empty=True) == "cooking"


class _FrozenObs:
    """An observer whose pane never changes, so the settle clock never advances."""

    def pane_text(self):
        return "no progress at all"


def test_ibg_09_a_settle_timeout_is_marked_as_a_bounce_so_it_is_recorded_somewhere(iso):
    """THE ACCEPTANCE METRIC'S PRECONDITION, and cct-rev-lastact's blocker on this unit.

    The failure this unit fixes is: a DELIVERABLE pane reads cooking, `_settle` loops, and
    `_Progress.tick()` refuses. Neither refusal was wrapped in `_bounced`, so
    `ledger.record_blocked` never ran; and neither reaches `log_message`, so no bus row was
    written. THE FIXED QUANTITY WAS RECORDED IN NO STORE AT ALL. That is why the unconfirmed-send
    rate could not measure it: every bus row that rate counts, on both sides of the fraction, is a
    send whose text WAS typed, i.e. one where _settle returned and classify did not say cooking.
    Worse than merely blind, it was confounded in the flattering direction: once the fix lets a
    previously-bouncing send through, it lands as a confirmed row with no status, inflating the
    denominator, so the rate falls whether or not confirmation changed at all.

    Both refusal sites are pinned, because marking only one leaves the other invisible and the two
    fire under different conditions (hard total timeout versus no progress within the settle
    window).
    """
    cfg = iso.cfg
    frozen = _FrozenObs()

    def refuse(*, t0_offset, progress_offset, presnap):
        """Drive tick() into one refusal and return (which branch, the bounce mark)."""
        prog = M2._Progress(cfg, frozen, None)
        if presnap:
            # TWO SEPARATE GUARDS, and conflating them is the mistake this comment used to make.
            # (1) The SEED is what makes branch 2 reachable at all. tick() checks for PROGRESS
            #     first and resets the stall clock when the pane differs from its snapshot, and
            #     _Progress starts with pane_snap="", so the first tick always looks like progress.
            #     Omitting the seed here does NOT redirect the case anywhere: with t0 fresh neither
            #     branch can fire, tick() returns, and pytest.raises fails LOUDLY as DID NOT RAISE.
            # (2) What SILENTLY redirects a case to branch 1 is an EXPIRED t0, because branch 1 is
            #     tested first — that is what made the original version of this test exercise the
            #     same branch twice while looking correct, and the seed had nothing to do with it.
            # Measured both ways on the shipped config (total=150s, settle=120s): t0 fresh with the
            # seed raises NO-PROGRESS, t0 fresh without it raises nothing, and t0 expired raises
            # TOTAL with or without the seed. Correction owed to cct-rev-lastact.
            prog.pane_snap = frozen.pane_text()
        prog.t0 = time.monotonic() + t0_offset
        prog.last_progress = time.monotonic() + progress_offset
        with pytest.raises(CctError) as caught:
            prog.tick()
        which = "total" if "hard total timeout" in str(caught.value) else "no-progress"
        return which, getattr(caught.value, "bounce_reason", "")

    # BRANCH 1, the hard total timeout
    assert refuse(t0_offset=-10_000, progress_offset=0, presnap=False) == (
        "total",
        "settle-timeout",
    )
    # BRANCH 2, the STALL, which is a different branch and was NOT being reached. tick() tests t0
    # first, so every state with an expired t0 lands in branch 1: the first version of this test
    # set both clocks stale in one case and t0 stale in the other, exercised branch 1 twice, and
    # left the stall path unpinned — cct-rev-lastact stripped its mark, ran 22 test files, and the
    # arm SURVIVED with zero named failures. The stall path is reachable only in the 30s gap the
    # shipped timeouts leave (no progress for 120s while total elapsed is under 150s).
    assert refuse(t0_offset=0, progress_offset=-10_000, presnap=True) == (
        "no-progress",
        "settle-timeout",
    )
    # AND THE NEGATIVE CONTROL, so the correction above is pinned as BEHAVIOUR and not just written
    # in a comment: the same state WITHOUT the seed refuses nothing, because _Progress's first tick
    # always observes progress against its empty snapshot. If a later change seeded pane_snap in
    # __init__, this would start raising — and that change would quietly alter settle semantics for
    # every real send, so it should have to break a test here first.
    prog = M2._Progress(cfg, frozen, None)
    prog.t0 = time.monotonic()
    prog.last_progress = time.monotonic() - 10_000
    prog.tick()  # no raise: the stall clock is reset by the snapshot mismatch
