"""A parked (rc 5 QUEUED) send replays on its own, says what it will do, and a ghost draft never
blocks it (nova-research report 2026-12-03)."""

import io
import subprocess
import time

import pytest
from conftest import attached  # noqa: F401  (fixture parity with the pty tests)
from test_obx import _spawn_live
from test_pds import connection, reply, tx  # noqa: F401  (tx is a fixture)

from cct import cli, messaging, monitor, outbox, ptydraft
from cct.errors import CctError
from cct.resolve import World


def _parked(iso, name, *, pid=2**30):
    """A row whose sender is gone (a dead pid), parked the way a QUEUED answer leaves it."""
    outbox._append(iso.cfg, name, {"op": "open", "id": "p1", "pid": pid, "text": "t"}, sync=False)
    outbox.park(iso.cfg, name, "p1")


def test_pw_01_park_marks_the_row_and_survives_compaction(iso):
    """A parked row is told apart from a crashed one, and compaction (any close) keeps the mark.
    FIX-REVERT: drop the OP_PARK branch in inflight() -> `parked` is never set -> RED."""
    name = iso.name("pk")
    _parked(iso, name)
    outbox._append(iso.cfg, name, {"op": "open", "id": "o2", "pid": 2**30}, sync=False)
    outbox.close(iso.cfg, name, "o2", "x")  # compacts
    (row,) = outbox.inflight(iso.cfg, name)
    assert row["parked"] is True and outbox.has_parked(iso.cfg, name)


def test_pw_02_outbox_lists_a_parked_row_as_queued_and_a_crashed_one_as_stranded(iso, capsys):
    """BUG 2: the sender was told QUEUED and `cct outbox` said STRANDED. Same word now.
    FIX-REVERT: drop `and not parked` / the QUEUED branch in cmd_outbox -> RED."""
    name = iso.name("lbl")
    _parked(iso, name)
    other = iso.name("dead")
    outbox._append(
        iso.cfg, other, {"op": "open", "id": "d1", "pid": 2**30, "text": "x"}, sync=False
    )
    assert cli.cmd_outbox(iso.cfg, ["--json"]) == 0
    import json

    rows = {r["to"]: r for r in json.loads(capsys.readouterr().out)["rows"]}
    assert rows[name]["parked"] and not rows[name]["stranded"]
    assert rows[other]["stranded"] and not rows[other]["parked"]
    cli.cmd_outbox(iso.cfg, [])
    out = capsys.readouterr().out
    assert any(ln.startswith(name) and "QUEUED" in ln for ln in out.splitlines())
    assert any(ln.startswith(other) and "STRANDED" in ln for ln in out.splitlines())


def test_pw_03_the_rc_text_matches_what_will_happen():
    """BUG 2: if a replayer is watching say so; if not, say plainly it is NOT guaranteed soon.
    FIX-REVERT: drop the `armed` branch in _parked_error -> the unarmed text claims a replayer."""
    e = CctError("x")
    on = str(messaging._parked_error(e, "tgt", armed=True))
    off = str(messaging._parked_error(e, "tgt", armed=False))
    assert "background replayer watches the pane" in on and "NOT guaranteed" not in on
    assert "NOT guaranteed" in off and "watches the pane" not in off
    for text in (on, off):
        assert "QUEUED" in text and "DO NOT RETRY" in text and "cct outbox --name tgt" in text
    assert messaging._parked_error(e, "tgt").exit_code == messaging.EXIT_UNCONFIRMED


def test_pw_04_the_watcher_visits_until_the_parked_row_is_gone(iso):
    """BUG 1: nothing replayed a parked row without another send. The watcher keeps visiting.
    FIX-REVERT: make watch() return before the loop -> no visit -> RED."""
    name = iso.name("w")
    _parked(iso, name)
    naps, visits = [], []

    def visit():
        visits.append(1)
        if len(visits) == 3:
            outbox.close(iso.cfg, name, "p1", "replayed-confirmed")
        return True

    assert outbox.watch(iso.cfg, name, visit, sleep=naps.append) == 3
    assert naps == [2.0, 3.0, 4.5]  # bounded growth from WATCH_FIRST toward WATCH_CAP
    assert not outbox.has_parked(iso.cfg, name)
    assert outbox.watch(iso.cfg, name, visit, sleep=naps.append) == 0  # nothing parked: no visit


def test_pw_05_the_watcher_is_single_bounded_and_stops_when_the_pane_is_gone(iso):
    name = iso.name("wb")
    _parked(iso, name)
    assert outbox.watch(iso.cfg, name, lambda: False, sleep=lambda s: None) == 1  # pane gone
    clock = iter(range(0, 10**6, 4000))  # each read advances 4000 s: WATCH_MAX is 21600
    n = outbox.watch(
        iso.cfg, name, lambda: True, sleep=lambda s: None, clock=lambda: float(next(clock))
    )
    assert n == 5  # t0=0; passes at 4000..20000, stops at 24000
    import fcntl
    import os

    fd = os.open(outbox._watch_lock(iso.cfg, name), os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a live watcher holds this
    try:
        assert outbox.watcher_alive(iso.cfg, name)
        assert outbox.watch(iso.cfg, name, lambda: True, sleep=lambda s: None) == 0
        assert outbox.spawn_watcher(iso.cfg, name) is True  # one runs: no second spawn
    finally:
        os.close(fd)
    assert not outbox.watcher_alive(iso.cfg, name)


def test_pw_06_spawn_watcher_starts_one_detached_process_and_honours_the_flag(iso, monkeypatch):
    """Feature flag: CCT_OUTBOX_AUTOREPLAY=0 is the pre-fix behaviour (no process, answer False).
    FIX-REVERT: drop the autoreplay_on() guard -> the flag-off call spawns -> RED."""
    name = iso.name("sp")
    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **k: spawned.append((argv, k)))
    assert outbox.spawn_watcher(iso.cfg, name) is True
    (argv, kw) = spawned[0]
    assert argv[1:] == ["outbox", "--replay", name] and kw["start_new_session"] is True
    off = iso.cfg.__class__.from_env(dict(iso.env, CCT_OUTBOX_AUTOREPLAY="0"))
    assert outbox.spawn_watcher(off, name) is False and len(spawned) == 1

    def boom(*a, **k):
        raise OSError("no exec")

    monkeypatch.setattr(subprocess, "Popen", boom)
    assert outbox.spawn_watcher(iso.cfg, name) is False  # told the truth: nothing is watching


def test_pw_07_a_watch_pass_replays_an_idle_pane_and_not_a_busy_one(iso, monkeypatch):
    """The visit is the SAME replay every other trigger uses, gated on the pane's state."""
    from test_m22_tick import _world

    name = iso.name("vp")
    state = {"s": "busy"}
    monkeypatch.setattr(monitor, "classify", lambda cfg, w, n: state["s"])
    calls = []
    monkeypatch.setattr(outbox, "replay", lambda cfg, w, n, e, out=None, **k: calls.append(n) or [])
    _parked(iso, name)
    assert monitor.watch_pass(iso.cfg, _world(name), name, io.StringIO()) is True
    assert calls == []  # cooking: not visited
    state["s"] = "idle"
    assert monitor.watch_pass(iso.cfg, _world(name), name, io.StringIO()) is True
    assert calls == [name]
    assert monitor.watch_pass(iso.cfg, _world(), name, io.StringIO()) is False  # session gone


def test_pw_07b_a_watcher_that_cannot_open_its_lock_gives_up_quietly(iso, tmp_path):
    """No lock file, no watcher: 0 passes, no raise (the row stays for any other trigger).
    FIX-REVERT: drop the `except OSError: return 0` around os.open -> the ENOENT escapes."""
    import dataclasses

    gone = dataclasses.replace(iso.cfg, outbox_dir=str(tmp_path / "no" / "such" / "dir"))
    assert outbox.watch(gone, "tgt", lambda: True, sleep=lambda s: None) == 0


def test_pw_08_outbox_replay_flag_runs_the_watcher(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(outbox, "watch", lambda cfg, name, visit: seen.append(name))
    assert cli.cmd_outbox(iso.cfg, ["--replay", "tgt"]) == 0 and seen == ["tgt"]


@pytest.mark.integration
def test_pw_09_a_refused_stash_parks_an_open_row_and_arms_the_watcher(iso, monkeypatch):
    """The nova row was `entered` + STRANDED: the pty path marks Enter BEFORE the stash, and a
    refused stash never un-entered it (an entered row with no transcript is never re-typed).
    The queueable refusal now un-enters, parks and starts the watcher, and the text says so.
    FIX-REVERT: drop outbox.unenter / outbox.park / spawn_watcher in send()'s queueable branch."""
    name = _spawn_live(iso, "nova")
    armed = []
    monkeypatch.setattr(outbox, "spawn_watcher", lambda cfg, n: armed.append(n) or True)

    def inject(cfg, world, n, eng, text, between_type_and_enter=None):
        between_type_and_enter()  # the journal says `entered` ... then the stash refuses
        err = messaging._bounced(CctError("draft capture refused", 3), "human-draft")
        err.queueable = True
        raise err

    monkeypatch.setattr(messaging, "_inject", inject)
    with pytest.raises(CctError) as ei:
        messaging.send(iso.cfg, World(iso.cfg), name, "nova msg", transport="scrape")
    assert ei.value.exit_code == messaging.EXIT_UNCONFIRMED
    assert "background replayer watches" in str(ei.value) and armed == [name]
    (row,) = outbox.inflight(iso.cfg, name)
    assert row["state"] == "open" and row["parked"] is True


def test_pw_10_a_ghost_draft_over_an_empty_box_never_blocks_delivery(tx):  # noqa: F811
    """BUG 3: the face's tracker kept 231 bytes of an unfinished paste while the box was EMPTY,
    so every send was refused (verified=no). An empty box outranks it once the human has been
    silent for CCT_PTY_STALE_QUIET (3 s); a human still typing is not overridden.
    FIX-REVERT: pass no `stale=` in _capture -> the ghost refuses again -> RED."""
    from conftest import wait_for  # noqa: F401

    f, s = tx, tx.stash
    f.tracker.clear()
    f.tracker.feed(ptyhost_paste_on() + b"x" * 231)  # an unfinished paste: never closed
    assert f.tracker.snapshot()["human_incomplete"]
    s.current = ""  # the box is empty
    a, b = connection()
    assert s.start(a, {"text": "must reach"})
    f.tracker.last_ts = time.time() - 60  # the human has been silent for a minute
    s.tick()
    s.tick()  # a second fresh empty screen is required
    assert s.audit_rows[0] == ("draft-reconcile", "draft reconcile: bytes=231 held=0 verified=yes")
    assert f.tracker.pending == 0 and not f.tracker.snapshot()["human_incomplete"]
    assert s.saved["phase"] in ("clearing", "sending")
    del b


def test_pw_11_a_human_still_typing_or_the_rule_off_keeps_the_old_refusal(tx):  # noqa: F811
    f, s = tx, tx.stash
    f.tracker.clear()
    f.tracker.feed(ptyhost_paste_on() + b"x" * 40)
    s.current = ""
    a, b = connection()
    assert s.start(a, {"text": "m"})
    f.tracker.last_ts = time.time()  # typed just now
    s.tick()
    s.tick()  # the first tick refuses and releases; the second answers the client
    rep = reply(b)
    assert not rep["ok"] and "disagrees" in rep["reason"]
    why = [r for r in s.audit_rows if r[0] == "draft-refuse"]
    assert why and "incomplete=True" in why[0][1] and "screen=empty" in why[0][1]
    assert "x" * 5 not in why[0][1]  # counts and states only, never the draft
    assert ptydraft.empty_authoritative("", {"human_incomplete": True}, quiet=99.0) is False
    assert ptydraft.empty_authoritative("", {"human_incomplete": True}, quiet=99.0, stale=3.0)
    assert not ptydraft.empty_authoritative("", {"human_incomplete": True}, quiet=1.0, stale=3.0)
    assert not ptydraft.empty_authoritative("x", {}, quiet=99.0, stale=3.0)
    bad = type("C", (), {"env": {"CCT_PTY_STALE_QUIET": "nope"}})()
    off = type("C", (), {"env": {"CCT_PTY_STALE_QUIET": "0"}})()
    assert ptydraft._stale_quiet(bad) == 0.0 and ptydraft._stale_quiet(off) == 0.0
    assert ptydraft._stale_quiet(type("C", (), {"env": {}})()) == 3.0


def ptyhost_paste_on():
    from cct import ptyhost

    return ptyhost.PASTE_ON


def test_same_text_an_unreadable_screen_never_matches():
    assert ptydraft.same_text(None, "x") is False
    assert ptydraft.same_text("a  b\n c", "a b c") is True  # layout whitespace is ignored
