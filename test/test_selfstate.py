"""The stale mark of an agent's own status word: display only, never a second classifier."""

from __future__ import annotations

import ast
import time
from pathlib import Path

import pytest

from cct import fleet, selfstate
from plugins.calls import tools

REPO = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0


def _stamp(minutes_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - minutes_ago * 60))


@pytest.mark.parametrize(
    ("state", "word", "ago", "want"),
    [
        ("blocked", "working", 0, "pane"),
        ("blocked", "blocked", 0, ""),  # the pane confirms it, whatever the activity says
        ("blocked", "idle", 240, ""),  # nothing happened since it spoke
        ("blocked", "idle", 0, "activity"),
        ("blocked", None, 0, "activity"),
        ("blocked", None, None, ""),  # no live data: the self-report as it is
        ("blocked", None, 235, ""),  # within the minutes its last words may take
        ("idle", "working", None, "pane"),
        ("done", None, 1, "activity"),
        ("waiting", "idle", 100, "activity"),
        ("working", "idle", 0, ""),
        ("working", "working", 0, ""),
        ("mystery", "working", 0, ""),
    ],
)
def test_sst_contradicted_not_old(state, word, ago, want):
    assert selfstate.stale_by(state, _stamp(240), word, ago, NOW) == want


@pytest.mark.parametrize(("minutes", "want"), [(1, ""), (3, "pane")])
def test_sst_a_pane_still_working_right_after_the_stamp_says_nothing(minutes, want):
    assert selfstate.stale_by("blocked", _stamp(minutes), "working", 0, NOW) == want


@pytest.mark.parametrize("stamp", ["", None, "yesterday", "2999-01-01T00:00:00Z"])
def test_sst_no_bad_or_future_stamp_is_never_stale(stamp):
    assert selfstate.stale_by("blocked", stamp, "working", 0, NOW) == ""


@pytest.mark.parametrize(
    ("minutes", "by", "want"),
    [
        (240, "pane", "said blocked 4 h ago (stale)"),
        (12, "activity", "said blocked 12 min ago, active since"),
        (3 * 1440, "activity", "said blocked 3 d ago, active since"),
    ],
)
def test_sst_the_words_say_no_more_than_is_known(minutes, by, want):
    assert selfstate.said("Blocked", _stamp(minutes), by, NOW) == want


def test_sst_nothing_decides_by_the_mark():
    """Only the three places that show it may name the mark; a reader that decides may not."""
    shows = {"cct/fleet.py", "plugins/calls/tools.py", "cct/selfstate.py", "dash/app.py"}
    named = set()
    for top in ("cct", "plugins", "dash", "scripts"):
        for p in (REPO / top).rglob("*.py"):
            rel = p.relative_to(REPO).as_posix()
            if "/tests/" in rel:
                continue
            tree = ast.parse(p.read_text(encoding="utf-8"))
            words = {
                n.value
                for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            }
            if any(w.startswith("status_stale") for w in words if len(w) < 40):
                named.add(rel)
    assert named <= shows


# ---- what `ls --json` and `who --json` carry
def _old(state="blocked"):
    return {"state": state, "updated_at": "2026-01-01T00:00:00Z"}


@pytest.mark.parametrize(
    ("private", "idle", "want"), [(False, 1, "activity"), (True, 1, None), (False, None, None)]
)
def test_sst_ls_marks_a_word_behind_the_activity(monkeypatch, private, idle, want):
    now = time.time()
    monkeypatch.setattr(fleet.privacy, "row_hidden", lambda *_a: private)
    monkeypatch.setattr(fleet.mapping_mod, "load_listing", lambda *_a: {})
    monkeypatch.setattr(fleet.transcripts, "locate", lambda *_a: "t" if idle else None)
    monkeypatch.setattr(fleet.transcripts, "last_activity_epoch", lambda _p: now - 60)
    got = fleet._stale_fields(None, "a", _old(), None)
    assert got.get("status_stale_by") == want
    assert got == ({"status_stale": True, "status_stale_by": want} if want else {})


def test_sst_no_word_no_mark():
    assert fleet._stale_fields(None, "a", {}, None) == {}


def test_sst_a_calls_agent_status_says_what_the_pane_contradicts():
    said = tools._stale(_old(), "working", None)
    assert said["status_stale_by"] == "pane" and said["said"].startswith("said blocked ")
    assert said["said"].endswith("ago (stale)")
    assert tools._stale(_old(), "blocked", 0) == {}
