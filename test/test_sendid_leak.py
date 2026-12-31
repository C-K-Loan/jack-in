"""CCT_SEND_ID is per relayed send: it must never ride into a spawned agent or the tmux server.

The voice front end's marker + token pair is per verb in the same way.
"""

import subprocess

from cct import lifecycle
from cct.config import Config
from cct.engines import ENGINES
from cct.resolve import World

VOICE = {"CCT_VOICE_TOKEN": "tok-voice-1", "CCT_VOICE_VIA": "claude-desktop"}


def test_sid_01_the_child_env_never_carries_the_send_id(iso):
    cfg = Config.from_env({**iso.env, "CCT_SEND_ID": "x" * 32, "CCT_ROUTED": "1"})
    assert cfg.env["CCT_SEND_ID"] == "x" * 32  # this process still sees it (the dedupe reads it)
    assert "CCT_SEND_ID" not in cfg.child_env() and "CCT_ROUTED" not in cfg.child_env()


def test_sid_05_the_child_env_never_carries_a_remote_attach_id(iso):
    cfg = Config.from_env({**iso.env, "CCT_ATTACH_ID": "a" * 32, "CCT_ATTACH_ONLY": "1"})
    assert cfg.env["CCT_ATTACH_ID"] == "a" * 32 and cfg.env["CCT_ATTACH_ONLY"] == "1"
    assert not {"CCT_ATTACH_ID", "CCT_ATTACH_ONLY"} & set(cfg.child_env())


def test_sid_02_a_launch_strips_a_send_id_from_the_tmux_global_env():
    eng = ENGINES["claude"]
    assert "CCT_SEND_ID" in lifecycle._immunity_unset(eng, {}, {})
    # set explicitly by the caller (never the case today): not stripped
    assert "CCT_SEND_ID" not in lifecycle._immunity_unset(eng, {"CCT_SEND_ID": "y"}, {})


def test_sid_03_shell_command_with_and_without_an_unset_list():
    from cct.tmuxctl import shell_command

    assert shell_command(["cct", "x"], {"A": "1"}) == "A=1 cct x"  # no unset: no `env -u`
    assert shell_command(["cct"], None, ("CCT_SEND_ID",)) == "env -uCCT_SEND_ID cct"


def test_sid_04_a_launch_strips_the_ssh_markers_claude_reads_to_refuse_a_pasted_image():
    for eng in ENGINES.values():
        got = lifecycle._immunity_unset(eng, {}, {})
        assert {"SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"} <= set(got)


def test_sid_05_the_tmux_server_a_voice_send_starts_never_gets_the_token(iso, monkeypatch):
    """The first tmux call of a send that wakes an agent can START the server: whatever that call's
    environment holds becomes the global environment of every later pane."""
    cfg = Config.from_env({**iso.env, **VOICE})
    assert (
        cfg.env["CCT_VOICE_TOKEN"] == VOICE["CCT_VOICE_TOKEN"]
    )  # this verb still proves itself with it
    envs = []

    def fake(argv, **kw):
        envs.append(kw["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake)
    World(cfg).tmux.run("new-session", "-d")
    assert envs and all(not set(VOICE) & set(e) for e in envs)


def test_sid_06_a_launch_strips_the_voice_pair_from_the_tmux_global_env():
    for eng in ENGINES.values():
        assert set(VOICE) <= set(lifecycle._immunity_unset(eng, {}, {}))
