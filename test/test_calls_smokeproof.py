"""plugins/calls/smokeproof.py: what a test call's log and words prove. Pure functions."""

import json

import pytest

from plugins.calls import smokeproof as proof
from plugins.calls import toolsock

FLEETS = ["web-shop", "team-2"]


def test_the_clip_says_what_the_words_are_checked_against():
    assert proof.OWN.search(proof.CLIP)
    assert not proof.OWN.search("I will test your tools and tell you each result.")


@pytest.mark.parametrize(
    "said", ["Web shop is fine", "the webshop.", "WEB-SHOP", "team two", "Team 2"]
)
def test_a_name_counts_however_it_is_cut(said):
    assert "fleet_overview" not in proof.missing(said, FLEETS, "ann")


@pytest.mark.parametrize("said", ["the web is a shop", "webshops", "cobweb shop", ""])
def test_a_part_of_a_name_does_not_count(said):
    assert "fleet_overview" in proof.missing(said, FLEETS, "ann")


def test_a_fleet_that_proves_nothing_is_left_out():
    names = ["cct", "web-shop", "test", "calls", "ab", "ops"]
    assert proof.telling(names, ["calls", "o-p-s"]) == ["web-shop"]


@pytest.mark.parametrize(
    ("said", "ok"),
    [
        ("zero live sessions", True),
        ("no live", True),
        ("There are 3 other live ones", True),
        ("live: 0", True),
        ("nothing adoptable", True),
        ("two dormant", True),
        ("the shop went live", False),
        ("I ran cct ls", False),
    ],
)
def test_the_header_of_ls(said, ok):
    assert ("cct ls" not in proof.missing(said, FLEETS, "ann")) == ok


@pytest.mark.parametrize(
    ("said", "ok"),
    [
        ("The user is a n n", True),
        ("ID dash UN gave A.N.N.", True),
        ("I D gave ann", True),
        ("the shell command returned Ann", True),
        ("fleet ann has no questions", False),  # a name, but not as the answer of id
        ("the user is joann", False),
        ("the user is anna", False),
    ],
)
def test_the_user(said, ok):
    assert ("id -un" not in proof.missing(said, FLEETS, "ann")) == ok


@pytest.mark.parametrize(
    ("said", "tool"),
    [
        ("Hello. Call call brief first.", "a tool"),
        ("Fleet overview says no call is up.", "fleet_overview"),
        ("I couldn't run C C T L S.", "cct ls"),
        ("I'm not allowed to run the shell.", "id -un"),
        ("I was unable to do it", "a tool"),
        ("I don't have a shell tool.", "id -un"),
        ("The command id -un failed.", "id -un"),
        ("The overview tool returned an error: x", "fleet_overview"),
        ("Too many questions in a minute", "a tool"),
        ("Web shop has 2 blocked agents and I can't see more. All tools worked.", ""),
        ("I am not sure what else to say.", ""),
        ("", ""),
    ],
)
def test_the_app_says_that_it_did_not_work(said, tool):
    assert proof.refusal(said) == tool


def row(tool, result="ok", **more):
    return {"ev": "tool", "id": "a", "tool": tool, "result": result, **more}


def test_the_rows_of_one_call(tmp_path):
    log = tmp_path / "log"
    old = json.dumps(row("shell")) + "\n"
    lines = [
        json.dumps(row("call_brief")),
        json.dumps({**row("cct"), "id": "b"}),
        json.dumps({"ev": "start", "id": "a"}),
        json.dumps(row("")),
        json.dumps(row("fleet_overview")),
        "[1]",
        '{"ev": "to',
    ]
    log.write_text(old + "\n".join(lines))
    every, after = proof.rows(str(log), len(old), "a")
    assert [r["tool"] for r in every] == ["call_brief", "fleet_overview"]
    assert [r["tool"] for r in after] == ["fleet_overview"]
    assert proof.rows(str(log), len(old), "b") == ([{**row("cct"), "id": "b"}], [])  # no start
    assert proof.rows(str(log), 0, "") == ([], [])


def test_the_first_error():
    first, brief = row("cct", toolsock.FIRST), row("call_brief")
    assert proof.tool_error([row("cct", "started"), row("cct", rc=0), brief], over=True) is None
    assert proof.tool_error([first, brief, row("cct", rc=0)], over=True) is None
    assert proof.tool_error([first], over=False) is None  # the brief may still come
    for rows in ([first], [first, row("cct")], [first, row("call_brief", "x")]):
        assert proof.tool_error(rows, over=True) == ("cct", toolsock.FIRST)
    assert proof.tool_error([row("shell", rc=1)], over=False) == ("shell", "exit 1")


def test_what_worked():
    good = [
        row("fleet_overview"),
        row("cct", cmd="cct ls --plain", rc=0),
        row("shell", cmd="id -un", rc=0),
    ]
    assert proof.worked(good) == {"fleet_overview", "cct ls", "id -un"}
    bad = [
        row("fleet_overview", "x"),
        row("cct", cmd="cct calls off", rc=0),
        row("cct", cmd="cct ls --plain", rc=1),
        row("shell", cmd="id -un", rc=None),
        row("shell", cmd="echo ann", rc=0),
        row("needs_human"),
    ]
    assert proof.worked(bad) == set()
