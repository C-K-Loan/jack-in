"""PANE-DISPLAY: a new pane gets the DESKTOP DISPLAY so claude screenshot paste reaches the shim.

Never XAUTHORITY or a cookie (the shim adds the auth), never an ssh-forwarded display,
nothing on a headless host, off with CCT_PANE_DISPLAY=0."""

import types

import pytest

from cct import clip, containerrunner, lifecycle
from cct.config import Config
from cct.engines import ENGINES

DESKTOP = {
    "XDG_SESSION_TYPE": "x11",
    "DISPLAY": ":1",
    "XAUTHORITY": "/run/user/1000/gdm/Xauthority",
    "XDG_RUNTIME_DIR": "/run/user/1000",
}
SSH_X11 = {"XDG_SESSION_TYPE": "tty", "DISPLAY": "localhost:10.0"}
TTY = {"XDG_SESSION_TYPE": "tty"}


def procs(*envs):
    table = dict(enumerate(envs, 100))
    return list(table), lambda pid: table[pid]


def test_pdp_01_the_desktop_display_only_never_the_cookie():
    pids, of = procs(TTY, SSH_X11, DESKTOP, DESKTOP, {**DESKTOP, "DISPLAY": ":9"})
    assert clip.pane_display({}, pids, of) == {"DISPLAY": ":1"}  # most common desktop set
    assert "XAUTHORITY" not in clip.pane_display({}, pids, of)


def test_pdp_02_wayland_adds_its_socket_name():
    wl = {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}
    pids, of = procs(wl)
    assert clip.pane_display({}, pids, of) == {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"}


def test_pdp_03_a_headless_host_or_ssh_forwarding_gets_nothing():
    pids, of = procs(TTY, SSH_X11)
    assert clip.pane_display({}, pids, of) == {}
    assert clip.pane_display({}, [], of) == {}


def test_pdp_04_the_switch_turns_it_off():
    pids, of = procs(DESKTOP)
    assert clip.pane_display({"CCT_PANE_DISPLAY": "0"}, pids, of) == {}
    assert clip.pane_display({"CCT_PANE_DISPLAY": "1"}, pids, of) == {"DISPLAY": ":1"}
    # an explicit display is taken as is (a VNC desktop, a test); anything else is not a display
    assert clip.pane_display({"CCT_PANE_DISPLAY": ":7.0"}, [], of) == {"DISPLAY": ":7.0"}
    assert clip.pane_display({"CCT_PANE_DISPLAY": "evil; rm"}, [], of) == {}


def test_pdp_05_the_shim_adds_the_auth_for_the_same_display_only(monkeypatch):
    pids, of = procs(DESKTOP)
    monkeypatch.setattr(clip, "_own_pids", lambda: pids)
    got = clip._local_gui_env({"DISPLAY": ":1"}, 0, of)
    assert got == {"XAUTHORITY": DESKTOP["XAUTHORITY"], "XDG_RUNTIME_DIR": "/run/user/1000"}
    assert clip._local_gui_env({"DISPLAY": ":7"}, 0, of) == {}  # another display: no cookie lent
    assert clip._local_gui_env({"DISPLAY": ":1", "XAUTHORITY": "/mine"}, 0, of) == {
        "XDG_RUNTIME_DIR": "/run/user/1000"
    }  # the pane's own value is kept


def test_pdp_06_a_launch_carries_it_and_a_container_does_not(tmp_path, monkeypatch):
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_TEST_MODE": "1"})
    seen = []
    tmux = types.SimpleNamespace(
        new_session_detached=lambda n, cwd, cmd, env_pass=None: seen.append(env_pass),
        set_options=lambda n, o: None,
    )
    world = types.SimpleNamespace(tmux=tmux)
    monkeypatch.setattr(clip, "pane_display", lambda env: {"DISPLAY": ":1"})
    args = (cfg, world, "ag", str(tmp_path), ["claude"], ENGINES["claude"], {}, {}, "", "")
    lifecycle._launch_pane(*args)
    assert seen[-1]["DISPLAY"] == ":1" and "XAUTHORITY" not in seen[-1]
    monkeypatch.setattr(clip, "pane_display", lambda env: {})
    lifecycle._launch_pane(*args)
    assert "DISPLAY" not in seen[-1]
    monkeypatch.setattr(containerrunner, "wanted", lambda *a: True)
    monkeypatch.setattr(containerrunner, "ContainerRunner", _Box)
    monkeypatch.setattr(clip, "pane_display", lambda env: pytest.fail("asked for a display"))
    lifecycle._launch_pane(*args)  # a contained pane never asks for a display
    assert "DISPLAY" not in seen[-1]


class _Box:
    def __init__(self, cfg):
        pass

    def confine(self, org, fleet, cwd):
        pass

    def prepare(self, org, fleet):
        pass

    def keep_history(self, org, fleet):
        pass

    def wrap(self, argv, *a):
        return argv
