"""W6: every send record ends with an rc, and `done` stays `done` (replay never walks it back)."""

from __future__ import annotations

import json
import os
import threading

import pytest

from cct import outbox, sendledger
from cct.config import Config
from cct.jsonio import read_json

ID = "a" * 32


@pytest.fixture
def cfg(tmp_path):
    c = Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )
    os.makedirs(c.cct_dir, exist_ok=True)
    return c


def _join(threads):
    for t in threads:
        t.join(timeout=120)
    assert not any(t.is_alive() for t in threads), "a ledger updater is stuck"


def _open(cfg, mid=ID):
    sendledger.open_(cfg, mid, target="t", sender="s", kind="send", priority="normal")


def test_w6_01_a_wrapped_close_keeps_the_verdict_but_the_wrapper_owns_the_rc(cfg):
    _open(cfg)
    with sendledger.wrapped():
        sendledger.close(cfg, ID, "confirmed", 0)
    rec = sendledger.load(cfg, ID)
    assert "rc" not in rec and rec["rc_verdict"] == 0 and rec["state"] == "closed"


def test_w6_02_the_wrapped_caller_finish_still_wins(cfg):
    _open(cfg)
    with sendledger.wrapped():
        sendledger.close(cfg, ID, "confirmed", 0)
    sendledger.finish(cfg, ID, 5)
    assert sendledger.load(cfg, ID)["rc"] == 5


def test_w6_03_a_replayer_close_writes_rc_and_done(cfg):
    _open(cfg)
    sendledger.entered(cfg, ID)
    sendledger.close(cfg, ID, outbox.CONFIRMED, 0, replay=True)
    rec = sendledger.load(cfg, ID)
    assert rec["state"] == "done" and rec["rc"] == 0 and rec["outcome"] == outbox.CONFIRMED


def test_w6_04_entered_on_a_done_record_does_not_walk_it_back(cfg):
    _open(cfg)
    sendledger.finish(cfg, ID, 9)  # the caller saw QUEUED
    sendledger.entered(cfg, ID)  # a replayer types it later
    rec = sendledger.load(cfg, ID)
    assert rec["state"] == "done" and rec["rc"] == 9
    assert rec["replay"]["entered"] > 0 and "t_entered" not in rec


def test_w6_05_a_replay_close_on_a_done_record_adds_a_sub_record_only(cfg):
    _open(cfg)
    sendledger.finish(cfg, ID, 9)
    sendledger.entered(cfg, ID)
    sendledger.close(cfg, ID, outbox.CONFIRMED, 0, replay=True)
    rec = sendledger.load(cfg, ID)
    assert rec["state"] == "done" and rec["rc"] == 9 and "outcome" not in rec
    assert rec["replay"]["outcome"] == outbox.CONFIRMED and rec["replay"]["rc"] == 0


@pytest.mark.parametrize(
    ("outcome", "rc"),
    [
        (outbox.FOUND, 0),
        (outbox.CONFIRMED, 0),
        (outbox.QUEUED, 0),
        (outbox.UNCONFIRMED, 5),
        (outbox.UNKNOWN, 5),
    ],
)
def test_w6_06_outbox_replay_rc_table(outcome, rc):
    assert outbox.REPLAY_RC[outcome] == rc


def test_w6_07_outbox_close_for_a_replay_passes_the_table_rc_and_the_replay_flag(cfg, monkeypatch):
    seen = []
    monkeypatch.setattr(sendledger, "close", lambda *a, **k: seen.append((a[2:], k)))
    outbox.close(cfg, "t", ID, outbox.UNCONFIRMED, replay=True)
    outbox.close(cfg, "t", ID, "confirmed", 0)
    assert seen[0] == ((outbox.UNCONFIRMED, 5), {"replay": True})
    assert seen[1] == (("confirmed", 0), {"replay": False})


def test_w6_08_concurrent_updaters_of_one_record_lose_nothing(cfg):
    """Each updater has its own open file description, so flock excludes threads like processes."""
    _open(cfg)

    def poke(who):
        for i in range(25):
            sendledger._update(cfg, ID, **{f"poke{who}_{i}": i})

    threads = [threading.Thread(target=poke, args=(w,)) for w in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rec = sendledger.load(cfg, ID)
    assert sum(1 for k in rec if k.startswith("poke")) == 100


def test_w6_09_update_of_an_unknown_id_is_still_a_noop(cfg):
    sendledger._update(cfg, "b" * 32, rc=1)
    assert sendledger.load(cfg, "b" * 32) is None
    assert not os.path.exists(os.path.join(cfg.cct_dir, "sends"))  # and it made no directory


GONE = 2**22 + 12345  # above pid_max


def _closed_by_a_wrapped_sender(cfg, mid=ID):
    _open(cfg, mid)
    with sendledger.wrapped():
        sendledger.close(cfg, mid, "confirmed", 0)


def test_w6_10_settle_ends_a_dead_senders_record_with_its_verdict(cfg):
    _closed_by_a_wrapped_sender(cfg)
    assert sendledger.settle(cfg, ID)["state"] == "closed"  # this very process is alive
    sendledger._update(cfg, ID, pid="x")  # no usable pid: nothing can be proven
    assert sendledger.settle(cfg, ID)["state"] == "closed"
    sendledger._update(cfg, ID, pid=GONE)
    rec = sendledger.settle(cfg, ID)
    assert (rec["state"], rec["rc"]) == ("done", 0)
    assert sendledger.settle(cfg, ID) == rec  # done is final
    assert sendledger.settle(cfg, "b" * 32) is None


def test_w6_11_status_of_a_dead_senders_record_exits_with_the_verdict_not_queued(cfg, capsys):
    from cct import sendasync

    _closed_by_a_wrapped_sender(cfg)
    assert sendasync.status(cfg, ID, []) == sendasync.EXIT_QUEUED
    sendledger._update(cfg, ID, pid=GONE)
    assert sendasync.status(cfg, ID, []) == 0


def test_w6_30_a_recycled_pid_does_not_keep_a_record_open(cfg):
    _closed_by_a_wrapped_sender(cfg)
    sendledger._update(cfg, ID, pid_start="not-ours")
    want = "done" if sendledger.proc_start(os.getpid()) else "closed"
    assert sendledger.settle(cfg, ID)["state"] == want


def test_w6_31_a_dead_sender_with_its_row_in_flight_is_left_to_the_replayer(cfg):
    mid = sendledger.plan()
    outbox.open_row(cfg, "t", sender="s", text="m", pane_text="m")
    sendledger._update(cfg, mid, pid=GONE)
    assert sendledger.settle(cfg, mid)["state"] == "open"  # still QUEUED, truthfully
    outbox.close(cfg, "t", mid, outbox.CONFIRMED, replay=True)
    assert sendledger.settle(cfg, mid)["rc"] == 0


def test_w6_32_a_dead_sender_with_no_row_and_no_verdict_ends_unproven(cfg):
    _open(cfg)
    sendledger._update(cfg, ID, pid=GONE)
    rec = sendledger.settle(cfg, ID)
    assert (rec["state"], rec["rc"]) == ("done", 5) and "without recording" in rec["error"]
    sendledger.close(cfg, ID, "confirmed", 0)  # a late close: a sub-record, never a step back
    late = sendledger.load(cfg, ID)
    assert (late["state"], late["rc"], late["replay"]["rc"]) == ("done", 5, 0)
    sendledger.finish(cfg, ID, 0, "late")  # done is final
    assert sendledger.load(cfg, ID)["rc"] == 5 and sendledger.load(cfg, ID)["error"] != "late"


def test_w6_33_a_queued_record_follows_its_async_child(cfg):
    sendledger.queued(cfg, ID)
    assert sendledger.settle(cfg, ID)["state"] == "queued"  # not checked in yet: within grace
    sendledger.started(cfg, ID)  # this process is the child, and alive
    assert sendledger.settle(cfg, ID)["state"] == "queued"
    sendledger._update(cfg, ID, child_pid=GONE)
    assert sendledger.settle(cfg, ID)["rc"] == 3  # it never checked in: nothing was sent


def test_w6_38_a_child_that_never_checked_in_is_given_up_after_the_grace(cfg):
    sendledger.queued(cfg, ID)
    sendledger._update(cfg, ID, t_queued=0)
    assert sendledger.settle(cfg, ID)["rc"] == 3


def test_w6_39_a_settle_that_loses_the_race_to_finish_changes_nothing(cfg):
    _open(cfg)
    sendledger.finish(cfg, ID, 3)
    before = sendledger.load(cfg, ID)
    sendledger._update_op(cfg, ID, "settle", {"now": 0.0})  # decided on the record under the lock
    assert sendledger.load(cfg, ID) == before


def test_w6_34_entered_on_a_closed_record_does_not_walk_it_back(cfg):
    _closed_by_a_wrapped_sender(cfg)
    sendledger.entered(cfg, ID)
    rec = sendledger.load(cfg, ID)
    assert rec["state"] == "closed" and rec["replay"]["entered"] > 0


def test_w6_35_open_of_a_record_past_queued_changes_nothing(cfg):
    _open(cfg)
    sendledger.finish(cfg, ID, 0)
    before = sendledger.load(cfg, ID)
    _open(cfg)
    assert sendledger.load(cfg, ID) == before


def test_w6_36_parked_and_interrupted_in_process_sends_end_with_rc_5(cfg):
    for mid, call in (("c" * 32, outbox.park), ("d" * 32, None)):
        _open(cfg, mid)
        if call:
            call(cfg, "t", mid)
        else:
            outbox.interrupted(cfg, mid)
        rec = sendledger.load(cfg, mid)
        assert (rec["state"], rec["rc"]) == ("done", 5)


def test_w6_37_the_hourly_sweep_settles_orphans_and_status_shows_the_replay(cfg, capsys):
    from cct import sendasync

    _closed_by_a_wrapped_sender(cfg)
    sendledger._update(cfg, ID, pid=GONE)
    root = os.path.join(cfg.cct_dir, "sends")
    old = os.path.join(root, "e" * 32 + ".json")
    with open(old, "w") as fh:
        fh.write("{}")
    os.utime(old, (os.stat(old).st_atime, os.stat(old).st_mtime - 2 * 86400))
    os.utime(os.path.join(root, ".pruned"), (0, os.stat(old).st_mtime + 86400 + 3600))
    _open(cfg, "f" * 32)  # the next send sweeps
    assert sendledger.load(cfg, ID)["state"] == "done"
    sendledger.close(cfg, ID, outbox.CONFIRMED, 0, replay=True)
    assert sendasync.status(cfg, ID, []) == 0
    assert "replay=replayed-confirmed" in capsys.readouterr().out


def test_w6_12_a_stopped_lock_holder_cannot_hang_a_send(cfg, monkeypatch):
    """One host-wide ledger lock: its holder (SIGSTOP, hung disk) must not hold every send."""
    import dataclasses
    import subprocess
    import sys
    import time

    _open(cfg)
    cfg = dataclasses.replace(cfg, ledger_lock_retry_s=0.3)
    lock = os.path.join(cfg.cct_dir, "sends", ".ledger.lock")
    code = (
        "import fcntl,sys,time;f=open(sys.argv[1],'a');fcntl.flock(f,fcntl.LOCK_EX);"
        "print('held',flush=True);time.sleep(2)"
    )
    holder = subprocess.Popen([sys.executable, "-c", code, lock], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        t0 = time.monotonic()
        sendledger.entered(cfg, ID)
        assert time.monotonic() - t0 < 1.5  # gave up the wait; spooled, never written unlocked
        assert sendledger.load(cfg, ID)["state"] == "entered"  # a reader sees the spooled update
        assert "t_entered" not in read_json(sendledger.path(cfg, ID))  # the file itself: untouched
    finally:
        holder.kill()
        holder.wait()


def test_w6_13_done_is_decided_under_the_lock_so_a_race_never_walks_a_record_back(cfg):
    """finish(rc=9) against entered(), started together, 200 fresh records: all end done rc 9."""
    ids = [f"{n:032x}" for n in range(200)]
    for mid in ids:
        _open(cfg, mid)
    go = threading.Event()

    def run(fn):
        go.wait()
        for mid in ids:
            fn(mid)

    threads = [
        threading.Thread(target=run, args=(lambda m: sendledger.finish(cfg, m, 9),)),
        threading.Thread(target=run, args=(lambda m: sendledger.entered(cfg, m),)),
    ]
    for t in threads:
        t.start()
    go.set()
    for t in threads:
        t.join()
    states = {(r["state"], r.get("rc")) for r in (sendledger.load(cfg, m) for m in ids)}
    assert states == {("done", 9)}, states


def test_w6_14_a_drain_with_nothing_readable_to_apply_writes_nothing(cfg):
    """No applicable spool entry means leave the record alone (not even a rewrite of the file)."""
    _open(cfg)
    p = sendledger.path(cfg, ID)
    spool = os.path.join(cfg.cct_dir, "sends", "spool")
    os.makedirs(spool)
    with open(os.path.join(spool, ID + ".1.bad.json"), "w") as fh:
        fh.write("{torn")
    before = (open(p).read(), os.stat(p).st_mtime_ns)
    assert sendledger.drain(cfg) == 1
    assert (open(p).read(), os.stat(p).st_mtime_ns) == before


def test_w6_15_closing_a_queued_only_record_has_no_latency_to_measure(cfg):
    """An async send that was only accepted (`queued`) has no t_open: close must still work."""
    sendledger.queued(cfg, ID)
    sendledger.close(cfg, ID, "delivered", rc=0)
    rec = sendledger.load(cfg, ID)
    assert rec["state"] == "done" and rec["rc"] == 0
    assert "latency_ms" not in rec and "receipt_ms" not in rec


def test_w6_16_close_records_how_the_verify_loop_waited(cfg):
    _open(cfg)
    sendledger.set_verify("poll")
    try:
        sendledger.close(cfg, ID, "delivered", rc=0)
    finally:
        sendledger.set_verify("")
    assert sendledger.load(cfg, ID)["verify"] == "poll"


def test_w6_17_a_close_without_an_rc_leaves_the_record_closed(cfg):
    _open(cfg)
    sendledger.close(cfg, ID, "delivered")
    rec = sendledger.load(cfg, ID)
    assert rec["state"] == "closed" and "rc" not in rec and "rc_verdict" not in rec


def test_w6_18_a_malformed_record_is_left_alone(cfg):
    p = sendledger.path(cfg, ID)
    os.makedirs(os.path.dirname(p))
    with open(p, "w") as fh:
        fh.write("{torn")
    sendledger.finish(cfg, ID, 0)
    assert open(p).read() == "{torn"


class _Starved:
    """An injected clock: every nap moves time on and never sleeps, so a lock wait ends at once."""

    def __init__(self):
        self.t = 0.0
        self.naps = 0
        self._mu = threading.Lock()

    def mono(self):
        with self._mu:
            return self.t

    def nap(self, s):
        with self._mu:
            self.t += s
            self.naps += 1


def _starve(monkeypatch):
    clock = _Starved()
    monkeypatch.setattr(sendledger, "_mono", clock.mono)
    monkeypatch.setattr(sendledger, "_nap", clock.nap)
    return clock


def _hold(cfg):
    import fcntl

    fh = open(os.path.join(cfg.cct_dir, "sends", ".ledger.lock"), "a")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    return fh


def test_w6_20_100_updaters_starved_of_the_lock_all_survive(cfg, monkeypatch):
    """The lock is held while 100 threads update: none writes unlocked, all 100 land afterwards."""
    clock = _starve(monkeypatch)
    _open(cfg)
    holder = _hold(cfg)
    go = threading.Event()

    def poke(n):
        go.wait()
        sendledger._update(cfg, ID, **{f"poke{n}": n})

    threads = [threading.Thread(target=poke, args=(n,)) for n in range(100)]
    for t in threads:
        t.start()
    go.set()
    _join(threads)
    assert clock.naps > 100  # every one of them waited and backed off ...
    assert clock.t >= 30  # ... for the whole bound, and ...
    assert not any(k.startswith("poke") for k in read_json(sendledger.path(cfg, ID)))
    seen = sendledger.load(cfg, ID)  # a reader sees all of them through the spool
    assert sum(1 for k in seen if k.startswith("poke")) == 100
    holder.close()  # the starvation ends
    assert sendledger.drain(cfg) == 1
    on_disk = read_json(sendledger.path(cfg, ID))
    assert sum(1 for k in on_disk if k.startswith("poke")) == 100
    assert os.listdir(os.path.join(cfg.cct_dir, "sends", "spool")) == []


def test_w6_21_the_next_locked_writer_applies_the_spool_in_order_and_once(cfg, monkeypatch):
    clock = _starve(monkeypatch)
    _open(cfg)
    holder = _hold(cfg)
    sendledger.entered(cfg, ID)  # spooled
    with sendledger.wrapped():
        sendledger.close(cfg, ID, "confirmed", 0)  # spooled after it
    sendledger.finish(cfg, ID, 9, "")  # spooled after that
    assert clock.t > 0
    assert sendledger.load(cfg, ID)["state"] == "done"  # the overlay folds them in order
    holder.close()
    sendledger._update(cfg, ID, later=1)  # a locked writer: applies the spool, then itself
    rec = read_json(sendledger.path(cfg, ID))
    assert (rec["state"], rec["rc"], rec["rc_verdict"], rec["later"]) == ("done", 9, 0, 1)
    assert "t_entered" in rec
    assert len(rec["spool_applied"]) == 3
    assert os.listdir(os.path.join(cfg.cct_dir, "sends", "spool")) == []


def test_w6_22_a_spool_file_already_applied_is_not_applied_twice(cfg, monkeypatch):
    """A drainer that died before deleting a filed spool file: it is skipped, then removed."""
    _starve(monkeypatch)
    _open(cfg)
    holder = _hold(cfg)
    sendledger.entered(cfg, ID)
    spool = os.path.join(cfg.cct_dir, "sends", "spool")
    (name,) = os.listdir(spool)
    keep = open(os.path.join(spool, name)).read()
    holder.close()
    sendledger.drain(cfg)
    sendledger.finish(cfg, ID, 9)  # done
    with open(os.path.join(spool, name), "w") as fh:  # the stale file comes back
        fh.write(keep)
    sendledger.drain(cfg)
    rec = read_json(sendledger.path(cfg, ID))
    assert (rec["state"], "replay" in rec) == ("done", False)  # entered did not run again
    assert os.listdir(spool) == []


def test_w6_23_a_spool_that_cannot_be_written_is_loud_and_claims_nothing(cfg, monkeypatch):
    from cct import errlog

    _starve(monkeypatch)
    _open(cfg)
    holder = _hold(cfg)

    def boom(*_a, **_k):
        raise OSError(28, "no space left on device")

    monkeypatch.setattr(sendledger, "write_json_atomic", boom)
    assert sendledger._update_op(cfg, ID, "fields", {"fields": {"x": 1}}) is False
    sendledger.finish(cfg, ID, 0)  # the public writers never raise into a send
    holder.close()
    rows = [json.loads(ln) for ln in open(errlog.path(cfg.cct_dir))]
    assert [r["signature"] for r in rows] == ["update-lost", "update-lost"]
    assert ID in rows[0]["detail"] and "no space left" in rows[0]["detail"]
    assert "x" not in sendledger.load(cfg, ID)


def test_w6_24_drain_leaves_what_it_cannot_lock_and_drops_spool_of_a_gone_record(cfg, monkeypatch):
    _starve(monkeypatch)
    assert sendledger.drain(cfg) == 0  # no spool dir at all
    _open(cfg)
    holder = _hold(cfg)
    sendledger._update(cfg, ID, a=1)
    assert sendledger.drain(cfg, wait=0.1) == 0  # still held: stays spooled
    assert len(os.listdir(os.path.join(cfg.cct_dir, "sends", "spool"))) == 1
    holder.close()
    os.unlink(sendledger.path(cfg, ID))  # the record was pruned meanwhile
    spool = os.path.join(cfg.cct_dir, "sends", "spool")
    with open(os.path.join(spool, "junk"), "w"):
        pass  # not an id: left alone
    with open(os.path.join(spool, ID + ".1.bad.json"), "w") as fh:
        fh.write("{torn")  # unreadable entry: ignored
    assert sendledger.drain(cfg) == 1
    assert sorted(os.listdir(spool)) == sorted(["junk", ID + ".1.bad.json"])
