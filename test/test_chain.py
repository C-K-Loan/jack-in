"""CHAIN section (TEST_SPEC §48) — FORK-COMPACT: a conversation can move files.

Claude Code rolls a long conversation into a NEW transcript and marks the old file's
last row `continued-in`. cct had never heard of the row, so a stored uuid named the
file the conversation STARTED in, not the one it IS in — and every fork, resume and
adopt of a rolled session reached a frozen prefix while reporting success.

Two things are pinned here, and they pull in opposite directions:

* RESOLVE FORWARD ALWAYS — never trust the stored id, because the roll happens while
  the session is live and a pointer correct a minute ago may not be now.
* DO NOT PERSIST THE CORRECTION WHILE LIVE — publishing the hot id invites a second
  writer, which is the incident this unit came from. Dormant is the only safe moment.

Most fixtures synthesise chains, because the live files are 25-56 MB of someone's actual
work and a test that reads them changes meaning every time they speak. CHAIN-23/24 are the
exception USER asked for: files in test/fixtures/chain with the four shapes measured on real
marker-carrying transcripts (ids and times are made up; PROVENANCE.md lists the shapes). They
carry the predicate's entire input - row types, the marker's id and timestamp, isSidechain - and
none of the conversation. Every expectation here is anchored to a
number measured outside the suite, because at 87624e9 this file was green, 100% covered and
16/16 arms killed with the predicate INVERTED: the tests and the code shared one wrong
belief, so the only thing that can catch that is an external measurement.
"""

import io
import json
import os

import pytest
from conftest import wait_for
from test_attr import _spawn_ready as _spawn

from cct import fleet as fleet_mod
from cct import mapping as mapping_mod
from cct import transcripts as T


# ── fixture builders ────────────────────────────────────────────────────────
def _row(**kw):
    return json.dumps(kw)


def _ts(n: int) -> str:
    """A plausible ISO timestamp. Only presence matters to the predicate, but real rows
    always carry one and a fixture that omits it tests a shape that cannot occur."""
    return f"2026-10-04T0{n % 10}:00:00.000Z"


def write_chain(iso, *segments, compact_at=()):
    """Write a chain of transcripts; returns the list of uuids, head first.

    `segments` is a list of EXCHANGE counts, one per file — each exchange writes a user
    row AND an assistant row, so a segment of N is 2N "real turns" as
    `last_compaction_turn` counts them. Each file but the last ends in a `continued-in`
    row naming the next. `compact_at` marks compaction boundaries in the FIRST file, by
    exchange index.
    """
    import uuid as uuid_mod

    uuids = [str(uuid_mod.uuid4()) for _ in segments]
    for i, (u, turns) in enumerate(zip(uuids, segments, strict=True)):
        p = iso.transcript_path(iso.agent_root, u)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            for t in range(turns):
                if i == 0 and t in compact_at:
                    fh.write(_row(type="system", subtype="compact_boundary", sessionId=u) + "\n")
                # TIMESTAMPED: the supersede predicate reads `timestamp`, so an untimestamped
                # turn is not speech. A fixture without them cannot exercise the rule at all.
                fh.write(_row(type="user", sessionId=u, uuid=f"{u}-u{t}", timestamp=_ts(t)) + "\n")
                fh.write(
                    _row(type="assistant", sessionId=u, uuid=f"{u}-a{t}", timestamp=_ts(t)) + "\n"
                )
            if i + 1 < len(uuids):
                fh.write(
                    # TIMESTAMPED, like every real marker measured on this box: the hop
                    # record's `rolled_at` reads it, and an untimestamped marker is a
                    # shape the engine does not write.
                    _row(
                        type="continued-in",
                        timestamp=_ts(i + 1),
                        sessionId=u,
                        continuedInSessionId=uuids[i + 1],
                    )
                    + "\n"
                )
    return uuids


# ── the walk ────────────────────────────────────────────────────────────────
def test_chain_01_a_rolled_pointer_resolves_to_the_terminal_file(iso):
    a, b, c = write_chain(iso, 3, 3, 3)
    assert T.continued_in(iso.transcript_path(iso.agent_root, a)) == b
    assert T.continued_in(iso.transcript_path(iso.agent_root, c)) is None
    assert T.terminal_uuid(iso.cfg, a) == (c, 2)
    assert T.terminal_uuid(iso.cfg, c) == (c, 0)


def test_chain_02_resolving_forward_can_never_break_a_working_lookup(iso):
    """Every failure mode returns the INPUT unchanged. A pointer-follower that can
    raise, or that can answer '' on a bad file, converts a working resume into an
    outage — strictly worse than the stale read it replaces."""
    assert T.terminal_uuid(iso.cfg, "no-such-uuid-at-all") == ("no-such-uuid-at-all", 0)
    assert T.terminal_uuid(iso.cfg, "") == ("", 0)
    # a chain whose next file does not exist stops at the last file that DOES
    (a,) = write_chain(iso, 2)
    with open(iso.transcript_path(iso.agent_root, a), "a") as fh:
        fh.write(_row(type="continued-in", sessionId=a, continuedInSessionId="ghost-uuid") + "\n")
    assert T.terminal_uuid(iso.cfg, a) == ("ghost-uuid", 1)


def test_chain_03_a_self_referential_chain_terminates(iso):
    """A corrupt file naming ITSELF must not hang the resolver — every resolve walks
    this, so a loop here is a fleet-wide freeze, not one bad session."""
    (a,) = write_chain(iso, 2)
    with open(iso.transcript_path(iso.agent_root, a), "a") as fh:
        fh.write(_row(type="continued-in", sessionId=a, continuedInSessionId=a) + "\n")
    assert T.terminal_uuid(iso.cfg, a) == (a, 0)


def test_chain_04_only_the_last_continued_in_row_counts(iso):
    """The marker is the file's LAST row. An older one quoted mid-file (a pasted log,
    a transcript discussing transcripts) must not redirect the walk."""
    a, b = write_chain(iso, 2, 2)
    p = iso.transcript_path(iso.agent_root, a)
    body = open(p).read()
    decoy = _row(type="continued-in", sessionId=a, continuedInSessionId="decoy-uuid") + "\n"
    open(p, "w").write(decoy + body)  # decoy FIRST, real marker still last
    assert T.terminal_uuid(iso.cfg, a) == (b, 1)


# ── the two rules, through the real resolver ────────────────────────────────
def _resolve(iso, name):
    from cct import mapping as M
    from cct.resolve import World, _record_res, settle_rolled_pointer

    w = World(iso.cfg)
    res = _record_res(iso.cfg, name, M.load(iso.cfg, name) or {}, force_new=False)
    settle_rolled_pointer(w, name, res)
    return res


def _resolve_only(iso, name):
    """The Resolution WITHOUT settling it — for tests that supply their own world."""
    from cct import mapping as M
    from cct.resolve import _record_res

    return _record_res(iso.cfg, name, M.load(iso.cfg, name) or {}, force_new=False)


def test_chain_05_a_dormant_rolled_session_resumes_the_terminal_file(iso):
    a, b = write_chain(iso, 3, 3)
    name = iso.name("rolled")
    iso.write_mapping(name, uuid=a)
    res = _resolve(iso, name)
    assert res.mode == "resume"
    assert res.uuid == b, "resume must land on the file the conversation IS in"
    assert "continued-in" in " ".join(res.notes), res.notes


def test_chain_06_the_corrected_pointer_is_persisted_only_when_dormant(iso):
    a, b = write_chain(iso, 3, 3)
    name = iso.name("dormant")
    iso.write_mapping(name, uuid=a)
    assert iso.read_mapping(name)["uuid"] == a
    _resolve(iso, name)
    assert iso.read_mapping(name)["uuid"] == b, (
        "a dormant rolled pointer should be corrected on disk so the next resume is direct"
    )


def test_chain_07_a_live_session_pointer_is_not_rewritten(iso):
    """The rule that keeps the fix from becoming the bug. Publishing the hot id while
    the session is live is what invites something else to open it."""
    a, b = write_chain(iso, 3, 3)
    name = iso.name("livroll")
    iso.raw_session(name)  # a live tmux host for the name
    iso.write_mapping(name, uuid=a)
    res = _resolve(iso, name)
    assert res.uuid == b, "resolution still follows the chain"
    assert iso.read_mapping(name)["uuid"] == a, (
        "but the stored pointer must be LEFT ALONE while a host is live"
    )


def test_chain_08_resuming_a_conversation_live_elsewhere_refuses_with_a_fork_route(iso):
    """THE INCIDENT SHAPE: two names, one conversation, one of them live."""
    from cct.errors import CctError

    a, b = write_chain(iso, 3, 3)
    live = iso.name("owner")
    dup = iso.name("dup")
    iso.raw_session(live)
    iso.write_mapping(live, uuid=a)  # stored id is STALE; terminal is b
    iso.write_mapping(dup, uuid=b)  # duplicate registration onto the hot file
    with pytest.raises(CctError) as ei:
        _resolve(iso, dup)
    msg = str(ei.value)
    assert "ALREADY LIVE" in msg and live in msg, msg
    assert "cct branch --from" in msg, "a refusal must name the safe alternative"
    assert iso.read_mapping(dup)["uuid"] == b, "a refusal must not mutate the mapping"


def test_chain_09_the_owner_resolving_its_own_conversation_is_not_blocked(iso):
    """The guard must exclude the asking session, or a rolled session can never be
    resumed by its own name again — the fix would brick exactly what it protects."""
    a, b = write_chain(iso, 3, 3)
    name = iso.name("self")
    iso.raw_session(name)
    iso.write_mapping(name, uuid=a)
    assert _resolve(iso, name).uuid == b


# ── branch: fork the file the conversation IS in, and SAY what you inherited ──
def test_chain_10_branch_forks_the_terminal_file_not_the_stored_one(iso):
    """A fork of a rolled parent that follows the stored id inherits a FROZEN PREFIX —
    every turn since the roll silently absent, while the fork reports success."""
    parent, puuid = _spawn(iso, "rollpar")
    # the parent's live transcript rolls into a new file
    rolled = write_chain(iso, 2)[0]
    with open(iso.transcript_path(iso.agent_root, puuid), "a") as fh:
        fh.write(_row(type="continued-in", sessionId=puuid, continuedInSessionId=rolled) + "\n")
    iso.run_in(parent, "branch", "topic", "q?", check=0)
    wait_for(
        lambda: [x for x in iso.dummy_launches() if "--resume" in x["argv"]],
        desc="branch launch recorded",
    )
    # FULL-HISTORY FORK moved the EVIDENCE, not the claim. The launch now resumes the branch's
    # own pre-seeded clone, so "which file did we fork from" is no longer visible in the argv;
    # the mapping records it as `forked_from`, and that is the terminal uuid or the roll was
    # ignored.
    bname = f"{parent}-branch-topic"
    m = iso.read_mapping(bname)
    assert m["forked_from"] == rolled, (
        f"fork must copy the TERMINAL file {rolled[:8]}, not the stored {puuid[:8]}"
    )


def test_chain_11_the_fork_line_states_what_context_was_actually_inherited(iso):
    """Ruling (2): the boundary belongs at FORK TIME, not in docs someone has to find.
    'full context' was unconditional and false for any compacted parent."""
    from cct.branch import _context_note

    (never,) = write_chain(iso, 5)
    assert _context_note(iso.cfg, never) == "full context (parent has never compacted)"

    # NB the unit: a "real turn" is one user OR assistant row, and the builder writes
    # BOTH per exchange — so 10 exchanges are 20 real turns and a boundary before
    # exchange 7 lands at real turn 14. That is the same unit the incident was measured
    # in (the 7247-turn parent), so the number an operator sees matches what the fleet
    # already says about a transcript.
    (compacted,) = write_chain(iso, 10, compact_at=(3, 7))
    note = _context_note(iso.cfg, compacted)
    assert "parent turn 14 of 20" in note and "last compaction boundary" in note, note
    assert "full context" not in note, "a compacted parent must not be sold as full context"


def test_chain_12_adopting_a_conversation_live_elsewhere_refuses_with_a_fork_route(iso):
    """ADP-09's fd check cannot see this: the engine does not hold its transcript open,
    which is why the near-miss that started this unit got through."""
    a, b = write_chain(iso, 3, 3)
    live = iso.name("aowner")
    iso.raw_session(live)
    iso.write_mapping(live, uuid=a)  # stored is stale; the conversation IS b
    r = iso.run("adopt", b, "--as", iso.name("stealer"))
    assert r.returncode == 3, f"rc={r.returncode}\n{r.stdout}\n{r.stderr}"
    assert "LIVE as" in r.stderr and live in r.stderr, r.stderr
    assert "cct branch --from" in r.stderr, "the refusal must name the safe alternative"


def test_chain_13_adopting_a_rolled_uuid_owned_by_a_dormant_session_is_refused(iso):
    """The half the live check cannot see.

    `live_owner_of_uuid` only walks LIVE sessions, so a dormant owner is invisible to
    it and the managed INDEX is the only thing that catches this. Without the index
    following chains, adopting the rolled-to half of a dormant session's conversation
    binds a second name to it — a duplicate registration that becomes a second writer
    the moment either name is resumed.
    """
    a, b = write_chain(iso, 3, 3)
    dormant = iso.name("dorm")
    iso.write_mapping(dormant, uuid=a)  # NOT live; stored id is the pre-roll half
    assert dormant not in iso.live_sessions()
    r = iso.run("adopt", b, "--as", iso.name("stealer2"))
    assert r.returncode == 3, f"rc={r.returncode}\n{r.stdout}\n{r.stderr}"
    assert "already managed as" in r.stderr and dormant in r.stderr, r.stderr


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("file", [0, 1])
def test_x14_adopting_an_older_file_of_an_owned_conversation_is_refused(iso, live, file):
    """The files BEHIND the end of a rolled conversation are its owner's too: one in the
    recorded history (0) and one between the stored pointer and the end (1). A name on either
    resolves forward into the owner's conversation."""
    chain = write_chain(iso, 2, 2, 2)
    (free,) = write_chain(iso, 2)
    owner = iso.name("rolled")
    iso.write_mapping(owner, uuid=chain[1], history=[{"uuid": chain[0]}])
    if live:
        iso.raw_session(owner)
    model = json.loads(iso.run("ls", "--json", "--all", "--unscoped", check=0).stdout)
    assert {r["uuid"] for r in model["adoptable"]} == {free}
    r = iso.run("adopt", chain[file], "--as", iso.name("thief"))
    assert r.returncode == 3, f"rc={r.returncode}\n{r.stdout}\n{r.stderr}"
    assert ("LIVE as" if live else "already managed as") in r.stderr and owner in r.stderr
    assert not os.path.exists(iso.mapping_path(iso.name("thief")))


def test_x14_a_file_that_rolled_into_an_owned_one_is_refused_without_history(iso):
    """The owner's mapping does not know the older file (adopted at the newer one, or its
    history was lost): the file's own chain still leads to the owner."""
    older, stored = write_chain(iso, 2, 2)
    owner = iso.name("late")
    iso.write_mapping(owner, uuid=stored)
    r = iso.run("adopt", older, "--as", iso.name("thief"))
    assert r.returncode == 3, f"rc={r.returncode}\n{r.stdout}\n{r.stderr}"
    assert "already managed as" in r.stderr and owner in r.stderr, r.stderr


# ── the walk's defensive edges ──────────────────────────────────────────────
# Each of these is a shape a real transcript hands you: a message that happens to
# QUOTE the marker, a half-written last line, a sidechain sub-agent turn, a file that
# vanished. The walk runs on every resolve, so any of them aborting or answering wrong
# is a fleet-wide fault rather than one bad session.
def test_chain_14_an_empty_uuid_owns_nothing(iso):
    """A record with no conversation id must not match the first live session that
    also has none — that would refuse every resume with a phantom owner."""
    from cct.resolve import World, live_owner_of_uuid

    name = iso.name("blank")
    iso.raw_session(name)
    iso.write_mapping(name, uuid="")
    assert live_owner_of_uuid(World(iso.cfg), "") is None


def test_chain_15_an_unreadable_transcript_is_not_a_chain(iso):
    """A file we cannot open answers 'terminal', never raises. The walk must degrade to
    the stale-but-working read, never to an outage."""
    (a,) = write_chain(iso, 2)
    p = iso.transcript_path(iso.agent_root, a)
    os.chmod(p, 0o000)
    try:
        assert T.continued_in(p) is None
        assert T.terminal_uuid(iso.cfg, a) == (a, 0)
        assert T.last_compaction_turn(p) == (None, 0)
    finally:
        os.chmod(p, 0o644)

    # An EMPTY transcript is a different degenerate shape with the same requirement: it
    # is what a mid-spawn crash leaves behind (the #50-B.1 never-booted record), so the
    # walk meets it in the wild and must answer "terminal", not raise and not guess.
    (empty,) = write_chain(iso, 0)
    ep = iso.transcript_path(iso.agent_root, empty)
    open(ep, "w").close()
    assert os.path.getsize(ep) == 0, "the fixture must actually be empty"
    assert T.continued_in(ep) is None
    assert T.terminal_uuid(iso.cfg, empty) == (empty, 0)
    # and whitespace-only, which splits into rows that are all blank
    open(ep, "w").write("\n\n   \n")
    assert T.continued_in(ep) is None


def test_chain_16_a_mention_or_a_torn_line_is_not_a_marker(iso):
    """The PARSE decides what is a marker; the byte prefilter is only a fast path.

    Two shapes that reach it: a row whose bytes contain `"continued-in"` in some OTHER field,
    and a crashed write leaving half a line. Neither is a marker — and under the conversation
    predicate neither SUPERSEDES one either, since neither is speech, so the real marker
    earlier in the file still stands and is followed.

    (This test asserted the opposite while the position rule was in force — that any row after
    the marker disqualified it. The position rule is gone; see CHAIN-16b for why.)
    """
    a, b = write_chain(iso, 2, 2)
    p = iso.transcript_path(iso.agent_root, a)
    body = open(p).read().rstrip("\n")
    mention = json.dumps({"type": "system", "kind": "continued-in"})
    assert b'"continued-in"' in mention.encode(), "the fixture must reach the prefilter"
    open(p, "w").write(body + "\n" + mention + "\n")
    assert T.terminal_uuid(iso.cfg, a) == (b, 1), "a mention neither is nor cancels a marker"

    open(p, "w").write(body + "\n" + '{"type":"continued-in","continuedInSess' + "\n")
    assert T.terminal_uuid(iso.cfg, a) == (b, 1), "a torn line neither is nor cancels one"


def test_chain_16b_untimestamped_footer_rows_do_not_supersede_a_marker(iso):
    """THE SHAPE OF EVERY GENUINE ROLL, and the one my first rule got backwards.

    A session closing out writes untimestamped footer records AFTER the marker —
    `last-prompt` and `cost-state`. A position rule ("the marker must be the last non-empty
    row") therefore disqualifies the marker that is still correct, which does not merely miss
    a case: it is positioned to strand every rolled session.

    The shape that caught it is the fixture pair b0000001 -> b0000002: exactly 2 rows after
    the marker, both untimestamped footers, ZERO conversation. In the measured case the
    successor was newer by 3h42m and 1,200 turns — so the position rule lost all of them.

    This test previously asserted the OPPOSITE (`continued_in is None`) and passed, because
    the code and the test were written from the same wrong belief. 15/15 arms killed told us
    nothing. That is the failure mode in its purest form.
    """
    a, b = write_chain(iso, 2, 2)
    p = iso.transcript_path(iso.agent_root, a)
    body = open(p).read().rstrip("\n")
    footers = (
        json.dumps({"type": "last-prompt", "sessionId": a})
        + "\n"
        + json.dumps({"type": "cost-state", "sessionId": a})
        + "\n"
    )
    open(p, "w").write(body + "\n" + footers)
    assert T.continued_in(p) == b, "footers are not speech: the marker still stands"
    assert T.terminal_uuid(iso.cfg, a) == (b, 1), "and the walk must FOLLOW it"


def test_chain_16c_a_timestamped_turn_after_the_marker_does_supersede_it(iso):
    """The other half: the session came BACK and spoke, so the marker points at the older
    file now and following it would send the resume backwards.

    The fixtures c0000001 (15 timestamped conversation rows after its marker) and
    d0000001 (539) have the same shape. The predicate is CONVERSATION,
    not position — only a timestamped non-sidechain user/assistant row counts as speech.
    """
    a, _b = write_chain(iso, 2, 2)
    p = iso.transcript_path(iso.agent_root, a)
    body = open(p).read().rstrip("\n")
    spoke_again = json.dumps(
        {"type": "user", "sessionId": a, "uuid": f"{a}-back", "timestamp": "2026-10-04T09:00:00Z"}
    )
    open(p, "w").write(body + "\n" + spoke_again + "\n")
    assert T.continued_in(p) is None, "the session spoke after rolling: marker superseded"
    assert T.terminal_uuid(iso.cfg, a) == (a, 0), "and the walk must stay on the live file"


def test_chain_16d_a_sidechain_turn_after_the_marker_is_not_speech(iso):
    """A sub-agent turn is not the session coming back.

    NECESSARILY SYNTHETIC, and that must not be mistaken for one of the measured three. There
    is no real instance to anchor it to: 93,664 conversation rows across the 25 newest
    transcripts all carry an `isSidechain` field and ZERO have it true, and none of the three
    real marker-carrying files has a sidechain row after its marker. So this pins a SEMANTIC
    judgement — a sub-agent's turn is not evidence that the session returned to this file —
    rather than an observed shape, unlike CHAIN-16b/16c whose numbers come from the fleet.
    """
    a, b = write_chain(iso, 2, 2)
    p = iso.transcript_path(iso.agent_root, a)
    body = open(p).read().rstrip("\n")
    sub = json.dumps(
        {
            "type": "assistant",
            "sessionId": a,
            "isSidechain": True,
            "timestamp": "2026-10-04T09:00:00Z",
        }
    )
    open(p, "w").write(body + "\n" + sub + "\n")
    assert T.continued_in(p) == b, "a sub-agent turn is not the session speaking"


def test_chain_16e_malformed_rows_in_either_scan_are_skipped_not_trusted(iso):
    """Both scans meet torn and incomplete rows, and each must skip rather than conclude.

    Two shapes, both producible by a crash mid-write:
      * a `continued-in` row with NO `continuedInSessionId` — it names no destination, so it
        is not a usable marker and must not shadow a real one earlier in the file;
      * a torn row AFTER a valid marker whose bytes contain `"user"` — it cannot be parsed,
        so it is not evidence the session spoke, and the marker still stands.
    """
    a, b = write_chain(iso, 2, 2)
    p = iso.transcript_path(iso.agent_root, a)
    body = open(p).read().rstrip("\n")

    # a destination-less marker AFTER the good one must not win, and must not cancel it
    open(p, "w").write(body + "\n" + json.dumps({"type": "continued-in", "sessionId": a}) + "\n")
    assert T.continued_in(p) == b, "a marker naming nothing is not a marker"

    # a torn conversation row after the marker is not speech
    open(p, "w").write(body + "\n" + '{"type":"user","sessionId":"' + a + '","ti' + "\n")
    assert T.continued_in(p) == b, "an unparseable row is not evidence the session spoke"


def test_chain_17_the_boundary_count_ignores_noise_and_sidechains(iso):
    """`last_compaction_turn` feeds a number an operator reads, so every shape that can
    move it is pinned: a row that merely CONTAINS the compaction tokens, a torn line
    that does, sub-agent (sidechain) turns, and rows that are neither."""
    (a,) = write_chain(iso, 3, compact_at=(1,))
    p = iso.transcript_path(iso.agent_root, a)
    extra = [
        json.dumps(
            {"type": "user", "text": "compact"}
        ),  # hits the compact prefilter, not a boundary
        '{"subtype":"compact_bound',  # torn, and hits the prefilter
        json.dumps({"type": "user", "isSidechain": True}),  # sub-agent: not our turn
        json.dumps({"type": "assistant", "isSidechain": True}),
        json.dumps({"type": "system"}),  # neither user nor assistant
        '{"type":"user","tor',  # torn, hits the user prefilter
    ]
    with open(p, "a") as fh:
        for line in extra:
            fh.write(line + "\n")
    boundary, total = T.last_compaction_turn(p)
    # 3 exchanges = 6 real turns; + the {"type":"user","text":"compact"} row = 7.
    # Sidechains, the system row and both torn lines contribute nothing. The boundary
    # sits before exchange 1, i.e. real turn 2, and none of the noise moves it.
    assert (boundary, total) == (2, 7), (boundary, total)


def test_chain_18_a_chain_longer_than_the_hop_cap_stops_at_the_cap(iso):
    """The cap is what makes this safe to run on every resolve: a pathological chain
    costs a bounded number of tail reads, not an unbounded walk."""
    uuids = write_chain(iso, *([1] * (T._MAX_CHAIN_HOPS + 3)))
    got, hops = T.terminal_uuid(iso.cfg, uuids[0])
    assert hops == T._MAX_CHAIN_HOPS, hops
    assert got == uuids[T._MAX_CHAIN_HOPS], "stops at the cap, on a real file in the chain"


def test_chain_19_ownership_skips_blank_records_and_matches_an_unrolled_id(iso):
    """Both cheap arms of the ownership walk, which the rolled-chain tests jump over.

    A live session with NO recorded uuid must be skipped rather than matched (it would
    otherwise claim every lookup), and a live session whose conversation has NOT rolled
    must still be found by its stored id without a chain walk.
    """
    from cct.resolve import World, live_owner_of_uuid

    blank = iso.name("noid")
    plain = iso.name("plain")
    iso.raw_session(blank)
    iso.raw_session(plain)
    iso.write_mapping(blank, uuid="")
    (u,) = write_chain(iso, 2)  # terminal already: no continued-in row
    iso.write_mapping(plain, uuid=u)
    w = World(iso.cfg)
    assert live_owner_of_uuid(w, u) == plain, "an unrolled live session owns its own id"
    assert live_owner_of_uuid(w, "nobody-owns-this") is None
    assert live_owner_of_uuid(w, u, exclude=plain) is None, "exclude must drop the owner"


def test_chain_20_a_holder_scan_that_could_not_look_says_so(iso, monkeypatch):
    """The third state, which is the reason this helper is not a boolean.

    /proc is listable but not one pid's fd dir is readable — a macOS-shaped world, or a
    hardened container. "No holder found" would be a LIE there, and it licenses exactly
    the resume that "cannot tell" forbids. SND-ATTR-FALLBACK was this same conflation
    one subsystem over.
    """
    _uuid, jf = iso.seed_transcript(iso.agent_root)
    real_listdir = os.listdir
    proc = iso.env["CCT_TEST_PROC"]

    def blind(p):
        # TOTAL by construction: transcript_holder lists exactly the process tree and then
        # each <pid>/fd, so two arms cover it. A third "everything else" arm would be
        # unreachable — dead defence in a double, which is what the coverage floor
        # caught here and in the previous unit's fake tmux.
        if p == proc:
            return real_listdir(p)
        raise OSError("permission denied")

    monkeypatch.setattr(os, "listdir", blind)
    os.symlink(jf, os.path.join(proc, "1", "fd", "3"))  # it IS held, and we cannot prove it
    assert T.transcript_holder(jf, proc) == T.HOLDER_UNKNOWN

    # and the contrast that makes it meaningful: a readable world finds the holder
    monkeypatch.setattr(os, "listdir", real_listdir)
    assert T.transcript_holder(jf, proc) == "1"


def test_chain_21_send_auto_resume_resolves_forward_too(iso):
    """THE CALL SITE THE UNIT MISSED (reviewer-found at 1d2874c).

    `cct send <dormant>` builds its own Resolution for the auto-revive. It used the RAW
    stored uuid, so a rolled session was revived on the PRE-ROLL file and the send
    reported success — the unit's own defect surviving on one path.

    Why it was missed is the useful part: confining the PERSIST rule to resolve.py
    quietly confined the RESOLVE with it, and `send` never appeared in this file. The two
    paths are asserted to AGREE here, so a future divergence fails rather than hides.
    """
    a, b = write_chain(iso, 3, 3)
    name = iso.name("sendroll")
    iso.write_mapping(name, uuid=a)
    r = iso.run("send", name, "wake up", check=None, timeout=60)
    # the revive line names the uuid it is resuming; it must be the TERMINAL one
    assert b[:8] in r.stderr, (
        f"send auto-resume must announce the terminal uuid {b[:8]}, got:\n{r.stderr}"
    )
    assert a[:8] not in r.stderr.replace(b[:8], ""), "and must not name the stale one"


# ── CHAIN-22..26 — the four measured shapes, and USER's history field ───────────────
FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "chain")


def place_fixture(iso, stem, *, uuid=None):
    """Copy a chain fixture into the sandbox. Returns its uuid.

    The uuid is read from the rows rather than passed, so the file lands under the id it
    actually carries — a fixture filed under the wrong name would pass every test here
    while pinning nothing about the chain it belongs to.
    """
    import shutil

    src = os.path.join(FIXTURES, stem + ".jsonl")
    with open(src) as fh:
        first = json.loads(fh.readline())
    u = uuid or first["sessionId"]
    p = iso.transcript_path(iso.agent_root, u)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    shutil.copyfile(src, p)
    return u


def test_chain_22_a_lost_stat_costs_the_size_hint_and_nothing_else(iso, monkeypatch):
    """A hop whose file is pruned mid-walk still resolves. `size_hint` is optional BY SPEC,
    and the walk's governing rule is that following the chain can never turn a working
    lookup into a failure — so a raced `getsize` must cost the hint, not the resume."""
    a, b = write_chain(iso, 2, 2)

    def boom(_p):
        # Unconditional: this walk stats exactly ONE file, the single hop's. A
        # pass-through arm for other paths was dead code the coverage floor caught.
        raise OSError("pruned under us")

    monkeypatch.setattr(os.path, "getsize", boom)
    assert T.terminal_uuid(iso.cfg, a) == (b, 1), "the resolve must still land on the terminal"
    hops = T.chain_hops(iso.cfg, a)
    assert [h["uuid"] for h in hops] == [a], "the hop is still recorded"
    assert "size_hint" not in hops[0], "and only the optional field is missing"


@pytest.mark.parametrize(
    ("parent", "child", "successor", "rows_after", "rolled_at"),
    [
        (
            "a0000001-follow-marker-last",
            "a0000002-successor-no-marker",
            "a0000002",
            0,
            "2026-10-04T05:10:00.000Z",
        ),
        (
            "b0000001-follow-footers-after",
            "b0000002-successor-no-marker",
            "b0000002",
            2,
            "2026-10-02T05:20:00.000Z",
        ),
    ],
)
def test_chain_23_the_real_genuine_rolls_are_followed(
    iso, parent, child, successor, rows_after, rolled_at
):
    """USER's own two cases, in the shapes measured on the real transcripts.

    See test/fixtures/chain/PROVENANCE.md, measured 2026-10-04. Both are genuine
    rolls and both must be followed. They are not interchangeable:

    * a0000001 -> a0000002 has the marker as the LAST row (0 rows after). A POSITION rule
      follows this one too, so on its own it discriminates nothing.
    * b0000001 -> b0000002 has 2 untimestamped footer rows after the marker. This is the
      case that separates CONVERSATION from POSITION, and the one the rejected rule
      stranded — which is why both are here rather than just the newer one.
    """
    a = place_fixture(iso, parent)
    b = place_fixture(iso, child)
    assert b.startswith(successor)
    with open(iso.transcript_path(iso.agent_root, a)) as fh:
        rows = [ln for ln in fh.read().splitlines() if ln.strip()]
    at = max(i for i, ln in enumerate(rows) if '"continued-in"' in ln)
    assert len(rows) - 1 - at == rows_after, "the fixture must keep the measured row layout"
    assert T.continued_in(iso.transcript_path(iso.agent_root, a)) == b
    assert T.terminal_uuid(iso.cfg, a) == (b, 1)
    # the hop's `rolled_at` is the MARKER ROW's own timestamp, asserted against the real
    # value: file mtime would also be a plausible-looking non-empty string, and on this very
    # pair it points the wrong way (a0000001's mtime is 227s NEWER than its successor's).
    (hop,) = T.chain_hops(iso.cfg, a)
    assert hop["uuid"] == a and hop["rolled_at"] == rolled_at


@pytest.mark.parametrize(
    ("stem", "conversation_after", "marker_from_eof", "mechanism"),
    [
        ("c0000001-ignore-spoke-15", 15, 6114, "supersede"),
        ("d0000001-ignore-spoke-539", 539, 198019, "window"),
    ],
)
def test_chain_24_the_real_comebacks_are_never_followed(
    iso, stem, conversation_after, marker_from_eof, mechanism
):
    """The other half of the 2-2 split: a session that ROLLED and then came BACK.

    Following these sends a resume BACKWARDS, into what is now the older half.

    THE TWO ARE REFUSED BY DIFFERENT MECHANISMS, and that is asserted rather than glossed,
    because I nearly recorded the conversation count as doing work it does not do. Against
    a 64 KB tail read:

      c0000001   marker  6,114 bytes from EOF  -> in window  -> the SUPERSEDE LOOP counts
                 its 15 conversation rows and refuses.
      d0000001   marker 198,019 bytes from EOF -> out of window -> the predicate never sees
                 the 539 rows; the WINDOW FALLBACK refuses first.

    In the measured files the split was 0-2: both markers were 455 KB and 3.2 MB from
    EOF, so in production today the conversation rule has never been what refuses a real
    comeback. Same verdict either way, which is why nothing was broken — but the fallback
    is load-bearing on live data, not a corner, and it is sound for the reason the
    predicate leans on: megabytes written after a marker IS a session that came back.
    """
    u = place_fixture(iso, stem)
    p = iso.transcript_path(iso.agent_root, u)
    with open(p, "rb") as fh:
        raw = fh.read()
    at = raw.rindex(b'"continued-in"')
    dist = len(raw) - raw.rindex(b"\n", 0, at) - 1
    assert dist == marker_from_eof, f"the fixture's layout drifted: {dist} != {marker_from_eof}"
    assert (dist <= T._TAIL_BYTES) == (mechanism == "supersede"), (
        f"{stem} no longer exercises the {mechanism} path"
    )
    rows = [json.loads(ln) for ln in raw.decode().splitlines() if ln.strip()]
    mk = max(i for i, r in enumerate(rows) if r.get("type") == "continued-in")
    conv = [
        r
        for r in rows[mk + 1 :]
        if r.get("type") in ("user", "assistant") and not r.get("isSidechain")
    ]
    assert len(conv) == conversation_after, "the fixture must keep the conversation count"
    assert T.continued_in(p) is None, "a session that came back must never be followed"
    assert T.terminal_uuid(iso.cfg, u) == (u, 0), "and the resolve stays put"


def test_chain_25_a_marker_pushed_out_of_the_tail_window_is_refused(iso):
    """The window fallback, pinned on a chain that IS followed until it is pushed out.

    CHAIN-24's d0000001 case covers this with a whole file; this one isolates the transition, so
    a change to _TAIL_BYTES or to the fallback fails here with the cause named rather than
    showing up as one fixture quietly changing mechanism.
    """
    a, b = write_chain(iso, 2, 2)
    p = iso.transcript_path(iso.agent_root, a)
    assert T.continued_in(p) == b, "precondition: in-window, this marker IS followed"
    pad = json.dumps({"type": "attachment", "sessionId": a, "pad": "x" * 512}) + "\n"
    with open(p, "a") as fh:
        while os.path.getsize(p) <= T._TAIL_BYTES * 2:
            fh.write(pad * 32)
            fh.flush()
    assert T.continued_in(p) is None, "a marker outside the tail window is not followed"
    assert T.terminal_uuid(iso.cfg, a) == (a, 0)


# ── CHAIN-26..30 — USER's `history`: the lineage the roll used to erase ──────
def test_chain_26_a_followed_hop_is_recorded_oldest_first(iso):
    """What USER asked for: where did the context GO. A roll used to leave no trace at all —
    the pointer was silently repointed and the file it came from was unfindable from cct.

    The entry describes the file rolled OUT of, because that is the side whose numbers are
    settled: it has stopped growing and its marker row carries the roll's own timestamp.
    `history + the stored uuid` is then the whole chain with nothing duplicated.
    """
    a, b, c = write_chain(iso, 2, 2, 2)
    name = iso.name("hist")
    iso.write_mapping(name, uuid=a)
    _resolve(iso, name)
    m = iso.read_mapping(name)
    assert m["uuid"] == c, "precondition: the pointer settled on the terminal file"
    assert [h["uuid"] for h in m["history"]] == [a, b], "oldest first, one entry per hop"
    assert all(h["rolled_at"] for h in m["history"]), "each hop carries the marker's timestamp"
    assert all(h["size_hint"] > 0 for h in m["history"]), "and the size of what was left"


def test_chain_27_the_lineage_is_idempotent_by_uuid(iso):
    """THE GUARD, PINNED DIRECTLY — and this test used to pin nothing.

    It resolved three times and asserted one entry, which passes with the guard DELETED: the
    first resolve repoints the mapping to the terminal file, so every later resolve finds
    `stored == res.uuid` and writes nothing at all. The arm survived and said so. A repeated
    resolve cannot duplicate for a reason that has nothing to do with idempotency, which is
    the same shape of mistake as the inverted predicate at 87624e9 — green for the wrong
    cause.

    The state where the guard actually bites is a hop ALREADY RECORDED while the pointer still
    names it: reachable whenever the lineage outlives a repoint, and reached directly below.
    """
    a, b = write_chain(iso, 2, 2)
    hop = {"uuid": a, "rolled_at": _ts(1), "size_hint": 7}

    # 1. the function, offered a hop it already holds
    assert T.merge_history([hop], [dict(hop)]) == [hop], "the same uuid must not land twice"
    assert T.merge_history([hop], [{"uuid": b, "rolled_at": _ts(2)}]) == [
        hop,
        {"uuid": b, "rolled_at": _ts(2)},
    ], "a genuinely new hop still appends, oldest first"

    # 2. the same state through the real resolver: history holds `a` and so does the pointer
    name = iso.name("hidem")
    iso.write_mapping(name, uuid=a, history=[hop])
    _resolve(iso, name)
    assert [h["uuid"] for h in iso.read_mapping(name)["history"]] == [a]

    # 3. and the no-op that the old version mistook for the guard, asserted as itself
    before = iso.read_mapping(name)
    for _ in range(3):
        _resolve(iso, name)
    assert iso.read_mapping(name) == before, "a settled pointer re-resolves without writing"


def test_chain_28_an_existing_entry_is_never_rewritten(iso):
    """Append-only, by the rule that an old record beats a re-measured one: the stored entry
    was written while that file was settled, and a later walk can see it pruned or archived.
    Overwriting a good record with a degraded one is the one way this log can LOSE history."""
    a, b = write_chain(iso, 2, 2)
    name = iso.name("hikeep")
    kept = {"uuid": a, "rolled_at": "2026-01-01T00:00:00.000Z", "size_hint": 999}
    iso.write_mapping(name, uuid=a, history=[kept])
    _resolve(iso, name)
    hist = iso.read_mapping(name)["history"]
    assert hist == [kept], f"the prior entry must survive byte-for-byte, got {hist}"


def test_chain_29_a_session_that_never_rolled_gains_no_history_key(iso):
    """The C2 additive-keys rule, same as `former_name`: the field appears ONLY where the
    thing happened. A key that showed up empty on every row would be shape-drift against
    the frozen ls envelope for no information at all."""
    a = write_chain(iso, 2)[0]
    name = iso.name("hinone")
    iso.write_mapping(name, uuid=a)
    _resolve(iso, name)
    m = iso.read_mapping(name)
    assert m["uuid"] == a and "history" not in m
    assert mapping_mod.rolled_history(m) == {}


def test_chain_30_a_live_rolled_session_gets_no_lineage_write(iso):
    """History rides in the SAME write as the repoint and nowhere else, so the persist rule
    governs it too: nothing is written while a tmux host holds the name. The cost is that a
    live rolled session's hop is recorded when it next settles, not while it runs — accepted
    deliberately, because the alternative is a read verb that mutates the mapping of a
    session someone is mid-conversation with, and resolution never depends on the stored
    value anyway (the chain is re-walked every lookup)."""
    a, b = write_chain(iso, 2, 2)
    name = iso.name("hilive")
    iso.write_mapping(name, uuid=a)

    from cct.resolve import World, settle_rolled_pointer

    class _W(World):
        def has_live(self, n):
            return True

    res = _resolve_only(iso, name)
    settle_rolled_pointer(_W(iso.cfg), name, res)
    m = iso.read_mapping(name)
    assert m["uuid"] == a, "the live pointer is not repointed"
    assert "history" not in m, "and no lineage is written while it is live"


def test_chain_31_ls_json_carries_the_lineage_additively(iso):
    """`cct ls --json` is a VERSIONED envelope whose consumers treat shape-drift as a hard
    fail, so the lineage rides as an additive key on the rows that have one and nowhere
    else: a never-rolled fleet sees byte-identical output, and the schema stays 1."""
    a, b = write_chain(iso, 2, 2)
    rolled, plain = iso.name("lsroll"), iso.name("lsplain")
    iso.write_mapping(rolled, uuid=a)
    iso.write_mapping(plain, uuid=write_chain(iso, 2)[0])  # own conversation
    _resolve(iso, rolled)  # dormant -> repoints to b and records the hop
    doc = json.loads(iso.run("ls", "--json").stdout)
    assert doc["schema"] == 1, "the lineage is additive: no envelope version bump"
    rows = {r["name"]: r for r in doc["dormant"]}
    assert [h["uuid"] for h in rows[rolled]["history"]] == [a]
    assert "history" not in rows[plain], "and absent where nothing rolled"


def test_chain_32_peek_shows_where_the_context_came_from(iso):
    """The operator-facing half. A rolled session's pane looks like any other, so the
    lineage is the only way to see from cct that this conversation has moved files."""
    from cct import peek as peek_mod

    class _Tmux:
        def has_session(self, target):
            return True

        def capture_pane(self, target, scrollback=None):
            return "working\n❯\n"

        def window_activity(self, target):
            return None

    class _World:
        tmux = _Tmux()

    a, b = write_chain(iso, 2, 2)
    name = iso.name("pkroll")
    iso.write_mapping(name, uuid=b, history=[{"uuid": a, "rolled_at": _ts(1), "size_hint": 12}])
    buf = io.StringIO()
    assert peek_mod.peek(iso.cfg, _World(), name, out=buf) == 0
    assert f"{a[:8]} → {b[:8]} (current)" in buf.getvalue(), buf.getvalue()
    doc = io.StringIO()
    assert peek_mod.peek(iso.cfg, _World(), name, as_json=True, out=doc) == 0
    assert [h["uuid"] for h in json.loads(doc.getvalue())["history"]] == [a]

    plain = iso.name("pkplain")
    iso.write_mapping(plain, uuid=b)
    quiet = io.StringIO()
    assert peek_mod.peek(iso.cfg, _World(), plain, out=quiet) == 0
    assert "lineage" not in quiet.getvalue(), "no line for a session that never rolled"


def test_chain_33_the_lineage_reaches_the_v2_record_and_survives_later_writes(iso):
    """The field was specified for the mapping AND the v2 record, and the mirror alone would
    be a slow data loss: `set_fields` rebuilds its merge base from the RECORD, so a lineage
    that lived only in the mirror would be erased by the next unrelated field write — a
    rename, a tag, a monitor pass.

    It rides as a RIDER rather than entering V2_FIELD_ORDER, so it lands after the canonical
    fields and a never-rolled record gains no key. The mirror's `cct_uuid` must still be its
    LAST key (the mirror contract), which an additive field is exactly the sort of change to
    break.
    """
    from cct import ids as ids_mod

    a, b = write_chain(iso, 2, 2)
    name = iso.name("v2hist")
    iso.write_mapping(name, uuid=a)
    _resolve(iso, name)
    hist = iso.read_mapping(name)["history"]
    assert [h["uuid"] for h in hist] == [a]

    rec = ids_mod.find_by_name(iso.cfg, name)
    assert rec is not None and rec["history"] == hist, "the record, not just the mirror"
    keys = list(rec.keys())
    canon_last = max(keys.index(k) for k in ids_mod.V2_FIELD_ORDER if k in keys)
    assert keys.index("history") > canon_last, "riders ride AFTER the frozen canon"

    mapping_mod.set_fields(iso.cfg, name, model="haiku", journal_op="repoint")
    m = iso.read_mapping(name)
    assert m["history"] == hist, "an unrelated field write must not erase the lineage"
    assert list(m.keys())[-1] == "cct_uuid", "the mirror's pointer stays last"


# ── CHAIN-34..37 — the DERIVED chain: see it without writing it ─────────────
def test_chain_34_a_live_rolled_session_shows_its_chain_with_nothing_written(iso):
    """THE POINT OF THE DERIVATION (USER via architect ruling, 2026-10-04).

    `history` is only written alongside the repoint, and the repoint is forbidden while a tmux
    host holds the name — so a session that rolled WHILE RUNNING has a hop cct can see and has
    not recorded. Seen in use: a live agent had rolled into its next session file, and its
    row carried no history at all.

    The chain is therefore derived at read time. The mapping must come out UNTOUCHED, because a
    read verb writing to a session someone is mid-conversation with is the second-writer hazard
    this whole unit exists to prevent.
    """
    import hashlib

    def snapshot(root):
        """Per-file size + mtime_ns + sha256 for the whole mapping store.

        The reviewer's predicate, adopted here as a free upgrade: my first version compared a
        COUNT and an mtime SUM, and a sum cannot see a same-mtime content change — the same
        blind spot pinned in DESLOP unit 9. Content hashes can.
        """
        out = {}
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                # No OSError guard: both snapshots run with nothing writing the sandbox, so an
                # unreadable file cannot occur here and a guard for it is dead defence the
                # coverage floor rejects. The reviewer's real-store version needs one; this
                # does not, and swallowing errors in a test that exists to detect WRITES is
                # the wrong default anyway.
                fp = os.path.join(dirpath, f)
                st = os.stat(fp)
                with open(fp, "rb") as fh:
                    digest = hashlib.sha256(fh.read()).hexdigest()
                out[fp] = (st.st_size, st.st_mtime_ns, digest)
        return out

    a, b = write_chain(iso, 2, 2)
    name = iso.name("dervlive")
    iso.write_mapping(name, uuid=a)
    before = snapshot(iso.cfg.map_dir)
    assert before, "the snapshot must see files, or it proves nothing"

    assert T.chain_of(iso.cfg, iso.read_mapping(name)) == [a, b]
    doc = json.loads(iso.run("ls", "--json").stdout)
    row = {r["name"]: r for r in doc["dormant"]}[name]
    assert row["chain"] == [a, b], "the row shows both files"
    assert "history" not in row, "and nothing has been recorded for it"
    after = snapshot(iso.cfg.map_dir)
    assert after == before, (
        "deriving the chain must not write ANYTHING in the mapping store: "
        f"new={sorted(set(after) - set(before))} gone={sorted(set(before) - set(after))} "
        f"changed={sorted(k for k in set(after) & set(before) if after[k] != before[k])}"
    )


def test_chain_35_the_chain_is_history_behind_plus_the_walk_forward(iso):
    """BACK then FORWARD, de-duplicated. Only the stored history can supply what is BEHIND the
    pointer — a marker points forward and nothing indexes the reverse — and only the walk can
    supply what is ahead. The two overlap in exactly one reachable state, a hop recorded while
    the pointer still names it, which is the case asserted last."""
    a, b, c = write_chain(iso, 2, 2, 2)
    name = iso.name("derv3")

    # pointer already advanced to the middle file, with the first recorded behind it
    iso.write_mapping(name, uuid=b, history=[{"uuid": a, "rolled_at": _ts(1), "size_hint": 9}])
    assert T.chain_of(iso.cfg, iso.read_mapping(name)) == [a, b, c]

    # pointer at the head, nothing recorded: the walk supplies all of it
    other = iso.name("dervfwd")
    iso.write_mapping(other, uuid=a)
    assert T.chain_of(iso.cfg, iso.read_mapping(other)) == [a, b, c]

    # the overlap: `a` recorded while the pointer still names `a`
    dup = iso.name("dervdup")
    iso.write_mapping(dup, uuid=a, history=[{"uuid": a, "rolled_at": _ts(1), "size_hint": 9}])
    assert T.chain_of(iso.cfg, iso.read_mapping(dup)) == [a, b, c], "no file twice"


def test_chain_36_a_session_that_never_moved_carries_no_chain_anywhere(iso):
    """Additive on every surface (C2, as `former_name`): one element is not a chain, so a fleet
    that has never rolled sees byte-identical ls, peek and JSON. The ls envelope stays schema 1
    — a derived view is not a contract change."""
    from cct import peek as peek_mod

    class _Tmux:
        def has_session(self, target):
            return True

        def capture_pane(self, target, scrollback=None):
            return "working\n❯\n"

        def window_activity(self, target):
            return None

    class _World:
        tmux = _Tmux()

    a = write_chain(iso, 2)[0]
    name = iso.name("dervflat")
    iso.write_mapping(name, uuid=a)
    assert T.chain_of(iso.cfg, iso.read_mapping(name)) == [], "one file is not a chain"
    assert T.chain_field(iso.cfg, iso.read_mapping(name)) == {}
    doc = json.loads(iso.run("ls", "--json").stdout)
    assert doc["schema"] == 1
    assert "chain" not in {r["name"]: r for r in doc["dormant"]}[name]
    buf = io.StringIO()
    assert peek_mod.peek(iso.cfg, _World(), name, out=buf) == 0
    assert "lineage" not in buf.getvalue()

    # and a mapping with no uuid at all cannot have a chain
    bare = iso.name("dervbare")
    iso.write_mapping(bare, uuid="")
    assert T.chain_of(iso.cfg, iso.read_mapping(bare)) == []


def test_chain_37_peek_derives_the_lineage_too(iso):
    """peek is the operator's view of ONE live session, which is exactly where a rolled
    conversation is invisible otherwise: the pane looks like any other."""
    from cct import peek as peek_mod

    class _Tmux:
        def has_session(self, target):
            return True

        def capture_pane(self, target, scrollback=None):
            return "working\n❯\n"

        def window_activity(self, target):
            return None

    class _World:
        tmux = _Tmux()

    a, b = write_chain(iso, 2, 2)
    name = iso.name("dervpk")
    iso.write_mapping(name, uuid=a)  # live and rolled: nothing recorded
    buf = io.StringIO()
    assert peek_mod.peek(iso.cfg, _World(), name, out=buf) == 0
    assert f"{a[:8]} → {b[:8]} (current)" in buf.getvalue(), buf.getvalue()
    doc = io.StringIO()
    assert peek_mod.peek(iso.cfg, _World(), name, as_json=True, out=doc) == 0
    assert json.loads(doc.getvalue())["chain"] == [a, b]


def test_chain_38_a_row_distinguishes_never_rolled_from_rolled_but_unrecorded(iso):
    """THE REVIEWER'S OVERRULE (2026-10-04): the persist rule stands, the SILENCE does not.

    At 8f7a2e0 a live rolled session's row carried exactly ['engine','fleet','name','uuid'] —
    `history` was not empty, it was ABSENT — so a consumer could not tell "never rolled" from
    "rolled, hop not yet recorded", and those mean different operational things: the second says
    a hop EXISTS and is unrecorded, which is the window in which someone asks where their
    conversation went.

    The two fields together say it unambiguously, which is why `chain` is separate from
    `history` rather than replacing it:

        no chain,   no history  -> never rolled
        chain,      no history  -> rolled, nothing recorded (live, or not yet settled)
        chain,      history     -> rolled and recorded

    The reviewer's other half is also why this is not a second source of truth: the read path
    ALREADY walks the chain (adopt.py's managed-uuid scan calls terminal_uuid on every
    `ls --all`, and that call is what keeps a rolled successor out of adoptable), so the stored
    field is a CACHE of a fact the reader recomputes anyway. Surfacing what the read already
    computed is reporting, not a second source.
    """
    a, b = write_chain(iso, 2, 2)
    flat, unrec, rec = iso.name("st-flat"), iso.name("st-unrec"), iso.name("st-rec")
    iso.write_mapping(flat, uuid=write_chain(iso, 2)[0])  # never rolled, own file
    iso.write_mapping(unrec, uuid=a)  # rolled, nothing recorded
    iso.write_mapping(rec, uuid=a)
    _resolve(iso, rec)  # dormant -> repoints AND records

    rows = {r["name"]: r for r in json.loads(iso.run("ls", "--json").stdout)["dormant"]}
    states = {n: ("chain" in rows[n], "history" in rows[n]) for n in (flat, unrec, rec)}
    assert states[flat] == (False, False), f"never rolled: {rows[flat]}"
    assert states[unrec] == (True, False), f"rolled, unrecorded: {rows[unrec]}"
    assert states[rec] == (True, True), f"rolled and recorded: {rows[rec]}"
    assert len(set(states.values())) == 3, "all three states must be distinguishable"
    assert rows[unrec]["chain"] == [a, b], "and the unrecorded one still names both files"


def test_chain_39_the_memo_is_per_invocation_and_never_outlives_one(iso):
    """THE COST FIX, and the rule it must not break (reviewer cost finding, 2026-10-04).

    `ls --all --json` walked every mapping's chain THREE times: `unmanaged_all` calls
    `_managed_uuids` directly AND again through `unmanaged_transcripts`, and the row derivation
    added a third. Measured on the verb, not the function: +1.31 s median / +22% before the
    memo, +0.25 s / +4.2% after (N=11 interleaved each, so load drift cannot explain it).

    The memo is only sound because it is PER-INVOCATION. The whole unit exists because a stored
    pointer goes stale while a session is live, so a cache that outlived one command would
    reintroduce exactly that — which is why it is a caller-supplied dict and never module
    state, the same R7 rule as the shared mapping scan. Asserted here by making the chain GROW
    between two reads: a fresh memo must see the new truth, the old memo must not have been
    consulted for it, and the no-memo call must always walk.
    """
    a, b = write_chain(iso, 2, 2)
    # A no-memo read FIRST, so that any illicit cache is already warm for `a` before the chain
    # moves. Without this the assertion below passes against a module-level cache purely because
    # that cache happens to be empty the first time it is consulted — which is how the arm for
    # this test survived its first run: the test named the law and did not set up the state where
    # breaking it shows.
    assert T.terminal_uuid(iso.cfg, a) == (b, 1)
    memo: dict = {}
    assert T.terminal_uuid(iso.cfg, a, memo=memo) == (b, 1)
    assert memo, "the memo must actually be populated, or it is measuring nothing"

    # the chain grows: b now rolls on to c
    c = write_chain(iso, 2)[0]
    p = iso.transcript_path(iso.agent_root, b)
    with open(p, "a") as fh:
        marker = _row(type="continued-in", timestamp=_ts(5), sessionId=b, continuedInSessionId=c)
        fh.write(marker + "\n")

    assert T.terminal_uuid(iso.cfg, a) == (c, 2), "NO memo always walks fresh — the law"
    assert T.terminal_uuid(iso.cfg, a, memo={}) == (c, 2), "a fresh memo sees the new truth"
    assert T.terminal_uuid(iso.cfg, a, memo=memo) == (b, 1), (
        "the SAME memo is a snapshot of one invocation — which is why it must not outlive one"
    )


def test_chain_40_one_ls_invocation_walks_each_chain_once(iso):
    """The memo must actually be SHARED between the adopt scan and the row derivation, which is
    the half my implementation was missing: the reviewer's justification for the field was 'the
    read already computes it', and that only holds if the row reuses that walk rather than
    repeating it. Counted here rather than timed, so it cannot pass on a fast machine."""
    import cct.transcripts as tmod

    a, b = write_chain(iso, 2, 2)
    name = iso.name("memo1")
    iso.write_mapping(name, uuid=a)
    calls: list[str] = []
    real = tmod._walk_fresh

    def counting(cfg, uuid):
        calls.append(uuid)
        return real(cfg, uuid)

    from cct import adopt as adopt_mod
    from cct import fleet as fleet_mod

    tmod._walk_fresh = counting
    try:
        memo: dict = {}
        adopt_mod._managed_uuids(iso.cfg, memo=memo)
        tmod.chain_field(iso.cfg, iso.read_mapping(name), memo=memo)
        assert calls.count(a) == 1, f"the chain was walked {calls.count(a)}x, not once: {calls}"
        # and without a shared memo it is walked again, which is the regression
        before = len(calls)
        adopt_mod._managed_uuids(iso.cfg)
        tmod.chain_field(iso.cfg, iso.read_mapping(name))
        assert len(calls) > before + 1, "unmemoised, the same chain is walked more than once"
    finally:
        tmod._walk_fresh = real
    assert fleet_mod.transcripts is tmod


def test_chain_41_the_ls_verb_itself_shares_one_walk_per_chain(iso):
    """END TO END, through the verb, because that is where the cost finding was.

    CHAIN-40 proves the memo works when it is PASSED; this proves `ls --json` actually creates
    one and threads it to BOTH the adopt scan and the row derivation. Without that the field's
    whole justification collapses — "the read already computes it" is only true if the row
    reuses that walk — and the measured price was +1.31 s / +22% on a six-second verb.

    Counted, not timed: a timing assertion on a shared box is a coin flip, and the thing that
    actually regressed is the number of walks.
    """
    import cct.transcripts as tmod
    from cct.resolve import World

    a, b = write_chain(iso, 2, 2)
    rolled, plain = iso.name("lswalk"), iso.name("lsflat")
    iso.write_mapping(rolled, uuid=a)
    iso.write_mapping(plain, uuid=b)

    calls: list[str] = []
    real = tmod._walk_fresh

    def counting(cfg, uuid):
        calls.append(uuid)
        return real(cfg, uuid)

    tmod._walk_fresh = counting
    try:
        buf = io.StringIO()
        assert fleet_mod.ls(iso.cfg, World(iso.cfg), as_json=True, out=buf) == 0
    finally:
        tmod._walk_fresh = real
    doc = json.loads(buf.getvalue())
    row = {r["name"]: r for r in doc["dormant"]}[rolled]
    assert row["chain"] == [a, b], f"precondition: the row still derives its chain ({row})"
    assert calls.count(a) == 1, (
        f"one invocation must walk the chain of '{rolled}' exactly ONCE; it walked "
        f"{calls.count(a)}x. Every walk beyond the first is the regression."
    )
