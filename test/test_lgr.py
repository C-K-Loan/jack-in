"""LGR section — VIS-LEDGER (#41): a blocked inbound must not be invisible to its target."""

import json
import os

import pytest
from conftest import wait_for

from cct import ledger

pytestmark = pytest.mark.integration


def _lines(iso):
    with open(ledger.comm_path(iso.cfg)) as fh:
        return [json.loads(ln) for ln in fh if ln.strip()]


def test_lgr_01_opens_with_the_identity_journals_generation_header(iso):
    """The comm ledger opens EXACTLY like identity.jsonl, via FED-E's own helper.

    Not a convention copied alongside it — the same function. Hub ingestion and rotation have
    to treat every journal file the same way, and two implementations of "the same" convention
    is precisely how they stop being the same.
    FIX-REVERT: skip ensure_generation_at -> line 1 is a record, not a header -> RED.
    """
    from cct import journal

    ledger.record_blocked(iso.cfg, sender="a", target="b", reason="dialog", rc=2, text="hi")
    recs = _lines(iso)
    assert recs[0]["op"] == "generation" and recs[0]["journal_id"]  # line 1 is the header
    assert recs[0]["seq"] == 1
    assert os.path.dirname(ledger.comm_path(iso.cfg)) == os.path.dirname(
        journal.journal_path(iso.cfg)
    )


def test_lgr_02_stores_a_digest_and_a_head_never_the_body(iso):
    """A DIGEST AND A HEAD, never the body — this is a visibility record, not a message store.

    The sender still holds the text; the target needs who/when/why. Storing bodies would make
    this a second message store (FED-F's job) and would put message content in a file whose
    retention nobody has ruled on.
    FIX-REVERT: write the full text -> the body appears in the ledger -> RED.
    """
    import hashlib

    secret = "x" * 400 + " TAILWORD"
    ledger.record_blocked(iso.cfg, sender="a", target="b", reason="dialog", rc=2, text=secret)
    rec = _lines(iso)[-1]
    assert rec["text_sha256"] == hashlib.sha256(secret.encode()).hexdigest()
    assert rec["text_head"] == secret[: ledger.HEAD_CHARS]
    assert len(rec["text_head"]) == ledger.HEAD_CHARS
    assert "TAILWORD" not in json.dumps(rec)  # the body is genuinely not in the file


def test_lgr_03_the_reserved_fed_f_fields_are_now_filled(iso):
    """`prev_sha256` and `txn` were RESERVED by VIS-LEDGER; F1 fills them. Both halves pinned.

    ⚠ THIS PIN REPLACES A DEPLOYED ONE, DELIBERATELY. Until F1 it asserted both fields ABSENT,
    and that assertion did its job: F inherited two named fields instead of migrating a schema
    mid-flight. Reserving a field means promising to fill it later, so the pin flipping here is
    the reservation being honoured — not a contract being broken. Anything else about the
    record's shape is unchanged, which is what the rest of this file still pins.
    FIX-REVERT: stop passing fields_from_prev / stop threading txn -> the fields vanish -> RED.
    """
    ledger.record_blocked(
        iso.cfg, sender="a", target="b", reason="dialog", rc=2, text="hi", txn="T1"
    )
    rec = _lines(iso)[-1]
    assert rec["txn"] == "T1"
    assert len(rec["prev_sha256"]) == 64  # a sha256 hexdigest, and LGR-09 pins WHICH one
    assert rec["schema"] == ledger.CHAINED_SCHEMA  # comm:2 = "this line is chained"


def test_lgr_04_kill_switch_is_off_literal_and_allowlisted(iso):
    """CCT_COMM_LEDGER=off writes nothing; CFG-08 requires the var be allowlisted.

    Pinned by BEHAVIOUR (the knob stops the write), not by reading the allowlist back — a
    var config honors but does not allowlist gets reported as "ignored", the opposite of true.
    """
    from cct.config import _KNOWN_PROFILE_KEYS

    assert "CCT_COMM_LEDGER" in _KNOWN_PROFILE_KEYS
    env = {**iso.cfg.env, "CCT_COMM_LEDGER": "off"}
    off = iso.cfg.__class__(**{**iso.cfg.__dict__, "env": env})
    blocked = ledger.record_blocked(off, sender="a", target="b", reason="d", rc=2, text="x")
    assert blocked is None
    assert not os.path.exists(ledger.comm_path(iso.cfg))  # nothing created at all


def test_lgr_05_a_write_failure_never_breaks_the_refusal(iso, monkeypatch):
    """NEVER FATAL: a ledger failure must not replace the reason the send already failed with.

    The send has already been refused for a cause the operator can act on. Losing the note
    about it is strictly less bad than swapping that cause for a ledger error — visibility
    machinery that can break the thing it observes is worse than no visibility machinery.
    FIX-REVERT: let the OSError escape -> record_blocked raises -> RED.
    """

    def boom(*a, **k):
        raise OSError("disk gone")

    monkeypatch.setattr(ledger, "append_jsonl_seq", boom)
    assert (
        ledger.record_blocked(iso.cfg, sender="a", target="b", reason="x", rc=2, text="y") is None
    )


def test_lgr_06_read_is_scoped_to_the_target_and_tolerates_a_torn_tail(iso):
    """Reads answer "what bounced off ME" — not off everyone — and survive a crash-torn tail."""
    for who in ("alice", "bob", "alice"):
        ledger.record_blocked(iso.cfg, sender="s", target=who, reason="dialog", rc=2, text=who)
    with open(ledger.comm_path(iso.cfg), "a") as fh:
        fh.write('{"kind": "inbound-blocked", "to": "alice", partial')  # torn tail
    got = ledger.read_blocked(iso.cfg, "alice")
    assert len(got) == 2 and {r["to"] for r in got} == {"alice"}
    assert ledger.read_blocked(iso.cfg, "nobody") == []
    assert ledger.read_blocked(iso.cfg, "bob")[0]["text_head"] == "bob"


def test_lgr_07_a_blocked_send_is_recorded_and_shows_up_in_peek(iso):
    """END-TO-END: a real refusal writes a real record, and `cct peek` shows it to the TARGET.

    The whole point of the unit — the sender already knew (it got an rc); this is the half
    the target never had.
    """
    name = iso.name("lgrtgt")
    iso.run(name, "--detach", "--new", env={"DIALOG": "1"}, check=0)  # a dialog blocks inbound
    wait_for(lambda: iso.pane_text(name), desc="pane up")

    r = iso.run("send", name, "a message that will bounce", check=None, timeout=60)
    assert r.returncode != 0  # the SENDER learns, as it always did

    recs = [x for x in _lines(iso) if x.get("kind") == ledger.KIND_BLOCKED]
    assert recs and recs[-1]["to"] == name
    assert recs[-1]["text_head"].startswith("a message that will bounce")
    assert recs[-1]["rc"] == r.returncode  # the record agrees with what the sender was told

    shown = iso.run("peek", name, check=0)
    assert "bounced inbound" in shown.stdout  # ...and now the TARGET can see it too
    assert "a message that will bounce" in shown.stdout


def test_lgr_08_peek_stays_quiet_when_nothing_bounced(iso):
    """No empty section: a header that is always there teaches people to skip the region.

    FIX-REVERT: print the block unconditionally -> a clean pane grows a permanent empty
    'bounced inbound' header -> RED.
    """
    name = iso.name("lgrquiet")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    assert "bounced inbound" not in iso.run("peek", name, check=0).stdout


# ── FED-F rung 1 (F1): the chain, the txn, and `cct verify` ──────────────────
def _raw(iso):
    """The comm ledger's PHYSICAL lines, exactly as the chain sees them."""
    from cct import journal

    return journal.physical_lines(ledger.comm_path(iso.cfg))


def test_lgr_09_the_chain_hashes_the_previous_physical_line(iso):
    """Each record stores sha256 of the line PHYSICALLY before it — computed IN-LOCK.

    In-lock is not a detail: the previous line and the not-yet-written record only both exist
    inside `append_jsonl_seq`'s flock, which is why F1 added the `fields_from_prev` seam
    instead of "returning prev_line_bytes and letting the caller fill it in" — by the time a
    caller holds those bytes, its own line is already on disk.
    FIX-REVERT: drop fields_from_prev from record_blocked -> no prev_sha256 at all -> RED.
    """
    import hashlib

    for i in range(3):
        ledger.record_blocked(iso.cfg, sender="s", target="t", reason="dialog", rc=2, text=f"m{i}")
    lines = _raw(iso)
    assert len(lines) >= 4  # generation header + 3 records
    for i in range(1, len(lines)):
        rec = json.loads(lines[i])
        assert rec["prev_sha256"] == hashlib.sha256(lines[i - 1]).hexdigest()


def test_lgr_10_a_torn_fragment_is_chained_over_never_skipped(iso):
    """THE PIN THAT MATTERS MOST, and the one a parsed-events reader would fail.

    A crash leaves a torn fragment; the torn-tail repair newline-terminates it, and the NEXT
    record chains over that fragment as a physical line. A verifier that walked PARSED events
    would skip it, hash a different sequence than the writer did, and cry TAMPER at precisely
    the file whose crash recovery worked correctly — the worst thing a trust tool can do.
    FIX-REVERT: hash the last PARSEABLE line instead of the last PHYSICAL one -> the stored
    hash stops matching the fragment -> `cct verify chain` REDs on a healthy file -> RED.
    """
    import hashlib

    ledger.record_blocked(iso.cfg, sender="s", target="t", reason="dialog", rc=2, text="first")
    with open(ledger.comm_path(iso.cfg), "a", encoding="utf-8") as fh:
        fh.write('{"kind": "inbound-blocked", "to": "t", partial')  # crash mid-write: no newline
    ledger.record_blocked(iso.cfg, sender="s", target="t", reason="dialog", rc=2, text="after")

    lines = _raw(iso)
    fragment, after = lines[-2], json.loads(lines[-1])
    assert b"partial" in fragment  # the fragment is still there, byte-untouched
    assert after["prev_sha256"] == hashlib.sha256(fragment).hexdigest()  # chained OVER it
    r = iso.run("verify", "chain", check=0)  # ...and the file verifies CLEAN
    assert "INTACT" in r.stdout


def test_lgr_11_the_seam_default_leaves_fed_es_bytes_identical(tmp_path):
    """CMP-style: with no seam passed, `append_jsonl_seq` writes what it always wrote.

    F1 changed a FED-E-shared write path, so E's identity-journal bytes are the thing most
    likely to be broken by accident and least likely to be noticed. Asserted as BYTES and key
    ORDER, not "it still works".
    FIX-REVERT: default fields_from_prev to the chain -> identity.jsonl grows prev_sha256 -> RED.
    """
    from cct.jsonio import append_jsonl_seq

    p = str(tmp_path / "identity.jsonl")
    append_jsonl_seq(p, {"op": "genesis", "cct_uuid": "u1"})
    append_jsonl_seq(p, {"op": "spawn", "cct_uuid": "u2"})
    raw = open(p, "rb").read()
    assert b"prev_sha256" not in raw  # E is not chained, and must not become chained
    lines = [json.loads(x) for x in raw.split(b"\n") if x]
    assert lines[0] == {"seq": 1, "op": "genesis", "cct_uuid": "u1"}
    assert lines[1] == {"seq": 2, "op": "spawn", "cct_uuid": "u2"}
    assert list(lines[0]) == ["seq", "op", "cct_uuid"]  # key ORDER unchanged too


def test_lgr_12_txn_rides_only_when_the_caller_has_one(iso):
    """The txn is ADDITIVE: present when threaded, absent — not empty — when not.

    An always-written `"txn": ""` would put a meaningless field on every legacy-path leg and
    make "has a transaction" untestable by presence.
    FIX-REVERT: write event["txn"] unconditionally -> the no-txn leg grows "txn": "" -> RED.
    """
    ledger.record_blocked(iso.cfg, sender="a", target="b", reason="dialog", rc=2, text="x")
    assert "txn" not in _lines(iso)[-1]
    ledger.record_blocked(iso.cfg, sender="a", target="b", reason="dialog", rc=2, text="y", txn="T")
    assert _lines(iso)[-1]["txn"] == "T"


def test_lgr_13_a_blocked_send_stamps_the_cli_minted_txn(iso):
    """END-TO-END: the txn minted at CLI entry reaches the refusal leg on disk.

    Minted at entry rather than in send()'s frame so one invocation is one transaction across
    every channel it touches (F2's broadcast legs will share it).
    FIX-REVERT: stop passing txn= into record_blocked in messaging.send -> no txn on the leg
    of a REAL blocked send, even though the CLI minted one -> RED.
    """
    name = iso.name("lgrtxn")
    iso.run(name, "--detach", "--new", env={"DIALOG": "1"}, check=0)
    wait_for(lambda: iso.pane_text(name), desc="pane up")
    r = iso.run("send", name, "bounce me", check=None, timeout=60)
    assert r.returncode != 0
    leg = [x for x in _lines(iso) if x.get("kind") == ledger.KIND_BLOCKED][-1]
    assert len(leg["txn"]) == 32  # a uuid4 hex, minted once per invocation
    assert all(c in "0123456789abcdef" for c in leg["txn"])


def test_lgr_14_refusal_legs_are_comm_only_the_bus_is_untouched(iso):
    """SND-19 PRESERVED: a bounce is ledger business. The bus contract does not change.

    The bus says "this text reached the target's input queue" — a refusal did not, so a
    refusal leg on the bus would make a bus line mean two opposite things.
    FIX-REVERT: also log_message the bounce -> 'inbound-blocked' appears on the bus -> RED.
    """
    name = iso.name("lgrbus")
    iso.run(name, "--detach", "--new", env={"DIALOG": "1"}, check=0)
    wait_for(lambda: iso.pane_text(name), desc="pane up")
    assert iso.run("send", name, "bounce me", check=None, timeout=60).returncode != 0
    assert [x for x in _lines(iso) if x.get("kind") == ledger.KIND_BLOCKED]  # leg exists...
    bus = "".join(iso.bus_lines())
    assert "inbound-blocked" not in bus  # ...and none of it leaked onto the bus
    assert "txn" not in bus  # the bus txn field is F2's, knob-gated — not written here


def test_lgr_15_verify_passes_clean_and_catches_an_edited_line(iso):
    """`cct verify chain`: 0 on an intact chain, 3 naming the line when one was altered.

    Editing a line in place is the forgery this exists to catch: the file still parses, the
    seqs are still contiguous, and only the chain disagrees.
    FIX-REVERT: ignore a prev_sha256 mismatch -> an edited ledger verifies clean -> RED.
    """
    for i in range(3):
        ledger.record_blocked(iso.cfg, sender="s", target="t", reason="dialog", rc=2, text=f"m{i}")
    assert iso.run("verify", "chain", check=0).stdout.count("INTACT") == 1

    lines = _raw(iso)
    doctored = json.loads(lines[1])
    doctored["text_head"] = "a message nobody ever sent"
    lines[1] = json.dumps(doctored).encode()
    with open(ledger.comm_path(iso.cfg), "wb") as fh:
        fh.write(b"\n".join(lines) + b"\n")

    r = iso.run("verify", "chain", check=7)
    assert "BROKEN" in r.stdout and "MISMATCH" in r.stdout
    assert "history is NOT intact" in r.stdout

    # ...and STRIPPING the chain field is its own forgery: the line parses, the seqs are
    # contiguous, and only the absence of the field gives it away.
    stripped = json.loads(lines[1])
    stripped.pop("prev_sha256")
    lines[1] = json.dumps(stripped).encode()
    with open(ledger.comm_path(iso.cfg), "wb") as fh:
        fh.write(b"\n".join(lines) + b"\n")
    assert "MISSING" in iso.run("verify", "chain", check=7).stdout


def test_lgr_16_the_forgery_cluster_separates_tamper_from_truncation(iso):
    """Three causes, three answers: a deleted line is TAMPER, a record past the tail is HARD.

    Collapsing them into one alarm is how a trust tool becomes noise — 'something differs' is
    not actionable, 'someone deleted line 3' is.
    FIX-REVERT: drop the seq-gap check (or the HARD check) -> the matching forgery passes -> RED.
    """
    for i in range(3):
        ledger.record_blocked(iso.cfg, sender="s", target="t", reason="dialog", rc=2, text=f"m{i}")
    lines = _raw(iso)
    with open(ledger.comm_path(iso.cfg), "wb") as fh:  # delete a COMPLETE middle line
        fh.write(b"\n".join(lines[:2] + lines[3:]) + b"\n")
    assert "GAP at seq" in iso.run("verify", "chain", check=7).stdout

    # a record claiming a journal_seq the journal never reached = HARD truncation
    iso.write_id_record(iso.name("lgrhard"), journal_seq=9999)
    assert "HARD truncation" in iso.run("verify", "chain", check=7).stdout

    # ...while a record with NO journal_seq and no event is a ROLLBACK GAP: reported as SOFT
    # and deliberately NOT failing the run — it is the ordinary shape of an older binary's
    # write, and failing on it would teach the operator to ignore this tool.
    iso.write_id_record(iso.name("lgrsoft"))
    assert "rollback gaps" in iso.run("verify", "chain", check=7).stdout

    # THE THIRD VERDICT, and the one that gives SOFT its meaning: a record with no
    # journal_seq whose uuid IS named by an event is "ok", not a rollback gap. Without this
    # arm "SOFT" would just mean "has no journal_seq" and the event lookup would be dead
    # weight nobody noticed was never consulted.
    from cct import journal as _journal

    known = "uuid-lgr-16-known"
    _journal.append_event(iso.cfg, "spawn", known, {"tmux_name": iso.name("lgrok")})
    iso.write_id_record(iso.name("lgrok"), cct_uuid=known)
    out = iso.run("verify", "chain", check=7).stdout
    assert "rollback gaps        : 1 record(s)" in out  # still 1 — the known one is not SOFT


def test_lgr_17_a_legacy_generation_is_unchained_not_tampered(iso):
    """The pre-F1 prefix carries no chain and never can — that is COVERAGE, not an accusation.

    A hash-chain cannot be back-filled into an append-only file, so F1 does not pretend to. It
    opens a FRESH generation and chains from there; the old prefix is reported as unchained.
    Calling it tamper instead would fire on every host that upgrades — the class of false
    alarm that gets a trust tool ignored.
    FIX-REVERT: skip ensure_chained_generation -> the new record lands in the LEGACY
    generation, unchained and unchecked, and no second header appears -> RED.
    """
    import os as _os

    from cct import journal

    _os.makedirs(iso.cfg.journal_dir, exist_ok=True)
    with open(ledger.comm_path(iso.cfg), "w", encoding="utf-8") as fh:  # a comm:1 file
        fh.write('{"seq": 1, "op": "generation", "journal_id": "legacy"}\n')
        fh.write('{"seq": 2, "kind": "inbound-blocked", "to": "old", "rc": 2}\n')
    r = iso.run("verify", "chain", check=0)
    assert "unchained legacy generation" in r.stdout  # tolerated, exit 0

    ledger.record_blocked(iso.cfg, sender="s", target="t", reason="dialog", rc=2, text="new")
    gens = [x for x in _lines(iso) if x.get("op") == "generation"]
    assert len(gens) == 2  # a FRESH generation was opened for the chain to start in
    assert journal.active_generation(ledger.comm_path(iso.cfg))["journal_id"] != "legacy"
    assert _lines(iso)[-1]["prev_sha256"]  # and the new record IS chained
    assert "INTACT" in iso.run("verify", "chain", check=0).stdout


def test_lgr_18_a_chain_bug_degrades_to_an_unrecorded_bounce(iso, monkeypatch):
    """CROSS-CUTTING: a ledger failure NEVER blocks a send — now including the CHAIN's own.

    F1 put new code (the seam) INSIDE the writer's lock, so it introduced a new way for the
    ledger to break the thing it observes. `record_blocked` used to catch only OSError; a
    raising chain would have escaped through the handler for a send that had ALREADY failed
    and replaced the operator's actionable rc with a traceback about a record they never asked
    for. It degrades to "unrecorded, loudly" instead.
    FIX-REVERT: narrow the guard back to `except OSError` -> the chain error escapes -> RED.
    """

    def boom(_prev):
        raise ValueError("chain is broken")

    monkeypatch.setattr(ledger, "chain_field", boom)
    assert (
        ledger.record_blocked(iso.cfg, sender="a", target="b", reason="x", rc=2, text="y") is None
    )


def test_lgr_19_the_read_stays_unconditional_when_the_switch_is_off(iso):
    """DUAL-READ, SWITCHED WRITE (the BRF-10 shape, folded in per the F1 dispatch).

    CCT_COMM_LEDGER=off stops cct WRITING bounces; it must not make cct BLIND to the ones it
    already wrote. A rollback that also stopped reading would hide exactly the evidence an
    operator throws the switch to go and look at. Conformance held in code before this pin —
    it was simply unpinned, so a future `enabled()` check on the read path would have passed
    the whole suite.
    FIX-REVERT: gate read_blocked (or peek's call) on enabled() -> the record vanishes -> RED.
    """
    ledger.record_blocked(iso.cfg, sender="a", target="b", reason="dialog", rc=2, text="written on")
    env = {**iso.cfg.env, "CCT_COMM_LEDGER": "off"}
    off = iso.cfg.__class__(**{**iso.cfg.__dict__, "env": env})
    assert ledger.record_blocked(off, sender="a", target="b", reason="d", rc=2, text="z") is None
    got = ledger.read_blocked(off, "b")
    assert len(got) == 1 and got[0]["text_head"] == "written on"  # still readable with it OFF


def test_lgr_20_verify_is_action_carrying_and_never_spawns(iso):
    """A bare `cct verify` is USAGE (rc1) — never a session named "verify".

    Verify is the command an operator reaches for DURING an incident, which is exactly when
    they may be typing at a host running an older cct where `verify` is not a known
    subcommand and a bare word falls through the dispatch into a SPAWN. Requiring the action
    makes the worst case rc1 there instead of a stray live engine — the `cct draft` hazard,
    which cost this fleet a real session once.
    FIX-REVERT: accept a bare `cct verify` -> the guard that keeps the word un-spawnable on
    an old peer is gone -> RED.
    """
    assert "usage: cct verify chain" in iso.run("verify", check=1).stderr
    assert "usage: cct verify chain" in iso.run("verify", "bogus", check=1).stderr
    assert iso.live_sessions() == []  # nothing was ever spawned


def test_lgr_21_verify_on_a_box_with_no_ledger_is_clean(iso):
    """Nothing to verify is not a failure — and it must say so rather than claim INTACT.

    A verifier that reports success without saying what it covered is how an unchained (or
    absent) file passes for a verified one.
    """
    r = iso.run("verify", "chain", check=0)
    assert "no ledger yet" in r.stdout
    assert "INTACT" not in r.stdout  # it did not claim to have checked anything


def test_lgr_24_a_re_chained_deletion_is_caught_by_seq_alone(iso):
    """DEFENCE IN DEPTH: the seq check must stand on its OWN, not behind the chain check.

    Found by FRf7 STAYING GREEN, which is the whole point of the fix-revert law — dropping
    `ok &= gap is None` changed no verdict, so the seq check was decorative. LGR-16's
    deleted-line arm passes for the wrong reason: a naive deletion ALSO breaks the chain, so
    the run already failed on `problems`, and "GAP at seq" prints unconditionally either way.

    The forgery only the seq check can catch is the competent one: delete a line and RE-CHAIN
    every survivor. That defeats the hash chain completely — it verifies INTACT. What it
    cannot repair is the seq hole, because seqs are allocated in-lock from the file tail and a
    deleted line's number never comes back. This is the arm that makes the seq check earn its
    place in the verdict.
    FIX-REVERT: drop `ok &= gap is None` -> a re-chained deletion verifies CLEAN (rc 0) -> RED.
    """
    import hashlib

    for i in range(4):
        ledger.record_blocked(iso.cfg, sender="s", target="t", reason="dialog", rc=2, text=f"m{i}")

    lines = _raw(iso)
    kept = lines[:2] + lines[3:]  # drop ONE complete middle record (its seq goes with it)
    rebuilt = [kept[0]]
    for raw in kept[1:]:  # ...then repair the chain over the survivors, forger-style
        rec = json.loads(raw)
        rec["prev_sha256"] = hashlib.sha256(rebuilt[-1]).hexdigest()
        rebuilt.append(json.dumps(rec).encode())
    with open(ledger.comm_path(iso.cfg), "wb") as fh:
        fh.write(b"\n".join(rebuilt) + b"\n")

    out = iso.run("verify", "chain", check=7).stdout
    assert "INTACT" in out  # the chain forgery SUCCEEDED — nothing here is out of place...
    assert "GAP at seq" in out  # ...and the seq hole is the only thing that gives it away
    assert "history is NOT intact" in out  # the seq check ALONE carries the verdict


def test_lgr_25_a_hard_only_store_fails_the_run_on_its_own(iso):
    """The HARD verdict must carry the rc BY ITSELF — the sibling hole to LGR-24.

    REVIEWER-FOUND, and a miss of mine: having proved the seq check was decoration behind the
    chain check, I did not ask the same question of the third contribution. `verify_chain`
    accumulates THREE — chain, seq, HARD — and LGR-16 exercises HARD only while a seq gap is
    ALSO present, so the run's rc3 came from the gap and `ok &= not hard` never decided
    anything a test could see. Dropping it left all 1104 tests green.

    WHY THE RC AND NOT THE TEXT: LGR-16 already pins that "HARD truncation" is PRINTED. Text is
    for a human reading a terminal; the EXIT CODE is for the automation that scripts on it. A
    verify that prints the truncation and returns 0 tells the human the truth and the script a
    lie — the same false-success family as a send that reports delivered without delivering.

    ISOLATION IS THE PIN: the ledger here is healthy and INTACT and gap-free, so the ONLY thing
    that can fail this run is the HARD record.
    FIX-REVERT: `ok &= not hard` -> `ok &= True` -> the truncation still PRINTS but the run
    exits 0 -> RED.
    """
    for i in range(3):
        ledger.record_blocked(iso.cfg, sender="s", target="t", reason="dialog", rc=2, text=f"m{i}")
    clean = iso.run("verify", "chain", check=0).stdout
    assert "INTACT" in clean and "GAP at seq" not in clean  # nothing else is wrong yet

    iso.write_id_record(iso.name("lgr25hard"), journal_seq=9999)  # store ahead of its own log
    r = iso.run("verify", "chain", check=7)  # ...and THIS alone must fail the run
    assert "HARD truncation" in r.stdout
    assert "INTACT" in r.stdout  # the chain is still fine — not what failed it
    assert "GAP at seq" not in r.stdout  # and no seq gap is carrying the verdict either
    assert "history is NOT intact" in r.stdout
