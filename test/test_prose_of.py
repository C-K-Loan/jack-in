"""dash/prose.py: the prose of the assistant block in progress, from SYNTHETIC screens.

Made-up text in the shapes of claude and codex panes. Tool rows, results, diffs and boxes
never come out.
"""

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "dash_prose", Path(__file__).resolve().parents[1] / "dash" / "prose.py"
)
prose = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prose)

RULE = "\u2500" * 40
SPIN = "\u273b Unraveling\u2026 (12s \u00b7 \u2193 1.2k tokens)"


def claude(*block, after=(SPIN,)):
    return "\n".join(
        [*block, "", *after, RULE, "\u276f ", RULE, "  \u23f5\u23f5 bypass permissions on"]
    )


def codex(*block, after=("\u25e6 Working (3s \u2022 esc to interrupt)",)):
    return "\n".join(
        [
            *block,
            "",
            *after,
            "\u203a Ask Codex to do anything",
            "",
            "  gpt-5 medium \u00b7 /tmp/x",
            "  \u2190 for agents \u00b7 ? for shortcuts",
        ]
    )


def is_spinner(row):
    return row.startswith(("\u273b", "\u25e6")) or "esc to interrupt)" in row


def of(text, engine="claude"):
    return prose.prose_of(text, engine, "\u276f" if engine == "claude" else "\u203a", is_spinner)


def test_claude_prose_block_keeps_paragraphs_and_lists():
    got = of(
        claude(
            "\u25cf Bash(cat notes)",
            "  \u23bf  SECRET ROW",
            "",
            "\u25cf The result:",
            "",
            "  - one",
            "  - two",
        )
    )
    assert got == "The result:\n\n- one\n- two"


def test_codex_prose_block():
    assert (
        of(
            codex(
                "\u2022 Ran cat notes",
                "  \u2514 SECRET ROW",
                "",
                "\u2022 All three pass.",
                "  Done.",
            ),
            "codex",
        )
        == "All three pass.\nDone."
    )


@pytest.mark.parametrize(
    "head",
    [
        "Bash(cat notes)",
        'Web Search("x")',
        "mcp__cct__send(x)",
        'cct - peek (MCP)(name: "x")',
        "Read 2 files (ctrl+o to expand)",
        "Searched for 3 patterns",
        'Agent "look" completed',
        "Reading a file\u2026",
    ],
)
def test_a_claude_tool_block_gives_nothing(head):
    assert of(claude("\u25cf earlier words", "", "\u25cf " + head, "  SECRET ROW")) == ""


@pytest.mark.parametrize(
    "head",
    [
        "Ran cat notes",
        "Explored",
        "Updated Plan",
        "Edited notes.py (+1 -1)",
        "Edited 2 files",
        "Called cct.peek({})",
    ],
)
def test_a_codex_tool_block_gives_nothing(head):
    assert (
        of(codex("\u2022 earlier words", "", "\u2022 " + head, "    12 +SECRET ROW"), "codex") == ""
    )


def test_a_result_row_makes_the_block_a_tool_block_whatever_its_header_says():
    assert of(claude("\u25cf Update Todos", "  \u23bf  SECRET ROW")) == ""
    assert of(codex("\u2022 Something new", "  \u2514 SECRET ROW"), "codex") == ""


@pytest.mark.parametrize(
    ("engine", "screen", "mark"), [("codex", codex, "\u2022 "), ("claude", claude, "\u25cf ")]
)
def test_a_diff_under_a_wrapped_header_gives_nothing(engine, screen, mark):
    assert (
        of(
            screen(
                mark + "Edited very/long/path/to/some/name.py",
                "  (+1 -2)",
                "    1 -SECRET OLD",
                "    1 +SECRET NEW",
            ),
            engine,
        )
        == ""
    )


def test_prose_with_a_parenthesis_is_still_prose():
    assert of(claude("\u25cf It works (mostly).")) == "It works (mostly)."


def test_box_rows_are_dropped_and_no_marker_means_nothing():
    got = of(
        claude(
            "\u25cf Table:",
            "  \u250c\u2500\u2500\u2510",
            "  \u2502 SECRET \u2502",
            "  \u2514\u2500\u2500\u2518",
            "  end",
        )
    )
    assert got == "Table:\nend"
    assert of(claude("  only indented rows")) == ""
    assert of("") == ""


def test_the_spinner_is_not_a_block():
    assert (
        of(codex("\u2022 Words.", after=("\u2022 Working (3s \u2022 esc to interrupt)",)), "codex")
        == "Words."
    )


def test_a_block_before_a_newer_message_is_an_earlier_turn():
    assert of(claude("\u25cf old answer", after=("\u276f next question", SPIN))) == ""


def test_a_wrapped_line_is_joined_and_others_are_not():
    long = "word " * 14 + "and"
    assert (
        of(claude("\u25cf " + long, "  then more", "  Capital stays."))
        == long + " then more\nCapital stays."
    )
    assert of(claude("\u25cf short", "  lower")) == "short\nlower"


def test_rules_exist_only_for_claude_and_codex():
    assert [prose.has_rules(e) for e in ("claude", "codex", "gemini", "")] == [
        True,
        True,
        False,
        False,
    ]
