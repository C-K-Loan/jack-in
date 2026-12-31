"""cct inbox — messages PARKED for a dormant target until it wakes (INB).

The human's request: "by default if we send message to a dead agent it wakes him up [keep].
optional flag --on-wake sends the message ONLY when/if agent wakes up... standing list of
updates... chronological... don't over engineer."

STORE: one append-only JSONL per target, `<inbox_dir>/<name>.jsonl`, rows {ts, from, text}.
Append under flock, one line per row, same discipline as the bus — two senders parking for
the same target at once is the expected case on a fleet, not an edge.

WHY A NEW FILE PER TARGET rather than rows in the bus: the drain has to CLEAR what it
delivered, and the bus is an audit log that is never rewritten. A per-target file makes the
drain a rename/unlink instead of a rewrite, and makes "has this target got mail" a stat()
rather than a scan of every message ever sent.

NOT A SCHEDULER. Nothing here polls or wakes anything. A row is written by `send --on-wake`
and read by `drain()`, which runs only on the revive path — so an agent that never wakes
keeps its backlog forever, which is the requested behaviour. What the drain takes out is KEPT in
`<inbox_dir>/archive/<name>.jsonl` (append-only, never read by a drain): no message is deleted.

ensure_ascii=False, unlike the bus: this is a standing list a human reads with `cat` when
wondering what an agent will be told, and the bus's ASCII escaping is there for
byte-compatibility this new store has no history to keep.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import hooks, privdirs
from . import schema as schema_mod
from .display import human_name, is_pane_sender
from .errors import CctError
from .jsonio import append_lines
from .procutil import same_inode as _same_inode

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = ["clear", "drain", "has_mail", "park", "path", "rows"]


def path(cfg: Config, name: str) -> str:
    """The inbox file for `name` (never created as a side effect of asking)."""
    return os.path.join(cfg.inbox_dir, f"{name}.jsonl")


def has_mail(cfg: Config, name: str) -> bool:
    """True iff `name` has parked rows waiting.

    A stat(), deliberately: this is called on EVERY revive, including the common case of a
    target that has never been sent an --on-wake message, and that case must cost nothing.
    An empty file counts as no mail so a half-written drain cannot wedge a revive.
    """
    try:
        return os.path.getsize(path(cfg, name)) > 0
    except OSError:
        return False


def park(
    cfg: Config, name: str, sender: str, text: str, *, from_display: str = "", party: str = ""
) -> str:
    """Append one parked row for `name`; return the file path.

    `party`: the PROVEN sender when `sender` reads `<real> (as <claim>)`, a text the privacy stamp
    cannot place and must not parse.

    flock for the same reason the bus takes it: two agents parking for one dormant target
    concurrently is ordinary on a fleet, and a torn line would be unreadable forever (the
    drain cannot ask the sender to repeat itself).
    """
    import fcntl

    privdirs.makedirs(cfg.inbox_dir)
    rec: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "from": sender,
        "text": text,
    }
    if from_display:
        rec["from_display"] = from_display
    from . import privacy  # local: privacy's imports reach back here

    rec.update(privacy.stamp(cfg, party or sender, name))  # only on a row with a private party
    p = path(cfg, name)
    row = schema_mod.stamp(rec, "inbox")
    try:
        line = json.dumps(row, ensure_ascii=False) + "\n"
        line.encode("utf-8")  # COR: a lone surrogate (surrogateescape'd argv) cannot be written
    except UnicodeEncodeError:
        line = json.dumps(row) + "\n"  # ASCII-escaped: the row survives; json.loads gives it back
    while True:
        with open(p, "a", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            # THE LOCK IS ON AN INODE, THE DRAIN UNLINKS ONE. A drain holds this same lock across
            # read + inject + unlink. A park that opened the file BEFORE the unlink and then
            # waited on the lock wakes up holding a file that no longer has a name: its row
            # would be fsynced into an orphan inode and lost the moment this handle closed,
            # with nothing on disk to say it ever existed (the review's "mail lost mid-drain").
            # So, lock in hand, check that the path still names THIS inode; if not, the drain
            # (or a rename) moved on, and the row belongs in the fresh file at the path.
            if not _same_inode(fh.fileno(), p):
                continue
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())  # a parked message may sit for days; it must survive a reboot
            hooks.emit("inbox", name=name, sender=sender, text=text)  # PLG-01: parked, on disk
            return p


def rows(cfg: Config, name: str) -> list[dict[str, Any]]:
    """Parked rows in FILE ORDER, which is chronological because the store is append-only.

    Sorting by the `ts` field would be WORSE, not better: ts has one-second resolution, so
    two messages parked in the same second would reorder arbitrarily under a sort, while
    append order is the real sequence. ts is for humans reading the file.

    A corrupt line is SKIPPED rather than fatal. The alternative is a single torn row
    wedging every future revive of that agent, and the row is already unrecoverable.
    """
    out: list[dict[str, Any]] = []
    try:
        with open(path(cfg, name), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    schema_mod.check(rec, "inbox")  # FORWARD-REFUSE a newer store (VER-02)
                    out.append(rec)
    except OSError:
        return []
    return out


def archive_path(cfg: Config, name: str) -> str:
    """Every row that left `name`'s inbox, append-only (never created by asking).

    Nothing reads it today. A reader must ask `privacy.row_hidden` for each row: the rows of a
    private party are here too, with the stamp `park` gave them.
    """
    return os.path.join(cfg.inbox_dir, "archive", f"{name}.jsonl")


def _file_away(cfg: Config, name: str, raw: bytes) -> None:
    """Keep rows that are about to leave the inbox; an OSError means they must stay in it.

    EVERY row, a private fleet's too: nothing is deleted, there is no exception. Its privacy stamp
    is in the raw line, so a reader can hide it.
    """
    append_lines(archive_path(cfg, name), raw)


def clear(cfg: Config, name: str) -> None:
    """Empty the whole inbox for `name` into its archive. Missing is success."""
    p = path(cfg, name)
    with contextlib.suppress(OSError):  # not filed: the rows stay (duplicates over loss)
        with open(p, "rb") as fh:
            _file_away(cfg, name, fh.read())
        os.unlink(p)


def _swallowed(world: Any, name: str, engine_name: str, payload: str) -> bool:
    """True when `payload` is still unsubmitted in the input box after one re-Enter (W4).

    The box is read after a short settle (a submitted line clears within a few frames); a line
    that ends with OUR payload's visible tail (the same 32-char wrap-robust tail match as
    `_payload_still_unsubmitted`), or is our collapsed-paste chip, is the swallowed Enter case:
    press Enter once more and look again. Anything else (empty, someone else's text, unreadable)
    is not ours to judge: False. NEVER a bare substring: `ok` is a substring of almost any message
    and a drain must not press Enter on text it did not type (#1120, same class as #1104). With a
    human attached the re-Enter also needs the box to be EXACTLY our payload (or the chip).
    """
    from . import engines
    from .messaging import _PASTE_PLACEHOLDER_RE, _squash

    whole = _squash(payload)

    def ours(exact: bool = False) -> bool:
        line = engines.input_line_text(engine_name, world.tmux.capture_pane(name, scrollback=50))
        got = _squash(line or "").removesuffix("^[[201~")
        # claude's chip has no exact count, so a bare chip is taken as ours (the pre-paste
        # clear licenses it). Vibe's "[Pasted N characters]" counts exactly, so only a count
        # that names OUR payload is ours — a foreign marker must not be re-Entered (P1 2026-12-21).
        n = engines.vibe_chip_count(line)
        chip = bool(line) and (
            bool(_PASTE_PLACEHOLDER_RE.fullmatch((line or "").strip().lower()))
            or (n is not None and (len(payload) == n or len(payload.encode("utf-8")) == n))
        )
        if not got:
            return False
        if chip or got == whole:
            return True
        return not exact and got.endswith(whole[-32:])

    for _ in range(5):  # 0.5 s for a submitted line to leave the box
        if not ours():
            return False
        time.sleep(0.1)
    if world.tmux.has_human_client(name) and not ours(exact=True):
        return False  # a human is typing in this box: the text may be theirs
    world.tmux.send_enter(name)
    for _ in range(5):
        time.sleep(0.1)
        if not ours():
            return False
    return True


def _row(raw: bytes) -> dict[str, Any] | None:
    """The record on this line; None when `rows` does not count it."""
    try:
        rec = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def _take_out(cfg: Config, name: str, gone: set[int]) -> None:
    """Move the rows with these indexes (as `rows` counts them) to the archive (atomic rewrite).

    Every other line stays byte for byte, a corrupt one included. Called with the file's flock
    held: a park waiting on the old inode sees the path name a new one and re-opens it.
    """
    p = path(cfg, name)
    tmp = f"{p}.{os.getpid()}.tmp"
    try:
        out: list[bytes] = []
        keep: list[bytes] = []
        idx = -1
        with open(p, "rb") as src:
            for raw in src:
                row = _row(raw) is not None
                idx += row
                (out if row and idx in gone else keep).append(raw)
        _file_away(cfg, name, b"".join(out))
        with open(tmp, "wb") as fh:
            fh.writelines(keep)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except OSError:  # cannot rewrite: leave every row (the old, duplicate-prone behaviour)
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _shown_sender(cfg: Config, sender: str, display: object) -> str:
    """The parked row's device label when it is a valid label of `sender`, else `sender`."""
    if isinstance(display, str) and is_pane_sender(display, sender, human_name(cfg)):
        return display
    return sender


def _open_locked(p: str) -> TextIO:
    """The file `p` names, open and flocked, for as long as it is held.

    The same inode check as `park`: an inbox cleared or renamed while we waited leaves us a lock
    on a file without a name, which guards nothing. Then the file now at `p` is locked instead.
    """
    import fcntl

    while True:
        fh = open(p, "a", encoding="utf-8")  # noqa: SIM115 — the caller holds it
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        if _same_inode(fh.fileno(), p):
            return fh
        fh.close()


def drain(
    cfg: Config,
    world: World,
    name: str,
    engine_name: str,
    *,
    deliver: Callable[[str], None] | None = None,
) -> int:
    """Inject every parked row into `name`'s pane in order, then clear. Returns rows INJECTED.

    `deliver` replaces the pane paste with the caller's own carrier (the IPC socket): the
    rows, their order and the clear are unchanged, only the last inch differs.

    THE CALLER OWNS READINESS. drain() types into the pane and does not wait: it is called
    only from a point that has already proven the pane is idle and takes keys, because the
    two revive paths prove that in different ways (the send path through `_settle`, the
    titler through `_pane_takes_keys` plus the trust dialog). Duplicating a readiness wait
    here would have been a third, untested answer to a question both callers already have.

    READ-THEN-CLEAR, NOT POP-PER-MESSAGE, under the human's "duplicates preferred over loss":
    nothing is removed until every row has been typed, so a crash mid-drain leaves the file
    intact and the next revive re-injects the whole backlog. The cost is duplicates of the
    rows that did land; the alternative loses the row that was in flight. Flagged for the
    architect's review, which is where that edge was reserved.
    """
    import fcntl

    from .messaging import (  # local: messaging imports lifecycle -> this
        _inject,
        _pane_attribution,
        control_chars,
    )
    from .throttle import throttle

    # UNDER THE GLOBAL INJECTION LOCK, FOR THE WHOLE SEQUENCE, and both halves of that matter.
    #
    # `_inject` documents that it runs under the throttle lock and does NOT take it itself --
    # its callers do. Draining without it let a concurrent send splice into a half-typed
    # backlog message.
    #
    # And holding it across READ+INJECT+CLEAR, rather than per message, is what makes the
    # ordering guarantee real. Two drainers can race on a revive-by-send: the send path drains
    # after _settle, and the titler drains after its own readiness check. Measured as a 1-in-20
    # flake in INB-03 before this lock existed. Serialized, both orders are now correct:
    #   * send path wins  -> it injects all and clears; the titler then finds no rows.
    #   * titler wins     -> it injects all while holding the lock, so the send's own payload
    #                        (which also takes the throttle) CANNOT land mid-backlog.
    # The loser of the race finds an empty file rather than re-injecting, so there are no
    # duplicates either.
    #
    # The cost is that a long backlog holds the fleet's injection lock for its duration. That is
    # the same trade the brief delivery already makes, and correctness here is not optional:
    # the alternative is a message arriving in the middle of someone else's.
    #
    # NOT NESTED: flock is per open-file-description, so taking the throttle twice in one
    # process DEADLOCKS. Both call sites reach drain() before they take it themselves.
    #
    # AND THE INBOX FILE'S OWN LOCK, across the same span. The throttle serialises DRAINERS and
    # INJECTORS; it says nothing to `park()`, which takes only the file's flock. Without this a
    # park could land between `rows()` reading the file and `clear()` unlinking it, and the
    # unlink took the new row with it -- a parked message silently gone, for a window as long
    # as the whole injection sequence (0.15 s or more per row). Holding the file lock makes a
    # concurrent park WAIT, and park's own inode check (above) then routes its row into the
    # fresh file instead of the one this drain is about to unlink. A missing file is no mail.
    with throttle(cfg, target=name):
        try:
            fh = _open_locked(path(cfg, name))
        except OSError:
            return 0
        try:
            parked = rows(cfg, name)
            if not parked:
                clear(cfg, name)  # an empty-but-present file is debris, not mail
                return 0
            stopped = False  # W4: a swallowed Enter ends the drain with the rest still parked
            typed: list[str] = []  # rows already typed by THIS drain: their echo is ours
            injected = 0
            gone: set[int] = set()  # indexes in `parked` that were typed
            for idx, rec in enumerate(parked):
                sender = str(rec.get("from") or "unknown")
                text = str(rec.get("text") or "")
                if not text.strip():
                    continue  # a row with no body would type a bare Enter into the pane
                bad = control_chars(text)
                if bad:
                    # `send` refuses these before parking, so a row like this is hand-edited or
                    # written by something else. SKIPPED, not raised: the drain runs on every
                    # revive, and a raise here would wedge the agent's revives forever on one
                    # row. Same defence as the bodyless skip above -- the pane never sees it.
                    print(
                        f"cct inbox: skipped a parked row for '{name}' from {sender}: it "
                        f"contains control characters ({', '.join(hex(ord(c)) for c in bad)}), "
                        f"which would type as keystrokes",
                        file=sys.stderr,
                    )
                    continue
                who = _shown_sender(cfg, sender, rec.get("from_display"))
                payload = _pane_attribution(text, who, attribute=True)
                try:
                    if deliver is not None:
                        deliver(payload)
                    else:
                        _inject(cfg, world, name, engine_name, payload, own=tuple(typed))
                except CctError:
                    # A REFUSAL (human draft, tmux failure, refused Enter) knows exactly which
                    # rows went out: keep only the others, so the next drain does not type the
                    # ones that landed again. A crash (any other exception) still leaves every
                    # row: duplicates over loss (test_inb_12).
                    _take_out(cfg, name, gone)
                    raise
                typed.append(payload)
                if deliver is None and _swallowed(world, name, engine_name, payload):
                    # W4: the Enter was eaten (the wake window the send path documents): the text
                    # sits unsubmitted in the box. Deleting the file now would lose it; this and
                    # every later row stay parked, junk rows with them, for the next drain.
                    _take_out(cfg, name, gone)
                    stopped = True
                    break
                gone.add(idx)
                injected += 1
            if not stopped:
                clear(cfg, name)
            # COUNT WHAT WAS TYPED, not what was read (reviewer F4). `len(parked)` included the
            # bodyless rows the loop deliberately skips, so two rows on disk with one real body
            # were reported to the operator as "delivered 2". That is INB-17's own reasoning one
            # row up -- a count reported as a delivery is what someone later builds a wrong
            # theory on -- and it held only for the all-junk case, because rows() returns []
            # there while a bodyless row is a valid dict.
            return injected
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()
