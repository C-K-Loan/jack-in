"""REV section — REVIVE-WAIT: never type into a pane we just created (TEST_SPEC §46).

A send to a dormant target auto-resumes it and then types. Two independent defects made that
lossy, and the field symptom (rc5, message gone) is the same for both:

* an auto-compaction does not always paint the interrupt hint, so `classify` read a compacting
  pane as IDLE and the existing waits-idle passed it straight through — a CLASSIFIER gap, not a
  missing wait. Since titler-guard, `classify() == "idle"` is the SINGLE gate on every injection
  this fleet makes, so a compacting pane reading idle pierces the whole allowlist.
* fast mode and `--high` skip the wait entirely on the bargain "inject over busy/booting,
  verified after" — a bargain that cannot hold for a pane created moments ago, because there is
  nothing to have verified.
"""

import pytest
from conftest import wait_for
from test_snd import FAST_ENV, arrivals, bus_sends, send

from cct.engines import classify


def _queue_ops(iso, uuid, payload):
    """Queue-operation records whose content CONTAINS the payload.

    Not `transcripts.queue_events`, which matches content EXACTLY: cct types
    "[from <sender>] <msg>", so an exact match on the bare message finds nothing and a
    count assertion would read zero injections as success — the absence-shaped trap again.

    No exists-check and no JSON try/except: by the time this is called the send has run and
    the transcript is well-formed, so those branches never execute and would be dead defence
    in a HELPER — which the coverage gate correctly refused. If either assumption breaks the
    test should fail loudly rather than return a quiet empty list.
    """
    import json

    with open(iso.transcript_path(iso.agent_root, uuid), errors="ignore") as fh:
        recs = [json.loads(ln) for ln in fh if '"queue-operation"' in ln]
    return [
        (r.get("timestamp"), r.get("operation"), r.get("reason") or "")
        for r in recs
        if r.get("type") == "queue-operation" and payload in (r.get("content") or "")
    ]


def _spawn_busy_absorber(iso, suffix):
    """A target that QUEUES then ABSORBS each injection into its running turn."""
    name = iso.name(suffix)
    iso.run(
        name,
        "--detach",
        "--new",
        env={
            "BUSY_SECONDS": "600",  # never ends inside the test, however loaded the host is
            "DUMMY_NARROW_FOOTER": "1",
            "DUMMY_QUEUE_OPS": "1",
            "DUMMY_QUEUE_ABSORB": "1",
        },
        check=0,
    )
    wait_for(lambda: "auto mode on" in iso.pane_text(name), desc="mid-turn pane")
    return name, iso.read_mapping(name)["uuid"]


def _spawn_busy_dropper(iso, suffix):
    """A target that QUEUES then DROPS every injection for longer than the send's attempts."""
    name = iso.name(suffix)
    # NARROW_FOOTER is what lets `_settle` return: the pane reads idle while the dummy is
    # mid-turn, which is the exact shape a queued-then-dropped send needs. Without it the
    # pane reads cooking, settle never returns, and the stall watchdog raises rc3 BEFORE any
    # keystroke — a correct rc3, and a test that would prove nothing about this fix.
    iso.run(
        name,
        "--detach",
        "--new",
        env={
            "BUSY_SECONDS": "600",  # never ends inside the test, however loaded the host is
            "DUMMY_NARROW_FOOTER": "1",
            "DUMMY_QUEUE_OPS": "1",
            "DUMMY_QUEUE_DROP": "1",
        },
        check=0,
    )
    wait_for(lambda: "auto mode on" in iso.pane_text(name), desc="mid-turn pane")
    return name, iso.read_mapping(name)["uuid"]


pytestmark = pytest.mark.integration


def test_rev_01_a_compacting_row_is_busy_not_idle():
    """The classifier gap, at the unit level. Measured on 2.1.258: the compaction status line
    has no interrupt hint, so it used to read IDLE and invite keystrokes."""
    assert classify("claude", " ✳ Compacting conversation…") == "cooking"
    assert classify("claude", " ✳ Compacting conversation… (esc to interrupt)") == "cooking"


def test_rev_01b_prose_about_compaction_is_not_a_busy_state():
    """POSITIVE CONTROL and the AR2 lesson applied here: the marker is matched PER ROW, the way
    the ladder scans. A transcript quoting the phrase, or this source open in an editor, must
    not make a live session read busy — the bottom-most row decides."""
    assert classify("claude", " we should discuss compacting conversation history\n ❯ ") == "idle"
    assert classify("claude", " ❯ ") == "idle"


def test_rev_02_a_compacting_resume_is_waited_out_and_delivered_once(iso):
    """The reported bug, end to end: the resume auto-compacts across the send window.

    The dummy DRAINS AND DISCARDS stdin while compacting, exactly as the real TUI swallows it —
    a tty would otherwise buffer early keystrokes and hand them over afterwards, so a fixture
    that merely ignored input would deliver late and pass with the bug present.
    """
    repo = iso.repo("rev-compact")
    uuid, _ = iso.seed_transcript(repo)
    name = iso.name("compactor")
    iso.write_mapping(name, uuid=uuid, cwd=repo)
    r = send(
        iso,
        name,
        "survive the compaction",
        env={
            "COMPACT_SECONDS": "3",
            "CCT_SEND_SETTLE_TIMEOUT": "12",
            "CCT_SEND_TOTAL_TIMEOUT": "20",
        },
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    wait_for(
        lambda: len(arrivals(iso, uuid, "survive the compaction")) == 1,
        desc="delivered after the compaction",
    )
    assert len(bus_sends(iso)) == 1  # EXACTLY once — not swallowed, not retyped


def test_rev_03_fast_mode_cannot_skip_the_post_resume_wait(iso):
    """The second defect. `--high` and CCT_SEND_FAST skip the wait on the bargain 'inject over
    busy, verified after'; a pane we created moments ago has nothing to have verified, so the
    exemption must not apply to a revive."""
    repo = iso.repo("rev-fast")
    uuid, _ = iso.seed_transcript(repo)
    name = iso.name("fastrevive")
    iso.write_mapping(name, uuid=uuid, cwd=repo)
    r = send(
        iso,
        name,
        "fast but still waited",
        env={
            **FAST_ENV,
            "CCT_SEND_FAST": "1",
            "CCT_PTY_DEFAULT": "off",
            "COMPACT_SECONDS": "3",
            "CCT_SEND_SETTLE_TIMEOUT": "12",
            "CCT_SEND_TOTAL_TIMEOUT": "20",
        },
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    wait_for(
        lambda: len(arrivals(iso, uuid, "fast but still waited")) == 1,
        desc="fast-mode revive still waited",
    )
    assert len(bus_sends(iso)) == 1


def test_rev_04_a_live_target_compacting_is_also_waited_out(iso):
    """PATH vs PAINT, answered by the unit rather than assumed (architect §7).

    rev_02/03 cover the REVIVE path; this is the LIVE path with the same pane text — the
    session already exists, nothing is resumed, so only the classifier decides. Spawned
    compacting and sent to WITHOUT waiting for ready, which is the shape the field hit.
    """
    name = iso.name("livecompact")
    iso.run(name, "--detach", "--new", env={"COMPACT_SECONDS": "4"}, check=0)
    wait_for(lambda: name in iso.live_sessions(), desc="session live")
    uuid = iso.read_mapping(name)["uuid"]
    r = send(
        iso,
        name,
        "live and compacting",
        env={"CCT_SEND_SETTLE_TIMEOUT": "12", "CCT_SEND_TOTAL_TIMEOUT": "20"},
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    wait_for(
        lambda: len(arrivals(iso, uuid, "live and compacting")) == 1,
        desc="delivered after the compaction, live path",
    )


def test_rev_05_rc3_is_impossible_once_anything_was_typed(iso):
    """RC3-BUT-DELIVERED, dead. The terminal-removal path RESETS `entered` so the next attempt
    may re-type, and that reset erased the only memory that keystrokes ever went in. Three
    proven-terminal removals therefore produced three queue-ops behind ONE rc3 'NOT delivered'
    — and a contract-correct outer retry then added a fourth, because rc3 says nothing was
    sent.

    Here every attempt is queued-then-dropped for longer than the attempts last, so nothing is
    ever confirmed. rc3 would be a LIE that instructs a retry; rc5 is the honest 'in flight,
    unproven', and its own text already says verify-then-resend-ONCE.
    """
    name, uuid = _spawn_busy_dropper(iso, "rc3dead")
    r = send(
        iso,
        name,
        "typed but never confirmed",
        env={
            # The outcome is fixed by the ATTEMPT COUNT, never by the clock: this send takes 8 s
            # alone and 35 s under coverage, so a total of 8 s let a loaded gate run out of time
            # BEFORE the second attempt (3 gate failures on 2026-12-08). The limits are only a
            # backstop now, far above the slowest run measured.
            "CCT_SEND_MAX_ATTEMPTS": "2",
            "CCT_SEND_SETTLE_TIMEOUT": "90",
            "CCT_SEND_TOTAL_TIMEOUT": "150",
            "CCT_SEND_VERIFY_TIMEOUT": "0.5",
        },
        timeout=200,
    )
    assert r.returncode != 3, f"rc3 after keystrokes went in — the lie is back: {r.stderr}"
    assert r.returncode == 5, f"expected rc5 DELIVERED-UNCONFIRMED, got {r.returncode}: {r.stderr}"


def test_rev_06_an_absorbed_removal_is_a_delivery_not_a_discard(iso):
    """REASON-AWARE REMOVAL. `reason=absorbed_mid_turn` means the RUNNING TURN CONSUMED the
    payload — terminal SUCCESS. Reading it as a discard is precisely inverted, and it is what
    made a send re-type a message the target already had.

    Field capture (batch-run-manager, 2026-09-02): enqueue 02:28:49, remove/absorbed
    02:28:53, enqueue 02:29:01, remove/absorbed 02:29:09 — TWO injections of an
    already-delivered payload, each one a duplicate the model actually saw.

    The assertion is the INJECTION COUNT, because that is what the operator pays for. rc alone
    would not discriminate: an absorbed payload and a re-typed one can both end unconfirmed.
    """
    name, uuid = _spawn_busy_absorber(iso, "absorbed")
    r = send(
        iso,
        name,
        "absorbed not discarded",
        env={
            "CCT_SEND_MAX_ATTEMPTS": "3",
            "CCT_SEND_SETTLE_TIMEOUT": "4",
            "CCT_SEND_TOTAL_TIMEOUT": "10",
            "CCT_SEND_VERIFY_TIMEOUT": "2",
        },
        timeout=60,
    )
    assert r.returncode != 3, f"rc3 after the target absorbed it: {r.stderr}"
    enq = [e for e in _queue_ops(iso, uuid, "absorbed not discarded") if e[1] == "enqueue"]
    assert len(enq) == 1, f"re-typed an ABSORBED payload {len(enq)}x — the duplicate generator"
    # AND THE STATUS, because the count alone does not discriminate either. Reverting the
    # _verify_turn half leaves exactly one injection and still passes the count — while
    # downgrading a PROVEN delivery to DELIVERED-UNCONFIRMED, whose own text invites a resend
    # of a message the target demonstrably consumed. Not a duplicate generator; an invitation
    # to one, and no assertion objected until this line existed.
    assert "DELIVERED-QUEUED" in r.stderr, (
        f"an absorbed payload must report a PROVEN delivery, not unconfirmed: {r.stderr}"
    )


def test_rev_07_the_terminal_gate_classifies_by_reason_at_the_unit(tmp_path):
    """`_remove_is_terminal`'s own contract, pinned directly.

    NOT unreachable — I called it that and was wrong, and the word matters because "unreachable
    defence" has a deletion bar attached to it on this fleet. Measured per-hunk: with the
    `_verify_turn` reclassification reverted and THIS branch intact, `_verify_turn` says
    REMOVED, the gate says "absorbed, not terminal", no re-type happens and the end-to-end test
    still passes. It is the BACKSTOP that makes the other half's removal invisible, which is
    exactly why it needs its own pin rather than a caller that usually short-circuits first.
    """
    import json

    from cct import messaging

    def _jf(*ops):
        p = tmp_path / f"t{len(list(tmp_path.iterdir()))}.jsonl"
        with open(p, "w") as fh:
            for op, reason in ops:
                rec = {
                    "type": "queue-operation",
                    "operation": op,
                    "content": "payload",
                    "timestamp": "2026-09-02T02:28:53Z",
                }
                if reason:
                    rec["reason"] = reason
                fh.write(json.dumps(rec) + "\n")
        return str(p)

    # no queue events at all -> nothing to call terminal
    assert messaging._remove_is_terminal(_jf(), "payload", 0) is False
    # a genuine discard IS terminal: it never ran, so re-typing is the correct repair
    assert messaging._remove_is_terminal(_jf(("enqueue", ""), ("remove", "")), "payload", 0) is True
    # ABSORBED is a DELIVERY, never terminal-for-resend
    assert (
        messaging._remove_is_terminal(
            _jf(("enqueue", ""), ("remove", "absorbed_mid_turn")), "payload", 0
        )
        is False
    )


def test_rev_08_the_control_death_fallback_also_waits_after_a_revive(iso):
    """The SECOND `_settle` call site — the `ControlError` fallback — needs the post-resume
    exemption too, and the normal path never reaches it.

    I had recorded that site as an inert hunk on the grounds that nothing reaches it. Wrong
    distinction: "the normal path never reaches it" and "nothing can reach it" are different
    claims, and only the second justifies silence. `CCT_TEST_CONTROL_DIE` reaches it
    deliberately — SND-21 already uses three die points — so this is one env var away.

    Reviewer-measured, and it is the consequential half: with the exemption reverted on this
    path the wait is skipped and the payload is SWALLOWED, arrivals=0. Not mislabelled —
    lost.
    """
    repo = iso.repo("rev-ctl")
    uuid, _ = iso.seed_transcript(repo)
    name = iso.name("ctldeath")
    iso.write_mapping(name, uuid=uuid, cwd=repo)
    r = send(
        iso,
        name,
        "delivered through the fallback",
        transport="control",
        env={
            **FAST_ENV,
            "CCT_SEND_FAST": "1",
            "CCT_PTY_DEFAULT": "off",
            "CCT_TEST_CONTROL_DIE": "before_begin",
            "COMPACT_SECONDS": "3",
            "CCT_SEND_SETTLE_TIMEOUT": "12",
            "CCT_SEND_TOTAL_TIMEOUT": "20",
        },
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    wait_for(
        lambda: len(arrivals(iso, uuid, "delivered through the fallback")) == 1,
        desc="fallback settle waited, then delivered",
    )
