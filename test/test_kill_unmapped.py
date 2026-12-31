"""KILL-06: `cct kill` of a live tmux session with no cct mapping is the human's alone."""

from __future__ import annotations

import json
import os
import types

import pytest

from cct import isolation, lifecycle, status
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError


class Tmux:
    def __init__(self, *, ok=True):
        self.killed = []
        self.ok = ok

    def kill_session(self, name):
        self.killed.append(name)
        return self.ok


def world(mapping=None, *, ok=True):
    return types.SimpleNamespace(
        has_live=lambda name: True, mapping=lambda name: mapping, tmux=Tmux(ok=ok)
    )


@pytest.fixture
def cfg(tmp_path):
    return Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )


@pytest.fixture
def dropped(monkeypatch):
    names: list[str] = []
    monkeypatch.setattr(status, "drop", lambda cfg, name, uuid: names.append(name))
    monkeypatch.setattr(lifecycle.time, "sleep", lambda s: None)
    return names


def audit(cfg):
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


@pytest.mark.parametrize("mapping", [None, {}])
@pytest.mark.parametrize("name", ["my-shell", "work-grid"])
def test_kill_06_an_agent_cannot_kill_an_unmapped_session(cfg, monkeypatch, dropped, mapping, name):
    monkeypatch.setattr(isolation, "_not_human", lambda c: "inside a cct session")
    w = world(mapping)
    with pytest.raises(CctError) as e:
        lifecycle.kill(cfg, w, name)
    assert e.value.exit_code == EXIT_BLOCKED
    assert "only the human may" in str(e.value) and name in str(e.value)
    assert w.tmux.killed == [] and dropped == []
    row = audit(cfg)[-1]
    assert (row["verb"], row["verdict"], row["by"]) == ("kill", "refused", "agent")


def test_kill_06_the_human_kills_an_unmapped_session(cfg, human_caller, dropped, capsys):
    w = world()
    assert lifecycle.kill(cfg, w, "my-shell") == 0
    assert w.tmux.killed == ["my-shell"] and dropped == ["my-shell"]
    assert audit(cfg)[-1]["verdict"] == "ok"
    assert "killed session 'my-shell'" in capsys.readouterr().err


def test_kill_06_a_refused_kill_is_not_reported_as_done(cfg, human_caller, dropped, capsys):
    with pytest.raises(CctError, match="tmux refused to kill"):
        lifecycle.kill(cfg, world(ok=False), "my-shell")
    assert dropped == []
    assert "killed session" not in capsys.readouterr().err


def test_kill_06_a_dry_run_says_whose_kill_it_is_and_changes_nothing(cfg, dropped, capsys):
    w = world()
    assert lifecycle.kill(cfg, w, "my-shell", dry_run=True) == 0
    assert "only the human may" in capsys.readouterr().out
    assert w.tmux.killed == [] and dropped == []
    assert not os.path.exists(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"))


def test_kill_06_the_detached_executor_never_kills_an_unmapped_session(cfg, human_caller, dropped):
    w = world()
    with pytest.raises(CctError, match="no cct mapping"):
        lifecycle.kill_exec(cfg, w, "my-shell")
    assert w.tmux.killed == [] and dropped == []


def test_kill_exec_of_a_mapped_grid_name_writes_no_member_log(cfg, dropped):
    w = world({"uuid": "u1"})
    assert lifecycle.kill_exec(cfg, w, "old-grid") == 0
    assert w.tmux.killed == ["old-grid"] and dropped == []
