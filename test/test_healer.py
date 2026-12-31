"""HEAL: `cct monitor --heal-dry` logs what a healer WOULD fix and changes nothing."""

from __future__ import annotations

import io
import json
import os
import types

import pytest

from cct import apierr, autoresume, healer, monitor, wedge
from cct.config import Config

IDLE = "work done\n\n❯ \n"
RENAME = "work done\n\n❯ /rename my-agent\n"
DIALOG = "Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"


class Tmux:
    def __init__(self, panes, attached=()):
        self.panes, self.attached, self.keys = panes, set(attached), []

    def list_session_names(self):
        return list(self.panes)

    def capture_pane(self, name, scrollback=None):
        return self.panes[name]

    def has_human_client(self, name):
        return name in self.attached

    def _no_send(self, *a, **k):
        raise AssertionError("heal-dry must not send")

    send_literal = send_enter = _no_send


@pytest.fixture
def rig(tmp_path, monkeypatch):
    cfg = Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )
    states, dead = {}, set()
    monkeypatch.setattr(
        monitor,
        "classify_with_pane",
        lambda c, w, n: (states.get(n, "idle"), w.tmux.panes[n] if n not in dead else None),
    )
    monkeypatch.setattr(monitor, "engine_of", lambda c, n: "claude")
    monkeypatch.setattr(wedge, "detect", lambda *a, **k: {})
    monkeypatch.setattr(apierr, "from_transcript", lambda c, n: (True, "", ""))
    monkeypatch.setattr(autoresume, "is_resume_picker", lambda pane: "Resume" in pane)

    def world(panes, attached=()):
        return types.SimpleNamespace(tmux=Tmux(panes, attached))

    return types.SimpleNamespace(cfg=cfg, states=states, dead=dead, world=world)


def run(rig, panes, attached=()):
    w = rig.world(panes, attached)
    out = io.StringIO()
    found = healer.sweep(rig.cfg, w, out, now=1_800_000_000.0)
    return w, found, out.getvalue()


def test_heal_01_a_quiet_fleet_logs_nothing_to_fix_and_types_nothing(rig):
    w, found, text = run(rig, {"a": IDLE, "b": IDLE})
    assert found == [] and "nothing to fix" in text and w.tmux.keys == []
    log = open(os.path.join(rig.cfg.mon_dir, healer.LOG), encoding="utf-8").read()
    assert "nothing to fix" in log


def test_heal_01b_the_fake_pane_refuses_every_keystroke(rig):
    t = rig.world({}).tmux
    for send in (t.send_literal, t.send_enter):
        with pytest.raises(AssertionError, match="must not send"):
            send("x")


def test_heal_02_leftover_rename_is_found_only_on_an_idle_unattached_pane(rig):
    _, found, text = run(rig, {"a": RENAME, "b": IDLE})
    assert [(f.name, f.kind) for f in found] == [("a", "leftover-rename")]
    assert "WOULD leftover-rename a" in text and "a /rename line (" in text and "C-u" in text
    assert "my-agent" not in text  # the line may be a human's: its length, never its text
    rig.states["a"] = "cooking"
    assert run(rig, {"a": RENAME})[1] == []  # mid-turn: not a leftover
    rig.states["a"] = "idle"
    assert run(rig, {"a": RENAME}, attached={"a"})[1] == []  # a human is looking: hands off


def test_heal_03_an_unknown_dialog_is_stuck_only_after_three_runs_and_never_answered(rig):
    rig.states["a"] = "blocked"
    panes = {"a": DIALOG}
    kinds = []
    for _ in range(4):
        w, found, _t = run(rig, panes)
        kinds.append([f.kind for f in found])
        assert w.tmux.keys == []
    assert kinds == [[], [], ["stuck-dialog"], ["stuck-dialog"]]
    rig.states["a"] = "idle"  # the dialog went away: the streak resets
    run(rig, {"a": IDLE})
    rig.states["a"] = "blocked"
    assert run(rig, panes)[1] == []


def test_heal_03b_a_junk_streak_file_starts_over_instead_of_failing_every_run(rig):
    """B15: a count that is no number raised on every later run, and nothing rewrote the file."""
    rig.states["a"] = "blocked"
    panes = {"a": DIALOG}
    run(rig, panes)
    path = healer._streak_path(rig.cfg, "a")
    with open(path, encoding="utf-8") as fh:
        streak = json.load(fh)
    assert streak["n"] == 1
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({**streak, "n": "3.0"}, fh)
    assert [run(rig, panes)[1] for _ in range(2)] == [[], []]
    assert [f.kind for f in run(rig, panes)[1]] == ["stuck-dialog"]


def test_heal_04_the_resume_picker_and_a_false_rate_limit_and_a_wedge_are_named(rig, monkeypatch):
    rig.states.update(p="blocked", r="rate_limited", w="idle")
    monkeypatch.setattr(
        wedge, "detect", lambda c, w, n, **k: {"warning": "WARN WEDGED"} if n == "w" else {}
    )
    rate_pane = "usage ... rate limited\n\n❯ \n"
    _, found, text = run(rig, {"p": "Resume this conversation\n", "r": rate_pane, "w": IDLE})
    assert sorted((f.name, f.kind) for f in found) == [
        ("p", "resume-picker"),
        ("r", "false-rate-limit"),
        ("w", "wedged"),
    ]
    assert "cct draft w --recover THEN cct restart w" in text
    # a REAL API error ended the turn: that is apierr's path, not a false rate limit
    monkeypatch.setattr(apierr, "from_transcript", lambda c, n: (True, "overloaded", "u1"))
    assert [f.kind for f in run(rig, {"r": rate_pane})[1]] == []
    # an unreadable transcript proves nothing: no finding either
    monkeypatch.setattr(apierr, "from_transcript", lambda c, n: (False, "", ""))
    assert run(rig, {"r": rate_pane})[1] == []


def test_heal_05_dormant_booting_and_grid_panes_are_skipped_and_an_odd_pane_does_not_stop_the_run(
    rig, monkeypatch, capsys
):
    rig.states.update(d="dormant", b="booting")
    _, found, _t = run(rig, {"d": RENAME, "b": RENAME, "x-grid": RENAME})
    assert found == []
    monkeypatch.setattr(wedge, "detect", lambda c, w, n, **k: 1 / 0 if n == "bad" else {})
    _, found, _t = run(rig, {"bad": IDLE, "ok": RENAME})
    assert [f.name for f in found] == ["ok"]
    assert "bad: skipped (ZeroDivisionError" in capsys.readouterr().err


def test_heal_06_the_cli_flag_runs_one_dry_pass(rig, monkeypatch, capsys):
    from cct import cli

    monkeypatch.setattr(cli, "World", lambda cfg: rig.world({"a": RENAME}))
    assert cli.cmd_monitor(rig.cfg, ["--heal-dry"]) == 0
    assert "WOULD leftover-rename a" in capsys.readouterr().out


def test_heal_05_a_dead_pane_is_read_once_by_the_healer_itself(rig):
    rig.states["a"] = "dead-pane"
    rig.dead.add("a")
    assert run(rig, {"a": IDLE})[1] == []  # classify gave no pane: the healer captures its own
