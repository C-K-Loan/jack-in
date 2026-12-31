"""A sender that dies while it wakes its target loses nothing, and `--status` never guesses.

The row is written before the revive and after every refusal; an --async record that is still
`queued` with its child dead proves that nothing was sent.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import time
from types import SimpleNamespace

import pytest
from conftest import wait_for
from test_obx import arrivals, bus_kind, launch_send, send, strand

from cct import (
    cli,
    headless,
    inbox,
    mapping,
    messaging,
    outbox,
    reaper,
    remote,
    sendasync,
    sendledger,
    spawnlock,
)
from cct.config import Config
from cct.errors import EXIT_UNCONFIRMED, CctError, failed
from cct.jsonio import read_json
from cct.resolve import World
from cct.tmuxctl import Tmux

GONE = 2**22 + 12345  # above pid_max: no such process
ID = "a" * 32


@pytest.fixture
def cfg(tmp_path):
    c = Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )
    os.makedirs(c.cct_dir, exist_ok=True)
    return c


def _rows(cfg, name):
    return [(r["text"], r["state"]) for r in outbox.inflight(cfg, name)]


def _dormant(iso, suffix, **fields):
    name = iso.name(suffix)
    repo = iso.repo("r-" + suffix)
    uuid, _ = iso.seed_transcript(repo)
    iso.write_mapping(name, **{"uuid": uuid, "cwd": repo, **fields})
    return name, uuid


# ── the row: after every refusal, before the revive ──────────────────────────


@pytest.mark.parametrize(
    ("fields", "why"),
    [
        (None, "no mapping uuid"),
        ({"uuid": ""}, "no mapping uuid"),
        ({"uuid": "", "engine": "codex"}, "no session id captured"),
        ({"engine_cmd": "/nowhere/engine-gone"}, "no longer exists"),
    ],
)
def test_lost_01_a_send_the_revive_would_refuse_leaves_no_row(iso, monkeypatch, fields, why):
    name = iso.name("refused")
    if fields is not None:
        name, _ = _dormant(iso, "refused", **fields)
    monkeypatch.setattr(messaging, "create_session", lambda *a, **k: pytest.fail("woken"))
    # a closed row is compacted away, so "no file" alone would not show that one was opened
    monkeypatch.setattr(outbox, "open_row", lambda *a, **k: pytest.fail("a row was opened"))
    with pytest.raises(CctError, match=why):
        messaging.send(iso.cfg, World(iso.cfg), name, "never")
    assert not os.path.exists(outbox.path(iso.cfg, name))


def test_lost_02_an_archived_target_leaves_no_row(iso, monkeypatch):
    name, _ = _dormant(iso, "arch")
    iso.run("archive", name, check=0)
    monkeypatch.setattr(outbox, "open_row", lambda *a, **k: pytest.fail("a row was opened"))
    with pytest.raises(CctError, match="archived"):
        messaging.send(iso.cfg, World(iso.cfg), name, "never")
    assert not os.path.exists(outbox.path(iso.cfg, name))


def test_lost_03_the_row_is_on_disk_before_the_spawn_lock_and_a_failed_revive_closes_it(
    iso, monkeypatch
):
    name, _ = _dormant(iso, "fails")
    seen = []

    def lock(*a, **k):
        seen.append(_rows(iso.cfg, name))
        raise failed("cct send: the spawn lock was not free")

    monkeypatch.setattr(spawnlock, "spawn_lock", lock)
    mid = sendledger.plan()
    with pytest.raises(CctError, match="lock was not free"):
        messaging.send(iso.cfg, World(iso.cfg), name, "row first")
    assert seen == [[("row first", "open")]]
    assert outbox.inflight(iso.cfg, name) == []  # the caller has rc 3 and owns the retry
    rec = sendledger.load(iso.cfg, mid)
    assert (rec["state"], rec["outcome"], rec["rc"]) == ("done", "refused:3", 3)


def test_lost_04_an_interrupt_in_the_revive_keeps_the_row(iso, monkeypatch, capsys):
    name, _ = _dormant(iso, "ctrlc")

    def stop(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(messaging, "create_session", stop)
    mid = sendledger.plan()
    with pytest.raises(KeyboardInterrupt):
        messaging.send(iso.cfg, World(iso.cfg), name, "still here")
    assert _rows(iso.cfg, name) == [("still here", "open")]
    assert "do not re-send blind" in capsys.readouterr().err
    rec = sendledger.load(iso.cfg, mid)
    assert (rec["outcome"], rec["rc"]) == ("interrupted", 5)


@pytest.mark.parametrize("change", ["archived", "voice", "private", "removed"])
def test_lost_05_what_changed_during_the_lock_wait_is_asked_again(iso, monkeypatch, change):
    name, _ = _dormant(iso, "waits")
    monkeypatch.setattr(messaging, "create_session", lambda *a, **k: pytest.fail("woken"))
    waited = []

    def no(*a, **k):
        if waited:
            raise failed("cct send: refused now")

    if change == "voice":
        monkeypatch.setattr(messaging, "_refuse_voice_to_private", no)
    if change == "private":
        monkeypatch.setattr(headless, "refuse_private_target", no)

    @contextlib.contextmanager
    def lock(*a, **k):
        waited.append(1)
        if change == "archived":
            iso.run("archive", name, check=0)
        if change == "removed":
            os.unlink(mapping.path(iso.cfg, name))
        yield

    monkeypatch.setattr(spawnlock, "spawn_lock", lock)
    want = {"archived": "archived", "removed": "no mapping uuid"}.get(change, "refused now")
    with pytest.raises(CctError, match=want):
        messaging.send(iso.cfg, World(iso.cfg), name, "too late")
    assert waited and outbox.inflight(iso.cfg, name) == []


def test_lost_06_the_revive_uses_the_conversation_the_target_has_after_the_wait(iso, monkeypatch):
    name, _ = _dormant(iso, "moved")
    repo = iso.repo("r-moved2")
    fresh, _ = iso.seed_transcript(repo)
    got = []

    @contextlib.contextmanager
    def lock(*a, **k):
        iso.write_mapping(name, uuid=fresh, cwd=repo)
        yield

    def create(cfg, world, res, sa):
        got.append(res.uuid)
        raise failed("enough")

    monkeypatch.setattr(spawnlock, "spawn_lock", lock)
    monkeypatch.setattr(messaging, "create_session", create)
    with pytest.raises(CctError, match="enough"):
        messaging.send(iso.cfg, World(iso.cfg), name, "x")
    assert got == [fresh]


@pytest.mark.integration
def test_lost_07_a_sender_killed_in_the_lock_wait_is_delivered_once_at_the_next_wake(iso):
    """The measured loss: the kill left no row, no error and no message."""
    name, uuid = _dormant(iso, "killed")
    with spawnlock.spawn_lock(iso.cfg, name, wait=0):
        p = launch_send(iso, name, "survives me", CCT_SPAWN_LOCK_WAIT="60")
        wait_for(lambda: outbox.inflight(iso.cfg, name), desc="the row, before the wake")
        p.send_signal(signal.SIGKILL)
        p.wait()
    assert [r["text"] for r in outbox.stranded(iso.cfg, name)] == ["survives me"]
    listed = iso.run("outbox", "--name", name, check=0).stdout
    assert "STRANDED" in listed and "survives me" in listed
    iso.run("outbox", "--revive", check=0)  # the minute timer: a row wakes nobody
    assert name not in iso.live_sessions()
    iso.run(name, "--detach", env={"CCT_SEND_TRANSPORT": "scrape"}, check=0)
    wait_for(lambda: arrivals(iso, uuid, "survives me"), desc="delivered", timeout=40)
    wait_for(lambda: not outbox.has_rows(iso.cfg, name), desc="journal cleared")
    assert len(arrivals(iso, uuid, "survives me")) == 1


@pytest.mark.integration
def test_lost_08_a_sender_killed_after_the_pane_exists_is_delivered_once_by_the_wake(iso):
    """Nobody visits the pane again: the wake this send asked for types its row."""
    name, uuid = _dormant(iso, "boots")
    queue = os.path.join(iso.cfg.send_stamp_dir, f"{name}.q")
    p = launch_send(iso, name, "typed by the titler", SLOW_BOOT="4")
    # its ticket is taken when the launch is over: the titler has been started
    wait_for(lambda: os.path.isdir(queue), desc="launch done", timeout=30)
    p.send_signal(signal.SIGKILL)
    p.wait()
    wait_for(lambda: arrivals(iso, uuid, "typed by the titler"), desc="delivered", timeout=40)
    wait_for(lambda: not outbox.has_rows(iso.cfg, name), desc="journal cleared", timeout=20)
    assert len(arrivals(iso, uuid, "typed by the titler")) == 1


@pytest.mark.integration
def test_lost_09_a_living_sender_types_its_own_row_and_the_wake_does_not(iso):
    name, uuid = _dormant(iso, "alive")
    assert send(iso, name, "only once", timeout=60).returncode == 0
    wait_for(lambda: not outbox.has_rows(iso.cfg, name), desc="journal cleared")
    time.sleep(1.0)  # an absence: a second copy would be typed by the titler about now
    assert len(arrivals(iso, uuid, "only once")) == 1
    assert bus_kind(iso, "replay") == []


# ── a message that waited for the wake is not a stuck one ────────────────────


def _age(cfg, name, seconds):
    p = outbox.path(cfg, name)
    with open(p) as fh:
        rows = [json.loads(ln) for ln in fh]
    with open(p, "w") as fh:
        fh.writelines(json.dumps({**r, "t": r["t"] - seconds}) + "\n" for r in rows)


@pytest.mark.integration
def test_lost_10_rows_an_hour_old_are_delivered_in_order_by_the_send_that_wakes(iso):
    name, uuid = _dormant(iso, "order")
    for text in ("first", "second"):
        strand(iso, name, "peer", text)
    _age(iso.cfg, name, 3600)
    r = send(iso, name, "third", timeout=90)
    assert r.returncode in (0, 5), r.stderr
    assert "was given up on" not in r.stderr

    def got():
        texts = [x["text"] for x in iso.dummy_received(uuid)]
        return [t for x in texts for t in ("first", "second", "third") if x.endswith(t)]

    wait_for(lambda: len(got()) >= 3, desc="all three", timeout=60)
    assert got() == ["first", "second", "third"]


@pytest.mark.parametrize(("up_ago", "given_up"), [(5, False), (700, True), (None, False)])
def test_lost_11_the_cap_counts_from_when_the_pane_came_up(iso, monkeypatch, up_ago, given_up):
    name = iso.name("cap")
    strand(iso, name, "peer", "old")
    _age(iso.cfg, name, 3600)
    mine = outbox.open_row(iso.cfg, name, sender="me", text="new", pane_text="new")
    dropped = []
    monkeypatch.setattr(messaging, "_give_up_head", lambda c, w, t, head: dropped.append(head))
    up = None if up_ago is None else time.time() - up_ago
    world = SimpleNamespace(tmux=SimpleNamespace(session_created=lambda n: up))
    if given_up:
        messaging._no_overtake(iso.cfg, world, name, mine)
    else:
        with pytest.raises(CctError, match="still waiting"):
            messaging._no_overtake(iso.cfg, world, name, mine)
    assert bool(dropped) is given_up


@pytest.mark.parametrize(
    ("rc", "out", "want"), [(0, "1700000000\n", 1700000000.0), (0, "\n", None), (1, "5\n", None)]
)
def test_lost_12_when_a_session_came_up(iso, monkeypatch, rc, out, want):
    tmux = Tmux(iso.cfg)
    done = subprocess.CompletedProcess([], rc, stdout=out, stderr="")
    monkeypatch.setattr(tmux, "run", lambda *a, **k: done)
    assert tmux.session_created("x") == want


# ── the record: "never sent" is a proof ──────────────────────────────────────


def _open(cfg, mid=ID):
    return sendledger.open_(cfg, mid, target="t", sender="s", kind="send", priority="normal")


def test_lost_20_a_child_that_died_before_checking_in_never_sent(cfg, capsys):
    sendledger.queued(cfg, ID)
    assert sendledger.started(cfg, ID)
    sendledger._update(cfg, ID, child_pid=GONE)
    assert sendasync.status(cfg, ID, ["--json"]) == 3
    rec = json.loads(capsys.readouterr().out)
    assert rec["outcome"] == "never-sent" and "safe to send again" in rec["error"]


def test_lost_21_a_recycled_child_pid_is_not_the_child(cfg):
    sendledger.queued(cfg, ID)
    sendledger.started(cfg, ID)
    assert sendledger.settle(cfg, ID)["state"] == "queued"  # alive: this process
    sendledger._update(cfg, ID, child_start="another boot")
    assert sendledger.settle(cfg, ID)["rc"] == 3


def test_lost_22_a_record_from_before_the_check_in_proves_nothing(cfg):
    sendledger.queued(cfg, ID)
    p = sendledger.path(cfg, ID)
    rec = {k: v for k, v in read_json(p).items() if k != "checks_in"}
    with open(p, "w") as fh:
        json.dump({**rec, "child_pid": GONE}, fh)
    assert sendledger.settle(cfg, ID)["rc"] == 5


def test_lost_23_a_child_that_checked_in_and_died_is_unproven(cfg):
    sendledger.queued(cfg, ID)
    sendledger.started(cfg, ID)
    assert _open(cfg)
    sendledger._update(cfg, ID, pid=GONE)
    assert sendledger.settle(cfg, ID)["rc"] == 5


def test_lost_24_a_late_child_finds_the_record_ended_and_sends_nothing(cfg, capsys):
    sendledger.queued(cfg, ID)
    sendledger._update(cfg, ID, t_queued=0)
    assert sendledger.settle(cfg, ID)["rc"] == 3  # never checked in, past the grace
    assert sendasync.run_child(cfg, ID, lambda: pytest.fail("sent after rc 3")) == 3
    assert "nothing sent" in capsys.readouterr().err
    assert sendledger.load(cfg, ID)["outcome"] == "never-sent"


def _hold_the_ledger_lock(monkeypatch):
    @contextlib.contextmanager
    def starved(root, wait):
        yield False

    monkeypatch.setattr(sendledger, "_ledger_lock", starved)


@pytest.mark.parametrize("how", ["lock", "disk", "missing", "unreadable"])
def test_lost_25_a_child_that_cannot_write_its_record_sends_nothing(cfg, monkeypatch, how):
    sendledger.queued(cfg, ID)
    if how == "lock":
        _hold_the_ledger_lock(monkeypatch)
    if how == "disk":

        def full(*a):
            raise OSError("no space")

        monkeypatch.setattr(sendledger, "_save", full)
        monkeypatch.setattr(sendledger, "finish", lambda *a, **k: None)
    if how == "missing":
        os.unlink(sendledger.path(cfg, ID))
    if how == "unreadable":
        with open(sendledger.path(cfg, ID), "w") as fh:
            fh.write("[]")
    assert sendasync.run_child(cfg, ID, lambda: pytest.fail("sent")) == 3


@pytest.mark.parametrize("how", ["ended", "lock"])
def test_lost_26_the_row_is_not_opened_when_the_check_in_fails(cfg, monkeypatch, how):
    sendledger.queued(cfg, ID)

    def body():
        if how == "ended":
            sendledger.finish(cfg, ID, 3)
        else:
            _hold_the_ledger_lock(monkeypatch)
        return outbox.open_row(cfg, "t", sender="s", text="m", pane_text="m")

    assert sendasync.run_child(cfg, ID, body) == 3
    assert not os.path.exists(outbox.path(cfg, "t"))
    assert sendledger.load(cfg, ID)["rc"] == 3


def test_lost_27_an_ordinary_send_is_never_stopped_by_its_ledger(cfg, monkeypatch):
    def full(*a):
        raise OSError("no space")

    monkeypatch.setattr(sendledger, "_save", full)
    outbox.open_row(cfg, "t", sender="s", text="m", pane_text="m")
    assert _rows(cfg, "t") == [("m", "open")]


def test_lost_28_the_record_is_opened_even_when_the_sweep_fails(cfg, monkeypatch):
    def broken(*a):
        raise OSError("sweep")

    sendledger.queued(cfg, ID)
    monkeypatch.setattr(sendledger, "_prune", broken)
    assert _open(cfg) and sendledger.load(cfg, ID)["state"] == "open"
    assert _open(cfg)  # the same process again (another host first, then here)
    sendledger._update(cfg, ID, pid=GONE)
    assert not _open(cfg)  # somebody else's


def test_lost_29_a_spooled_verdict_counts_at_the_check_in(cfg):
    sendledger.queued(cfg, ID)
    sendledger._spool(cfg, ID, "settle", {"now": 1.0, "queued": True})
    assert not sendledger.started(cfg, ID)
    assert sendledger.load(cfg, ID)["rc"] == 3


def test_lost_30_ending_a_queued_record_never_ends_a_child_that_checked_in_meanwhile(
    cfg, monkeypatch
):
    sendledger.queued(cfg, ID)
    sendledger._update(cfg, ID, t_queued=0)
    _hold = sendledger.load
    calls = []

    def load(c, mid):  # the child checks in between the two reads of settle
        if len(calls) == 1:
            calls.append(1)
            _open(cfg)
        calls.append(1)
        return _hold(c, mid)

    monkeypatch.setattr(sendledger, "load", load)
    assert sendledger.settle(cfg, ID)["state"] == "open"
    # and the same when it happens between the last read and the lock
    sendledger._update_op(cfg, ID, "settle", {"now": 1.0, "queued": True})
    assert _hold(cfg, ID)["state"] == "open"


def test_lost_31_a_crash_is_safe_to_resend_only_before_the_message_can_leave(cfg):
    def early():
        raise RuntimeError("before the row")

    def late():
        outbox.open_row(cfg, "t", sender="s", text="m", pane_text="m")
        outbox.mark_entered(cfg, "t", ID)
        raise RuntimeError("after Enter")

    for mid, body, rc in (("b" * 32, early, 3), (ID, late, EXIT_UNCONFIRMED)):
        sendledger.queued(cfg, mid)
        with pytest.raises(RuntimeError):
            sendasync.run_child(cfg, mid, body)
        assert sendledger.load(cfg, mid)["rc"] == rc
    mid = sendledger.plan()  # an ordinary send: the claimed id says that its row was asked for
    with pytest.raises(RuntimeError):
        sendasync.run_recorded(cfg, mid, late)
    assert sendledger.load(cfg, mid)["rc"] == EXIT_UNCONFIRMED


# ── the ways out that open no row ────────────────────────────────────────────


def _way_out(iso, monkeypatch, way, seen):
    """A send that leaves by `way`; `seen` gets the record's state at that moment."""
    cfg, world = iso.cfg, World(iso.cfg)
    note = lambda *a, **k: seen.append(sendledger.load(cfg, ID)["state"]) or 0  # noqa: E731
    if way == "on-wake":
        name, _ = _dormant(iso, "parked")
        monkeypatch.setattr(inbox, "park", note)
        return lambda: messaging.send(cfg, world, name, "m", on_wake=True)
    if way == "pane-less":
        monkeypatch.setattr(headless, "is_headless", lambda m: True)
        monkeypatch.setattr(headless, "store", lambda *a: note() or {"seq": 1})
        return lambda: messaging.send(cfg, world, iso.name("call"), "m")
    if way == "keep":
        name, _ = _dormant(iso, "keeper")
        monkeypatch.setattr(reaper, "receive", note)
        return lambda: messaging.send(cfg, world, reaper.REAPER_TARGET, "KEEP", from_override=name)
    monkeypatch.setattr(remote, "parse_addr", lambda c, t: ("peer", "bob"))
    monkeypatch.setattr(remote, "send", note)
    return lambda: cli._send_remote(
        cfg, world, "peer:bob", "m", opts=cli.SendOpts(), clu_routed=False
    )


@pytest.mark.parametrize("way", ["on-wake", "pane-less", "keep", "host"])
@pytest.mark.parametrize("ended", [False, True])
def test_lost_40_an_async_message_checks_in_before_it_leaves_without_a_row(
    iso, monkeypatch, way, ended
):
    seen = []
    go = _way_out(iso, monkeypatch, way, seen)
    sendledger.queued(iso.cfg, ID)

    def body():
        if ended:
            sendledger.finish(iso.cfg, ID, 3)
        return go()

    rc = sendasync.run_child(iso.cfg, ID, body)
    assert (rc, seen) == ((3, []) if ended else (0, ["open"]))


def test_lost_41_an_ordinary_send_has_nothing_to_check_in(cfg):
    sendledger.plan(ID)
    sendledger.depart(cfg, "t")
    with sendledger.child("b" * 32):  # an alert sent inside a child is not the child's message
        sendledger.depart(cfg, "t")
        sendledger.unplan()
        sendledger.depart(cfg, "t")
    assert sendledger.load(cfg, ID) is None
