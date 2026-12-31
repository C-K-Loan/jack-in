"""VIS-LEDGER (#41), the comm ledger: a blocked inbound must not be invisible to its TARGET.

A send that cannot be delivered (dialog, usage-capped, needs-login, a human's draft in the way)
tells the sender and the target nothing; the field case was an agent that "looked dead for 2h
and wasn't". This records the bounce where the TARGET can find it.

Shape, all so FED-F's adoption was purely ADDITIVE: ``{map_dir}/journal/comm.jsonl`` is a
sibling of ``identity.jsonl`` with the identical ``op:"generation"`` header; ``prev_sha256``
and ``txn`` were reserved and are filled by F1, which opens a FRESH generation on its first
write (a chain cannot be back-filled over an append-only prefix; `cct verify` reports the old
prefix as an UNCHAINED LEGACY GENERATION, not tamper); a DIGEST AND A HEAD, never the body.
Read paths are read-only; auto-inject and auto-expiry were both rejected by the architect.
"""

from __future__ import annotations

import hashlib
import os
import sys
import time
import uuid
from typing import TYPE_CHECKING, Any

from . import journal, privdirs, schema
from .jsonio import append_jsonl_seq

if TYPE_CHECKING:
    from .config import Config

COMM_FILE = "comm.jsonl"  # sibling of journal.JOURNAL_FILE, same dir, same header
KIND_BLOCKED = "inbound-blocked"
HEAD_CHARS = 80  # enough to recognise the message, far short of storing it
CHAINED_SCHEMA = 2  # comm:2 = an F1 generation, every line carrying prev_sha256

__all__ = [
    "CHAINED_SCHEMA",
    "COMM_FILE",
    "KIND_BLOCKED",
    "chain_field",
    "comm_path",
    "enabled",
    "ensure_chained_generation",
    "mint_txn",
    "read_blocked",
    "record_blocked",
]


def mint_txn() -> str:
    """A fresh per-send transaction id (uuid4 hex).

    Minted at CLI ENTRY so one invocation is one transaction across every leg it fans out
    to. A txn exists on disk only once a leg carries it (F1b).
    """
    return uuid.uuid4().hex


def chain_field(prev_line: bytes) -> dict[str, Any]:
    """The hash-chain field for a record whose PHYSICAL predecessor is ``prev_line``.

    Runs IN-LOCK as ``append_jsonl_seq``'s ``fields_from_prev`` seam and hashes the previous
    line's RAW BYTES, torn fragments included (`journal.physical_lines` reproduces the same
    sequence for `cct verify`). A generation's first record chains over the header.
    """
    return {"prev_sha256": hashlib.sha256(prev_line).hexdigest()}


def enabled(cfg: Config) -> bool:
    """True unless CCT_COMM_LEDGER is literally "off" (the ids/journal kill-switch pattern)."""
    return (cfg.env.get("CCT_COMM_LEDGER") or "").strip().lower() != "off"


def comm_path(cfg: Config) -> str:
    """Absolute path of the active comm-ledger segment (READ-ONLY: no mkdir here)."""
    return os.path.join(cfg.journal_dir, COMM_FILE)


def ensure_chained_generation(cfg: Config) -> None:
    """Open a FRESH generation the first time F1 writes into a pre-F (comm:1) file.

    Idempotent: once the active generation is comm:2 this is a no-op. A generation a NEWER cct
    opened refuses: an old-format line in it would read as tamper there.
    """
    gen = journal.active_generation(comm_path(cfg))
    schema.check(gen or {}, "comm")
    if gen is not None and schema.schema_of(gen) >= CHAINED_SCHEMA:
        return
    journal.open_generation(comm_path(cfg), "comm")


def record_blocked(
    cfg: Config,
    *,
    sender: str,
    target: str,
    reason: str,
    rc: int,
    text: str,
    txn: str = "",
    party: str = "",
) -> int | None:
    """Record ONE bounced inbound. Returns its seq, or None when disabled/unwritable.

    NEVER FATAL: the send already failed for its own reason, and losing the note about it is
    less bad than replacing that reason with a ledger error. ``txn`` (F1b) rides only when
    the caller has one. ``party``: the proven sender when ``sender`` is only a claim (stamp only).
    """
    if not enabled(cfg):
        return None
    body = text or ""
    event: dict[str, Any] = {
        "kind": KIND_BLOCKED,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "from": sender,
        "to": target,
        "reason": reason,
        "rc": rc,
        "text_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "text_head": body[:HEAD_CHARS],
        "host": cfg.host_label,
    }
    if txn:
        event["txn"] = txn
    from . import privacy  # local: privacy's imports reach back to the ledger

    event.update(privacy.stamp(cfg, sender, target, party))
    try:
        privdirs.makedirs(cfg.journal_dir)
        journal.ensure_generation_at(comm_path(cfg), "comm")
        ensure_chained_generation(cfg)
        seq, _prev = append_jsonl_seq(
            comm_path(cfg), schema.stamp(event, "comm"), fields_from_prev=chain_field
        )
    except Exception as e:  # noqa: BLE001 deliberately blind
        # A LEDGER FAILURE NEVER BLOCKS A SEND (plan F): widened from OSError because the
        # in-lock chain seam can fail in new ways; a chain bug must degrade to "bounce not
        # recorded", never to "your send blew up". Warn loudly (LOG-03 pattern).
        sys.stderr.write(
            f"cct: WARNING — comm-ledger write failed ({e}); the send's own result stands "
            f"but this bounce was NOT recorded in {comm_path(cfg)}\n"
        )
        return None
    return seq


def read_blocked(cfg: Config, target: str, limit: int = 5) -> list[dict[str, Any]]:
    """The most recent bounced inbounds FOR `target`, newest last. Read-only, tail-bounded."""
    try:
        with open(comm_path(cfg), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 64_000))
            tail = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in tail:
        rec = journal.parse_line(line.encode("utf-8"))  # torn/partial lines -> None, skipped
        if rec and rec.get("kind") == KIND_BLOCKED and rec.get("to") == target:
            out.append(rec)
    return out[-limit:]
