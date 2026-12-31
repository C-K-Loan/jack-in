"""Schema stamps on cct's on-disk records (feature 49). External readers parse these files.

The stamp is the optional int field "schema". BASELINE = 1. KNOWN, the highest schema this
binary reads, per kind: mapping 1, heartbeat 1, yolo 1, bus 1, journal 1, identity 2 (the
ids/<cct_uuid>.json record), comm 2 (a hash-chained ledger generation). Any other kind is 1.
schema_of(rec): int(rec["schema"]); missing, None or a value int() rejects is BASELINE, never
newer; "5" is 5. An infinite one (JSON 1e999) is newer than anything, so check() refuses it.
check(rec, kind): FORWARD-REFUSE. Raises CctError with rc 3 (EXIT_FAILED) iff schema_of(rec) >
KNOWN[kind]; the message names the kind and both numbers and says to upgrade cct (exact text
pinned in test_cov_schema). A schema-less record always passes. The refusal is permanent for that
record, yet errors.py defines rc 3 as retryable and forbids it for a permanent refusal (AT-06): a
known conflict, DEFECTS D6 (this raise is schema.py:68 at b6c09b0).
stamp(rec, kind): at BASELINE returns rec itself with no field, so baseline writers stay
byte-identical (bus, mapping, heartbeat, journal); past BASELINE a copy with "schema" =
KNOWN[kind], appended last unless the key is already there. So for the stamped kinds (identity,
comm) a record whose schema int() rejects reads as BASELINE, passes check, and stamp()
overwrites that schema with KNOWN[kind] (DEFECTS D9). Bumping a kind starts stamping it.
No caller passes kind "yolo"; its entry equals the default.
"""

from __future__ import annotations

import sys
from typing import Any

from .errors import failed

__all__ = ["BASELINE", "KNOWN", "check", "schema_of", "stamp"]

BASELINE = 1

# identity 1 is the legacy <name>.json mapping, 2 the ids/<cct_uuid>.json record. The 1->2
# step re-keys the store (a new filename), which cct/ids.py does.
KNOWN: dict[str, int] = {
    "mapping": 1,
    "heartbeat": 1,
    "yolo": 1,
    "inbox": 1,  # INB: on-wake parked message rows
    "outbox": 1,  # #99: in-flight send journal rows (cct/outbox.py)
    # dbq 1: the DB op line (`dbq` field) and the write-queue journal rows (cct/db.py, cct/dbq.py).
    # The primary forward-refuses an op from a NEWER client the same way a reader refuses a newer
    # file: it would otherwise apply a mutation whose shape it cannot validate (DESIGN-DB §3.2).
    "dbq": 1,
    "bus": 1,
    "identity": 2,
    "journal": 1,  # identity-journal event lines
    # comm 2: every line carries prev_sha256 over the previous physical line. A comm 1 prefix
    # stays valid, and `cct verify` reports it as an unchained legacy generation, not tamper.
    "comm": 2,
}


def schema_of(rec: dict[str, Any]) -> int:
    """The record's schema; missing, None or a value int() rejects is BASELINE, never newer."""
    try:
        return int(rec.get("schema", BASELINE))
    except (TypeError, ValueError):
        return BASELINE
    except OverflowError:  # Infinity: no version of cct wrote it, so refuse rather than guess
        return sys.maxsize


def check(rec: dict[str, Any], kind: str) -> None:
    """FORWARD-REFUSE: raise (rc 3) iff the record's schema is strictly newer than KNOWN."""
    have = schema_of(rec)
    known = KNOWN.get(kind, BASELINE)
    if have > known:
        raise failed(
            f"cct: this {kind} artifact is schema {have}, but this cct understands only up to "
            f"schema {known}. Upgrade cct to read it — refusing to parse or rewrite a newer "
            f"format (a downgrade could corrupt it)."
        )


def stamp(rec: dict[str, Any], kind: str) -> dict[str, Any]:
    """The record itself at BASELINE; past it, a copy carrying "schema": KNOWN[kind]."""
    known = KNOWN.get(kind, BASELINE)
    if known <= BASELINE:
        return rec
    out = dict(rec)
    out["schema"] = known
    return out
