"""Message bus (C1). Append-only JSONL; byte-schema frozen (CMP-01/02).

Field order ts/from/to/project/priority/kind/text; ts UTC %Y-%m-%dT%H:%M:%SZ;
json.dumps default separators + ensure_ascii=True; flock append; one line.
`to` is the SESSION NAME for send/reap kinds — channel only for dm (fixture D4).
`text` carries the RAW message (no [from] attribution prefix — D2 in fixtures).
Never fatal: a bus failure must not break the operation that logged it.
"""

from __future__ import annotations

import calendar
import contextlib
import fcntl
import json
import os
import re
import sys
import time
from typing import TYPE_CHECKING

from . import errlog
from .jsonio import append_jsonl

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import IO

    from .config import Config

__all__ = ["generations", "log_message", "open_generations"]


def stamp() -> str:
    """The bus timestamp, single-sourced so a CALLER-SUPPLIED stamp cannot drift from `ts`.

    `typed_ts` is produced by the send path at injection time and compared against `ts` by
    readers, so the two must share one format and one clock. Two strftime calls in two modules
    is exactly the drift this exists to prevent.
    """
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


MAX_BYTES = 32 << 20  # rotate the bus past this (GRW), keep it all; CCT_BUS_MAX_BYTES overrides


def _cap(cfg: Config) -> int:
    try:
        return max(1, int(cfg.env.get("CCT_BUS_MAX_BYTES") or MAX_BYTES))
    except ValueError:
        return MAX_BYTES


def segment_path(cfg: Config, n: int) -> str:
    """Path of kept segment `n`: `messages.000001.jsonl` beside `messages.jsonl` (journal names)."""
    stem, ext = os.path.splitext(cfg.bus)
    return f"{stem}.{n:06d}{ext}"


def _segments(cfg: Config) -> list[int]:
    """The numbers of the kept segments on disk, oldest first; no bus folder is none.

    Any other listing failure RAISES: "cannot see them" must never read as "there are none", or
    the numbering would start over on top of the oldest history.
    """
    stem, ext = os.path.splitext(os.path.basename(cfg.bus))
    name = re.compile(re.escape(stem) + r"\.(\d{6,})" + re.escape(ext))
    try:
        found = [name.fullmatch(f) for f in os.listdir(os.path.dirname(cfg.bus) or ".")]
    except FileNotFoundError:
        return []
    return sorted(int(m.group(1)) for m in found if m)


def generations(cfg: Config) -> list[str]:
    """Every bus file on disk, OLDEST FIRST: the kept segments, `<bus>.1`, the active bus.

    Raises OSError when the segments cannot be listed: a backup or an import must not go on short.
    """
    paths = [segment_path(cfg, n) for n in _segments(cfg)]
    return [p for p in (*paths, cfg.bus + ".1", cfg.bus) if os.path.isfile(p)]


def _inodes(cfg: Config, failed: list[OSError]) -> list[tuple[str, int]]:
    """(path, inode) of every generation: what a rotation changes.

    A failed listing goes in `failed`; `<bus>.1` and the active bus need none, so they stay.
    """
    try:
        paths = generations(cfg)
    except OSError as e:
        failed.append(e)
        paths = [cfg.bus + ".1", cfg.bus]
    out = []
    for p in paths:
        with contextlib.suppress(OSError):  # moved since the listing: the next look differs
            out.append((p, os.stat(p).st_ino))
    return out


def _open(path: str, failed: list[OSError]) -> list[tuple[str, IO[bytes]]]:
    """[(path, open file)], or [] with the error added to `failed`."""
    try:
        return [(path, open(path, "rb"))]  # the caller closes it
    except OSError as e:
        failed.append(e)
        return []


@contextlib.contextmanager
def open_generations(cfg: Config, *, strict: bool = False) -> Iterator[list[tuple[str, IO[bytes]]]]:
    """(path, open file) of every generation, oldest first, as ONE consistent set.

    A rotation renames files, so a reader that opened them one by one could show a generation
    twice and miss another. All are opened up front, and again when the names moved meanwhile.
    What cannot be listed or opened is left out and named on stderr; `strict` raises instead.
    """
    while True:
        failed: list[OSError] = []
        before = _inodes(cfg, failed)
        opened: list[tuple[str, IO[bytes]]] = []
        try:
            for path, _ino in before:
                opened += _open(path, failed)
            if _inodes(cfg, []) == before:
                if failed and strict:
                    raise failed[0]
                for err in failed:
                    print(f"cct: part of the bus history is not shown: {err}", file=sys.stderr)
                yield opened
                return
        finally:
            for _path, fh in opened:
                fh.close()


def _move_new(src: str, dst: str) -> None:
    """Rename `src` to a name that does NOT exist yet; FileExistsError when it does.

    ONLY under the bus flock: no other rotation runs, so the name reserved here (O_EXCL) stays
    ours until the rename replaces that empty reservation, or until it is taken back. A crash in
    between leaves an empty file and `src` where it was.
    """
    os.close(os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        os.rename(src, dst)
    except OSError:
        os.unlink(dst)  # our own empty reservation
        raise


def rotate_if_big(cfg: Config) -> bool:
    """Move an over-cap bus to `<bus>.1`; True if it did. NOTHING is ever replaced or deleted.

    The bus is history (X38): the generation that was `<bus>.1` first becomes the next numbered
    segment (`segment_path`, the identity journal's scheme), so every message stays on disk and
    `.1` stays what C1 promises its byte-offset readers: the newest rotated generation. The size
    is RE-CHECKED under the same flock `append_jsonl` takes, on the file we are about to move, so
    two writers that both saw it big rotate once. An appender that opened the old inode before
    the move lands its line in `.1`: nothing is lost. A crash between the two renames leaves no
    `.1` and a still over-cap bus: the next write rotates it.

    Both moves refuse a name that exists (`_move_new`), and a rotation that cannot list the
    segments, or cannot move, does not happen: the bus grows on, and one errors row and one
    stderr line an hour say why.
    """
    cap = _cap(cfg)
    try:
        if os.path.getsize(cfg.bus) <= cap:
            return False
        with open(cfg.bus, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                if os.fstat(fh.fileno()).st_size <= cap or not os.path.samestat(
                    os.fstat(fh.fileno()), os.stat(cfg.bus)
                ):
                    return False
                following = segment_path(cfg, max(_segments(cfg), default=0) + 1)
                older = cfg.bus + ".1"
                if os.path.exists(older):
                    _move_new(older, following)
                _move_new(cfg.bus, older)
                return True
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
    except FileNotFoundError:
        return False  # no bus yet, or another writer rotated it while this one waited
    except OSError as e:  # best effort: a rotation that cannot happen never fails a delivery
        why = f"the bus is over its cap but was not rotated, nothing is lost: {e}"
        if errlog.note(cfg, "bus", "rotation-skipped", why, throttle_s=3600):
            print(f"cct: WARNING — {why}", file=sys.stderr)
        return False


def log_message(
    cfg: Config,
    frm: str,
    to: str,
    project: str,
    priority: str,
    kind: str,
    text: str,
    status: str = "",
    target_state: str = "",
    typed_ts: str = "",
    confirm: str = "",
    provenance: str = "",
    receipt: str = "",
    extra: dict[str, str] | None = None,
    party: str = "",
) -> None:
    """Append one bus record; a write failure warns loudly but is never fatal.

    `status` ('delivered-unconfirmed') is ADDITIVE and appended AFTER text, like `via`, so a
    normal record stays byte-identical to the frozen C1 golden (CMP-01/02).

    `target_state` and `confirm` are additive the SAME way, written only when non-empty, which is
    what keeps CMP-01's vendored-writer comparison (six positional args, no extras) byte-identical.
    They answer two questions one status value was being made to carry:
      * typed_ts — when the payload was TYPED, stamped by the caller at injection time rather
        than here. `ts` is written when this function runs, i.e. AFTER the attempt loop and
        obs.close(), so it is a COMPLETION time: the spread between two `ts` values carries each
        send's verify duration and can be NEGATIVE. test_brc_02 asserts that a throttled
        broadcast injects SEQUENTIALLY, which is a statement about typing, and reading it off
        completion times made it fail on untouched code (`assert 1.0 >= 2`). Same typing-time
        basis as target_state below, which is the precedent this follows.
      * target_state — classify()'s verdict at the moment of TYPING (idle, idle_bg, cooking, ...).
        Nothing can reconstruct this later, which is why it is the one to keep if only one is kept:
        without it, "delivered to an idle_bg pane" is not countable and the IDLE-BG unit has no
        numerator. The first probe landed on a pane that was plain idle, i.e. proved
        nothing about idle_bg.
      * confirm — what the confirmation step actually OBSERVED (confirmed / queued / removed /
        unknown). All three of the reviewer's sends to the architect today recorded
        delivered-unconfirmed and all three provably arrived, so on a pane with standing background
        shells that status is a CONFIRMATION-DETECTION failure, not a delivery failure — and two
        different defects were sharing one value. rc semantics are unchanged.

    `party`: the PROVEN sender when `frm` is only a claim. It is not shown, it only goes to the
    privacy stamp: a private agent that writes under another name leaves no public row.
    """
    rec: dict[str, str] = {
        "ts": stamp(),
        "from": frm,
        "to": to,
        "project": project,
        "priority": priority,
        "kind": kind,
        "text": text,
    }
    if status:
        rec["status"] = status
    if target_state:
        rec["target_state"] = target_state
    if confirm:
        rec["confirm"] = confirm
    # IDENTITY: which SIGNAL established `from`, additive and after text like the rest. It records
    # SOURCE, not trust (architect ruling), because the uncorroborated sources fail DIFFERENTLY --
    # env residue by staleness or a frozen daemon, a bridge by a spoofed peer, a bare claim by
    # being anyone's say-so. When a row names the wrong agent, "who said this name" is the first
    # audit question and it has to be answerable from the row. ABSENT means the writer did not
    # resolve a sender through the identity ladder, which is not the same as UNKNOWN: unknown is a
    # ladder that ran and could not tell. See cct/provenance.py.
    if provenance:
        rec["provenance"] = provenance
    # LAST IN THE ADDITIVE TAIL, and the position is the contract rather than a preference
    # (cct-rev-lastact, blocker at ff006bf). test_snd.py asserts the tail as an exact ORDERED
    # whole-tail equality -- ["target_state", "confirm", "provenance", "typed_ts"] -- so a field
    # inserted BESIDE target_state fails on both position and length even though it is "after
    # the six base fields". Grouping the two typing-time fields together is a defensible
    # instinct and still wrong: the convention for these is APPEND, other builds read these
    # files, and that is what the vendored-writer comparison exists to protect.
    if typed_ts:
        rec["typed_ts"] = typed_ts
    # #112 PR-3: the pty-host RECEIPT (`written=N echo=observed|placeholder|none echo_ms=M
    # cleared=K`) -- what the kernel accepted and whether the TUI echoed it. Evidence for the
    # operator, decides nothing: rc semantics are the transcript's (DESIGN.md §5). Appended after
    # typed_ts, the additive-tail rule above; absent on every other carrier.
    if receipt:
        rec["receipt"] = receipt
    # M24: free-form additive fields for the SENDER-side `send-outcome` rows (rc, queued_at,
    # settled_at, wait_s). Only that kind passes any, so every other row stays byte-identical.
    if extra:
        rec.update(extra)
    from . import privacy  # local: privacy's imports reach back to the bus

    rec.update(privacy.stamp(cfg, frm, to, party))  # only on a row with a private party
    # shadow-week: additive `via` field, appended AFTER text (CMP-01)
    if cfg.shadow_mark:
        rec["via"] = cfg.shadow_mark
    # VER-02: schema stamp, a NO-OP at baseline so the record stays byte-identical to the golden
    from . import db, schema

    try:
        stamped = schema.stamp(rec, "bus")
        if db.enabled(cfg, "bus"):
            from . import dbbus

            dbbus.append(cfg, stamped)
        else:
            rotate_if_big(cfg)
            append_jsonl(cfg.bus, stamped)
    except OSError as e:
        # LOG-03: a bus write failure never undoes the delivery it records; warn loudly
        sys.stderr.write(
            f"cct: WARNING — bus write failed ({e.strerror or e}); the operation "
            f"stands but its record was NOT logged to {cfg.bus}\n"
        )


def quiet_seconds(cfg: Config, now: float | None = None) -> float | None:
    """Seconds since the LAST bus record, or None when the bus is empty/unreadable.

    STALL-SURFACE: every delivery writes a record, so fleet-wide silence is the cheapest sign
    that nothing is moving. Reads the TAIL only. None is UNKNOWN, never an alarm.
    """
    try:
        with open(cfg.bus, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 4096))
            tail = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(tail):
        try:
            ts = json.loads(line).get("ts")
            stamp = time.strptime(str(ts), "%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
            continue  # a partial tail line, a bare scalar, or a record without a parseable ts
        return max(0.0, (now if now is not None else time.time()) - calendar.timegm(stamp))
    return None
