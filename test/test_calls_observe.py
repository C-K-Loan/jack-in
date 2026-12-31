"""plugins/calls/observe.py: one word per pane, inside a time budget, and nothing else gets out."""

import copy
import threading
import types

import pytest

from cct import framed, monitor
from cct.config import Config
from cct.tmuxctl import Tmux
from plugins.calls import observe


@pytest.fixture
def cfg(tmp_path):
    return Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_TMUX_SOCKET": "cct-test-calls-observe-no-server",
        }
    )


@pytest.fixture
def tmux(monkeypatch):
    """A tmux that only notes which frames were asked together."""
    seen = types.SimpleNamespace(groups=[])
    monkeypatch.setattr(Tmux, "frames", lambda _self, names: seen.groups.append(list(names)) or {})
    return seen


@pytest.mark.parametrize(
    ("word", "want"),
    [
        ("cooking", "working"),
        ("idle_bg", "idle"),
        ("input_busy", "idle"),
        ("wedged", "blocked"),
        ("needs_login", "blocked"),
        ("dead-pane", "gone"),
        ("dormant", "unknown"),
        ("a new word", "unknown"),
    ],
)
def test_a_call_hears_one_of_five_words(cfg, tmux, monkeypatch, word, want):
    monkeypatch.setattr(monitor, "classify", lambda _cfg, _world, _name: word)
    assert observe.states(cfg, ["a"]) == {"a": want}
    assert set(observe.WORDS.values()) == {"working", "idle", "blocked", "gone"}


def test_the_panes_are_read_in_order_and_in_groups(cfg, tmux, monkeypatch):
    names, read = [f"a{n}" for n in range(observe.GROUP + 1)], []
    monkeypatch.setattr(monitor, "classify", lambda _cfg, _world, n: read.append(n) or "idle")
    assert set(observe.states(cfg, names)) == set(names) == set(read)
    assert (read, tmux.groups) == (names, [names[:-1], names[-1:]])
    tmux.groups.clear()
    assert observe.states(cfg, []) == {} and tmux.groups == []


def test_an_unreadable_pane_is_unknown_and_its_error_goes_nowhere(cfg, tmux, monkeypatch, capfd):
    def classify(_cfg, _world, name):
        if name == "bad":
            raise RuntimeError("words of the pane")
        return "idle"

    monkeypatch.setattr(monitor, "classify", classify)
    assert observe.states(cfg, ["bad", "good"]) == {"bad": "unknown", "good": "idle"}
    assert capfd.readouterr() == ("", "")


def test_a_batch_that_fails_is_read_pane_by_pane_and_says_nothing(cfg, monkeypatch, capfd):
    def frames(_self, names):
        raise RuntimeError(f"words of the pane of {names}")

    monkeypatch.setattr(Tmux, "frames", frames)
    monkeypatch.setattr(monitor, "classify", lambda _cfg, _world, _name: "idle")
    names = [f"a{n}" for n in range(observe.GROUP + 1)]
    assert observe.states(cfg, names) == dict.fromkeys(names, "idle")

    def no_view(_world):
        raise RuntimeError("words")

    monkeypatch.setattr(framed, "framed_world", no_view)
    assert observe.states(cfg, names) == dict.fromkeys(names, "idle")
    assert capfd.readouterr() == ("", "")


def test_a_world_without_frames_is_read_pane_by_pane(cfg, tmux, monkeypatch):
    monkeypatch.setattr(framed, "framed_world", copy.copy)
    monkeypatch.setattr(monitor, "classify", lambda _cfg, _world, _name: "idle")
    assert (observe.states(cfg, ["a"]), tmux.groups) == ({"a": "idle"}, [])


def test_a_pane_that_hangs_costs_the_budget_and_no_more(cfg, tmux, monkeypatch):
    hangs, done = threading.Event(), []

    def classify(_cfg, _world, name):
        if name == "stuck":
            hangs.wait(30)
        done.append(name)
        return "idle"

    monkeypatch.setattr(monitor, "classify", classify)
    got = observe.states(cfg, ["first", "stuck", "never"], budget_s=0.5)
    assert got == {"first": "idle"}
    (reader,) = [t for t in threading.enumerate() if t.name == "calls-observe"]
    assert reader.daemon  # it does not keep the command alive
    hangs.set()
    reader.join(30)
    assert done == ["first", "stuck"]  # after the time is up nothing new starts
    assert got == {"first": "idle"}  # and an answer that is out does not change


def test_no_group_starts_after_the_time_is_up(cfg, tmux, monkeypatch):
    monkeypatch.setattr(monitor, "classify", lambda _cfg, _world, _name: "idle")
    assert observe.states(cfg, ["a"], budget_s=0) == {} and tmux.groups == []
