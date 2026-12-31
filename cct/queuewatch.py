"""Follow-up for a QUEUED send (Fable review 3 #3, M19c): tell the ORIGINAL SENDER it was lost.

A send to a busy claude/codex target ends rc 0 DELIVERED-QUEUED on the proof that the target's
own queue holds the line. Nothing then says when that line did NOT run (a human popAll, a remove,
a /clear or a crash discard a queue silently). The sender has exited, so the check is deferred:
`record` journals the queued send (ONE FILE PER SEND, written atomically, so concurrent senders
cannot overwrite each other), and `sweep` (run at the start of any later send in the same
CCT_DIR) reads each target's transcript once and, for a payload whose queue record ended without
a run, delivers a plain notice to THE SENDER THAT QUEUED IT (a live session gets a message, a
dormant one has it parked, a remote one is relayed; a human at a shell sees it on stderr) and
leaves a bus row. A journal file is CLAIMED by unlinking it, so two sweepers never both report.
Best effort and stdlib only: a failure here never blocks or fails a send.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import errlog, mapping, privdirs, transcripts

if TYPE_CHECKING:
    from .config import Config

__all__ = [
    "claim_residue",
    "find_residue",
    "record",
    "restore_residue",
    "sweep",
    "tell_recovered",
]

_MAX_ENTRIES = 200
_MAX_AGE = 3600.0  # a queue lives seconds to minutes; an hour-old unknown is not worth a verdict
_MIN_AGE = 2.0
_STATUS = "queued-then-lost"


def _rand8() -> str:
    """8 hex chars of uuid4, imported on first use (the uuid module drags platform in)."""
    import uuid

    return uuid.uuid4().hex[:8]


def _dir(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "queued-watch")


def _files(cfg: Config) -> list[str]:
    try:
        return sorted(f for f in os.listdir(_dir(cfg)) if f.endswith(".json"))
    except OSError:
        return []


def _read(cfg: Config, fname: str) -> dict[str, Any] | None:
    try:
        with open(os.path.join(_dir(cfg), fname), encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and rec.get("payload") and rec.get("target") else None


def _claim(cfg: Config, fname: str) -> bool:
    """Take a journal file out of the queue; True only for the ONE caller that removed it."""
    try:
        os.unlink(os.path.join(_dir(cfg), fname))
    except OSError:
        return False
    return True


def record(
    cfg: Config,
    target: str,
    payload: str,
    since: float,
    sender: str = "",
    popped: bool = False,
    party: str = "",
) -> None:
    """Journal a send the target QUEUED (or that a human POPPED into their box), for a later sweep.

    Atomic, one file per send. `popped`: the sender was already told rc 5 "popped", so the sweep
    never tells them again; the entry stays only to PROVE the text in the box is ours.
    `party`: the proven sender behind a claimed `sender`, for the privacy stamp of the bus row.
    """
    if not payload:
        return
    now = time.time()
    rec = {
        "target": target,
        "payload": payload,
        "since": since,
        "sender": sender,
        "t": now,
        "popped": popped,
        **({"party": party} if party else {}),
    }
    name = f"{int(now * 1000):016d}-{os.getpid()}-{_rand8()}.json"
    with contextlib.suppress(OSError):
        privdirs.makedirs(_dir(cfg))
        tmp = os.path.join(_dir(cfg), f".{name}.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(rec, fh)
        os.replace(tmp, os.path.join(_dir(cfg), name))
        for old in _files(cfg)[:-_MAX_ENTRIES]:
            _claim(cfg, old)


def _verdict(cfg: Config, rec: dict[str, Any]) -> str:
    """`ran` / `popped` / `dropped` / `pending` for one journal entry."""
    m = mapping.load(cfg, str(rec["target"]))
    jf = transcripts.locate(cfg, m) if m else None
    if not jf:
        return "pending"
    return transcripts.queue_fate(jf, str(rec["payload"]), float(rec.get("since") or 0.0))


def _in_box(cfg: Config, rec: dict[str, Any]) -> bool:
    """Is the journaled payload STILL the text in its target's input box (a popAll's landing)?

    M21c: such an entry is the only proof the text is ours, so neither the verdict sweep nor the
    age limit may consume it while it sits there (the next send's guard recovers it).
    """
    from . import engines
    from .resolve import World

    target = str(rec["target"])
    # silence is right: a pane that vanished or cannot be read means "the text is not in a box"
    with contextlib.suppress(Exception):
        engine = str((mapping.load(cfg, target) or {}).get("engine") or "claude")
        box = engines.input_line_text(engine, World(cfg).tmux.capture_pane(target, scrollback=50))
        return "".join((box or "").split()) == "".join(str(rec["payload"]).split())
    return False


def _notice(rec: dict[str, Any], verdict: str) -> str:
    first = " ".join(str(rec["payload"]).split())[:120]
    target = rec["target"]
    if verdict == "popped":
        return (
            f"[cct send] your message to '{target}' was QUEUED, then a human popped the queue "
            f"(pressed Up): it did NOT run and its text may now sit in their input box. Do not "
            f"re-send blind (they may submit it); check: cct peek {target} --full. It was: {first}"
        )
    return (
        f"[cct send] your message to '{target}' was QUEUED, then the queue record ended without "
        f"it running (removed, cleared or the session died): it never ran. Re-send it if it "
        f"still matters. It was: {first}"
    )


def _is_current_sender(cfg: Config, sender: str) -> bool:
    """Is the command now running the one that sent the journaled message (or a bare human)?"""
    if sender in ("", "human-cli", "unknown-agent"):
        return True  # a human at a shell: no other identity to protect, stderr is theirs
    from . import messaging
    from .resolve import World

    # silence is right: an unresolvable caller identity is "not the sender"
    with contextlib.suppress(Exception):
        return messaging.resolved_sender(cfg, World(cfg)) == sender
    return False


def _tell(cfg: Config, rec: dict[str, Any], body: str, *, final: bool = True) -> bool:
    """Deliver `body` to the original sender by the usual route, else say it on stderr.

    Returns False only when `final` is False and a REACHABLE route failed (a nonzero rc or an
    exception): the caller keeps the entry for one more try instead of losing the notice.
    """
    from . import alerts
    from .bus import log_message
    from .resolve import World

    sender = str(rec.get("sender") or "")
    name, _at, at_host = sender.partition("@")
    if _at and at_host == cfg.host_label:
        sender = name  # a send relayed from THIS box: the plain local route
    target = str(rec["target"])
    delivered = reachable = False
    if sender and sender not in ("human-cli", "unknown-agent"):
        with errlog.swallow(cfg, "queuewatch", "drop notice to the sender failed"):
            world = World(cfg)
            route = alerts._route(cfg, world, sender)  # noqa: SLF001 — one route table
            if route in ("live", "park", "relay"):
                reachable = True
                delivered = alerts._deliver(cfg, world, sender, route, body) == 0  # noqa: SLF001
    if not delivered and reachable and not final:
        return False  # one more try later; nothing logged yet
    with errlog.swallow(cfg, "queuewatch", "bus row for a dropped queued send failed"):
        log_message(
            cfg, sender or "human-cli", target, "", "normal", "send", str(rec["payload"]),
            status=_STATUS, party=str(rec.get("party") or ""),
        )  # fmt: skip
    if not delivered:
        # M21e 2: stderr belongs to whoever runs THIS command, who may be a stranger to the
        # sender. Another sender's message text is never shown to them: only the fact.
        if _is_current_sender(cfg, sender):
            print(f"cct send: {body}", file=sys.stderr)
        else:
            print(
                f"cct send: a queued message from {sender} to '{target}' was popped or lost "
                f"(its sender could not be reached from here; text withheld)",
                file=sys.stderr,
            )
    return True


def sweep(cfg: Config) -> list[str]:
    """Check every journaled queued send; tell each lost one's sender. Returns the targets."""
    lost: list[str] = []
    now = time.time()
    for fname in _files(cfg):
        rec = _read(cfg, fname)
        if rec is None:
            _claim(cfg, fname)  # unreadable junk never accumulates
            continue
        age = now - float(rec.get("t") or 0.0)
        if age > _MAX_AGE:
            if not _in_box(cfg, rec):
                _claim(cfg, fname)
            continue
        verdict = "pending" if age < _MIN_AGE else _verdict(cfg, rec)
        if verdict in ("dropped", "popped") and _in_box(cfg, rec):
            continue  # still sitting in the box: the proof it is ours, recovered by the next send
        if rec.get("popped") and verdict != "pending":
            _claim(cfg, fname)  # its sender was told at send time; the entry only proved it
        elif verdict in ("dropped", "popped") and _claim(cfg, fname):
            lost.append(str(rec["target"]))
            # a reachable sender whose delivery FAILED gets ONE more try on a later sweep
            # (Fable 4 #6): the entry is put back marked `retried`, so it never loops
            retried = bool(rec.get("retried"))
            if not _tell(cfg, rec, _notice(rec, verdict), final=retried):
                restore_residue(cfg, fname, {**rec, "retried": True})
        elif verdict == "ran":
            _claim(cfg, fname)
    return lost


def find_residue(cfg: Config, target: str, box_text: str) -> list[tuple[str, dict[str, Any]]]:
    """Journaled queued payloads for `target` that are EXACTLY what its input box holds.

    M21: a human popAll puts the queued line back into the box. The box text is PROVABLY ours
    only when its whitespace-free form equals a journaled payload's (a human draft that merely
    contains or extends it does not match, and neither does a long paste the engine collapsed
    to a placeholder: those stay protected). Read-only; `claim_residue` claims.
    """
    box = "".join(box_text.split())
    if not box:
        return []
    found = []
    for fname in _files(cfg):
        rec = _read(cfg, fname)
        if rec and rec["target"] == target and "".join(str(rec["payload"]).split()) == box:
            found.append((fname, rec))
    return found


def claim_residue(cfg: Config, fname: str) -> bool:
    """Claim a found entry (unlink); True for the ONE claimer. Exactly-once: claim BEFORE typing."""
    return _claim(cfg, fname)


def restore_residue(cfg: Config, fname: str, rec: dict[str, Any]) -> None:
    """Put a claimed entry back after its delivery FAILED (M21e: Fable 4 #3).

    Not `popped` any more: its sender was told "popped", but the text is now nowhere, so the
    sweep must tell them it never ran. Same file name, so the journal order is kept.
    """
    with contextlib.suppress(OSError):
        privdirs.makedirs(_dir(cfg))
        tmp = os.path.join(_dir(cfg), f".{fname}.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({**rec, "popped": False}, fh)
        os.replace(tmp, os.path.join(_dir(cfg), fname))


def tell_recovered(cfg: Config, rec: dict[str, Any]) -> None:
    """Tell a recovered entry's sender cct delivered it, AFTER the delivery succeeded.

    A POPPED entry's sender was told at send time (rc 5), so nothing is said again (M21e 3).
    """
    if rec.get("popped"):
        return
    first = " ".join(str(rec["payload"]).split())[:120]
    _tell(
        cfg,
        rec,
        f"[cct send] your message to '{rec['target']}' was QUEUED, then a human popped the queue "
        f"(pressed Up) and it sat in their input box unrun. cct found it there, cleared it and "
        f"delivered it now, ahead of the next message. It was: {first}",
    )
