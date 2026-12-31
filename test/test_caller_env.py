"""CALLER-ENV: the environment names the calling engine (a second signal, never an identity)."""

import json

import pytest

from cct import alerts, lifecycle
from cct import provenance as prov_mod
from cct.callerenv import caller_engine
from cct.config import Config


def _cfg(tmp_path, **env):
    base = {
        "HOME": str(tmp_path),
        "CCT_DIR": str(tmp_path / "cct"),
        "CCT_PROFILE": str(tmp_path / "none"),
        "CCT_HOST": "testbox",
    }
    base.update(env)
    return Config.from_env(base)


@pytest.mark.parametrize(
    ("env", "want"),
    [
        ({"CLAUDECODE": "1"}, "claude"),
        ({"CODEX_THREAD_ID": "019a-x"}, "codex"),
        ({"CODEX_MANAGED_BY_NPM": "1"}, "codex"),
        ({"GEMINI_CLI": "1"}, "gemini"),
        ({"CURSOR_AGENT": "1"}, "cursor"),
        ({"OPENCODE": "1"}, "opencode"),
        ({"AI_AGENT": "some-tool"}, "agent"),
        ({"AI_AGENT": "some-tool", "CLAUDECODE": "1"}, "claude"),
        ({"PATH": "/bin", "CLAUDECODE": ""}, ""),
        ({}, ""),
    ],
)
def test_cenv_01_caller_engine(env, want):
    assert caller_engine(env) == want


def test_cenv_02_agent_runtime_env_covers_new_markers():
    for k in ("AI_AGENT", "CODEX_THREAD_ID", "GEMINI_CLI", "CURSOR_AGENT", "OPENCODE"):
        assert lifecycle.agent_runtime_env({k: "1"}), k
    assert not lifecycle.agent_runtime_env({"HOME": "/x"})


def test_cenv_03_unknown_why_names_the_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, "_ps_parents", dict)
    monkeypatch.setattr(prov_mod, "hop_sshd", lambda parents, pid: 0)
    monkeypatch.setattr(prov_mod, "peer", lambda cfg: prov_mod.Peer(()))
    why = prov_mod.unknown_why(_cfg(tmp_path, CODEX_THREAD_ID="t1"))
    assert "codex agent-runtime process with no tmux pane" in why


def test_cenv_04_alert_row_counts_by_caller(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="none", GEMINI_CLI="1")
    monkeypatch.setattr(prov_mod, "unknown_why", lambda c: "x")
    monkeypatch.setattr(prov_mod, "peer", lambda c: prov_mod.Peer())
    alerts.note_unknown_sender(
        cfg,
        object(),
        target="t",
        text="hi",
        sender="unknown-agent",
        provenance=prov_mod.UNKNOWN,
        kind="send",
    )
    row = json.loads(open(alerts.alerts_path(cfg)).read().splitlines()[-1])
    assert row["caller"] == "gemini"
