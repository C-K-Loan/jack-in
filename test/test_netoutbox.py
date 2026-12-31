"""cct-15 — the sender-side network outbox + receiver dedupe.

A cross-host send used to be journaled only on the TARGET (#99), which is unreachable exactly
when the link is down: a 30 s drop lost 3 of 5 sends, a 49 s drop lost all 5 (M9 bench). These
tests drive the REAL `cct send peer:<name>` / `cct outbox` / monitor path through a loopback ssh
stub whose link can be cut and restored, with a sandboxed dummy session as the peer.
"""

import contextlib
import dataclasses
import fcntl
import io
import json
import os
import pwd
import shlex
import shutil
import signal
import socket
import threading
import time
from pathlib import Path

import pytest
from test_outbatch import _link_sh
from test_remotefast import _wait
from test_snd import arrivals, send, spawn_ready

from cct import errors, monitor, netoutbox, outboxtimer, remote
from cct.errors import CctError
from cct.version import entry_path

CCT_BIN = os.path.join(os.path.dirname(__file__), "..", "bin", "cct")


def _link(iso):
    """Loopback ssh whose link is DOWN while `<state>/link-down` exists (ssh rc 255)."""
    script = Path(iso.state_dir, "peer-ssh")
    down = Path(iso.state_dir, "link-down")
    log = Path(iso.state_dir, "peer-argv.jsonl")
    script.write_text(
        "#!/usr/bin/env python3\nimport json, os, shlex, sys\n"
        f"if os.path.exists({str(down)!r}):\n"
        "    sys.stderr.write('ssh: connect to host peer: Network is unreachable\\n')\n"
        "    sys.exit(255)\n"
        "args = shlex.split(sys.argv[-1])\npre = {}\n"
        "while args[0] != 'cct':\n"
        "    k, _, v = args.pop(0).partition('=')\n    pre[k] = v\n"
        f"with open({str(log)!r}, 'a') as f: f.write(json.dumps(args) + '\\n')\n"
        f"os.execve({CCT_BIN!r}, [{CCT_BIN!r}, *args[1:]], {{**os.environ, **pre}})\n"
    )
    script.chmod(0o755)
    return {"CCT_SSH": str(script)}, down


def _texts(iso, uuid):
    return [r["text"] for r in iso.dummy_received(uuid) if not r["text"].startswith("/rename ")]


@pytest.mark.integration
def test_net_01_link_drop_queues_then_delivers_once_in_order(iso):
    """The headline: sends during a link drop are QUEUED (rc 9), `cct outbox` shows them with an
    age, and when the link is back the next send delivers all of them, in order, exactly once."""
    name, uuid = spawn_ready(iso, "net")
    env, down, _log = _link_sh(iso)  # a real remote shell: the backlog rides ONE batched hop
    down.write_text("")
    for i in (1, 2, 3):
        r = send(iso, f"peer:{name}", f"drop-{i}", env=env, check=errors.EXIT_QUEUED)
        assert "QUEUED locally" in r.stderr and "'peer' is unreachable" in r.stderr
    assert not _texts(iso, uuid) or not any("drop-" in t for t in _texts(iso, uuid))

    listing = json.loads(iso.run("outbox", "--json", check=0).stdout)
    assert [(q["to"], q["host"]) for q in listing["queued"]] == [(name, "peer")] * 3
    assert [q["text"] for q in listing["queued"]] == ["drop-1", "drop-2", "drop-3"]
    assert all(q["age_s"] >= 0 for q in listing["queued"])
    human = iso.run("outbox", check=0).stdout
    assert "QUEUED" in human and "drop-2" in human

    down.unlink()  # link back
    r = send(iso, f"peer:{name}", "after", env=env, check=0)
    assert r.stderr.count("delivered (rc 0)") == 3
    got = [t for t in _texts(iso, uuid) if "drop-" in t or t.endswith("after")]
    assert [t.rsplit("] ", 1)[-1] for t in got] == ["drop-1", "drop-2", "drop-3", "after"]
    assert json.loads(iso.run("outbox", "--json", check=0).stdout)["queued"] == []
    assert netoutbox.pending(iso.cfg, "peer") == []


@pytest.mark.integration
def test_net_02_duplicate_replay_is_typed_once(iso):
    """The receiver records an Entered id: the same id again is answered, not typed."""
    name, uuid = spawn_ready(iso, "dup")
    sid = netoutbox.new_id()
    first = send(iso, name, "once only", env={"CCT_SEND_ID": sid, "CCT_ROUTED": "1"}, check=0)
    again = send(iso, name, "once only", env={"CCT_SEND_ID": sid, "CCT_ROUTED": "1"}, check=0)
    assert "already delivered here" in again.stderr and again.stderr != first.stderr
    assert len(arrivals(iso, uuid, "once only")) == 1
    assert netoutbox.seen_rc(iso.cfg, sid) == 0
    # a malformed id is ignored (an ordinary send), never trusted as a dedupe key
    send(iso, name, "no key", env={"CCT_SEND_ID": "../x", "CCT_ROUTED": "1"}, check=0)
    send(iso, name, "no key", env={"CCT_SEND_ID": "../x", "CCT_ROUTED": "1"}, check=0)
    assert len(arrivals(iso, uuid, "no key")) == 2


@pytest.mark.integration
def test_net_03_replay_after_uncertain_delivery_types_once(iso):
    """The link died AFTER the remote typed but before the verdict came back: the sender still
    holds the row pending. Replaying it carries the same id, so the pane sees it once."""
    name, uuid = spawn_ready(iso, "unc")
    env, _down = _link(iso)
    # the remote delivers (rc 0, recorded) ...
    mid = netoutbox.queue(
        iso.cfg, "peer", {"name": name, "msg": "uncertain", "origin": "", "high": False}
    )
    send(iso, name, "uncertain", env={"CCT_SEND_ID": mid, "CCT_ROUTED": "1"}, check=0)
    # ... but the sender never saw it, so it replays on the next send to that host
    send(iso, f"peer:{name}", "next", env=env, check=0)
    assert len(arrivals(iso, uuid, "uncertain")) == 1
    assert netoutbox.pending(iso.cfg, "peer") == []


@pytest.mark.integration
def test_net_04_monitor_sweep_and_flush_replay(iso):
    """A host nobody messages again still drains: the monitor sweep, or `cct outbox --flush`."""
    name, uuid = spawn_ready(iso, "mon")
    env, down = _link(iso)
    down.write_text("")
    send(iso, f"peer:{name}", "swept", env=env, check=errors.EXIT_QUEUED)
    flush = iso.run("outbox", "--flush", env=env, check=0)
    assert "is unreachable" in flush.stdout  # link down: stays queued, says so
    down.unlink()
    assert iso.run("outbox", "--flush", env=env, check=0).returncode == 0
    assert len(arrivals(iso, uuid, "swept")) == 1

    down.write_text("")
    send(iso, f"peer:{name}", "swept2", env=env, check=errors.EXIT_QUEUED)
    down.unlink()
    out = io.StringIO()
    cfg = dataclasses.replace(
        iso.cfg,
        env={**iso.cfg.env, **env},
        process_env={**iso.cfg.process_env, **env},
    )
    monitor._net_replay(cfg, out)
    assert "delivered (rc 0)" in out.getvalue()
    assert len(arrivals(iso, uuid, "swept2")) == 1


# ── unit: the queue and drain rules ─────────────────────────────────────────────────────────────
def _row(n, name="a"):
    return {"name": name, "msg": f"m{n}", "high": False, "origin": "", "fast": False}


def _hop_ok(row):
    return (0, "")


def test_net_10b_a_row_the_background_pass_delivered_answers_its_verdict_not_queued(
    iso, monkeypatch, capsys
):
    """M24b: the retrier delivers the caller's row during the caller's lock wait; the caller then
    found its row gone and answered a false "QUEUED, do NOT re-send" (rc 9) on a healthy link."""

    def background_wins(cfg, host, own=""):
        netoutbox.release(cfg, host, own)  # (the caller's lease ran out while it waited)
        netoutbox.drain(cfg, host, _hop_ok)  # the retrier's pass: delivers + compacts our row
        return {}, False  # what the caller gets after giving up on the lock

    monkeypatch.setattr(remote, "_drain", background_wins)
    assert remote.send(iso.cfg, "h", "mine", "hi") == 0
    assert "QUEUED" not in capsys.readouterr().err
    assert netoutbox.pending(iso.cfg, "h") == []


def test_net_10d_the_verdict_is_readable_before_the_row_leaves_pending(iso, monkeypatch):
    """M24c: a caller that saw its row gone read no verdict yet (a false rc 9 0.06 s after the
    receipt): the verdict must be on disk BEFORE the close row removes the id from `pending`."""
    sid = netoutbox.queue(iso.cfg, "h", _row(1))
    real, seen = netoutbox._append, []

    def spy(cfg, host, rec):
        assert rec["op"] == "close"  # `_close` appends nothing else
        seen.append(netoutbox.closed_rc(cfg, host, sid))
        real(cfg, host, rec)

    monkeypatch.setattr(netoutbox, "_append", spy)
    netoutbox._close(iso.cfg, "h", sid, 0)
    assert seen == [0]


def test_net_10e_a_foreground_call_whose_row_is_gone_hops_nothing(iso):
    """M24c D10: one foreground call took 140 s because, its own row already delivered by the
    background pass, it went on to hop OTHER targets' rows."""
    for i in range(3):
        netoutbox.queue(iso.cfg, "h", _row(i, "other"))
    hopped = []
    done, down = netoutbox.drain(
        iso.cfg, "h", lambda r: hopped.append(r["id"]) or (0, ""), own=netoutbox.new_id()
    )
    assert (hopped, done, down) == ([], {}, False)
    assert len(netoutbox.pending(iso.cfg, "h")) == 3  # the retrier's, not this call's


def test_net_10f_a_send_does_not_wait_behind_a_pass_that_does_not_cover_its_order(iso, monkeypatch):
    """M24c D9: 119 of 500 sends waited OWN_GRACE behind the retrier's lock, then hopped anyway
    (+300 ms each). With no earlier row to its target it must hop AT ONCE: no sleep, no wait."""
    own = netoutbox.queue(iso.cfg, "h", _row(1, "mine"))
    other = netoutbox.queue(iso.cfg, "h", _row(2, "elsewhere"))  # the retrier's, not ours
    fd = os.open(netoutbox._file(iso.cfg, "h") + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # the retrier is mid-pass
    monkeypatch.setattr(netoutbox, "OWN_GRACE", 60.0)

    monkeypatch.setattr(netoutbox.time, "sleep", None)  # a sleep would raise TypeError
    try:
        done, down = netoutbox.drain(iso.cfg, "h", _hop_ok, own=own)
    finally:
        os.close(fd)
    assert (done, down) == ({own: 0}, False)
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [other]  # untouched


def test_net_10g_behind_an_earlier_row_of_its_target_the_send_still_waits_its_grace(
    iso, monkeypatch
):
    first = netoutbox.queue(iso.cfg, "h", _row(1, "mine"))
    own = netoutbox.queue(iso.cfg, "h", _row(2, "mine"))
    fd = os.open(netoutbox._file(iso.cfg, "h") + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    monkeypatch.setattr(netoutbox, "OWN_GRACE", 0.1)
    try:
        done, _ = netoutbox.drain(iso.cfg, "h", _hop_ok, own=own)
    finally:
        os.close(fd)
    assert done == {}  # ordering wins: it stays queued behind `first`
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [first, own]


def test_net_10h_the_background_pass_skips_a_row_its_caller_is_hopping(iso):
    """M24e: since #458 the caller hops its own row directly while the retrier holds the lock, and
    the retrier then hopped the same row (161/1,179 double hops, all deduped). The caller's lease
    keeps the pass off it, and off its target's later rows (order)."""
    own = netoutbox.queue(iso.cfg, "h", _row(1, "mine"))
    other = netoutbox.queue(iso.cfg, "h", _row(2, "elsewhere"))
    fd = os.open(netoutbox._file(iso.cfg, "h") + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # the retrier is mid-pass: the send goes direct
    bg_hops, own_hops = [], []

    def hop(row):
        own_hops.append(row["id"])
        os.close(fd)  # the retrier finishes its pass and comes round again, mid-hop
        behind = netoutbox.queue(iso.cfg, "h", _row(3, "mine"))  # a LATER row to our target
        netoutbox.drain(iso.cfg, "h", lambda r: bg_hops.append(r["id"]) or (0, ""))
        assert behind not in bg_hops  # order: it waits behind the row in flight
        return (0, "")

    done, down = netoutbox.drain(iso.cfg, "h", hop, own=own)
    assert (done, down) == ({own: 0}, False) and own_hops == [own]
    assert bg_hops == [other]  # the pass did the rest of the host, NOT the row in flight


def test_net_10k_a_row_queued_leased_is_never_hopped_by_the_pass(iso):
    """M24g: the lease came as a SEPARATE row after the queue row, so a pass that read the journal
    in between hopped it first (10 of 1,000). Queued with leased=True it is protected from its
    first byte; release() hands it back to the pass at once."""
    own = netoutbox.queue(iso.cfg, "h", _row(1, "mine"), leased=True)  # nothing after it yet
    seen: list[str] = []
    netoutbox.drain(iso.cfg, "h", lambda r: seen.append(r["id"]) or (0, ""))
    assert seen == []  # the pass found it leased
    netoutbox.release(iso.cfg, "h", own)
    netoutbox.drain(iso.cfg, "h", lambda r: seen.append(r["id"]) or (0, ""))
    assert seen == [own]


def test_net_10i_a_dead_callers_lease_expires_and_the_row_is_delivered_once(iso, monkeypatch):
    own = netoutbox.queue(iso.cfg, "h", _row(1, "mine"))
    netoutbox._lease(iso.cfg, "h", own)  # the caller marked it, then was kill -9'd mid-hop
    hops = []

    def hop(row):
        hops.append(row["id"])
        return (0, "")

    assert netoutbox.drain(iso.cfg, "h", hop) == ({}, False) and hops == []  # lease is live
    real = time.time
    monkeypatch.setattr(netoutbox.time, "time", lambda: real() + netoutbox.LEASE_TTL + 1)  # expires
    assert netoutbox.drain(iso.cfg, "h", hop) == ({own: 0}, False) and hops == [own]


def test_net_10l_a_killed_callers_lease_is_taken_over_at_once(iso):
    """A caller kill -9'd mid-hop held its target for the whole LEASE_TTL (30 s). The lease names
    the holder (pid + start ticks): the pass takes the row over when that process is gone."""
    # the forked child below is not followed by coverage, hence its pragma
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover  # defensive-unreachable
        try:
            netoutbox.queue(iso.cfg, "h", _row(1, "mine"), leased=True)
            os.write(w, b"x")
            signal.pause()
        finally:
            os._exit(0)
    os.read(r, 1)
    seen: list[str] = []

    def hop(row):
        seen.append(row["id"])
        return (0, "")

    assert netoutbox.drain(iso.cfg, "h", hop) == ({}, False) and seen == []  # alive: leased
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    t0 = time.monotonic()
    done, down = netoutbox.drain(iso.cfg, "h", hop)
    assert not down and len(done) == 1 and list(done) == seen  # delivered, once
    assert time.monotonic() - t0 < 2 and netoutbox.drain(iso.cfg, "h", hop) == ({}, False)


def test_net_10m_a_stopped_lock_holder_blocks_neither_other_targets_nor_past_the_ttl(
    iso, monkeypatch
):
    """M24h: a caller SIGSTOPped mid-hop (pid alive) kept the drain flock, so the pass blocked on
    it for 90-322 s and never reached the lease TTL. A stopped holder is now bypassed: other
    targets flow at once, the held row is delivered once after the TTL."""
    monkeypatch.setattr(netoutbox, "LOCK_WAIT", 0.2)
    monkeypatch.setattr(netoutbox, "LEASE_TTL", 1.5)

    def caller():  # pragma: no cover  # defensive-unreachable (forked child: leases, hops, stops)
        mine = netoutbox.queue(iso.cfg, "h", _row(1, "mine"), leased=True)
        netoutbox.drain(iso.cfg, "h", lambda r: os.kill(os.getpid(), signal.SIGSTOP), own=mine)

    pid = _stopped_child(caller)
    try:
        other = netoutbox.queue(iso.cfg, "h", _row(2, "elsewhere"))
        seen: list[str] = []

        def hop(row):
            seen.append(row["id"])
            return (0, "")

        t0 = time.monotonic()
        with _within(10):
            done, down = netoutbox.drain(iso.cfg, "h", hop)  # lock held by a stopped process
        assert (done, down) == ({other: 0}, False)  # the other target flowed; `mine` is leased
        assert time.monotonic() - t0 < 2
        time.sleep(netoutbox.LEASE_TTL + 0.1)  # the lease (TTL) runs out
        done, down = netoutbox.drain(iso.cfg, "h", hop)
        assert len(done) == 1 and seen == [other, *done]  # delivered once, after the TTL
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)


@contextlib.contextmanager
def _within(seconds):
    """Fail (instead of hanging the suite) if the block takes longer than `seconds`."""

    def boom(*_):
        raise AssertionError(f"still blocked after {seconds} s")

    old = signal.signal(signal.SIGALRM, boom)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def _stopped_child(fn):
    """Fork a child that runs `fn()` and is SIGSTOPped inside it; return its pid once stopped."""
    pid = os.fork()
    if (
        pid == 0
    ):  # pragma: no cover  # defensive-unreachable (a forked child: coverage is not followed)
        try:
            fn()
        finally:
            os._exit(0)
    deadline = time.monotonic() + 10
    while _proc_state(pid) != "T":
        assert time.monotonic() < deadline, "the child never stopped"
        time.sleep(0.02)
    return pid


def _proc_state(pid):
    with open(f"/proc/{pid}/stat") as fh:
        return fh.read().rpartition(")")[2].split()[0]


def test_net_10w_the_within_guard_fails_a_blocked_block():
    def blocked():
        with _within(1):
            time.sleep(5)

    with pytest.raises(AssertionError, match="still blocked"):
        blocked()


def test_net_10v_the_lock_and_file_helpers_survive_a_missing_file_or_a_bad_stamp(iso, tmp_path):
    assert netoutbox._read_lines(str(tmp_path / "missing")) == set()
    fd = os.open(tmp_path / "f", os.O_RDWR | os.O_CREAT)
    try:
        assert netoutbox._same_file(fd, str(tmp_path / "missing")) is False
        for stamp in (
            b"garbage",
            b"999999999 1",
            b"",
            b"\xff\xfe",
        ):  # not a stamp / a dead pid / empty
            os.ftruncate(fd, 0)
            os.pwrite(fd, stamp, 0)
            assert netoutbox._holder_stopped(fd) is False
    finally:
        os.close(fd)
    netoutbox._compact(iso.cfg, "never-queued")  # no journal at all: nothing to compact


def test_net_10x_a_proven_stopped_holder_is_not_waited_for_again(iso, monkeypatch):
    """M24i: behind a stopped journal-write-lock holder every write step of a pass paid the 1 s
    wait again (43 s per 32 rows); behind a stopped host-lock holder every pass paid the 5 s wait.
    Proven once, the stamp is remembered: later waits on that holder bypass at once, but only
    while it is still STOPPED (a continued holder is waited for)."""
    monkeypatch.setattr(netoutbox, "_STOPPED", set())
    monkeypatch.setattr(netoutbox, "WLOCK_WAIT", 0.5)
    monkeypatch.setattr(netoutbox, "LOCK_WAIT", 0.5)

    def hold():  # pragma: no cover  # defensive-unreachable (forked child, stopped in both locks)
        with netoutbox._wlock(iso.cfg, "h"):
            fd = os.open(netoutbox._file(iso.cfg, "h") + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            netoutbox._stamp_lock(fd)
            os.kill(os.getpid(), signal.SIGSTOP)
            time.sleep(60)

    pid = _stopped_child(hold)
    try:

        def took(fn):
            t0 = time.monotonic()
            fn()
            return time.monotonic() - t0

        with _within(20):
            first = took(lambda: netoutbox.queue(iso.cfg, "h", _row(1, "a")))
            second = took(lambda: netoutbox.queue(iso.cfg, "h", _row(2, "a")))
            netoutbox._STOPPED.clear()  # (one process stamps both locks: forget it to time the 2nd)
            hop_first = took(lambda: netoutbox.drain(iso.cfg, "h", _hop_ok))
            hop_again = took(lambda: netoutbox.drain(iso.cfg, "h", _hop_ok))
        assert first >= 0.4 > second  # the wait is paid once...
        assert hop_first >= 0.4 > hop_again  # ...for the host lock too
        os.kill(pid, signal.SIGCONT)  # now it RUNS (and holds the locks): waited for again
        time.sleep(0.3)  # (it wakes into its sleep)
        assert _proc_state(pid) != "T"
        fd = os.open(netoutbox._file(iso.cfg, "h") + ".w", os.O_RDWR)
        try:
            assert netoutbox._stamp_of(fd) in netoutbox._STOPPED
            assert netoutbox._known_stopped(fd) is False
        finally:
            os.close(fd)
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)


def test_net_10y_the_stopped_stamp_cache_is_bounded(monkeypatch, tmp_path):
    monkeypatch.setattr(netoutbox, "_STOPPED", {str(i) for i in range(70)})

    def stop_self():  # pragma: no cover  # defensive-unreachable (forked child)
        os.kill(os.getpid(), signal.SIGSTOP)

    pid = _stopped_child(stop_self)
    try:
        with open(f"/proc/{pid}/stat") as fh:
            start = fh.read().rpartition(")")[2].split()[19]
        fd = os.open(tmp_path / "stamp", os.O_RDWR | os.O_CREAT)
        os.pwrite(fd, f"{pid} {start}".encode(), 0)
        assert netoutbox._holder_stopped(fd) is True
        os.close(fd)
        assert {f"{pid} {start}"} == netoutbox._STOPPED  # cleared once past 64, then this one
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)


def test_net_10o_a_stopped_write_lock_holder_hangs_neither_sends_nor_compaction(iso, monkeypatch):
    """M24h #3: a caller SIGSTOPped while holding the journal write lock hung every new send to its
    timeout. Appends take no lock; compaction and the verdict file need the REAL lock and just
    skip when they cannot get it (a stopped holder may be mid-rewrite: never bypassed)."""
    monkeypatch.setattr(netoutbox, "WLOCK_WAIT", 0.2)

    def hold():  # pragma: no cover  # defensive-unreachable (forked child, stopped in the lock)
        with netoutbox._wlock(iso.cfg, "h"):
            os.kill(os.getpid(), signal.SIGSTOP)

    pid = _stopped_child(hold)
    try:
        with _within(10):
            new = netoutbox.queue(iso.cfg, "h", _row(1, "mine"))  # no lock: not blocked
            netoutbox._compact(iso.cfg, "h")  # postponed, nothing lost
            netoutbox._close(iso.cfg, "h", "x", 0)  # verdict skipped, close row still written
        assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [new]
        assert netoutbox.closed_rc(iso.cfg, "h", "x") is None  # (the stale-write hazard is gone)
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)


def test_net_10u_the_verdict_waits_for_a_running_lock_holder(iso, monkeypatch):
    """A skipped verdict is a wrong rc 9 (M24c): a RUNNING holder is waited for past WLOCK_WAIT;
    only a stopped one makes the write skip fast."""
    monkeypatch.setattr(netoutbox, "WLOCK_WAIT", 0.1)
    held, release = threading.Event(), threading.Event()

    def holder():
        with netoutbox._wlock(iso.cfg, "h"):
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    threading.Timer(0.6, release.set).start()  # well past WLOCK_WAIT, then it lets go
    with _within(10):
        netoutbox._close(iso.cfg, "h", "x", 7)
    t.join()
    assert netoutbox.closed_rc(iso.cfg, "h", "x") == 7


def test_net_10p_a_compaction_keeps_rows_appended_while_it_ran(iso, monkeypatch):
    """Appends take no lock: rows landing on the OLD file after the compaction's read (before the
    rename) AND after the rename (a writer that opened the old inode) must both survive."""
    a = netoutbox.queue(iso.cfg, "h", _row(1, "mine"))
    path = netoutbox._file(iso.cfg, "h")
    real_replace = os.replace
    old_fd: list[int] = []

    def rec(i):
        row = {"op": "queue", "id": i, "host": "h", "ts": time.time(), **_row(2, "mine")}
        return (json.dumps(row) + "\n").encode()

    def before_rename(*_a):  # inside _compact: after its read, before the rename
        with open(path, "ab") as fh:
            fh.write(rec("early"))
        old_fd.append(os.open(path, os.O_WRONLY | os.O_APPEND))  # a writer holding the old inode

    def replace_then_write(src, dst):
        real_replace(src, dst)
        os.write(old_fd[0], rec("late"))  # lands on the orphaned inode, after the rename
        os.close(old_fd[0])

    monkeypatch.setattr(netoutbox, "_scrap_stale_tmp", before_rename)
    monkeypatch.setattr(netoutbox.os, "replace", replace_then_write)
    netoutbox._compact(iso.cfg, "h")
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [a, "early", "late"]


def test_net_10q_an_append_that_finds_the_journal_replaced_writes_again_once(iso, monkeypatch):
    """The re-write path (the old recursion self-deadlocked on its own lock): a row that landed on
    an orphaned inode is written to the live file; no hang, one pending row."""
    real = netoutbox._same_file
    calls = []

    def replaced_once(fd, path):
        calls.append(1)
        return len(calls) > 1 and real(fd, path)

    monkeypatch.setattr(netoutbox, "_same_file", replaced_once)
    monkeypatch.setattr(netoutbox, "_read_lines", lambda p: set())  # the live file lacks the row
    with _within(10):
        rid = netoutbox.queue(iso.cfg, "h", _row(1, "mine"))
    assert len(calls) == 2 and [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [rid]


def test_net_10s_a_journal_replaced_every_time_raises_not_drops(iso, monkeypatch):
    monkeypatch.setattr(netoutbox, "_same_file", lambda fd, p: False)
    monkeypatch.setattr(netoutbox, "_read_lines", lambda p: set())
    with _within(10), pytest.raises(OSError, match="replaced under a write"):
        netoutbox.queue(iso.cfg, "h", _row(1, "mine"))


def test_net_10t_a_row_the_compactor_already_carried_over_is_not_written_twice(iso, monkeypatch):
    """Order matters (last op wins): a re-write of a row the tail copy already carried would put
    an older op after newer ones."""
    real = netoutbox._same_file
    calls = []
    monkeypatch.setattr(
        netoutbox, "_same_file", lambda fd, p: calls.append(1) or (len(calls) > 1 and real(fd, p))
    )
    rid = netoutbox.queue(iso.cfg, "h", _row(1, "mine"))  # the live file already holds the row
    assert len(calls) == 1
    assert sum(rid in ln for ln in open(netoutbox._file(iso.cfg, "h"))) == 1


def test_net_10r_a_rewritten_queue_row_never_resurrects_a_closed_id(iso, monkeypatch):
    rid = netoutbox.queue(iso.cfg, "h", _row(1, "mine"))
    netoutbox._close(iso.cfg, "h", rid, 0)
    netoutbox._compact(iso.cfg, "h")  # closed + compacted away: only the verdict file knows
    rec = {"op": "queue", "id": rid, "host": "h", "ts": time.time(), **_row(1, "mine")}
    real = netoutbox._same_file
    calls = []
    monkeypatch.setattr(
        netoutbox, "_same_file", lambda fd, p: calls.append(1) or (len(calls) > 1 and real(fd, p))
    )
    monkeypatch.setattr(netoutbox, "_read_lines", lambda p: set())
    netoutbox._append(iso.cfg, "h", rec)  # the write after a stop
    lines = [ln for ln in open(netoutbox._file(iso.cfg, "h")) if rid in ln]
    assert len(lines) == 1  # written once; the re-write was skipped: the id is closed
    # and inside the journal a queue row that follows its close is ignored too:
    netoutbox._append(iso.cfg, "h", {"op": "close", "id": rid, "rc": 0, "ts": time.time()})
    netoutbox._append(iso.cfg, "h", rec)
    assert netoutbox.pending(iso.cfg, "h") == []


def test_net_10n_a_foreign_hosts_lease_is_not_judged_by_a_local_pid(iso, monkeypatch):
    """M24h #2: the holder's pid is only meaningful on its own host. A lease from another host
    (even with a pid that is dead here) runs to its TTL; a missing host keeps the local check."""
    own = netoutbox.queue(iso.cfg, "h", _row(1, "mine"), leased=True)
    path = netoutbox._file(iso.cfg, "h")
    rows = [json.loads(ln) for ln in open(path)]
    rows[0].update(lease_pid=2**22 + 12345, lease_start="1", lease_host="some-other-host")
    open(path, "w").write("".join(json.dumps(r) + "\n" for r in rows))
    seen: list[str] = []
    hop = lambda r: seen.append(r["id"]) or (0, "")  # noqa: E731
    assert netoutbox.drain(iso.cfg, "h", hop) == ({}, False) and seen == []  # foreign: leased
    rows[0]["lease_host"] = socket.gethostname()  # same host, dead pid: taken over at once
    open(path, "w").write("".join(json.dumps(r) + "\n" for r in rows))
    assert netoutbox.drain(iso.cfg, "h", hop) == ({own: 0}, False)


def test_net_10j_an_unreachable_direct_hop_releases_the_lease(iso):
    own = netoutbox.queue(iso.cfg, "h", _row(1, "mine"))
    fd = os.open(netoutbox._file(iso.cfg, "h") + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert netoutbox.drain(iso.cfg, "h", lambda r: None, own=own) == ({}, True)
    finally:
        os.close(fd)
    seen = []
    assert netoutbox.drain(iso.cfg, "h", lambda r: seen.append(r["id"]) or (0, ""))[0] == {own: 0}
    assert seen == [own]  # retryable at once, not after the lease


def test_net_10c_a_row_still_queued_is_still_rc9_and_old_verdicts_expire(iso, monkeypatch):
    monkeypatch.setattr(remote, "_drain", lambda cfg, host, own="": ({}, False))
    monkeypatch.setattr(remote, "spawn_retrier", lambda *a: None)
    assert remote.send(iso.cfg, "h", "mine", "hi") == errors.EXIT_QUEUED
    # a verdict older than CLOSE_KEEP is no longer answered, and the next close prunes it
    sid = netoutbox.queue(iso.cfg, "h", _row(1))
    netoutbox._close(iso.cfg, "h", sid, 0)
    assert netoutbox.closed_rc(iso.cfg, "h", sid) == 0
    monkeypatch.setattr(netoutbox, "CLOSE_KEEP", -1.0)
    assert netoutbox.closed_rc(iso.cfg, "h", sid) is None
    netoutbox._close(iso.cfg, "h", netoutbox.new_id(), 0)
    assert len(netoutbox._read_path(netoutbox._done_file(iso.cfg, "h"))) == 1


def test_net_10_queue_is_durable_ordered_and_compacts(iso):
    ids = [netoutbox.queue(iso.cfg, "h", _row(i)) for i in range(3)]
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == ids
    assert netoutbox.pending_hosts(iso.cfg) == ["h"]
    assert oct(os.stat(netoutbox._file(iso.cfg, "h")).st_mode & 0o777) == "0o600"
    # garbage lines (a torn write) and unknown ops are skipped, never fatal
    with open(netoutbox._file(iso.cfg, "h"), "a") as fh:
        fh.write('not json\n[1]\n{"op": "future-op", "id": "x"}\n')
    assert len(netoutbox.pending(iso.cfg, "h")) == 3
    seen = []
    done, down = netoutbox.drain(iso.cfg, "h", lambda r: seen.append(r["msg"]) or (0, ""))
    assert seen == ["m0", "m1", "m2"] and set(done.values()) == {0} and not down
    assert os.path.getsize(netoutbox._file(iso.cfg, "h")) == 0  # compacted
    assert netoutbox.pending_hosts(iso.cfg) == []
    assert netoutbox.pending(iso.cfg, "nohost") == []


def test_net_11_unreachable_stops_the_pass_and_keeps_order(iso):
    ids = [netoutbox.queue(iso.cfg, "h", _row(i)) for i in range(3)]
    calls = []

    def hop(row):
        calls.append(row["msg"])
        return None if row["msg"] == "m1" else (0, "")

    done, down = netoutbox.drain(iso.cfg, "h", hop)
    assert done == {ids[0]: 0} and down
    assert calls == ["m0", "m1"]  # m2 never overtakes m1
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == ids[1:]


def test_net_12_transient_refusals_never_close_a_promised_row(iso):
    """THE M10 DEFECT: five rc-3 blips from a REAL target used to drop a message the caller was
    promised (rc 9). A transient answer now keeps the row however often it comes."""
    first = netoutbox.queue(iso.cfg, "h", _row(0))
    for _ in range(12):
        done, _down = netoutbox.drain(iso.cfg, "h", lambda r: (errors.EXIT_FAILED, "target busy"))
        assert done == {}
    row = netoutbox.pending(iso.cfg, "h")[0]
    assert row["id"] == first and row["last_detail"] == "target busy"
    for rc in (errors.EXIT_BLOCKED, errors.EXIT_NEEDS_LOGIN, errors.EXIT_CONTESTED):
        assert netoutbox.drain(iso.cfg, "h", lambda r, rc=rc: (rc, "x"))[0] == {}
    assert netoutbox.failed(iso.cfg, "h") == []
    assert netoutbox.drain(iso.cfg, "h", _hop_ok)[0] == {first: 0}  # blip over: delivered


def test_net_13_an_error_closes_the_own_row_and_reraises(iso):
    mine = netoutbox.queue(iso.cfg, "h", _row(0))

    def boom(row):
        raise CctError("hop wedged", errors.EXIT_FAILED)

    with pytest.raises(CctError, match="hop wedged"):
        netoutbox.drain(iso.cfg, "h", boom, own=mine)
    assert netoutbox.pending(iso.cfg, "h") == []  # the caller got the error: not replayed


def test_net_13b_a_deadline_on_the_own_row_leaves_it_queued(iso):
    """W3: the remote may still type a row whose hop hit the sender-side deadline. Closing it
    would invite a retype from the caller; it stays queued and the id dedupes the replay."""
    mine = netoutbox.queue(iso.cfg, "h", _row(0))

    def deadline(row):
        e = CctError("hop deadline", errors.EXIT_UNCONFIRMED)
        e.deadline = True
        raise e

    with pytest.raises(CctError) as ei:
        netoutbox.drain(iso.cfg, "h", deadline, own=mine)
    assert ei.value.exit_code == errors.EXIT_UNCONFIRMED
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [mine]


def _deadline(row):
    e = CctError("hop deadline", errors.EXIT_UNCONFIRMED)
    e.deadline = True
    raise e


def test_net_13c_a_deadline_on_a_row_that_is_not_ours_stays_queued(iso):
    """The remote may or may not type it: rc 5 here would make _settle close it as delivered
    (queued messages on a wedged host lost without being typed)."""
    row = netoutbox.queue(iso.cfg, "h", _row(0))
    done, _ = netoutbox.drain(iso.cfg, "h", _deadline)
    assert done == {}
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [row]


def test_net_13d_an_earlier_rows_deadline_keeps_it_and_the_later_own_row_queued(iso):
    first = netoutbox.queue(iso.cfg, "h", _row(0))
    mine = netoutbox.queue(iso.cfg, "h", _row(1))
    hopped = []

    def hop(row):
        hopped.append(row["id"])
        return _deadline(row)

    done, _ = netoutbox.drain(iso.cfg, "h", hop, own=mine)
    assert done == {} and hopped == [first]
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [first, mine]


def test_net_14_an_error_on_an_earlier_row_is_a_transient_refusal(iso):
    first = netoutbox.queue(iso.cfg, "h", _row(0))

    def boom(row):
        raise CctError("contract mismatch", errors.EXIT_FAILED)

    assert netoutbox.drain(iso.cfg, "h", boom)[0] == {}  # not raised into an unrelated caller
    assert netoutbox.pending(iso.cfg, "h")[0]["id"] == first


def test_net_15_permanent_refusal_fails_loudly_and_does_not_block(iso):
    """Target unknown there / usage error: failed ONCE, sender notified, kept visible, and the
    ghost head row does not hold up later rows to the same (reachable) host."""
    ghost = netoutbox.queue(iso.cfg, "h", _row(0, "ghost"))
    good = netoutbox.queue(iso.cfg, "h", _row(1, "real"))
    notices = []

    def hop(row):
        if row["name"] == "ghost":
            return (errors.EXIT_FAILED, "x is not live and has no mapping uuid to resume from")
        return (0, "")

    done, down = netoutbox.drain(
        iso.cfg, "h", hop, notify=lambda r, why: notices.append((r["id"], why))
    )
    assert done == {ghost: errors.EXIT_FAILED, good: 0} and not down
    assert [n[0] for n in notices] == [ghost] and "refused for good" in notices[0][1]
    assert netoutbox.pending(iso.cfg, "h") == []
    assert [f["id"] for f in netoutbox.failed(iso.cfg, "h")] == [ghost]  # still in `cct outbox`
    assert netoutbox.is_permanent(errors.EXIT_USAGE, "")
    assert not netoutbox.is_permanent(errors.EXIT_FAILED, "busy")
    assert netoutbox.is_permanent(errors.EXIT_FAILED, "cct send: no such agent 'x'")


def test_net_16_transient_head_blocks_only_its_own_target(iso):
    a1 = netoutbox.queue(iso.cfg, "h", _row(0, "a"))
    a2 = netoutbox.queue(iso.cfg, "h", _row(1, "a"))
    b1 = netoutbox.queue(iso.cfg, "h", _row(2, "b"))

    def hop(row):
        return (errors.EXIT_FAILED, "busy") if row["name"] == "a" else (0, "")

    done, _down = netoutbox.drain(iso.cfg, "h", hop)
    assert done == {b1: 0}  # b flows; a2 waits behind a1 (per-target order)
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [a1, a2]


def test_net_16b_a_foreground_pass_delivers_only_what_its_own_row_needs(iso):
    """M24 #1: order is per TARGET, so a send hops the earlier rows of ITS target and itself,
    then stops; other targets' backlog stays queued for the background retrier."""
    a1 = netoutbox.queue(iso.cfg, "h", _row(0, "a"))
    b1 = netoutbox.queue(iso.cfg, "h", _row(1, "b"))
    b2 = netoutbox.queue(iso.cfg, "h", _row(2, "b"))
    a2 = netoutbox.queue(iso.cfg, "h", _row(3, "a"))
    own = netoutbox.queue(iso.cfg, "h", _row(4, "a"))
    hopped = []

    def hop(row):
        hopped.append(row["id"])
        return (0, "")

    done, down = netoutbox.drain(iso.cfg, "h", hop, own=own)
    assert hopped == [a1, a2, own] and not down  # target a in order, own last, nothing else
    assert done == {a1: 0, a2: 0, own: 0}
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [b1, b2]
    hopped.clear()
    done, _ = netoutbox.drain(iso.cfg, "h", hop)  # a background pass still drains everything
    assert hopped == [b1, b2] and set(done) == {b1, b2}
    # an own row that is not in the journal (already closed elsewhere): nothing to do (M24c)
    netoutbox.queue(iso.cfg, "h", _row(5, "c"))
    assert netoutbox.drain(iso.cfg, "h", hop, own="0" * 32)[0] == {}


def test_net_16c_a_send_with_a_backlog_returns_after_its_own_and_hands_the_rest_on(
    iso, monkeypatch
):
    """M24 #1 at the send level: rc is its own, the other targets' rows are NOT hopped by this
    call, and a retrier is started for them; with no backlog left no retrier is spawned."""
    hopped, spawned = [], []

    def fake_hop(cfg, host, row, state, own=False):
        hopped.append(row["name"])
        return (0, "")

    monkeypatch.setattr(remote, "_hop", fake_hop)
    monkeypatch.setattr(remote, "spawn_retrier", lambda cfg, host: spawned.append(host))
    for i in range(4):
        netoutbox.queue(iso.cfg, "h", _row(i, "other"))
    assert remote.send(iso.cfg, "h", "mine", "hi") == 0
    assert hopped == ["mine"] and spawned == ["h"]
    assert len(netoutbox.pending(iso.cfg, "h")) == 4
    netoutbox.drain(iso.cfg, "h", _hop_ok)  # the retrier's job
    hopped.clear()
    spawned.clear()
    assert remote.send(iso.cfg, "h", "mine", "again") == 0
    assert hopped == ["mine"] and spawned == []


def test_net_17_age_cap_fails_loudly_never_before(iso, monkeypatch):
    young = netoutbox.queue(iso.cfg, "h", _row(0))
    old = netoutbox.queue(iso.cfg, "h", _row(1))
    notices = []
    real = time.time
    # only `old` is past MAX_AGE: rewrite its queue ts in place
    p = netoutbox._file(iso.cfg, "h")
    rows = [json.loads(x) for x in open(p).read().splitlines()]
    for r in rows:
        if r["id"] == old:
            r["ts"] = real() - netoutbox.MAX_AGE - 5
    open(p, "w").write("".join(json.dumps(r) + "\n" for r in rows))
    done, down = netoutbox.drain(
        iso.cfg, "h", lambda r: None, notify=lambda r, why: notices.append((r["id"], why))
    )
    assert down and done == {}
    assert [n[0] for n in notices] == [old] and "over 24 h" in notices[0][1]
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [young]
    assert [f["id"] for f in netoutbox.failed(iso.cfg, "h")] == [old]


def test_net_18_failed_rows_age_out_of_the_listing(iso):
    ghost = netoutbox.queue(iso.cfg, "h", _row(0))
    netoutbox.drain(iso.cfg, "h", lambda r: (errors.EXIT_USAGE, "bad"))
    p = netoutbox._file(iso.cfg, "h")
    rows = [json.loads(x) for x in open(p).read().splitlines()]
    for r in rows:
        if r["op"] == "fail":
            r["ts"] = time.time() - netoutbox.FAIL_KEEP - 5
    open(p, "w").write("".join(json.dumps(r) + "\n" for r in rows))
    assert netoutbox.failed(iso.cfg, "h") == []
    other = netoutbox.queue(iso.cfg, "h", _row(1))
    netoutbox.drain(iso.cfg, "h", _hop_ok)  # compaction drops the stale failure
    assert ghost not in open(p).read() and other not in [
        r["id"] for r in netoutbox.pending(iso.cfg, "h")
    ]


def test_net_19_seen_ids_record_only_entered_rcs_and_leave_the_live_file(iso, monkeypatch):
    sid = netoutbox.new_id()
    assert netoutbox.valid_id(sid) and not netoutbox.valid_id("x") and not netoutbox.valid_id(5)
    for rc in (errors.EXIT_BLOCKED, errors.EXIT_FAILED, errors.EXIT_CONTESTED):
        netoutbox.mark_seen(iso.cfg, sid, rc)
    assert netoutbox.seen_rc(iso.cfg, sid) is None  # nothing was typed: a replay may try again
    netoutbox.mark_seen(iso.cfg, sid, errors.EXIT_UNCONFIRMED)
    assert netoutbox.seen_rc(iso.cfg, sid) == errors.EXIT_UNCONFIRMED
    old = netoutbox.new_id()
    with open(netoutbox._seen_path(iso.cfg), "a") as fh:
        fh.write(json.dumps({"id": old, "rc": 0, "ts": 1}) + "\n")
    assert netoutbox.seen_rc(iso.cfg, old) == 0
    netoutbox.mark_seen(iso.cfg, netoutbox.new_id(), 0)  # an append: nothing is pruned yet (S5)
    assert netoutbox.seen_rc(iso.cfg, old) == 0
    monkeypatch.setattr(netoutbox, "SEEN_COMPACT_BYTES", 0)  # past the size: the write compacts
    netoutbox.mark_seen(iso.cfg, netoutbox.new_id(), 0)
    assert old not in open(netoutbox._seen_path(iso.cfg)).read()
    assert netoutbox.seen_rc(iso.cfg, old) == 0  # left the live file, still remembered
    assert netoutbox.seen_rc(iso.cfg, sid) == errors.EXIT_UNCONFIRMED


def test_net_20_rc9_is_published_next_to_the_ladder():
    assert errors.EXIT_QUEUED == 9
    assert "9 QUEUED" in errors.__doc__


# ── cct-19: end to end ──────────────────────────────────────────────────────────────────────────
@pytest.mark.integration
def test_net_21_lost_ack_replays_to_one_typing(iso):
    """THE REAL LOST-ACK CASE (M10 caveat 5): the remote TYPES the message, then the link dies
    before the verdict returns (ssh 255 AFTER the remote ran). The sender holds it pending; the
    replay carries the same id; the pane sees it exactly once."""
    name, uuid = spawn_ready(iso, "ack")
    script = Path(iso.state_dir, "ack-ssh")
    flag = Path(iso.state_dir, "drop-ack")
    flag.write_text("")
    script.write_text(
        "#!/usr/bin/env python3\nimport os, shlex, subprocess, sys\n"
        "args = shlex.split(sys.argv[-1])\npre = {}\n"
        "while args[0] != 'cct':\n"
        "    k, _, v = args.pop(0).partition('=')\n    pre[k] = v\n"
        f"r = subprocess.run([{CCT_BIN!r}, *args[1:]], env={{**os.environ, **pre}})\n"
        f"if args[1] == 'send' and os.path.exists({str(flag)!r}):\n"
        "    sys.stderr.write('Connection to peer closed by remote host.\\n')\n"
        "    sys.exit(255)\n"  # typed on the remote, but the verdict never came back
        "sys.exit(r.returncode)\n"
    )
    script.chmod(0o755)
    env = {"CCT_SSH": str(script)}
    r = send(iso, f"peer:{name}", "typed once", env=env, check=errors.EXIT_QUEUED)
    assert "unreachable" in r.stderr
    assert len(arrivals(iso, uuid, "typed once")) == 1  # it DID land, the sender just can't know
    assert len(netoutbox.pending(iso.cfg, "peer")) == 1
    flag.unlink()  # link healthy again
    iso.run("outbox", "--flush", env=env, check=0)
    assert netoutbox.pending(iso.cfg, "peer") == []
    assert len(arrivals(iso, uuid, "typed once")) == 1  # the replay was deduped, not retyped


@pytest.mark.integration
def test_net_22_dead_link_costs_one_ssh_attempt(iso):
    """M10: a send into a dead link blocked ~9.2 s (two version probes + the hop, 3 s each).
    The first probe's ssh rc 255 now ends the attempt: exactly ONE ssh invocation."""
    env = {"CCT_SSH": iso.ssh_recorder(exit_code=255)}
    send(iso, "peer:whoever", "x", env=env, check=errors.EXIT_QUEUED)
    assert len(iso.ssh_argv_lines()) == 1


@pytest.mark.integration
def test_net_23_up_host_behind_a_refused_head_is_not_called_unreachable(iso):
    """A fresh send queued behind an earlier message the (live) host keeps refusing says so —
    it must not claim the host is unreachable; a permanently dead head row does not block it."""
    name, uuid = spawn_ready(iso, "head")
    env, _down = _link(iso)
    ghost = netoutbox.queue(
        iso.cfg, "peer", {"name": "nosuch-ghost", "msg": "g", "origin": "", "high": False}
    )
    send(iso, f"peer:{name}", "behind ghost", env=env, check=0)  # another target: ours flows now
    assert len(arrivals(iso, uuid, "behind ghost")) == 1
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "peer")] == [ghost]  # M24 #1: not hopped
    iso.run("outbox", "--flush", env=env, check=0)  # the background pass: ghost fails for good
    assert [f["id"] for f in netoutbox.failed(iso.cfg, "peer")] == [ghost]
    listing = json.loads(iso.run("outbox", "--json", check=0).stdout)
    assert [q["state"] for q in listing["queued"]] == ["failed"]
    assert "FAILED" in iso.run("outbox", check=0).stdout
    # transient head: the same name keeps being refused -> the fresh send is queued behind it
    head = netoutbox.queue(iso.cfg, "peer", {"name": name, "msg": "h", "origin": "", "high": False})
    with open(netoutbox._file(iso.cfg, "peer"), "a") as fh:
        fh.write(json.dumps({"op": "note", "id": head, "rc": 3, "detail": "busy"}) + "\n")
    busy = {"CCT_SSH": iso.ssh_recorder(per_arg={"cct send": (3, "target busy\n")})}
    r = send(iso, f"peer:{name}", "queued behind", env=busy, check=errors.EXIT_QUEUED)
    assert "still being refused (the host is up)" in r.stderr and "unreachable" not in r.stderr
    flush = iso.run("outbox", "--flush", env=busy, check=0).stdout
    assert "is up but" in flush and "target busy" in flush  # not "unreachable"


@pytest.mark.integration
def test_net_24_failure_notifies_the_sender_and_leaves_a_bus_row(iso):
    sender, suuid = spawn_ready(iso, "snd")
    env, _down = _link(iso)
    # a queued message from `sender` to a target that does not exist on the peer
    netoutbox.queue(
        iso.cfg,
        "peer",
        {"name": "nosuch-ghost", "msg": "lost?", "origin": f"{sender}@{iso.cfg.host_label}"},
    )
    iso.run("outbox", "--flush", env=env, check=0)
    assert any("NOT delivered" in t and "nosuch-ghost" in t for t in _texts(iso, suuid))
    assert any('"status": "undelivered-final"' in ln for ln in iso.bus_lines())


@pytest.mark.integration
def test_net_25_outbox_warns_when_rows_age(iso):
    env, down = _link(iso)
    down.write_text("")
    send(iso, "peer:aged", "old news", env=env, check=errors.EXIT_QUEUED)
    out = iso.run("outbox", env={"CCT_OUTBOX_WARN_MIN": "0"}, check=0).stdout
    assert "WARNING: 1 queued" in out
    quiet = iso.run("outbox", env={"CCT_OUTBOX_WARN_MIN": "junk"}, check=0).stdout
    assert "WARNING" not in quiet  # junk falls back to 10 min; a fresh row is not old
    assert json.loads(iso.run("outbox", "--json", check=0).stdout)["warning"] == ""


# ── the background retrier ──────────────────────────────────────────────────────────────────────
@pytest.mark.integration
def test_net_26_retrier_delivers_by_itself_after_the_link_returns(iso):
    name, uuid = spawn_ready(iso, "retry")
    env, down = _link(iso)
    down.write_text("")
    send(iso, f"peer:{name}", "by itself", env=env, check=errors.EXIT_QUEUED)
    down.unlink()
    r = iso.run(
        "outbox",
        "--retry",
        "peer",
        env={**env, "CCT_OUTBOX_RETRY_BASE": "0.2"},
        timeout=60,
        check=0,
    )
    assert r.returncode == 0
    assert len(arrivals(iso, uuid, "by itself")) == 1
    assert netoutbox.pending(iso.cfg, "peer") == []


def test_net_27_retry_loop_backs_off_is_a_singleton_and_stops(iso):
    netoutbox.queue(iso.cfg, "h", _row(0))
    waits = []
    cfg = iso.cfg

    def sleeper(secs):
        waits.append(secs)
        if len(waits) == 8:  # link "comes back" during the 4th nap (slices: 1+2+4 precede it)
            netoutbox.drain(cfg, "h", _hop_ok)

    # unreachable hosts: remote._drain -> version_handshake -> stub ssh down
    env = {"CCT_SSH": iso.ssh_recorder(exit_code=255)}
    cfg2 = dataclasses.replace(cfg, env={**cfg.env, **env}, process_env={**cfg.process_env, **env})
    assert remote.retry_loop(cfg2, "h", sleep=sleeper, base=1, cap=4) == 4
    assert waits == [1] * 11  # naps 1, 2, 4, 4 s in 1 s slices (exponential, capped)
    # a second instance while one holds the lock is a no-op
    netoutbox.queue(cfg, "h", _row(1))
    fd = os.open(netoutbox.retry_lock_path(cfg, "h"), os.O_WRONLY | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert remote.retry_loop(cfg2, "h", sleep=sleeper) == 0
    finally:
        os.close(fd)
    # the outbox directory vanishing ends the loop (a torn-down sandbox leaks no process)
    gone = dataclasses.replace(cfg2, outbox_dir=os.path.join(cfg.outbox_dir, "gone"))
    netoutbox.queue(gone, "h", _row(2))
    assert (
        remote.retry_loop(
            gone, "h", sleep=lambda s: shutil.rmtree(gone.outbox_dir, ignore_errors=True)
        )
        == 0
    )

    # version_handshake keeps its old contract for every other caller: a dead link reads as "".
    assert remote.version_handshake(cfg2, "h") == ""


def test_net_28_spawn_retrier_is_gated_and_detached(iso, monkeypatch):
    calls = []
    monkeypatch.setattr(remote.subprocess, "Popen", lambda argv, **kw: calls.append((argv, kw)))
    remote.spawn_retrier(iso.cfg, "h")  # the sandbox sets CCT_OUTBOX_RETRY=0
    assert calls == []
    on = dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_OUTBOX_RETRY": "1"})
    remote.spawn_retrier(on, "h")
    ((argv, kw),) = calls
    assert argv[1:] == ["outbox", "--retry", "h"] and kw["start_new_session"] is True

    def boom(argv, **kw):
        raise OSError("no exec")

    monkeypatch.setattr(remote.subprocess, "Popen", boom)
    remote.spawn_retrier(on, "h")  # a spawn failure never breaks the send


# ── cct-25: M11 follow-ups ──────────────────────────────────────────────────


def _down_cfg(iso, **extra):
    env = {"CCT_SSH": iso.ssh_recorder(exit_code=255), **extra}
    return dataclasses.replace(
        iso.cfg, env={**iso.cfg.env, **env}, process_env={**iso.cfg.process_env, **env}
    )


def test_net_29_warm_master_dies_fast_and_a_dead_link_drops_it(iso, tmp_path):
    """A reused master has no connect timeout: its keepalive IS the hop's bound (M11: 55-60 s)."""
    import socket

    log = tmp_path / "ssh.log"
    exe = tmp_path / "fakessh"
    exe.write_text(f'#!/bin/sh\necho "$@" >> {log}\nexit 255\n')
    exe.chmod(0o755)
    cfg = dataclasses.replace(
        iso.cfg,
        cct_dir=str(tmp_path / "c"),
        env={**iso.cfg.env, "CCT_SSH_MUX": "on", "CCT_SSH": str(exe)},
    )
    sock = remote._mux_path(cfg, "h")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock)
    srv.listen(1)
    try:
        warm = remote.ssh_argv(cfg, "h", ["peek", "a"])
        assert "ConnectTimeout=2" in warm  # the fresh-connection fallback of a dead master: 2 s
        assert remote.run(cfg, "h", ["peek", "a"]).returncode == 255  # warm hop, link dead
    finally:
        srv.close()
    lines = log.read_text().splitlines()
    assert any("-O exit" in ln and f"ControlPath={sock}" in ln for ln in lines)  # master told off
    assert not os.path.exists(sock)  # and its socket gone: the next attempt goes cold (3 s bound)
    # a cold 255 has no master to drop
    n = len(lines)
    assert remote.run(cfg, "h", ["peek", "a"]).returncode == 255
    assert len(log.read_text().splitlines()) == n + 1
    # the master that ensure_master spawns dies in ~6 s of silence, not ~60 s
    cfg2 = dataclasses.replace(cfg, env={**cfg.env, "CCT_SSH": str(exe)})
    remote.ensure_master(cfg2, "h2")
    spawn = next(ln for ln in _wait(log, n + 2) if "ControlMaster=yes" in ln)
    assert "ServerAliveInterval=1" in spawn and "ServerAliveCountMax=2" in spawn
    # drop_master with no private dir available is a no-op
    remote.drop_master(dataclasses.replace(cfg, cct_dir="/proc/none"), "h")


def test_net_30_kick_resets_the_backoff(iso):
    netoutbox.queue(iso.cfg, "h", _row(0))
    cfg = _down_cfg(iso)
    waits = []

    def sleeper(secs):
        waits.append(secs)
        if len(waits) == 3:  # during the 4 s nap of pass 3: a send proved the host up
            remote.netoutbox.kick(cfg, "h")
        if len(waits) == 9:
            netoutbox.drain(cfg, "h", _hop_ok)

    assert remote.retry_loop(cfg, "h", sleep=sleeper, base=1, cap=8) >= 3
    # naps run in <=1 s slices; the first nap (1) and the second (2 slices) precede the kick
    assert waits[:3] == [1, 1, 1] and waits[3] == 1  # after the kick the wait starts over at base
    assert netoutbox.kick(cfg, "nobody") is None  # no retrier: nothing written
    assert not os.path.exists(netoutbox._kick_path(cfg, "nobody"))


def test_net_31_orphans_get_a_retrier_again(iso, monkeypatch):
    spawned = []
    monkeypatch.setattr(remote, "spawn_retrier", lambda cfg, host: spawned.append(host))
    remote.revive_retriers(iso.cfg)  # no outbox dir at all
    netoutbox.queue(iso.cfg, "a", _row(0))
    netoutbox.queue(iso.cfg, "b", _row(0))
    netoutbox.drain(iso.cfg, "b", _hop_ok)  # b is empty: nothing to revive
    remote.revive_retriers(iso.cfg)
    assert spawned == ["a"]
    spawned.clear()
    monitor._net_replay(_down_cfg(iso), io.StringIO())  # the cron pass revives too
    assert spawned == ["a"]
    from cct import cli

    spawned.clear()
    cli._revive_outbox(iso.cfg, ["ls"])
    assert spawned == ["a"]
    spawned.clear()
    cli._revive_outbox(iso.cfg, ["outbox", "--retry", "a"])  # the retrier never recurses
    cli._revive_outbox(dataclasses.replace(iso.cfg, outbox_dir="/nonexistent"), ["ls"])
    assert spawned == []
    boom = dataclasses.replace(iso.cfg, outbox_dir=iso.cfg.outbox_dir)
    monkeypatch.setattr(remote, "revive_retriers", lambda c: 1 / 0)
    cli._revive_outbox(boom, ["ls"])  # best effort: never fails the user's verb


def test_net_31b_an_empty_journal_costs_no_revive(iso):
    from cct import cli

    net = os.path.join(iso.cfg.outbox_dir, "net")
    assert cli._net_journal_has_rows(iso.cfg) is False  # no directory
    os.makedirs(net)
    assert cli._net_journal_has_rows(iso.cfg) is False  # directory, no journal
    open(os.path.join(net, "e.jsonl"), "w").close()
    assert cli._net_journal_has_rows(iso.cfg) is False  # a sender once used the host: empty
    open(os.path.join(net, "x.done"), "w").write("x")
    assert cli._net_journal_has_rows(iso.cfg) is False  # only .jsonl counts
    open(os.path.join(net, "e.jsonl"), "w").write("{}\n")
    assert cli._net_journal_has_rows(iso.cfg) is True


def test_net_32_retrier_outlives_nothing_it_must_expire(iso):
    """No age cap on the loop: a row past 24 h is expired (sender told), never left pending."""
    old = netoutbox.queue(iso.cfg, "h", _row(0))
    p = netoutbox._file(iso.cfg, "h")
    rows = [json.loads(x) for x in open(p).read().splitlines()]
    rows[0]["ts"] = time.time() - netoutbox.MAX_AGE - 5
    open(p, "w").write("".join(json.dumps(r) + "\n" for r in rows))
    cfg = _down_cfg(iso)
    late = netoutbox.queue(cfg, "h", _row(1))  # younger: stays until ITS age, loop keeps going
    passes = []

    def sleeper(secs):
        passes.append(secs)
        if len(passes) == 2:  # a clock jump: the younger row is now past 24 h too
            rows = [json.loads(x) for x in open(p).read().splitlines()]
            for r in rows:
                if r["id"] == late:
                    r["ts"] = time.time() - netoutbox.MAX_AGE - 5
            open(p, "w").write("".join(json.dumps(r) + "\n" for r in rows))

    assert remote.retry_loop(cfg, "h", sleep=sleeper, base=1, cap=1) >= 2
    assert netoutbox.pending(cfg, "h") == []
    assert {f["id"] for f in netoutbox.failed(cfg, "h")} == {old, late}


def test_net_33_no_second_retrier_when_one_holds_the_lock(iso, monkeypatch):
    calls = []
    monkeypatch.setattr(remote.subprocess, "Popen", lambda argv, **kw: calls.append(argv))
    on = dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_OUTBOX_RETRY": "1"})
    os.makedirs(os.path.join(on.outbox_dir, "net"), mode=0o700, exist_ok=True)
    fd = os.open(netoutbox.retry_lock_path(on, "h"), os.O_WRONLY | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert netoutbox.retrier_alive(on, "h")
        remote.spawn_retrier(on, "h")
        assert calls == []  # not a process start just to lose the lock
    finally:
        os.close(fd)
    assert not netoutbox.retrier_alive(on, "h")
    remote.spawn_retrier(on, "h")
    assert len(calls) == 1


def test_net_34_same_target_send_stays_queued_behind_a_busy_pass(iso, monkeypatch, capsys):
    monkeypatch.setattr(netoutbox, "OWN_GRACE", 0.1)
    cfg = _down_cfg(iso)
    os.makedirs(os.path.join(cfg.outbox_dir, "net"), mode=0o700, exist_ok=True)
    netoutbox.queue(cfg, "h", _row(0, "a"))  # an EARLIER message to the same target is queued
    fd = os.open(netoutbox._file(cfg, "h") + ".lock", os.O_WRONLY | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)  # a retrier is mid-hop on a dead link (holds ~3 s)
    try:
        assert netoutbox.busy(cfg, "h")
        t0 = time.monotonic()
        rc = remote.send(cfg, "h", "a", "hello")
        assert time.monotonic() - t0 < 2
    finally:
        os.close(fd)
    assert rc == errors.EXIT_QUEUED
    assert "another delivery pass to 'h' is in progress" in capsys.readouterr().err
    assert [r["msg"] for r in netoutbox.pending(cfg, "h")][-1] == "hello"  # durable, in order
    assert not netoutbox.busy(cfg, "h")


# ── cct-31: M12 follow-ups ──────────────────────────────────────────────────


def test_net_35_timer_installs_and_removes_units(iso, tmp_path):
    log = tmp_path / "sysctl.log"
    exe = tmp_path / "fakectl"
    exe.write_text(f'#!/bin/sh\necho "$@" >> {log}\n[ -f {tmp_path}/fail ] && exit 1\nexit 0\n')
    exe.chmod(0o755)
    cfg = dataclasses.replace(
        iso.cfg,
        env={
            **iso.cfg.env,
            "CCT_SYSTEMCTL": str(exe),
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "CCT_DIR": iso.cfg.cct_dir,
        },
    )
    from cct import cli, outboxtimer

    assert cli._outbox_timer(cfg, "on") == 0
    d = outboxtimer.unit_dir(cfg)
    assert d == str(tmp_path / "xdg" / "systemd" / "user")
    svc = open(os.path.join(d, outboxtimer.SERVICE)).read()
    assert "outbox --revive" in svc and f'Environment="CCT_DIR={cfg.cct_dir}"' in svc
    assert "KillMode=process" in svc  # M13: systemd must not kill the detached retrier at exit
    assert "OnUnitActiveSec=60" in open(os.path.join(d, outboxtimer.TIMER)).read()
    assert "--user enable --now cct-outbox.timer" in log.read_text()
    assert cli._outbox_timer(cfg, "off") == 0
    assert not os.path.exists(os.path.join(d, outboxtimer.TIMER))
    (tmp_path / "fail").write_text("")  # systemctl refuses: say so, exit non-zero
    assert cli._outbox_timer(cfg, "on") == errors.EXIT_FAILED
    with pytest.raises(CctError, match=r"--timer takes on\|off"):
        cli._outbox_timer(cfg, "maybe")
    gone = dataclasses.replace(cfg, env={**cfg.env, "CCT_SYSTEMCTL": "/nonexistent/ctl"})
    assert outboxtimer._systemctl(gone, "x") == 1
    plain = dataclasses.replace(iso.cfg, env={"XDG_CONFIG_HOME": str(tmp_path / "x2")})
    assert "Environment=" not in outboxtimer.unit_texts(plain)[0]
    assert outboxtimer.unit_dir(dataclasses.replace(plain, env={})).endswith(".config/systemd/user")


def test_net_36_revive_verb_and_flag_wiring(iso, monkeypatch):
    from cct import cli

    seen = []
    monkeypatch.setattr(remote, "revive_retriers", lambda c: seen.append("revive"))
    assert cli.cmd_outbox(iso.cfg, ["--revive"]) == 0 and seen == ["revive"]
    monkeypatch.setattr(cli, "_outbox_timer", lambda c, how: seen.append(how) or 0)
    assert cli.cmd_outbox(iso.cfg, ["--timer", "off"]) == 0 and seen[-1] == "off"


def test_net_37_retrier_cap_is_6s_so_recovery_is_found_quickly():
    import inspect

    assert inspect.signature(remote.retry_loop).parameters["cap"].default == 6.0


@pytest.mark.integration
def test_net_38_remote_command_rerun_on_a_fallback_connection_types_once(iso):
    """The link drops AFTER the remote command started; ssh's fresh-connection fallback runs the
    SAME command again (same CCT_SEND_ID). The receiver's dedupe answers the second run."""
    name, uuid = spawn_ready(iso, "twice")
    script = Path(iso.state_dir, "twice-ssh")
    script.write_text(
        "#!/usr/bin/env python3\nimport os, shlex, subprocess, sys\n"
        "args = shlex.split(sys.argv[-1])\npre = {}\n"
        "while args[0] != 'cct':\n    k, _, v = args.pop(0).partition('=')\n    pre[k] = v\n"
        f"cmd = [{CCT_BIN!r}, *args[1:]]\nenv = {{**os.environ, **pre}}\n"
        "subprocess.run(cmd, env=env, capture_output=True)  # 1st run: typed, the verdict is lost\n"
        "r = subprocess.run(cmd, env=env, capture_output=True)  # the fallback re-runs it\n"
        "sys.stdout.buffer.write(r.stdout); sys.stderr.buffer.write(r.stderr)\n"
        "sys.exit(r.returncode)\n"
    )
    script.chmod(0o755)
    r = send(iso, f"peer:{name}", "ran twice", env={"CCT_SSH": str(script)}, check=0)
    assert r.returncode == 0
    assert len(arrivals(iso, uuid, "ran twice")) == 1  # typed ONCE
    assert netoutbox.pending(iso.cfg, "peer") == []


# ── cct-32: net-outbox audit findings O3/O4/O7/O8/O9 ─────────────────────────


def test_net_39_rc8_held_row_is_closed_not_retried_for_24h(iso):
    """O3: rc 8 is counted delivered by the receiver (dedupe); the sender must close it too."""
    mid = netoutbox.queue(iso.cfg, "h", _row(0))
    done, down = netoutbox.drain(iso.cfg, "h", lambda r: (errors.EXIT_HELD, "held by gate"))
    assert done == {mid: errors.EXIT_HELD} and not down
    assert netoutbox.pending(iso.cfg, "h") == []
    out = io.StringIO()
    remote._report("h", {mid: 8, "f" * 32: 3}, "", out)
    assert "HELD by the target's inbound gate" in out.getvalue()


def test_net_40_compaction_is_atomic(iso, monkeypatch):
    """O7: a kill between writing and installing the new journal loses nothing."""
    a = netoutbox.queue(iso.cfg, "h", _row(0))
    b = netoutbox.queue(iso.cfg, "h", _row(1))
    netoutbox.drain(iso.cfg, "h", lambda r: (0, "") if r["id"] == a else None)
    before = open(netoutbox._file(iso.cfg, "h")).read()

    def killed(src, dst):
        raise KeyboardInterrupt

    monkeypatch.setattr(netoutbox.os, "replace", killed)
    with pytest.raises(KeyboardInterrupt):
        netoutbox._compact(iso.cfg, "h")
    monkeypatch.undo()
    assert open(netoutbox._file(iso.cfg, "h")).read() == before  # old journal whole
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [b]
    netoutbox._compact(iso.cfg, "h")
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [b]
    assert not [f for f in os.listdir(netoutbox._dir(iso.cfg)) if ".tmp" in f]


def test_net_40b_compaction_moves_a_killed_runs_temp_file_aside(iso):
    """Finding 15: a killed run's `.tmp<pid>` is MOVED (not deleted) on the next compact."""
    netoutbox.queue(iso.cfg, "h", _row(0))
    stale = netoutbox._file(iso.cfg, "h") + ".tmp999999"
    open(stale, "w").write("half a row")
    netoutbox._compact(iso.cfg, "h")
    assert not os.path.exists(stale)
    scrap = os.path.join(iso.cfg.outbox_dir, "net-scrap")
    kept = os.listdir(scrap)
    assert len(kept) == 1 and kept[0].startswith("h.jsonl.tmp999999")
    assert open(os.path.join(scrap, kept[0])).read() == "half a row"
    assert len(netoutbox.pending(iso.cfg, "h")) == 1
    netoutbox._compact(iso.cfg, "h")  # nothing stale: the scrap dir is not touched again
    assert os.listdir(scrap) == kept


def test_net_43b_claim_wait_is_bounded(iso, monkeypatch):
    """Finding 15: a replay behind a stuck run of the same id gives up with a named, retryable
    refusal (rc 3) instead of blocking until the sender's ssh deadline."""
    import fcntl

    monkeypatch.setattr(netoutbox, "CLAIM_WAIT", 0.2)
    sid = netoutbox.new_id()
    d = os.path.join(iso.cfg.cct_dir, "send-claim")
    os.makedirs(d, exist_ok=True)
    fd = os.open(os.path.join(d, sid), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(CctError, match="still being delivered") as ei:
            netoutbox.claim(iso.cfg, sid).__enter__()
        assert ei.value.exit_code == errors.EXIT_FAILED
    finally:
        os.close(fd)
    with netoutbox.claim(iso.cfg, sid) as (state, _rc):  # released: the id is claimable again
        assert state == "new"


def test_net_41_interrupted_own_send_closes_its_row(iso):
    """O8: Ctrl-C / SIGTERM on a send must not leave a row that is delivered behind the
    caller's back after they re-send."""
    import signal
    import threading

    own = netoutbox.queue(iso.cfg, "h", _row(0))

    def ctrl_c(row):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        netoutbox.drain(iso.cfg, "h", ctrl_c, own=own)
    assert netoutbox.pending(iso.cfg, "h") == []

    own = netoutbox.queue(iso.cfg, "h", _row(1))
    old = signal.getsignal(signal.SIGTERM)

    def killed(row):
        os.kill(os.getpid(), signal.SIGTERM)  # the handler raises SystemExit right here

    with pytest.raises(SystemExit):
        netoutbox.drain(iso.cfg, "h", killed, own=own)
    assert netoutbox.pending(iso.cfg, "h") == [] and signal.getsignal(signal.SIGTERM) == old

    # an EARLIER row interrupted by Ctrl-C stays queued (it was never the caller's verdict)
    early = netoutbox.queue(iso.cfg, "h", _row(2))
    with pytest.raises(KeyboardInterrupt):
        netoutbox.drain(iso.cfg, "h", ctrl_c)
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [early]
    # off the main thread no handler is installed (signals are main-thread only) but it still works
    box = []
    own = netoutbox.queue(iso.cfg, "h2", _row(3))
    t = threading.Thread(
        target=lambda: box.append(netoutbox.drain(iso.cfg, "h2", _hop_ok, own=own))
    )
    t.start()
    t.join()
    assert box[0][0] == {own: 0}


@pytest.mark.integration
def test_net_42_send_to_another_target_keeps_its_verdict_while_a_pass_is_busy(iso, monkeypatch):
    """O9: an unrelated pass holds the host lock; this send must still get its real rc."""
    monkeypatch.setattr(netoutbox, "OWN_GRACE", 0.1)
    name, uuid = spawn_ready(iso, "busy")
    env, _down = _link(iso)
    os.makedirs(os.path.join(iso.cfg.outbox_dir, "net"), mode=0o700, exist_ok=True)
    fd = os.open(netoutbox._file(iso.cfg, "peer") + ".lock", os.O_WRONLY | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        r = send(iso, f"peer:{name}", "own verdict", env=env, check=0)
    finally:
        os.close(fd)
    assert r.returncode == 0  # the real answer, not rc 9
    assert len(arrivals(iso, uuid, "own verdict")) == 1
    assert netoutbox.pending(iso.cfg, "peer") == []
    # a dead link on the direct path: unreachable, stays queued
    cfg = _down_cfg(iso)
    fd = os.open(netoutbox._file(cfg, "h") + ".lock", os.O_WRONLY | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert remote.send(cfg, "h", "a", "x") == errors.EXIT_QUEUED
    finally:
        os.close(fd)
    assert [r["msg"] for r in netoutbox.pending(cfg, "h")] == ["x"]
    # a vanished own row (nothing to do)
    assert netoutbox._direct(cfg, "h", _hop_ok, "0" * 32, None) == ({}, False)


def test_net_43_claim_serialises_replays_of_one_id(iso):
    """O4: seen / new / died states of the receiver's per-id claim."""
    sid = netoutbox.new_id()
    with netoutbox.claim(iso.cfg, sid) as (state, _rc):
        assert state == "new"
        netoutbox.mark_seen(iso.cfg, sid, 0)
    with netoutbox.claim(iso.cfg, sid) as (state, rc):
        assert (state, rc) == ("seen", 0)
    # a refusal before typing keeps the id retryable
    sid2 = netoutbox.new_id()
    with (
        pytest.raises(CctError, match=r"^refused$"),
        netoutbox.claim(iso.cfg, sid2) as (state, _rc),
    ):
        raise errors.failed("refused")
    with netoutbox.claim(iso.cfg, sid2) as (state, _rc):
        assert state == "new"  # the refusal above released it
    # a run killed after claiming (marker left, never marked): the next replay is NOT typed again
    sid3 = netoutbox.new_id()
    d = os.path.join(iso.cfg.cct_dir, "send-claim")
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, sid3), "w").write("1")
    with netoutbox.claim(iso.cfg, sid3) as (state, rc):
        assert (state, rc) == ("died", 5)
    assert netoutbox.seen_rc(iso.cfg, sid3) == 5


def _crash_after_typing(iso, sid, exc):
    with netoutbox.claim(iso.cfg, sid):
        netoutbox.typing_started()
        netoutbox.typing_started()  # idempotent
        raise exc


def test_net_43c_a_crash_after_typing_is_recorded_not_retyped(iso):
    """M24b D2 ids 120/950: the sender died, the remote `cct send` typed, then raised on a closed
    pipe BEFORE mark_seen; the claim used to be released and the replay typed it again."""
    sid = netoutbox.new_id()
    with pytest.raises(BrokenPipeError):
        _crash_after_typing(iso, sid, BrokenPipeError("verdict write after the ssh session closed"))
    with netoutbox.claim(iso.cfg, sid) as (state, rc):
        assert (state, rc) == ("seen", 5)  # answered, NOT typed again
    # a delivered verdict carried by a CctError (rc 8) is recorded as is
    sid2 = netoutbox.new_id()
    with pytest.raises(CctError, match=r"^held$"), netoutbox.claim(iso.cfg, sid2) as (_s, _rc):
        raise CctError("held", errors.EXIT_HELD)
    assert netoutbox.seen_rc(iso.cfg, sid2) == errors.EXIT_HELD


def test_net_43e_a_crash_before_typing_stays_retryable(iso):
    """A non-CctError crash BEFORE the first keystroke typed nothing: the replay must retry, not be
    answered as delivered (silent loss). The stamp is what tells the two apart."""
    sid = netoutbox.new_id()
    with pytest.raises(RuntimeError), netoutbox.claim(iso.cfg, sid):
        raise RuntimeError("bug before anything was typed")
    with netoutbox.claim(iso.cfg, sid) as (state, _rc):
        assert state == "new"
    # the same crash after typing_started() is delivered, and typing_started() outside a claim
    # is a no-op
    netoutbox.typing_started()
    sid2 = netoutbox.new_id()
    with pytest.raises(RuntimeError):
        _crash_after_typing(iso, sid2, RuntimeError("crash after the first keystroke"))
    assert netoutbox.seen_rc(iso.cfg, sid2) == 5
    # killed (no handler ran) after the stamp: the marker says so
    sid3 = netoutbox.new_id()
    cm = netoutbox.claim(iso.cfg, sid3)
    cm.__enter__()
    netoutbox.typing_started()
    marker = os.path.join(iso.cfg.cct_dir, "send-claim", sid3)
    assert os.path.getsize(marker) == 1


def test_net_43d_seen_rc_never_reads_a_half_written_file(iso):
    """M24b D9 id 188: mark_seen truncates then writes in place; an unlocked reader caught it
    empty and missed a recorded id. The reader now waits on the file lock."""
    import threading

    sid = netoutbox.new_id()
    netoutbox.mark_seen(iso.cfg, sid, 0)
    fd = os.open(netoutbox._seen_path(iso.cfg), os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.ftruncate(fd, 0)  # a writer is mid-rewrite
    got = []
    t = threading.Thread(target=lambda: got.append(netoutbox.seen_rc(iso.cfg, sid)))
    t.start()
    t.join(0.3)
    assert t.is_alive(), "the reader must wait for the writer, not read the empty file"
    os.write(fd, json.dumps({"id": sid, "rc": 0, "ts": time.time()}).encode() + b"\n")
    os.close(fd)  # releases the lock
    t.join(5)
    assert got == [0]


@pytest.mark.integration
def test_net_44_concurrent_replays_of_one_id_type_once(iso):
    import threading

    name, uuid = spawn_ready(iso, "conc")
    sid = netoutbox.new_id()
    results = []

    def one():
        results.append(
            send(iso, name, "race", env={"CCT_SEND_ID": sid, "CCT_ROUTED": "1"}, check=0).returncode
        )

    ts = [threading.Thread(target=one) for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(arrivals(iso, uuid, "race")) == 1  # check-then-act no more
    assert results == [0, 0, 0]
    # a replay of a claimed-but-unfinished id (killed run) answers rc 5 through the real verb
    sid2 = netoutbox.new_id()
    d = os.path.join(iso.cfg.cct_dir, "send-claim")
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, sid2), "w").write("1")
    r = send(iso, name, "ghost", env={"CCT_SEND_ID": sid2, "CCT_ROUTED": "1"}, check=5)
    assert r.returncode == 5 and "never finished" in r.stderr
    assert arrivals(iso, uuid, "ghost") == []


def _user_systemd_ok():
    import subprocess

    try:
        r = subprocess.run(
            ["systemctl", "--user", "show-environment"], capture_output=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover  # platform-exclusive
        return False
    return r.returncode == 0


needs_user_systemd = pytest.mark.skipif(
    not _user_systemd_ok(), reason="needs a systemd user manager"
)


@needs_user_systemd
def test_net_44b_unit_runs_the_installed_cct_and_quotes_paths(iso, tmp_path):
    """Finding 14: a unit installed from a dev worktree must not pin that worktree, and a
    CCT_DIR / launcher path with a space, quote or % must stay ONE systemd word."""
    import dataclasses

    from cct import outboxtimer

    prod = tmp_path / "pr od" / "bin"
    prod.mkdir(parents=True)
    (prod / "cct").write_text("#!/bin/sh\n")
    (prod / "cct").chmod(0o755)
    bindir = tmp_path / "path"
    bindir.mkdir()
    (bindir / "cct").symlink_to(prod / "cct")  # ~/.local/bin/cct -> the prod checkout
    odd = str(tmp_path / 'a b"c%d')
    cfg = dataclasses.replace(
        iso.cfg, cct_dir=odd, env={**iso.cfg.env, "PATH": str(bindir), "CCT_DIR": odd}
    )
    svc = outboxtimer.unit_texts(cfg)[0]
    assert f'ExecStart="{prod / "cct"}" outbox --revive' in svc
    assert 'Environment="CCT_DIR=' + odd.replace('"', '\\"').replace("%", "%%") + '"\n' in svc
    # a PATH `cct` that is not a launcher, or no `cct` at all: this checkout's own launcher
    (bindir / "cct").unlink()
    (bindir / "other").write_text("")
    (bindir / "other").chmod(0o755)  # which() only offers executables
    (bindir / "cct").symlink_to(bindir / "other")
    own = os.path.abspath(os.path.join(os.path.dirname(outboxtimer.__file__), "..", "bin", "cct"))
    assert f'ExecStart="{own}"' in outboxtimer.unit_texts(cfg)[0]
    nopath = dataclasses.replace(cfg, env={**cfg.env, "PATH": str(tmp_path / "empty")})
    assert f'ExecStart="{own}"' in outboxtimer.unit_texts(nopath)[0]


@pytest.mark.integration
def _until(cond, secs, step=0.05):
    """Poll `cond` until true or `secs` pass; the answer. A bare `while ... sleep` loop in a test
    leaves its body uncovered whenever the machine is fast: a coverage RED that depends on speed."""
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return bool(cond())


def test_net_until_helper_polls_returns_early_and_times_out():
    assert _until(lambda: True, 1)
    ticks = []
    assert _until(lambda: len(ticks) > 1 or ticks.append(1), 2, step=0.01)  # true on the 3rd poll
    assert not _until(lambda: False, 0.05, step=0.01)


@needs_user_systemd
def test_net_45_real_systemd_unit_lets_the_detached_retrier_outlive_the_service(iso, tmp_path):
    """M13 PROOF on REAL systemd: queue to an unreachable peer, make no cct call, restore the
    link, and the generated service's retrier (started by `--revive`, detached) must survive the
    oneshot's exit and deliver. With the default KillMode=control-group it is killed at exit."""
    import subprocess

    from cct import outboxtimer

    name, uuid = spawn_ready(iso, "sd")
    env, down = _link(iso)
    down.write_text("")
    send(iso, f"peer:{name}", "orphan", env=env, check=errors.EXIT_QUEUED)
    assert [r["msg"] for r in netoutbox.pending(iso.cfg, "peer")] == ["orphan"]

    unit = f"cct-outbox-m13-{os.getpid()}"
    service, _timer = outboxtimer.unit_texts(iso.cfg)
    child = {**iso.cfg.child_env(), **env, "CCT_OUTBOX_RETRY": "1"}
    envlines = "".join(
        f"Environment={k}={shlex.quote(v)}\n" for k, v in child.items() if "\n" not in v
    )
    udir = Path(pwd.getpwuid(os.getuid()).pw_dir, ".config", "systemd", "user")
    udir.mkdir(parents=True, exist_ok=True)
    path = udir / f"{unit}.service"
    path.write_text(service.replace("[Service]\n", "[Service]\n" + envlines, 1))

    def ctl(*a):
        return subprocess.run(["systemctl", "--user", *a], capture_output=True, text=True)

    try:
        ctl("daemon-reload")
        # the oneshot runs while the link is down: it spawns the retrier and exits
        assert ctl("start", f"{unit}.service").returncode == 0
        # Every limit below only ends a broken run: a killed retrier never appears or delivers,
        # and a loaded host needs far longer than 5 s for a cold `cct` to take its lock
        assert _until(lambda: netoutbox.retrier_alive(iso.cfg, "peer"), 120)  # survived the exit
        down.unlink()  # link restored; NO cct call from us from here on
        assert _until(lambda: not netoutbox.pending(iso.cfg, "peer"), 180, step=0.5)
        # an unconfirmed send (rc 5) closes the row too: the transcript may land after it
        assert _until(lambda: any("orphan" in t for t in _texts(iso, uuid)), 60, step=0.5)
    finally:
        ctl("stop", f"{unit}.service")
        path.unlink(missing_ok=True)
        ctl("daemon-reload")


def test_net_46_cold_ssh_connect_timeout_defaults_to_2s(iso):
    """M13: the 2 s cap was only on the mux path; a COLD hop on a dead link paid 3 s. The default
    is 2 for both; an explicit CCT_SSH_CONNECT_TIMEOUT is still honoured (never above 3)."""
    cold = remote._ssh_base(iso.cfg)
    assert "ConnectTimeout=2" in cold
    three = dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_SSH_CONNECT_TIMEOUT": "3"})
    assert "ConnectTimeout=3" in remote._ssh_base(three)


def test_net_47_timer_warns_when_linger_is_off_and_revive_runs_once(
    iso, tmp_path, monkeypatch, capsys
):
    """M14 G2: `--timer on` says the exact enable-linger command when lingering is off (and
    changes nothing). M14: `cct outbox --revive` revives ONCE (main's hook skips it)."""
    from cct import cli, outboxtimer

    ctl = tmp_path / "ctl"
    ctl.write_text("#!/bin/sh\nexit 0\n")
    ctl.chmod(0o755)
    lc = tmp_path / "lc"

    def loginctl(out, rc=0):
        lc.write_text(f"#!/bin/sh\necho {out}\nexit {rc}\n")
        lc.chmod(0o755)

    cfg = dataclasses.replace(
        iso.cfg,
        env={
            **iso.cfg.env,
            "CCT_SYSTEMCTL": str(ctl),
            "CCT_LOGINCTL": str(lc),
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "USER": "someone",
        },
    )
    loginctl("no")
    assert cli._outbox_timer(cfg, "on") == 0
    err = capsys.readouterr().err
    assert "loginctl enable-linger someone" in err and "lingering is off" in err
    loginctl("yes")
    assert outboxtimer.linger(cfg) is True
    cli._outbox_timer(cfg, "on")
    assert "linger" not in capsys.readouterr().err
    loginctl("x", 1)
    assert outboxtimer.linger(cfg) is None  # unknown: say nothing
    gone = dataclasses.replace(cfg, env={**cfg.env, "CCT_LOGINCTL": "/nonexistent/lc"})
    assert outboxtimer.linger(gone) is None
    assert outboxtimer.user(dataclasses.replace(cfg, env={})) == "$USER"
    assert outboxtimer.user(dataclasses.replace(cfg, env={"LOGNAME": "ln"})) == "ln"

    seen = []
    monkeypatch.setattr(remote, "revive_retriers", lambda c: seen.append(1))
    os.makedirs(os.path.join(cfg.outbox_dir, "net"), exist_ok=True)
    open(os.path.join(cfg.outbox_dir, "net", "h.jsonl"), "w").write("{}\n")  # a row to revive
    cli._revive_outbox(cfg, ["outbox", "--revive"])
    assert seen == []  # the --revive handler does its own
    cli._revive_outbox(cfg, ["ls"])
    assert seen == [1]


def test_net_29_the_retrier_first_waits_a_beat_not_five_seconds(iso, monkeypatch):
    """M18: a row queued behind an in-flight send to the same pane must not sit out 5 s."""
    naps = []
    answers = iter([True, True, False, False])  # two passes, then nothing pending
    monkeypatch.setattr(netoutbox, "pending", lambda c, h: next(answers))
    monkeypatch.setattr(netoutbox, "nap", lambda c, h, secs, sleep: naps.append(secs) or False)
    monkeypatch.setattr(remote, "replay", lambda c, h, out: ({}, False))
    assert remote.retry_loop(iso.cfg, "h") == 2
    assert naps == [0.3, 0.6]  # the default base, then doubling
    import inspect

    assert inspect.signature(remote.retry_loop).parameters["base"].default == 0.3


def test_net_29b_the_retry_verb_uses_the_short_base_unless_the_env_says_otherwise(iso, monkeypatch):
    from cct import cli

    seen = []
    monkeypatch.setattr(remote, "retry_loop", lambda cfg, host, base: seen.append((host, base)))
    env = {k: v for k, v in iso.cfg.env.items() if k != "CCT_OUTBOX_RETRY_BASE"}
    cfg = dataclasses.replace(iso.cfg, env=env)
    cli._outbox_act(cfg, {"retry": "h"})
    cli._outbox_act(
        dataclasses.replace(cfg, env={**env, "CCT_OUTBOX_RETRY_BASE": "2"}), {"retry": "h"}
    )
    assert seen == [("h", 0.3), ("h", 2.0)]


@pytest.mark.integration
def test_net_40_a_leaked_send_id_without_a_hop_never_eats_a_send(iso):
    """Mac incident: CCT_SEND_ID sat in the tmux global env, so every agent's own sends hit the
    receiver dedupe ('already delivered', rc 5, NOT typed). No CCT_ROUTED = no hop = ordinary."""
    name, uuid = spawn_ready(iso, "leak")
    sid = netoutbox.new_id()
    send(iso, name, "first text", env={"CCT_SEND_ID": sid}, check=0)
    again = send(iso, name, "second text", env={"CCT_SEND_ID": sid}, check=0)
    assert "already delivered" not in again.stderr
    assert len(arrivals(iso, uuid, "first text")) == 1
    assert len(arrivals(iso, uuid, "second text")) == 1


def test_nob_claim_finalised_in_another_context_does_not_raise(iso):
    import contextvars

    cm = netoutbox.claim(iso.cfg, "ctxclaim0001")
    contextvars.Context().run(cm.__enter__)  # entered in one context ...
    cm.__exit__(None, None, None)  # ... finalised in this one: reset(token) raised ValueError
    assert netoutbox._ACTIVE.get() is None


def test_net_19b_mark_seen_appends_one_row_and_never_rewrites_the_file(iso):
    """S5: a relayed send used to parse and truncate+rewrite the whole store (140 KB on host-b)."""
    ids = [netoutbox.new_id() for _ in range(3)]
    netoutbox.mark_seen(iso.cfg, ids[0], 0)
    path = netoutbox._seen_path(iso.cfg)
    before, ino = open(path, "rb").read(), os.stat(path).st_ino
    netoutbox.mark_seen(iso.cfg, ids[1], 5)
    after = open(path, "rb").read()
    assert after.startswith(before) and after.count(b"\n") == before.count(b"\n") + 1
    assert os.stat(path).st_ino == ino  # the same file: appended, not replaced
    assert [netoutbox.seen_rc(iso.cfg, i) for i in ids] == [0, 5, None]


def test_net_19c_compaction_is_a_rename_so_a_crash_cannot_erase_the_dedupe_memory(iso, monkeypatch):
    """S5: the old rewrite (ftruncate, then write) lost every recorded id on a crash between the
    two, and in-flight replays then typed twice. Compaction writes a new file and renames it."""
    keep, stale = netoutbox.new_id(), netoutbox.new_id()
    netoutbox.mark_seen(iso.cfg, keep, 0)
    with open(netoutbox._seen_path(iso.cfg), "a") as fh:
        fh.write(json.dumps({"id": stale, "rc": 0, "ts": 1}) + "\n")
    monkeypatch.setattr(netoutbox, "SEEN_COMPACT_BYTES", 0)

    def boom(*a):
        raise OSError("disk gone between the temp write and the rename")

    with monkeypatch.context() as m:
        m.setattr(os, "replace", boom)
        with pytest.raises(OSError, match="disk gone"):
            netoutbox.mark_seen(iso.cfg, netoutbox.new_id(), 0)
    assert netoutbox.seen_rc(iso.cfg, keep) == 0 and netoutbox.seen_rc(iso.cfg, stale) == 0
    netoutbox.mark_seen(iso.cfg, netoutbox.new_id(), 0)  # now it compacts for real
    assert stale not in open(netoutbox._seen_path(iso.cfg)).read()
    assert netoutbox.seen_rc(iso.cfg, keep) == 0 and netoutbox.seen_rc(iso.cfg, stale) == 0


def test_net_19d_a_reader_that_locked_a_replaced_file_reopens_the_new_one(iso, monkeypatch):
    sid = netoutbox.new_id()
    netoutbox.mark_seen(iso.cfg, sid, 0)
    path = netoutbox._seen_path(iso.cfg)
    real_stat, calls = os.stat, []

    def stat_once_stale(p, *a, **k):
        r = real_stat(p, *a, **k)
        if p == path and not calls:  # the first look says another inode: as after a compaction
            calls.append(1)
            return os.stat_result((r[0], r[1] + 1, *r[2:]))
        return r

    monkeypatch.setattr(os, "stat", stat_once_stale)
    assert netoutbox.seen_rc(iso.cfg, sid) == 0 and calls == [1]


def test_net_19e_a_store_that_vanishes_between_open_and_stat_is_retried(iso, monkeypatch):
    """The path is gone when the lock holder looks at it (an unlink between open and stat): the
    descriptor is closed and the open is tried again, never a crash and never a stale answer."""
    sid = netoutbox.new_id()
    netoutbox.mark_seen(iso.cfg, sid, 0)
    path = netoutbox._seen_path(iso.cfg)
    real_stat, calls = os.stat, []

    def stat_vanished_once(p, *a, **k):
        if p == path and not calls:
            calls.append(1)
            raise FileNotFoundError(p)
        return real_stat(p, *a, **k)

    monkeypatch.setattr(os, "stat", stat_vanished_once)
    assert netoutbox.seen_rc(iso.cfg, sid) == 0 and calls == [1]


def test_net_44c_a_path_cct_under_another_name_is_not_the_units_launcher(iso, tmp_path):
    other = tmp_path / "other-tool"
    other.write_text("#!/bin/sh\n")
    other.chmod(0o755)
    (tmp_path / "cct").symlink_to(other)
    cfg = dataclasses.replace(iso.cfg, env={**iso.cfg.env, "PATH": str(tmp_path)})
    assert outboxtimer._exe(cfg) == entry_path()
