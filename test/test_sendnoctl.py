"""P1 (tmux 3.4 #4980): a send opens no `tmux -C` control client unless one is asked for.

Control-client churn crashed the whole tmux server, and the client was only ever an event-driven
wakeup: a pen or ipc target is judged by the receipt plus the transcript. A PATH shim in front of
tmux logs every argv, so a `-C` client opened by ANY process of the send (not just this one) shows.
"""

import os
import shutil
import stat

import pytest
from test_hty import send, spawn_ready
from test_ipc import _ipc_env
from test_pts import face_sock, spawn_pen

from cct.config import Config
from cct.messaging import ControlObserver, ScrapeObserver, make_observer
from cct.resolve import World

pytestmark = pytest.mark.integration


def _shim(iso):
    """A `tmux` in front of PATH that logs argv, then runs the real one; returns the log path."""
    d = os.path.join(iso.state_dir, "shim")
    os.makedirs(d, exist_ok=True)
    log = os.path.join(d, "argv.log")
    open(log, "w").close()
    sh = os.path.join(d, "tmux")
    with open(sh, "w") as f:
        f.write(f'#!/bin/sh\necho "$*" >> {log}\nexec {shutil.which("tmux")} "$@"\n')
    os.chmod(sh, os.stat(sh).st_mode | stat.S_IXUSR)
    return d, log


def _control_clients(log):
    return [ln for ln in open(log).read().splitlines() if " -C " in f" {ln} "]


def test_noctl_01_a_pty_target_send_opens_no_control_client(iso):
    name, uuid, ident = spawn_pen(iso, "noctl-pty")
    face_sock(iso, name, ident)
    d, log = _shim(iso)
    r = send(iso, name, "through the pen", env={"PATH": d + os.pathsep + iso.env["PATH"]})
    assert r.returncode == 0, r.stderr
    assert open(log).read().strip()  # the shim saw the send's tmux calls
    assert _control_clients(log) == []


def test_noctl_02_an_ipc_target_send_opens_no_control_client(iso):
    env = _ipc_env(iso)
    name, uuid = spawn_ready(iso, "noctl-ipc", **env)
    d, log = _shim(iso)
    r = send(iso, name, "over the wire", env={**env, "PATH": d + os.pathsep + iso.env["PATH"]})
    assert r.returncode == 0, r.stderr
    assert open(log).read().strip()
    assert _control_clients(log) == []


def test_noctl_03_a_keystroke_target_send_opens_none_by_default_and_one_when_asked(iso):
    name, uuid = spawn_ready(iso, "noctl-keys")
    d, log = _shim(iso)
    path = {"PATH": d + os.pathsep + iso.env["PATH"]}
    r = send(iso, name, "typed, default config", env=path)
    assert r.returncode == 0, r.stderr
    assert open(log).read().strip()
    assert _control_clients(log) == []
    r = send(iso, name, "typed, control on", env={**path, "CCT_SEND_CONTROL": "on"})
    assert r.returncode == 0, r.stderr
    assert len(_control_clients(log)) >= 1  # the rollback lever still builds the client


def test_noctl_04_make_observer_builds_control_only_for_the_knob_or_a_forced_transport(iso):
    name, _ = spawn_ready(iso, "noctl-obs")
    w = World(iso.cfg)
    on = Config.from_env({**iso.env, "CCT_SEND_CONTROL": "on"})
    assert iso.cfg.send_control is False and on.send_control is True
    for cfg, t, want in [
        (iso.cfg, "auto", ScrapeObserver),
        (iso.cfg, None, ScrapeObserver),
        (iso.cfg, "control", ControlObserver),
        (on, "auto", ControlObserver),
        (on, "scrape", ScrapeObserver),
        (on, "ipc", ScrapeObserver),
    ]:
        obs = make_observer(cfg, w, name, t)
        assert type(obs) is want, (t, cfg.send_control)
        obs.close()


def test_noctl_05_control_observer_reads_through_its_channel_in_process(iso, monkeypatch):
    """ControlObserver (now reached only by the knob or a forced transport) pumps its channel
    before every read; driven in-process on a fake channel + fake tmux so coverage sees it."""
    from cct import messaging

    calls = []

    class FakeChan:
        def __init__(self, cfg, name):
            calls.append(("open", name))

        def pump(self, t):
            calls.append(("pump", t))

        def close(self):
            calls.append(("close",))

    class FakeTmux:
        def capture_pane(self, name, scrollback=0):
            return f"pane:{name}:{scrollback}"

    monkeypatch.setattr(messaging, "ControlChannel", FakeChan)
    monkeypatch.setattr(messaging, "_frame_of", lambda tmux, name: ("frame", name))
    world = type("W", (), {"tmux": FakeTmux()})()
    obs = messaging.ControlObserver(iso.cfg, world, "t")
    assert obs.pane_text() == "pane:t:50"
    assert obs.frame() == ("frame", "t")
    obs.wait_tick()
    obs.close()
    assert [c[0] for c in calls] == ["open", "pump", "pump", "pump", "close"]
    assert calls[1][1] == 0 and calls[2][1] == 0 and calls[3][1] == messaging.POLL
