"""FED-E identity journal — append-only, post-image events keyed by cct_uuid.

The journal is a WRITE-AHEAD log for every store-affecting identity op: the event
(the full record body as written) is appended IMMEDIATELY BEFORE ids.write_record, so a
crash between the two is recoverable by replay (you can reconcile a maybe-applied op; you
cannot reconcile an op you never recorded). Replay = last-post-image-wins per cct_uuid in
seq order -> the ids/ records + rebuilt index CONVERGE. kill/reap/revive are annotation
events (no post-image, excluded from the determinism compare).

Placement: ``<map_dir>/journal/identity.jsonl`` (a deliberate sibling of ids/, not a suffix
accident). Seq lives in the file tail (jsonio.append_jsonl_seq). Kill-switch CCT_JOURNAL
(the ids.enabled "off"-literal pattern). This module holds the enabled/path helpers + the
event model; the mapping/ids hooks (S3) call into it.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import sys
import uuid
from typing import TYPE_CHECKING, Any

from . import privdirs, schema
from .errors import EXIT_BLOCKED, CctError
from .jsonio import (
    append_jsonl_seq,
    locked,
    move_aside,
    read_existing,
    read_json,
    write_json_atomic,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .config import Config

__all__ = [
    "ARCHIVE_DIR",
    "CHECKPOINT_FILE",
    "JOURNAL_FILE",
    "SEALS_FILE",
    "STORE_OPS",
    "CheckpointError",
    "active_generation",
    "append_annotation",
    "append_event",
    "checkpoint_path",
    "checkpoint_problem",
    "classify_record",
    "compact",
    "enabled",
    "journal_path",
    "open_generation",
    "physical_lines",
    "prune",
    "read_events",
    "read_seals",
    "reconcile",
    "replay",
    "rotate",
    "sealed_tail",
    "seals_path",
    "segment_path",
    "seq_gap",
    "seq_gap_at",
    "store_op",
    "tail_seq",
    "tail_seq_at",
    "unreadable_drifts",
]

JOURNAL_FILE = "identity.jsonl"  # the active (un-rotated) segment
SEALS_FILE = "SEALS.jsonl"  # one hash-chained line per sealed segment
ARCHIVE_DIR = "archive"  # `cct journal prune` moves old sealed segments here; cct never deletes
DEFAULT_MAX_BYTES = 16 << 20  # rotate the active segment past this (CCT_JOURNAL_MAX_BYTES)
DEFAULT_KEEP = 4  # sealed segments left in journal/ by prune (CCT_JOURNAL_KEEP)
_TORN_HEADER_BYTES = 4096  # an active segment smaller than this may hold only a torn header
CHECKPOINT_FILE = "checkpoint.json"  # post-image map as of seq N (rotation fast-start base)

# store-affecting ops carry a POST-IMAGE (the full record body) and replay into ids/. An op a
# writer uses but this set lacks is journaled and then silently lost by replay and compact (X8);
# test_journal_ops.py walks every write site against it.
STORE_OPS = frozenset(
    {
        "genesis",
        "spawn",
        "adopt",
        "resume",
        "repoint",
        "rename",
        "account",
        "fleet",
        "tags",
        "role",
        "supersede",
        "archive",
        "unarchive",
        "codex-id",
        "codex-id-drift",
        "opencode-id",
        "headless-register",
    }
)
# annotation ops (kill/reap/revive) are witness-only: no post-image, no store mutation,
# EXCLUDED from the determinism compare. "generation" is the per-file journal_id header.


def store_op(op: object) -> str:
    """`op` if replay knows it, else "repoint": an op from another build must still replay."""
    return op if isinstance(op, str) and op in STORE_OPS else "repoint"


def enabled(cfg: Config) -> bool:
    """True unless CCT_JOURNAL is literally "off" (the ids.enabled kill-switch pattern).

    Off ≡ old-binary window: no journal append, no journal_seq stamped on records — a
    SOFT/rollback-gap class the reconciler heals, never a HARD refusal.
    """
    return (cfg.env.get("CCT_JOURNAL") or "").strip().lower() != "off"


def journal_path(cfg: Config) -> str:
    """Absolute path of the active identity-journal segment (READ-ONLY: no mkdir here)."""
    return os.path.join(cfg.journal_dir, JOURNAL_FILE)


def checkpoint_path(cfg: Config) -> str:
    """Absolute path of the rotation checkpoint (READ-ONLY: no mkdir here)."""
    return os.path.join(cfg.journal_dir, CHECKPOINT_FILE)


_NO_CHECKPOINT: dict[str, Any] = {}  # by identity: "no file", as opposed to a file holding {}


class CheckpointError(CctError):
    """The checkpoint is there but cannot be read (permanent: a human or `compact` acts)."""


def _checkpoint(cfg: Config) -> dict[str, Any]:
    """The checkpoint, `{}` when there is none. One that is there but unreadable RAISES.

    Reading it as empty is how a rotation once replaced it by a checkpoint that had forgotten
    every sealed identity, while `as_of` still claimed to cover them all.
    """
    p = checkpoint_path(cfg)
    ck: Any = None
    why = "no as_of or records in it"
    try:
        ck = read_existing(p, _NO_CHECKPOINT)
    except (OSError, ValueError) as e:
        why = str(e)
    if ck is _NO_CHECKPOINT:
        return {}
    if (
        not isinstance(ck, dict)
        or type(ck.get("as_of")) is not int
        or not isinstance(ck.get("records"), dict)
    ):
        raise CheckpointError(
            f"cct journal: the checkpoint {p} cannot be read ({why}); nothing was rotated,"
            f" pruned or overwritten. `cct journal compact` moves it aside and"
            f" rebuilds it from the segments",
            EXIT_BLOCKED,
        )
    return ck


def checkpoint_problem(cfg: Config) -> str:
    """Why the checkpoint cannot be used ('' when it can, or there is none). Read-only."""
    try:
        _checkpoint(cfg)
    except CheckpointError as e:
        return str(e)
    return ""


def _writer_lock(cfg: Config) -> contextlib.AbstractContextManager[None]:
    """The lock every journal WRITER holds from its first read of the seals to its last byte.

    A lock file beside the journal, because a rotation renames the active segment: a flock on the
    segment does not cover the new file at that path. Without it a writer that read the last seal
    just before a rotation numbered its line from the OLD seal, and one seq was issued twice.
    Not reentrant; taken after the mapping lock, never before it. Readers do not take it.
    """
    return locked(journal_path(cfg))


def compact(cfg: Config) -> int:
    """Fold the journal into a post-image CHECKPOINT (write_json_atomic); return its seq.

    Trivially correct BECAUSE events are post-image: the checkpoint is the last-post-image-wins
    map as of the current tail — a fresh dir holding ONLY the checkpoint replays to the same
    records (the determinism keystone's fast-start base). Incremental: a later compact folds
    the prior checkpoint + newer events. Write-site/`cct journal compact` only, NEVER a read
    path. Under the journal flock: a rotation between reading the old checkpoint and the
    active segment would drop the segment it sealed.

    An UNREADABLE checkpoint is repaired here: the records are rebuilt from the sealed segments
    first, then the old file is moved aside (never overwritten), then the new one is written.
    """
    with _writer_lock(cfg):  # a rotation between the tail and the fold would drop its events
        return _compact(cfg)


def _compact(cfg: Config) -> int:
    n = tail_seq(cfg)
    records = replay(cfg)  # raises, with nothing moved, when the segments cannot rebuild it
    if checkpoint_problem(cfg):
        aside = move_aside(checkpoint_path(cfg))
        print(f"cct journal: unreadable checkpoint moved to {aside}", file=sys.stderr)
    # `ops` = what this fold understood; replay re-folds a checkpoint that skipped some
    write_json_atomic(
        checkpoint_path(cfg), {"as_of": n, "ops": sorted(STORE_OPS), "records": records}
    )
    return n


def _append(cfg: Config, event: dict[str, Any]) -> int:
    """Schema-stamp + append one event via the in-lock seq allocator; return its seq.

    A rotated journal continues its numbering: the floor is the last SEALED seq, and an
    over-cap active segment is sealed first (rotate_if_big); an interrupted seal is finished.
    The caller holds `_writer_lock`: the floor is read before the line is written.
    """
    _finish_interrupted(cfg)
    try:
        rotate_if_big(cfg)
    except CctError as e:  # rotation stops; the event itself still lands in the active segment
        print(f"cct: WARNING: the identity journal was not rotated: {e}", file=sys.stderr)
    seq, _prev = append_jsonl_seq(
        journal_path(cfg), schema.stamp(event, "journal"), seq_floor=sealed_tail(cfg)
    )
    return seq


# ── rotation: seal-and-carry segments (docs/IDENTITY-JOURNAL-ROTATION.md) ─────────────────────


def seals_path(cfg: Config) -> str:
    """Absolute path of the seal chain (READ-ONLY: no mkdir here)."""
    return os.path.join(cfg.journal_dir, SEALS_FILE)


def segment_path(cfg: Config, n: int, *, archived: bool = False) -> str:
    """Path of sealed segment `n` (in journal/, or journal/archive/ once pruned)."""
    base = os.path.join(cfg.journal_dir, ARCHIVE_DIR) if archived else cfg.journal_dir
    return os.path.join(base, f"identity.{n:06d}.jsonl")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _seal_lines(cfg: Config) -> list[tuple[dict[str, Any], bytes]]:
    """Every PARSEABLE seal with its raw line, oldest first (a torn fragment is skipped)."""
    out = []
    for raw in physical_lines(seals_path(cfg)):
        rec = parse_line(raw)
        if rec is not None and isinstance(rec.get("segment"), int):
            out.append((rec, raw))
    return out


def read_seals(cfg: Config) -> list[dict[str, Any]]:
    """The seal records, oldest first."""
    return [rec for rec, _raw in _seal_lines(cfg)]


def _last_seal(cfg: Config) -> tuple[dict[str, Any] | None, bytes]:
    seals = _seal_lines(cfg)
    return seals[-1] if seals else (None, b"")


def sealed_tail(cfg: Config) -> int:
    """The highest seq already sealed away (0 when the journal never rotated)."""
    seal, _raw = _last_seal(cfg)
    return int(seal["last_seq"]) if seal and isinstance(seal.get("last_seq"), int) else 0


def _max_bytes(cfg: Config) -> int:
    try:
        return max(1, int(cfg.env.get("CCT_JOURNAL_MAX_BYTES") or DEFAULT_MAX_BYTES))
    except ValueError:
        return DEFAULT_MAX_BYTES


@contextlib.contextmanager
def _active_lock(cfg: Config) -> Iterator[None]:
    """The SAME flock `append_jsonl_seq` takes on the active segment: held across a whole seal.

    Same inode re-check too: a waiter that opened the file another rotation has just sealed
    would hold a lock nobody else takes.
    """
    privdirs.makedirs(cfg.journal_dir)
    while True:
        with open(journal_path(cfg), "ab+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            if not _same_file(fh.fileno(), journal_path(cfg)):
                continue
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
            return


def _same_file(fd: int, path: str) -> bool:
    try:
        return os.path.samestat(os.fstat(fd), os.stat(path))
    except OSError:
        return False


def _open_segment(cfg: Config, seal: dict[str, Any], seal_raw: bytes) -> None:
    """Start the active segment: a generation header that CARRIES what the last seal proved."""
    open_generation(
        journal_path(cfg),
        extra={
            "seq_base": seal["last_seq"],
            "prev_segment_sha256": seal["sha256"],
            "prev_seal_sha256": _sha(seal_raw),
        },
        seq_floor=int(seal["last_seq"]),
    )


def _finish_seal(cfg: Config, seal: dict[str, Any], seal_raw: bytes) -> None:
    """Steps 4-5 of the seal: move the active file to its segment name, open the next one."""
    dst = segment_path(cfg, int(seal["segment"]))
    os.replace(journal_path(cfg), dst)  # the commit point
    os.chmod(dst, 0o444)
    _open_segment(cfg, seal, seal_raw)


def _is_interrupted(cfg: Config, seal: dict[str, Any]) -> bool:
    """True when the active file is still BYTE-FOR-BYTE the segment the last seal describes."""
    try:
        if os.path.getsize(journal_path(cfg)) != seal.get("bytes"):
            return False
        with open(journal_path(cfg), "rb") as fh:
            return _sha(fh.read()) == seal.get("sha256")
    except OSError:
        return False


def _finish_interrupted(cfg: Config) -> None:
    """Crash window: a seal line exists but the rename never happened (or the header did not).

    Re-derived under the lock, so two writers finish it once. The missing-active-file and
    torn-header windows are healed by `_ensure_generation`, which writes the carried header.
    """
    seal, raw = _last_seal(cfg)
    if seal is None or not _is_interrupted(cfg, seal):
        return
    with _active_lock(cfg):
        seal, raw = _last_seal(cfg)
        if seal is not None and _is_interrupted(cfg, seal):
            _finish_seal(cfg, seal, raw)


def rotate_if_big(cfg: Config) -> bool:
    """Seal the active segment when it is over the cap; True if it did. Under `_writer_lock`."""
    try:
        if os.path.getsize(journal_path(cfg)) <= _max_bytes(cfg):
            return False
    except OSError:
        return False
    return _rotate(cfg, force=False)


def rotate(cfg: Config, *, force: bool = False) -> bool:
    """SEAL the active segment and start the next one; True if it rotated.

    Under `_writer_lock`, so no writer acts on a seal this replaces, and under the segment's own
    flock, so an appender of an older cct build waits too and then (inode re-check in
    ``append_jsonl_seq``) lands in the NEW segment. Order is the crash-safety argument:
    checkpoint, digest, seal line (the intent), rename (the commit point), carried header.
    Every intermediate state is classified by `_finish_interrupted` / `_ensure_generation`.
    """
    if not os.path.exists(journal_path(cfg)):
        return False
    with _writer_lock(cfg):
        return _rotate(cfg, force=force)


def _rotate(cfg: Config, *, force: bool) -> bool:
    with _active_lock(cfg):
        size = os.path.getsize(journal_path(cfg))
        prev, prev_raw = _last_seal(cfg)
        if prev is not None and _is_interrupted(cfg, prev):
            _finish_seal(cfg, prev, prev_raw)  # a seal already stands for these bytes
            return True
        seqs = _seqs_at(journal_path(cfg))
        if not seqs or size == 0 or (not force and size <= _max_bytes(cfg)):
            return False
        _checkpoint(cfg)  # an unreadable one stops the rotation: `compact` repairs, not this
        _compact(cfg)  # the checkpoint subsumes everything about to be sealed
        with open(journal_path(cfg), "rb") as fh:
            data = fh.read()
        seal = {
            "segment": (int(prev["segment"]) if prev else 0) + 1,
            "first_seq": seqs[0],
            "last_seq": seqs[-1],
            "lines": len(physical_lines(journal_path(cfg))),
            "bytes": len(data),
            "sha256": _sha(data),
            "prev_seal_sha256": _sha(prev_raw) if prev else "",
        }
        seal_seq, _prev = append_jsonl_seq(seals_path(cfg), seal)
        sealed = {"seq": seal_seq, **seal}  # exactly the line append_jsonl_seq just wrote
        _finish_seal(cfg, sealed, json.dumps(sealed).encode("utf-8"))
        return True


def prune(cfg: Config, keep: int | None = None) -> list[str]:
    """Move sealed segments older than the newest `keep` into journal/archive/; return the names.

    Explicit, never automatic, never a delete. A segment moves only when the checkpoint already
    subsumes it; the seal stays, so the chain through an archived segment remains checkable.
    An unreadable checkpoint raises and nothing moves.
    """
    if keep is None:
        try:
            keep = int(cfg.env.get("CCT_JOURNAL_KEEP") or DEFAULT_KEEP)
        except ValueError:
            keep = DEFAULT_KEEP
    as_of = int(_checkpoint(cfg).get("as_of", 0))
    seals = read_seals(cfg)
    moved: list[str] = []
    for seal in seals[: max(0, len(seals) - max(0, keep))]:
        src = segment_path(cfg, int(seal["segment"]))
        if int(seal["last_seq"]) > as_of or not os.path.exists(src):
            continue
        dst = segment_path(cfg, int(seal["segment"]), archived=True)
        privdirs.makedirs(os.path.dirname(dst))
        os.replace(src, dst)
        moved.append(os.path.basename(dst))
    return moved


def open_generation(
    path: str,
    schema_kind: str = "journal",
    *,
    extra: dict[str, Any] | None = None,
    seq_floor: int = 0,
) -> str:
    """Append a NEW generation header (freshly minted journal_id) and return that id.

    UNCONDITIONAL — the caller decides when a generation must begin. A file opens with one,
    and gains ANOTHER whenever a writer needs a clean start it cannot get by rewriting
    history: FED-F opens one on its first chained write, because a hash-chain cannot be
    back-filled over the append-only legacy prefix that precedes it.

    A generation header is never itself chained — it STARTS a chain rather than continuing
    one, which is exactly what makes it a usable reset point for `cct verify`.
    """
    journal_id = uuid.uuid4().hex
    append_jsonl_seq(
        path,
        schema.stamp({"op": "generation", "journal_id": journal_id, **(extra or {})}, schema_kind),
        seq_floor=seq_floor,
    )
    return journal_id


def ensure_generation_at(path: str, schema_kind: str = "journal") -> None:
    """Write the line-1 generation header (a minted journal_id) if the file is empty/absent.

    Every journal FILE opens with one ``op:"generation"`` header carrying a fresh journal_id
    (uuid) — rotation/reinstall/reset all mint a new one (the single recovery path). The
    header is seq 1; store/annotation events follow. Replay ignores it.

    PATH-PARAMETERISED so the comm ledger (FED-F's file, written ahead of F by VIS-LEDGER)
    opens with the IDENTICAL header rather than a convention copied alongside it: hub
    ingestion and rotation have to treat every journal file the same way, and two
    implementations of "the same" convention is how they stop being the same.
    """
    try:
        has = os.path.getsize(path) > 0
    except OSError:
        has = False
    if not has:
        open_generation(path, schema_kind)


def physical_lines(path: str) -> list[bytes]:
    """Every non-empty PHYSICAL line of `path`, raw and in file order — torn fragments INCLUDED.

    THE CHAIN'S UNIT IS THE PHYSICAL LINE, NOT THE PARSED EVENT. ``append_jsonl_seq`` hashes
    the previous physical line's raw bytes, and a torn fragment counts: the torn-tail repair
    newline-terminates it first, so the next record chains over the fragment like any other
    line. A verifier walking PARSED events instead would skip those (``parse_line`` returns
    None for them), hash a different sequence than the writer did, and report tamper on
    precisely the files whose torn tail was repaired correctly — crying wolf at the evidence
    that the recovery worked. ``parse_line`` classifies a line; it never decides what the
    chain covers.

    Normalisation matches ``jsonio._tail`` exactly (split on newline, drop empties), because
    "the previous physical line" has to mean the same bytes on both sides of the chain.
    """
    try:
        with open(path, "rb") as fh:
            return [ln for ln in fh.read().split(b"\n") if ln != b""]
    except OSError:
        return []


def active_generation(path: str) -> dict[str, Any] | None:
    """The LAST generation header in `path`, or None when the file has none.

    The chain resets at each generation, so the WRITER (does this file still need a fresh
    one?) and `cct verify` (where does this chain start?) must agree on which header is
    active. One reader, so they cannot disagree.
    """
    last: dict[str, Any] | None = None
    for raw in physical_lines(path):
        rec = parse_line(raw)
        if rec and rec.get("op") == "generation":
            last = rec
    return last


def _ensure_generation(cfg: Config) -> None:
    """The identity journal's generation header (see ensure_generation_at).

    A ROTATED journal's header carries the seal chain (seq_base, prev_segment_sha256,
    prev_seal_sha256), so it is written from the last seal. That also heals both crash windows
    after the commit point: no active file yet, or a header that tore. The caller holds
    `_writer_lock`, so the seal read here is still the last one when the header is written.
    """
    seal, raw = _last_seal(cfg)
    if seal is None:
        ensure_generation_at(journal_path(cfg))
        return
    try:
        size = os.path.getsize(journal_path(cfg))
    except OSError:
        size = 0
    if size == 0 or (size < _TORN_HEADER_BYTES and active_generation(journal_path(cfg)) is None):
        _open_segment(cfg, seal, raw)


def append_event(
    cfg: Config, op: str, cct_uuid: str, post_image: dict[str, Any], **extra: Any
) -> int:
    """Append a STORE-affecting post-image event (WAL: called immediately before write_record).

    ``post_image`` is the full record body AS WRITTEN, minus journal_seq (that is DERIVED at
    replay from this event's own seq — the in-lock circularity resolution). ``extra`` carries
    op-specific annotation (rename: old_name/new_name). Returns the allocated seq; the caller
    stamps it as the record's journal_seq. Refused ops must NOT reach here (H1.3).
    """
    ev = {"op": op, "cct_uuid": cct_uuid, "post_image": post_image, **extra}
    with _writer_lock(cfg):
        _ensure_generation(cfg)
        return _append(cfg, ev)


def append_annotation(cfg: Config, op: str, cct_uuid: str, **extra: Any) -> int:
    """Append a witness-only annotation event (kill/reap/revive).

    No post-image, no store mutation, EXCLUDED from the determinism compare. Monitor and
    lifecycle call this directly.
    """
    with _writer_lock(cfg):
        _ensure_generation(cfg)
        return _append(cfg, {"op": op, "cct_uuid": cct_uuid, **extra})


def parse_line(raw: bytes) -> dict[str, Any] | None:
    """One journal line -> dict, or None if torn/unparseable (verify counts those).

    PUBLIC because the comm ledger reads the same line format — a torn tail must be skipped
    identically in both files, and a second copy of that rule is a second thing to get wrong.
    """
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def read_events(cfg: Config) -> list[dict[str, Any]]:
    """Every PARSEABLE journal line in file (== seq) order; torn/garbage lines skipped."""
    try:
        with open(journal_path(cfg), "rb") as fh:
            return [obj for raw in fh if (obj := parse_line(raw)) is not None]
    except OSError:
        return []


def _all_events(cfg: Config) -> list[dict[str, Any]]:
    """The active segment's events plus every sealed segment before it, back to the first gap.

    A seal whose rename never happened (a crash inside `rotate`) is no gap: its bytes are still
    the active file, which is read already, so the walk goes on to the segments before it.
    """
    out = read_events(cfg)
    for seal in reversed(read_seals(cfg)):
        n = int(seal["segment"])
        path = next(
            (p for a in (False, True) if os.path.exists(p := segment_path(cfg, n, archived=a))), ""
        )
        if not path:
            if _is_interrupted(cfg, seal):
                continue
            break
        out = [ev for raw in physical_lines(path) if (ev := parse_line(raw)) is not None] + out
    return out


def reconcile(cfg: Config, *, apply: bool = False) -> list[dict[str, Any]]:
    """Detect (and, with apply, heal) STALE-MIRROR ghosts from the rename crash window.

    A legacy mirror ``<name>.json`` whose ``cct_uuid`` points at a record whose CURRENT name
    is DIFFERENT is a ghost: the record moved (rename) but this old mirror lingered — two
    names holding one uuid, the exact SPN-15 state the pre-lock rename could produce. The
    DIAGNOSIS pass is pure read-path (no mkdir, no unlink, no journal write — DOC-04). APPLY
    moves each ghost mirror aside and appends a journal-only ``reconcile-drift{kind:stale-mirror}``
    annotation. Idempotent: a ghost moved aside is not re-found, so a re-run of apply
    writes zero bytes (the fix-revert arm).

    Also the repair for an UNREADABLE identity record (file store only): apply moves it aside and
    writes it again from the journal, else from its mirror (``healed`` says whether it could).
    """
    from . import ids as ids_mod
    from . import mapping as mapping_mod

    drifts: list[dict[str, Any]] = []
    for name in mapping_mod.all_names(cfg):
        raw = read_json(mapping_mod.path(cfg, name))
        cid = str(raw.get("cct_uuid") or "") if isinstance(raw, dict) else ""
        if not cid:
            continue
        rec = ids_mod.load_record(cfg, cid)
        rec_name = str(rec.get("name") or "") if isinstance(rec, dict) else ""
        if rec_name and rec_name != name:  # this mirror's uuid's record lives under another name
            drifts.append(
                {
                    "kind": "stale-mirror",
                    "stale_name": name,
                    "cct_uuid": cid,
                    "record_name": rec_name,
                }
            )
    broken = unreadable_drifts(cfg)
    if apply:
        for d in broken:
            if _heal_record(cfg, d):
                d["healed"] = True
                append_annotation(cfg, "reconcile-drift", d["cct_uuid"], kind=d["kind"])
        for d in drifts:
            if _heal_ghost(cfg, d):  # journal-lock (leaf) AFTER the mapping lock — only if healed
                append_annotation(
                    cfg,
                    "reconcile-drift",
                    d["cct_uuid"],
                    kind="stale-mirror",
                    stale_name=d["stale_name"],
                )
    return drifts + broken


def unreadable_drifts(cfg: Config) -> list[dict[str, Any]]:
    """One drift per identity record that cannot be read (none when the DB is the store)."""
    from . import dbmappings
    from . import ids as ids_mod

    if dbmappings.enabled(cfg):
        return []
    return [
        {"kind": "unreadable-record", "cct_uuid": cid, "why": why, "healed": False}
        for cid, why in ids_mod.unreadable_records(cfg)
    ]


def _heal_record(cfg: Config, d: dict[str, Any]) -> bool:
    """Move one unreadable record aside and write it again under the SAME id; True iff healed.

    The journal's last post-image is the newest copy (it is written before the record); the
    mirror stands in when the journal is off, has no event, or cannot be replayed. No copy, no
    change: the unreadable file stays where it is.
    """
    from . import ids as ids_mod
    from . import mapping as mapping_mod

    cid = d["cct_uuid"]
    rec: dict[str, Any] | None = None
    if enabled(cfg):
        try:
            rec = replay(cfg).get(cid)
        except CctError as e:
            print(f"cct journal: using the mirror for {cid}: {e}", file=sys.stderr)
    if rec is None:
        for name in mapping_mod.all_names(cfg):
            m = read_json(mapping_mod.path(cfg, name))
            if isinstance(m, dict) and m.get("cct_uuid") == cid:
                rec = ids_mod.from_legacy(name, m, cid)
    if rec is None:
        return False
    with locked(mapping_mod.path(cfg, str(rec.get("name") or ""))):
        rp = ids_mod.record_path(cfg, cid)
        if not ids_mod.record_problem(rp):
            return False  # somebody repaired it meanwhile: theirs wins
        d["aside"] = move_aside(rp)
        ids_mod.write_record(cfg, {**rec, "cct_uuid": cid})
    return True


def _heal_ghost(cfg: Config, d: dict[str, Any]) -> bool:
    """Re-verify UNDER THE MAPPING LOCK, then move the ghost mirror aside; True iff healed.

    Moved, not deleted: it may hold the only copy of a field that differed.
    F1 (idv2 pre-gate): the diagnosis is a STALE read, and moving a mapping file without
    its lock can destroy a LIVE session's identity — a new session may have spawned under
    ``stale_name`` (a NEW uuid) or the record may have been renamed BACK between the passes,
    exactly during post-crash --apply churn. So re-read under ``locked(mf)`` and move it ONLY
    if it is STILL the same uuid AND the record STILL lives under a different name; otherwise
    SKIP (never touch a live mapping). Lock order stays mapping-lock THEN journal-lock (the
    caller appends the annotation after this returns) — the S3b invariant, no cycle.
    """
    from . import ids as ids_mod
    from . import mapping as mapping_mod

    mf = mapping_mod.path(cfg, d["stale_name"])
    with locked(mf):
        raw = read_json(mf)
        cid = str(raw.get("cct_uuid") or "") if isinstance(raw, dict) else ""
        if cid != d["cct_uuid"]:
            return False  # the mirror changed / was removed under us — leave it
        rec = ids_mod.load_record(cfg, cid)
        if str((rec or {}).get("name") or "") == d["stale_name"]:
            return False  # the record renamed BACK to this name — no longer a ghost
        move_aside(mf, "ghost")
    return True


def _seqs_at(path: str) -> list[int]:
    """Every complete line's seq in `path`, sorted. The ONE seq reader for both journal files.

    PATH-PARAMETERISED for the same reason ``ensure_generation_at`` is: `cct verify` asks the
    seq questions of comm.jsonl that FED-E asks of identity.jsonl, and two implementations of
    "what seqs does this file have" is how the two files start disagreeing about what a gap is.
    """
    return sorted(
        rec["seq"]
        for raw in physical_lines(path)
        if (rec := parse_line(raw)) is not None and isinstance(rec.get("seq"), int)
    )


def tail_seq_at(path: str) -> int:
    """Highest seq present in `path` (0 if empty/absent)."""
    seqs = _seqs_at(path)
    return seqs[-1] if seqs else 0


def seq_gap_at(path: str) -> int | None:
    """The first MISSING seq among `path`'s complete lines, or None if contiguous."""
    seqs = _seqs_at(path)
    for i, s in enumerate(seqs, start=seqs[0] if seqs else 1):
        if s != i:
            return i  # expected i, found s>i -> i is missing
    return None


def tail_seq(cfg: Config) -> int:
    """Highest seq issued: the active segment's tail or the last sealed seq, whichever is higher.

    After a rotation the active file may hold only its header, and a record's journal_seq
    (<= a SEALED seq) must still read as covered, never as a HARD truncation.
    """
    return max(tail_seq_at(journal_path(cfg)), sealed_tail(cfg))


def seq_gap(cfg: Config) -> int | None:
    """The first MISSING seq among the journal's complete lines, or None if contiguous.

    Within a generation seqs are 1..N by construction (torn lines never consume a seq, so
    they leave no gap). A hole = a complete line was DELETED = tamper ALWAYS (not lost-write).
    """
    return seq_gap_at(journal_path(cfg))


def classify_record(record: dict[str, Any], tail: int, *, has_event: bool) -> str:
    """H4 rollback/tamper discriminator for one ids record vs the journal.

    - ``HARD``: record.journal_seq > journal tail -> the record claims a seq the journal
      doesn't have = truncation/tamper (alert/refuse).
    - ``SOFT``: record has NO journal_seq AND no event names its uuid -> rollback gap (the
      old-binary / knob-off window); the reconciler synthesizes reconcile-drift idempotently.
    - ``ok``: otherwise.
    """
    js = record.get("journal_seq")
    if isinstance(js, int) and js > tail:
        return "HARD"
    if js is None and not has_event:
        return "SOFT"
    return "ok"


def _sealed_events(cfg: Config, as_of: int) -> list[dict[str, Any]]:
    """The events of every sealed segment the checkpoint (as of seq `as_of`) does not cover.

    Archived segments count too. Raises when one is missing or altered: a store rebuilt around
    the hole would silently lack the identities in it.
    """
    out: list[dict[str, Any]] = []
    seals = read_seals(cfg)
    first = as_of + 1  # the lowest seq that must still be on disk
    for seal in seals:
        if int(seal["last_seq"]) <= as_of or (seal is seals[-1] and _is_interrupted(cfg, seal)):
            continue  # covered, or still in the active file (sealed, not yet renamed)
        n = int(seal["segment"])
        paths = [segment_path(cfg, n, archived=a) for a in (False, True)]
        p = next((p for p in paths if os.path.exists(p)), paths[0])
        try:
            with open(p, "rb") as fh:
                data = fh.read()
        except OSError as e:
            raise _no_rebuild(cfg, f"segment {p} cannot be read ({e.strerror})") from None
        if _sha(data) != seal.get("sha256"):
            raise _no_rebuild(cfg, f"segment {p} does not match its seal")
        if int(seal["first_seq"]) > first:
            raise _no_rebuild(cfg, f"events {first} to {int(seal['first_seq']) - 1} are missing")
        first = int(seal["last_seq"]) + 1
        out += [ev for raw in data.split(b"\n") if (ev := parse_line(raw)) is not None]
    active = _seqs_at(journal_path(cfg))
    if active and active[0] > first:
        raise _no_rebuild(cfg, f"events {first} to {active[0] - 1} are missing")
    return out


def _no_rebuild(cfg: Config, why: str) -> CctError:
    return CctError(
        f"cct journal: {checkpoint_path(cfg)} does not cover the whole journal and cannot be"
        f" rebuilt: {why}. Nothing was changed; restore that file first",
        EXIT_BLOCKED,
    )


def replay(cfg: Config) -> dict[str, dict[str, Any]]:
    """Reconstruct the ids/ records from the journal (last-post-image-wins per cct_uuid).

    In seq order → crash contradictions CONVERGE. journal_seq is DERIVED (:= the event's
    seq), never read from the post-image. Annotation + generation events don't affect the
    store. A checkpoint that is missing, unreadable or older than the last seal is made up for
    from the sealed segments (`_sealed_events`), never taken as an empty store. An event from a
    newer cct refuses the replay: its post-image may not mean what this version reads.

    A checkpoint folded by a build that did not know every op in STORE_OPS dropped those events
    (X8), so it is only the base: every event still on disk is folded over it again, sealed
    segments included. Not when the journal ends before the checkpoint does (a lost tail): older
    events must not overwrite newer checkpoint records.
    """
    try:
        ck = _checkpoint(cfg)
    except CheckpointError:
        ck = {}  # rebuilt from the segments below
    as_of = int(ck.get("as_of", 0))
    records: dict[str, dict[str, Any]] = dict(ck.get("records", {}))
    events = [*_sealed_events(cfg, as_of), *read_events(cfg)]  # refuses a hole after `as_of`
    if ck and STORE_OPS - set(ck.get("ops") or ()) and tail_seq(cfg) >= as_of:
        as_of, events = 0, _all_events(cfg)
    for ev in events:
        schema.check(ev, "journal")
        seq = ev.get("seq")
        if isinstance(seq, int) and seq <= as_of:
            continue  # already folded into the checkpoint base
        if ev.get("op") not in STORE_OPS or "post_image" not in ev:
            continue  # generation header + annotation events don't replay into ids/
        cid = ev.get("cct_uuid")
        if not cid:
            continue
        rec = dict(ev["post_image"])
        rec["journal_seq"] = seq  # DERIVED metadata, not content
        if (rec.get("archive") or {}).get("state") == "archived":
            records.pop(cid, None)
            continue
        records[cid] = rec  # last write in seq order wins
    return records
