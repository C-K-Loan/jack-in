"""M15: dead-peer backoff for the outbox retrier, the timer's no-op revive, and the exit race."""

import dataclasses
import fcntl
import os
import shutil
import subprocess
import sys

import pytest
from conftest import CCT_BIN
from test_netoutbox import _row

from cct import netoutbox, remote
from cct.errors import EXIT_OK


@pytest.mark.parametrize(
    ("dead_for", "want"),
    [
        (0, None),
        (59.9, None),
        (60, 15.0),
        (299, 15.0),
        (300, 30.0),
        (599, 30.0),
        (600, 60.0),
        (9e5, 60.0),
    ],
)
def test_m15_01_dead_wait_tiers(dead_for, want):
    assert remote.dead_wait(dead_for) == want


def _loop(iso, monkeypatch, *, down_for, kick_at=()):
    """Drive retry_loop on a fake clock; `down_for` virtual seconds of an unreachable host."""
    clock = [0.0]
    naps = []
    n = [0]

    def nap(cfg, host, seconds, sleep):
        naps.append(seconds)
        clock[0] += seconds + 2  # the nap, plus the ssh pass the replay costs
        n[0] += 1
        return n[0] in kick_at

    monkeypatch.setattr(netoutbox, "nap", nap)
    monkeypatch.setattr(remote, "replay", lambda cfg, host, out: ({}, clock[0] < down_for))
    monkeypatch.setattr(netoutbox, "pending", lambda cfg, host: clock[0] < down_for + 30)
    monkeypatch.setattr(remote, "spawn_retrier", lambda cfg, host: None)
    remote.retry_loop(iso.cfg, "h", base=5, cap=6, clock=lambda: clock[0])
    return naps


def test_m15_02_a_dead_peer_backs_off_in_steps(iso, monkeypatch):
    naps = _loop(iso, monkeypatch, down_for=900)
    first_min = naps[:7]
    assert first_min[0] == 5 and set(first_min[1:]) == {6}  # the first minute: today's cadence
    assert {15.0, 30.0, 60.0} <= set(naps) and naps[-1] in (6, 5, 15.0, 30.0, 60.0)
    # monotone through the dead stretch: it never goes back to the fast cadence while still dead
    steps = [w for w in naps if w >= 15]
    assert steps == sorted(steps)
    # over a 15-minute outage the retrier spawns far fewer passes than 15 min / 8 s = 112
    assert len(naps) < 40


def test_m15_03_a_kick_resets_the_backoff(iso, monkeypatch):
    naps = _loop(iso, monkeypatch, down_for=900, kick_at=(20,))
    i = next(i for i, w in enumerate(naps) if w >= 15)
    assert naps[i] >= 15
    # the kick at nap 20 (host proved reachable) drops straight back to the base nap
    assert naps[19] >= 15 and naps[20] == 6 and naps[21] == 6
    assert any(w >= 15 for w in naps[22:])  # and it climbs again only if it stays dead


def test_m15_04_revive_is_a_noop_when_nothing_is_queued(iso):
    """The timer's tick exits in bin/cct BEFORE importing cct: proven by a poisoned import path."""
    cfg = iso.cfg
    poison = os.path.join(iso.state_dir, "poison")
    os.makedirs(os.path.join(poison, "cct"))
    open(os.path.join(poison, "cct", "__init__.py"), "w").write("raise SystemExit(99)\n")
    # a copy of the launcher whose sibling `cct` package is poisoned: importing it would exit 99
    launcher_dir = os.path.join(iso.state_dir, "launch", "bin")
    os.makedirs(launcher_dir)
    shutil.copy(CCT_BIN, os.path.join(launcher_dir, "cct"))
    os.makedirs(os.path.join(iso.state_dir, "launch", "cct"))
    open(os.path.join(iso.state_dir, "launch", "cct", "__init__.py"), "w").write(
        "raise SystemExit(99)\n"
    )
    exe = os.path.join(launcher_dir, "cct")
    # NOT measured: the child imports the poisoned sibling package under source_pkgs=cct, and the
    # sandbox is deleted before `coverage report`, which then fails with "No source for code".
    env = {k: v for k, v in iso.env.items() if k != "COVERAGE_PROCESS_START"}
    run = lambda *a: subprocess.run(  # noqa: E731
        [sys.executable, exe, *a], env=env, capture_output=True, text=True, timeout=60
    )
    assert run("outbox", "--revive").returncode == 0  # no net dir: no import (else exit 99)
    os.makedirs(os.path.join(cfg.outbox_dir, "net"))
    assert run("outbox", "--revive").returncode == 0  # dir, but no journal file
    open(os.path.join(cfg.outbox_dir, "net", "h.jsonl"), "w").write("")
    assert run("outbox", "--revive").returncode == 0  # an EMPTY journal holds nothing: no import
    open(os.path.join(cfg.outbox_dir, "net", "h.jsonl"), "w").write('{"op":"q"}\n')
    assert run("outbox", "--revive").returncode == 99  # a journal with rows: the real path imports
    assert run("outbox").returncode == 99  # and any other form never short-circuits


@pytest.mark.parametrize(
    "profile", ["CCT_DIR=~/x", "CCT_DIR=a b", "CCT_DIR=/a\nCCT_DIR=/b\nCCT_DIR=/c"]
)
def test_m15_04b_an_unusual_profile_takes_the_normal_path(iso, profile):
    ns = {"__name__": "launcher", "__file__": CCT_BIN}
    src = open(CCT_BIN).read().split("if len(sys.argv) == 3")[0]
    exec(compile(src, CCT_BIN, "exec"), ns)  # noqa: S102 -- just the helper defs
    prof = os.path.join(iso.state_dir, "profile")
    open(prof, "w").write(profile + "\n")
    old = dict(os.environ)
    os.environ.update({"CCT_PROFILE": prof})
    os.environ.pop("CCT_DIR", None)
    try:
        assert ns["_outbox_revive_is_noop"]() is False
        assert ns["_hb_status_is_empty"]("x") is False
    finally:
        os.environ.clear()
        os.environ.update(old)


def test_m15_05_a_tick_at_the_instant_the_retrier_exits(iso, monkeypatch):
    cfg = dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_OUTBOX_RETRY": "1"})
    spawned = []
    monkeypatch.setattr(remote.subprocess, "Popen", lambda argv, **kw: spawned.append(argv))
    netoutbox.queue(cfg, "h", _row(0))
    # (a) the tick lands while the retrier still holds its lock: it must not start a second one
    fd = os.open(netoutbox.retry_lock_path(cfg, "h"), os.O_WRONLY | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        remote.revive_retriers(cfg)
        assert spawned == []
    finally:
        os.close(fd)  # (b) the retrier exits: the NEXT tick starts exactly one
    remote.revive_retriers(cfg)
    assert len(spawned) == 1 and spawned[0][1:3] == ["outbox", "--retry"]
    # (c) a row that lands after the loop's last 'nothing pending' check but before the lock is
    # released would be missed by (a)'s tick: the exiting retrier starts its own replacement
    spawned.clear()
    answers = iter([True, False, True])  # loop sees a row, then none, then (exit hook) a new one
    monkeypatch.setattr(netoutbox, "pending", lambda c, h: next(answers))
    monkeypatch.setattr(netoutbox, "nap", lambda *a: False)
    monkeypatch.setattr(remote, "replay", lambda c, h, out: ({}, False))
    assert remote.retry_loop(cfg, "h") == 1
    assert len(spawned) == 1 and spawned[0][-1] == "h"
    # and an exit with nothing pending starts nothing
    spawned.clear()
    answers = iter([True, False, False])
    assert remote.retry_loop(cfg, "h") == 1 and spawned == []
    assert EXIT_OK == 0
