"""CCT_TMUX_BIN: every tmux call site runs the configured binary; default is plain 'tmux'."""

from __future__ import annotations

import io
import subprocess
from types import SimpleNamespace

import pytest

from cct import (
    clip,
    control,
    fleet,
    initcmd,
    ptyholder,
    ptyhost,
    registry,
    sweep,
    tmuxctl,
    tmuxscope,
)
from cct.config import Config

FAKE = "/opt/fake/tmux-3.4-cct1/bin/tmux"


def _cfg(iso, **extra):
    return Config.from_env({**iso.env, **extra})


def test_default_is_plain_tmux_and_env_wins(iso, monkeypatch):
    assert _cfg(iso).tmux_bin == "tmux"
    assert _cfg(iso, CCT_TMUX_BIN=FAKE).tmux_bin == FAKE
    assert _cfg(iso, CCT_TMUX_BIN="").tmux_bin == "tmux"
    monkeypatch.delenv("CCT_TMUX_BIN", raising=False)
    assert ptyholder.tmux_bin() == "tmux"
    assert ptyholder.tmux_bin({}) == "tmux"
    monkeypatch.setenv("CCT_TMUX_BIN", FAKE)
    assert ptyholder.tmux_bin() == FAKE
    assert ptyholder.tmux_bin({"CCT_TMUX_BIN": "/x/tmux"}) == "/x/tmux"


def test_tmuxctl_base_and_exec_attach(iso, monkeypatch):
    assert tmuxctl.Tmux(iso.cfg).base[0] == "tmux"
    t = tmuxctl.Tmux(_cfg(iso, CCT_TMUX_BIN=FAKE, CCT_TMUX_NO_NEW_PRIVS="0"))
    assert t.base[0] == FAKE
    seen = []
    monkeypatch.setattr(tmuxctl.os, "execvp", lambda f, argv: seen.append((f, argv)))
    t.exec_attach("me")
    assert seen[0][0] == FAKE and seen[0][1][0] == FAKE  # key off: plain exec
    # #1354 r1: attach auto-starts a server on a dead socket, so with the key on the
    # interactive attach carries the same setpriv --no-new-privs prefix as a spawn.
    sp = "/usr/bin/setpriv"
    monkeypatch.setattr(tmuxscope.shutil, "which", lambda name, path=None: sp)
    tmuxctl.Tmux(iso.cfg).exec_attach("me")  # base_env opts the suite in (P1)
    assert seen[1] == (
        sp,
        [sp, "--no-new-privs", "tmux", "-L", iso.env["CCT_TMUX_SOCKET"], "attach", "-t", "=me"],
    )


def test_control_channel_argv(iso, monkeypatch):
    seen = []

    def boom(argv, **_kw):
        seen.append(argv)
        raise OSError("stop")

    monkeypatch.setattr(control.subprocess, "Popen", boom)
    sp = "/usr/bin/setpriv"
    monkeypatch.setattr(tmuxscope.shutil, "which", lambda name, path=None: sp)
    with pytest.raises(Exception):  # noqa: B017 -- only the argv matters
        control.ControlChannel(iso.cfg, "x")  # base_env opts the suite in (P1): attach auto-starts
    assert seen[-1] == [
        sp,
        "--no-new-privs",
        "tmux",
        "-L",
        iso.env["CCT_TMUX_SOCKET"],
        "-C",
        "attach-session",
        "-t",
        "=x",
    ]
    with pytest.raises(Exception):  # noqa: B017 -- only the argv matters
        control.ControlChannel(_cfg(iso, CCT_TMUX_NO_NEW_PRIVS="0", CCT_TMUX_BIN=FAKE), "x")
    assert seen[-1] == [FAKE, "-L", iso.env["CCT_TMUX_SOCKET"], "-C", "attach-session", "-t", "=x"]


def test_fleet_grid_uses_the_binary(iso, monkeypatch):
    cfg = _cfg(iso, CCT_TMUX_BIN=FAKE)
    monkeypatch.setattr(
        registry, "fleet_agents", lambda c, t: ([{"tmux": "m1"}, {"tmux": "m2"}], 0)
    )
    # #1354 r1: the grid tile is cct's one other new-session, so the key on means the
    # same setpriv --no-new-privs prefix as a spawn.
    sp = "/usr/bin/setpriv"
    monkeypatch.setattr(tmuxscope.shutil, "which", lambda name, path=None: sp)
    world = SimpleNamespace(
        tmux=SimpleNamespace(
            list_session_names=lambda: ["m1", "m2"],
            kill_session=lambda n: None,
            set_option=lambda *a: None,
        )
    )
    argvs = []

    def fake_run(argv, **_kw):
        argvs.append(argv)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    fleet.grid(cfg, world, "fl", out=io.StringIO())
    new = next(a for a in argvs if "new-session" in a)
    assert new[:3] == [sp, "--no-new-privs", FAKE]  # P1: a grid tile can start the server
    assert f"sh -c '{FAKE} -L " in new[-1] and "attach -r -t =m1" in new[-1]
    assert any(a[0] == FAKE and "split-window" in a for a in argvs)


def test_holder_and_host_tmux(monkeypatch):
    monkeypatch.setenv("CCT_TMUX_BIN", FAKE)
    seen = []
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **_k: seen.append(argv) or SimpleNamespace(returncode=0)
    )
    for cls in (ptyholder.Holder, ptyhost.Face):
        obj = cls.__new__(cls)
        obj.pane_id, obj.tmux_sock = "%1", "/s"
        obj._tmux("display-message")
    assert [a[0] for a in seen] == [FAKE, FAKE]


def test_clip_sweep_initcmd(iso, monkeypatch):
    monkeypatch.setenv("CCT_TMUX_BIN", FAKE)
    seen = []

    def run(argv, **_k):
        seen.append(argv)
        return SimpleNamespace(returncode=0, stdout=b"")

    assert clip._tmux(run, ["ls"], 1) == ""
    monkeypatch.setattr(subprocess, "run", run)
    assert sweep._tmux_run(["ls"]) == 0
    assert [a[0] for a in seen] == [FAKE, FAKE]
    which = []
    monkeypatch.setattr(initcmd.shutil, "which", which.append)
    assert initcmd._tmux_version(_cfg(iso, CCT_TMUX_BIN=FAKE)) is None
    assert which == [FAKE]


def test_no_new_privs_flag_parses(iso):
    # P1 (2026-12-20): the harness opts every test cfg in (base_env), "1" is the only on-value
    assert _cfg(iso).tmux_no_new_privs is True
    assert _cfg(iso, CCT_TMUX_NO_NEW_PRIVS="").tmux_no_new_privs is False
    assert _cfg(iso, CCT_TMUX_NO_NEW_PRIVS="0").tmux_no_new_privs is False


def test_conftest_tmux_cmd_is_nnp_prefixed_and_honours_the_bin(monkeypatch):
    import conftest

    monkeypatch.setattr(conftest, "_TMUX_BIN", FAKE)
    monkeypatch.setattr(conftest, "_NNP", ["/usr/bin/setpriv", "--no-new-privs"])
    assert conftest.tmux_cmd("-L", "s", "list-sessions") == [
        "/usr/bin/setpriv",
        "--no-new-privs",
        FAKE,
        "-L",
        "s",
        "list-sessions",
    ]
    monkeypatch.setattr(conftest, "_NNP", [])  # no setpriv on the host: plain tmux, no records fix
    assert conftest.tmux_cmd("kill-server") == [FAKE, "kill-server"]
