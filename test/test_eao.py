"""EAO section — ENTER-AT-MOST-ONCE (TEST_SPEC §32; exactly-once, retry side).

LIVE BUG (2026-07-30, two independent repros on the manager's narrow pane: the
architect's GO and his ruling each landed x3): a target mid-turn whose pane was
misclassified idle (marker-less/narrow footer family) swallowed the typed+
Entered message into its input QUEUE; the turn-confirm then timed out BECAUSE a
turn was already running, and every retry re-typed and re-Entered — landing the
SAME instruction N times. The retype-AFTER-Enter is the multiplier.

THE LAW: Enter'd text is UNRECALLABLE (it is in the engine's input queue; C-u
clears a visible line, it cannot un-queue a submitted message). So Enter fires
AT MOST ONCE per send invocation, and every later attempt is VERIFY-ONLY — no
C-u, no re-type, no second Enter. When Enter has fired but no turn can be
confirmed, the send reports the distinct outcome delivered-unconfirmed (its own
rc + DO-NOT-RETRY wording + a bus record marked delivered-unconfirmed) instead
of claiming success or claiming nothing was delivered.

Pre-Enter retyping keeps its original SND-16c scope: a PRIOR invocation's
half-ingested, never-Entered remnant is still C-u-cleared and retyped by the
next invocation (HTY-04/05) — 'at most once' is per send invocation.
"""

import json
import os
import time

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration

# rc taxonomy under test (errors.py): 0 delivered-confirmed / 2 dialog-blocked /
# 3 not-delivered / 5 delivered-unconfirmed / 6 contested.
RC_OK, RC_BLOCKED, RC_NOT_DELIVERED, RC_UNCONFIRMED, RC_CONTESTED = 0, 2, 3, 5, 6

FAST = {
    "CCT_SEND_SETTLE_TIMEOUT": "5",
    "CCT_SEND_TOTAL_TIMEOUT": "8",
    "CCT_SEND_VERIFY_TIMEOUT": "2",
    "CCT_SEND_MAX_ATTEMPTS": "3",
}
# for the arms where "unconfirmed" IS the expected verdict: each attempt waits the window out
NEVER_CONFIRMS = {**FAST, "CCT_SEND_VERIFY_TIMEOUT": "0.5"}


def _spawn(iso, suffix, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", env=env or None, check=0)
    return name, iso.read_mapping(name)["uuid"]


def _copies(iso, uuid, payload):
    """Physical arrivals of `payload` at the TUI (the duplication measure)."""
    return [
        r
        for r in iso.dummy_received(uuid)
        if not r["text"].startswith("/rename ") and payload in r["text"]
    ]


def _turns(iso, uuid):
    from cct.transcripts import user_line_count

    p = iso.transcript_path(iso.agent_root, uuid)
    return user_line_count(p) if os.path.exists(p) else 0


def _bus(iso):
    return [json.loads(ln) for ln in iso.bus_lines()]


# ── (a) the live repro ──────────────────────────────────────────────────────
def test_eao_01_live_repro_one_copy_and_unconfirmed_rc(iso):
    # THE ARM THAT MODELS THE INCIDENT: engine mid-turn for 14s behind a
    # marker-less footer -> classify says idle -> cct types+Enters into the
    # queue -> no turn can start (one is running) -> the retries must NOT
    # re-type. Assert EXACTLY ONE physical copy reached the TUI and the send
    # reported delivered-unconfirmed.
    # FIX-REVERT: restore the state-based _may_inject body -> 3 copies -> RED.
    # THE BUSY WINDOW IS ENDED BY THE TEST, NOT BY A CLOCK (as test_vfy_05): the dummy stays
    # mid-turn until the release file exists (BUSY_SECONDS is only a cap), so no 30 s sleep.
    release = os.path.join(iso.state_dir, "busy-release")
    name, uuid = _spawn(
        iso,
        "eaorepro",
        BUSY_SECONDS="120",
        DUMMY_BUSY_RELEASE_FILE=release,
        DUMMY_NARROW_FOOTER="1",
    )
    wait_for(lambda: "auto mode on" in iso.pane_text(name), desc="marker-less footer painted")
    r = iso.run("send", name, "run the migration once", env=NEVER_CONFIRMS, timeout=40)
    # COUNTED, NOT TIMED: the queued copy can only run once the turn ends, so a turn count
    # of 0 at the moment send returned is the proof that it gave up while the target was
    # STILL mid-turn (this replaced `elapsed < 14`, a coin flip under load; the busy window
    # is held open by the release file, so a slow box cannot end the turn under a send that
    # gives up at 8 s).
    turns_at_return = _turns(iso, uuid)
    open(release, "w").close()  # now end the turn: the queued copy replays
    # THE duplication measure comes FIRST: the queued copies replay when the
    # turn ends, so wait the window out and count what actually reached the TUI.
    wait_for(lambda: _turns(iso, uuid) >= 1, timeout=45, desc="queued copy runs")
    time.sleep(2)  # let any (buggy) extra copies flush too
    assert turns_at_return == 0  # it gave up while the target was STILL mid-turn (tim-03)
    assert len(_copies(iso, uuid, "run the migration once")) == 1  # EXACTLY ONE
    assert _turns(iso, uuid) == 1  # one instruction, one turn — never x3
    # and the outcome is reported as its own thing, with anti-retry guidance
    assert r.returncode == RC_UNCONFIRMED
    assert "DELIVERED-UNCONFIRMED" in r.stderr
    assert "DO NOT RETRY" in r.stderr


def test_eao_02_unconfirmed_bus_record_is_marked(iso):
    # The bus tells the truth: delivered-unconfirmed is neither a confirmed
    # send nor a silent nothing. Normal sends stay byte-identical (no status
    # key), so the frozen C1 schema is untouched on the happy path.
    name, uuid = _spawn(iso, "eaobus", BUSY_SECONDS="12", DUMMY_NARROW_FOOTER="1")
    wait_for(lambda: "auto mode on" in iso.pane_text(name), desc="footer painted")
    r = iso.run("send", name, "the queued instruction", env=NEVER_CONFIRMS, timeout=40)
    assert r.returncode == RC_UNCONFIRMED
    recs = [x for x in _bus(iso) if x.get("kind") == "send"]
    assert len(recs) == 1
    assert recs[0]["status"] == "delivered-unconfirmed"
    assert recs[0]["text"] == "the queued instruction"  # RAW body, as always
    # field order: status rides AFTER text (additive, like `via`)
    assert list(recs[0])[:7] == ["ts", "from", "to", "project", "priority", "kind", "text"]


# ── (c) pre-Enter retype stays legal (SND-16c's original scope) ─────────────
def test_eao_03_pre_enter_remnant_still_retyped_next_invocation(iso):
    # A prior INVOCATION died between type and Enter (SND-20 kill hook): its
    # text was NEVER Entered, so it is recallable — the next invocation's C-u
    # clears it and retypes. 'At most once' is PER INVOCATION and must not
    # freeze the fleet's exactly-once retry.
    name, uuid = _spawn(iso, "eaopre")
    iso.wait_ready(name)
    r1 = iso.run(
        "send",
        name,
        "never entered remnant",
        env={**FAST, "CCT_TEST_SEND_KILL_AFTER": "type", "CCT_SEND_TRANSPORT": "scrape"},
        timeout=20,
    )
    assert r1.returncode != RC_OK  # died before Enter
    wait_for(lambda: "never entered remnant" in iso.pane_text(name), desc="remnant visible")
    r2 = iso.run("send", name, "clean redelivery", env=FAST, timeout=40)
    assert r2.returncode == RC_OK  # retype+Enter allowed: nothing was Entered before
    got = _copies(iso, uuid, "clean redelivery")
    assert len(got) == 1
    assert "never entered remnant" not in got[0]["text"]  # C-u cleared it


# ── (d) the rc taxonomy: five outcomes, five codes ─────────────────────────
def test_eao_04_rc_taxonomy_all_distinct(iso):
    # Every send outcome a caller must tell apart has its OWN code.
    from cct.errors import (
        EXIT_BLOCKED,
        EXIT_CONTESTED,
        EXIT_FAILED,
        EXIT_OK,
        EXIT_UNCONFIRMED,
    )

    codes = {
        "delivered-confirmed": EXIT_OK,
        "dialog-blocked": EXIT_BLOCKED,
        "not-delivered": EXIT_FAILED,
        "delivered-unconfirmed": EXIT_UNCONFIRMED,
        "contested": EXIT_CONTESTED,
    }
    assert len(set(codes.values())) == len(codes), codes  # ALL DISTINCT
    assert codes["delivered-confirmed"] == 0  # frozen UX-04 codes unchanged
    assert (codes["dialog-blocked"], codes["not-delivered"]) == (2, 3)

    # and the two failure codes really are reachable + distinct end-to-end:
    # not-delivered (nothing typed: no such target)
    r = iso.run("send", iso.name("eao-ghost"), "nowhere", env=FAST, timeout=30)
    assert r.returncode == RC_NOT_DELIVERED
    # dialog-blocked (a dialog is up: nothing typed)
    name, _uuid = _spawn(iso, "eaodlg", DIALOG="1")
    # wait for the dialog's LAST line, not its first: the dummy paints three
    # lines over three writes, so keying on the first one snapshots mid-repaint.
    wait_for(lambda: "tell Claude what to do differently" in iso.pane_text(name), desc="dialog up")
    before = iso.pane_snapshot(name)
    r = iso.run("send", name, "into a dialog", env=FAST, timeout=30)
    assert r.returncode == RC_BLOCKED
    assert iso.pane_snapshot(name) == before  # byte-identical: nothing typed


def test_eao_05_zero_attempts_never_claims_delivery(iso):
    # The 'nothing was ever typed' exit stays reachable and honest: a
    # misconfigured CCT_SEND_MAX_ATTEMPTS=0 must report NOT-delivered (rc3) —
    # never rc0, and never the delivered-unconfirmed outcome, which would tell
    # a caller their text is queued on a target that never saw a keystroke.
    name, uuid = _spawn(iso, "eaozero")
    iso.wait_ready(name)
    r = iso.run("send", name, "never typed", env={**FAST, "CCT_SEND_MAX_ATTEMPTS": "0"}, timeout=30)
    assert r.returncode == RC_NOT_DELIVERED
    assert "could not confirm a turn started" in r.stderr
    assert _copies(iso, uuid, "never typed") == []  # zero keystrokes
    rows = _bus(iso)
    # nothing on the bus CLAIMS a send: no delivered / unconfirmed / queued row ...
    assert [r for r in rows if r["kind"] != "send-outcome"] == []
    # ... but the refusal itself is now on the sender's bus (M24): one row, rc 3, no payload.
    # `from` is the identity ladder's own answer for a plain subprocess with no pane
    # (unknown-agent, as for every other send row here; see test_snd_26), not a lost sender.
    (out,) = rows
    assert (out["status"], out["rc"], out["to"]) == ("refused", "3", name)
    assert out["from"] == "unknown-agent" and "never typed" not in json.dumps(out)
