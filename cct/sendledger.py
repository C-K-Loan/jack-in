"""One JSON record per send: the turn ledger (#99).

`<cct_dir>/sends/<id>.json` answers "what happened to the message I sent?" without scraping
logs: when it was asked for, when Enter fired, when the receipt landed, how it ended, which rc
the caller saw and how long that took. It is written by the SEND PROCESS (single writer per id),
hooked onto the outbox's three points (open / entered / close) so every send gets one with no
new call sites, and read by `cct send --status <id>`.

The id is the outbox message id. An async send pre-mints it (`plan`), so the caller holds the
id before anything is typed; `claim_id` hands it to the outbox row that opens the send.
Records older than RETAIN_DAYS move to `sends/archive/<id[:2]>/` on write, at most once an hour: the
live folder stays small to list, and every record stays on disk and readable by its id.

Every update to a record is made under one ledger lock. A writer that cannot get it (a starved
host, a stopped holder) retries with back-off for `CCT_LEDGER_LOCK_RETRY_S` and then SPOOLS the
update to `sends/spool/`; the next locked writer, or `drain`, applies it in order and once. The
record is never written without the lock, and a spool that cannot be written is an errors row.

A record only moves FORWARD (queued, open, entered, closed, done) and `done` is final: a later
writer (the outbox replayer, another sender giving up a row) only adds the `replay` sub-record.
A record whose process died is ended with an rc by `settle` (`--status`, and the hourly sweep).
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import time
import uuid
from typing import TYPE_CHECKING, Any

from . import errlog, privdirs
from .errors import failed
from .jsonio import read_json, write_json_atomic
from .procutil import proc_start

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .config import Config

__all__ = [
    "check_in",
    "child",
    "claim_id",
    "close",
    "depart",
    "drain",
    "entered",
    "finish",
    "load",
    "open_",
    "past_queued",
    "path",
    "plan",
    "queued",
    "set_verify",
    "settle",
    "started",
    "stash",
    "unplan",
    "valid_id",
    "wrapped",
]

RETAIN_DAYS = 14
START_GRACE_S = 3600.0  # an async child that has not checked in by then never will
_UNPROVEN = 5  # rc of a record nobody can vouch for: delivered-unconfirmed, never "resend"
_ID = re.compile(r"^[0-9a-f]{32}$")
_NEVER_SENT = 3  # rc of an async send that ended before its message could leave: safe to resend
_planned: list[str] = []
_child: list[str] = []  # the id this process sends as the detached child of `--async`
_wrapped = [0]  # >0 while a CLI-style caller will finish() the record with its own rc
_verify = [""]  # how the most recent verify waited; the next close() records it


def valid_id(s: str) -> bool:
    """A ledger id is the 32-hex outbox id; anything else is refused before it touches a path."""
    return bool(_ID.fullmatch(s or ""))


def plan(msg_id: str = "") -> str:
    """Pre-mint (or adopt) the id the NEXT outbox row will carry; returns it."""
    mid = msg_id or uuid.uuid4().hex
    _planned[:] = [mid]
    return mid


def claim_id() -> str:
    """The planned id if there is one (consumed), else a fresh one."""
    return _planned.pop() if _planned else uuid.uuid4().hex


@contextlib.contextmanager
def stash() -> Iterator[None]:
    """Hide the planned id for a NESTED send and give it back after.

    An alert sent from inside another send would otherwise claim the CALLER's id in its open_row,
    and `--status` would then report the alert's outcome under the id the caller holds.
    """
    saved = _planned[:]
    _planned.clear()
    try:
        yield
    finally:
        _planned[:] = saved


def unplan() -> None:
    """Forget a planned id nobody claimed (the send never reached its outbox row)."""
    _planned.clear()


def path(cfg: Config, msg_id: str) -> str:
    """Where the record for `msg_id` lives."""
    return os.path.join(cfg.cct_dir, "sends", msg_id + ".json")


def load(cfg: Config, msg_id: str) -> dict[str, Any] | None:
    """The record, or None for an unknown / malformed id.

    Updates still waiting in the spool (see `_spool`) are folded in, in memory only, so a reader
    sees the state the sender decided even before the next locked writer files it.
    """
    if not valid_id(msg_id):
        return None
    rec = _read(cfg, msg_id)
    if not isinstance(rec, dict):
        return None
    return _fold(rec, _pending(cfg, msg_id))


def kept_path(cfg: Config, msg_id: str) -> str:
    """Where the record moves once it is past RETAIN_DAYS (256 folders, so none grows huge)."""
    return os.path.join(cfg.cct_dir, "sends", "archive", msg_id[:2], msg_id + ".json")


def _read(cfg: Config, msg_id: str) -> Any:
    """The raw record: the live one, else the archived one, else None.

    An update of an archived record (a replay weeks later) writes a live one again; it holds all
    the archived one did, and becomes the archived one when it ages out (`_shelve`).
    """
    rec = read_json(path(cfg, msg_id))
    return rec if rec is not None else read_json(kept_path(cfg, msg_id))


def _on_disk(cfg: Config, msg_id: str) -> bool:
    """True when the id has a record, live or archived."""
    return os.path.exists(path(cfg, msg_id)) or os.path.exists(kept_path(cfg, msg_id))


def _save(cfg: Config, msg_id: str, rec: dict[str, Any]) -> None:
    privdirs.makedirs(os.path.dirname(path(cfg, msg_id)), 0o700)
    write_json_atomic(path(cfg, msg_id), rec)


def _shelve(src: str, kept: str) -> None:
    """Move a record to its archive name. Nothing is ever deleted, with or without the lock.

    An earlier version there first gets a second, numbered name (a hard link, which refuses a name
    that exists). Only then does the rename take `src` over it, in one step: whatever is at `src`
    at that moment is moved, and the version it replaces still has its numbered name.
    """
    privdirs.makedirs(os.path.dirname(kept), 0o700)
    n = 1
    while os.path.lexists(kept):
        try:
            os.link(kept, f"{kept}.{n}")
            break
        except FileExistsError:
            n += 1
    os.rename(src, kept)


def _prune(cfg: Config, now: float) -> None:
    """Archive records past RETAIN_DAYS; guarded by a stamp so it costs one stat per send.

    Under the ledger lock, so one process does it at a time; a send that finds the lock taken
    leaves it to the next one. A record that cannot be moved stays live, and an errors row says so.
    """
    root = os.path.join(cfg.cct_dir, "sends")
    if _pruned_recently(root, now):
        return
    with _ledger_lock(root, 0) as held:
        if not held or _pruned_recently(root, now):  # another send is at it, or just did it
            return
        cutoff = now - RETAIN_DAYS * 86400
        stamp = os.path.join(root, ".pruned")
        # settle what was written since a day before the last pass: older orphans were seen by one
        try:
            since = os.stat(stamp).st_mtime - 86400
        except OSError:
            since = cutoff
        recent = []
        for ent in os.scandir(root):
            if not ent.name.endswith(".json"):
                continue
            mtime = ent.stat().st_mtime
            if mtime < cutoff:
                with errlog.swallow(cfg, "sendledger", "record not archived, it stays live"):
                    _shelve(ent.path, kept_path(cfg, ent.name.removesuffix(".json")))
            elif mtime >= since:
                recent.append(ent.name[: -len(".json")])
        with open(stamp, "w"):
            pass
    for msg_id in recent:  # after the lock: settle takes it again for each record it ends
        settle(cfg, msg_id)


def _pruned_recently(root: str, now: float) -> bool:
    try:
        return now - os.stat(os.path.join(root, ".pruned")).st_mtime < 3600
    except OSError:
        return False


def queued(cfg: Config, msg_id: str) -> None:
    """An async send was accepted: the id exists before anything is typed."""
    _save(
        cfg,
        msg_id,
        {
            "v": 1,
            "id": msg_id,
            "host": cfg.host_label,
            "cct_dir": cfg.cct_dir,
            "t_queued": time.time(),
            "state": "queued",
            # its child leaves `queued` before the message can go anywhere, or sends nothing: so
            # "still queued and the child is dead" proves that nothing was sent (see `settle`)
            "checks_in": True,
        },
    )


def _take(cfg: Config, msg_id: str, fields: dict[str, Any], *, reopen: bool = False) -> bool:
    """Move a `queued` record on, decided under the ledger lock; False when that is impossible.

    Never spooled: a caller told False must be able to rely on the record still saying `queued`
    (or `done`). `reopen` also takes a record that this very process has opened.
    """
    if not _on_disk(cfg, msg_id):
        return False
    with _ledger_lock(os.path.dirname(path(cfg, msg_id)), cfg.ledger_lock_retry_s) as held:
        if not held:
            return False
        _apply_locked(cfg, msg_id, None)  # a verdict still in the spool counts
        rec = _read(cfg, msg_id)  # an archived record that is done stays done
        if not isinstance(rec, dict):
            return False
        me = (os.getpid(), proc_start(os.getpid()))
        mine = rec.get("state") == "open" and (rec.get("pid"), rec.get("pid_start")) == me
        if rec.get("state") != "queued" and not (reopen and mine):
            return False
        _save(cfg, msg_id, {**rec, **fields})
    return True


def started(cfg: Config, msg_id: str) -> bool:
    """This process is the async child of a `queued` record: `settle` can tell when it died.

    False when the record cannot be written or has already ended: the child must send nothing.
    """
    me = os.getpid()
    try:
        return _take(cfg, msg_id, {"child_pid": me, "child_start": proc_start(me)})
    except OSError:
        return False


@contextlib.contextmanager
def child(msg_id: str) -> Iterator[None]:
    """Within: this process is the detached child that sends `msg_id` (see `check_in`)."""
    _child[:] = [msg_id]
    try:
        yield
    finally:
        _child.clear()


def check_in(
    cfg: Config, msg_id: str, *, target: str, sender: str, kind: str, priority: str
) -> None:
    """`open_`, as the last step before the message can leave this process.

    For an ordinary send the ledger is an aid: a full disk must never fail it. An --async child
    must get its record from `queued` to `open` or send nothing, because `settle` reads "still
    queued, child dead" as "never sent, safe to resend".
    """
    opened = False
    with contextlib.suppress(OSError):
        opened = open_(cfg, msg_id, target=target, sender=sender, kind=kind, priority=priority)
    if not opened and msg_id in _child:
        raise failed(
            f"cct send: the record of message {msg_id} could not be opened (it has already ended, "
            f"or it cannot be written), so nothing was sent"
        )


def depart(cfg: Config, target: str, kind: str = "send") -> None:
    """Check an --async message in where it leaves by a way that opens no outbox row.

    That is another host, a pane-less inbox, the on-wake park or the reaper's KEEP. Does nothing
    for any other send.
    """
    if _planned and _planned[0] in _child:
        check_in(cfg, _planned[0], target=target, sender="", kind=kind, priority="normal")


def past_queued(cfg: Config, msg_id: str) -> bool:
    """True once the message planned as `msg_id` may have left: row asked for, or checked in."""
    if msg_id not in _planned:
        return True
    return (load(cfg, msg_id) or {}).get("state") not in (None, "queued")


def open_(cfg: Config, msg_id: str, *, target: str, sender: str, kind: str, priority: str) -> bool:
    """The send was asked for (written before anything can wait); True when the record says so.

    Only a new or `queued` record is opened: one that is already further along stays as it is.
    """
    now = time.time()
    fields = {
        "v": 1,
        "id": msg_id,
        "to": target,
        "from": sender,
        "kind": kind,
        "priority": priority,
        "host": cfg.host_label,
        "cct_dir": cfg.cct_dir,
        "pid": os.getpid(),
        "pid_start": proc_start(os.getpid()),
        "t_open": now,
        "state": "open",
    }
    if msg_id in _child or _on_disk(cfg, msg_id):
        opened = _take(cfg, msg_id, fields, reopen=True)
    else:  # a fresh id: nobody else can know it yet, so there is nothing to lock against
        _save(cfg, msg_id, fields)
        opened = True
    with contextlib.suppress(OSError):  # housekeeping: it says nothing about this record
        _prune(cfg, now)
        drain(cfg)  # catch up any update an earlier starved writer spooled
    return opened


_POLL_MIN_S = 0.005  # first back-off step while the lock is taken ...
_POLL_MAX_S = 0.25  # ... doubling up to this
# the clock and the nap, named so a test can starve the lock without sleeping
_mono = time.monotonic
_nap = time.sleep
_SPOOL = "spool"
_APPLIED_KEEP = 50  # applied spool ids kept on the record: a crash mid-drain never re-applies


@contextlib.contextmanager
def _ledger_lock(root: str, wait: float) -> Iterator[bool]:
    """The ledger's one lock, bounded: True when held, False when `wait` seconds ran out.

    A blocking flock made one stopped holder (SIGSTOP, a hung disk) hang EVERY send on the host,
    so the wait is bounded. A caller that does not get the lock must NEVER write the record
    anyway (that silently lost concurrent updates under CPU starvation): it spools the update
    instead (`_spool`). The wait backs off from 5 ms to 250 ms.
    """
    with open(os.path.join(root, ".ledger.lock"), "a") as fh:
        held = False
        deadline = _mono() + wait
        step = _POLL_MIN_S
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
                break
            except OSError:
                if _mono() >= deadline:
                    break
                _nap(step)
                step = min(step * 2, _POLL_MAX_S)
        try:
            yield held
        finally:
            if held:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


# --- the updates, as data: a starved caller writes one to the spool and a LATER locked writer
# applies it, so each is (op name, JSON args) and decides on the record it is handed. ---


def _op_fields(rec: dict[str, Any], a: dict[str, Any]) -> dict[str, Any]:
    fields = dict(a["fields"])
    if rec.get("state") == "done":  # final: the rc a caller may have read never changes
        for key in ("state", "rc", "outcome", "error"):
            fields.pop(key, None)
    return fields


def _op_entered(rec: dict[str, Any], a: dict[str, Any]) -> dict[str, Any]:
    if rec.get("state") in ("closed", "done"):
        return {"replay": {**(rec.get("replay") or {}), "entered": a["now"]}}
    return {"t_entered": a["now"], "state": "entered"}


def _op_close(rec: dict[str, Any], a: dict[str, Any]) -> dict[str, Any]:
    now, rc, outcome = a["now"], a["rc"], a["outcome"]
    if rec.get("state") == "done":
        note = {"outcome": outcome, "rc": rc, "t_closed": now}
        return {"replay": {**(rec.get("replay") or {}), **note}}
    fields: dict[str, Any] = {"t_closed": now, "outcome": outcome, "state": "closed"}
    if rc is not None and (a["replay"] or not a["wrapped"]):
        fields.update(rc=rc, state="done")
    elif rc is not None:
        fields["rc_verdict"] = rc
    if a["verify"]:
        fields["verify"] = a["verify"]
    if "t_open" in rec:
        fields["latency_ms"] = round((now - rec["t_open"]) * 1000)
    if "t_entered" in rec:
        fields["receipt_ms"] = round((now - rec["t_entered"]) * 1000)
    return fields


def _op_settle(rec: dict[str, Any], a: dict[str, Any]) -> dict[str, Any]:
    if rec.get("state") == "done":
        return {}
    if a.get("queued"):
        if rec.get("state") != "queued":
            return {}  # its child checked in after we looked: a living send, not ours to end
        if rec.get("checks_in"):
            return {
                "state": "done",
                "rc": _NEVER_SENT,
                "outcome": "never-sent",
                "t_closed": a["now"],
                "error": "the send ended before its message could leave: nothing was typed, "
                "it is safe to send again",
            }
    return {
        "state": "done",
        "rc": rec.get("rc_verdict", _UNPROVEN),
        "t_closed": rec.get("t_closed", a["now"]),
        "error": "the sending process ended without recording an rc",
    }


_OPS: dict[str, Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]] = {
    "fields": _op_fields,
    "entered": _op_entered,
    "close": _op_close,
    "settle": _op_settle,
}


def _spool_dir(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "sends", _SPOOL)


def _pending(cfg: Config, msg_id: str) -> list[tuple[str, dict[str, Any]]]:
    """The spooled updates of one record as (file, entry), oldest first; unreadable ones skipped."""
    try:
        names = sorted(
            e.name for e in os.scandir(_spool_dir(cfg)) if e.name.startswith(msg_id + ".")
        )
    except FileNotFoundError:
        return []
    out = []
    for name in names:
        ent = read_json(os.path.join(_spool_dir(cfg), name))
        if isinstance(ent, dict) and ent.get("op") in _OPS:
            out.append((name, ent))
    return out


def _fold(
    rec: dict[str, Any],
    pending: list[tuple[str, dict[str, Any]]],
    live: tuple[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """`rec` with each pending update applied in order, once, then the `live` (op, args) if any.

    A spooled update already applied (its id is on the record: a drainer died before deleting
    the file) is skipped, which is what makes a re-run idempotent.
    """
    if not pending and live is None:
        return rec
    rec = dict(rec)
    done = list(rec.get("spool_applied") or [])
    for _name, ent in pending:
        if ent["uid"] not in done:
            rec.update(_OPS[ent["op"]](rec, ent["args"]))
            done.append(ent["uid"])
    if live is not None:
        rec.update(_OPS[live[0]](rec, live[1]))
    if pending:
        rec["spool_applied"] = done[-_APPLIED_KEEP:]
    return rec


def _spool(cfg: Config, msg_id: str, op: str, args: dict[str, Any]) -> bool:
    """File an update for the next locked writer to apply: lock-free, durable, in order.

    One file per update (named by id, then the time in ns, then a unique tag), written whole and
    renamed into place: no two spoolers touch a file, so no lock is needed, and a drainer can
    never lose an update that arrives while it works (it only deletes the files it applied).
    False, after a loud errors row, when even that fails.
    """
    uid = uuid.uuid4().hex
    name = f"{msg_id}.{time.time_ns():020d}.{uid}.json"
    try:
        write_json_atomic(os.path.join(_spool_dir(cfg), name), {"uid": uid, "op": op, "args": args})
    except OSError as e:
        errlog.note(
            cfg,
            "sendledger",
            "update-lost",
            f"send record {msg_id}: could not take the ledger lock or spool the '{op}' update "
            f"({type(e).__name__}: {e}); the record may be behind what the send really did",
            id=msg_id,
        )
        return False
    return True


def _apply_locked(cfg: Config, msg_id: str, live: tuple[str, dict[str, Any]] | None) -> None:
    """Under the lock: file the spooled updates first, then `live`, then drop the spool files."""
    pending = _pending(cfg, msg_id)
    rec = _read(cfg, msg_id)
    if isinstance(rec, dict) and (pending or live is not None):
        _save(cfg, msg_id, _fold(rec, pending, live))
    for name, _ent in pending:  # a record that is gone has nothing left to update either
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(_spool_dir(cfg), name))


def _update_op(cfg: Config, msg_id: str, op: str, args: dict[str, Any]) -> bool:
    """Apply one update to the record, decided on the record AS READ UNDER THE LOCK.

    A replayer and the original sender are two processes writing one file (W6), so every
    decision that depends on its state (done stays done, rc or rc_verdict) is made on the
    current record, never on a copy read before the lock. One shared lock file, not one per
    record: the prune leaves none behind.

    The lock is waited for up to `ledger_lock_retry_s` (backing off). When that runs out the
    update is SPOOLED, never written without the lock; the next locked writer (or `drain`)
    applies it in order. True when the update is in the record or safely in the spool.
    """
    if not _on_disk(cfg, msg_id):
        return True  # no record: nothing to update, and a refused or help send must create no dirs
    with _ledger_lock(os.path.dirname(path(cfg, msg_id)), cfg.ledger_lock_retry_s) as held:
        if held:
            _apply_locked(cfg, msg_id, (op, args))
            return True
    return _spool(cfg, msg_id, op, args)


def drain(cfg: Config, wait: float = 1.0) -> int:
    """Apply every spooled update whose record can be locked now; the count of records filed.

    Run at the start of each send, so a record nobody writes again still catches up. It waits
    only `wait` seconds per record: what it cannot lock stays spooled for the next pass.
    """
    try:
        ids = sorted({e.name.split(".", 1)[0] for e in os.scandir(_spool_dir(cfg))})
    except FileNotFoundError:
        return 0
    n = 0
    for mid in ids:
        if not valid_id(mid):
            continue
        with _ledger_lock(os.path.dirname(path(cfg, mid)), wait) as held:
            if held:
                _apply_locked(cfg, mid, None)
                n += 1
    return n


def _update(cfg: Config, msg_id: str, **fields: Any) -> None:
    """The `fields` update: sets these keys on the record."""
    _update_op(cfg, msg_id, "fields", {"fields": fields})


def entered(cfg: Config, msg_id: str) -> None:
    """Enter is about to fire: from here the payload may be in the engine.

    A record the caller already finished (`done`, e.g. QUEUED rc 9) stays done when a replayer
    types it later: the replay is a sub-record, never a step backwards (W6).
    """
    _update_op(cfg, msg_id, "entered", {"now": time.time()})


def set_verify(mode: str) -> None:
    """Remember how the verify loop waited (control | event | poll) for the close that follows."""
    _verify[0] = mode


@contextlib.contextmanager
def wrapped() -> Iterator[None]:
    """Mark a CLI-style caller that will `finish` the record itself (see `close`)."""
    _wrapped[0] += 1
    try:
        yield
    finally:
        _wrapped[0] -= 1


def close(
    cfg: Config, msg_id: str, outcome: str, rc: int | None = None, *, replay: bool = False
) -> None:
    """The send reached a verdict: the receipt time, how it ended and how it was observed.

    `rc` is the exit code the CLI would print for this verdict. A caller wrapped by `wrapped()`
    (the CLI verb, an async child) finishes the record itself with the rc it really returns. An
    IN-PROCESS sender (the reaper, the harness, an alert) has no such wrapper: without this its
    record stayed `closed` with an outcome and no rc (104 files on one host, error hunt group E), so
    the close writes the rc and finishes the record.

    W6: a WRAPPED caller still owns the final rc (its `finish`), but the verdict is kept as
    `rc_verdict`, so a CLI killed before `finish` still ends with it (see `settle`). A `replay`
    close (another process than the sender's) always ends the record with an rc. On a record
    that is already `done`, any close only adds the `replay` sub-record.
    """
    args = {
        "now": time.time(),
        "outcome": outcome,
        "rc": rc,
        "replay": replay,
        "verify": _verify[0],
        "wrapped": _wrapped[0],
    }
    _update_op(cfg, msg_id, "close", args)


def settle(cfg: Config, msg_id: str) -> dict[str, Any] | None:
    """The record, first ENDED with an rc if the process that owed it one is gone.

    Left alone while that process lives, and while the message still waits in the outbox with no
    verdict (the replayer will close it: `--status` rightly says QUEUED). An async send that is
    still `queued` with its child gone never sent anything (`check_in`): 3, safe to resend, and a
    child that comes late finds the record ended and stops. Otherwise it ends with the verdict
    the sender recorded, else 5 (unproven: look before any resend).
    """
    from . import outbox  # outbox imports this module

    rec = load(cfg, msg_id)
    if rec is None or rec.get("state") == "done":
        return rec
    queued_only = rec.get("state") == "queued"  # the async child has not opened the row yet
    pid = rec.get("child_pid" if queued_only else "pid")
    start = rec.get("child_start" if queued_only else "pid_start", "")
    if pid is None and queued_only:
        if time.time() - rec.get("t_queued", 0) < START_GRACE_S:
            return rec
    elif not isinstance(pid, int) or outbox.writer_alive(pid, start):
        return rec
    rec = load(cfg, msg_id) or rec  # what it wrote before it died
    if queued_only and rec.get("state") != "queued":
        return settle(cfg, msg_id)  # it checked in since: judge the record it is now
    if "rc_verdict" not in rec and any(
        r["id"] == msg_id for r in outbox.inflight(cfg, str(rec.get("to") or ""))
    ):
        return rec
    _update_op(cfg, msg_id, "settle", {"now": time.time(), "queued": queued_only})
    return load(cfg, msg_id)


def finish(cfg: Config, msg_id: str, rc: int, note: str = "", *, create: bool = False) -> None:
    """The exit code the caller actually saw (and an error line when the send raised)."""
    fields: dict[str, Any] = {"rc": rc, "state": "done"}
    if note:
        fields["error"] = note[:500]
    if create and load(cfg, msg_id) is None:  # an async child that never opened a row
        _save(cfg, msg_id, {"v": 1, "id": msg_id, "t_open": time.time()})
    _update(cfg, msg_id, **fields)
