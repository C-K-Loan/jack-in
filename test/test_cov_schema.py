"""VER-02/03/04: the artifact schema framework: missing==baseline, FORWARD-REFUSE,
stamp-only-past-baseline. KNOWN is baseline (1) in the shipped binary except identity 2 and
comm 2, so these drive the framework with SYNTHETIC schema values; the real KNOWN and the
C1/C2/C3 goldens never change.
"""

import pytest

from cct import schema
from cct.errors import CctError


def test_schema_of_missing_is_baseline():
    assert schema.schema_of({}) == schema.BASELINE == 1  # missing field -> baseline (C2)
    assert schema.schema_of({"schema": 3}) == 3
    assert schema.schema_of({"schema": "5"}) == 5  # stringy int tolerated
    assert schema.schema_of({"schema": "x"}) == 1  # non-int -> baseline, never infinity
    assert schema.schema_of({"schema": None}) == 1  # blank -> baseline


def test_check_forward_refuse_and_baseline_passes():
    schema.check({}, "mapping")  # missing == baseline -> never refused
    schema.check({"schema": 1}, "mapping")  # equal to known -> passes
    with pytest.raises(CctError, match="schema 99"):
        schema.check({"schema": 99}, "mapping")  # newer than known -> FORWARD-REFUSE
    # the trap: a missing field must NOT be treated as newer even for an unknown kind
    schema.check({}, "totally-unknown-kind")  # defaults known->baseline, missing->baseline: ok


def test_check_unknown_kind_refuses_past_baseline():
    # an unknown kind defaults to BASELINE on BOTH sides: schema-less passes (above), but a
    # stamped record of a kind this binary has never heard of is newer and is refused
    with pytest.raises(CctError, match="schema 2"):
        schema.check({"schema": 2}, "totally-unknown-kind")


def test_forward_refusal_message_and_exit_code_are_exact():
    # the refusal is a runtime failure (rc 3, EXIT_FAILED) and its text is what a human or a
    # script sees on stderr: kind, both schema numbers, and the upgrade instruction
    from cct.errors import EXIT_FAILED

    with pytest.raises(CctError) as ei:
        schema.check({"schema": 99}, "mapping")
    assert ei.value.exit_code == EXIT_FAILED == 3
    assert str(ei.value) == (
        "cct: this mapping artifact is schema 99, but this cct understands only up to "
        "schema 1. Upgrade cct to read it — refusing to parse or rewrite a newer "
        "format (a downgrade could corrupt it)."
    )


def test_stamp_appends_the_schema_key_last():
    # past baseline the field is ADDED after the record's own keys (insertion order is the
    # on-disk byte order); a record that already leads with it (ids) keeps it in place
    assert list(schema.stamp({"op": "x", "ts": 1}, "comm")) == ["op", "ts", "schema"]
    assert list(schema.stamp({"schema": 2, "a": 1}, "identity")) == ["schema", "a"]


def test_stamp_baseline_is_byte_identical_then_stamps_when_bumped(monkeypatch):
    rec = {"tmux_name": "x", "uuid": "u"}
    assert schema.stamp(rec, "mapping") is rec  # baseline -> NO field, byte-identical (goldens)
    assert "schema" not in schema.stamp(rec, "mapping")
    monkeypatch.setitem(schema.KNOWN, "mapping", 2)  # simulate a v1.2 bump
    stamped = schema.stamp(rec, "mapping")
    assert stamped["schema"] == 2 and "schema" not in rec  # field appears, original untouched


def test_baseline_classes_are_all_one():
    # Every LEGACY class ships at baseline -> writers emit no field -> goldens byte-identical.
    # Pinned as an EXACT registry so a bump in EITHER direction has to be deliberate: the
    # earlier "all baseline except identity" shape let a new non-baseline class read as a
    # one-line edit, and this pin is the only thing standing between a schema bump and the
    # frozen C1/C2/C3 goldens.
    #
    # Two deliberate non-baseline classes, both for the same reason — the class is BORN past
    # baseline rather than migrated into it, so no frozen golden ever changes:
    #   "identity" (#50-A): the uuid-primary id record; schema 1 IS the legacy name-keyed
    #     mapping it supersedes, so its writer stamps from day one.
    #   "comm" (VIS-LEDGER #41 shipped it at 1; FED-F/F1 bumps it to 2): comm:2 means "this
    #     line is CHAINED". F1 cannot back-fill a hash-chain into an append-only file, so it
    #     opens a FRESH generation whose header carries comm:2 and chains from there, and
    #     `cct verify` reads that header (schema_of(gen) >= CHAINED_SCHEMA) to tell a chained
    #     generation from the pre-F prefix it must NOT call tamper. The bump is therefore
    #     load-bearing, not cosmetic — FRf15 reds LGR-03 by reverting it alone.
    #
    # The comm bump touches NO golden: comm.jsonl is F/E journal-dir state, not a CMP-frozen
    # artifact, and existing comm:1 lines on disk are never rewritten.
    assert schema.KNOWN == {
        "mapping": schema.BASELINE,
        "heartbeat": schema.BASELINE,
        "yolo": schema.BASELINE,
        "bus": schema.BASELINE,
        "journal": schema.BASELINE,
        # INB: born AT baseline, so its writer stamps nothing and no golden can move. The
        # forward-refuse still matters for it more than for a read-only artifact, because the
        # inbox DRAIN rewrites (clears) the file -- parsing a generation we do not understand
        # and then deleting it would destroy a newer cct's undelivered mail.
        "inbox": schema.BASELINE,
        # OBX (#99): born at baseline too. The same forward-refuse argument as the inbox, and
        # sharper: a replay RE-TYPES what it parses, so a misread row would be a duplicate
        # keystroke into a live pane, not just a lost file.
        "outbox": schema.BASELINE,
        # DBQ (#122): the op line's `dbq` field and the write-queue rows. Born at baseline. The
        # forward-refuse runs on the PRIMARY against a client's op: a newer client's op shape is
        # refused rather than applied half-understood (DESIGN-DB §3.2, DB-25).
        "dbq": schema.BASELINE,
        "identity": 2,
        "comm": 2,
    }


def test_c2_cert_shaped_mapping_parses(monkeypatch):
    # a cert/old-bash mapping record (NO schema field) must pass the reader check + carry
    # schema 1 — the C2 "legacy artifacts valid forever" guarantee at the framework level.
    cert_mapping = {"tmux_name": "api-dev", "uuid": "abc", "cwd": "/w", "engine": "claude"}
    schema.check(cert_mapping, "mapping")  # does not raise
    assert schema.schema_of(cert_mapping) == 1
    assert schema.stamp(cert_mapping, "mapping") is cert_mapping  # unchanged on write, too


# ── read-hook forward-refuse + C2 baseline-parses (via real artifacts) ────────
def test_mapping_load_forward_refuses_newer(iso):
    # a mapping written by a FUTURE cct (schema > known) -> the reader refuses loudly (VER-03).
    from cct import mapping

    nm = iso.name("ver-fwd")
    iso.write_mapping(nm, uuid="u1", engine="claude", schema=99)
    with pytest.raises(CctError, match="schema 99"):
        mapping.load(iso.cfg, nm)


def test_mapping_load_baseline_schemaless_parses(iso):
    # C2: a cert/old-bash mapping (NO schema field) parses fine and stays schema-less.
    from cct import mapping

    nm = iso.name("ver-base")
    iso.write_mapping(nm, uuid="u1", engine="claude")
    m = mapping.load(iso.cfg, nm)
    assert m and m["uuid"] == "u1" and "schema" not in m


def test_heartbeat_read_forward_refuses_newer(iso):
    import json
    import os

    from cct import heartbeat

    os.makedirs(iso.cfg.hb_dir, exist_ok=True)
    p = os.path.join(iso.cfg.hb_dir, "x.json")
    with open(p, "w") as fh:
        json.dump({"pid": 1, "schema": 5}, fh)  # a newer hb state file
    with pytest.raises(CctError, match="schema 5"):
        heartbeat._read_state(p)
