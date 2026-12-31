"""OBX section — the IN-FLIGHT SEND JOURNAL (#99 goal 1: no kill-loss).

The herdr bench killed ten `cct send` clients 15 s into a fanout and ZERO messages ever
arrived: a send waiting on the injection lock lived only in its process. This section pins the
journal that outlives the process and the replay that drains it, under the laws cct-master held
the unit to:

  * a message is journaled BEFORE any typing attempt and replayed on the target's next idle;
  * killing the sender mid-flight NEVER silently drops a message: it arrives late, exactly once,
    or leaves an explicit `undelivered-unknown` record — never silence;
  * a replay NEVER re-types an ENTERED-but-unconfirmed send blind (the row carries the state);
  * a replay goes through the SAME human-draft / Unit-I guards as a first send.

Store facts are unit tier (no tmux). Loss-injection cases are integration: what they pin is
arrival order and arrival COUNT in a real pane, and only a real engine can show that. Every
delivery assert cross-checks the dummy's byte-accurate sink AND the bus, never an rc alone.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest
from conftest import CCT_BIN, REPO, attached, wait_for

from cct import config, errlog, lifecycle, messaging, monitor, outbox
from cct.errors import CctError, failed
from cct.resolve import World
from cct.throttle import throttle

# tight timeouts so the failure arms do not drag the suite (mirrors SND's FAST_ENV)
FAST_ENV = {
    "CCT_SEND_SETTLE_TIMEOUT": "5",
    "CCT_SEND_TOTAL_TIMEOUT": "8",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_MAX_ATTEMPTS": "2",
    "CCT_SEND_TRANSPORT": "scrape",
}
# An ABSENCE wait (INB's LOCK_TIMEOUT): "it did NOT type" is only observable by giving it time.
LOCK_TIMEOUT = 1.0


# ── helpers ──────────────────────────────────────────────────────────────────
def spawn_ready(iso, suffix, wait=True, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", env=env or None, check=0)
    if wait:
        iso.wait_ready(name)
        wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler done")
    return name, iso.read_mapping(name)["uuid"]


def send(iso, *args, timeout=45, **kw):
    return iso.run("send", *args, env=FAST_ENV, timeout=timeout, **kw)


def arrivals(iso, uuid, payload):
    return [
        r
        for r in iso.dummy_received(uuid)
        if not r["text"].startswith("/rename ") and r["text"].endswith(payload)
    ]


def bus_kind(iso, kind):
    return [json.loads(ln) for ln in iso.bus_lines() if f'"kind": "{kind}"' in ln]


def strand(iso, name, sender, text, *, entered=False):
    """Write a journal row from a process that then EXITS, so its writer is provably dead.

    The honest way to make a stranded row without racing a real kill: the store is the same
    code path a send uses (open_row, optionally mark_entered), only the writer is gone.
    """
    code = (
        "import sys, json\n"
        "from cct import config, outbox\n"
        "cfg = config.Config.from_env(dict(__import__('os').environ))\n"
        "name, sender, text, entered = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]\n"
        "i = outbox.open_row(cfg, name, sender=sender, text=text,"
        " pane_text=f'[from {sender}] {text}')\n"
        "if entered == '1':\n"
        "    outbox.mark_entered(cfg, name, i)\n"
        "print(i)\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", code, name, sender, text, "1" if entered else "0"],
        env={**iso.env, "PYTHONPATH": REPO},
        capture_output=True,
        text=True,
        check=True,
        cwd=iso.agent_root,
    )
    msg_id = r.stdout.strip()
    rows = outbox.stranded(iso.cfg, name)
    assert [x["id"] for x in rows][-1:] == [msg_id], rows
    return msg_id


def launch_send(iso, name, text, **env):
    """A `cct send` CHILD the test can kill (bin/cct is the python process itself: no wrapper)."""
    return subprocess.Popen(
        [CCT_BIN, "send", name, text],
        env={**iso.env, **FAST_ENV, **env},
        cwd=iso.agent_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


# ── unit tier: the store ──────────────────────────────────────────────────────
def test_obx_cov_outbox_dir_is_isolated_by_cct_dir(iso):
    """The new store must land INSIDE the test's CCT_DIR, or every integration case below would
    be writing into (and REPLAYING against) the real fleet's journal."""
    cfg = config.Config.from_env(iso.env)
    assert cfg.outbox_dir.startswith(iso.cct_dir + os.sep)
    assert outbox.path(cfg, "x") == os.path.join(cfg.outbox_dir, "x.jsonl")


def test_obx_01_open_entered_close_is_the_row_lifecycle(iso):
    """open -> in flight (state open); entered -> state entered with its time; close -> gone,
    and the file is UNLINKED once nothing is in flight (a stat() must read 'no mail')."""
    name = iso.name("life")
    assert outbox.has_rows(iso.cfg, name) is False  # no file is not rows
    i = outbox.open_row(iso.cfg, name, sender="a", text="hello", pane_text="[from a] hello")
    assert outbox.has_rows(iso.cfg, name)
    (row,) = outbox.inflight(iso.cfg, name)
    assert row["state"] == "open" and row["id"] == i and row["pid"] == os.getpid()
    assert row["text"] == "hello" and row["pane_text"] == "[from a] hello"
    assert row["pid_start"] == outbox._proc_start(os.getpid()) != ""
    outbox.mark_entered(iso.cfg, name, i)
    (row,) = outbox.inflight(iso.cfg, name)
    assert row["state"] == "entered" and isinstance(row["entered_t"], float)
    outbox.close(iso.cfg, name, i, "confirmed")
    assert outbox.inflight(iso.cfg, name) == []
    assert not os.path.exists(outbox.path(iso.cfg, name))  # compacted away entirely


def test_obx_02_compaction_keeps_every_in_flight_row_and_all_of_its_ops(iso):
    """Closing ONE of two in-flight sends must not lose the other, nor its `entered` op: the
    state of the survivor is exactly what a replay later decides on."""
    name = iso.name("compact")
    a = outbox.open_row(iso.cfg, name, sender="a", text="first", pane_text="[from a] first")
    b = outbox.open_row(iso.cfg, name, sender="b", text="second", pane_text="[from b] second")
    outbox.mark_entered(iso.cfg, name, b)
    outbox.close(iso.cfg, name, a, "confirmed")
    with open(outbox.path(iso.cfg, name), encoding="utf-8") as fh:
        ops = [(json.loads(ln)["op"], json.loads(ln)["id"]) for ln in fh if ln.strip()]
    assert ops == [("open", b), ("entered", b)]  # a's rows dropped, b's BOTH kept, in order
    (row,) = outbox.inflight(iso.cfg, name)
    assert row["id"] == b and row["state"] == "entered"


def test_obx_03_torn_blank_and_foreign_lines_are_skipped_never_fatal(iso):
    """One unreadable line must not wedge every future send to this target. An `entered` or
    `close` for an id never opened is ignored, and an open row without an id is not a row."""
    name = iso.name("torn")
    os.makedirs(iso.cfg.outbox_dir, exist_ok=True)
    good = {"op": "open", "id": "k1", "t": 1.0, "from": "a", "to": name, "text": "x", "pid": 1}
    with open(outbox.path(iso.cfg, name), "w", encoding="utf-8") as fh:
        fh.write('{"op": "open", "id": "k0", "t": 1.0, "fr')  # torn: no newline, no close
        fh.write('\n\n[1, 2]\n"a string"\n')
        fh.write(json.dumps({"op": "entered", "id": "ghost"}) + "\n")
        fh.write(json.dumps({"op": "close", "id": "ghost"}) + "\n")
        fh.write(json.dumps({"op": "open", "t": 1.0}) + "\n")  # no id
        fh.write(json.dumps(good) + "\n")
    assert [r["id"] for r in outbox.inflight(iso.cfg, name)] == ["k1"]
    assert outbox._rows(iso.cfg, iso.name("absent")) == []  # no file: no rows, no raise


def test_obx_04_a_newer_store_is_forward_refused_and_left_on_disk(iso):
    """VER-02, sharper here than for the inbox: a replay RE-TYPES what it parses, so a misread
    row of a newer generation would be a duplicate keystroke into a live pane."""
    name = iso.name("newer")
    os.makedirs(iso.cfg.outbox_dir, exist_ok=True)
    with open(outbox.path(iso.cfg, name), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"op": "open", "id": "n", "t": 1.0, "schema": 99}) + "\n")
    with pytest.raises(CctError, match="outbox artifact is schema 99"):
        outbox.inflight(iso.cfg, name)
    assert os.path.exists(outbox.path(iso.cfg, name))  # refused, NOT consumed


def test_obx_05_writer_alive_is_pid_plus_start_ticks_never_pid_alone(iso, monkeypatch):
    """kill(pid, 0) alone would let a RECYCLED pid keep a dead sender's row in flight forever
    (and a replay waiting on it). Start ticks from /proc make the identity exact."""
    me = os.getpid()
    assert outbox.writer_alive(me) is True
    assert outbox.writer_alive(me, outbox._proc_start(me)) is True
    assert outbox.writer_alive(me, "12345") is False  # same pid number, a different process
    p = subprocess.Popen(["true"])
    p.wait()
    assert outbox.writer_alive(p.pid) is False  # gone (reaped): ProcessLookupError
    assert outbox.writer_alive(0) is False and outbox.writer_alive(-1) is False
    assert outbox.writer_alive("12") is False and outbox.writer_alive(None) is False
    assert outbox._proc_start(2**22 + 12345) == ""  # no such /proc entry: '' not a raise

    # EPERM: the process exists but is not ours to signal (another uid's sender on a shared
    # box). That is ALIVE unless the start ticks say otherwise -- never a stranded verdict.
    def eperm(pid, sig):
        raise PermissionError

    monkeypatch.setattr(outbox.os, "kill", eperm)
    assert outbox.writer_alive(me) is True
    assert outbox.writer_alive(me, "wrong-ticks") is False
    # /proc absent (macOS): the pid check is all there is, and it answers alive.
    monkeypatch.setattr(outbox, "_proc_start", lambda pid: "")
    assert outbox.writer_alive(me, "whatever") is True


def test_obx_06_stranded_is_in_flight_with_a_dead_writer_minus_the_caller(iso):
    """A live sender's row is IN FLIGHT, not stranded: replaying it would double the message
    its owner is about to type. The caller's own row is excluded by id."""
    name = iso.name("strand")
    mine = outbox.open_row(iso.cfg, name, sender="me", text="live", pane_text="[from me] live")
    dead = strand(iso, name, "peer", "orphan")
    assert [r["id"] for r in outbox.inflight(iso.cfg, name)] == [mine, dead]
    assert [r["id"] for r in outbox.stranded(iso.cfg, name)] == [dead]
    assert outbox.stranded(iso.cfg, name, exclude=dead) == []
    assert outbox.replay(iso.cfg, World(iso.cfg), name, "claude", exclude=dead) == []  # no rows


def test_obx_07_append_survives_a_surrogate_body_and_a_replaced_inode(iso, monkeypatch):
    """A surrogateescape'd argv byte cannot be UTF-8-encoded: the row is written ASCII-escaped
    rather than lost. And an appender that finds the inode replaced under its lock (a compaction
    raced it) re-opens the new file instead of writing into an orphan."""
    name = iso.name("appd")
    bad = "caf\udce9"  # a lone surrogate, as a non-UTF-8 argv byte decodes
    i = outbox.open_row(iso.cfg, name, sender="a", text=bad, pane_text=bad)
    (row,) = outbox.inflight(iso.cfg, name)
    assert row["text"] == bad and row["id"] == i  # round-trips
    outbox.close(iso.cfg, name, i, "x")

    real = outbox._same_inode
    flips = iter([False])

    def once_stale(fd, p):
        return next(flips, True) and real(fd, p)

    monkeypatch.setattr(outbox, "_same_inode", once_stale)
    j = outbox.open_row(iso.cfg, name, sender="a", text="after", pane_text="after")
    assert [r["id"] for r in outbox.inflight(iso.cfg, name)] == [j]  # exactly one row landed
    assert outbox._same_inode(0, os.path.join(iso.cct_dir, "no-such-file")) is False


def test_obx_08_compact_edges_missing_dir_and_a_concurrent_compaction(iso, monkeypatch):
    """`_compact` on a store that is not there is a no-op, and when another process replaced
    the inode first, their result stands (no double rewrite)."""
    name = iso.name("cedge")
    outbox._compact(iso.cfg, name)  # outbox_dir does not exist yet: nothing to do
    assert not os.path.exists(iso.cfg.outbox_dir)
    i = outbox.open_row(iso.cfg, name, sender="a", text="t", pane_text="t")
    monkeypatch.setattr(outbox, "_same_inode", lambda fd, p: False)
    outbox._compact(iso.cfg, name)
    monkeypatch.undo()
    assert [r["id"] for r in outbox.inflight(iso.cfg, name)] == [i]  # untouched


def test_obx_09_since_and_found_read_the_transcript_only(iso, monkeypatch):
    """`_found` is TRANSCRIPT evidence of the payload having run or queued since the row was
    opened: no transcript is never 'found'; a queue `remove` is found only when the running turn
    absorbed it (the field capture that once made send re-type a delivered message)."""
    row = {"pane_text": "[from a] p", "t": 100.0}
    assert outbox._since(row) == 99.0
    assert outbox._since({"t": "junk"}) <= time.time() - 1.0
    assert outbox._found(None, row) is False
    seen = []
    monkeypatch.setattr(
        outbox.transcripts, "payload_ran", lambda jf, p, s, u=0.0: seen.append(s) or False
    )
    evs = {"v": []}
    monkeypatch.setattr(outbox.transcripts, "queue_events", lambda jf, p, s, u=0.0: evs["v"])
    assert outbox._found("/jf", row) is False and seen == [99.0]
    evs["v"] = [(1.0, "enqueue", ""), (2.0, "remove", "")]
    assert outbox._found("/jf", row) is False  # discarded: it will never run
    evs["v"] = [(1.0, "enqueue", ""), (2.0, "remove", "absorbed_mid_turn")]
    assert outbox._found("/jf", row) is True
    evs["v"] = [(1.0, "enqueue", "")]
    assert outbox._found("/jf", row) is True
    monkeypatch.setattr(outbox.transcripts, "payload_ran", lambda jf, p, s, u=0.0: True)
    assert outbox._found("/jf", row) is True


def test_obx_10_an_entered_row_is_retyped_on_evidence_never_blind(iso):
    """THE RULE cct-master held this unit to, at the decision point itself.

    `open` (Enter never fired) is always RETYPE: `_inject`'s C-u clears any remnant. `entered`
    with a transcript to consult is WAIT while the verify window since the Enter is open (only a
    SETTLED absence is evidence) and RETYPE after it. `entered` with NO transcript is BLIND:
    there is no evidence to be had, so never a keystroke. The fix-revert here is a one-token flip
    of the `not jf` arm, and OBX-23 is its live twin.
    """
    cfg = config.Config.from_env({**iso.env, "CCT_SEND_VERIFY_TIMEOUT": "3"})
    now = time.time()
    assert outbox._decide(cfg, {"state": "open"}, None) == "retype"
    assert outbox._decide(cfg, {"state": "open"}, "/jf") == "retype"
    assert outbox._decide(cfg, {"state": "entered", "entered_t": now - 60}, None) == "unknown"
    assert outbox._decide(cfg, {"state": "entered", "entered_t": now}, None) == "unknown"
    assert outbox._decide(cfg, {"state": "entered", "entered_t": now}, "/jf") == "wait"
    assert outbox._decide(cfg, {"state": "entered", "entered_t": now - 60}, "/jf") == "retype"
    assert outbox._decide(cfg, {"state": "entered"}, "/jf") == "retype"  # no time: long ago
    assert outbox._entered_deadline(cfg, {"entered_t": 100.0}) == 103.0


# ── unit tier: replay guards, in-process on a real idle pane ──────────────────
def _spawn_live(iso, suffix):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


@pytest.mark.integration
def test_obx_11_a_guard_refusal_inside_replay_keeps_the_row_and_types_nothing(iso, monkeypatch):
    """Replay goes through `_inject` -- the SAME human-draft (HTY R1/R2) and remnant guards as
    a first send -- and a refusal there leaves the row STRANDED for the next pass, never dropped
    and never logged as handled. Driven in-process because `iso.run` is a subprocess no
    monkeypatch reaches (the INB-27 reasoning)."""
    name = _spawn_live(iso, "guardkeep")
    strand(iso, name, "peer", "must wait for the human")
    monkeypatch.setattr(
        messaging, "_inject", lambda *a, **k: (_ for _ in ()).throw(failed("human draft"))
    )
    import io

    out = io.StringIO()
    got = outbox.replay(iso.cfg, World(iso.cfg), name, "claude", out=out)
    assert got == []
    assert "refused" in out.getvalue() and "row kept" in out.getvalue()
    (erow,) = errlog.read(iso.cfg.cct_dir)  # on record for the operator, once per hour (#849)
    assert (
        erow["signature"] == "outbox replay refused, row kept" and "human draft" in erow["detail"]
    )
    assert len(outbox.stranded(iso.cfg, name)) == 1  # still there
    assert bus_kind(iso, "replay") == []  # nothing claimed
    assert "must wait for the human" not in iso.pane_text(name)


@pytest.mark.integration
def test_obx_11b_a_row_parked_behind_a_draft_is_one_error_row_one_escalation_then_delivers_once(
    iso, monkeypatch
):
    """#1156: 30 minute-ticks over a refused target leave ONE error row and tell the owner ONCE
    (after the held window); the first tick that gets through clears the incident, delivers the
    row exactly once and closes it."""
    from cct import boxstuck

    name = _spawn_live(iso, "parkesc")
    strand(iso, name, "peer", "parked for hours")
    told = []
    monkeypatch.setattr(boxstuck, "_tell_owner", lambda cfg, world, n, text: told.append((n, text)))
    real_inject = messaging._inject
    monkeypatch.setattr(
        messaging, "_inject", lambda *a, **k: (_ for _ in ()).throw(failed("human draft"))
    )
    import io

    world = World(iso.cfg)
    for i in range(30):
        outbox.replay(iso.cfg, world, name, "claude", out=io.StringIO())
        if i == 0:  # the incident began long ago: the next refusal is past the held window
            rec = boxstuck.held_info(iso.cfg, name)
            rec["first"] -= boxstuck._HELD_SECS + 1
            boxstuck.write_json_tmp(boxstuck._held_path(iso.cfg, name), rec)
    assert len(errlog.read(iso.cfg.cct_dir)) == 1
    assert len(told) == 1 and told[0][0] == name and "refused for" in told[0][1]
    assert len(outbox.stranded(iso.cfg, name)) == 1
    monkeypatch.setattr(messaging, "_inject", real_inject)
    got = outbox.replay(iso.cfg, world, name, "claude", out=io.StringIO())
    assert len(got) == 1 and outbox.stranded(iso.cfg, name) == []
    assert boxstuck.held_info(iso.cfg, name) is None  # the incident is over
    assert len(told) == 1


@pytest.mark.integration
def test_obx_12_replay_reclassifies_under_the_lock_and_defers_on_a_non_idle_pane(iso, monkeypatch):
    """Unit I: never a keystroke into a screen that is not a ready prompt. The caller proved
    deliverable a moment ago; replay re-reads under the lock, and a pane that is no longer so
    leaves EVERY remaining row for the next pass (file order, no skipping ahead)."""
    name = _spawn_live(iso, "defer")
    strand(iso, name, "peer", "one")
    strand(iso, name, "peer", "two")
    monkeypatch.setattr(messaging, "_classify", lambda *a, **k: "cooking")
    typed = []
    monkeypatch.setattr(messaging, "_inject", lambda *a, **k: typed.append(a[4]))
    import io

    out = io.StringIO()
    assert outbox.replay(iso.cfg, World(iso.cfg), name, "claude", out=out) == []
    assert "not idle" in out.getvalue() and "deferred" in out.getvalue()
    assert typed == [] and len(outbox.stranded(iso.cfg, name)) == 2


@pytest.mark.integration
def test_obx_12c_the_same_replay_refusal_is_printed_once_per_hour(iso, monkeypatch):
    """The 1-minute timer retried a stuck target forever and printed the same line every pass."""
    import io

    name = _spawn_live(iso, "flood")
    strand(iso, name, "peer", "stuck behind a draft")
    monkeypatch.setattr(
        messaging, "_inject", lambda *a, **k: (_ for _ in ()).throw(failed("input line busy"))
    )
    out = io.StringIO()
    for _ in range(60):
        assert outbox.replay(iso.cfg, World(iso.cfg), name, "claude", out=out) == []
    assert out.getvalue().count("row kept") == 1
    assert len(outbox.stranded(iso.cfg, name)) == 1  # throttled output, row still queued
    monkeypatch.setattr(
        messaging, "_inject", lambda *a, **k: (_ for _ in ()).throw(failed("another reason"))
    )
    outbox.replay(iso.cfg, World(iso.cfg), name, "claude", out=out)
    assert out.getvalue().count("row kept") == 2  # a NEW reason is said at once


@pytest.mark.integration
def test_obx_12b_input_busy_is_read_the_way_the_settle_loop_reads_it(iso, monkeypatch):
    """A sender killed between type and Enter leaves its text in the box, and the pane then reads
    `input_busy` -- the very shape a replay exists for. The settle loop's rule applies: a DETACHED
    remnant (not the queue placeholder) is clearable by `_inject`'s C-u and the replay proceeds;
    an attached human's draft and queued messages are not ours to clear, so it defers."""
    name = _spawn_live(iso, "busyread")
    strand(iso, name, "peer", "behind the remnant")
    monkeypatch.setattr(messaging, "_classify", lambda *a, **k: "input_busy")
    typed = []
    monkeypatch.setattr(messaging, "_inject", lambda *a, **k: typed.append(a[4]))
    monkeypatch.setattr(messaging, "_verify_turn", lambda *a, **_k: ("confirmed", None))
    with attached(iso, name):  # a human is looking: whatever is in the box is theirs
        assert outbox.replay(iso.cfg, World(iso.cfg), name, "claude") == []
    assert typed == []
    monkeypatch.setattr(outbox.engines, "input_line_text", lambda *a: "2 queued messages")
    monkeypatch.setattr(outbox.engines, "QUEUE_PLACEHOLDER", "2 queued messages")
    assert outbox.replay(iso.cfg, World(iso.cfg), name, "claude") == []  # queued: not ours
    assert typed == []
    monkeypatch.setattr(outbox.engines, "input_line_text", lambda *a: "half typed remnant")
    got = outbox.replay(iso.cfg, World(iso.cfg), name, "claude")
    assert [v for _i, v in got] == ["replayed-confirmed"]
    assert typed == ["[from peer] behind the remnant"]  # the remnant was clearable: replayed


@pytest.mark.integration
def test_obx_12c_an_entered_row_with_a_transcript_waits_the_window_out_then_decides(
    iso, monkeypatch
):
    """`entered` + transcript: the payload may still be landing in the transcript, so the replay
    waits out what is left of the verify window (watching for it) before calling absence
    evidence. Found during the wait -> `replayed-found`, no keystroke; still absent after it ->
    re-typed once."""
    name = _spawn_live(iso, "window")
    cfg = config.Config.from_env({**iso.env, "CCT_SEND_VERIFY_TIMEOUT": "1"})
    typed = []
    monkeypatch.setattr(messaging, "_inject", lambda *a, **k: typed.append(a[4]))
    monkeypatch.setattr(messaging, "_verify_turn", lambda *a, **_k: ("confirmed", None))

    # THE WINDOW IS THE ROW'S, SO IT IS MEASURED AGAINST THE ROW'S OWN CLOCK AND NOT A STOPWATCH
    # STARTED HERE. The window closes at `entered_t + send_verify_timeout`, and `entered_t` is
    # stamped INSIDE `strand`'s subprocess -- which then has to exit before the call below is even
    # reached. So a stopwatch started here measures `deadline - t0`, which is short of the window
    # by however long that teardown took, and the old form allowed 100ms for it: `>= 0.9` against
    # a 1s window. On a loaded box the teardown alone exceeds 100ms and the test went red with
    # nothing wrong. Reading the deadline off the row removes the race instead of widening it,
    # because an ABSOLUTE deadline does not care how long anything before it took.
    #
    # The deadline is recomputed here from `entered_t` rather than taken from
    # `outbox._entered_deadline`, DELIBERATELY: calling the helper under test would move both
    # sides of the assertion together, so a mutant that stretched the window would still pass.
    def _deadline(msg_id):
        row = next(r for r in outbox.stranded(cfg, name) if r["id"] == msg_id)
        return float(row["entered_t"]) + cfg.send_verify_timeout

    # (a) found mid-wait: the second look at the transcript says it ran
    # A LONG window for (a) only: it returns on the sighting, so the length costs nothing, but a
    # 1 s window can already be OVER by the time `strand`'s subprocess has exited on a loaded
    # box (FLAKES-2026-12-08, 2 reds): replay then sees no window to wait out and re-types.
    cfg_a = config.Config.from_env({**iso.env, "CCT_SEND_VERIFY_TIMEOUT": "60"})
    mid_a = strand(iso, name, "peer", "landed late", entered=True)
    row_a = next(r for r in outbox.stranded(cfg_a, name) if r["id"] == mid_a)
    deadline_a = float(row_a["entered_t"]) + cfg_a.send_verify_timeout
    looks = iter([False, False, True])
    monkeypatch.setattr(outbox, "_found", lambda jf, row: next(looks, True))
    got = outbox.replay(cfg_a, World(cfg_a), name, "claude")
    assert [v for _i, v in got] == ["replayed-found"] and typed == []
    # returned ON THE SIGHTING, not at the deadline: the verdict alone cannot say this, because a
    # version that ignored `_found` during the wait and only looked afterwards would also answer
    # `replayed-found`. What distinguishes them is that this one answered while the window was
    # still OPEN, which is a statement about the row's deadline, not about elapsed time here.
    assert time.time() < deadline_a
    # (b) absent through the whole window: evidence, re-typed exactly once
    monkeypatch.setattr(outbox, "_found", lambda jf, row: False)
    mid_b = strand(iso, name, "peer", "never landed", entered=True)
    deadline_b = _deadline(mid_b)
    got = outbox.replay(cfg, World(cfg), name, "claude")
    assert [v for _i, v in got] == ["replayed-confirmed"]
    assert time.time() >= deadline_b  # the window was waited out first
    assert typed == ["[from peer] never landed"]
    assert not outbox.has_rows(cfg, name)


@pytest.mark.integration
def test_obx_12d_entered_without_a_transcript_is_blind_in_process(iso, monkeypatch):
    """OBX-23's decision, pinned in-process where a monkeypatch can prove `_inject` was never
    reached: `entered` + no transcript -> `undelivered-unknown` on the bus and on `out`, no
    keystroke, the row closed (recorded once, not retried forever)."""
    name = _spawn_live(iso, "blindunit")
    strand(iso, name, "peer", "into the dark", entered=True)
    monkeypatch.setattr(outbox.transcripts, "locate", lambda cfg, m, **k: None)
    typed = []
    monkeypatch.setattr(messaging, "_inject", lambda *a, **k: typed.append(a[4]))
    import io

    out = io.StringIO()
    got = outbox.replay(iso.cfg, World(iso.cfg), name, "claude", out=out)
    assert [v for _i, v in got] == ["undelivered-unknown"] and typed == []
    assert "NOT re-typed" in out.getvalue() and "into the dark" in out.getvalue()
    (rep,) = bus_kind(iso, "replay")
    assert rep["status"] == "undelivered-unknown" and rep["confirm"] == "unknown"
    assert not outbox.has_rows(iso.cfg, name)
    (erow,) = errlog.read(iso.cfg.cct_dir)
    assert erow["signature"] == "entered send could not be verified, not re-typed"


@pytest.mark.integration
def test_obx_12e_the_ipc_carrier_marks_entered_before_the_write_and_never_types(iso, monkeypatch):
    """With a socket carrier the pane is never driven: `entered` is journaled BEFORE the write
    (a death after it must read as 'may have run'), the payload goes to the carrier, and
    `_inject` is not reached."""
    name = _spawn_live(iso, "ipcunit")
    msg_id = strand(iso, name, "peer", "down the socket")
    states, wire = [], []
    monkeypatch.setattr(messaging, "_inject", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(messaging, "_verify_turn", lambda *a, **_k: ("confirmed", None))

    def carrier(payload):
        states.append([r["state"] for r in outbox.inflight(iso.cfg, name) if r["id"] == msg_id])
        wire.append(payload)

    got = outbox.replay(iso.cfg, World(iso.cfg), name, "claude", deliver=carrier)
    assert [v for _i, v in got] == ["replayed-confirmed"]
    assert wire == ["[from peer] down the socket"]
    assert states == [["entered"]]  # the journal said so before the carrier saw a byte


@pytest.mark.integration
def test_obx_13_replay_holds_the_global_injection_lock(iso, monkeypatch):
    """INB-19's law applies: a concurrent send must not splice into a replay, so the replay
    waits for the lock a stand-in send holds, and types only after it is released."""
    name = _spawn_live(iso, "locked")
    strand(iso, name, "peer", "after the lock")
    typed = []
    monkeypatch.setattr(messaging, "_inject", lambda *a, **_k: typed.append(a[4]))
    monkeypatch.setattr(messaging, "_verify_turn", lambda *a, **_k: ("confirmed", None))
    done = threading.Event()

    def in_background():
        outbox.replay(iso.cfg, World(iso.cfg), name, "claude")
        done.set()

    with throttle(iso.cfg):
        threading.Thread(target=in_background, daemon=True).start()
        assert not done.wait(LOCK_TIMEOUT), "replayed WITHOUT the injection lock"
        assert typed == []
    assert done.wait(20), "the replay never completed after the lock was released"
    assert typed == ["[from peer] after the lock"]
    assert outbox.stranded(iso.cfg, name) == []
    (row,) = bus_kind(iso, "replay")
    assert row["status"] == "replayed-confirmed" and row["from"] == "peer" and row["to"] == name
    assert row["text"] == "after the lock" and row["confirm"] == "confirmed"  # RAW body (D2)


@pytest.mark.integration
def test_obx_13b_the_verify_window_is_waited_before_the_lock_not_under_it(iso, monkeypatch):
    """cct-master's PR-1 carry-item: holding the GLOBAL lock across `_wait_window` (up to
    send_verify_timeout per entered row) would let a replay storm on ONE pane freeze every
    sender in the fleet. The windows are waited out BEFORE the lock; only the keystrokes hold
    it. Pinned by holding the lock from the test: the wait completes anyway, nothing is typed
    until the lock is released."""
    name = _spawn_live(iso, "storm")
    strand(iso, name, "peer", "stormy", entered=True)
    cfg = config.Config.from_env({**iso.env, "CCT_SEND_VERIFY_TIMEOUT": "2"})
    waited, done, typed = threading.Event(), threading.Event(), []
    real_wait = outbox._wait_window

    def wait_then_flag(*a, **k):
        real_wait(*a, **k)
        waited.set()

    monkeypatch.setattr(outbox, "_wait_window", wait_then_flag)
    monkeypatch.setattr(outbox, "_found", lambda jf, row: False)
    monkeypatch.setattr(messaging, "_inject", lambda *a, **k: typed.append(a[4]))
    monkeypatch.setattr(messaging, "_verify_turn", lambda *a, **_k: ("confirmed", None))

    def in_background():
        outbox.replay(cfg, World(cfg), name, "claude")
        done.set()

    with throttle(iso.cfg):  # a stand-in sender holds the fleet's lock the whole time
        threading.Thread(target=in_background, daemon=True).start()
        assert waited.wait(10), "the window was not waited out while the lock was held elsewhere"
        assert typed == [] and not done.is_set()
    assert done.wait(20)
    assert typed == ["[from peer] stormy"]


@pytest.mark.integration
def test_obx_14_an_interrupted_send_leaves_its_row_in_flight_and_says_so(iso, monkeypatch, capsys):
    """NO VERDICT, NO CLOSE. A Ctrl-C (or any crash that unwinds) between the journal row and a
    verdict leaves the row for the next idle and tells the operator NOT to re-send blind -- the
    operator who interrupted is exactly the one who would otherwise double it by hand."""
    name = _spawn_live(iso, "ctrlc")
    monkeypatch.setattr(
        messaging, "_settle", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt())
    )
    with pytest.raises(KeyboardInterrupt):
        messaging.send(iso.cfg, World(iso.cfg), name, "half way", transport="scrape")
    err = capsys.readouterr().err
    assert "interrupted before a verdict" in err and f"cct outbox --name {name}" in err
    (row,) = outbox.inflight(iso.cfg, name)
    assert row["state"] == "open" and row["text"] == "half way"
    assert row["pane_text"].endswith("half way")  # the ATTRIBUTED text a replay will type


@pytest.mark.integration
def test_obx_14b_an_uncapturable_human_draft_queues_the_send_instead_of_refusing(iso, monkeypatch):
    """cct-38: a draft must never block delivery. The pen's capture refusal (queueable) leaves
    the journal row IN FLIGHT with an rc 5 'do not retry' verdict; a plain bounce closes + rc 3."""
    name = _spawn_live(iso, "drafty")

    def refuse(queueable):
        err = messaging._bounced(CctError("draft capture refused", 3), "human-draft")
        err.queueable = queueable

        def raiser(*a, **k):
            raise err

        monkeypatch.setattr(messaging, "_settle", raiser)

    refuse(True)
    with pytest.raises(CctError) as ei:
        messaging.send(iso.cfg, World(iso.cfg), name, "queue me", transport="scrape")
    assert ei.value.exit_code == messaging.EXIT_UNCONFIRMED and "QUEUED" in str(ei.value)
    (row,) = outbox.inflight(iso.cfg, name)
    assert row["state"] == "open" and row["text"] == "queue me"
    refuse(False)
    with pytest.raises(CctError) as ei:
        messaging.send(iso.cfg, World(iso.cfg), name, "refuse me", transport="scrape")
    assert ei.value.exit_code == 3
    assert [r["text"] for r in outbox.inflight(iso.cfg, name)] == ["queue me"]


@pytest.mark.integration
def test_obx_15_revive_and_monitor_refusals_are_recorded_not_raised(iso, monkeypatch):
    """A stranded row must never wedge every revive or stop a monitor sweep: the refusal is
    logged (bus, for the detached titler whose stderr is /dev/null) or printed, and the row
    stays for the send path."""
    name = _spawn_live(iso, "refuse")
    strand(iso, name, "peer", "unreplayable")
    monkeypatch.setattr(outbox, "replay", lambda *a, **k: (_ for _ in ()).throw(failed("no")))
    lifecycle._replay_outbox(iso.cfg, World(iso.cfg), name, iso.read_mapping(name))
    (row,) = [r for r in bus_kind(iso, "replay") if r.get("status") == "replay-refused"]
    assert "REFUSED" in row["text"] and name in row["text"] and "revive path" in row["text"]
    import io

    out = io.StringIO()
    monitor._replay_stranded(iso.cfg, World(iso.cfg), name, "claude", out)
    assert "outbox replay REFUSED" in out.getvalue() and name in out.getvalue()
    assert len(outbox.stranded(iso.cfg, name)) == 1
    # and with NO rows neither path touches anything (the stat() fast path)
    monkeypatch.setattr(outbox, "replay", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    lifecycle._replay_outbox(iso.cfg, World(iso.cfg), iso.name("norows"), {"engine": "claude"})
    monitor._replay_stranded(iso.cfg, World(iso.cfg), iso.name("norows"), "claude", out)


def test_obx_16_the_enter_kill_hook_fires_after_the_keystroke(iso, monkeypatch):
    """CCT_TEST_SEND_KILL_AFTER=enter SIGKILLs the sender right AFTER Enter -- the death point
    that produces an `entered` row whose message DID run (OBX-22/23). os.kill is stubbed so the
    branch records instead of killing this in-process test."""
    from test_cov_snd import _FakeTmux, _world_with

    cfg = config.Config.from_env(dict(iso.env, CCT_TEST_SEND_KILL_AFTER="enter"))
    killed = []
    monkeypatch.setattr(messaging.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    tmux = _FakeTmux()
    messaging._inject(cfg, _world_with(tmux), iso.name("x"), "claude", "hi")
    assert killed == [(os.getpid(), signal.SIGKILL)]
    assert ("send_enter", iso.name("x")) in tmux.calls  # Enter had fired first


# ── integration tier: loss injection, real pane, real kills ──────────────────
@pytest.mark.integration
def test_obx_20_a_sender_killed_while_waiting_on_the_lock_is_replayed_by_the_next_send(iso):
    """THE BENCH DEFECT, reproduced and closed. A send blocked on the injection lock is SIGKILLed;
    its message is journaled (open, never typed), so the NEXT send to the target replays it
    FIRST and then types its own: both arrive exactly once, in that order, and the bus carries a
    kind=replay row for the orphan and a kind=send row for the trigger. Fix-revert: drop the
    replay hook from send() and the orphan never arrives (the pre-#99 silence)."""
    name, uuid = spawn_ready(iso, "lockkill")
    with throttle(iso.cfg):  # stand in for a long injection holding the global lock
        p = launch_send(iso, name, "stranded while locked")
        wait_for(
            lambda: [r for r in outbox.inflight(iso.cfg, name) if r["state"] == "open"],
            desc="the row is journaled before the lock wait",
            timeout=20,
        )
        (row,) = outbox.inflight(iso.cfg, name)
        assert row["pid"] == p.pid and row["text"] == "stranded while locked"
        assert outbox.stranded(iso.cfg, name) == []  # its writer is alive: in flight
        os.kill(p.pid, signal.SIGKILL)
        assert p.wait(timeout=10) == -signal.SIGKILL
    assert arrivals(iso, uuid, "stranded while locked") == []  # nothing typed before death
    assert [r["id"] for r in outbox.stranded(iso.cfg, name)] == [row["id"]]  # now stranded

    r = send(iso, name, "the trigger", timeout=60)
    assert r.returncode == 0, r.stderr
    assert "replayed a stranded send" in r.stderr
    wait_for(lambda: arrivals(iso, uuid, "the trigger"), desc="trigger arrived")
    got = [x["text"] for x in iso.dummy_received(uuid) if not x["text"].startswith("/rename")]
    assert len([t for t in got if t.endswith("stranded while locked")]) == 1  # EXACTLY once
    assert len([t for t in got if t.endswith("the trigger")]) == 1
    assert got.index(next(t for t in got if "stranded" in t)) < got.index(
        next(t for t in got if "trigger" in t)
    )  # what was asked for earlier arrives earlier
    (rep,) = bus_kind(iso, "replay")
    assert rep["status"] == "replayed-confirmed" and rep["text"] == "stranded while locked"
    assert rep["to"] == name
    (snd,) = bus_kind(iso, "send")
    assert snd["text"] == "the trigger" and "status" not in snd  # a plain confirmed send
    assert not outbox.has_rows(iso.cfg, name)  # journal empty, file gone


@pytest.mark.integration
def test_obx_21_killed_after_type_before_enter_the_next_send_retypes_it_exactly_once(iso):
    """SND-20's death point (typed, Enter never fired) now ends in a late arrival instead of a
    bare remnant (EAO-03). The row is `open` -- `entered` is written only before the keystroke --
    so the next send's settle clears the half-typed remnant (the pane reads `input_busy`, as for
    any first send), the replay re-types the orphan FIRST and the trigger follows: the orphan
    arrives exactly ONCE (the remnant was never a copy), in order."""
    name, uuid = spawn_ready(iso, "typekill")
    r = iso.run(
        "send",
        name,
        "typed then died",
        env={**FAST_ENV, "CCT_TEST_SEND_KILL_AFTER": "type"},
        timeout=20,
        check=None,
    )
    assert r.returncode != 0  # died, no clean success
    assert arrivals(iso, uuid, "typed then died") == []  # no turn started
    (row,) = outbox.stranded(iso.cfg, name)
    assert row["state"] == "open"  # Enter never fired, and the journal knows it
    wait_for(lambda: "typed then died" in iso.pane_text(name), desc="remnant visible")

    r2 = send(iso, name, "clean redelivery", timeout=60)
    assert r2.returncode == 0, r2.stderr
    assert "replayed a stranded send" in r2.stderr
    wait_for(lambda: arrivals(iso, uuid, "clean redelivery"), desc="trigger arrived")
    time.sleep(1.0)  # an absence wait: no SECOND copy follows
    got = [x["text"] for x in iso.dummy_received(uuid) if not x["text"].startswith("/rename")]
    assert len([t for t in got if t.endswith("typed then died")]) == 1
    assert len([t for t in got if t.endswith("clean redelivery")]) == 1
    assert "typed then died" not in next(t for t in got if t.endswith("clean redelivery"))
    assert got.index(next(t for t in got if "typed then died" in t)) < got.index(
        next(t for t in got if "clean redelivery" in t)
    )
    (rep,) = bus_kind(iso, "replay")
    assert rep["status"] == "replayed-confirmed" and rep["text"] == "typed then died"
    assert not outbox.has_rows(iso.cfg, name)


@pytest.mark.integration
def test_obx_22_killed_after_enter_with_a_transcript_the_replay_finds_it_and_types_nothing(iso):
    """The message RAN (Enter fired, then the sender died): the row is `entered`, the transcript
    holds the payload, so the next send closes it as `replayed-found` and types NOTHING -- one
    arrival, never two. Fix-revert: skip `_found` and the replay re-types a delivered message."""
    name, uuid = spawn_ready(iso, "enterkill")
    r = iso.run(
        "send",
        name,
        "ran then died",
        env={**FAST_ENV, "CCT_TEST_SEND_KILL_AFTER": "enter"},
        timeout=20,
        check=None,
    )
    assert r.returncode != 0
    wait_for(lambda: arrivals(iso, uuid, "ran then died"), desc="it ran")
    (row,) = outbox.stranded(iso.cfg, name)
    assert row["state"] == "entered"
    r2 = send(iso, name, "second", timeout=60)
    assert r2.returncode == 0, r2.stderr
    wait_for(lambda: arrivals(iso, uuid, "second"), desc="second arrived")
    time.sleep(1.0)
    assert len(arrivals(iso, uuid, "ran then died")) == 1  # found, NOT re-typed
    (rep,) = bus_kind(iso, "replay")
    assert rep["status"] == "replayed-found" and rep["confirm"] == "confirmed"
    assert not outbox.has_rows(iso.cfg, name)


@pytest.mark.integration
def test_obx_23_entered_without_a_transcript_is_never_retyped_and_is_recorded_loudly(iso):
    """cct-master's pin, live: the row carries enough state that a replay NEVER re-types an
    ENTERED-but-unconfirmed send blind. The sender died right after Enter and the message RAN,
    but there is no transcript to read it back from (pruned here; the same shape every engine
    without a store has), so the replay closes the row as `undelivered-unknown`, says so on
    stderr AND the bus, and the arrival count stays ONE. Loss is never silent; neither is a
    duplicate. Fix-revert: `_decide` answering RETYPE for `entered` without a transcript makes
    this arrive TWICE."""
    name, uuid = spawn_ready(iso, "blindkill")
    r = iso.run(
        "send",
        name,
        "entered into the dark",
        env={**FAST_ENV, "CCT_TEST_SEND_KILL_AFTER": "enter"},
        timeout=20,
        check=None,
    )
    assert r.returncode != 0
    wait_for(lambda: arrivals(iso, uuid, "entered into the dark"), desc="it ran")
    (row,) = outbox.stranded(iso.cfg, name)
    assert row["state"] == "entered"
    jf = iso.transcript_path(iso.agent_root, uuid)
    wait_for(lambda: "echo: " in open(jf, encoding="utf-8").read(), desc="the turn is written")
    os.remove(jf)  # no transcript to consult from here (the dummy's turn is over: no re-create)
    r2 = send(iso, name, "after the dark", timeout=60)
    assert r2.returncode in (0, 5), r2.stderr
    assert "NOT re-typed" in r2.stderr and "undelivered-unknown" in r2.stderr
    wait_for(lambda: arrivals(iso, uuid, "after the dark"), desc="second arrived")
    time.sleep(1.0)
    assert len(arrivals(iso, uuid, "entered into the dark")) == 1  # NEVER blind
    (rep,) = bus_kind(iso, "replay")
    assert rep["status"] == "undelivered-unknown" and rep["confirm"] == "unknown"
    assert rep["text"] == "entered into the dark"
    assert not outbox.has_rows(iso.cfg, name)  # recorded and closed: not retried forever


@pytest.mark.integration
def test_obx_24_the_monitor_sweep_replays_a_stranded_row_on_an_idle_pane(iso):
    """The monitor is the "next idle" that needs no sender and no revive: a stranded row on a
    target nobody messages again would otherwise wait forever. One sweep, one arrival, the
    verdict printed in the sweep and on the bus."""
    name, uuid = spawn_ready(iso, "sweep")
    strand(iso, name, "peer", "nobody else is coming")
    r = iso.run("monitor", "--once", env={**FAST_ENV, "CCT_REAP": "off"}, check=0, timeout=60)
    assert f"outbox replay '{name}': replayed-confirmed" in r.stdout + r.stderr
    wait_for(lambda: arrivals(iso, uuid, "nobody else is coming"), desc="late arrival")
    time.sleep(1.0)
    assert len(arrivals(iso, uuid, "nobody else is coming")) == 1
    (rep,) = bus_kind(iso, "replay")
    assert rep["status"] == "replayed-confirmed" and rep["from"] == "peer"
    assert not outbox.has_rows(iso.cfg, name)


@pytest.mark.integration
def test_obx_25_a_revive_replays_a_stranded_row_before_handover(iso):
    """A target that was DEAD when its sender died can only be caught up on its revive: the
    titler's drain point (after the inbox backlog) replays the journal. CCT_SEND_TRANSPORT=scrape
    keeps this on the pane path (the IPC half is OBX-27)."""
    name, uuid = spawn_ready(iso, "revive")
    iso.tmux("kill-session", "-t", f"={name}:")  # dormant now
    strand(iso, name, "peer", "waited for the wake")
    iso.run(name, "--detach", env={"CCT_SEND_TRANSPORT": "scrape"}, check=0)
    iso.wait_ready(name)
    uuid2 = iso.read_mapping(name)["uuid"]
    wait_for(lambda: arrivals(iso, uuid2, "waited for the wake"), desc="replayed", timeout=40)
    time.sleep(1.0)
    assert len(arrivals(iso, uuid2, "waited for the wake")) == 1
    wait_for(lambda: not outbox.has_rows(iso.cfg, name), desc="journal cleared")
    (rep,) = bus_kind(iso, "replay")
    assert rep["status"] == "replayed-confirmed" and rep["from"] == "peer"


@pytest.mark.integration
def test_obx_26_a_live_senders_row_is_left_alone_by_a_concurrent_send(iso):
    """Two senders at once: the second finds the first's row in flight with a LIVE writer and
    must not replay it (the first will type it itself). Only stranded rows move."""
    name, uuid = spawn_ready(iso, "alive")
    mine = outbox.open_row(iso.cfg, name, sender="me", text="mine", pane_text="[from me] mine")
    r = send(iso, name, "the other", timeout=60)
    assert r.returncode == 0, r.stderr
    assert "replayed" not in r.stderr
    assert arrivals(iso, uuid, "mine") == []  # NOT typed for me
    assert [x["id"] for x in outbox.inflight(iso.cfg, name)] == [mine]  # still in flight
    assert bus_kind(iso, "replay") == []


@pytest.mark.integration
def test_obx_27_replay_rides_the_ipc_socket_when_the_target_has_one(iso):
    """A claude target with a cross-session socket takes the replay the same way it takes a
    send: through the socket, no keystrokes, and the send path needs no second settle."""
    sock_dir = os.path.join(iso.state_dir, "ipc")
    os.makedirs(sock_dir, exist_ok=True)
    env = {"CCT_IPC_SOCK_DIR": sock_dir}
    name, uuid = spawn_ready(iso, "ipcreplay", **env)
    strand(iso, name, "peer", "over the wire")
    r = iso.run(
        "send",
        name,
        "and this one",
        env={**FAST_ENV, **env, "CCT_SEND_TRANSPORT": "ipc"},
        timeout=60,
        check=None,
    )
    assert r.returncode == 0, r.stderr
    wait_for(lambda: arrivals(iso, uuid, "and this one"), desc="payload arrived")
    got = [x for x in iso.dummy_received(uuid) if "over the wire" in x["text"]]
    assert len(got) == 1 and got[0].get("via") == "ipc"  # once, and never through the pane
    (rep,) = bus_kind(iso, "replay")
    assert rep["status"] == "replayed-confirmed"
    assert not outbox.has_rows(iso.cfg, name)


@pytest.mark.integration
def test_obx_28_a_refusal_is_a_verdict_and_closes_the_row(iso):
    """A send the target refuses (a dialog, rc 2) returns an rc to its caller, who owns the
    retry. The row is CLOSED: a journal that also replayed it would be the fleet's duplicate
    generator. Nothing stays in flight after a refusal."""
    name, uuid = spawn_ready(iso, "dialogrow", wait=False, DIALOG="1")
    r = send(iso, name, "should not land")
    assert r.returncode == 2, r.stderr
    assert not outbox.has_rows(iso.cfg, name)  # closed as refused:<reason>, then compacted
    assert arrivals(iso, uuid, "should not land") == [] and bus_kind(iso, "replay") == []


@pytest.mark.integration
def test_obx_29_a_human_draft_defers_the_replay_and_the_draft_is_byte_intact(iso):
    """Replay is a keystroke path, so it obeys the human laws: with a human attached and a
    draft parked, the sweep sees `input_busy` and nothing is typed; the draft is byte-intact and
    the row waits. After the human finishes, the next sweep delivers it once."""
    name, uuid = spawn_ready(iso, "humanwait")
    strand(iso, name, "peer", "patience")
    iso.tmux("send-keys", "-t", f"={name}:", "-l", "half a thought the human is typing")
    wait_for(lambda: "half a thought" in iso.pane_text(name), desc="draft visible")
    with attached(iso, name):
        before = iso.pane_snapshot(name)
        iso.run("monitor", "--once", env={**FAST_ENV, "CCT_REAP": "off"}, check=0, timeout=60)
        assert iso.pane_snapshot(name) == before  # byte-intact: no C-u, no paste, no Enter
        assert len(outbox.stranded(iso.cfg, name)) == 1
    assert arrivals(iso, uuid, "patience") == [] and bus_kind(iso, "replay") == []
    iso.tmux("send-keys", "-t", f"={name}:", "C-u")  # the human finished
    wait_for(lambda: "half a thought" not in iso.pane_text(name), desc="draft cleared")
    iso.run("monitor", "--once", env={**FAST_ENV, "CCT_REAP": "off"}, check=0, timeout=60)
    wait_for(lambda: arrivals(iso, uuid, "patience"), desc="delivered after the human")
    assert len(arrivals(iso, uuid, "patience")) == 1
    assert not outbox.has_rows(iso.cfg, name)


# ── the verb, rename, backup ──────────────────────────────────────────────────
def test_obx_30_cct_outbox_lists_in_flight_and_stranded_rows(iso):
    """`cct outbox [--name <n>] [--json]` is read-only: what a killed sender left behind, and
    what a live one has in flight. Stray words and unknown flags are usage (rc 1)."""
    r = iso.run("outbox", check=0)
    assert r.stdout.strip() == "cct outbox: nothing in flight"
    assert json.loads(iso.run("outbox", "--json", check=0).stdout) == {
        "rows": [],
        "queued": [],
        "warning": "",
    }
    a, b = iso.name("obx-a"), iso.name("obx-b")
    mine = outbox.open_row(iso.cfg, a, sender="me", text="live one\nline two", pane_text="x")
    dead = strand(iso, b, "peer", "orphan")
    out = iso.run("outbox", check=0).stdout
    lines = out.splitlines()
    assert len(lines) == 2 and lines[0].startswith(a) and lines[1].startswith(b)
    assert "in-flight" in lines[0] and "live one line two" in lines[0]  # newline flattened
    assert "STRANDED" in lines[1] and "from peer" in lines[1]
    rows = json.loads(iso.run("outbox", "--json", "--name", b, check=0).stdout)["rows"]
    assert [(x["id"], x["stranded"], x["state"], x["to"]) for x in rows] == [
        (dead, True, "open", b)
    ]
    rows = json.loads(iso.run("outbox", "--json", "--name", a, check=0).stdout)["rows"]
    assert [(x["id"], x["stranded"], x["pid"]) for x in rows] == [(mine, False, os.getpid())]
    for bad in (["outbox", "extra"], ["outbox", "--bogus"]):
        r = iso.run(*bad, check=None)
        assert r.returncode == 1 and "usage: cct outbox" in r.stderr
    assert iso.run("outbox", "--name", "host:name", check=None).returncode == 1


@pytest.mark.integration
def test_obx_31_rename_carries_the_journal(iso):
    """`_sweep_satellites` is the explicit registry of name-keyed state a rename must chase;
    a journal left under the old name would replay nothing and the next occupant of a recycled
    name would replay a stranger's message on its first idle."""
    old, new = iso.name("obxren-old"), iso.name("obxren-new")
    iso.write_mapping(old, uuid="", cwd=iso.agent_root)
    strand(iso, old, "peer", "journaled before the rename")
    r = iso.run("rename", old, new, check=None)
    assert r.returncode == 0, r.stderr
    assert [x["text"] for x in outbox.inflight(iso.cfg, new)] == ["journaled before the rename"]
    assert not outbox.has_rows(iso.cfg, old)


def test_obx_32_a_stranded_send_is_included_in_a_backup_snapshot(iso):
    """backup._sources is an EXPLICIT list, not a walk of CCT_DIR: a stranded send is
    undelivered mail too, and a restore that lost it would lose exactly what the journal
    exists to keep."""
    name = iso.name("backedup")
    strand(iso, name, "peer", "survive the restore")
    r = iso.run("backup", env={"CCT_TEST_BACKUP_STAMP": "20260101-000000"}, check=None)
    assert r.returncode == 0, r.stderr
    snap = os.path.join(iso.cct_dir, "backups", "snap-20260101-000000", "outbox", f"{name}.jsonl")
    assert os.path.isfile(snap)
    assert "survive the restore" in open(snap, encoding="utf-8").read()


def test_obx_33_replay_rows_are_not_counted_as_pane_deliveries_by_the_metric(iso):
    """INB-26/30's law for the new kind: `bus_unconfirmed_rate` keys on an ALLOW-list of kinds
    that can carry a pane-delivery status, so a replay verdict -- neither a first-send
    confirmation nor one of its three status buckets -- must change NO number. GR-13 cannot see
    `_log`'s site (its status arg is not a bucket literal), so this is the pin for kind=replay:
    the fix-revert (`KIND_REPLAY = "send"`) makes five replay rows swell the totals."""
    os.makedirs(iso.cct_dir, exist_ok=True)
    bus = os.path.join(iso.cct_dir, "synthetic-bus.jsonl")
    base = {"ts": "t", "from": "a", "to": "b", "project": "p", "priority": "normal", "text": "x"}
    with open(bus, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(base, kind="send")) + "\n")  # one real, confirmed send
        for st in (
            outbox.FOUND,
            outbox.CONFIRMED,
            outbox.QUEUED,
            outbox.UNCONFIRMED,
            outbox.UNKNOWN,
        ):
            fh.write(json.dumps(dict(base, kind=outbox.KIND_REPLAY, status=st)) + "\n")
    out = subprocess.run(
        [sys.executable, "_scripts/bus_unconfirmed_rate.py"],
        env={**iso.env, "CCT_BUS": bus},
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert "confirmed       1 = 100.0%" in out.stdout, out.stdout  # the replays moved nothing
    assert outbox.KIND_REPLAY == "replay"


@pytest.mark.integration
def test_obx_34_control_dies_between_the_replay_and_the_re_settle(iso, monkeypatch):
    """messaging.py: the ControlError fallback around the POST-REPLAY re-settle, the twin of
    RC2-03's post-drain one (SND-21 probe point `replay_resettle`), driven IN-PROCESS so the
    gate's own coverage sees those lines. A stranded row is replayed first, so the pane is
    cooking on it; the control channel dies; the re-settle must degrade to scrape and the send
    still lands: both arrive exactly once, in order, rc 0. Pinned on the observer SEQUENCE seen
    by _settle -- control, control (raises), scrape -- so a fallback that re-raised AND a die
    point that never fired (transport already degraded) both fail here, not just the rc."""
    name, uuid = spawn_ready(iso, "replay-die", DUMMY_RESPONSE_DELAY="1")
    strand(iso, name, "peer-a", "stranded first")
    cfg = config.Config.from_env(
        {
            **iso.env,
            **FAST_ENV,
            "CCT_SEND_TRANSPORT": "control",
            "CCT_TEST_CONTROL_DIE": "replay_resettle",
            "CCT_SEND_SETTLE_TIMEOUT": "30",
            "CCT_SEND_TOTAL_TIMEOUT": "40",
        }
    )
    seen = []
    real_settle = messaging._settle

    def settle(cfg_, world, target, engine_name, obs, *a, **kw):
        seen.append(type(obs).__name__)
        return real_settle(cfg_, world, target, engine_name, obs, *a, **kw)

    monkeypatch.setattr(messaging, "_settle", settle)
    assert messaging.send(cfg, World(cfg), name, "after the fallback") == 0
    assert seen == ["ControlObserver", "ControlObserver", "ScrapeObserver"]
    wait_for(lambda: arrivals(iso, uuid, "after the fallback"), desc="payload arrived")
    got = [x["text"] for x in iso.dummy_received(uuid) if not x["text"].startswith("/rename")]
    assert len([t for t in got if t.endswith("stranded first")]) == 1
    assert len([t for t in got if t.endswith("after the fallback")]) == 1
    assert got.index(next(t for t in got if "stranded" in t)) < got.index(
        next(t for t in got if "fallback" in t)
    )
    (rep,) = bus_kind(iso, "replay")
    assert rep["status"] == "replayed-confirmed" and rep["text"] == "stranded first"
    assert not outbox.has_rows(iso.cfg, name)


@pytest.mark.integration
def test_obx_35_two_replays_of_one_stranded_row_type_it_once(iso, monkeypatch):
    """B3: replayer B planned the row BEFORE replayer A typed and closed it; with no transcript to
    show it (verify UNKNOWN) B used to type it again under the lock. B must re-check, under the
    lock, that the row is still in flight."""
    name = _spawn_live(iso, "twice")
    strand(iso, name, "peer", "typed once")
    carried = []
    monkeypatch.setattr(messaging, "_verify_turn", lambda *a, **_k: ("unknown", None))
    world = World(iso.cfg)
    real_plan = outbox._plan
    first = []

    def plan_then_race(*a, **k):
        planned = real_plan(*a, **k)  # B has its plan ...
        if not first:
            first.append(1)  # ... and A runs to the end before B takes the lock
            outbox.replay(iso.cfg, world, name, "claude", deliver=carried.append)
        return planned

    monkeypatch.setattr(outbox, "_plan", plan_then_race)
    outbox.replay(iso.cfg, world, name, "claude", deliver=carried.append)
    assert carried == ["[from peer] typed once"]  # exactly one delivery
    assert outbox.stranded(iso.cfg, name) == []


@pytest.mark.integration
def test_obx_35b_a_row_another_replayer_typed_while_we_planned_is_not_typed_again(iso, monkeypatch):
    """W5: B planned RETYPE, then A typed the row and is still verifying (the row stays in flight
    for the whole verify window): B must not type it again."""
    name = _spawn_live(iso, "claimed")
    strand(iso, name, "peer", "typed by A")
    carried = []
    world = World(iso.cfg)
    real_plan = outbox._plan

    def plan_then_a_types(*a, **k):
        planned = real_plan(*a, **k)
        (row,) = outbox.inflight(iso.cfg, name)
        outbox.mark_entered(iso.cfg, name, row["id"])  # A pressed Enter after our plan
        return planned

    monkeypatch.setattr(outbox, "_plan", plan_then_a_types)
    outbox.replay(iso.cfg, world, name, "claude", deliver=carried.append)
    assert carried == []  # A owns the row: no second copy


@pytest.mark.integration
def test_obx_36_the_verify_of_a_replayed_row_runs_outside_the_injection_lock(iso, monkeypatch):
    """B4: replay used to hold the host-wide send lock across `_verify_turn` (up to the verify
    timeout per row), freezing every sender. While a row is being verified another process must
    be able to take the lock; the keystrokes themselves are still under it (obx_13)."""
    import contextlib
    import fcntl

    name = _spawn_live(iso, "verifyfree")
    strand(iso, name, "peer", "first")
    strand(iso, name, "peer", "second")
    free, typed = [], []

    def verify(*a, **_k):
        got = {"free": False}
        with open(iso.cfg.send_lock, "a") as fh, contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            got["free"] = True  # a held lock raises here and leaves it False
        free.append(got["free"])
        return ("confirmed", None)

    monkeypatch.setattr(messaging, "_inject", lambda *a, **_k: typed.append(a[4]))
    monkeypatch.setattr(messaging, "_verify_turn", verify)
    got = outbox.replay(iso.cfg, World(iso.cfg), name, "claude")
    assert [v for _, v in got] == ["replayed-confirmed", "replayed-confirmed"]
    assert typed == ["[from peer] first", "[from peer] second"]  # order kept
    assert free == [True, True]  # the lock was free during each verify


def test_obx_37_a_send_waits_behind_an_older_stranded_row_it_could_not_replay(iso, monkeypatch):
    """W5: the older row was refused/deferred; typing ours now would overtake it. FIFO per target:
    ours is parked (queueable) behind it."""
    name = _spawn_live(iso, "fifo")
    strand(iso, name, "peer", "older")
    mine = outbox.open_row(iso.cfg, name, sender="me", text="new", pane_text="[from me] new")
    with pytest.raises(CctError) as e:
        messaging._no_overtake(iso.cfg, World(iso.cfg), name, mine)
    assert getattr(e.value, "queueable", False) and "QUEUED behind them" in e.value.park_note
    # a row opened AFTER ours is no reason to wait
    name2 = _spawn_live(iso, "fifo2")
    first = outbox.open_row(iso.cfg, name2, sender="me", text="n", pane_text="[from me] n")
    strand(iso, name2, "peer", "later")
    assert messaging._no_overtake(iso.cfg, World(iso.cfg), name2, first) is None


def test_obx_37b_a_head_stuck_past_the_cap_is_given_up_flagged_and_ours_goes(iso, monkeypatch):
    """D4: a message stuck for 10 min no longer blocks the target: closed undelivered-final, the
    dash item and the manager alert go out, and the newer message types."""
    name = _spawn_live(iso, "hol")
    old = strand(iso, name, "peer", "stuck")
    mine = outbox.open_row(iso.cfg, name, sender="me", text="new", pane_text="[from me] new")
    posted = []
    from cct import items

    monkeypatch.setattr(items, "post", lambda *a, **k: posted.append(a[3]))
    monkeypatch.setattr(messaging, "HOL_CAP", 0.0)
    messaging._no_overtake(iso.cfg, World(iso.cfg), name, mine)  # no raise: ours goes
    assert [r["id"] for r in outbox.inflight(iso.cfg, name)] == [mine]
    assert old not in [r["id"] for r in outbox.inflight(iso.cfg, name)]
    assert posted and "given up on" in posted[0] and "stuck" in posted[0]


def test_obx_37e_a_row_another_replayer_just_typed_is_never_given_up_on(iso, monkeypatch):
    """#1118: an older row (past HOL_CAP, dead writer) that a replayer has just ENTERED is being
    delivered, not stuck: it is not closed, not flagged, and ours queues behind it."""
    from cct import items

    name = _spawn_live(iso, "typed")
    old = strand(iso, name, "peer", "typed a second ago")
    mine = outbox.open_row(iso.cfg, name, sender="me", text="new", pane_text="[from me] new")
    outbox.mark_entered(iso.cfg, name, old)
    posted = []
    monkeypatch.setattr(items, "post", lambda *a, **k: posted.append(a[3]))
    monkeypatch.setattr(messaging, "HOL_CAP", 0.0)
    with pytest.raises(CctError) as e:
        messaging._no_overtake(iso.cfg, World(iso.cfg), name, mine)
    assert getattr(e.value, "queueable", False)
    assert [r["id"] for r in outbox.inflight(iso.cfg, name)] == [old, mine]
    assert not posted


def test_obx_37c_a_row_that_is_not_in_flight_has_nothing_to_wait_behind(iso):
    """W5: our own row already closed (or never opened): nothing to park behind, nothing raised."""
    name = _spawn_live(iso, "gone")
    strand(iso, name, "peer", "older")
    assert messaging._no_overtake(iso.cfg, World(iso.cfg), name, "no-such-row") is None


def test_obx_37d_the_given_up_head_is_also_told_to_the_manager(iso, monkeypatch):
    """D4: a routable manager gets the same note as the dash item."""
    from cct import alerts, boxstuck, items

    name = _spawn_live(iso, "holm")
    strand(iso, name, "peer", "stuck")
    mine = outbox.open_row(iso.cfg, name, sender="me", text="new", pane_text="[from me] new")
    sent = []
    monkeypatch.setattr(items, "post", lambda *a, **k: None)
    monkeypatch.setattr(boxstuck, "_manager", lambda cfg, t: "boss")
    monkeypatch.setattr(alerts, "_route", lambda cfg, world, dest: "live")
    monkeypatch.setattr(
        alerts, "_deliver", lambda cfg, world, dest, route, text: sent.append((dest, route, text))
    )
    monkeypatch.setattr(messaging, "HOL_CAP", 0.0)
    messaging._no_overtake(iso.cfg, World(iso.cfg), name, mine)
    assert sent and sent[0][:2] == ("boss", "live") and "given up on" in sent[0][2]


@pytest.mark.integration
def test_obx_38_a_transport_refusal_closes_its_row_so_nothing_is_replayed_or_blocked(
    iso, monkeypatch
):
    """A send refused while resolving its transport (ipc required, no socket) closed nothing: its
    row stayed STRANDED, the replayer could type it later and a FIFO head blocked the target."""
    name = _spawn_live(iso, "tref")

    def refuse(*a, **k):
        raise failed("ipc transport required but no socket")

    monkeypatch.setattr(messaging, "_resolve_transport", refuse)
    with pytest.raises(CctError) as ei:
        messaging.send(iso.cfg, World(iso.cfg), name, "never type me", transport="ipc")
    assert ei.value.exit_code == 3
    assert outbox.inflight(iso.cfg, name) == []  # closed as refused: no replay, no blocked head


def test_obx_39_a_retry_supersedes_its_stranded_never_typed_twin_only(iso):
    """#1187: a send killed on the lock left an `open` row; the NEW-key retry (same sender, same
    payload) must not replay it AND type its own copy. Only that exact twin is closed (rc 2,
    nothing typed); an `entered` row, another sender, another text and a parked row stay."""
    name = iso.name("twin")
    twin = strand(iso, name, "a", "deploy now")
    entered = strand(iso, name, "a", "deploy now", entered=True)
    other_text = strand(iso, name, "a", "something else")
    other_from = strand(iso, name, "b", "deploy now")
    parked = strand(iso, name, "a", "deploy now")
    outbox.park(iso.cfg, name, parked)
    mine = outbox.open_row(
        iso.cfg, name, sender="a", text="deploy now", pane_text="[from a] deploy now"
    )
    assert outbox.supersede_retried(iso.cfg, name, mine) == [twin]
    left = {r["id"] for r in outbox.inflight(iso.cfg, name)}
    assert left == {mine, entered, other_text, other_from, parked}
    assert outbox.supersede_retried(iso.cfg, name, mine) == []  # idempotent
    outbox.close(iso.cfg, name, mine, "confirmed")
    assert outbox.supersede_retried(iso.cfg, name, mine) == []  # no own row: nothing to match
