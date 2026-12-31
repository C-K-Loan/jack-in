"""VFY section — content-based send verification (TEST_SPEC §34; #15 commit-1).

THE DEFECT: `user_line_count` counted every record with type=="user", but those
are dominated by tool_result blocks the target writes while it works — measured
2012 of 2656 on one live session. So the counter tracked the TARGET'S OWN
ACTIVITY rather than our delivery, and the same code produced BOTH failure
directions within one hour of live traffic: a false POSITIVE (rc0 "turn
confirmed" for a message still sitting in the queue) and a false NEGATIVE (rc5
for a message that had in fact been delivered exactly once).

THE FIX: verify on CONTENT. Our exact payload in a real user MESSAGE record
means it ran; an `enqueue` record means the target holds it; a PROVEN-TERMINAL
`remove` means it was discarded and a re-send is not only safe but required
(live counts: 209 removes against 120 dequeues). The EAO invariant refines from
"Enter fires at most once" to "at most one USER TURN results".
"""

import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import types

import pytest
from conftest import wait_for
from test_eao import _copies
from test_hty import send, spawn_ready

pytestmark = pytest.mark.integration

RC_OK, RC_NOT_DELIVERED, RC_HELD = 0, 3, 8

FAST = {
    "CCT_SEND_SETTLE_TIMEOUT": "5",
    "CCT_SEND_TOTAL_TIMEOUT": "8",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_MAX_ATTEMPTS": "3",
}


def _spawn(iso, suffix, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", env=env or None, check=0)
    return name, iso.read_mapping(name)["uuid"]


def _turns(iso, uuid, payload):
    """How many real user MESSAGE records carry the payload (the ground truth)."""
    from cct.transcripts import _record_text

    p = iso.transcript_path(iso.agent_root, uuid)
    if not os.path.exists(p):
        return 0
    n = 0
    for line in open(p):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") == "user" and payload in _record_text(rec):
            n += 1
    return n


def _turn_completed(iso, uuid, payload):
    """True once an ASSISTANT record FOLLOWS the user record carrying `payload`.

    The dummy appends one when its turn ends ("long turn done"), so this is the TRANSCRIPT'S OWN
    STATEMENT that the turn is over -- content, not a clock, which is the principle this whole
    section rests on. Three cheaper-looking conditions were rejected because each is a NO-OP here,
    and a condition that is always true is worse than the sleep it replaces:

      * `iso.wait_ready(name)` -- `pane_text` captures 200 lines of SCROLLBACK, so the prompt
        marker printed
        before the turn is still on screen during it; it returns immediately.
      * `iso.pane_snapshot(name)` -- it returns when two consecutive captures are IDENTICAL, and
        this test does not set DUMMY_TOOL_NOISE, so the dummy writes NOTHING during its busy loop:
        the pane is static MID-turn and the snapshot returns early.
      * counting "long turn done" in the pane -- the spawn's own busy turn already printed one.

    No exists-check and no JSON guard, matching `_queue_ops` in test_rev.py and for its reason: by
    the time this runs the resend has produced a user record, so those branches never execute and
    would be dead defence in a HELPER -- which the coverage gate correctly refuses. If either
    assumption breaks, failing loudly beats returning a quiet False that reads as "not yet".
    """
    from cct.transcripts import _record_text

    seen = False
    for line in open(iso.transcript_path(iso.agent_root, uuid)):
        rec = json.loads(line)
        if rec.get("type") == "user" and payload in _record_text(rec):
            seen = True
        elif seen and rec.get("type") == "assistant":
            return True
    return False


def _bus(iso):
    return [json.loads(ln) for ln in iso.bus_lines()]


# ── the false POSITIVE: a count grows on the target's own work ──────────────
def test_vfy_01_tool_results_never_confirm_our_delivery(iso):
    """A user record is not a message: tool_result blocks must not confirm.

    This is the false-positive that reported rc0 while the message sat queued —
    the target's own tool traffic moved the counter. FIX-REVERT: verify on
    user_line_count again -> the tool_result records confirm a delivery that
    never happened -> RED.
    """
    from cct.transcripts import payload_ran, user_line_count

    p = iso.transcript_path(iso.agent_root, "44444444-4444-4444-8444-444444444444")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open(p, "w", encoding="utf-8") as fh:
        for _ in range(20):  # the target working: 20 tool results, zero messages
            fh.write(
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": now,
                        "message": {"content": [{"type": "tool_result", "content": "ok"}]},
                    }
                )
                + "\n"
            )
    assert user_line_count(p) == 20  # the OLD signal says "20 turns happened"
    assert payload_ran(p, "our payload", 0) is False  # the NEW signal tells the truth


def test_vfy_02_recurring_text_cannot_confirm_a_different_message(iso):
    """Boilerplate repeats verbatim, so matching is scoped by time.

    Heartbeats and standard ACKs are byte-identical across sends; an unscoped
    match would let somebody else's earlier copy confirm ours.
    """
    from cct.transcripts import payload_ran

    p = iso.transcript_path(iso.agent_root, "55555555-5555-4555-8555-555555555555")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {"type": "user", "timestamp": old, "message": {"content": "[heartbeat] ping"}}
            )
            + "\n"
        )
    assert payload_ran(p, "[heartbeat] ping", 0) is True  # unscoped: matches the old copy
    assert payload_ran(p, "[heartbeat] ping", time.time() - 60) is False  # scoped: not ours


# ── the four outcomes, end to end ──────────────────────────────────────────
def test_vfy_03_confirmed_is_our_text_in_a_real_message(iso):
    name, uuid = _spawn(iso, "vfyok")
    iso.wait_ready(name)
    r = iso.run("send", name, "verify by content", env=FAST, timeout=40)
    assert r.returncode == RC_OK
    wait_for(lambda: _turns(iso, uuid, "verify by content") == 1, desc="one real turn")
    assert len(_copies(iso, uuid, "verify by content")) == 1  # exactly once


def test_vfy_04_queued_is_reported_from_the_targets_own_record(iso):
    """Mid-turn target that QUEUES: report delivered-queued, not a hedge.

    The old code guessed 'likely queued'; now the target's own enqueue record
    proves it, and the bus says so.
    """
    # the window must outlast the send comfortably (settle+3 verify attempts),
    # or the turn ends mid-send, the queue replays, and the send correctly
    # reports CONFIRMED — a fixture race, not a product behaviour.
    # the window is ended by the test (release file, as test_vfy_05), not by a 30 s clock.
    release = os.path.join(iso.state_dir, "busy-release")
    name, uuid = _spawn(
        iso,
        "vfyq",
        BUSY_SECONDS="120",
        DUMMY_BUSY_RELEASE_FILE=release,
        DUMMY_NARROW_FOOTER="1",
        DUMMY_QUEUE_OPS="1",
    )
    wait_for(lambda: "auto mode on" in iso.pane_text(name), desc="mid-turn pane")
    r = iso.run("send", name, "queued instruction", env=FAST, timeout=40)
    assert r.returncode == RC_OK  # M18: a PROVEN queue verdict is rc 0 (was rc 5)
    assert "DELIVERED-QUEUED" in r.stderr and "DO NOT RETRY" in r.stderr
    # BF-04b: THE LINE MUST NOT PROMISE WHAT AN EXITED PROCESS CANNOT DO. It used to end
    # "cct re-sends automatically when it can prove that" — no boundary, so it reads as a
    # standing guarantee and instructs the operator NOT to check, for a message that may
    # already be gone. The POSITIVE assertions are the property; the negative one is a
    # tripwire for the exact old sentence, because an absent phrase alone would also be
    # satisfied by a REWORDED promise.
    assert "has exited" in r.stderr and "NOTHING re-sends" in r.stderr  # the boundary, named
    assert f"cct peek {name}" in r.stderr  # and the action it leaves the operator
    assert "re-sends automatically when it can prove" not in r.stderr  # the old standing promise
    # AND THE PROHIBITION IS SCOPED TO THE CASE IT IS TRUE IN. Stating the boundary while
    # forbidding the remedy AT that boundary is a second contradiction: "DO NOT RETRY" holds
    # only WHILE the queue holds the payload, and in the after-exit-discard branch this line
    # documents there is nothing to duplicate and re-sending is the only fix. The four
    # assertions above would ALL still pass with the prohibition unconditional, so the
    # conflicting half was the unpinned half -- the same gap as pinning a promise by its
    # absence: a correct boundary is satisfied by a line that still misdirects.
    assert "DO NOT RETRY BLIND" in r.stderr  # scoped, and still the default
    assert "re-sending is correct" in r.stderr  # the remedy, stated where the operator needs it
    recs = [x for x in _bus(iso) if x.get("kind") == "send"]
    assert len(recs) == 1 and recs[0]["status"] == "delivered-queued"
    open(release, "w").close()  # every mid-turn assertion is made: end the turn now
    # and the claim holds: when the turn ends the queue replays it EXACTLY ONCE
    # (nothing was typed twice, and cct did not resend a live queue entry).
    wait_for(
        lambda: _turns(iso, uuid, "queued instruction") == 1,
        timeout=45,
        desc="the queued message runs",
    )
    # SETTLED, NOT SLEPT -- the same defect as in the discard case below, in the same shape:
    # wait for ONE, sleep a constant, assert still ONE. Fixing one and leaving its twin would be
    # a partial fix of a defect CLASS, so both move to the transcript's own end-of-turn record.
    wait_for(
        lambda: _turn_completed(iso, uuid, "queued instruction"),
        timeout=45,
        desc="the replayed turn completes",
    )
    assert _turns(iso, uuid, "queued instruction") == 1
    assert len(_copies(iso, uuid, "queued instruction")) == 1


def test_vfy_05_discarded_queue_entry_is_resent_and_runs_once(iso):
    """A REMOVED entry never runs, so re-sending is correct — and required.

    Live data: 209 removes against 120 dequeues, and four of my own messages
    were discarded unrun in one session. The old advice ('queued, do not
    retry') was simply wrong for that subset.
    FIX-REVERT: resend on a NON-terminal remove -> the original ALSO runs ->
    two turns -> RED (see vfy_06).
    """
    # THE BUSY WINDOW IS ENDED BY THE TEST, NOT BY A CLOCK. It was BUSY_SECONDS="6": on a loaded
    # gate the sender started after the window had closed, the text went in as an ordinary turn
    # ("turn confirmed", no discard) and the assertion below failed. The dummy now stays busy until
    # the release file exists (BUSY_SECONDS is only a cap); we create it once the SECOND discard is
    # on the transcript: that proves the sender saw the first one, said so and re-typed (releasing
    # on the first raced the sender's own read of it), so the next resend lands after the window.
    release = os.path.join(iso.state_dir, "busy-release")
    name, uuid = _spawn(
        iso,
        "vfydrop",
        BUSY_SECONDS="120",
        DUMMY_BUSY_RELEASE_FILE=release,
        DUMMY_NARROW_FOOTER="1",
        DUMMY_QUEUE_OPS="1",
        DUMMY_QUEUE_DROP="1",
    )
    wait_for(lambda: "auto mode on" in iso.pane_text(name), desc="mid-turn pane")

    def release_after_resend_discarded():
        p = iso.transcript_path(iso.agent_root, uuid)
        wait_for(
            lambda: os.path.exists(p) and open(p).read().count('"operation": "remove"') >= 2,
            timeout=90,
            desc="the second discard (the resend was typed)",
        )
        open(release, "w").close()

    releaser = threading.Thread(target=release_after_resend_discarded, daemon=True)
    releaser.start()
    r = iso.run(
        "send",
        name,
        "discarded then resent",
        env={**FAST, "CCT_SEND_TOTAL_TIMEOUT": "30", "CCT_SEND_MAX_ATTEMPTS": "4"},
        timeout=60,
    )
    releaser.join(timeout=5)
    assert not releaser.is_alive(), "the discard never happened: this run tested NOTHING"
    assert "discarded the queued message" in r.stderr  # named the reason
    wait_for(
        lambda: _turns(iso, uuid, "discarded then resent") >= 1, timeout=40, desc="the resend runs"
    )
    # SETTLED, NOT SLEPT. This was `time.sleep(2)`, which made "EXACTLY ONE turn" a claim about a
    # TWO-SECOND WINDOW rather than about the system having settled: it could PASS because a second
    # turn had not happened YET, and FAIL because a stray one was fast. Two-sided-weak, and wrong
    # independently of any flake (cct-rev-lastact, 2026-10-20).
    #
    # THE CONDITION IS STRICTLY WEAKER IN ONE PLACE AND THIS IS WHY IT IS STILL SOUND. "Once the
    # turn is over and the count is still one, it is one" leaves a window of ZERO after turn end,
    # where the sleep left two seconds. That is only safe if NO ACTOR REMAINS that could inject,
    # and in this test none does: the sole injector is `iso.run("send", ...)`, which has already
    # RETURNED above (its stderr is asserted first), and DUMMY_QUEUE_DROP deleted the queue entry
    # so the dummy has nothing left to replay. The zero-width window is rescued by a property of
    # THE TEST, not of the condition -- so a future case that keeps an injector alive past turn
    # end cannot reuse this reasoning, and must say what it waits for instead.
    wait_for(
        lambda: _turn_completed(iso, uuid, "discarded then resent"),
        timeout=40,
        desc="the resent turn completes",
    )
    assert _turns(iso, uuid, "discarded then resent") == 1  # EXACTLY ONE turn overall


def test_vfy_06_terminal_gate_refuses_to_resend_a_live_queue_entry(iso):
    """TOCTOU: a remove followed by a re-enqueue is NOT terminal.

    The queued copy is alive again, so re-typing would double the instruction —
    the terminal gate must refuse. FIX-REVERT: drop the re-read/no-later-op
    check -> this returns True -> the resend doubles -> RED.
    """
    from cct.messaging import _remove_is_terminal

    p = iso.transcript_path(iso.agent_root, "66666666-6666-4666-8666-666666666666")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    body = "contested payload"

    def write(ops):
        with open(p, "w", encoding="utf-8") as fh:
            for i, op in enumerate(ops):
                fh.write(
                    json.dumps(
                        {
                            "type": "queue-operation",
                            "operation": op,
                            "content": body,
                            "timestamp": time.strftime(
                                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + i)
                            ),
                        }
                    )
                    + "\n"
                )

    write(["enqueue", "remove"])
    assert _remove_is_terminal(p, body, 0) is True  # gone for good -> resend is safe
    write(["enqueue", "remove", "enqueue"])  # taken again after the remove
    assert _remove_is_terminal(p, body, 0) is False  # alive -> resending would double
    # and a removal that was actually RUN is likewise not terminal
    write(["enqueue", "remove"])
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "user",
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "message": {"content": body},
                }
            )
            + "\n"
        )
    assert _remove_is_terminal(p, body, 0) is False


def test_vfy_07_fresh_session_transcript_path_is_re_resolved(iso):
    """jf re-resolve: on a fresh session the transcript appears AFTER the send starts.

    Resolved once and cached as None, every content signal above is unreadable
    for the whole send — the fresh-session half of the double-deliver class.
    FIX-REVERT: resolve jf only before the loop -> confirmation is impossible on
    a first send -> the delivered-confirmed arm goes RED.
    """
    name, uuid = _spawn(iso, "vfyfresh")
    iso.wait_ready(name)
    p = iso.transcript_path(iso.agent_root, uuid)
    assert os.path.exists(p), "spawn should have written a transcript to remove"
    os.unlink(p)  # force the fresh-session shape: no transcript at send start
    r = iso.run("send", name, "fresh session delivery", env=FAST, timeout=40)
    assert r.returncode == RC_OK  # confirmed despite the path being absent at t0
    assert _turns(iso, uuid, "fresh session delivery") == 1


def test_vfy_08_reader_edges_degrade_quietly(iso):
    """The transcript readers face files other processes are writing.

    Unreadable file, torn/garbage lines, records with no timestamp or an
    unparseable one, and content shapes that are neither string nor text blocks
    — each must be SKIPPED, never crash a send and never be mistaken for our
    delivery. A verifier that throws on a half-written line would fail sends for
    a reason that has nothing to do with delivery.
    """
    from cct.transcripts import _record_text, payload_ran, queue_events

    missing = os.path.join(iso.state_dir, "no-such.jsonl")
    assert payload_ran(missing, "x", 0) is False  # unreadable -> not delivered
    assert queue_events(missing, "x", 0) == []

    assert _record_text({"message": {"content": 42}}) == ""  # neither str nor blocks
    assert _record_text({}) == ""

    p = os.path.join(iso.state_dir, "edges.jsonl")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open(p, "w", encoding="utf-8") as fh:
        fh.write('{"type": "user" not json at all\n')  # torn line
        fh.write(json.dumps({"type": "assistant", "message": {"content": "payload"}}) + "\n")
        fh.write(json.dumps({"type": "user", "message": {"content": "payload"}}) + "\n")  # no ts
        bad_ts = {"type": "user", "timestamp": "not-a-date", "message": {"content": "payload"}}
        fh.write(json.dumps(bad_ts) + "\n")
        fh.write('{"type": "queue-operation" torn\n')
        fh.write(
            json.dumps(
                {
                    "type": "queue-operation",
                    "operation": "enqueue",
                    "content": "other message",
                    "timestamp": now,
                }
            )
            + "\n"
        )
        fh.write(
            json.dumps({"type": "queue-operation", "operation": "enqueue", "content": "payload"})
            + "\n"
        )  # no timestamp
    assert payload_ran(p, "payload", time.time() - 60) is False  # none of them qualify
    assert payload_ran(p, "payload", 0) is True  # unscoped: the un-stamped user record counts
    assert queue_events(p, "payload", 0) == []  # un-stamped queue op is not usable evidence
    assert queue_events(p, "other message", 0)  # a well-formed one still reads

    # user_line_count faces the same torn-line/unreadable file conditions
    from cct.transcripts import user_line_count

    assert user_line_count(missing) == 0
    assert user_line_count(p) == 2  # the two well-formed user records, torn line skipped

    # a line that MENTIONS "user" but is not a user record must be skipped: the
    # cheap substring pre-filter lets it through, the type check must not.
    p2 = os.path.join(iso.state_dir, "mentions.jsonl")
    now2 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open(p2, "w", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "assistant",
                    "timestamp": now2,
                    "message": {"role": "user", "content": "payload"},
                }
            )
            + "\n"
        )
    assert payload_ran(p2, "payload", 0) is False  # assistant record, not our delivery

    # and this file's own helper edges: no transcript at all, and a torn line
    assert _turns(iso, "77777777-7777-4777-8777-777777777777", "payload") == 0
    torn_uuid = "88888888-8888-4888-8888-888888888888"
    tp = iso.transcript_path(iso.agent_root, torn_uuid)
    os.makedirs(os.path.dirname(tp), exist_ok=True)
    with open(tp, "w", encoding="utf-8") as fh:
        fh.write("{torn\n")
        fh.write(json.dumps({"type": "user", "message": {"content": "payload"}}) + "\n")
    assert _turns(iso, torn_uuid, "payload") == 1


def test_vfy_09_the_targets_own_tool_traffic_never_confirms(iso):
    """END-TO-END false positive: a busy target writing tool_results.

    This is the live failure that started #15 — a send reported rc0 "turn
    confirmed" while its message sat in the queue, because the record COUNT
    grew on the target's own work. With tool noise running, a count-based
    verifier confirms within its first window; the content-based one holds out
    and reports the truth (queued).
    FIX-REVERT: verify on user_line_count -> rc0 "confirmed" while the message
    is provably still queued -> RED.
    """
    name, uuid = _spawn(
        iso,
        "vfynoise",
        BUSY_SECONDS="30",
        DUMMY_NARROW_FOOTER="1",
        DUMMY_QUEUE_OPS="1",
        DUMMY_TOOL_NOISE="1",
    )
    wait_for(lambda: "auto mode on" in iso.pane_text(name), desc="mid-turn pane")
    from cct.transcripts import user_line_count

    p = iso.transcript_path(iso.agent_root, uuid)
    wait_for(lambda: user_line_count(p) >= 2, timeout=20, desc="tool_result noise accumulating")
    r = iso.run("send", name, "must not be confirmed by noise", env=FAST, timeout=40)
    # Queued is rc 0 since M18, but the point stands: noise must not CONFIRM. The proof that
    # nothing of ours ran is the _turns == 0 line below, and the verdict is still the QUEUED one.
    assert r.returncode == RC_OK
    assert "DELIVERED-QUEUED" in r.stderr
    assert user_line_count(p) >= 2  # the counter DID move — on the target's own work
    assert _turns(iso, uuid, "must not be confirmed by noise") == 0  # ours has not run


def test_vfy_12_a_proven_queue_verdict_does_not_burn_the_verify_budget(iso):
    """BUSY-FAST part B (USER: "never block the sender >~10 s").

    A queue event for OUR payload is the target's OWN record that it holds the message, so once
    it lands there is nothing left to learn by polling out the rest of send_verify_timeout. The
    measured cost of doing so was 32 s on a mid-turn target, and the sender was told DO NOT RETRY
    at the end of it — a correct verdict delivered far too late to be useful to a fleet script.

    THE ELAPSED TIME IS THE SUBJECT, so a clock assertion is the instrument rather than a smell
    (direction-of-assertion): the claim IS a latency bound. It is expressed RELATIVE to the
    configured budget — a verify timeout of 20 s with three attempts is a ~60 s worst case, and
    the bound here is 20 s — so the case cannot pass merely because the box was fast.

    The grace is deliberate and bounded: a queued payload that starts running inside it still
    earns CONFIRMED (rc 0), which is the rc it genuinely deserves, and 2 s of grace is not 32 s
    of polling.
    FIX-REVERT: remove the queued_deadline early return -> the send burns the full budget -> RED
    on the elapsed bound (the rc stays 5, which is exactly why the bound is the assertion).
    """
    import time

    slow = {
        "CCT_SEND_SETTLE_TIMEOUT": "5",
        "CCT_SEND_TOTAL_TIMEOUT": "90",
        "CCT_SEND_VERIFY_TIMEOUT": "20",  # the old code would poll this out, three times over
        "CCT_SEND_MAX_ATTEMPTS": "3",
        "CCT_SEND_FAST": "1",  # type into the cooking pane rather than waiting for idle
    }
    name, _uuid = _spawn(
        iso, "vfyfast", BUSY_SECONDS="60", DUMMY_NARROW_FOOTER="1", DUMMY_QUEUE_OPS="1"
    )
    wait_for(lambda: "auto mode on" in iso.pane_text(name), desc="mid-turn pane")

    t0 = time.monotonic()
    r = iso.run("send", name, "queued and quick", env=slow, timeout=120)
    elapsed = time.monotonic() - t0

    assert r.returncode == RC_OK  # rc 0 DELIVERED-QUEUED (M18), the honest verdict
    assert "DELIVERED-QUEUED" in r.stderr
    # review3 #3: the queued send is journaled so a later send can say it was dropped
    watch = os.path.join(iso.env["CCT_DIR"], "queued-watch")
    assert any("queued and quick" in open(os.path.join(watch, f)).read() for f in os.listdir(watch))
    assert elapsed < 20, f"the sender waited {elapsed:.1f}s for a verdict the record already proved"


def test_vfy_15_a_removal_seen_during_the_queued_grace_is_not_reported_as_queued(iso):
    """THE LOST MESSAGE. An armed grace must not outrank what the grace then SEES.

    `_verify_turn` gives a PROVEN-queued payload a short grace (BUSY-FAST: never block the
    sender ~32s) in case the queue entry starts running and upgrades the verdict to CONFIRMED.
    The grace is therefore a POLLING WINDOW -- and on expiry it returned the LITERAL `QUEUED`
    instead of `seen`, throwing away a removal the same loop had already recorded.

    WHY THAT LOSES A MESSAGE RATHER THAN MISREPORTING ONE. `send`'s re-send has exactly one
    trigger (`outcome == REMOVED and _remove_is_terminal(...)`), and the QUEUED arm above it
    BREAKS out of the attempt loop. So a removal converted to QUEUED does not merely print the
    wrong line: it makes the re-send arm UNREACHABLE, `send` returns DELIVERED-QUEUED rc 5, and
    the message is gone while the CLI has told the operator "cct re-sends automatically when it
    can prove that". The budget is irrelevant -- CCT_SEND_MAX_ATTEMPTS=4 or 4000 both break on
    the first QUEUED -- and `_remove_is_terminal` is never consulted, so neither of those is the
    bug. Observed as a vfy-05 "flake" four times (d50a2f0, 9fccfed, b23ea38, and 9fccfed again),
    because the window is only as wide as the gap between the target's two appends: the dummy
    writes enqueue and remove back to back, so cct must catch the file BETWEEN them to arm.

    DETERMINISTIC, not a race: the fake observer's `wait_tick` is the seam. Arming happens on an
    enqueue-only transcript, the removal is appended INSIDE the first tick, and the same tick
    sleeps past the grace -- so the expiry and the removal are ordered by construction and the
    timing cannot drift under load. FIX-REVERT: `return seen` -> `return QUEUED` and this is RED.
    """
    from cct.config import Config
    from cct.messaging import QUEUED, REMOVED, _verify_turn

    body = "payload dropped inside the grace"
    p = iso.transcript_path(iso.agent_root, "77777777-7777-4777-8777-777777777777")
    os.makedirs(os.path.dirname(p), exist_ok=True)

    def write(ops):
        with open(p, "w", encoding="utf-8") as fh:
            for i, (op, reason) in enumerate(ops):
                rec = {
                    "type": "queue-operation",
                    "operation": op,
                    "content": body,
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + i)),
                }
                if reason:
                    rec["reason"] = reason
                fh.write(json.dumps(rec) + "\n")

    class _Tmux:
        def has_session(self, name):
            return True  # _die_if_dead is a no-op; this test is about the verdict only

    class _Obs:
        """Appends `during` on the first tick, then sleeps past the grace."""

        def __init__(self, during):
            self.during, self.ticks = during, 0

        def wait_tick(self):
            self.ticks += 1
            if self.ticks == 1 and self.during is not None:
                write(self.during)
            time.sleep(0.4)  # > CCT_SEND_QUEUED_GRACE, so expiry lands on the NEXT pass

    # grace 0.2 expires inside one tick; verify_timeout 10 keeps the GRACE the thing that
    # ends the loop, so a pass cannot come from the outer deadline instead.
    cfg = Config.from_env(dict(iso.env, CCT_SEND_QUEUED_GRACE="0.2", CCT_SEND_VERIFY_TIMEOUT="10"))
    args = (cfg, types.SimpleNamespace(tmux=_Tmux()), iso.name("vfygrace"))

    # 1. THE DEFECT: armed on enqueue, dropped during the grace -> REMOVED, so send can re-send.
    write([("enqueue", "")])
    obs = _Obs([("enqueue", ""), ("remove", "")])
    assert _verify_turn(*args, obs, p, body, 0.0, None, False)[0] == REMOVED
    assert obs.ticks >= 1  # it really did loop; a 0-tick pass would prove nothing

    # 2. THE CONTRACT THAT MUST NOT MOVE: still held at expiry -> QUEUED (vfy-04's rc 5 path).
    write([("enqueue", "")])
    obs = _Obs(None)  # nothing changes during the grace
    assert _verify_turn(*args, obs, p, body, 0.0, None, False)[0] == QUEUED

    # 3. THE INVERSION GUARD, PRESERVED: an ABSORBED remove is the turn TAKING the payload, not
    # a discard, and re-typing it duplicates a delivered message (field capture 2026-09-02).
    # It must stay QUEUED even though it arrives as a `remove` during the grace.
    write([("enqueue", "")])
    obs = _Obs([("enqueue", ""), ("remove", "absorbed_mid_turn")])
    assert _verify_turn(*args, obs, p, body, 0.0, None, False)[0] == QUEUED

    # 4. NEWEST WINS, and this is the branch that prevents a DUPLICATE rather than a loss: a
    # remove FOLLOWED BY a re-enqueue means the target holds the payload again and will run it,
    # so QUEUED -- returning REMOVED here would re-send something already queued (the TOCTOU
    # shape `_remove_is_terminal` exists for, arriving inside the grace instead of after it).
    # IT IS HERE BECAUSE OF THE FIX, which is cct-rev-lastact's point and the same argument as
    # case 3: before it, expiry returned the literal QUEUED, so the newest-wins computation was
    # INERT on this path and a defect in it could not surface. Returning `seen` makes that
    # computation load-bearing at expiry, so all FOUR of its outcomes need pinning, not the
    # three the fix's own story happened to need. It passes today; the arm is that it cannot
    # stop passing quietly.
    write([("enqueue", "")])
    obs = _Obs([("enqueue", ""), ("remove", ""), ("enqueue", "")])
    assert _verify_turn(*args, obs, p, body, 0.0, None, False)[0] == QUEUED


def test_vfy_15b_queued_grace_counts_from_when_typing_started(iso):
    """M13: a long/multi-line send spent 0.3 s settle + 0.6 s chip wait inside the paste before the
    verify loop even began, and the full 2 s grace was then charged on top (~3 s). The grace now
    runs from the START of the send, with a short floor, so a slow paste does not pay twice."""
    from cct.config import Config
    from cct.messaging import QUEUED, _verify_turn

    body = "slow paste"
    p = iso.transcript_path(iso.agent_root, "88888888-8888-4888-8888-888888888888")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        rec = {"type": "queue-operation", "operation": "enqueue", "content": body}
        rec["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1))
        fh.write(json.dumps(rec) + "\n")

    class _Tmux:
        def has_session(self, name):
            return True

    class _Obs:
        def wait_tick(self):
            time.sleep(0.1)

    cfg = Config.from_env(dict(iso.env, CCT_SEND_QUEUED_GRACE="3", CCT_SEND_VERIFY_TIMEOUT="20"))
    args = (cfg, types.SimpleNamespace(tmux=_Tmux()), iso.name("vfygrace2"))
    since = time.time() - 1.0 - 2.5  # typing began 2.5 s ago: most of the 3 s grace is spent
    t0 = time.monotonic()
    assert _verify_turn(*args, _Obs(), p, body, since, None, False)[0] == QUEUED
    assert time.monotonic() - t0 < 1.5  # floor 0.5 s, not a fresh 3 s


def test_vfy_13_turn_completed_requires_an_assistant_record_after_the_payload(iso):
    """VFY-13 [U] the settled-condition helper is pinned, because the FIX ITSELF IS NOT ARMABLE.

    The defect it replaces was `time.sleep(2)` followed by `assert _turns(...) == 1`: a claim about
    a two-second window rather than about a settled system. That cannot be armed at the test level
    -- reverting the condition to a sleep leaves the test PASSING, which is precisely the defect.
    So the guard moves down a level: arm `_turn_completed` and THIS test fails, which is what makes
    the replacement a pinned property rather than a changed line.

    ORDER IS THE WHOLE CONTENT OF THE CLAIM. An assistant record BEFORE the payload's user record
    is the previous turn's completion -- the spawn's own busy turn always writes one -- so a helper
    that merely looked for "an assistant record exists" would return True before our turn had even
    started, and would be exactly as weak as the sleep while looking like a condition.
    """
    uuid = "77777777-7777-4777-8777-777777777777"
    p = iso.transcript_path(iso.agent_root, uuid)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def write(*recs):
        with open(p, "w", encoding="utf-8") as fh:
            for r in recs:
                fh.write(json.dumps({**r, "timestamp": now}) + "\n")

    done = {"type": "assistant", "message": {"role": "assistant", "content": "long turn done"}}
    said = {"type": "user", "message": {"content": "the payload"}}

    write(said)  # our turn STARTED and has not finished
    assert _turn_completed(iso, uuid, "the payload") is False
    write(said, done)  # ... and now it has
    assert _turn_completed(iso, uuid, "the payload") is True
    write(done, said)  # the PREVIOUS turn's completion must not count as ours
    assert _turn_completed(iso, uuid, "the payload") is False
    write(done)  # a completion with no payload at all is not ours either
    assert _turn_completed(iso, uuid, "the payload") is False

    # THE SHAPE THAT DOMINATES REAL TRANSCRIPTS, and the four cases above never exercised it:
    # 2012 of 2656 records on one live session were type=="user" carrying TOOL_RESULT blocks.
    # Those cases all used string content, so this helper passed on tool noise only because
    # `_record_text` returns empty for tool_result blocks -- a property of a DIFFERENT function,
    # inherited without being asserted. If _record_text ever extracted tool_result text (a
    # plausible debugging change) `seen` would be set by the target's own work and this test would
    # still be green (cct-rev-lastact). So the payload INSIDE a tool_result must not count:
    noise = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": "the payload"}]},
    }
    write(noise, done)
    assert _turn_completed(iso, uuid, "the payload") is False


# ── #129: a message the TARGET'S HARNESS holds is neither delivered nor unconfirmed ──────────
def test_vfy_19_a_held_socket_line_is_reported_held_not_delivered(iso):
    """VFY-19 [I] (#129) a claude running with permissions bypassed HOLDS a cross-session line
    whose sender did not attest a permission mode. The line reaches its harness, never Claude;
    the harness writes a `system`/warning "Held peer message" notice into the transcript and
    paints it in the pane; no queue record, no user record. Before this unit the verify settled
    at rc 5 "delivered-unconfirmed" -- which every caller reads as delivered -- and two fleets'
    acks, nudges and done-pings vanished unnoticed (the field reports in #129).

    Now: rc 8, a message that says who can act (the receiver's human; cct never changes a
    target's setting) and that a re-send is held the same way; ONE socket arrival (no re-send,
    no keystrokes); the bus row says `held-by-inbound-gate` / confirm=held; `cct peek` reads the
    pane's own notice into a HELD INBOUND block, `--json` carries the count, and exits 8 too.
    The delivering control is IPC-05 (the same socket path, rc 0 when nothing holds)."""
    sock_dir = os.path.join(iso.state_dir, "held-ipc")
    os.makedirs(sock_dir, exist_ok=True)
    env = {"CCT_IPC_SOCK_DIR": sock_dir, "DUMMY_IPC_HOLD": "1"}
    name, uuid = spawn_ready(iso, "held", **env)
    r = send(iso, name, "held hello", env=env)
    assert r.returncode == RC_HELD, (r.returncode, r.stderr)
    err = r.stderr
    assert f"HELD by '{name}'" in err and "Claude has NOT seen it" in err
    assert "re-send is held the same way" in err and f"cct peek {name}" in err
    assert "status=held-by-inbound-gate" in err and "NOT a delivery record" in err
    assert "DO NOT RETRY" not in err  # the rc 5 text; its advice does not apply here
    got = [x for x in iso.dummy_received(uuid) if "held hello" in x["text"]]
    assert len(got) == 1 and got[0].get("via") == "ipc"  # ONE socket arrival: no re-send, no keys
    assert _turns(iso, uuid, "held hello") == 0  # Claude never saw it
    p = iso.transcript_path(iso.agent_root, uuid)
    notices = [json.loads(ln) for ln in open(p) if "Held peer message" in ln]
    assert notices and notices[-1]["type"] == "system" and notices[-1]["level"] == "warning"
    rows = [json.loads(ln) for ln in iso.bus_lines() if '"kind": "send"' in ln]
    row = [x for x in rows if x["text"] == "held hello"][-1]
    assert (row["status"], row["confirm"], row["target_state"]) == (
        "held-by-inbound-gate",
        "held",
        "ipc",
    )
    # peek SEES the hold from the pane's own notice: a distinct rc and a block naming the remedy
    pk = iso.run("peek", name)
    assert pk.returncode == RC_HELD and "HELD INBOUND" in pk.stdout, pk.stdout
    assert "1 hold notice(s) on screen, 1 held per the newest" in pk.stdout
    assert "never changes a target" in pk.stdout
    js = iso.run("peek", name, "--json")
    assert js.returncode == RC_HELD and json.loads(js.stdout)["held"] == 1
    # a SECOND send is held too (the harness's count climbs): the rc says so again, no storm
    r2 = send(iso, name, "held again", env=env)
    assert r2.returncode == RC_HELD, r2.stderr
    assert json.loads(iso.run("peek", name, "--json").stdout)["held"] == 2
    assert len([x for x in iso.dummy_received(uuid) if "held again" in x["text"]]) == 1


def test_vfy_20_the_hold_notice_reader_matches_the_real_harness_shapes(tmp_path):
    """VFY-20 [U] (#129) `transcripts.held_events` against THREE hold notices
    (test/fixtures/held-inbound-real.jsonl: made-up text in the record shape of claude 2.1.3xx)
    plus synthetic edges. The two preview shapes the harness has written are
    both in the file -- the truncation marker OUTSIDE the quotes (`«…» …[49 lines…]`) and INSIDE
    (`«… …[39 lines…]»`) -- and a notice is OURS only when its preview BEGINS the payload."""
    from cct import transcripts
    from cct.transcripts import _held_preview

    fx = os.path.join(os.path.dirname(__file__), "fixtures", "held-inbound-real.jsonl")
    recs = [json.loads(ln) for ln in open(fx) if ln.strip()]
    assert len(recs) == 3 and all(r["type"] == "system" and r["level"] == "warning" for r in recs)
    assert sum("…[" in r["content"].split("»")[0] for r in recs) == 2  # INSIDE the quotes, twice
    assert sum("» …[" in r["content"] for r in recs) == 1  # OUTSIDE, once
    jf = str(tmp_path / "t.jsonl")
    shutil.copy(fx, jf)
    sample = (
        "Sample note three: the made-up numbers went up, please draw a small chart of the last ten "
        "rows.\nsecond line the preview never showed"
    )
    ev = transcripts.held_events(jf, sample)
    assert len(ev) == 1
    assert ev[0][1].startswith("The sending session's permission mode class doesn't match")
    inside = (
        "Sample report one: the made-up suite ran in a scratch folder. Every check was green.\nmore"
    )
    assert len(transcripts.held_events(jf, inside)) == 1  # marker INSIDE the quotes
    assert transcripts.held_events(jf, "unrelated payload") == []
    assert transcripts.held_events(jf, "the made-up numbers went up") == []  # contains != begins
    assert transcripts.held_events(jf, sample, since=time.time()) == []  # older than our window
    assert len(transcripts.held_events(jf, sample.replace(" ", "  ", 3))) == 1  # wrap-tolerant
    # synthetic edges: nothing below is ours by the strict reading ...
    edge = str(tmp_path / "edge.jsonl")
    ts = "2026-11-09T04:00:00.000Z"
    bare = (
        "Held peer message — from an unidentified session [verified pid 7] — not delivered to "
        "Claude (1 held). The sender did not attest its permission mode and this session "
        "bypasses prompts."
    )
    quoted = "Held peer message — from x; preview: «edge» — not delivered to Claude (1 held). r"
    with open(edge, "w") as fh:
        fh.write(json.dumps({"type": "system", "content": bare, "timestamp": ts}) + "\n")
        fh.write(json.dumps({"type": "user", "content": quoted, "timestamp": ts}) + "\n")
        fh.write(json.dumps({"type": "system", "content": [quoted], "timestamp": ts}) + "\n")
        fh.write(json.dumps({"type": "system", "content": quoted}) + "\n")  # no timestamp
        fh.write(json.dumps({"type": "system", "content": "Quote: " + quoted, "timestamp": ts}))
        fh.write("\n{not json but Held peer message\n")
    assert transcripts.held_events(edge, "edge") == []
    # ... except the preview-less notice, which a SOCKET sender may claim (keystrokes are never
    # gated, so for a typed payload the same notice cannot be about us)
    ev = transcripts.held_events(edge, "edge", unscoped=True)
    assert len(ev) == 1 and ev[0][1].startswith("The sender did not attest")
    assert transcripts.held_events(str(tmp_path / "missing.jsonl"), "x") == []
    # a notice without the "(N held). " joint carries no reason
    plain = str(tmp_path / "plain.jsonl")
    with open(plain, "w") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "system",
                    "content": "Held peer message — from x; preview: «edge» — not delivered",
                    "timestamp": ts,
                }
            )
            + "\n"
        )
    assert transcripts.held_events(plain, "edge rest") == [(transcripts._iso_epoch(ts), "")]
    # the preview cutter on its own
    assert _held_preview("preview: «abc…» tail") == "abc"
    assert _held_preview("preview: «a b …[3 lines, 9 chars] more» x") == "a b"
    assert _held_preview("preview: «» nothing") is None
    assert _held_preview("no quotes at all") is None


def test_vfy_21_peek_names_a_hold_from_the_panes_own_notice(iso):
    """VFY-21 [U] (#129) `cct peek` reads the harness's notice out of the pane -- WRAPPED at the
    pane width, as tmux renders it -- and answers with a HELD INBOUND block, `held` in --json
    and rc 8; a pane that merely QUOTES the words (a grep, a review of this very issue) is not
    holding anything and stays rc 0; and the capture reaches deeper than the lines shown, so a
    notice that scrolled above them is still seen."""
    import io

    from cct import peek

    notice = (
        "⚠ Held peer message — from an unidentified session [verified pid 4242]; preview: "
        "«hi» — not delivered to Claude (2 held). The sender did not attest its permission mode "
        'and this session bypasses prompts. Review it below, or set "crossSessionInbound" to '
        '"accept".'
    )
    seen = []

    class _Tmux:
        def __init__(self, pane):
            self.pane = pane

        def has_session(self, target):
            return True

        def capture_pane(self, target, scrollback=None):
            seen.append(scrollback)
            return self.pane

        def window_activity(self, target):
            return None

    class _World:
        def __init__(self, pane):
            self.tmux = _Tmux(pane)

    wrapped = "\n".join(textwrap.wrap(notice, 60)) + "\n" + "\n".join(["output"] * 20) + "\n❯\n"
    buf = io.StringIO()
    assert peek.peek(iso.cfg, _World(wrapped), iso.name("held"), out=buf) == RC_HELD
    out = buf.getvalue()
    assert "HELD INBOUND" in out and "1 hold notice(s) on screen, 2 held per the newest" in out
    assert "cct send reports rc 8" in out and seen[0] >= peek.HELD_SCAN_LINES
    # #146 adds a separate CURRENT-screen capture: modal health must not read scrollback.
    assert seen[-1] is None
    buf = io.StringIO()
    assert peek.peek(iso.cfg, _World(wrapped), iso.name("held"), as_json=True, out=buf) == RC_HELD
    assert json.loads(buf.getvalue())["held"] == 2
    quoting = "grep Held peer message — from a review of #129, not a hold\n❯\n"
    buf = io.StringIO()
    assert peek.peek(iso.cfg, _World(quoting), iso.name("quote"), out=buf) == 0
    assert "HELD INBOUND" not in buf.getvalue()
    buf = io.StringIO()
    assert peek.peek(iso.cfg, _World(quoting), iso.name("quote"), as_json=True, out=buf) == 0
    assert json.loads(buf.getvalue())["held"] == 0
    assert peek.held_markers("") == (0, 0)
    two = notice + "\n" + notice.replace("(2 held)", "(3 held)")
    assert peek.held_markers(two) == (2, 3)


def test_vfy_22_the_bus_rate_metric_counts_a_held_row_as_undelivered(iso):
    """VFY-22 [U] (#129) `bus_unconfirmed_rate.py` gives `held-by-inbound-gate` its own bucket
    and subtracts it from `confirmed` -- the INB-26 law for a new status: a row that means
    "never reached Claude" must not land in the delivered remainder."""
    os.makedirs(iso.cct_dir, exist_ok=True)
    bus = os.path.join(iso.cct_dir, "synthetic-bus.jsonl")
    base = {"ts": "t", "from": "a", "to": "b", "project": "p", "priority": "normal", "kind": "send"}
    with open(bus, "w", encoding="utf-8") as fh:
        for st in (None, "held-by-inbound-gate", "held-by-inbound-gate", "delivered-queued"):
            row = dict(base, text="x")
            if st:
                row["status"] = st
            fh.write(json.dumps(row) + "\n")
    env = {**iso.env, "CCT_BUS": bus}
    out = subprocess.run(
        [sys.executable, "_scripts/bus_unconfirmed_rate.py"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert f"{'held':<11} {2:5} = {50.0:5.1f}%" in out.stdout, out.stdout
    assert f"{'confirmed':<11} {1:5} = {25.0:5.1f}%" in out.stdout, out.stdout  # not 3
    js = subprocess.run(
        [sys.executable, "_scripts/bus_unconfirmed_rate.py", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert json.loads(js.stdout)["buckets"]["held"]["n"] == 2


def test_vfy_23_a_queued_paste_chip_is_read_through_claudes_wrapper(tmp_path):
    """A LONG send to a BUSY pane: claude queues it wrapped in `<pasted_content id=…>`.

    Shapes copied from a real claude 2.1.325 transcript (2026-11-14, a 60-line send into a pane
    that was running `sleep 20`): the enqueue and its `absorbed_mid_turn` remove both carry
    `<pasted_content id="f56c">\\n<payload>\\n</pasted_content id="f56c">`, and a draft that was
    in the box rides AFTER the wrapper. `queue_events` matched content by equality, so neither
    record was ever ours: `cct send` waited 28-30 s and said rc 5 for a message that queued and
    ran. The body must still be EXACT, or a short payload claims someone else's queued text.
    """
    from cct.transcripts import queue_events

    payload = "[from peer] # report\n- line 0: alpha bravo\n- line 1: charlie delta"
    wrapped = f'<pasted_content id="f56c">\n{payload}\n</pasted_content id="f56c">'
    jf = str(tmp_path / "t.jsonl")
    clock = iter(range(100))

    def op(operation: str, content: object, **extra: str) -> str:
        ts = f"2026-11-14T06:11:{next(clock):02d}.000Z"  # one record per second, in file order
        rec = {"type": "queue-operation", "operation": operation, "timestamp": ts, **extra}
        return json.dumps({**rec, "content": content}) + "\n"

    with open(jf, "w", encoding="utf-8") as fh:
        fh.write(op("enqueue", wrapped))
        fh.write(op("remove", wrapped, reason="absorbed_mid_turn"))
        fh.write(op("enqueue", wrapped + "\n\nd"))  # a human draft merged behind the chip
        fh.write(op("enqueue", 7))  # not text at all
        # NOT ours: a longer body that merely CONTAINS the payload, and a torn wrapper
        fh.write(op("enqueue", wrapped.replace("alpha bravo", "alpha bravo EXTRA")))
        fh.write(op("enqueue", f'<pasted_content id="aa">\n{payload}\n</pasted_content id="bb">'))
    evs = queue_events(jf, payload, 0)
    assert [(e[1], e[2]) for e in evs] == [
        ("enqueue", ""),
        ("remove", "absorbed_mid_turn"),
        ("enqueue", ""),
    ]
    # a trailing newline on either side is the file's, not the message's
    assert len(queue_events(jf, payload + "\n", 0)) == 3
    # exactness survives: one line of the body is not the body
    assert queue_events(jf, "- line 0: alpha bravo", 0) == []
    assert queue_events(jf, "[from peer] # report", 0) == []


def test_vfy_24_a_delivered_message_is_not_rc5_for_its_trimmed_or_absorbed_record(tmp_path):
    """USER 2026-11-26: ~half of the dash sends said rc 5 on messages that ran.

    Measured on the dash send log (57 reconciled rc 5 rows): the transcript text was ONE
    CHARACTER shorter than the text as typed in 20 of them (claude records a prompt trimmed, a
    dash message ends in a newline/space), and 66 of 228 landed as a `queued_command` attachment
    (the record of a message the target took mid-turn), never as a `user` record. The reader
    matched untrimmed text in user records only, so both read as "nothing proves a turn started".
    Shapes copied from a real claude 2.1.x transcript (delta-bench-manager, 2026-11-26).
    """
    from cct.transcripts import payload_ran, queue_events

    typed = "[from user@host-a via iphone] where is the bench report\n"
    jf = str(tmp_path / "t.jsonl")

    def user(text: object, ts: str) -> str:
        return json.dumps({"type": "user", "timestamp": ts, "message": {"content": text}}) + "\n"

    def attach(prompt: str, ts: str, kind: str = "queued_command") -> str:
        att = {"type": kind, "prompt": prompt}
        return json.dumps({"type": "attachment", "timestamp": ts, "attachment": att}) + "\n"

    ts = "2026-11-26T18:02:50.000Z"
    since = 1795716160.0  # 2026-11-26T18:02:40Z
    with open(jf, "w", encoding="utf-8") as fh:
        fh.write(user(typed.strip(), ts))  # trimmed by the engine
    assert payload_ran(jf, typed, since) is True
    assert payload_ran(jf, typed.strip(), since) is True
    # still exact in the middle: a different tail is not ours, and a stale record is not ours
    assert payload_ran(jf, typed.strip() + " and more", since) is False
    assert payload_ran(jf, typed, 1795716200.0) is False

    absorbed = str(tmp_path / "a.jsonl")
    with open(absorbed, "w", encoding="utf-8") as fh:
        fh.write(attach("something else entirely", ts))
        fh.write(attach(typed, ts, kind="hook_success"))  # an attachment that is not a message
        # a record that NAMES queued_command (so it is read) but is no message: type is another
        # kind, or the prompt is not a string; neither may count as ran
        att = {"type": "queued_command_result", "prompt": typed}
        fh.write(json.dumps({"type": "attachment", "timestamp": ts, "attachment": att}) + "\n")
        att = {"type": "queued_command", "prompt": ["not", "text"]}
        fh.write(json.dumps({"type": "attachment", "timestamp": ts, "attachment": att}) + "\n")
        fh.write(json.dumps({"type": "attachment", "timestamp": ts, "attachment": "x"}) + "\n")
        # read (it names queued_command) but not a dict attachment / not an attachment at all
        fh.write(json.dumps({"type": "attachment", "timestamp": ts, "attachment": typed}) + "\n")
        other = {"type": "assistant", "timestamp": ts, "text": "queued_command"}
        fh.write(json.dumps(other) + "\n")
    assert payload_ran(absorbed, typed, since) is False
    with open(absorbed, "a", encoding="utf-8") as fh:
        fh.write(attach(typed.strip(), ts))  # the message the target took mid-turn
    assert payload_ran(absorbed, typed, since) is True

    queued = str(tmp_path / "q.jsonl")
    rec = {"type": "queue-operation", "operation": "enqueue", "timestamp": ts}
    with open(queued, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({**rec, "content": typed.strip()}) + "\n")
    assert len(queue_events(queued, typed, since)) == 1  # the queue record is trimmed too


def test_vfy_05b_a_discard_on_the_last_attempt_says_so_plainly_in_the_rc5_text(iso):
    """B2 (rc stays 5, see test_rev_05): when the LAST attempt ends on a proven discard the
    text must not read "typed, unconfirmed, DO NOT RETRY": nothing was delivered and re-sending
    once is safe, and an agent reading the old text dropped the message."""
    name, uuid = _spawn(
        iso,
        "vfylast",
        BUSY_SECONDS="30",  # the turn must still be running whenever a loaded gate gets to send
        DUMMY_NARROW_FOOTER="1",
        DUMMY_QUEUE_OPS="1",
        DUMMY_QUEUE_DROP="1",
    )
    wait_for(lambda: "auto mode on" in iso.pane_text(name), desc="mid-turn pane")
    r = iso.run(
        "send",
        name,
        "discarded on the last attempt",
        env={**FAST, "CCT_SEND_MAX_ATTEMPTS": "1"},
        timeout=60,
    )
    assert r.returncode == 5, (r.returncode, r.stderr)
    assert "PROVEN DISCARDED" in r.stderr and "re-sending ONCE is safe" in r.stderr
    assert "DO NOT RETRY" not in r.stderr
    assert _turns(iso, uuid, "discarded on the last attempt") == 0  # it really never ran
