"""FED-F/F1, `cct verify chain`: is the journal directory's recorded history intact?

Read-only, on demand. Three answers, because "different from expected" has three causes:
TAMPER (a chained line edited or deleted: a stored ``prev_sha256`` stops matching, or a seq
is missing mid-file; neither can come from a crash, a lost write or a restore), HARD
truncation (a record claims a ``journal_seq`` the journal does not reach) and SOFT rollback
(a record with no ``journal_seq`` and no event: an older binary's or knob-off write, a gap
in knowledge, not evidence).

THE CHAIN'S UNIT IS THE PHYSICAL LINE: ``jsonio.append_jsonl_seq`` hashes the previous raw
line, torn fragments included, so this walks ``journal.physical_lines``, never parsed
events; a parsed-event verifier would report tamper on exactly the files whose torn tail was
repaired correctly. Each ``op:"generation"`` header resets the chain; a pre-F ``comm:1``
prefix carries no ``prev_sha256`` and is reported as an UNCHAINED LEGACY GENERATION.
"""

from __future__ import annotations

import hashlib
import os
from typing import TYPE_CHECKING, Any

from . import journal, ledger, schema
from .errors import EXIT_OK, EXIT_TAMPER

if TYPE_CHECKING:
    from typing import TextIO

    from .config import Config

__all__ = ["chain_findings", "seal_findings", "verify_chain"]


def chain_findings(path: str) -> tuple[list[str], int]:
    """``(problems, chained_line_count)`` for one journal file. Empty list = intact.

    The count says what was covered, so a caller can tell "verified clean" from "nothing
    was chained".
    """
    lines = journal.physical_lines(path)
    problems: list[str] = []
    chained = False
    checked = 0
    for i, raw in enumerate(lines):
        rec = journal.parse_line(raw)
        if rec is not None and rec.get("op") == "generation":
            chained = schema.schema_of(rec) >= ledger.CHAINED_SCHEMA
            continue
        if not chained:
            continue  # legacy generation: no chain to check, and that is not a finding
        if rec is None:
            continue  # torn fragment: no field of its own, but it IS the next line's predecessor
        want = hashlib.sha256(lines[i - 1]).hexdigest()
        have = rec.get("prev_sha256")
        where = f"line {i + 1} (seq {rec.get('seq', '?')})"
        if have is None:
            problems.append(f"{where}: prev_sha256 MISSING inside a chained generation")
        elif have != want:
            problems.append(
                f"{where}: prev_sha256 MISMATCH (stored {str(have)[:12]}…, "
                f"computed {want[:12]}…) — the line before it was altered"
            )
        else:
            checked += 1
    return problems, checked


def seal_findings(cfg: Config, *, deep: bool = False) -> tuple[list[str], int]:
    """``(problems, sealed_segment_count)`` for the identity journal's seal chain.

    Default cost is O(seals) + the active segment's first lines: the seal chain (each seal's
    ``prev_seal_sha256``, and ``first_seq == previous last_seq + 1``) and the active segment's
    carried header (``seq_base``, ``prev_segment_sha256``, ``prev_seal_sha256``, first seq), and
    one existence check per sealed segment file, which is never opened.
    ``deep`` also re-hashes every sealed segment against its seal (journal/ or journal/archive/).
    A crash between the seal line and the rename leaves the active file byte-identical to the
    sealed one, and a crash after the rename leaves no active file: neither is a finding.

    Agents keep writing while this runs, so a rotation may finish between two reads and an old
    seal is then compared with the new active file. A finding counts only when the seals are the
    same before and after; otherwise everything is read again. A clean pass needs no second look.
    """
    while True:
        seals = journal._seal_lines(cfg)  # noqa: SLF001 — the one reader
        try:
            problems = _seal_problems(cfg, seals, deep=deep)
        except FileNotFoundError:  # `cct journal prune` moved a segment about to be hashed
            continue
        if not problems or journal._seal_lines(cfg) == seals:  # noqa: SLF001
            return problems, len(seals)


def _seal_problems(
    cfg: Config, seals: list[tuple[dict[str, Any], bytes]], *, deep: bool
) -> list[str]:
    problems: list[str] = []
    prev_last, prev_raw = 0, b""
    for seal, raw in seals:
        n = seal["segment"]
        want = hashlib.sha256(prev_raw).hexdigest() if prev_raw else ""
        if seal.get("prev_seal_sha256", "") != want:
            problems.append(
                f"seal {n}: prev_seal_sha256 MISMATCH — a seal line was altered or removed"
            )
        first = seal.get("first_seq")
        if first != prev_last + 1:
            reused = isinstance(first, int) and first <= prev_last
            problems.append(
                f"seal {n}: first_seq {first} != {prev_last + 1} — "
                + ("seq numbers were used twice" if reused else "a sealed segment is missing")
                + " between seals"
            )
        path = _segment_file(cfg, seal)
        if not path:
            problems.append(f"segment {n}: MISSING (not in journal/ or journal/archive/)")
        elif deep and path != journal.journal_path(cfg):  # that one was just hashed
            problems += _segment_findings(path, seal)
        prev_last, prev_raw = int(seal.get("last_seq") or 0), raw
    if seals:
        problems += _active_findings(cfg, seals[-1][0], prev_raw)
    return problems


def _segment_file(cfg: Config, seal: dict[str, Any]) -> str:
    """Where the sealed segment's bytes are now, or "" when they are gone.

    A seal whose rename has not happened (yet, or ever: a crash) still has them in the active
    file. The segment paths are looked at again after that, for a rotation finishing meanwhile.
    """
    n = int(seal["segment"])
    sealed = [journal.segment_path(cfg, n, archived=archived) for archived in (False, True)]
    if not any(map(os.path.exists, sealed)) and journal._is_interrupted(cfg, seal):  # noqa: SLF001
        return journal.journal_path(cfg)
    return next(filter(os.path.exists, sealed), "")


def _segment_findings(path: str, seal: dict[str, Any]) -> list[str]:
    with open(path, "rb") as fh:
        data = fh.read()
    if hashlib.sha256(data).hexdigest() != seal.get("sha256"):
        return [f"segment {seal['segment']}: sha256 MISMATCH — the sealed segment was altered"]
    return []


def _active_findings(cfg: Config, last: dict[str, Any], last_raw: bytes) -> list[str]:
    path = journal.journal_path(cfg)
    if not os.path.exists(path) or journal._is_interrupted(cfg, last):  # noqa: SLF001
        return []  # the two crash windows around the rename: healed by the next append
    gen = journal.active_generation(path)
    if gen is None:
        return []  # a header that tore: healed by the next append
    problems = []
    for key, want in (
        ("seq_base", last["last_seq"]),
        ("prev_segment_sha256", last["sha256"]),
        ("prev_seal_sha256", hashlib.sha256(last_raw).hexdigest()),
    ):
        if gen.get(key) != want:
            problems.append(f"active segment header: {key} does not match the last seal")
    seqs = journal._seqs_at(path)  # noqa: SLF001
    if seqs and seqs[0] != int(last["last_seq"]) + 1:
        problems.append(
            f"active segment starts at seq {seqs[0]}, expected {int(last['last_seq']) + 1}"
        )
    return problems


def verify_chain(cfg: Config, out: TextIO, *, deep: bool = False) -> int:
    """`cct verify chain` body: 0 when everything checks out, 7 (EXIT_TAMPER) when it does not.

    #59: it used to answer 3, the RETRYABLE send code, and a script treating 3 as "try again"
    would re-run a verification that can only say the same thing. 7 is its own word: the
    ledger is wrong, not the delivery.

    READ-ONLY by contract (DOC-04) — it creates no directories and persists no high-water.
    """
    ok = True
    comm = ledger.comm_path(cfg)
    problems, checked = chain_findings(comm)
    gen = journal.active_generation(comm)
    if gen is None:
        print("comm ledger chain    : no ledger yet", file=out)
    elif schema.schema_of(gen) < ledger.CHAINED_SCHEMA:
        print(
            "comm ledger chain    : unchained legacy generation (pre-F1) — nothing to check",
            file=out,
        )
    else:
        ok &= not problems
        print(
            f"comm ledger chain    : {'INTACT' if not problems else 'BROKEN'} "
            f"({checked} chained line(s) checked)",
            file=out,
        )
        for p in problems:
            print(f"  tamper: {p}", file=out)

    for label, path in (("comm ledger", comm), ("identity journal", journal.journal_path(cfg))):
        gap = journal.seq_gap_at(path)
        ok &= gap is None
        print(
            f"{label + ' seq':21}: {'contiguous' if gap is None else f'GAP at seq {gap} (tamper)'}",
            file=out,
        )

    seal_problems, sealed = seal_findings(cfg, deep=deep)
    if sealed:
        ok &= not seal_problems
        scope = (
            "all sealed segments re-hashed"
            if deep
            else "seal chain + active header + segment files present"
        )
        print(
            f"identity journal seals: {'INTACT' if not seal_problems else 'BROKEN'} "
            f"({sealed} sealed segment(s); {scope})",
            file=out,
        )
        for p in seal_problems:
            print(f"  tamper: {p}", file=out)

    hard, soft = _record_findings(cfg)
    ok &= not hard
    print(
        f"journal tail consist.: "
        f"{'ok' if not hard else f'{len(hard)} record(s) journal_seq > tail (HARD truncation)'}",
        file=out,
    )
    if soft:
        # SOFT is reported and does NOT fail the run: a record with no journal_seq and no
        # event is the ordinary shape of an older binary's write, or of the knob-off window.
        # Failing on it would train the operator to ignore this tool's verdict.
        print(f"rollback gaps        : {len(soft)} record(s) predate the journal (SOFT)", file=out)
    if not ok:
        print(
            "\ncct verify: history is NOT intact. A chain break or a mid-file seq gap cannot be "
            "caused by a crash, a lost write, or a restore — investigate who rewrote the file.",
            file=out,
        )
    return EXIT_OK if ok else EXIT_TAMPER


def _record_findings(cfg: Config) -> tuple[list[str], list[str]]:
    """``(hard, soft)`` cct_uuids, classified by `journal.classify_record`, the ONE rule.

    Records first, journal second: a write is journaled BEFORE its record, so a record read here
    is covered by the later tail. The other order called every write in between a truncation.
    """
    from . import ids as ids_mod

    records = list(ids_mod.iter_raw_records(cfg))
    tail = journal.tail_seq(cfg)
    named = {
        str(e.get("cct_uuid")) for e in journal.read_events(cfg) if e.get("cct_uuid") is not None
    }
    hard, soft = [], []
    for cid, rec in records:
        verdict = journal.classify_record(rec, tail, has_event=cid in named)
        if verdict == "HARD":
            hard.append(cid)
        elif verdict == "SOFT":
            soft.append(cid)
    return hard, soft
