"""FR3 (Fable review 3): queue drops are reported, popAll counts, codex proof and FIFO fixes."""

import dataclasses
import json
import os
import time

from cct import config, engines, messaging, queuewatch, throttle, transcripts

T0 = "2026-11-21T10:00:00.000Z"


def _op(op, content=None, ts=T0, reason=None):
    rec = {"type": "queue-operation", "operation": op, "timestamp": ts, "sessionId": "s"}
    if content is not None:
        rec["content"] = content
    if reason:
        rec["reason"] = reason
    return json.dumps(rec) + "\n"


def _file(tmp_path, *lines):
    p = tmp_path / "t.jsonl"
    p.write_text("".join(lines))
    return str(p)


def test_fr3_07_popall_empties_the_queue_depth(tmp_path):
    jf = _file(tmp_path, _op("enqueue", "A"), _op("enqueue", "B"), _op("popAll"))
    assert transcripts.queue_depth(jf) == 0
    jf = _file(tmp_path, _op("enqueue", "A"), _op("popAll"), _op("enqueue", "B"))
    assert transcripts.queue_depth(jf) == 1


def test_fr3_06_an_older_pending_row_does_not_vouch_for_a_new_payload():
    old = "[from cct-master] Status check: reply with lane, sha and blockers in one line"
    pane = "• Messages to be submitted after next tool call\n  ↳ " + old[:68] + "\n"
    new = old + " (second ask, different tail)"
    rows_before = tuple(engines.codex_queued_rows(pane))
    assert engines.codex_holds(pane, new) is True  # nothing to compare with: legacy reading
    assert engines.codex_holds(pane, new, rows_before) is False  # that row was already there
    both = pane + "  ↳ " + old[:68] + "\n"  # a SECOND identical row appeared: ours
    assert engines.codex_holds(both, new, rows_before) is True


def test_fr3_06b_rows_before_is_read_for_codex_only():
    class Obs:
        def pane_text(self):
            return "  ↳ [from a] hello there world\n"

    assert messaging._codex_rows_before({"engine": "claude"}, Obs()) == ()
    assert messaging._codex_rows_before(None, Obs()) == ()
    assert messaging._codex_rows_before({"engine": "codex"}, Obs()) == (
        "[from a] hello there world",
    )


def test_fr3_09_a_live_waiting_ticket_is_not_voided_by_age(tmp_path):
    cfg = dataclasses.replace(
        config.Config.from_env({"HOME": str(tmp_path)}),
        send_stamp_dir=str(tmp_path),
        send_lock_timeout=1.0,
    )
    holder = throttle.take_ticket(cfg, "x")
    waiter = throttle.take_ticket(cfg, "x")
    import threading

    t = threading.Thread(target=waiter.wait, daemon=True)
    t.start()
    time.sleep(1.3)  # past the timeout: the HOLDER is untouched, the WAITER has been beating
    late = throttle.take_ticket(cfg, "x")
    assert late._ahead() is True  # still behind the waiter
    assert os.path.exists(waiter.path)
    t.join(timeout=5)  # the untouched holder expired, so the waiter is served
    assert not t.is_alive()
    assert not os.path.exists(holder.path)
    waiter.release()
    late.release()


def test_fr3_03_fate_of_a_queued_payload(tmp_path):
    p = "hello"
    fate = transcripts.queue_fate
    assert fate(_file(tmp_path, _op("enqueue", p)), p) == "pending"
    assert fate(_file(tmp_path, _op("enqueue", p), _op("dequeue", p)), p) == "ran"
    absorbed = _op("remove", p, reason="absorbed_mid_turn")
    assert fate(_file(tmp_path, _op("enqueue", p), absorbed), p) == "ran"
    assert fate(_file(tmp_path, _op("enqueue", p), _op("remove", p)), p) == "dropped"
    assert fate(_file(tmp_path, _op("enqueue", p), _op("popAll")), p) == "popped"
    # a popAll with nothing of ours held, and another message's ops, change nothing
    assert fate(_file(tmp_path, _op("popAll"), _op("enqueue", "x"), _op("dequeue", "x")), p) == (
        "pending"
    )
    # re-enqueued after a drop: pending again
    again = _file(tmp_path, _op("enqueue", p), _op("popAll"), _op("enqueue", p))
    assert fate(again, p) == "pending"
    # records before `since` are not ours; noise and a missing file are not a verdict
    future = time.mktime(time.strptime("2026-11-21", "%Y-%m-%d")) + 10**6
    assert fate(_file(tmp_path, _op("enqueue", p), _op("popAll")), p, future) == "pending"
    noisy = _file(
        tmp_path, '{"type": "queue-operation", garbled\n', '{"type":"x","k":"queue-operation"}\n'
    )
    assert fate(noisy, p) == "pending"
    assert fate(str(tmp_path / "missing.jsonl"), p) == "pending"
    user = json.dumps({"type": "user", "timestamp": T0, "message": {"content": p}}) + "\n"
    assert fate(_file(tmp_path, _op("enqueue", p), user), p) == "ran"


def test_fr3_03b_a_drop_behind_one_big_tool_result_is_still_a_drop(tmp_path, monkeypatch):
    """Review4 #4: the enqueue sits OUTSIDE the newest 256 KiB (one 300 KB tool result between it
    and the remove). It read `pending` and aged out unreported; the scan now grows back to the
    send's own timestamp (`since`)."""
    p = "hello"
    since = transcripts._iso_epoch(T0) - 1
    filler = json.dumps({"type": "user", "timestamp": T0, "x": "y" * 300_000}) + "\n"
    big = _file(tmp_path, _op("enqueue", p), filler, _op("remove", p))
    assert transcripts.queue_fate(big, p, since) == "dropped"
    ran = _file(tmp_path, _op("enqueue", p), filler, _op("dequeue", p))
    assert transcripts.queue_fate(ran, p, since) == "ran"
    # bounded: past _FATE_MAX it stops growing (the enqueue is out of reach, so `pending`)
    monkeypatch.setattr(transcripts, "_FATE_MAX", 256 * 1024)
    assert transcripts.queue_fate(big, p, since) == "pending"


def test_fr3_03c_the_scan_back_skips_records_with_no_time(tmp_path):
    """The window's first usable record decides when to stop growing: junk, non-objects and
    time-less records are skipped; a window with no timestamp at all stops (no endless growth)."""
    p = "hello"
    since = transcripts._iso_epoch(T0) - 1
    pad = json.dumps({"type": "user", "timestamp": T0, "x": "y" * 300_000}) + "\n"
    odd = ["garbled\n", "[1]\n", json.dumps({"type": "user"}) + "\n"]
    f = _file(tmp_path, _op("enqueue", p), pad, *odd, _op("remove", p))
    assert transcripts.queue_fate(f, p, since) == "dropped"
    blind = _file(tmp_path, "x" * 300_000 + "\n", "[1]\n", _op("enqueue", p), _op("remove", p))
    assert transcripts.queue_fate(blind, p, since) == "dropped"
    # nothing timestamped anywhere in the window: stop there rather than grow to the cap
    mute = _file(tmp_path, _op("enqueue", p), "x" * 300_000 + "\n", "[1]\n", "x" * 300_000 + "\n")
    assert transcripts.queue_fate(mute, p, since) == "pending"


def _cfg(tmp_path):
    return dataclasses.replace(
        config.Config.from_env({"HOME": str(tmp_path)}), cct_dir=str(tmp_path / "cct")
    )


def _watch(monkeypatch, tmp_path, *ops):
    jf = _file(tmp_path, *ops)
    monkeypatch.setattr(queuewatch.mapping, "load", lambda c, n: {"uuid": "u"})
    monkeypatch.setattr(queuewatch.transcripts, "locate", lambda c, m: jf)


def _age(cfg, seconds=10):
    for f in queuewatch._files(cfg):
        p = os.path.join(queuewatch._dir(cfg), f)
        rec = json.load(open(p))
        rec["t"] -= seconds
        json.dump(rec, open(p, "w"))


def _delivered(monkeypatch):
    got = []
    monkeypatch.setattr(
        queuewatch, "_tell", lambda cfg, rec, body, **kw: got.append((rec, body)) or True
    )
    return got


def test_fr3_04_sweep_tells_the_original_sender_once(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _watch(monkeypatch, tmp_path, _op("enqueue", "m1"), _op("remove", "m1"))
    got = _delivered(monkeypatch)
    queuewatch.record(cfg, "w1", "", 0.0, "alice")  # empty payload: nothing to watch
    assert queuewatch._files(cfg) == []
    queuewatch.record(cfg, "w1", "m1", 0.0, "alice")
    assert queuewatch.sweep(cfg) == []  # too fresh to judge
    _age(cfg)
    assert queuewatch.sweep(cfg) == ["w1"]
    assert queuewatch.sweep(cfg) == []  # claimed: reported once
    ((rec, body),) = got
    assert rec["sender"] == "alice" and "never ran" in body and "Re-send" in body


def test_fr3_05_a_popall_notice_says_the_text_may_be_in_the_input_box(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _watch(monkeypatch, tmp_path, _op("enqueue", "m2"), _op("popAll"))
    got = _delivered(monkeypatch)
    queuewatch.record(cfg, "w2", "m2", 0.0, "bob")
    _age(cfg)
    assert queuewatch.sweep(cfg) == ["w2"]
    body = got[0][1]
    assert "popped" in body and "input box" in body and "Do not re-send blind" in body


def test_fr3_06_sweep_keeps_pending_forgets_ran_old_and_junk(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert queuewatch.sweep(cfg) == []  # no journal at all
    _watch(
        monkeypatch,
        tmp_path,
        _op("enqueue", "pend"),
        _op("enqueue", "done"),
        _op("dequeue", "done"),
    )
    got = _delivered(monkeypatch)
    for payload in ("pend", "done", "ancient"):
        queuewatch.record(cfg, "a", payload, 0.0, "s")
    with open(os.path.join(queuewatch._dir(cfg), "junk.json"), "w") as fh:
        fh.write("not json")
    for f in queuewatch._files(cfg):
        if f.startswith("junk"):
            continue
        p = os.path.join(queuewatch._dir(cfg), f)
        rec = json.load(open(p))
        rec["t"] -= 10**5 if rec["payload"] == "ancient" else 10
        json.dump(rec, open(p, "w"))
    assert queuewatch.sweep(cfg) == []
    left = [
        json.load(open(os.path.join(queuewatch._dir(cfg), f)))["payload"]
        for f in queuewatch._files(cfg)
    ]
    assert left == ["pend"] and got == []
    for i in range(300):
        queuewatch.record(cfg, "a", f"p{i}", 0.0, "s")
    assert len(queuewatch._files(cfg)) == 200


def test_fr3_06b_unmapped_target_stays_pending(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(queuewatch.mapping, "load", lambda c, n: None)
    queuewatch.record(cfg, "nomap", "x", 0.0, "s")
    _age(cfg)
    assert queuewatch.sweep(cfg) == []
    assert len(queuewatch._files(cfg)) == 1


def test_fr3_06c_concurrent_senders_never_overwrite_each_other_and_one_sweeper_reports(
    tmp_path, monkeypatch
):
    import threading

    cfg = _cfg(tmp_path)
    ts = [
        threading.Thread(target=queuewatch.record, args=(cfg, "w", f"msg{i}", 0.0, "s"))
        for i in range(30)
    ]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(queuewatch._files(cfg)) == 30  # the old read-modify-write file lost entries here
    _watch(monkeypatch, tmp_path, *[_op("enqueue", f"msg{i}") for i in range(30)], _op("popAll"))
    got = _delivered(monkeypatch)
    _age(cfg)
    sw = [threading.Thread(target=queuewatch.sweep, args=(cfg,)) for _ in range(6)]
    for t in sw:
        t.start()
    for t in sw:
        t.join()
    assert len(got) == 30  # six sweepers, every lost message told exactly once


def test_fr3_06d_tell_routes_to_the_sender_and_falls_back_to_stderr(tmp_path, monkeypatch, capsys):
    from cct import alerts

    cfg = _cfg(tmp_path)
    os.makedirs(cfg.cct_dir)
    sent = []
    monkeypatch.setattr(alerts, "_route", lambda c, w, d: "live" if d == "alice" else "")
    monkeypatch.setattr(alerts, "_deliver", lambda c, w, d, r, b: sent.append((d, r, b)) or 0)
    rec = {"target": "w", "payload": "hello", "sender": "alice"}
    queuewatch._tell(cfg, rec, "BODY-A")
    assert sent == [("alice", "live", "BODY-A")]
    queuewatch._tell(cfg, {**rec, "sender": "ghost"}, "BODY-G")  # no route: stderr
    queuewatch._tell(cfg, {**rec, "sender": ""}, "BODY-H")  # a human at a shell: stderr
    err = capsys.readouterr().err
    # M21e 2: a named sender that cannot be reached is NOT the one running this command, so its
    # text is withheld (only the fact is printed); a bare human at a shell still sees theirs.
    assert "BODY-G" not in err and "BODY-H" in err and "BODY-A" not in err
    assert "from alice" not in err  # delivered by the route (rc 0): nothing on stderr
    assert "a queued message from ghost to 'w' was popped or lost" in err
    assert "hello" not in err
    bus = open(cfg.bus).read()
    assert bus.count("queued-then-lost") == 3


def test_fr3_06e_an_alert_about_a_lost_message_is_not_itself_journaled(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(queuewatch, "record", lambda *a, **k: seen.append(a))
    args = {
        "target": "t", "ob_id": "x", "outcome": messaging.QUEUED, "sender": "s", "msg": "m",
        "project": "", "priority": "normal", "target_state": "", "typed_ts": "", "prov": "",
        "receipt": None, "resumed": False, "payload": "m", "since": 0.0,
    }  # fmt: skip
    messaging._report_undelivered(iso.cfg, kind="send", **args)
    messaging._report_undelivered(iso.cfg, kind="alert", **args)
    assert len(seen) == 1
    assert seen[0][1:] == (
        "t",
        "m",
        0.0,
        "s",
    )  # the sender rides along: (cfg, target, payload, since, sender)


def test_fr3_08_a_send_sweeps_for_dropped_queued_messages_after_its_own(iso, monkeypatch):
    from cct import cli

    seen = []
    monkeypatch.setattr(queuewatch, "sweep", lambda cfg: seen.append("sweep") or [])
    monkeypatch.setattr(messaging, "send", lambda *a, **k: seen.append("send") or 0)
    assert cli.cmd_send(iso.cfg, ["plainname", "the message"]) == 0
    assert seen == ["send", "sweep"]  # Fable 4 #9: the sweep no longer delays the send


def _count_ps(monkeypatch):
    from cct import lifecycle

    calls = []

    class R:
        returncode = 0
        stdout = "101 100 pts/1\n"

    monkeypatch.setattr(lifecycle.subprocess, "run", lambda *a, **k: calls.append(a) or R())
    return lifecycle, calls


def test_fr3_11_a_ps_snapshot_scope_shares_one_scan(monkeypatch):
    lifecycle, calls = _count_ps(monkeypatch)
    with lifecycle.ps_snapshot():
        first = lifecycle._ps_parents()
        first[7] = (1, "")  # a caller's edit must not poison the shared table
        assert lifecycle._ps_parents() == {101: (100, "pts/1")}
        with lifecycle.ps_snapshot():  # nested scopes share too
            assert lifecycle._ps_parents() == {101: (100, "pts/1")}
    assert len(calls) == 1
    lifecycle._ps_parents()  # outside a scope every call scans: nothing is remembered
    lifecycle._ps_parents()
    assert len(calls) == 3


def test_fr3_12_a_snapshot_is_never_older_than_its_ttl_and_a_failed_scan_is_not_kept(monkeypatch):
    lifecycle, calls = _count_ps(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: now[0])
    with lifecycle.ps_snapshot():
        lifecycle._ps_parents()
        now[0] += lifecycle._PS_MEMO_TTL + 1
        lifecycle._ps_parents()
        assert len(calls) == 2
    lifecycle._ps_memo[0] = None
    monkeypatch.setattr(lifecycle, "_ps_scan", dict)
    with lifecycle.ps_snapshot():
        assert lifecycle._ps_parents() == {}
        assert lifecycle._ps_memo[0] is None


def test_fr3_13_a_send_runs_inside_a_ps_snapshot(iso, monkeypatch):
    from cct import cli, lifecycle

    seen = []
    monkeypatch.setattr(queuewatch, "sweep", lambda cfg: [])
    monkeypatch.setattr(messaging, "send", lambda *a, **k: seen.append(lifecycle._ps_scope[0]) or 0)
    assert cli.cmd_send(iso.cfg, ["plainname", "the message"]) == 0
    assert seen == [1]


def _bare_channel():
    from cct.control import ControlChannel

    r, w = os.pipe()
    ch = ControlChannel.__new__(ControlChannel)
    ch.fd, ch._raw, ch.output, ch._meta = r, b"", "", ""
    return ch, r, w


def test_fr3_14_the_attach_greeting_is_taken_the_moment_it_arrives():
    """M19 #3: pump(0.1) drained to its deadline, so every attach cost a flat 100 ms."""
    ch, r, w = _bare_channel()
    os.write(w, b"%begin 1 2 3\n%end 1 2 3\n")
    drains, pump = [], ch.pump
    ch.pump = lambda timeout=0.0: drains.append(timeout) or pump(timeout)
    assert ch._wait_greeting(3.0) is True
    assert drains == [0]  # one read, no drain window: the old pump(0.1) slept it out every time
    os.close(r)
    os.close(w)


def test_fr3_15_greeting_wait_gives_up_on_silence_eof_and_a_dead_fd():
    ch, r, w = _bare_channel()
    assert ch._wait_greeting(0.15) is False  # nothing ever arrives
    os.close(w)
    assert ch._wait_greeting(1.0) is False  # EOF: the client died
    os.close(r)
    assert ch._wait_greeting(1.0) is False  # the fd itself is gone (select fails)


def test_fr3_16_a_refused_attach_is_not_a_greeting_even_when_it_opens_with_begin():
    """A refused attach answers `%begin .. %error`, then EOFs: %begin alone proves nothing."""
    import threading

    ch, r, w = _bare_channel()
    os.write(w, b"%begin 1 2 3\nno sessions\n%error 1 2 3\n")
    assert ch._wait_greeting(3.0) is False  # one chunk
    os.close(r)
    os.close(w)
    ch, r, w = _bare_channel()
    os.write(w, b"%begin 1 2 3\n")  # the block is still open: not a greeting yet
    threading.Timer(0.05, os.write, (w, b"no sessions\n%error 1 2 3\n")).start()
    assert ch._wait_greeting(3.0) is False  # split across chunks
    os.close(r)
    os.close(w)


def test_fr3_17_a_timed_pump_keeps_draining_until_its_deadline():
    """pump(timeout) loops after data (the event wait of a send); only pump(0) returns at once."""
    ch, r, w = _bare_channel()
    os.write(w, b"%output %1 hi\n")
    t0 = time.monotonic()
    ch.pump(0.05)
    assert "hi" in ch.output
    assert time.monotonic() - t0 >= 0.04  # it waited out the window after the data
    os.close(r)
    os.close(w)


def _pop_events(tmp_path, *ops):
    return _file(tmp_path, *[_op(o, c) for o, c in ops])


def test_fr3_18_popall_is_an_event_only_when_our_payload_was_the_held_one(tmp_path):
    ev = transcripts.queue_events
    jf = _pop_events(tmp_path, ("enqueue", "mine"), ("popAll", None))
    assert [e[1] for e in ev(jf, "mine")] == ["enqueue", "popAll"]
    jf = _pop_events(tmp_path, ("enqueue", "mine2"), ("dequeue", "mine2"), ("popAll", None))
    assert [e[1] for e in ev(jf, "mine2")] == ["enqueue", "dequeue"]  # it had already run
    jf = _pop_events(tmp_path, ("popAll", None), ("enqueue", "other"), ("popAll", None))
    assert ev(jf, "mine3") == []  # somebody else's queue
    # a non-queue record that merely CONTAINS the needle is skipped, not read as an operation
    noise = '{"type": "user", "note": "queue-operation", "operation": "popAll"}\n'
    jf = _file(tmp_path, _op("enqueue", "mine4"), noise, _op("dequeue", "mine4"))
    assert [e[1] for e in ev(jf, "mine4")] == ["enqueue", "dequeue"]


def test_fr3_19_the_verify_loop_calls_a_popall_popped(tmp_path, iso, monkeypatch):
    import types

    jf = _pop_events(tmp_path, ("enqueue", "mine"), ("popAll", None))
    monkeypatch.setattr(messaging, "_die_if_dead", lambda *a: None)
    cfg = dataclasses.replace(
        config.Config.from_env(dict(iso.env)), send_verify_timeout=2.0, send_queued_grace=0.0
    )

    obs = types.SimpleNamespace(wait_tick=lambda: None, pane_text=lambda: "")
    out = messaging._verify_turn(cfg, types.SimpleNamespace(), "t", obs, jf, "mine", 0.0)
    assert out == (messaging.POPPED, jf)


def _drive_send(iso, monkeypatch, in_box):
    """One real send to a dummy target whose verify answers POPPED first, then CONFIRMED."""
    from test_x import _spawn

    from cct.resolve import World

    name = _spawn(iso, "popped")
    answers = [messaging.POPPED, messaging.CONFIRMED]
    calls = []

    def fake_verify(cfg, world, tgt, obs, jf, payload, since, m=None, bf=False, ipc=False, **k):
        calls.append(payload)
        return answers[min(len(calls), 2) - 1], jf

    monkeypatch.setattr(messaging, "_verify_turn", fake_verify)
    monkeypatch.setattr(messaging, "_popped_text_may_be_in_box", lambda *a: in_box)
    rc = messaging.send(iso.cfg, World(iso.cfg), name, "popped probe line")
    return rc, calls, iso.bus_lines()


def test_fr3_20_a_popped_payload_sitting_in_the_human_draft_is_reported_not_resent(
    iso, monkeypatch, capsys
):
    rc, calls, bus = _drive_send(iso, monkeypatch, in_box=True)
    assert rc == 5
    assert len(calls) == 1  # typed once, verified once: no re-send
    assert "POPPED into a human's draft" in capsys.readouterr().err
    assert any("popped-into-human-draft" in ln for ln in bus)
    # M21c: a POPPED send is journaled too, flagged so its sender is not told twice
    (fname,) = queuewatch._files(iso.cfg)
    rec = queuewatch._read(iso.cfg, fname)
    assert rec["popped"] is True and "popped probe line" in rec["payload"]


def test_fr3_21_a_popped_payload_that_is_nowhere_is_resent_like_a_removal(iso, monkeypatch, capsys):
    rc, calls, bus = _drive_send(iso, monkeypatch, in_box=False)
    assert rc == 0
    assert len(calls) == 2  # re-typed and verified again
    assert "popped the queued message" in capsys.readouterr().err
    assert not any("popped-into-human-draft" in ln for ln in bus)


def test_fr3_22_an_unreadable_input_box_counts_as_maybe_holding_our_text(monkeypatch):
    class Tmux:
        def __init__(self, pane):
            self.pane = pane

        def capture_pane(self, name, scrollback=0):
            return self.pane

    ready = engines.ENGINES["claude"].ready_marker
    may = messaging._popped_text_may_be_in_box
    assert may(Tmux("nothing like a prompt here\n"), "t", "claude", "hello world") is True
    assert may(Tmux(f"{ready} hello world\n"), "t", "claude", "hello world") is True  # ours
    assert may(Tmux(f"{ready} \n"), "t", "claude", "hello world") is False  # readable, empty
    assert may(Tmux(f"{ready} something else\n"), "t", "claude", "hello world") is False


def test_fr3_10_the_queued_grace_is_zero_by_default():
    """M19c: the 2 s grace was 2.07 s of a 2.85 s busy send; the proof is the queue record."""
    assert config.Config.from_env({"HOME": "/nonexistent"}).send_queued_grace == 0.0
    cfg = config.Config.from_env({"HOME": "/nonexistent", "CCT_SEND_QUEUED_GRACE": "3"})
    assert cfg.send_queued_grace == 3.0  # still tunable


def test_fr3_23_the_sweep_never_consumes_an_entry_whose_text_is_still_in_a_box(
    tmp_path, monkeypatch
):
    """M21c (b): the sweep claimed a popped entry >2 s old and the next send's guard then found no
    proof the box text was ours. An entry whose payload is still the box text is left alone at ANY
    age; once it leaves the box the sweep behaves as before (tells; a `popped`-flagged entry, whose
    sender already got rc 5, is claimed silently).
    FIX-REVERT: drop the `_in_box` skips in `sweep` -> the entry is claimed and told -> RED.
    """
    cfg = _cfg(tmp_path)
    _watch(monkeypatch, tmp_path, _op("enqueue", "m1"), _op("popAll"))
    got = _delivered(monkeypatch)
    in_box = [True]
    monkeypatch.setattr(queuewatch, "_in_box", lambda c, r: in_box[0])
    queuewatch.record(cfg, "w1", "m1", 0.0, "alice")
    queuewatch.record(cfg, "w1", "m1", 0.0, "alice", popped=True)
    for age in (10, 400, 4000):  # fresh-ish, minutes, past the one-hour limit
        _age(cfg, age)
        assert queuewatch.sweep(cfg) == [] and len(queuewatch._files(cfg)) == 2 and got == []
    in_box[0] = False
    assert queuewatch.sweep(cfg) == []  # too old now: expired, silently
    assert queuewatch._files(cfg) == [] and got == []
    queuewatch.record(cfg, "w1", "m1", 0.0, "alice")
    queuewatch.record(cfg, "w1", "m1", 0.0, "alice", popped=True)
    _age(cfg, 10)
    assert queuewatch.sweep(cfg) == ["w1"]  # the unflagged one is told; the flagged one is not
    assert len(got) == 1 and queuewatch._files(cfg) == []


def test_fr3_24_in_box_reads_the_targets_input_line_and_never_raises(tmp_path, monkeypatch):
    from cct import resolve

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(queuewatch.mapping, "load", lambda c, n: {"engine": "claude"})
    rec = {"target": "w1", "payload": "hello  world"}

    class _T:
        def __init__(self, pane):
            self.pane = pane

        def capture_pane(self, name, scrollback=0):
            return self.pane

    class _W:
        pane = " \u276f hello world\n"

        def __init__(self, cfg):
            self.tmux = _T(_W.pane)

    monkeypatch.setattr(resolve, "World", _W)
    assert queuewatch._in_box(cfg, rec) is True  # whitespace-free equality
    _W.pane = " \u276f hello world and more of mine\n"
    assert queuewatch._in_box(cfg, rec) is False  # a longer draft is not our payload
    _W.pane = " \u276f \n"
    assert queuewatch._in_box(cfg, rec) is False

    def boom(cfg):
        raise OSError("no tmux")

    monkeypatch.setattr(resolve, "World", boom)
    assert queuewatch._in_box(cfg, rec) is False


def test_fr3_06f_a_sender_from_this_box_routes_locally_and_the_current_sender_sees_its_text(
    tmp_path, monkeypatch, capsys
):
    """M21e 2: `name@<this host>` is the local name for routing; an unreachable sender who IS the
    running command still sees its own text; one that is not gets only the fact.
    FIX-REVERT: drop the `_is_current_sender` gate -> another sender's text printed -> RED.
    """
    import dataclasses

    from cct import alerts, messaging

    cfg = dataclasses.replace(_cfg(tmp_path), host_label="here")
    os.makedirs(cfg.cct_dir)
    sent = []
    monkeypatch.setattr(alerts, "_route", lambda c, w, d: "live" if d == "alice" else "")
    monkeypatch.setattr(alerts, "_deliver", lambda c, w, d, r, b: sent.append(d) or 0)
    rec = {"target": "w", "payload": "hello", "sender": "alice@here"}
    queuewatch._tell(cfg, rec, "BODY-A")
    assert sent == ["alice"]  # the relayed-from-here origin routes as the local session
    monkeypatch.setattr(messaging, "resolved_sender", lambda c, w, o="": "bob@far")
    queuewatch._tell(cfg, {**rec, "sender": "bob@far"}, "BODY-B")  # it IS bob running this
    queuewatch._tell(cfg, {**rec, "sender": "carol@far"}, "BODY-C")  # a stranger is running it
    err = capsys.readouterr().err
    assert "BODY-C" not in err and "from carol@far" in err
    assert "BODY-B" in err


def test_fr3_06g_an_unresolvable_current_sender_gets_the_fact_not_the_text(
    tmp_path, monkeypatch, capsys
):
    """M21e 2: when the running command's identity cannot be resolved, another sender's text is
    withheld (the safe side), never shown.
    FIX-REVERT: make `_is_current_sender` return True on failure -> the text is printed -> RED.
    """
    from cct import alerts, messaging

    cfg = _cfg(tmp_path)
    os.makedirs(cfg.cct_dir)
    monkeypatch.setattr(alerts, "_route", lambda c, w, d: "")

    def boom(*_a, **_k):
        raise RuntimeError("identity unavailable")

    monkeypatch.setattr(messaging, "resolved_sender", boom)
    queuewatch._tell(cfg, {"target": "w", "payload": "SECRET-TEXT", "sender": "dave"}, "BODY-D")
    err = capsys.readouterr().err
    assert "SECRET-TEXT" not in err and "BODY-D" not in err and "from dave" in err


def test_fr3_06h_a_failed_loss_notice_is_retried_once_then_said_on_stderr(
    tmp_path, monkeypatch, capsys
):
    """Fable 4 #6: the loss notice used to be claimed first and lost if the sender's route failed
    (nonzero rc or exception). A reachable sender whose delivery FAILED now gets one more try on a
    later sweep (entry put back, marked `retried`); the second failure ends in the stderr line.
    FIX-REVERT: drop the put-back in `sweep` -> the notice is lost after one failure -> RED.
    """
    from cct import alerts

    cfg = _cfg(tmp_path)
    _watch(monkeypatch, tmp_path, _op("enqueue", "m6"), _op("remove", "m6"))
    monkeypatch.setattr(alerts, "_route", lambda c, w, d: "live")
    results = []

    def deliver(c, w, d, r, b):
        results.append(b)
        if len(results) == 1:
            return 1  # the first try: a nonzero rc
        raise RuntimeError("route down")  # the second: an exception

    monkeypatch.setattr(alerts, "_deliver", deliver)
    queuewatch.record(cfg, "w6", "m6", 0.0, "alice")
    _age(cfg)
    assert queuewatch.sweep(cfg) == ["w6"]
    assert capsys.readouterr().err == ""  # not said on this command's stderr yet
    (fname,) = queuewatch._files(cfg)
    assert queuewatch._read(cfg, fname)["retried"] is True  # kept for one more try
    assert queuewatch.sweep(cfg) == ["w6"]  # the retry fails too: final
    assert "from alice to 'w6'" in capsys.readouterr().err
    assert queuewatch._files(cfg) == [] and len(results) == 2
