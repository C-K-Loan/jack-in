"""PDS — PTY draft agreement, held-input transactions and failure recovery."""

import json
import os
import socket
import threading
import time
import types
from types import SimpleNamespace

import pytest
from conftest import attached, wait_for
from test_hty import arrivals, send, type_draft
from test_obx import strand
from test_pts import face_sock, spawn_pen
from test_pty import _face

from cct import drafts, engines, mapping, ptydraft, ptyhost
from cct.errors import CctError, failed
from cct.resolve import World


def test_pds_01_terminal_reports_are_chunk_independent_and_never_compose_text():
    """FIX-REVERT: old Ctrl-L counted one byte; split CSI/OSC painted phantom text."""
    reports = (
        b"\x0c",
        b"\x1b[I",
        b"\x1b[O",
        b"\x1b[<0;12;3M",
        b"\x1b[M !!",
        b"\x1b[12;80R",
        b"\x1b]10;rgb:aa/bb/cc\x07",
        b"\x1bPanswer\x1b\\",
    )
    for report in reports:
        for split in range(len(report) + 1):
            t = ptyhost.ComposeTracker()
            t.feed(b"caf\xc3\xa9")
            t.feed(report[:split])
            t.feed(report[split:])
            assert bytes(t.raw) == b"caf\xc3\xa9" and t.pending == 5, (report, split)
            assert t.snapshot()["human_exact"], (report, split)
            t.feed(b"\x7f")
            assert bytes(t.raw) == b"caf" and t.pending == 3
    t.feed(b"\x01")  # an edit we cannot reconstruct
    assert not t.exact
    t.feed(b"\x15")
    assert t.snapshot()["human_exact"] and t.pending == 0
    t.feed(b"\x1b")
    assert not t.snapshot()["human_exact"] and t.snapshot()["human_protocol_hex"] == "1b"
    t = ptyhost.ComposeTracker()  # clear() keeps a half-parsed ESC (N1): start fresh
    t.feed(b"x" * (ptyhost.HWM + 1))
    assert not t.exact and t.pending == ptyhost.HWM + 1 and len(t.raw) == ptyhost.HWM
    t.clear()
    t.feed(b"\x1b]" + b"a" * (ptyhost.OSC_MAX + 8) + b"\x07")
    t.feed(b"\x15")
    assert t.pending == 0
    t.feed(b"\x1b[" + b"0" * 130 + b"R")
    t.feed(b"\x15")
    assert t.pending == 0
    said = ptydraft.diagnostic({"human_hex": "ab" * 40, "human_pending": 40})
    assert "pty compose: 40 byte(s)" in said and "abab" not in said


@pytest.fixture
def tx(iso, monkeypatch):
    f = _face(iso)
    read_fd, write_fd = os.pipe()
    f.to_engine = ptyhost.Lane(read_fd, write_fd, hwm=8)
    f.session = "sandbox"
    f.stash.current = "draft"
    f.stash.audit_rows = []
    monkeypatch.setattr(f.stash, "_read", lambda: f.stash.current)
    monkeypatch.setattr(f, "record_draft", lambda *args: f.stash.audit_rows.append(args))
    f.tracker.feed(b"draft")
    yield f
    os.close(read_fd)
    os.close(write_fd)
    os.close(f.stdin_fd)
    os.close(f.stdout_fd)


def connection():
    a, b = socket.socketpair()
    b.settimeout(1)
    return a, b


def flush(f):
    f.to_engine.written += len(f.to_engine.buf)
    f.to_engine.buf.clear()


def send_enter(f):
    """Drive the pen's separate Enter write to completion and finish the inject."""
    f.inject.written_at -= ptyhost.ENTER_SETTLE
    f._tick_inject()
    flush(f)
    f._tick_inject()
    f._tick_inject()


def reply(b):
    rep = json.loads(ptyhost._read_line(b))
    b.close()
    return rep


def test_pds_02_holds_new_keys_until_byte_exact_restore_is_verified(tx):
    """The original and held keys are durable before clear; release follows verification."""
    f, s = tx, tx.stash
    a, b = connection()
    assert s.start(a, {"text": "message"})
    assert json.load(open(s.path))["draft"] == b"draft".hex()
    s.tick()  # capture/clear
    assert bytes(f.to_engine.buf) == b"\x15" and f.tracker.pending == 0
    f.to_engine.buf += b" later!!"
    f._on_lane(f.to_engine, b" later!!")
    assert bytes(f.to_engine.buf) == b"\x15" and f.to_engine.paused
    assert json.load(open(s.path))["held"] == b" later!!".hex()
    s.current = ""
    s.tick()  # write barrier has not been crossed
    assert s.saved["phase"] == "clearing"
    flush(f)
    s.tick()
    assert f.inject is not None and s.saved["phase"] == "sending"
    flush(f)
    f._tick_inject()
    f._watch_echo(b"message")
    f.inject.written_at -= ptyhost.ENTER_SETTLE  # the Enter is a separate, later write
    f._tick_inject()
    assert bytes(f.to_engine.buf) == b"\r" and f.inject.enter_sent
    flush(f)
    f._tick_inject()
    f._tick_inject()
    assert f.inject is None and s.receipt["written"] > 0 and s.receipt["submitted"] is None
    s.tick()  # no engine output observed yet: no restore
    assert s.saved["phase"] == "sending"
    s.output = True
    s.tick()
    assert bytes(f.to_engine.buf) == b"draft"
    flush(f)
    s.tick()  # screen still empty: don't release held keys
    assert s.saved["phase"] == "restoring"
    s.current = "draft"
    s.tick()
    assert bytes(f.to_engine.buf) == b" later!!" and f.to_engine.paused
    assert bytes(f.tracker.raw) == b"draft later!!"
    flush(f)
    s.tick()
    rep = reply(b)
    assert rep["ok"] and rep["draft_restored"]
    assert not s.active and not f.to_engine.paused and not os.path.exists(s.path)
    assert len(s.audit_rows) == 2 and all("verified=yes" in row[1] for row in s.audit_rows)
    s.tick()  # completed transactions do nothing


@pytest.mark.parametrize("mode", ["screen", "edit", "paste", "chip", "image", "queued", "vibechip"])
def test_pds_03_unverifiable_capture_never_clears_or_sends(tx, mode):
    f, s = tx, tx.stash
    if mode == "screen":
        s.current = "some other input"
    elif mode == "edit":
        f.tracker.feed(b"\x01")
        s.current = None  # cct-38: an unreadable screen cannot stand in for the lost tracker
    elif mode == "queued":
        f.tracker.feed(b"\x01")
        s.current = "press up to edit queued messages"
    elif mode == "paste":
        f.tracker.feed(ptyhost.PASTE_ON)
    else:
        if mode == "vibechip":  # vibe's collapsed-paste marker (P1 2026-12-21), same class
            content = "[Pasted 1279 characters]"
        else:
            content = "[Pasted text #1]" if mode == "chip" else "[Image #1]"
        f.tracker.restore_bytes(content.encode())
        s.current = content
    original = bytes(f.tracker.raw)
    a, b = connection()
    assert s.start(a, {"text": "must not send"})
    s.tick()
    assert not f.to_engine.buf and f.inject is None and bytes(f.tracker.raw) == original
    s.tick()
    rep = reply(b)
    assert not rep["ok"] and "disagrees" in rep["reason"]
    assert "verified=no" in s.audit_rows[0][1] and not s.active


@pytest.mark.parametrize("phase", ["clearing", "sending", "restoring", "releasing"])
def test_pds_04_failure_keeps_draft_and_held_bytes_and_never_retries_the_message(tx, phase):
    f, s = tx, tx.stash
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.saved["held"] = b"new keys".hex()
    s.persist(phase)
    s.deadline = 0  # bounded deadline reached
    if phase in ("sending", "restoring", "releasing"):
        s.receipt = {"ok": True, "written": 12, "queued": 0}
    s.tick()
    rep = reply(b)
    assert not rep["draft_restored"] and s.active and f.inject is None
    saved = json.load(open(s.path))
    # cct-26: failure RELEASES the keyboard; Enter-free held keys replay, the draft stays cached.
    assert saved["draft"] == b"draft".hex() and saved["held"] == "" and saved["released"]
    assert bytes(f.to_engine.buf).endswith(b"new keys") and not s.holding
    assert saved["failure_phase"] == phase and "verified=no" in s.audit_rows[-1][1]
    assert rep["ok"] == (phase != "clearing")
    reloaded = ptydraft.Stash(f)
    assert reloaded.info()["held_bytes"] == 0 and reloaded.info()["draft_bytes"] == 5
    flush(f)
    a, b = connection()
    assert not s.start(a, {"text": "duplicate"})
    a.close()
    assert "recovery pending" in reply(b)["reason"]
    if phase in ("restoring", "releasing"):
        a, b = connection()
        assert not s.start(a, {}, restore=True)
        a.close()
        assert "interrupted write" in reply(b)["reason"]


def test_pds_05_guard_refusals_and_safe_recovery(tx, monkeypatch):
    f, s = tx, tx.stash
    a, b = connection()
    assert not s.start(a, {}, restore=True)
    a.close()
    assert "no matching" in reply(b)["reason"]
    for req in ({}, {"text": 42}, {"text": ""}):
        a, b = connection()
        assert not s.start(a, req)
        a.close()
        assert reply(b)["reason"] == "no-text"
    for busy in ("inject", "buffer", "transaction"):
        a, b = connection()
        if busy == "inject":
            f.inject = object()
        elif busy == "buffer":
            f.to_engine.buf += b"x"
        else:
            s.conn = object()
        assert not s.start(a, {"text": "message"})
        a.close()
        assert reply(b)["reason"] == "input-busy"
        f.inject = s.conn = None
        f.to_engine.buf.clear()
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.persist("clearing")
    s.deadline = 0
    s.tick()
    assert not reply(b)["ok"]
    s.current = "unrelated"
    a, b = connection()
    assert s.start(a, {}, restore=True)
    s.tick()
    assert "nothing typed" in reply(b)["draft_error"] and not f.to_engine.buf
    s.current = ""
    a, b = connection()
    assert s.start(a, {}, restore=True)
    s.tick()
    assert s.saved["phase"] == "restoring"
    flush(f)
    s.current = "draft"
    s.tick()
    flush(f)
    s.tick()
    assert reply(b)["draft_restored"]
    # A failure before changing the engine restores by verifying, not retyping.
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.finish("pre-clear failure")
    assert not reply(b)["ok"]
    a, b = connection()
    assert s.start(a, {}, restore=True)
    s.tick()
    s.tick()
    assert reply(b)["draft_restored"]
    # An unreadable screen is not an empty screen.
    monkeypatch.setattr(
        ptydraft, "screen", lambda *args: (_ for _ in ()).throw(failed("tmux down"))
    )
    other = ptydraft.Stash(f)
    other.saved = {"name": "sandbox", "engine": "claude"}
    assert other._read() is None


@pytest.mark.integration
def test_pds_06_attached_client_types_during_send_and_reports_never_become_a_draft(iso):
    """Real terminal input during the window follows the byte-exact restored draft."""
    name, uuid, ident = spawn_pen(
        iso, "pds-window", env={"DUMMY_COMPOSER": "1", "DUMMY_RESPONSE_DELAY": "1"}
    )
    sock = face_sock(iso, name, ident)
    with attached(iso, name) as fd:
        os.write(fd, b"\x0c")  # old tracker: phantom pending=1, empty screen
        wait_for(lambda: ptyhost.probe(sock)["human_last_ts"] > 0, desc="report read")
        assert ptyhost.probe(sock)["human_pending"] == 0
        r = iso.run("draft", name)
        assert r.returncode == 0 and "input line is empty" in r.stderr
        os.write(fd, "café".encode())
        wait_for(lambda: ptyhost.probe(sock)["human_pending"] == 5, desc="human draft read")
        result = []
        sender = threading.Thread(
            target=lambda: result.append(send(iso, name, "while typing", timeout=40))
        )
        sender.start()
        wait_for(lambda: ptyhost.probe(sock).get("draft_phase"), desc="input held")
        os.write(fd, b" plus new keys")
        wait_for(
            lambda: ptyhost.probe(sock).get("held_bytes") == len(b" plus new keys"),
            desc="new input cached",
        )
        sender.join(40)
        assert not sender.is_alive() and result[0].returncode == 0, result
        expected = "café plus new keys"
        wait_for(
            lambda: ptydraft.screen(World(iso.cfg).tmux, name, "claude") == expected,
            desc="draft restored then held keys",
        )
        assert ptyhost.probe(sock)["human_hex"] == expected.encode().hex()
        assert len(arrivals(iso, uuid, "while typing")) == 1
        os.write(fd, b"\x15")
        wait_for(lambda: ptyhost.probe(sock)["human_pending"] == 0, desc="line cleared")
        assert "input line is empty" in iso.run("draft", name).stderr
        os.write(fd, b"submitted\r")
        wait_for(lambda: len(arrivals(iso, uuid, "submitted")) == 1, desc="human submit")
        assert ptyhost.probe(sock)["human_pending"] == 0


def test_pds_07_read_only_inspection_and_send_use_the_same_probe_and_screen(iso, monkeypatch):
    """A screen-empty/compose-nonempty disagreement cannot be called EMPTY."""
    world = SimpleNamespace(cfg=iso.cfg, tmux=SimpleNamespace(has_human_client=lambda name: True))
    monkeypatch.setattr(ptydraft, "screen", lambda *args: "")
    monkeypatch.setattr(mapping, "load", lambda *args: {"pty": True, "uuid": "u"})
    monkeypatch.setattr(ptyhost, "socket_for", lambda *args: None)
    assert ptydraft.inspect(world, "n", "claude") == ({"unavailable": True}, "")
    assert drafts.classify(world, "n", "claude")[0] == drafts.UNDECIDABLE
    monkeypatch.setattr(ptyhost, "socket_for", lambda *args: "/s")
    valid = {"human_hex": "", "human_pending": 0, "human_exact": True}
    monkeypatch.setattr(ptyhost, "probe", lambda *args: valid)
    assert drafts.classify(world, "n", "claude") == (drafts.EMPTY, "")
    monkeypatch.setattr(ptydraft, "screen", lambda *args: "visible")
    for extra in (
        {"draft_cache": "/saved"},
        {"human_exact": False},
        {"human_hex": "20"},
        {"human_pending": 1},
    ):
        valid.update(extra)
        state, text = drafts.classify(world, "n", "claude")
        assert state == drafts.UNDECIDABLE and "pty compose:" in text and "hex" not in text
        valid = {"human_hex": "", "human_pending": 0, "human_exact": True}
    valid.update(human_hex=b"stale".hex(), human_pending=5)
    monkeypatch.setattr(ptydraft, "screen", lambda *args: "")
    assert drafts.classify(world, "n", "claude") == (drafts.EMPTY, "")
    monkeypatch.setattr(ptydraft, "screen", lambda *args: "a draft")
    valid.update(human_hex=b"a draft".hex(), human_pending=7)
    assert drafts.classify(world, "n", "claude") == (drafts.HUMAN_ATTACHED, "a draft")
    monkeypatch.setattr(mapping, "load", lambda *args: {})
    assert ptydraft.inspect(world, "n", "claude") == ({}, "a draft")
    # The shared screen sensor refuses an unreadable prompt; no tracker can override it.
    monkeypatch.undo()
    pane = SimpleNamespace(
        capture_pane=lambda *args: "pane",
        cursor=lambda *args: (0, 0),
        capture_pane_esc=lambda *args: "pane",
    )
    monkeypatch.setattr(engines, "input_is_empty", lambda *args: None)
    assert ptydraft.screen(pane, "n", "claude") is None
    monkeypatch.setattr(engines, "input_is_empty", lambda *args: False)
    monkeypatch.setattr(engines, "input_line_text", lambda *args: None)
    assert ptydraft.screen(pane, "n", "claude") is None


def test_pds_08_restore_verb_and_lost_reply_never_resend_the_message(iso, monkeypatch, capsys):
    from cct import cli, resolve

    world = SimpleNamespace(cfg=iso.cfg, tmux=SimpleNamespace(has_session=lambda name: True))
    monkeypatch.setattr(resolve, "World", lambda cfg: world)
    monkeypatch.setattr(mapping, "load", lambda *args: {})
    monkeypatch.setattr(ptyhost, "socket_for", lambda *args: None)
    with pytest.raises(CctError, match="live PTY face"):
        cli.cmd_draft(iso.cfg, ["n", "--restore"])
    monkeypatch.setattr(ptyhost, "socket_for", lambda *args: "/s")
    for rep, expected in (
        ({"ok": False, "reason": "not saved"}, 2),
        ({"ok": True, "draft_restored": False, "draft_error": "mismatch"}, 2),
        ({"ok": True, "draft_restored": True}, 0),
    ):
        monkeypatch.setattr(ptyhost, "request", lambda *args, _rep=rep, **kw: _rep)
        assert cli.cmd_draft(iso.cfg, ["n", "--restore"]) == expected
    assert "mismatch" in capsys.readouterr().err
    monkeypatch.setattr(
        ptyhost,
        "request",
        lambda *args, **kw: {
            "ok": False,
            "reason": "mismatch",
            "human_hex": "20",
            "human_pending": 1,
        },
    )
    with pytest.raises(ptyhost.PenRefusedError, match=r"compose: 1 byte\(s\)") as exc:
        ptydraft.send_stashed(world, "n", "/s", "message")
    assert exc.value.reason == "human-pending"
    seen = []
    monkeypatch.setattr(mapping, "load", lambda *args: {"engine": "codex"})
    monkeypatch.setattr(
        ptyhost,
        "request",
        lambda path, req, **kw: seen.append(req) or {"ok": True, "draft_restored": True},
    )
    assert ptydraft.send_stashed(world, "n", "/s", "message")["draft_restored"]
    assert seen[-1] == {"op": "draft-send", "engine": "codex", "text": "message"}
    monkeypatch.setattr(
        ptyhost, "request", lambda *args, **kw: (_ for _ in ()).throw(failed("socket gone"))
    )
    rep = ptydraft.send_stashed(world, "n", "/s", "message")
    assert rep["ok"] and not rep["draft_restored"] and "uncertain" in rep["draft_error"]
    stderr = capsys.readouterr().err
    assert "Do not resend" in stderr and "keyboard is RELEASED" in stderr


def test_pds_09_invalid_capture_broken_lane_and_foreign_cache_stay_safe(tx):
    f, s = tx, tx.stash
    f.tracker.restore_bytes(b"\xff")
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.tick()
    assert not reply(b)["ok"] and s.saved["draft"] == "ff" and not f.to_engine.buf
    # A cached draft from another incarnation is never replayed into this engine.
    s.saved["launch"] = "old launch"
    a, b = connection()
    assert not s.start(a, {}, restore=True)
    a.close()
    assert "no matching" in reply(b)["reason"]
    s.saved["launch"] = f.args.launch
    s.saved["draft"] = b"draft".hex()
    s.persist("clearing")
    a, b = connection()
    assert s.start(a, {}, restore=True)
    f.to_engine.broken = True
    s.tick()
    assert not reply(b)["draft_restored"] and s.active
    # A pending cache excludes ordinary injectors, even with clear=True.
    a, b = connection()
    assert not f._start_inject(a, {"text": "unsafe", "clear": True})
    a.close()
    assert reply(b)["reason"] == "draft recovery pending"
    a, b = connection()
    f._handle(a, {"op": "draft-send", "text": "unsafe"})
    assert reply(b)["reason"] == "draft recovery pending"


def test_pds_10_empty_draft_still_holds_the_input_stream_and_partial_send_is_uncertain(tx):
    f, s = tx, tx.stash
    f.tracker.clear()
    s.current = ""
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.tick()
    s.tick()
    assert f.inject is not None and s.saved["entered"]
    # A write blocked past the deadline may already have accepted part of the message.
    s.deadline = 0
    s.tick()
    rep = reply(b)
    assert rep["ok"] and not rep["draft_restored"]
    # Nothing to restore: the record is kept aside at once, so it blocks no later send.
    assert not s.active and not os.path.exists(s.path)
    (kept,) = ptydraft.parked_stashes(s.path)
    assert json.load(open(kept))["entered"]
    flush(f)
    # Successful empty-draft sends restore by verification, without typing a paste.
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.tick()
    s.tick()
    flush(f)
    f._tick_inject()
    f._watch_echo(b"message")
    send_enter(f)
    s.output = True
    s.tick()
    assert s.saved["phase"] == "restoring" and not f.to_engine.buf
    s.tick()
    s.tick()
    assert reply(b)["draft_restored"] and f.tracker.pending == 0


@pytest.mark.integration
@pytest.mark.parametrize("verdict", ["confirmed", "removed"])
def test_pds_11_confirmed_delivery_with_restore_failure_is_rc5_and_never_a_retry(
    iso, monkeypatch, capsys, verdict
):
    from cct import messaging

    name, uuid, ident = spawn_pen(iso, "pds-verdict", env={"DUMMY_COMPOSER": "1"})
    face_sock(iso, name, ident)
    original = ptydraft.send_stashed

    def fail_restore(*args):
        rep = original(*args)
        return {
            **rep,
            "draft_restored": False,
            "draft_error": "verification failed",
            "draft_cache": "/saved",
        }

    monkeypatch.setattr(ptydraft, "send_stashed", fail_restore)
    if verdict == "removed":
        monkeypatch.setattr(
            messaging, "_verify_turn", lambda *args, **kw: (messaging.REMOVED, "transcript")
        )
        monkeypatch.setattr(messaging, "_remove_is_terminal", lambda *args: True)
    with attached(iso, name):
        assert (
            messaging.send(
                iso.cfg, World(iso.cfg), name, "confirmed despite restore problem", fast=True
            )
            == 5
        )
    assert len(arrivals(iso, uuid, "confirmed despite restore problem")) == 1
    stderr = capsys.readouterr().err
    assert ("message confirmed" if verdict == "confirmed" else "DELIVERED-UNCONFIRMED") in stderr


def test_pds_12_keyboard_protocol_submits_and_clears_are_not_neutral():
    """Kitty releases cannot clear a later draft; press/repeat C-u/C-c act normally."""
    submits = (
        b"\x1b[13u",
        b"\x1b[13;1u",
        b"\x1b[13;5u",
        b"\x1b[13;1:2u",
        b"\x1b[13:13;1u",
        b"\x1b[57414u",
        b"\x1bOM",
        b"\x1b[27;1;13~",
    )
    clears = (
        b"\x1b[21u",
        b"\x1b[3;5u",
        b"\x1b[117;5u",
        b"\x1b[99;5u",
        b"\x1b[85;6u",
        b"\x1b[67;6u",
        b"\x1b[27;5;117~",
        b"\x1b[27;5;99~",
    )
    for seq in submits + clears:
        for split in range(len(seq) + 1):
            t = ptyhost.ComposeTracker()
            t.feed(b"human draft")
            t.feed(seq[:split])
            t.feed(seq[split:])
            assert t.pending == 0 and not t.raw and t.snapshot()["human_exact"], (seq, split)
    t.feed(b"next draft\x1b[13;1:3u")
    assert bytes(t.raw) == b"next draft"  # release event is neutral
    t.clear()
    t.feed(b"\x1b[97u")
    assert bytes(t.raw) == b"a"
    t.feed(b"\x1b[97;5u")
    assert not t.exact and bytes(t.raw) == b"a"  # Ctrl-A is an edit, not the letter a
    t.clear()
    t.feed(b"\x1b[57358u")
    assert not t.exact


@pytest.mark.parametrize("tracked", [b"draft", b""])
def test_pds_13_proven_empty_prompt_reconciles_stale_counts_under_the_hold(tx, tracked):
    f, s = tx, tx.stash
    f.tracker.restore_bytes(tracked)
    if not tracked:
        f.tracker.exact = False
    s.current = ""
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.tick()
    assert f.tracker.pending == len(tracked) and not f.to_engine.buf  # first fresh empty screen
    s.tick()
    assert f.tracker.pending == 0 and s.saved["draft"] == ""
    assert s.saved["stale_compose"] == tracked.hex()
    s.tick()
    flush(f)
    f._tick_inject()
    f._watch_echo(b"message")
    send_enter(f)
    s.output = True
    s.tick()
    s.tick()
    s.tick()
    assert reply(b)["draft_restored"]
    assert s.audit_rows[0][0] == "draft-reconcile"
    assert f"bytes={len(tracked)}" in s.audit_rows[0][1]
    assert not ptydraft.empty_authoritative("", {"human_incomplete": True})
    assert not ptydraft.empty_authoritative(None, {})


@pytest.mark.integration
def test_pds_14_real_attached_kitty_enter_resets_the_tracker(iso):
    """Capture the actual CSI-u bytes at the engine, plus a reset compose count."""
    name, uuid, ident = spawn_pen(iso, "pds-kitty", env={"DUMMY_COMPOSER": "1"})
    sock = face_sock(iso, name, ident)
    with attached(iso, name) as fd:
        for index, seq in enumerate((b"\x1b[13u", b"\x1b[13;1u", b"\x1b[27;1;13~", b"\x1b[57414u")):
            text = "kitty submission " + str(index)
            os.write(fd, text.encode())
            wait_for(
                lambda text=text: ptyhost.probe(sock)["human_pending"] == len(text),
                desc="typed text",
            )
            os.write(fd, seq)
            got = wait_for(
                lambda text=text: arrivals(iso, uuid, text), desc="encoded Enter accepted"
            )
            # tmux 3.2a normalizes some modified Enter forms to plain LF.
            # Bare CSI 13u reaches the face/engine unchanged: a real byte capture.
            assert got[0]["raw"].endswith((seq.decode(), "\n")), got
            if index == 0:
                assert got[0]["raw"].endswith("\x1b[13u"), got
            assert ptyhost.probe(sock)["human_pending"] == 0
            wait_for(
                lambda: ptydraft.screen(World(iso.cfg).tmux, name, "claude") == "",
                desc="empty prompt",
            )
            assert "input line is empty" in iso.run("draft", name).stderr
        r = send(iso, name, "send after kitty Enter", timeout=40)
        assert r.returncode == 0, r.stderr
        assert len(arrivals(iso, uuid, "send after kitty Enter")) == 1


@pytest.mark.integration
@pytest.mark.parametrize("source", ["inbox", "outbox"])
def test_pds_15_send_backlog_and_replay_use_the_same_stash_carrier(iso, source):
    from cct import inbox, outbox

    name, uuid, ident = spawn_pen(iso, "pds-backlog", env={"DUMMY_COMPOSER": "1"})
    sock = face_sock(iso, name, ident)
    draft = "human draft survives backlog"
    type_draft(iso, name, draft)
    wait_for(lambda: ptyhost.probe(sock)["human_pending"] == len(draft), desc="draft counted")
    if source == "inbox":
        inbox.park(iso.cfg, name, "peer", "earlier update")
    else:
        strand(iso, name, "peer", "earlier update")
    with attached(iso, name):
        r = send(iso, name, "trigger update", timeout=45)
        assert r.returncode == 0, r.stderr
        assert ptydraft.screen(World(iso.cfg).tmux, name, "claude") == draft
        assert ptyhost.probe(sock)["human_hex"] == draft.encode().hex()
    got = [rec for rec in iso.dummy_received(uuid) if "update" in rec["text"]]
    assert [rec["text"] for rec in got] == [
        "[from peer] earlier update",
        "[from unknown-agent] trigger update",
    ]
    assert not inbox.has_mail(iso.cfg, name) and not outbox.stranded(iso.cfg, name)


@pytest.mark.integration
def test_pds_16_restore_types_original_bytes_without_creating_a_paste_chip(iso):
    name, uuid, ident = spawn_pen(
        iso, "pds-chip", env={"DUMMY_COMPOSER": "1", "DUMMY_COMPOSER_PASTE_CHIP": "1"}
    )
    sock = face_sock(iso, name, ident)
    draft = "human draft survives paste chips"
    type_draft(iso, name, draft)
    wait_for(lambda: ptyhost.probe(sock)["human_pending"] == len(draft), desc="typed draft")
    with attached(iso, name):
        r = send(iso, name, "deliver now", timeout=35)
        assert r.returncode == 0, r.stderr
        assert ptydraft.screen(World(iso.cfg).tmux, name, "claude") == draft
        assert ptyhost.probe(sock)["human_hex"] == draft.encode().hex()
    assert len(arrivals(iso, uuid, "deliver now")) == 1


# ── cct-26: the human keyboard is never held indefinitely ─────────────────────────────
def _begin_hold(f, s):
    a, b = connection()
    assert s.start(a, {"text": "message"})
    return b


def test_pds_20_mouse_reports_are_never_held_counted_or_replayed(tx):
    f, s = tx, tx.stash
    _begin_hold(f, s)
    sgr = b"\x1b[<35;120;45M"
    for chunk in (sgr * 400, b"\x1b[<35;1", b"2;3M", b"\x1b[M ab", b"\x1b[M", b" ab", b"\x1b[<3"):
        f.to_engine.buf += chunk
        f._on_lane(f.to_engine, chunk)
    assert not f.to_engine.paused and s.saved["held"] == "" and s.carry == b"\x1b[<3"
    f.to_engine.buf.clear()
    f.to_engine.buf += b"5;1;1Mok"
    f._on_lane(f.to_engine, b"5;1;1Mok")
    assert bytes.fromhex(s.saved["held"]) == b"ok"
    assert s.holding and not f.to_engine.buf


def test_pds_21_failure_releases_keyboard_and_never_replays_an_enter(tx, monkeypatch):
    """cct-28: what was typed BEFORE the first Enter goes back; the Enter and the rest do not."""
    f, s = tx, tx.stash
    notes = []
    monkeypatch.setattr(s, "notify", notes.append)
    b = _begin_hold(f, s)
    f.to_engine.buf.clear()
    f._on_lane(f.to_engine, b"asd\rmore\n")
    s.finish("sending did not verify")
    reply(b)
    assert not s.holding and not f.to_engine.paused
    assert bytes(f.to_engine.buf) == b"asd" and bytes(f.tracker.raw).endswith(b"asd")
    f.to_engine.buf.clear()
    saved = json.load(open(s.path))
    assert saved["released"] and saved["held"] == "" and saved["dropped"] == b"\rmore\n".hex()
    assert ptydraft.safe_replay(b"\nx") == (b"", b"\nx")  # an Enter first: nothing replays
    assert ptydraft.safe_replay(b"plain") == (b"plain", b"")
    assert notes and "released" in notes[-1]
    # after release the keyboard is live again: bytes flow to the tracker, not the cache
    f._on_lane(f.to_engine, b"z")
    assert saved["held"] == "" and bytes(f.tracker.raw).endswith(b"z")


def test_pds_22_orphaned_hold_is_released_at_the_cap(tx):
    f, s = tx, tx.stash
    s.saved = {
        "launch": f.args.launch,
        "name": "sandbox",
        "engine": "claude",
        "draft": "",
        "held": "",
    }
    s.persist("failed")
    s.hold_until = time.monotonic() + 100
    s.tick()  # within the cap: nothing happens
    assert s.holding
    f._on_lane(f.to_engine, b"typed\n")
    s.hold_until = 0
    s.tick()
    assert not s.holding and not f.to_engine.paused
    assert json.load(open(s.path))["dropped"] == b"\n".hex()
    assert bytes(f.to_engine.buf) == b"typed"
    s.tick()  # released: a second tick is a no-op
    # cct-28: a cache RELOADED by a new face has no transaction behind it. Its hold ends on
    # the first tick instead of costing the human another full cap of a dead keyboard.
    s.saved.pop("released")
    s.persist("sending")
    fresh = ptydraft.Stash(f)
    assert fresh.holding and fresh.hold_until <= time.monotonic()
    time.sleep(0.002)
    fresh.tick()
    assert not fresh.holding and json.load(open(s.path))["error"] == "hold cap exceeded"


def test_pds_23_transaction_deadline_is_bounded_by_the_hold_cap(tx):
    f, s = tx, tx.stash
    b = _begin_hold(f, s)
    s.deadline = time.monotonic() + 1000
    s.hold_until = 0
    s.tick()
    assert "did not verify" in reply(b)["draft_error"] and not s.holding


def test_pds_24_stale_launch_cache_is_parked_not_held(tx):
    f = tx
    path = f.stash.path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write = json.dumps({"launch": "an-older-launch", "held": "61", "phase": "failed"})
    open(path, "w").write(write)
    fresh = ptydraft.Stash(f)
    assert not fresh.active and not fresh.holding and not os.path.exists(path)
    assert any(
        n.startswith(os.path.basename(path) + ".parked-") for n in os.listdir(os.path.dirname(path))
    )


def test_pds_25_restore_rearms_a_released_cache_and_notify_is_never_fatal(tx, monkeypatch):
    f, s = tx, tx.stash
    b = _begin_hold(f, s)
    s.finish("boom")
    reply(b)
    assert s.active and not s.holding
    a, b = connection()
    assert s.start(a, {}, restore=True) and s.holding
    monkeypatch.setattr(s.tmux, "run", lambda *a, **k: (_ for _ in ()).throw(failed("tmux down")))
    s.notify("x")  # swallowed


def test_pds_26_start_notifies_the_human_why_input_is_held(tx, monkeypatch):
    f, s = tx, tx.stash
    calls = []
    monkeypatch.setattr(
        s.tmux,
        "run",
        lambda *a, **k: calls.append(a) or types.SimpleNamespace(returncode=0, stdout=""),
    )
    _begin_hold(f, s)
    shown = [c for c in calls if c[0] == "display-message"]
    assert shown and "keyboard is held" in shown[0][-1]


# ── cct-26: a multi-line send must submit, and prove it left the input box ─────────────
CHIP = "[Pasted text #13 +22 lines]"
# vibe's collapse marker (P1 2026-12-21, measured on the vibe-humangate-g wedge): the count
# is EXACT -- it names the character count of the paste cct sent.
VIBE_MARKER = "[Pasted 1279 characters]"


def _inject_multiline(f):
    text = "\n".join(f"line {i}" for i in range(23))
    f.tracker.clear()
    a, b = connection()
    assert f._start_inject(a, {"text": text})
    flush(f)
    f._tick_inject()  # chunk written
    assert bytes(f.to_engine.buf) == b""  # the Enter is NOT in the paste write
    return b


def _enter_phase(f):
    f.inject.written_at -= ptyhost.ENTER_SETTLE
    f._tick_inject()
    assert bytes(f.to_engine.buf) == b"\r"
    flush(f)
    f._tick_inject()  # enter_at stamped
    f.inject.enter_at -= ptyhost.CHIP_WAIT


def _retry_enter(f):
    """The chip was read as still present: one more Enter, written, and its wait served."""
    assert bytes(f.to_engine.buf) == b"\r"
    flush(f)
    f._tick_inject()
    f.inject.enter_at -= ptyhost.CHIP_WAIT


def test_pds_27_multiline_enter_is_separate_and_a_stuck_chip_gets_more_enters(tx, monkeypatch):
    """cct-28: Enter is pressed again for as long as OUR chip is provably still in the box."""
    f = tx
    f.session = "sandbox"
    shows = iter([CHIP, CHIP, CHIP, ""])  # a loaded TUI: three Enters dropped, then it submits
    monkeypatch.setattr(ptydraft, "screen", lambda *a: next(shows))
    b = _inject_multiline(f)
    f._watch_echo(CHIP.encode())
    _enter_phase(f)
    for n in (1, 2, 3):
        f._tick_inject()  # chip still there -> one more Enter, never two at once
        assert f.inject.enter_retries == n
        _retry_enter(f)
    f._tick_inject()
    rep = reply(b)
    assert rep["submitted"] is True and rep["echo"] == "placeholder" and rep["enter_retries"] == 3
    assert "submitted=yes enter_retries=3" in ptyhost.receipt_text(rep)
    assert "submitted" not in ptyhost.receipt_text({**rep, "submitted": None, "enter_retries": 0})


def test_pds_28_chip_that_never_submits_is_reported_not_confirmed(tx, monkeypatch):
    f = tx
    monkeypatch.setattr(ptydraft, "screen", lambda *a: CHIP)
    b = _inject_multiline(f)
    _enter_phase(f)
    for _ in range(ptyhost.ENTER_RETRIES):
        f._tick_inject()
        _retry_enter(f)
    f._tick_inject()  # the bound: no further Enter, an honest verdict
    assert not f.to_engine.buf
    rep = reply(b)
    assert rep["submitted"] is False and rep["enter_retries"] == ptyhost.ENTER_RETRIES
    assert "submitted=no" in ptyhost.receipt_text(rep)


def test_pds_32_a_long_send_does_not_wait_out_the_echo_window(tx, monkeypatch):
    """cct-28: a chip never echoes its first line, so the box is read as soon as Enter settled.

    Every long send used to sit in the 1.5 s echo window (echo=none, echo_ms~1500 on the bus)
    with the attached human's keyboard held for all of it.
    """
    f = tx
    monkeypatch.setattr(ptydraft, "screen", lambda *a: "")
    b = _inject_multiline(f)
    _enter_phase(f)
    assert time.monotonic() - f.inject.written_at < f.inject.echo_timeout
    f._tick_inject()
    rep = reply(b)
    assert rep["submitted"] is True and rep["echo"] == "none" and rep["echo_ms"] < 1000


def test_pds_33_a_single_line_gets_its_enter_at_once_and_a_paste_chip_gets_the_settle(tx):
    """cct-30: #190 charged every healthy send the chip's settle (0.3 s, paid as a 0.5 s tick)."""
    f = tx
    f.tracker.clear()
    a, b = connection()
    assert f._start_inject(a, {"text": "one short line"})
    flush(f)
    f._tick_inject()  # chunk written
    f._tick_inject()  # no settle: the Enter is queued on the very next tick, a separate write
    assert bytes(f.to_engine.buf) == b"\r" and f.inject.enter_sent
    flush(f)
    f._tick_inject()
    f._watch_echo(b"one short line")
    f._tick_inject()
    assert reply(b)["echo"] == "observed"
    b = _inject_multiline(f)
    f._tick_inject()  # a chip is coming: the Enter waits for ENTER_SETTLE
    assert not f.inject.enter_sent and not f.to_engine.buf
    _enter_phase(f)
    f.inject.conn.close()
    f.inject = None
    b.close()


# ── P1 2026-12-21: vibe collapses a paste into "[Pasted N characters]" ────────────────


def _inject_vibe_long(f):
    """One 1279-char SINGLE-LINE paste (the incident's shape): multi by length, engine=vibe."""
    text = "v" * 1279
    f.tracker.clear()
    a, b = connection()
    assert f._start_inject(a, {"text": text, "engine": "vibe"})
    flush(f)
    f._tick_inject()  # chunk written; the Enter is NOT in the paste write
    assert bytes(f.to_engine.buf) == b""
    return b


def test_pds_40_the_vibe_race_one_dropped_enter_is_repaired_by_a_counted_retry(tx, monkeypatch):
    """P1 2026-12-21 (vibe-humangate-g): the Enter landed before the collapse and vibe
    dropped it, so cct's own paste sat unsubmitted for ~20 min and every later send refused it
    as a foreign draft. The marker's EXACT count proves it ours, so Enter is pressed again
    while it provably stands, and the send is confirmed only once the box reads empty.
    FIX-REVERT: make `_chip_is_ours` refuse the vibe marker -> no retry Enter -> RED."""
    f = tx
    f.session = "sandbox"
    shows = iter([VIBE_MARKER, ""])  # one dropped Enter, then the retry submits
    monkeypatch.setattr(ptydraft, "screen", lambda *a: next(shows))
    b = _inject_vibe_long(f)
    f._watch_echo(VIBE_MARKER.encode())  # the marker the engine painted
    assert f.inject.echo == "placeholder"  # the sticky chip flag: the submit check must look
    _enter_phase(f)
    f._tick_inject()  # the marker is provably ours and still in the box: one more Enter
    assert f.inject.enter_retries == 1
    _retry_enter(f)
    f._tick_inject()  # the box reads empty: submitted
    rep = reply(b)
    assert rep["submitted"] is True and rep["echo"] == "placeholder"
    assert rep["enter_retries"] == 1 and "chip" not in rep


def test_pds_41_a_vibe_chip_that_never_submits_is_reported_with_its_marker(tx, monkeypatch):
    """The bound is honest: after ENTER_RETRIES the verdict is submitted=no and the receipt
    NAMES the stuck marker, so the sender's rc 5 names it too (never "a human draft")."""
    f = tx
    monkeypatch.setattr(ptydraft, "screen", lambda *a: VIBE_MARKER)
    b = _inject_vibe_long(f)
    _enter_phase(f)
    for _ in range(ptyhost.ENTER_RETRIES):
        f._tick_inject()
        _retry_enter(f)
    f._tick_inject()
    rep = reply(b)
    assert rep["submitted"] is False and rep["enter_retries"] == ptyhost.ENTER_RETRIES
    assert rep["chip"] == VIBE_MARKER


def test_pds_42_a_foreign_vibe_count_never_gets_our_enter(tx, monkeypatch):
    """The count does not name our text: a HUMAN's collapsed paste. Our Enter must not submit
    it — no retries at all, an honest submitted=no, the foreign marker named in the receipt."""
    f = tx
    monkeypatch.setattr(ptydraft, "screen", lambda *a: "[Pasted 42 characters]")
    b = _inject_vibe_long(f)
    _enter_phase(f)
    f._tick_inject()
    rep = reply(b)
    assert rep["submitted"] is False and rep["enter_retries"] == 0
    assert rep["chip"] == "[Pasted 42 characters]"
    assert not f.to_engine.buf  # nothing further typed into a human's box


def test_pds_43_the_chip_licence_is_the_count_for_vibe_the_shape_for_claude(tx):
    """`_chip_is_ours` in one matrix: claude's chip has no count (the pre-paste clear is the
    licence), vibe's marker is licensed ONLY by an exact char/byte match, and a marker with a
    human's words around it is a draft, never a licence."""
    f = tx
    _inject_vibe_long(f)
    inj = f.inject
    assert f._chip_is_ours(inj, CHIP) is True  # claude-shaped: licensed as before (cct-28)
    assert f._chip_is_ours(inj, VIBE_MARKER) is True  # 1279 names our 1279-char text
    assert f._chip_is_ours(inj, "[Pasted 42 characters]") is False  # a foreign paste
    assert f._chip_is_ours(inj, "see " + VIBE_MARKER + " and words") is False  # a draft
    f._watch_echo(b"some unrelated output row")  # no needle, no chip of either shape
    assert inj.echo == "none"  # ordinary output is not a chip: the submit check is not armed
    f.inject.conn.close()
    f.inject = None


def test_pds_34_the_loop_ticks_fast_only_while_a_transaction_is_in_flight(tx, monkeypatch):
    """cct-28/30: phases advance on ticks; at the idle 0.5 s a quiet pane mostly waited."""
    f, s = tx, tx.stash
    seen = []
    monkeypatch.setattr(f, "_tick_inject", lambda: None)
    monkeypatch.setattr(s, "tick", lambda: None)
    monkeypatch.setattr(f, "_check_ends", lambda: None)
    f.from_engine = f.to_engine
    f.lanes = [f.to_engine]
    a, b = connection()
    f.inject = None
    s.conn = None
    # what the NEXT round will find: still idle, an injection in flight, a draft transaction
    calls = iter([(None, None), (object(), None), (None, a)])

    def paced(lanes, extra, timeout):
        seen.append(timeout)
        try:
            f.inject, s.conn = next(calls)
        except StopIteration:
            f.inject, s.conn, f.exit_code = None, None, 0
        return [], []

    monkeypatch.setattr(ptyhost, "pump_step", paced)
    f._loop()
    assert seen == [ptyhost.TICK_IDLE, ptyhost.TICK_IDLE, ptyhost.TICK_BUSY, ptyhost.TICK_BUSY]
    a.close()
    b.close()


def test_pds_35_a_proven_stuck_chip_releases_the_keyboard_at_once(tx):
    """cct-28: the pen gave up with the chip in the box: do not sit out the rest of the cap."""
    f, s = tx, tx.stash
    f.tracker.clear()
    s.current = ""
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.tick()
    s.tick()
    assert s.saved["phase"] == "sending" and f.inject is not None
    reads = []
    s._read = lambda: reads.append(1) or ""
    s.tick()  # the pen is still typing: no screen read can advance this phase
    assert not reads and s.holding
    f._on_lane(f.to_engine, b"note\r")
    f.inject = None
    s.receipt = {"ok": True, "submitted": False, "queued": 0}
    assert time.monotonic() < s.hold_until  # well inside the cap
    s.tick()
    rep = reply(b)
    assert rep["ok"] and rep["draft_restored"] is False and "paste chip" in rep["draft_error"]
    assert not s.holding and not reads
    assert json.load(open(s.path))["dropped"] == b"\r".hex()


def test_pds_29_unreadable_screen_is_unproven_and_chip_wait_is_respected(tx, monkeypatch):
    f = tx

    def down(*a):
        raise failed("tmux down")

    monkeypatch.setattr(ptydraft, "screen", down)
    b = _inject_multiline(f)
    f._watch_echo(CHIP.encode())
    f.inject.written_at -= ptyhost.ENTER_SETTLE
    f._tick_inject()
    assert f.inject.enter_sent
    f._tick_inject()  # Enter not yet written: wait
    assert f.inject.enter_at == 0.0
    flush(f)
    f._tick_inject()
    f._tick_inject()  # inside CHIP_WAIT: not read yet
    assert f.inject is not None
    f.inject.enter_at -= ptyhost.CHIP_WAIT
    f._tick_inject()
    assert reply(b)["submitted"] is None


def test_pds_30_enter_that_the_engine_never_reads_is_reported_at_30s(tx):
    f = tx
    b = _inject_multiline(f)
    f.inject.written_at -= ptyhost.ENTER_SETTLE
    f._tick_inject()
    f.inject.started -= 31
    f.inject.mark = f.to_engine.written + 10**6
    f._tick_inject()
    assert reply(b)["ok"] and f.inject is None


@pytest.mark.integration
@pytest.mark.parametrize("submitted", [False, None])
def test_pds_31_a_chip_still_in_the_box_is_never_turn_confirmed(
    iso, monkeypatch, capsys, submitted
):
    """cct-26: a chip the pen PROVED was still in the box is rc 5 even with a transcript match.

    cct-28: an UNREADABLE box (None) is not that proof. The payload is in the target's
    transcript, so the send is confirmed; rc 5 there mislabelled delivered messages.
    """
    from cct import messaging

    name, uuid, ident = spawn_pen(iso, "pds-chip", env={"DUMMY_COMPOSER": "1"})
    face_sock(iso, name, ident)
    original = ptydraft.send_stashed
    body = "\n".join(f"report line {i}" for i in range(25))

    def chip(*args):
        rep = original(*args)
        return {**rep, "echo": "placeholder", "submitted": submitted}

    monkeypatch.setattr(ptydraft, "send_stashed", chip)
    with attached(iso, name):
        rc = messaging.send(iso.cfg, World(iso.cfg), name, body, fast=True)
    err = capsys.readouterr().err
    if submitted is None:
        assert rc == 0 and "turn confirmed" in err and "paste chip" not in err
        return
    assert rc == 5 and "paste marker" in err and "turn confirmed" not in err


@pytest.mark.integration
@pytest.mark.parametrize("submitted", [False, True])
def test_pds_36_a_stuck_send_names_the_chip_and_never_says_the_keyboard_is_held(
    iso, monkeypatch, capsys, submitted
):
    """cct-30: the stuck cell is UNCONFIRMED, so that is the line that must name the chip.

    M12 measured 0 of 13 stuck sends printing the chip wording (it sat behind a confirmed
    turn, which a stuck message never has) and 4 of 4 saying "input may remain held" with
    the cache already `released: true`.
    """
    from cct import messaging

    name, uuid, ident = spawn_pen(iso, "pds-stuck", env={"DUMMY_COMPOSER": "1"})
    face_sock(iso, name, ident)
    original = ptydraft.send_stashed

    def stuck(*args):
        monkeypatch.setattr(
            ptyhost,
            "request",
            lambda *a, **k: (
                {"ok": True, "written": 9, "queued": 0}
                | {"submitted": submitted, "enter_retries": 4, "draft_restored": False}
                | {"draft_error": "message is still in the input box", "draft_cache": "/saved"}
            ),
        )
        return original(*args)

    monkeypatch.setattr(ptydraft, "send_stashed", stuck)
    monkeypatch.setattr(messaging, "_verify_turn", lambda *a, **kw: (messaging.UNKNOWN, None))
    with attached(iso, name):
        assert messaging.send(iso.cfg, World(iso.cfg), name, "l1\nl2", fast=True) == 5
    err = capsys.readouterr().err
    assert "DELIVERED-UNCONFIRMED" in err and "may remain held" not in err
    assert "keyboard is RELEASED" in err
    assert ("STILL IN THE INPUT BOX as a paste chip after 5 Enter(s)" in err) is (not submitted)


# ── cct-36 (audit g/h/j) ──────────────────────────────────────────────────────────────
def test_pds_32_a_failure_while_releasing_never_replays_the_held_keys_twice(tx):
    f, s = tx, tx.stash
    b = _begin_hold(f, s)
    s.saved["held"] = b"abc".hex()
    s.persist("restoring")
    s.current = "draft"
    s.saved["phase"] = "restoring"
    s._release()  # the held keys are now in the lane buffer, once
    assert bytes(f.to_engine.buf) == b"abc" and s.saved["held"] == ""
    s.deadline = 0  # the engine stops reading: the failure path runs
    s.tick()
    reply(b)
    assert bytes(f.to_engine.buf) == b"abc"  # still exactly once


def test_pds_33_a_refused_injection_is_answered_once_and_the_keyboard_is_released(tx, monkeypatch):
    f, s = tx, tx.stash
    f.tracker.clear()
    s.current = ""
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.tick()
    from cct.ptyhost import _send_json

    def refusing(conn, req):
        _send_json(conn, {"ok": False, "reason": "holder-lost-no-engine"})
        return False

    monkeypatch.setattr(f, "_start_inject", refusing)
    s.tick()
    rep = json.loads(ptyhost._read_line(b))
    assert rep["reason"] == "holder-lost-no-engine"
    assert s.conn is None and not s.holding
    b.settimeout(0.2)
    assert b.recv(100) == b""  # the one reply, then the connection closed: no second reply
    b.close()


def test_pds_34_a_hung_tmux_is_bounded_and_backed_off(tx, monkeypatch):
    f, s = tx, tx.stash
    assert s.tmux.cfg.tmux_timeout <= 1.0
    calls = []

    def hung(*args):
        calls.append(args)
        raise failed("tmux did not answer")

    monkeypatch.undo()
    s.saved = {"name": "sandbox", "engine": "claude"}
    monkeypatch.setattr(ptydraft, "screen", hung)
    assert s._read() is None and s._read() is None
    assert len(calls) == 1  # the second read inside the backoff never touched tmux
    s.tmux_down_until = 0
    assert s._read() is None and len(calls) == 2


def test_pds_35_arrow_edited_draft_is_captured_from_the_stable_screen(tx):
    """cct-38: a tracker the arrow keys made inexact is replaced by two equal screen reads."""
    f, s = tx, tx.stash
    f.tracker.feed(b"\x1b[D")  # Left arrow: the tracker no longer knows the box
    assert not f.tracker.exact
    s.current = "drafts"  # what the box really shows
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.tick()
    assert not f.to_engine.buf and s.saved["phase"] == "capture"  # one read is not stable
    s.current = "draft!"
    s.tick()
    assert not f.to_engine.buf  # the screen moved: the stability count restarts
    s.tick()
    assert bytes(f.to_engine.buf) == b"\x05\x15" and s.saved["phase"] == "clearing"
    assert s.saved["draft"] == b"draft!".hex() and f.tracker.pending == 0
    assert s.saved["tracker_draft"] == b"draft".hex()
    flush(f)
    s.tick()  # still showing the draft: re-clear is paced, not immediate
    assert not f.to_engine.buf
    s.clear_at -= ptydraft.CLEAR_RETRY
    s.tick()
    assert bytes(f.to_engine.buf) == b"\x15" and s.clear_tries == 1
    flush(f)
    s.clear_at -= ptydraft.CLEAR_RETRY
    s.current = None  # tmux unreadable: nothing is guessed
    s.tick()
    assert not f.to_engine.buf
    s.current = "draft!"
    s.clear_tries = ptydraft.CLEAR_TRIES
    s.clear_at -= ptydraft.CLEAR_RETRY
    s.tick()
    assert not f.to_engine.buf  # bounded
    s.current = ""
    s.tick()
    assert s.saved["phase"] == "sending" and f.inject is not None
    s.deadline = 0
    s.tick()
    rep = reply(b)
    assert json.load(open(s.path))["draft"] == b"draft!".hex() and not rep["draft_restored"]


def test_pds_36_the_restore_puts_the_cursor_back_where_the_human_left_it(tx, monkeypatch):
    """cct-38 follow-up: the draft returns byte-exact AND the cursor goes back (Left x N)."""
    f, s = tx, tx.stash
    f.tracker.feed(b"\x1b[D\x1b[D")
    monkeypatch.setattr(s, "_cursor_back", lambda text: 2)
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.tick()
    s.tick()
    assert s.saved["phase"] == "clearing" and s.saved["back"] == 2
    flush(f)
    s.current = ""
    s.tick()
    flush(f)
    f._tick_inject()
    f._watch_echo(b"message")
    send_enter(f)
    s.output = True
    s.tick()
    assert bytes(f.to_engine.buf) == b"draft"
    flush(f)
    s.current = "draft"
    s.tick()  # restoring verified: cursor back, THEN the held keys
    s.tick()
    assert bytes(f.to_engine.buf) == b"\x1b[D\x1b[D" and "back" not in s.saved
    flush(f)
    s.tick()
    assert reply(b)["draft_restored"]


def test_pds_37_cursor_back_reads_the_screen_and_survives_a_dead_tmux(tx, monkeypatch):
    s = tx.stash
    s.saved = {"name": "n", "engine": "claude"}
    monkeypatch.setattr(s.tmux, "capture_pane", lambda n: "\u276f\xa0hello world\n")
    monkeypatch.setattr(s.tmux, "cursor", lambda n: (2 + 6, 0))
    assert s._cursor_back("hello world") == 5
    monkeypatch.setattr(s.tmux, "cursor", lambda n: (_ for _ in ()).throw(CctError("tmux down")))
    assert s._cursor_back("hello world") == 0


def test_pds_38_cursor_back_is_zero_unless_it_can_be_proven():
    row = "\u276f\xa0hello world"
    assert engines.input_cursor_back("claude", row, (2 + 6, 0), "hello world") == 5
    assert engines.input_cursor_back("claude", row, (2 + 11, 0), "hello world") == 0  # at the end
    assert engines.input_cursor_back("claude", row, None, "hello world") == 0
    assert engines.input_cursor_back("claude", row, (3, 0), "") == 0
    assert engines.input_cursor_back("claude", "\u276f\xa0h\u00e9llo", (4, 0), "h\u00e9llo") == 0
    assert (
        engines.input_cursor_back("claude", row, (4, 3), "hello world") == 0
    )  # off the prompt row
    assert engines.input_cursor_back("claude", row + "\n  wrapped tail", (4, 0), "x") == 0
    assert engines.input_cursor_back("claude", "no prompt here", (4, 0), "hello") == 0
    assert engines.input_cursor_back("claude", row, (0, 0), "hello world") == 0  # left of the start
    footer = row + "\n  \u23f5\u23f5 bypass permissions on"  # the status footer below is skipped
    assert engines.input_cursor_back("claude", footer, (2 + 6, 0), "hello world") == 5


def test_pds_30_a_wrapped_or_double_spaced_draft_is_stashed_not_refused(tx):
    """BUG (dash send over a 261-char human draft): the screen reader squashes whitespace and
    joins wrapped rows with a space, so exact tracker bytes != screen text and the capture was
    refused ("draft capture disagrees"). Bytes the tracker has exact are the truth; only the
    layout differs."""
    f, s = tx, tx.stash
    typed = "see " + "x" * 120 + "  and  " + "y" * 120  # double spaces, a long unbreakable token
    f.tracker.clear()
    f.tracker.feed(typed.encode())
    s.current = (
        typed.replace("  ", " ")[:80] + " " + typed.replace("  ", " ")[80:]
    )  # wrapped mid-token
    a, b = connection()
    assert s.start(a, {"text": "message"})
    s.tick()
    assert bytes(f.to_engine.buf) == b"\x15" and f.tracker.pending == 0  # cleared, not refused
    assert json.load(open(s.path))["draft"] == typed.encode().hex()  # byte-for-byte for the restore
    b.close()
