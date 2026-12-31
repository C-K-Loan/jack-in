# ruff: noqa: E501  (pinned pane layouts are one line each on purpose)
"""P5 property tests: pane classification (`cct/engines.py`), built from pane ROWS with an oracle per row kind.

A pane is assembled from the row kinds the engines really paint (history, spinner, prompt, status footer,
compaction row, dialog; for codex: turn row, queued block, wrapped rows) and the verdict is compared with
what the DOCUMENTED rules say for that layout. Error wordings (login / cap / rate) are position-independent
on purpose, so the history here never holds one of the listed wordings (K2 below keeps that contract).

  K1  classify never raises and answers a known state, for any text and engine
  K2  only the listed wordings block an idle pane (API errors of other kinds, network failures, words that
      merely look like the markers do not)
  K3  case, trailing blanks and CRLF in the history do not change the verdict
  K4  text on the prompt row is never `idle`
  C1  claude layout vs oracle: footer with and without the busy marker, spinner distance and shape,
      compaction row, dialog at the bottom vs quoted above the prompt
  C2  codex layout vs oracle: the turn row is looked for in the first 6 NON-indented rows above the prompt
  C3  the composer reads (`input_is_empty`, `input_line_text`) stop at the box boundary, not before it
  C4  the codex queued block: only indented `↳` rows count, an old row never vouches for a new payload
  C5  `--effort` is refused by engines that cannot honour it; codex options precede the `resume` subcommand
"""

import os

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import engines
from cct.config import Config
from cct.errors import CctError

STATES = {
    "needs_login",
    "cooking",
    "usage_capped",
    "rate_limited",
    "blocked",
    "input_busy",
    "idle",
    "idle_bg",
    "booting",
}
BLOCKING = (
    "please run /login",
    "invalid authentication credentials",
    "usage limit reached",
    "approaching usage limit",
    "temporarily limiting requests",
    "rate limited",
    "api error: overloaded",
    "api error: 429",
    "api error: 529",
)
WORD = st.sampled_from(
    [
        "API Error:",
        "api error",
        "Connection lost mid-response.",
        "Resend your message to try again.",
        "connection error",
        "unable to connect",
        "ECONNRESET",
        "ETIMEDOUT",
        "socket hang up",
        "fetch failed",
        "network error",
        "500",
        "502",
        "timeout",
        "Internal server error",
        "rate",
        "limited",
        "limit",
        "usage",
        "login",
        "overloaded",
        "429",
        "529",
        "requests",
        "temporarily",
        "the reply mentions a rate limit policy",
        "∷",
        "⎿",
        "●",
        "error",
        ":",
        "retrying in 3s",
        "request timed out",
        "credentials",
        "approaching",
        "reached",
        "please run",
        "/model",
        "ok",
    ]
)
NOISE = (
    st.lists(st.lists(WORD, min_size=1, max_size=5).map(" ".join), min_size=1, max_size=4)
    .map("\n".join)
    .filter(lambda t: not any(m in t.lower() for m in BLOCKING))
)
IDLE = " ❯ \n"


@settings(max_examples=3)
@given(st.text(max_size=200), st.sampled_from(["claude", "codex", None, "nope"]))
@example("API Error:", "claude")
def test_k1_classify_is_total(text, eng):
    assert engines.classify(eng, text) in STATES


@settings(max_examples=5)
@given(NOISE)
@example("API Error:")  # #735: the bare word once read as rate_limited
@example("Connection lost mid-response.\nResend your message to try again.")
def test_k2_only_the_listed_wordings_block_an_idle_pane(noise):
    got = engines.classify("claude", noise + "\n" + IDLE)
    assert got == "idle", (got, noise)


@settings(max_examples=3)
@given(NOISE, st.sampled_from(["upper", "trail", "crlf"]))
def test_k3_decoration_does_not_change_the_verdict(noise, how):
    base = engines.classify("claude", noise + "\n" + IDLE)
    t = {
        "upper": noise.upper(),
        "trail": noise.replace("\n", "   \n"),
        "crlf": noise.replace("\n", "\r\n"),
    }[how]
    assert engines.classify("claude", t + "\n" + IDLE) == base, (how, noise)


@settings(max_examples=3)
@given(NOISE, st.text(st.characters(min_codepoint=33, max_codepoint=126), min_size=1, max_size=12))
def test_k4_text_on_the_prompt_row_is_never_idle(noise, typed):
    got = engines.classify("claude", noise + "\n ❯ " + typed + "\n")
    assert got != "idle", (got, typed)


# ---------------------------------------------------------------------------------------------
# C1: claude layouts
# ---------------------------------------------------------------------------------------------
# History rows. NONE starts with a glyph (so none has the spinner SHAPE) except the "done" summary,
# which has the shape and is excluded by its " done " word; several carry an ellipsis on purpose
# (width-truncated tool rows), one QUOTES the busy marker and two quote a dismissed dialog.
HIST_ROW = st.sampled_from(
    [
        "I ran the tests and all of them pass",
        'echo "### no… (6m 7s · 6 lines)',
        "ls $S/panes |…",
        "Ran 3 commands… (see the log)",
        "the footer says esc to interrupt while a turn runs",
        "  ❯ 1. Yes",
        "Esc to cancel · Enter to confirm",
        "✻ Baked… done 10:02",
        "● Read(cct/engines.py)",
        "  ⎿  Read 40 lines",
    ]
)
SPINNER = st.builds(
    lambda g, v, t: f"{g} {v}…{t}",
    st.sampled_from(["✻", "✽", "✢", "·", "∗"]),
    st.sampled_from(
        [
            "Perambulating",
            "Compacting conversation",
            "Running UserPromptSubmit hook",
            "Canoodling away",
        ]
    ),
    st.sampled_from(["", " (1m 8s · ↓ 2.9k tokens)", " (running UserPromptSubmit hook · 1s)"]),
)
FOOTERS = {
    "none": None,
    "plain": "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
    "plain_shells": "  ⏵⏵ bypass permissions on · 2 shells",
    "busy": "  ⏵⏵ bypass permissions on · esc to interrupt",
    "busy_shells": "  ⏵⏵ bypass permissions on · 2 shells · esc to interrupt",
}
DIALOGS = {
    "none": [],
    "selected": ["  Do you want to proceed?", " ❯ 1. Yes", "   2. No"],
    "confirm": ["Enter to confirm · Esc to cancel"],
}
COMPACT_ROW = "· Compacting conversation… (1m 8s · ↓ 2.9k tokens)"


def claude_oracle(spin_dist, footer, dialog, compacting):
    """What the documented ladder says about the layout (newest row wins; the footer defers)."""
    if footer == "busy":
        return "cooking"  # a busy footer with no background shell count: the turn is running
    if dialog != "none":
        return "blocked"  # a live dialog at the bottom
    if compacting:
        return "cooking"
    if footer == "busy_shells":
        # background work is named by the footer: only an ACTIVE spinner just above the prompt = a turn
        return (
            "cooking"
            if spin_dist is not None and spin_dist <= engines._SPINNER_WINDOW
            else "idle_bg"
        )
    return "idle"


@st.composite
def claude_pane(draw):
    hist = draw(st.lists(HIST_ROW, max_size=6))
    spin = draw(st.none() | SPINNER)
    dist = draw(st.integers(1, 9))  # rows between the spinner and the prompt (1 = adjacent)
    filler = draw(st.lists(HIST_ROW, min_size=dist - 1, max_size=dist - 1)) if spin else []
    footer = draw(st.sampled_from(sorted(FOOTERS)))
    dialog = draw(st.sampled_from(sorted(DIALOGS)))
    compacting = draw(st.booleans())
    rows = [*hist, *([spin] if spin else []), *filler, " ❯ "]
    if compacting:
        rows.append(COMPACT_ROW)
    rows += DIALOGS[dialog]
    if FOOTERS[footer]:
        rows.append(FOOTERS[footer])
    return "\n".join(rows) + "\n", claude_oracle(dist if spin else None, footer, dialog, compacting)


@given(claude_pane())
# the 23 stored engine defects, as layouts (each is a plain pane, so the gate profile pins them):
@settings(max_examples=25)
@example(
    ("✻ Perambulating…\n ❯ \n  ⏵⏵ bypass permissions on · 2 shells · esc to interrupt\n", "cooking")
)
@example(("done\n ❯ \n  ⏵⏵ bypass permissions on · 2 shells · esc to interrupt\n", "idle_bg"))
@example(
    (
        "a\nb\nc\nd\ne\n✻ Compacting conversation…\n ❯ \n ⏵⏵ x · 2 shells · esc to interrupt\n",
        "cooking",
    )
)
@example(
    (
        "✻ Perambulating…\n1\n2\n3\n4\n5\n6\n ❯ \n  ⏵⏵ bypass permissions on · 2 shells · esc to interrupt\n",
        "idle_bg",
    )
)
@example(("ls |…\n ❯ \n  ⏵⏵ bypass permissions on · 2 shells · esc to interrupt\n", "idle_bg"))
@example(("x\n ❯ \nEnter to confirm · Esc to cancel\n", "blocked"))
@example(("x\n ❯ \n ❯ 1. Yes\n", "blocked"))
@example(("the footer says esc to interrupt\n ❯ \n", "idle"))
def test_c1_claude_layout_matches_the_oracle(case):
    pane, want = case
    assert engines.classify("claude", pane) == want, pane


def test_c1_oracle_compacting_row_without_busy_footer_or_dialog_is_cooking():
    # pins the oracle's compacting branch: the generator may not draw this layout in a run, which made coverage random
    want = claude_oracle(None, "plain", "none", True)
    pane = "\n".join(["done", " ❯ ", COMPACT_ROW, FOOTERS["plain"]]) + "\n"
    assert want == "cooking" and engines.classify("claude", pane) == want, pane


# ---------------------------------------------------------------------------------------------
# C2: codex layouts
# ---------------------------------------------------------------------------------------------
CODEX_TURN = st.sampled_from(
    [
        "◦ Working (39m 39s • esc to interrupt)",
        "• Compacting context (12s • esc to interrupt)",
    ]
)
CODEX_ROW = st.sampled_from(  # column 0, no busy marker
    [
        "• Edited cct/engines.py (+3 -1)",
        "› [from cct-dev] a consumed message",
        "Ran the tests: 12 passed",
        "gpt-6-astra high · ~/Agent/cct",
    ]
)
CODEX_SUB = st.sampled_from(  # indented: subordinate to the row above
    [
        "  └ Tip: use /compact",
        "  ↳ [from cct-lanes-master] wrapped queued text",
        "    more wrapped text",
        "  continuation of the previous row",
    ]
)
QUEUED_HEADER = (
    "Messages to be submitted after next tool call (press esc to interrupt and send now)"
)


def codex_oracle(flags):
    """The turn row must be among the first 6 NON-indented rows above the prompt.

    `flags` = (indented, busy) per row, newest last.
    """
    seen = 0
    for indented, busy in reversed(flags):
        if indented:
            continue
        seen += 1
        if busy:
            return "cooking"
        if seen == engines._SPINNER_WINDOW:
            break
    return "idle"


def test_c2c_the_codex_oracle_walks_six_non_indented_rows():
    row = (False, False)
    assert codex_oracle([(False, True), *[row] * 5]) == "cooking"  # the 6th non-indented row
    assert codex_oracle([(False, True), *[row] * 6]) == "idle"  # the 7th: out of the window
    assert codex_oracle([(False, True), *[(True, False)] * 9, *[row] * 5]) == "cooking"


@st.composite
def codex_pane(draw):
    """Rows above the prompt, newest last; a turn row (or the queued header) may sit anywhere."""
    n = draw(st.integers(0, 9))
    rows, flags = [], []  # flags: (indented, busy)
    for _ in range(n):
        kind = draw(st.sampled_from(["row", "sub", "turn", "header"]))
        if kind == "row":
            rows.append(draw(CODEX_ROW))
            flags.append((False, False))
        elif kind == "sub":
            rows.append(draw(CODEX_SUB))
            flags.append((True, False))
        elif kind == "turn":
            rows.append(draw(CODEX_TURN))
            flags.append((False, True))
        else:
            rows.append(QUEUED_HEADER)
            flags.append((False, True))
    want = codex_oracle(flags)
    return "\n".join([*rows, "› ", ""]), want


@settings(max_examples=25)
@given(codex_pane())
@example(("◦ Working (39m 39s • esc to interrupt)\n  └ Tip: x\n› \n", "cooking"))
@example(
    (
        "◦ Working (39m 39s • esc to interrupt)\n  ↳ [from a] one\n  ↳ [from b] two\n  ↳ [from c] three\n  ↳ [from d] four\n  ↳ [from e] five\n  ↳ [from f] six\n  ↳ [from g] seven\n› \n",
        "cooking",
    )
)
@example(("  ↳ [from a] queued but no turn row\n› \n", "idle"))
@example(("◦ Working (1m • esc to interrupt)\na\nb\nc\nd\ne\nf\n› \n", "idle"))
def test_c2_codex_layout_matches_the_oracle(case):
    pane, want = case
    assert engines.classify("codex", pane) == want, pane


@settings(max_examples=5)
@given(
    st.lists(
        st.sampled_from(
            ["", "  wrapped", "  ↳ [from a] q", "• row", "◦ Working (esc to interrupt)"]
        ),
        max_size=20,
    )
)
@example(["◦ Working (esc to interrupt)", "", "", "", "", "", "", "", "• row"])
def test_c2b_the_turn_window_holds_only_non_blank_non_indented_rows(rows):
    out = engines._turn_window([*rows, "› "], len(rows))
    assert all(r.strip() and not r[:1].isspace() for r in out)
    assert len(out) <= engines._SPINNER_WINDOW


# ---------------------------------------------------------------------------------------------
# C3: the composer region ends at the box boundary
# ---------------------------------------------------------------------------------------------
@settings(max_examples=5)
@given(
    st.lists(st.sampled_from(["   wrapped draft", "  more draft"]), max_size=2),
    st.sampled_from(["╰───────────╯", "└───────────┘", "─────────────"]),
    st.lists(
        st.sampled_from(["some output below the box", "  ⏵⏵ bypass permissions on"]),
        min_size=1,
        max_size=2,
    ),
)
@example([], "╰───────────╯", ["some output below the box"])
@example(["   wrapped draft"], "└───────────┘", ["more output"])
def test_c3_the_composer_stops_at_the_box_boundary(draft, border, below):
    pane = "\n".join([" ❯ ", *draft, border, *below]) + "\n"
    want = " ".join(d.strip() for d in draft)
    assert engines.input_line_text("claude", pane) == want, pane
    start = engines.input_start_col("claude", " ❯ ")
    got = engines.input_is_empty("claude", pane, (start, 0))
    assert got is (not draft), (pane, got)


# ---------------------------------------------------------------------------------------------
# C4: codex's pending block
# ---------------------------------------------------------------------------------------------
@settings(max_examples=5)
@given(st.sampled_from(["› [from a] consumed one", "  › [from a] indented consumed"]))
@example("› [from cct-dev] consumed message text here")
def test_c4_a_consumed_row_is_never_a_queued_row(row):
    assert engines.codex_queued_rows(row) == []
    assert engines.codex_queued_rows("  ↳ [from a] queued") == ["[from a] queued"]


@settings(max_examples=5)
@given(st.text(alphabet="abcdefg ", min_size=13, max_size=40).filter(lambda s: len(s.split()) > 1))
@example("a longer payload that was queued earlier")
def test_c4_an_old_row_does_not_vouch_for_a_new_payload(payload):
    flat = " ".join(payload.split())
    pane = f"  ↳ {flat}\n"
    before = tuple(engines.codex_queued_rows(pane))
    assert engines.codex_holds(pane, payload, before) is False  # it was already pending
    assert engines.codex_holds(pane, payload, ()) is True  # not before: it is ours
    assert engines.codex_holds("  ↳ hi\n", "hi there and some more words", ()) is False  # too short
    assert engines.codex_holds("  ↳ hi\n", "hi", ()) is True  # ... unless it is the whole payload


# ---------------------------------------------------------------------------------------------
# C5: engine argv
# ---------------------------------------------------------------------------------------------
def _cfg(tmp_path):
    return Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})


@settings(max_examples=5)
@pytest.mark.parametrize("name", sorted(engines.ENGINES))
@given(st.sampled_from(["low", "high", "xhigh"]))
@example("high")
def test_c5_effort_is_refused_by_engines_that_cannot_honour_it(tmp_path_factory, name, effort):
    eng = engines.ENGINES[name]
    cfg = _cfg(tmp_path_factory.mktemp("c5"))
    if eng.supports_effort:
        return
    for call in (eng.launch_argv, eng.resume_argv):
        with pytest.raises(CctError, match="--effort is not supported"):
            call(cfg, effort=effort, session_id="s")


@settings(max_examples=5)
@given(
    st.sampled_from(["", "gpt-6-astra"]),
    st.sampled_from(["", "high"]),
    st.booleans(),
    st.sampled_from(["", "sid-1"]),
)
@example("gpt-6-astra", "high", True, "sid-1")
@example("m", "e", False, "")
def test_c5b_codex_options_precede_the_resume_subcommand(
    tmp_path_factory, model, effort, yolo, sid
):
    cfg = _cfg(tmp_path_factory.mktemp("c5b"))
    argv = engines.ENGINES["codex"].resume_argv(
        cfg, model=model, session_id=sid, yolo=yolo, effort=effort
    )
    assert argv is not None
    i = argv.index("resume")
    assert argv[i:] == ["resume", sid or "--last"], (
        argv
    )  # nothing after the subcommand but its target
    if model:
        assert argv[argv.index("-m") + 1] == model and argv.index("-m") < i
    if effort:
        assert f"model_reasoning_effort={effort}" in argv[:i]


# ---------------------------------------------------------------------------------------------
# depth: the same layouts at 2,000 examples under the deep profile (weekly:
# `CCT_PROP_PROFILE=deep pytest test/test_prop_classify.py -k depth`); 3 examples in the gate
# ---------------------------------------------------------------------------------------------
DEPTH = 2000 if os.environ.get("CCT_PROP_PROFILE") == "deep" else 3


@pytest.mark.parametrize("which", ["claude", "codex", "wordings"])
def test_depth_the_layouts_and_the_wordings_at_depth(which):
    strat, body = {
        "claude": (claude_pane(), test_c1_claude_layout_matches_the_oracle),
        "codex": (codex_pane(), test_c2_codex_layout_matches_the_oracle),
        "wordings": (NOISE, test_k2_only_the_listed_wordings_block_an_idle_pane),
    }[which]
    settings(max_examples=DEPTH, derandomize=DEPTH == 3, database=None, deadline=None)(
        given(strat)(lambda case: body.hypothesis.inner_test(case))  # noqa: PLW0108
    )()
