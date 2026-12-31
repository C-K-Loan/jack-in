"""cct outbox — the in-flight SEND JOURNAL (#99 goal 1: a killed sender never loses a message).

THE DEFECT THIS CLOSES, measured in the herdr bench (issue #99, reproduced twice): ten
`cct send` clients killed 15 s into a fanout produced ZERO eventual arrivals. A send that
had not yet typed — it was still waiting on the injection lock — vanished with its process,
and nothing on disk said it had ever been asked for. `cct send` keeps no resident process, so
the only thing that can outlive the sender is a FILE.

STORE: one append-only JSONL per TARGET, `<outbox_dir>/<name>.jsonl`, EVENT rows keyed by a
per-send id. Four ops, and the LAST op for an id is its state:

    open     written BEFORE any settle wait, lock wait or keystroke: text, attributed pane text,
             sender, writer pid (+ /proc start ticks: a recycled pid is not the same process)
    entered  written BEFORE the Enter keystroke (or the socket write), never after it: from this
             row on the payload MAY be in the engine and is unrecallable
    close    the send returned a verdict to its caller (any rc, confirmed or refused): the row
             is no longer in flight

A row is IN FLIGHT iff its last op is not `close`; STRANDED iff in flight AND its writer is dead.
A refusal (dialog, busy timeout, human draft, contest) CLOSES the row: the caller got an rc and
owns the retry, and a journal that ALSO replayed it would be the fleet's duplicate generator. Only
a sender that never got to answer — SIGKILL, SIGTERM, a crash — leaves a stranded row.

REPLAY runs wherever cct next proves the target IDLE and already types there: the send path's
drain point (before its own payload), the revive drain (titler) and the monitor sweep. No keeper
process. Per stranded row, in file order:

    * the transcript says the payload RAN or is QUEUED      -> close, no keystroke (`found`)
    * state `open` (never Entered)                           -> re-type, verify once, close
    * state `entered`, transcript-capable                    -> wait out what is left of the
                                                               verify window since that Enter
                                                               (BEFORE the lock), watching the
                                                               transcript (claude records every
                                                               user message, so a settled absence
                                                               is evidence); then re-type, verify
                                                               once, close
    * state `entered`, NO transcript to read                 -> NEVER re-typed blind: closed as
                                                               `undelivered-unknown` LOUDLY (bus
                                                               row + stderr). Loss is never silent;
                                                               neither is a duplicate. (A remnant
                                                               still in the box is `input_busy`,
                                                               never idle, so no caller reaches
                                                               replay with one; the settle's C-u
                                                               clears it as for any first send.)

Every replay goes through `_inject` — the SAME human-draft guard (HTY R1/R2), C-u remnant clear
(SND-16c) and verify-before-Enter (R2) as a first send — and re-classifies the pane under the
lock first (Unit I: never a keystroke into a screen that is not a ready prompt; `_pane_ready` is
the settle loop's own reading of `input_busy`: a DETACHED remnant is clearable, an attached draft
or the queue placeholder is not). A row that cannot be replayed now stays stranded for the next
opportunity; `cct outbox` lists it.

Bus rows for a replay carry kind="replay", never "send": the unconfirmed-rate metric's allow-list
(`_scripts/bus_unconfirmed_rate.py`, GR-13) counts pane deliveries by kind, and a replay verdict
is neither a first-send confirmation nor one of its three status buckets.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import json
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import engines, opencodeid, privdirs, sendkeys, sendledger, transcripts
from . import schema as schema_mod
from .bus import log_message
from .errors import EXIT_BLOCKED, EXIT_UNCONFIRMED, CctError
from .jsonio import read_json, write_json_atomic
from .procutil import proc_start, same_inode
from .version import entry_argv

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config
    from .resolve import World

__all__ = [
    "OP_CLOSE",
    "OP_ENTERED",
    "OP_OPEN",
    "OP_UNENTER",
    "close",
    "has_rows",
    "inflight",
    "mark_entered",
    "open_row",
    "path",
    "replay",
    "stranded",
    "targets",
]

OP_OPEN = "open"
OP_ENTERED = "entered"
OP_CLOSE = "close"
OP_UNENTER = "unentered"  # a guard refused BEFORE any key: the row is `open` again (M22 A)
OP_PARK = "park"  # the send answered rc 5 QUEUED: the row waits for the next idle on purpose
OP_TWIN = (
    "twin"  # an identical row was re-typed at `t`: evidence newer than that is not ours (M22 B)
)
KIND_REPLAY = "replay"  # the bus kind every replay verdict is logged under


def path(cfg: Config, name: str) -> str:
    """The journal file for `name` (never created as a side effect of asking)."""
    return os.path.join(cfg.outbox_dir, f"{name}.jsonl")


def targets(cfg: Config) -> list[str]:
    """Every target with a journal file on disk (`net/` is the cross-host store, not a target)."""
    try:
        files = os.listdir(cfg.outbox_dir)
    except OSError:
        return []
    return sorted(f[:-6] for f in files if f.endswith(".jsonl"))


def has_rows(cfg: Config, name: str) -> bool:
    """True iff `name` has journal rows on disk. A stat(), for the same reason inbox.has_mail is."""
    try:
        return os.path.getsize(path(cfg, name)) > 0
    except OSError:
        return False


_proc_start = proc_start  # the old private names stay attributes (importers, test patches)
_same_inode = same_inode


def writer_alive(pid: object, start: object = "") -> bool:
    """Is the process that wrote a row still running?

    kill(pid, 0) alone would let a RECYCLED pid keep a dead sender's row 'in flight' forever
    (and a replay waiting on it). Where /proc exists the recorded start ticks must match; where
    it does not (macOS), the pid check is all there is and an EPERM counts as alive.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass  # EPERM: exists, not ours to signal -- identity decides below where it can
    now = _proc_start(pid)
    if start and now:
        return now == str(start)
    return True


def _append(cfg: Config, name: str, rec: dict[str, Any], *, sync: bool) -> None:
    """Append one row under the file's flock, re-opening if a compaction replaced the inode.

    Same discipline as inbox.park: a drain/compaction that unlinks or replaces the file while
    we wait on its lock would otherwise take our row into an orphan inode.
    """
    privdirs.makedirs(cfg.outbox_dir)
    p = path(cfg, name)
    row = schema_mod.stamp(rec, "outbox")
    try:
        line = json.dumps(row, ensure_ascii=False) + "\n"
        line.encode("utf-8")  # a lone surrogate (surrogateescape'd argv) cannot be written
    except UnicodeEncodeError:
        line = json.dumps(row) + "\n"  # ASCII-escaped: the row survives; json.loads gives it back
    while True:
        with open(p, "a", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            if not _same_inode(fh.fileno(), p):
                continue
            fh.write(line)
            fh.flush()
            if sync:
                os.fsync(fh.fileno())
            return


def _ledger(fn: Callable[..., None], *args: Any, **kw: Any) -> None:
    """The turn ledger is an AID: a full disk or unwritable dir must never fail a send."""
    with contextlib.suppress(OSError):
        fn(*args, **kw)


def open_row(
    cfg: Config,
    name: str,
    *,
    sender: str,
    text: str,
    pane_text: str,
    kind: str = "send",
    priority: str = "normal",
    provenance: str = "",
    party: str = "",
) -> str:
    """Journal a send BEFORE anything is typed; return its id.

    `party`: the proven sender behind a claimed `sender`, kept for the bus row of a replay.

    fsync'd: this is the one row whose loss would re-create the defect, and it costs one
    fsync per send.
    """
    sendkeys.handed()
    msg_id = sendledger.claim_id()
    now = time.time()
    sendledger.check_in(cfg, msg_id, target=name, sender=sender, kind=kind, priority=priority)
    _append(
        cfg,
        name,
        {
            "op": OP_OPEN,
            "id": msg_id,
            "t": now,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "from": sender,
            "to": name,
            "kind": kind,
            "priority": priority,
            "provenance": provenance,
            "text": text,
            "pane_text": pane_text,
            "pid": os.getpid(),
            "pid_start": _proc_start(os.getpid()),
            **({"party": party} if party else {}),
        },
        sync=True,
    )
    return msg_id


def mark_entered(cfg: Config, name: str, msg_id: str) -> None:
    """Record that Enter is ABOUT to fire: written before the keystroke, so it only over-claims."""
    _ledger(sendledger.entered, cfg, msg_id)
    _append(cfg, name, {"op": OP_ENTERED, "id": msg_id, "t": time.time()}, sync=False)


def unenter(cfg: Config, name: str, msg_id: str) -> None:
    """Undo `mark_entered` after a refusal that fired NO key (a carrier's guard said no).

    M22 A: a row left `entered` by a refusal made every later replay WAIT out a fresh verify
    window for text that was never typed (each send to a stuck pane paid about 7 s).
    """
    _append(cfg, name, {"op": OP_UNENTER, "id": msg_id, "t": time.time()}, sync=False)


def park(cfg: Config, name: str, msg_id: str, *, not_before: float = 0.0) -> None:
    """Record that the sender told its caller QUEUED: the row is deliberately waiting, not lost."""
    # an in-process sender has no `finish`: this is where its ledger record gets the rc it was told
    _ledger(sendledger.close, cfg, msg_id, "parked", EXIT_UNCONFIRMED)
    row: dict[str, Any] = {"op": OP_PARK, "id": msg_id, "t": time.time()}
    if not_before:
        row["not_before"] = not_before  # a rate-limited row: not typed before this time
    _append(cfg, name, row, sync=False)


def interrupted(cfg: Config, msg_id: str) -> None:
    """No verdict (a crash, Ctrl-C): the row stays in flight, the ledger record says unproven."""
    _ledger(sendledger.close, cfg, msg_id, "interrupted", EXIT_UNCONFIRMED)


def close(
    cfg: Config,
    name: str,
    msg_id: str,
    outcome: str,
    rc: int | None = None,
    *,
    replay: bool = False,
) -> None:
    """The send answered its caller with `outcome` (and `rc`, the code the CLI prints for it).

    `replay=True` is the replayer closing a stranded row: the rc comes from `REPLAY_RC` (W6: a
    replayed record always ends with an rc) unless the caller gives one.
    """
    if replay and rc is None:
        rc = REPLAY_RC.get(outcome, 5)
    _ledger(sendledger.close, cfg, msg_id, outcome, rc, replay=replay)
    row = {"op": OP_CLOSE, "id": msg_id, "t": time.time(), "outcome": outcome}
    _append(cfg, name, row, sync=False)
    _compact(cfg, name)


def _rows(cfg: Config, name: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        with open(path(cfg, name), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue  # a torn line is skipped, never fatal (one row cannot wedge a target)
                if isinstance(rec, dict):
                    schema_mod.check(rec, "outbox")  # FORWARD-REFUSE a newer store (VER-02)
                    out.append(rec)
    except OSError:
        return []
    return out


def inflight(cfg: Config, name: str) -> list[dict[str, Any]]:
    """The in-flight messages for `name`, in OPEN order, each with its current `state`."""
    rows: dict[str, dict[str, Any]] = {}
    for rec in _rows(cfg, name):
        op, msg_id = rec.get("op"), str(rec.get("id") or "")
        if op == OP_OPEN and msg_id:
            rows[msg_id] = dict(rec, state=OP_OPEN)
        elif op == OP_ENTERED and msg_id in rows:
            rows[msg_id]["state"] = OP_ENTERED
            rows[msg_id]["entered_t"] = rec.get("t")
        elif op == OP_UNENTER and msg_id in rows:
            rows[msg_id]["state"] = OP_OPEN
            rows[msg_id].pop("entered_t", None)
        elif op == OP_PARK and msg_id in rows:
            rows[msg_id]["parked"] = True
            if rec.get("not_before"):
                rows[msg_id]["not_before"] = rec["not_before"]
        elif op == OP_TWIN and msg_id in rows:
            t = float(rec.get("t") or 0.0)
            rows[msg_id]["twin_t"] = min(t, rows[msg_id].get("twin_t") or t)
        elif op == OP_CLOSE and msg_id in rows:
            del rows[msg_id]
    return list(rows.values())


def stranded(cfg: Config, name: str, *, exclude: str = "") -> list[dict[str, Any]]:
    """In-flight rows that are `orphaned`: nobody will close them, so somebody must replay them.

    `exclude` is the caller's own open row (a live sender replaying others' mail before its own).
    """
    return [r for r in inflight(cfg, name) if r["id"] != exclude and orphaned(r)]


def orphaned(row: dict[str, Any]) -> bool:
    """True iff the replayer owns this row now.

    A rate-limited row is nobody's until its time, then the replayer's even while the process
    that queued it lives (a broadcast, a long-lived server).
    """
    if "not_before" in row:
        return float(row["not_before"]) <= time.time()
    return not writer_alive(row.get("pid"), row.get("pid_start") or "")


SUPERSEDED = "superseded"  # a stranded never-typed row whose retry is typing the same payload


def supersede_retried(cfg: Config, name: str, own_id: str) -> list[str]:
    """Close every stranded NEVER-TYPED row that this send is a retry of; return their ids.

    #1187: a send killed while it waited on the lock (the MCP 200 s timeout) leaves an `open`
    row; the caller's NEW-key retry replays that row first and then types its own copy, so two
    copies arrive back to back. A stranded `open` row from the same sender with the same text,
    priority and pane payload IS this send: close it (rc 2, nothing typed by it) and let this
    send type the one copy. An `entered` or parked row may already have been typed, so it keeps
    the replayer's transcript check; a different payload or sender is never touched.
    """
    own = next((r for r in inflight(cfg, name) if r["id"] == own_id), None)
    if own is None:
        return []
    twins = [
        str(r["id"])
        for r in stranded(cfg, name, exclude=own_id)
        if r["state"] == OP_OPEN
        and not r.get("parked")
        and all(r.get(k) == own.get(k) for k in ("from", "text", "pane_text", "priority"))
    ]
    for msg_id in twins:
        close(cfg, name, msg_id, SUPERSEDED, EXIT_BLOCKED, replay=True)
    return twins


def _compact(cfg: Config, name: str) -> None:
    """Rewrite the file to its in-flight rows; unlink it when nothing is in flight.

    Under the file's flock, with the inode check appenders rely on: the rewrite REPLACES the
    inode, so a concurrent `_append` waiting on the lock re-opens the new file and its row is
    never lost into the old one. A torn or foreign line is dropped with the closed rows.
    """
    p = path(cfg, name)
    try:
        fh = open(p, "a", encoding="utf-8")  # noqa: SIM115 -- held across the rewrite
    except OSError:
        return
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        if not _same_inode(fh.fileno(), p):
            return  # someone else compacted meanwhile; their result stands
        live_ids = {r["id"] for r in inflight(cfg, name)}
        if not live_ids:
            with contextlib.suppress(OSError):
                os.unlink(p)
            return
        keep = [r for r in _rows(cfg, name) if str(r.get("id") or "") in live_ids]
        tmp = f"{p}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as out:
            out.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in keep)
        os.replace(tmp, p)
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


# ── replay ──────────────────────────────────────────────────────────────────
# Verdicts, as the `status` of the kind="replay" bus row. None of these is a first-send status
# bucket (delivered-unconfirmed / delivered-queued / parked-on-wake): GR-13 pins that those
# three are written at exactly two sites, both inside messaging.send().
FOUND = "replayed-found"  # the payload had already run or queued before the sender died
CONFIRMED = "replayed-confirmed"  # re-typed, and the turn was observed
QUEUED = "replayed-queued"  # re-typed, and the target's own queue record holds it
UNCONFIRMED = "replayed-unconfirmed"  # re-typed, nothing proves it ran or queued
UNKNOWN = "undelivered-unknown"  # entered, no transcript to read: NOT re-typed, loudly
# The rc a replayed send's record ends with: delivered or queued is 0, anything unproven is 5
# ("delivered, unconfirmed": never resend), the same language the first send speaks (W6).
REPLAY_RC = {FOUND: 0, CONFIRMED: 0, QUEUED: 0, UNCONFIRMED: 5, UNKNOWN: 5}


def _since(row: dict[str, Any]) -> float:
    t = row.get("t")
    return (float(t) if isinstance(t, (int, float)) else time.time()) - 1.0


def _found(jf: str | None, row: dict[str, Any]) -> bool:
    """Did the payload run or queue after the row was opened? Transcript evidence only."""
    if not jf:
        return False
    payload, since = str(row.get("pane_text") or ""), _since(row)
    until = float(row.get("twin_t") or 0.0)  # M22 B: nothing a twin's replay typed counts
    if transcripts.payload_ran(jf, payload, since, until):
        return True
    evs = transcripts.queue_events(jf, payload, since, until)
    return bool(evs) and (evs[-1][1] != "remove" or evs[-1][2] == "absorbed_mid_turn")


# What a stranded row may do next (`_decide`): re-typed, waited on, or recorded as unknown.
RETYPE = "retype"
WAIT = "wait"
BLIND = "unknown"


def _entered_deadline(cfg: Config, row: dict[str, Any]) -> float:
    """When the verify window since the row's Enter closes (a row without a time: long ago)."""
    t = row.get("entered_t")
    return (float(t) if isinstance(t, (int, float)) else 0.0) + cfg.send_verify_timeout


def _absent(jf: str) -> str:
    """The verdict for an entered row its transcript still lacks after the verify window.

    opencode's is BLIND: the recorded id goes stale when the human starts a new session in the
    TUI, so the message may have run where we are not looking. Absence there is no evidence.
    """
    return BLIND if jf.endswith(opencodeid.SUFFIX) else RETYPE


def _decide(cfg: Config, row: dict[str, Any], jf: str | None) -> str:
    """THE RULE cct-master held this unit to: an ENTERED row is re-typed on EVIDENCE, never blind.

    `open` never fired Enter, so a remnant is cleared by `_inject`'s C-u and re-typing cannot
    double: RETYPE. `entered` with a transcript to consult: WAIT while the verify window since
    the Enter is still open (claude records every user message it runs and every queue
    operation, so only a SETTLED absence is evidence), `_absent` after it. `entered` with NO
    transcript: there is no evidence to be had, and the answer is BLIND -- never a keystroke.
    """
    if row.get("state") != OP_ENTERED:
        return RETYPE
    if not jf:
        return BLIND
    return WAIT if time.time() < _entered_deadline(cfg, row) else _absent(jf)


def _wait_window(cfg: Config, row: dict[str, Any], jf: str | None, poll: float) -> None:
    """Sleep out the verify window since the row's Enter, returning early once the payload shows."""
    while time.time() < _entered_deadline(cfg, row) and not _found(jf, row):
        time.sleep(poll)


def _pane_ready(
    cfg: Config,
    m: dict[str, Any] | None,
    engine_name: str,
    obs: Any,
    world: World,
    name: str,
) -> bool:
    """Unit I under the lock, read the way the send path's settle loop reads it.

    idle / idle_bg: a ready prompt with an empty input. `input_busy` on a DETACHED pane whose
    line is not the queue placeholder is a remnant `_inject`'s C-u clears (SND-16c) -- the shape
    a sender killed between type and Enter leaves behind, which is exactly what a replay is for.
    An attached human's draft and queued messages are not ours to clear.
    """
    from .messaging import _classify

    state = _classify(cfg, m, engine_name, obs, world, name)
    if state in ("idle", "idle_bg"):
        return True
    if state != "input_busy" or world.tmux.has_human_client(name):
        return False
    line = engines.input_line_text(engine_name, obs.pane_text()) or ""
    return line.lower() != engines.QUEUE_PLACEHOLDER


SAY_EVERY_S = 3600.0  # the same replay refusal for the same target is printed once per hour


def _say(cfg: Config, name: str, reason: str, text: str, out: Any) -> None:
    """Print a replay refusal once per (target, reason) per hour.

    The 1-minute timer retries a stuck target forever; each pass printed the same line
    (4,622 + 1,829 journal lines in two weeks). The row stays queued either way.
    """
    path = os.path.join(cfg.cct_dir, "outbox-said", f"{name}.json")
    rec = read_json(path, {})
    now = time.time()
    if isinstance(rec, dict) and now - float(rec.get(reason, 0) or 0) < SAY_EVERY_S:
        return
    print(text, file=out)
    rec = {
        k: v
        for k, v in (rec if isinstance(rec, dict) else {}).items()
        if now - float(v) < SAY_EVERY_S
    }
    rec[reason] = now
    with contextlib.suppress(OSError):
        privdirs.makedirs(os.path.dirname(path))
        write_json_atomic(path, rec)


def _log(cfg: Config, row: dict[str, Any], verdict: str, confirm: str = "") -> None:
    from . import orgs

    log_message(
        cfg,
        str(row.get("from") or "unknown"),
        str(row.get("to") or ""),
        orgs.project_of_cwd(cfg, os.getcwd()),
        str(row.get("priority") or "normal"),
        KIND_REPLAY,
        str(row.get("text") or ""),
        status=verdict,
        confirm=confirm,
        provenance=str(row.get("provenance") or ""),
        party=str(row.get("party") or ""),
    )


def _plan(
    cfg: Config, rows: list[dict[str, Any]], jf: str | None, poll: float
) -> list[tuple[dict[str, Any], str]]:
    """Decide every stranded row BEFORE the lock, waiting out the verify windows it needs.

    #99 PR-2, cct-master's carry-item: under the lock, an `entered` row's window (up to
    send_verify_timeout each) would let a replay storm on one pane freeze every sender in the
    fleet. Nobody else can act on a stranded row meanwhile, so nothing is lost by deciding
    first; a WAIT becomes `_absent` once its window has closed.
    """
    plan: list[tuple[dict[str, Any], str]] = []
    for row in rows:
        verdict = _decide(cfg, row, jf)
        if verdict == WAIT and jf:  # WAIT is only ever said of a row with a transcript
            _wait_window(cfg, row, jf, poll)
            verdict = _absent(jf)
        plan.append((row, verdict))
    return plan


def _carry(
    cfg: Config, name: str, msg_id: str, payload: str, deliver: Callable[[str], None]
) -> None:
    """Hand a stranded row to the IPC/pen carrier, journaling the Enter the way a send does."""
    from .ptyhost import PenRefusedError

    mark_entered(cfg, name, msg_id)
    try:
        deliver(payload)
    except CctError as e:
        # A guard's refusal, or ANY pen refusal (inject-busy, superseded, holder lost, draft
        # recovery pending: the face answered `ok: false`): no key was sent, so the row must not
        # claim the payload MAY be in the engine (#1189). The rc the caller sees is unchanged.
        if getattr(e, "bounce_reason", "") or isinstance(e, PenRefusedError):
            unenter(cfg, name, msg_id)
        raise


def _mark_twins(cfg: Config, name: str, row: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    """Tell every other stranded row with the SAME text that a replay is about to type it.

    M22 B: two identical parked messages, the first replayed and typed, made the second's
    already-ran check match THAT typing (its window opens when the row was written, earlier) and
    it was closed `found` without ever being typed. From now on a twin's evidence must predate
    the replay's keystroke; the ceiling is journaled, so a later pass (the sweep) keeps it.
    """
    now = time.time()
    for other in rows[rows.index(row) + 1 :]:  # earlier rows are closed: nothing to tell them
        if other.get("pane_text") != row.get("pane_text"):
            continue
        _append(cfg, name, {"op": OP_TWIN, "id": other["id"], "t": now}, sync=False)
        other["twin_t"] = min(now, other.get("twin_t") or now)


def _replay_keys(
    cfg: Config,
    world: World,
    name: str,
    engine_name: str,
    item: tuple[dict[str, Any], str],
    live: tuple[str | None, dict[str, Any] | None, Any, list[dict[str, Any]]],
    deliver: Callable[[str], None] | None,
    out: Any,
) -> tuple[str, str]:
    """The part of one replayed row that holds the injection lock: decide and type.

    Returns (step, closed): step is "typed" (verify it outside the lock), "skip" (nothing more to
    do for this row) or "stop" (leave the rest stranded); `closed` is the verdict this call already
    wrote (FOUND / UNKNOWN), else "".
    """
    from . import boxstuck
    from .messaging import _inject

    row, verdict = item
    jf, m, obs, rows = live
    msg_id, payload = str(row["id"]), str(row.get("pane_text") or "")
    # The rows and the plan were read BEFORE this lock: a concurrent replayer (the parked
    # watcher, a send to this pane, the monitor sweep, a revive) may have typed and closed
    # this row meanwhile, and an engine with no transcript record (codex) cannot show it.
    fresh = next((r for r in inflight(cfg, name) if r["id"] == msg_id), None)
    # W5: a row another replayer TYPED after our plan was made stays in flight for its whole
    # verify window, so "in flight" alone is no claim: its `entered_t` moved. Skip; the next pass
    # sees that replayer's verdict.
    if fresh is None or (fresh.get("entered_t") and fresh.get("entered_t") != row.get("entered_t")):
        return "skip", ""
    if _found(jf, row):
        close(cfg, name, msg_id, FOUND, replay=True)
        _log(cfg, row, FOUND, confirm="confirmed")
        return "skip", FOUND
    if verdict == BLIND:
        # ENTERED with nothing to read: the honest end is an explicit record, never a
        # blind copy. The operator is told where to look.
        close(cfg, name, msg_id, UNKNOWN, replay=True)
        _log(cfg, row, UNKNOWN, confirm="unknown")
        from . import errlog

        errlog.note(
            cfg,
            "outbox",
            "entered send could not be verified, not re-typed",
            f"from {row.get('from')} to {name}",
            id=msg_id,
        )
        print(
            f"cct outbox: a send from {row.get('from')} to '{name}' was ENTERED by a "
            f"sender that then died, and no transcript can settle it — "
            f"NOT re-typed (it might have run). Recorded as {UNKNOWN}; verify by eye "
            f"and re-send if absent: {str(row.get('text') or '')[:80]!r}",
            file=out,
        )
        return "skip", UNKNOWN
    if deliver is None and not _pane_ready(cfg, m, engine_name, obs, world, name):
        _say(cfg, name, "deferred", f"cct outbox: '{name}' is not idle — replay deferred", out)
        return "stop", ""  # Unit I: never a keystroke into a screen that is not a ready prompt
    _mark_twins(cfg, name, row, rows)
    try:
        if deliver is not None:
            _carry(cfg, name, msg_id, payload, deliver)
        else:
            _inject(
                cfg,
                world,
                name,
                engine_name,
                payload,
                between_type_and_enter=functools.partial(mark_entered, cfg, name, msg_id),
            )
    except Exception as e:  # noqa: BLE001 -- a guard refusal must leave the row, not drop it
        from . import errlog

        if getattr(e, "queueable", False):  # refused BEFORE the Enter (a form opened): no key fired
            unenter(cfg, name, msg_id=msg_id)
        errlog.note(  # the retrier runs every minute: one row per target per hour, not 60
            cfg,
            "outbox",
            "outbox replay refused, row kept",
            f"{name}: {e}",
            throttle_s=3600.0,
            key=name,
        )
        # #1156: a row parked for hours must reach the owner, once (note_held escalates after
        # _HELD_SECS of refusals and stays silent till the first delivery clears the incident).
        boxstuck.note_held(cfg, world, name, f"outbox replay refused: {str(e)[:60]}")
        _say(
            cfg,
            name,
            f"refused:{str(e)[:60]}",
            f"cct outbox: replay to '{name}' refused ({e}) — row kept",
            out,
        )
        return "stop", ""
    boxstuck.held_clear(cfg, name)  # a replayed keystroke got through: the incident is over
    return "typed", ""


def replay(
    cfg: Config,
    world: World,
    name: str,
    engine_name: str,
    *,
    exclude: str = "",
    deliver: Callable[[str], None] | None = None,
    out: Any | None = None,
) -> list[tuple[str, str]]:
    """Replay every STRANDED row for `name`; return [(id, verdict)] in the order handled.

    THE CALLER OWNS READINESS, as for inbox.drain: this is called from a point that has just
    proven the pane deliverable. It still re-classifies under the lock before any keystroke
    (Unit I), and a pane that is no longer a ready prompt leaves the rows stranded for the next
    pass. Holds the GLOBAL injection lock across the keystroke sequence for the same two reasons the
    drain does (no splicing, and order). NOT NESTED: callers reach this before taking it.

    `deliver` is the IPC carrier (no pane, no guards needed); otherwise `_inject`, with every
    human-draft guard a first send has. A guard refusal leaves that row stranded, never dropped.
    The verify windows of `entered` rows are waited out BEFORE the lock (phase 1); the lock is
    held for the keystrokes only (phase 2).
    """
    out = sys.stderr if out is None else out
    rows = stranded(cfg, name, exclude=exclude)
    if not rows:
        return []
    from .messaging import CONFIRMED as VFY_CONFIRMED
    from .messaging import POLL, _verify_turn, make_observer
    from .messaging import QUEUED as VFY_QUEUED
    from .throttle import throttle

    m = world.mapping(name)
    jf = transcripts.locate(cfg, m)
    best_effort = jf is None and (
        not opencodeid.can_prove(cfg, m)
        if (m or {}).get("engine") == "opencode"
        else not (m or {}).get("uuid")
    )
    handled: list[tuple[str, str]] = []
    twin_floor: dict[str, float] = {}  # payload -> when its last typed copy finished verifying
    plan = _plan(cfg, rows, jf, POLL)  # PHASE 1, no lock: the verify windows are waited here
    # PHASE 2: the keystrokes, under the lock, paced against THIS pane like any first send. The
    # lock is taken PER ROW and covers the keystrokes only: a row's verify (up to
    # send_verify_timeout) waits OUTSIDE it, so a replay of N rows into a busy pane cannot stall
    # every sender on the host for N verify windows (B4). Row order is kept: the loop is serial.
    obs = make_observer(cfg, world, name, "scrape")
    try:
        for row, verdict in plan:
            with throttle(cfg, target=name):
                step, closed = _replay_keys(
                    cfg, world, name, engine_name, (row, verdict), (jf, m, obs, rows), deliver, out
                )
            if closed:
                handled.append((str(row["id"]), closed))
            if step == "stop":
                break
            if step != "typed":
                continue
            msg_id, payload = str(row["id"]), str(row.get("pane_text") or "")
            # #1191: an identical row typed EARLIER in this pass already ran after this row was
            # opened, and would vouch for a copy that never ran: the window opens where the
            # twin's verify ended. (Not the keystroke for every row: a transcript may stamp whole
            # seconds, and an unproven row is rc 5, never a false rc 0.)
            since = max(_since(row), twin_floor.get(payload, 0.0))
            outcome, jf = _verify_turn(cfg, world, name, obs, jf, payload, since, m, best_effort)
            twin_floor[payload] = time.time()
            result = {VFY_CONFIRMED: CONFIRMED, VFY_QUEUED: QUEUED}.get(outcome, UNCONFIRMED)
            close(cfg, name, msg_id, result, replay=True)
            _log(cfg, row, result, confirm=outcome)
            print(
                f"cct outbox: replayed a stranded send from {row.get('from')} to '{name}' "
                f"({result})",
                file=out,
            )
            handled.append((msg_id, result))
    finally:
        obs.close()
    return handled


# ── the parked-row watcher ──────────────────────────────────────────────────
# A send that answered rc 5 QUEUED left its row for "the pane's next idle", but the only things
# that visit a pane are another send to it, its revive, a `cct monitor` sweep and the opt-in minute
# timer: on a host with none of those a parked row waited for ever (2026-12-03). The
# send that parks a row now starts ONE small watcher per target; it lives while a parked row is in
# flight (and at most WATCH_MAX), visits the pane with the same replay every other trigger uses
# (so the same transcript check, human-draft guard and verify), and exits when the row is gone.
WATCH_MAX = 6 * 3600.0
WATCH_FIRST = 2.0  # the first nap: a typical "cooking" turn ends within seconds
WATCH_CAP = 15.0


def autoreplay_on(cfg: Config) -> bool:
    """CCT_OUTBOX_AUTOREPLAY=0 turns the watcher off (the pre-fix behaviour); default on."""
    return cfg.env.get("CCT_OUTBOX_AUTOREPLAY", "1") != "0"


def _watch_lock(cfg: Config, name: str) -> str:
    return os.path.join(cfg.outbox_dir, f"{name}.watch.lock")  # not *.jsonl: not a target


def watcher_alive(cfg: Config, name: str) -> bool:
    """True iff a watcher for `name` holds its flock (probed with a non-blocking attempt)."""
    try:
        fd = os.open(_watch_lock(cfg, name), os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


def spawn_watcher(cfg: Config, name: str) -> bool:
    """Make sure a watcher runs for `name`; True iff one runs or was just started."""
    if not autoreplay_on(cfg):
        return False
    if watcher_alive(cfg, name):
        return True
    import subprocess

    try:
        subprocess.Popen(
            [*entry_argv(), "outbox", "--replay", name],
            env=cfg.child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    return True


def has_parked(cfg: Config, name: str) -> bool:
    """True iff a row for `name` is waiting on purpose (rc 5 QUEUED was answered for it)."""
    return any(r.get("parked") for r in inflight(cfg, name))


def watch(
    cfg: Config,
    name: str,
    visit: Callable[[], bool],
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Visit `name`'s pane with `visit()` until no parked row is left; return the passes run.

    One watcher per target (non-blocking flock; a second returns 0). `visit` is one replay
    attempt and returns False when the pane is gone for good (nothing left to wait for). The nap
    grows from WATCH_FIRST to WATCH_CAP; the loop ends at WATCH_MAX whatever happens, and the
    row then stays for any other trigger, as before.
    """
    try:
        fd = os.open(_watch_lock(cfg, name), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return 0
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0
        t0, nap, passes = clock(), WATCH_FIRST, 0
        while has_parked(cfg, name) and clock() - t0 < WATCH_MAX:
            passes += 1
            if not visit():
                break
            sleep(nap)
            nap = min(WATCH_CAP, nap * 1.5)
        return passes
    finally:
        os.close(fd)
