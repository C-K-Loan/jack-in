"""M24i: the long-lived daemon must reap the ssh masters it spawned (no zombie [ssh] children)."""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import threading

from conftest import wait_for

from cct import daemon, remote


def _state(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return "gone"


def _exited_child():
    p = subprocess.Popen(["sh", "-c", "exit 0"])  # a master whose ControlPersist ran out
    wait_for(lambda: _state(p.pid) == "Z", desc="child exited, unreaped")
    return p


def test_reap_01_reap_masters_collects_the_exited_and_keeps_the_running(monkeypatch):
    monkeypatch.setattr(remote, "_masters", [])
    dead = _exited_child()
    live = subprocess.Popen(["sleep", "30"])
    remote._masters.extend([dead, live])
    try:
        assert _state(dead.pid) == "Z"  # the bug: a zombie nobody waits for
        remote.reap_masters()
        assert _state(dead.pid) == "gone" and remote._masters == [live]
        assert _state(live.pid) in ("S", "R")
    finally:
        live.kill()
        live.wait()


def test_reap_02_spawning_a_master_reaps_the_previous_dead_one(iso, monkeypatch):
    script = os.path.join(iso.state_dir, "fake-ssh")
    with open(script, "w") as fh:
        fh.write(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n")
    os.chmod(script, 0o755)
    cfg = iso.cfg
    cfg = type(cfg).from_env({**cfg.env, "CCT_SSH": script, "CCT_SSH_MUX": "on"})
    monkeypatch.setattr(remote, "_masters", [])
    remote.ensure_master(cfg, "h-reap")
    (first,) = remote._masters
    wait_for(lambda: _state(first.pid) == "Z", desc="fake master exited")
    remote.ensure_master(cfg, "h-reap")  # the next hop: the old one is collected first
    assert _state(first.pid) == "gone" and first not in remote._masters


def test_reap_03_the_daemon_reaps_after_each_request_and_costs_nothing_without_ssh(monkeypatch):
    monkeypatch.setattr(remote, "_masters", [])
    dead = _exited_child()
    remote._masters.append(dead)
    daemon.reap_children()
    assert _state(dead.pid) == "gone"
    monkeypatch.delitem(sys.modules, "cct.remote")  # a daemon that never made a hop
    daemon.reap_children()  # nothing loaded, nothing to do, no import
    assert "cct.remote" not in sys.modules


def test_reap_04_the_serve_loop_reaps_after_a_request(tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "_masters", [])
    dead = _exited_child()
    remote._masters.append(dead)
    srv = daemon.Server(str(tmp_path), 0.0)
    s = srv.bind()
    th = threading.Thread(target=srv.serve_forever, args=(s,), daemon=True)
    th.start()
    try:
        c = socket.socket(socket.AF_UNIX)
        c.connect(srv.path)  # one request served -> the loop reaps behind it
        c.close()
        wait_for(lambda: _state(dead.pid) == "gone", desc="daemon loop reaped the master")
    finally:
        srv.stale = True
        c = socket.socket(socket.AF_UNIX)
        with contextlib.suppress(OSError):  # the loop may already have unlinked its socket
            c.connect(srv.path)
        c.close()
        th.join(5)
