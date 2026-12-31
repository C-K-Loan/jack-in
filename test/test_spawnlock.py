"""One `tmux new-session` at a time per host, a short pause between two (2026-12-08: four concurrent
spawns segfaulted host-b's tmux server and every pane died)."""

import fcntl
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cct import tmuxctl
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError
from cct.procutil import proc_start
from cct.tmuxctl import Tmux

_NOTES: list[str] = []


def _say(m):
    _NOTES.append(m)


def _alive_only_me(rec):
    return rec.split()[0] == str(os.getpid())


def _cfg(tmp_path):
    return Config.from_env(
        {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_HOST": "boxa"}
    )


def test_spn_01_four_concurrent_new_sessions_never_overlap_and_keep_a_gap(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    spans = []

    def fake_run(self, *args, **kw):
        if args[0] == "new-session":
            t0 = time.monotonic()
            time.sleep(0.05)  # the server is busy creating the session
            spans.append((t0, time.monotonic()))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(Tmux, "run", fake_run)
    threads = [
        threading.Thread(
            target=Tmux(cfg).new_session_detached, args=(f"a{i}", str(tmp_path), "true")
        )
        for i in range(4)
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(spans) == 4
    spans.sort()
    for (_s0, e0), (s1, _e1) in zip(spans, spans[1:], strict=False):
        assert s1 >= e0  # never two new-session calls in flight together
        assert s1 - e0 >= tmuxctl.SPAWN_GAP_S - 0.05  # and a pause between them


def test_spn_02_four_concurrent_real_spawns_all_come_up(iso):
    cwd = str(iso.cfg.cct_dir)

    def spawn(i):
        Tmux(iso.cfg).new_session_detached(f"spn{i}", cwd, "sleep 120")

    with ThreadPoolExecutor(max_workers=4) as pool:
        for f in [pool.submit(spawn, i) for i in range(4)]:
            f.result()  # a failed spawn raises here
    names = set(Tmux(iso.cfg).list_session_names())
    assert {f"spn{i}" for i in range(4)} <= names


def test_spn_03_a_live_holder_is_waited_for_then_refused_never_bypassed(tmp_path, capsys):
    rec = str(tmp_path / "tmux-spawn.lock.holder")
    me = f"{os.getpid()} {proc_start(os.getpid())}"
    open(rec, "w").write(me)  # a live holder: this very process
    t = [0.0]

    def sleep(s):
        t[0] += s

    with pytest.raises(CctError) as ei:
        tmuxctl.acquire_spawn_lock(rec, 25.0, clock=lambda: t[0], sleep=sleep, say=_say)
    assert ei.value.exit_code == EXIT_BLOCKED
    assert f"live pid {os.getpid()}" in str(ei.value)
    assert open(rec).read() == me  # the holder's record is untouched
    notes = _NOTES[:]
    assert [n for n in notes if f"held by pid {os.getpid()}" in n]  # said so while it waited
    assert len(notes) == 2  # at 10 s and 20 s of a 25 s bound
    assert notes[0].startswith("cct: waiting for spawn lock (held by pid")
    _NOTES.clear()


def test_spn_03b_the_spawn_itself_refuses_instead_of_spawning_unlocked(tmp_path):
    cfg = Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_HOST": "boxa",
            "CCT_TMUX_SPAWN_LOCK_WAIT": "0",
        }
    )
    assert cfg.spawn_lock_wait == 0.0
    os.makedirs(cfg.cct_dir)
    open(os.path.join(cfg.cct_dir, "tmux-spawn.lock.holder"), "w").write(
        f"{os.getpid()} {proc_start(os.getpid())}"
    )
    calls = []
    with (
        patch.object(Tmux, "run", lambda self, *a, **k: calls.append(a)),
        pytest.raises(CctError) as ei,
    ):
        Tmux(cfg).new_session_detached("a", str(tmp_path), "true")
    assert ei.value.exit_code == EXIT_BLOCKED
    assert calls == []  # tmux new-session never ran


def test_spn_03c_a_dead_holder_is_taken_over(tmp_path):
    rec = str(tmp_path / "h")
    open(rec, "w").write("4000001 777")  # fake pid: dead
    _NOTES.clear()
    tmuxctl.acquire_spawn_lock(rec, 5.0, alive=_alive_only_me, say=_say)
    assert open(rec).read().split()[0] == str(os.getpid())  # now ours
    assert any("holder (pid 4000001) is gone" in n for n in _NOTES)
    _NOTES.clear()


def test_spn_03d_two_waiters_one_dead_holder_exactly_one_takes_over(tmp_path):
    rec = str(tmp_path / "h")
    open(rec, "w").write("4000001 777")
    # both waiters read the SAME dead record, then race for the takeover
    w1 = tmuxctl._take_over(rec, "4000001 777", _alive_only_me)
    assert w1 is True  # winner removed the dead record and now claims it
    assert tmuxctl._claim(rec, f"{os.getpid()} x") is True
    w2 = tmuxctl._take_over(rec, "4000001 777", _alive_only_me)
    assert w2 is False  # loser: the record is no longer the dead one
    assert open(rec).read() == f"{os.getpid()} x"  # the winner's record survived the loser
    # and the full path: the loser, finding a live winner, waits and is refused
    with pytest.raises(CctError, match=r"spawn lock .* is held by live pid"):
        tmuxctl.acquire_spawn_lock(rec, 0.0, alive=_alive_only_me, say=_say)


def test_spn_03e_a_takeover_in_progress_defers_the_other_waiter(tmp_path):
    rec = str(tmp_path / "h")
    open(rec, "w").write("4000001 777")
    with open(rec + ".takeover", "a") as busy:
        fcntl.flock(busy, fcntl.LOCK_EX)  # another waiter is mid-takeover
        assert tmuxctl._take_over(rec, "4000001 777", _alive_only_me) is False
    assert open(rec).read() == "4000001 777"  # untouched


def test_spn_03f_a_reused_pid_is_dead_and_a_vanished_record_is_reclaimed(tmp_path):
    me = os.getpid()
    assert tmuxctl._holder_alive(f"{me} {proc_start(me)}") is True
    assert tmuxctl._holder_alive(f"{me} 1") is False  # same pid, other start: reused
    assert tmuxctl._holder_alive(f"{me}") is True  # no start recorded: pid alone
    assert tmuxctl._holder_alive("") is False and tmuxctl._holder_alive("x y") is False
    assert tmuxctl._holder_alive("4000001 1") is False
    with patch.object(tmuxctl.os, "kill", side_effect=PermissionError):  # exists, not ours
        assert tmuxctl._holder_alive(f"{me} {proc_start(me)}") is True
    assert tmuxctl._read_holder(str(tmp_path / "nope")) is None
    rec = str(tmp_path / "h")
    reads = iter([None])  # the holder released between our claim and our read
    real_read = tmuxctl._read_holder
    with patch.object(tmuxctl, "_read_holder", lambda p: next(reads, None) or real_read(p)):
        open(rec, "w").write(f"{me} 1")  # first claim fails, first read is None -> claim again
        with patch.object(tmuxctl, "_claim", side_effect=[False, True]):
            tmuxctl.acquire_spawn_lock(rec, 1.0, say=_say)


def test_spn_03g_a_released_lock_is_free_and_spawn_releases_its_record(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(
        Tmux, "run", lambda self, *a, **k: SimpleNamespace(returncode=0, stdout="", stderr="")
    )
    Tmux(cfg).new_session_detached("a", str(tmp_path), "true")
    assert not os.path.exists(os.path.join(cfg.cct_dir, "tmux-spawn.lock.holder"))
    Tmux(cfg).new_session_detached("b", str(tmp_path), "true")  # and again: nothing left behind


def test_spn_04_no_room_for_the_lock_file_still_spawns(tmp_path, monkeypatch):
    blocker = tmp_path / "cct"
    blocker.write_text("a file where CCT_DIR should be a directory")
    cfg = _cfg(tmp_path)  # CCT_DIR is a file: the lock file cannot be made
    calls = []
    monkeypatch.setattr(
        Tmux,
        "run",
        lambda self, *a, **k: (
            calls.append(a[0]) or SimpleNamespace(returncode=0, stdout="", stderr="")
        ),
    )
    Tmux(cfg).new_session_detached("a", str(tmp_path), "true")  # unserialized beats not spawning
    assert "new-session" in calls


def test_spn_05_a_spawn_long_after_the_last_one_does_not_pause(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    os.makedirs(cfg.cct_dir)
    lock = os.path.join(cfg.cct_dir, "tmux-spawn.lock")
    open(lock, "w").close()
    old = time.time() - 60
    os.utime(lock, (old, old))  # the last spawn ended a minute ago
    slept = []
    monkeypatch.setattr(tmuxctl.time, "sleep", slept.append)
    monkeypatch.setattr(
        Tmux, "run", lambda self, *a, **k: SimpleNamespace(returncode=0, stdout="", stderr="")
    )
    Tmux(cfg).new_session_detached("a", str(tmp_path), "true")
    assert slept == []  # no gap to wait out


def test_spn_03h_loop_edges_vanished_record_and_a_lost_takeover(tmp_path):
    rec = str(tmp_path / "h")
    # no record on disk: the claim "failed" (a rival released at once), the read finds nothing
    with patch.object(tmuxctl, "_claim", side_effect=[False, True]) as claim:
        tmuxctl.acquire_spawn_lock(rec, 1.0, say=_say)
    assert claim.call_count == 2
    # a dead record whose takeover is lost to another waiter: no note, claim again, then ours
    open(rec, "w").write("4000001 777")
    _NOTES.clear()
    with (
        patch.object(tmuxctl, "_take_over", side_effect=[False, True]) as take,
        patch.object(tmuxctl, "_claim", side_effect=[False, False, True]),
    ):
        tmuxctl.acquire_spawn_lock(rec, 1.0, alive=_alive_only_me, say=_say)
    assert take.call_count == 2
    assert len(_NOTES) == 1  # only the winning takeover speaks
    _NOTES.clear()
