"""send / dm — the F2/F3 heart (TEST_SPEC §5).

THE invariant (SND-02, SPEC §5): exit 0  ⇔  a turn actually started. There is
NO fire-and-forget path: CCT_SEND_FAST only skips the settle wait, never the
outcome check. F3 fix: settle is PROGRESS-based — while the target's pane or
transcript is advancing we keep waiting; only a stall or the hard total
timeout fails. Control mode (-C) is the primary transport (ready EVENT,
%output confirmation); the scrape path is the seamless fallback (SND-21).

SECURITY (SND-11/HB-06 discipline): message bodies are DATA, never CODE —
every body travels as a subprocess argv element into `tmux set-buffer` /
`send-keys -l`. No shell string ever carries a body.

Bus: record ONLY on success (SND-19); `text` is the RAW message — the
`[from <sender>]` attribution is pane-injection only (fixture fact D2).
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import shlex
import shutil
import signal
import sys
import time
from typing import TYPE_CHECKING, Any, TypeVar

from . import (
    alerts,
    autoresume,
    boxstuck,
    cluster,
    codexid,
    engines,
    fswatch,
    headless,
    hooks,
    inbox,
    ipc,
    ledger,
    namehint,
    names,
    netoutbox,
    opencodeid,
    orgs,
    outbox,
    privacy,
    privdirs,
    ptyhost,
    queuewatch,
    reaper,
    sandboxmodel,
    sendcaps,
    sendkeys,
    sendledger,
    spawnlock,
    streaming,
    transcripts,
)
from . import mapping as mapping_mod
from .bus import log_message, stamp
from .config import Config
from .control import ControlChannel, ControlError
from .display import (
    VOICE_VIA_RE,
    claims_human,
    human_cli,
    names_human,
    pane_sender,
    voice_label,
    voice_via_ok,
)
from .errors import (
    EXIT_BLOCKED,
    EXIT_CONTESTED,
    EXIT_FAILED,
    EXIT_HELD,
    EXIT_NEEDS_LOGIN,
    EXIT_OK,
    EXIT_UNCONFIRMED,
    EXIT_USAGE,
    CctError,
    failed,
    usage,
)
from .lifecycle import (
    SELF_BARE,
    _resume_res,
    agent_runtime_env,
    create_session,
    has_controlling_tty,
)
from .resolve import SpawnArgs
from .throttle import defer_unlocked, take_ticket, throttle
from .tmuxctl import SEP, pane_target

if TYPE_CHECKING:
    from collections.abc import Callable

    from .resolve import World
    from .tmuxctl import Frame, Tmux

__all__ = ["dm", "send"]

_T = TypeVar("_T")

POLL = 0.2


# ── observers: how we watch the target (the ONLY transport difference) ──────
class ScrapeObserver:
    """Watch a target by scraping its pane (capture-pane polling)."""

    transport = "scrape"

    def __init__(self, cfg: Config, world: World, name: str) -> None:  # noqa: ARG002
        """Bind the observer to a target session (cfg kept for observer symmetry)."""
        self.world, self.name = world, name

    def pane_text(self) -> str:
        """Return the target's current pane text."""
        return self.world.tmux.capture_pane(self.name, scrollback=50)

    def frame(self) -> Frame | None:
        """Every read one classify takes of the pane, in ONE tmux exec (None: read them singly)."""
        return _frame_of(self.world.tmux, self.name)

    def wait_tick(self) -> None:
        """Sleep one poll interval."""
        time.sleep(POLL)

    def close(self) -> None:
        """Release observer resources (no-op for the scrape transport)."""


class ControlObserver:
    """Watch a target via a -C control channel (event-driven wakeups).

    wait_tick sleeps on the %output stream, so we wake the instant the target
    produces output instead of fixed polling.
    State classification still reads the CURRENT screen (capture-pane) — the
    %output stream alone can't report a marker already on the pane at attach
    (an idle target emits nothing). Channel death (SND-21) surfaces as
    ControlError from either call.
    """

    transport = "control"

    def __init__(self, cfg: Config, world: World, name: str) -> None:
        """Open a control channel to the target (raises ControlError on failure)."""
        self.world, self.name = world, name
        self.chan = ControlChannel(cfg, name)  # raises ControlError -> fallback

    def pane_text(self) -> str:
        """Pump the event stream, then return the target's current pane text."""
        self.chan.pump(0)  # raises ControlError on death
        return self.world.tmux.capture_pane(self.name, scrollback=50)

    def frame(self) -> Frame | None:
        """The pane's reads in one exec, after pumping the event stream (None: read singly)."""
        self.chan.pump(0)  # raises ControlError on death
        return _frame_of(self.world.tmux, self.name)

    def wait_tick(self) -> None:
        """Block on the %output event stream for one poll interval."""
        self.chan.pump(POLL)  # blocks ON the event stream

    def close(self) -> None:
        """Close the control channel."""
        self.chan.close()


def _obs_frame(obs: ScrapeObserver | ControlObserver) -> Frame | None:
    """`obs.frame()` where the observer has one (a test double may not): None otherwise."""
    fn = getattr(obs, "frame", None)
    return fn() if fn else None


def _frame_of(tmux: Tmux, name: str) -> Frame | None:
    """`tmux.frame` where the tmux object has one (a test double may not): None otherwise."""
    fn = getattr(tmux, "frame", None)
    return fn(name, 50) if fn else None


def make_observer(
    cfg: Config, world: World, name: str, transport: str | None = None
) -> ScrapeObserver | ControlObserver:
    """Build the transport observer (scrape unless a control client is asked for).

    A `tmux -C` client per send was the trigger of the tmux 3.4 #4980 server crash (control-client
    churn), and it was only ever an event-driven wakeup, so it is built only for
    CCT_SEND_CONTROL=on or a forced CCT_SEND_TRANSPORT=control.
    """
    t = transport or cfg.send_transport or "auto"
    if t in ("scrape", "ipc") or (t != "control" and not cfg.send_control):
        # ipc: the pane is only READ (best-effort classify in _verify_turn), never driven, so
        # the read-only observer is the right one and no control client need be attached.
        return ScrapeObserver(cfg, world, name)
    try:
        return ControlObserver(cfg, world, name)
    except ControlError as e:
        if t == "control":
            raise failed(f"cct send: control transport required but unavailable: {e}") from e
        return ScrapeObserver(cfg, world, name)


def _to_scrape(cfg: Config, world: World, target: str, obs: Any) -> ScrapeObserver:
    """SND-21: the control channel died; drop it and watch the pane by scraping instead."""
    obs.close()
    return ScrapeObserver(cfg, world, target)


def _retry_on_scrape(
    cfg: Config, world: World, target: str, obs: Any, run: Callable[[Any], _T]
) -> tuple[_T, Any]:
    """`run(obs)`; if the control channel dies under it, run it ONCE more on the scrape path.

    Returns (result, the observer now in use). Only for steps that are safe to restart from the
    top on a different transport: a settle wait (nothing typed yet, or the reads after a typed
    message are all read-only) and the verify pass (read-only once Enter has fired), so a
    transport switch can never double a delivery.
    """
    try:
        return run(obs), obs
    except ControlError:
        obs = _to_scrape(cfg, world, target, obs)
        return run(obs), obs


# ── helpers ──────────────────────────────────────────────────────────────────
def _tail(text: str | None, n: int = 6) -> str:
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    return "\n".join(lines[-n:])


def _pane_or_empty(obs: Any) -> str:
    """The pane text for the refusal's `[matched: ...]` hint; '' when no observer can give one."""
    return obs.pane_text() if obs is not None else ""


def _classify(
    cfg: Config,
    m: dict[str, Any] | None,
    engine_name: str,
    obs: ScrapeObserver | ControlObserver,
    world: World,
    name: str,
    frame: Frame | None = None,
) -> str:
    # DLG stale-pane rule: error states are TIME-gated through the ONE shared
    # gate (transcripts.time_gate_error) — a replayed pre-start error is
    # history; a fresh (or unprovable) one refuses.
    #
    # `frame` (finding 4): the five reads below taken in ONE tmux exec by the caller's tick.
    if frame.dead if frame else world.tmux.pane_dead(name):
        return "dead-pane"  # #112: a dead pane paints its last prompt; the text would read idle
    pane = frame.scroll if frame else obs.pane_text()
    tail = _tail(pane)
    if frame:
        empty = engines.input_is_empty(engine_name, frame.plain, frame.cursor, frame.esc)
    else:
        empty = _input_empty(world.tmux, name, engine_name)
    raw = streaming.promote(
        world.tmux, name, engine_name, engines.classify(engine_name, tail, input_empty=empty)
    )
    state = transcripts.time_gate_error(cfg, m, engine_name, raw, tail)
    # an open question is a dialog: rc 2, never typed into (P0 2026-12-15). After the gate, which
    # re-reads the six rows of a replayed error and would call a form there idle.
    return engines.on_screen(engine_name, pane, state, empty)


def _input_empty(tmux: Tmux, name: str, engine_name: str) -> bool | None:
    """#15 c2: is the input line EMPTY? (cursor + non-dim content, doubly redundant).

    ALL THREE READS ARE TAKEN HERE, IN ONE FRAME — that is the whole point of
    the signature. `cursor_x/y` are VISIBLE-pane coordinates, so the row the
    cursor names can only be located in a VISIBLE-pane capture; the state text
    the send path passes around is a SCROLLBACK capture (`-S 50`), whose row
    indices are shifted by however much history the pane holds. Hand this
    decision one of those and it can never anchor the cursor's row, so it
    answers "undecidable" and every caller falls back to refusing — on every
    pane that has scrolled even once, which in the field is all of them
    (measured live: a 54-row scrollback capture against a 24-row pane turned a
    correct EMPTY into None). Taking a pane argument at all was what made that
    mistake expressible, so it no longer takes one.
    """
    frame_fn = getattr(tmux, "frame", None)  # one tmux exec for all three reads (a double may not)
    fr = frame_fn(name) if frame_fn else None
    if fr:
        return engines.input_is_empty(engine_name, fr.plain, fr.cursor, fr.esc)
    return engines.input_is_empty(
        engine_name, tmux.capture_pane(name), tmux.cursor(name), tmux.capture_pane_esc(name)
    )


def _draft_present(tmux: Tmux, name: str, engine_name: str, pane: str) -> bool:
    """Is there a HUMAN DRAFT on the input line (R1's trigger)?

    Text must be visible AND not PROVEN to be the engine's own painted hint.
    Proven-empty is the only thing that clears it: an undecidable read — older
    tmux, an unreadable pane, a cursor parked off the prompt row — falls back to
    protecting the text, never to overwriting it.
    """
    line = engines.input_line_text(engine_name, pane)
    if not line:
        return False  # nothing painted: nothing to protect
    if line.lower() == engines.QUEUE_PLACEHOLDER:
        return False  # the ENGINE's queue hint (as `_settle` reads it), never the human's text
    return _input_empty(tmux, name, engine_name) is not True


def _squash(s: str | None) -> str:
    """Whitespace-free comparison form (R2): pane wraps insert breaks mid-word."""
    return re.sub(r"\s+", "", s or "")


# R2-HOTFIX: claude COLLAPSES a multi-line or long paste into a placeholder '[Pasted text #N +M
# lines]', so the read-back can never equal our text. A BARE placeholder is proof OUR paste landed
# (the C-u before it emptied the box, and only a PASTE collapses; concurrent keystrokes render
# literally and still contest). The +M count is deliberately not matched against our line count
# (its semantics are fuzzy; an exact gate re-introduces false refusals).
_PASTE_PLACEHOLDER_RE = re.compile(r"^\[pasted text #\d+( \+\d+ lines?)?\]$")

# The bus qualifier for the ENTER-AT-MOST-ONCE "Enter fired, turn unconfirmable" outcome.
_UNCONFIRMED = "delivered-unconfirmed"
# REASON-AWARE REMOVAL (field capture 2026-09-02): claude removes a queued payload with
# reason=absorbed_mid_turn when the RUNNING TURN CONSUMED it. That is terminal SUCCESS, and
# treating it as a discard is precisely inverted — it is what made send re-type a message the
# target had already taken. Genuine discards keep the old handling; only this reason is
# delivery.
_ABSORBED = "absorbed_mid_turn"
_QUEUED = "delivered-queued"  # #15: PROVEN queued by the target's own record
_POPPED = "popped-into-human-draft"  # M19c: a human popAll moved it into their input box
_HELD = "held-by-inbound-gate"  # #129: reached the harness, NOT Claude; never a delivery
_PARKED = "parked-on-wake"  # INB: accepted into the inbox, NOT delivered and NOT a revive


def _transcript_file(cfg: Config, m: dict[str, Any] | None) -> str | None:
    """The file delivery is VERIFIED against (TRL): the chain's TERMINAL file.

    Never the stored uuid's pre-roll file, where a delivered payload would never appear and a
    retry would then type it twice.
    """
    return transcripts.locate(cfg, m)


def _opencode_first_prompt_file(
    cfg: Config, m: dict[str, Any] | None, payload: str, since: float
) -> str | None:
    """The session of an opencode agent that has no id yet, proven by the prompt we just typed."""
    if (m or {}).get("engine") != "opencode":
        return None
    sid = opencodeid.session_from_prompt(cfg, m, payload, since)
    return transcripts.locate(cfg, {**(m or {}), "uuid": sid}) if sid else None


def _codex_first_prompt_file(cfg: Config, m: dict[str, Any] | None, payload: str) -> str | None:
    """The rollout of a codex agent that has no id yet, found from the prompt we just typed.

    A fresh codex agent has no uuid until its first prompt (the rollout does not exist before it),
    so the first send could resolve no transcript and ran out the verify window: rc 5 after 26 s
    although the turn ran at once (measured, cct-experiments-manager). Codex records every prompt
    with its session id in history.jsonl; exactly one row with our exact text names the session.
    Read-only: the id is persisted by `capture_after_send` once the send is confirmed.
    """
    mm = m or {}
    if mm.get("engine") != "codex" or str(mm.get("uuid") or "").strip():
        return None
    sid = codexid.id_from_history(cfg, payload.strip())
    if not sid or sid == codexid.ID_UNKNOWN:
        return None
    return transcripts.codex_rollout(cfg, sid)


def _user_count(jf: str | None) -> int | None:
    return transcripts.user_line_count(jf) if jf else None


def _die_if_dead(world: World, name: str) -> None:
    if not world.tmux.has_session(name):
        raise failed(f"cct send: target '{name}' died mid-send — nothing delivered")


class _Progress:
    """F3: progress-based settle.

    Advancing pane/transcript resets the stall
    clock; only a genuine stall (settle_timeout without progress) or the hard
    total timeout gives up.
    """

    def __init__(self, cfg: Config, obs: ScrapeObserver | ControlObserver, jf: str | None) -> None:
        """Snapshot the start time and initial pane/transcript state."""
        self.cfg, self.obs, self.jf = cfg, obs, jf
        self.t0 = time.monotonic()
        self.last_progress = self.t0
        self.pane_snap = ""
        self.count_snap: int | None = -1

    def tick(self, pane: str | None = None) -> None:
        """Advance the settle clock; raise on stall or hard total timeout.

        `pane`: the capture this tick's frame already holds (one tmux exec, not one more).
        """
        if pane is None:
            pane = self.obs.pane_text()
        count = _user_count(self.jf)
        if pane != self.pane_snap or (count is not None and count != self.count_snap):
            self.pane_snap, self.count_snap = pane, count
            self.last_progress = time.monotonic()
        now = time.monotonic()
        # IDLE-BG: these two refusals were the only trace of a pane that was deliverable but read
        # busy, and they were not a record (not wrapped in _bounced, never reach log_message): the
        # failure was STORED NOWHERE, so the unconfirmed-send rate (every row of which is a send
        # whose text WAS typed) could not measure it. Marked now, so before/after is settle-timeout
        # bounces to targets carrying background work.
        if now - self.t0 > self.cfg.send_total_timeout:
            raise _bounced(
                failed(
                    "cct send: hard total timeout — target never became "
                    "ready; NOT delivered (explicit failure, never silent)"
                ),
                "settle-timeout",
            )
        if now - self.last_progress > self.cfg.send_settle_timeout:
            raise _bounced(
                failed(
                    "cct send: target stalled (no pane/transcript progress "
                    f"for {self.cfg.send_settle_timeout:.0f}s); NOT delivered"
                ),
                "settle-timeout",
            )


_BLOCK_STATES: dict[str, tuple[int, str]] = {
    "blocked": (
        EXIT_BLOCKED,
        "blocked: a dialog is up — a human must answer it "
        "(cct <name> to attach); message NOT typed",
    ),
    "usage_capped": (
        EXIT_BLOCKED,
        "blocked: usage limit reached — waiting won't help right now; message NOT typed",
    ),
    "rate_limited": (EXIT_BLOCKED, "blocked: target is rate-limited; message NOT typed"),
    "needs_login": (
        EXIT_NEEDS_LOGIN,
        "needs_login: target hit an auth error — attach and run /login; message NOT typed",
    ),
    # #112: the pane's process exited and remain-on-exit kept it on screen (a crashed pty-host
    # face mid-respawn, or a respawn storm the holder gave up on). Nothing reads keys there.
    # rc 3, not 2: the holder respawns a face within milliseconds, so a retry is the right call;
    # after a storm `cct restart <name>` is the fix the text names.
    "dead-pane": (
        EXIT_FAILED,
        "target pane is DEAD (its process exited; a pty-host respawn or `cct restart <name>` "
        "brings it back); message NOT typed — retry",
    ),
}


def _bounced(err: CctError, reason: str) -> CctError:
    """Mark a refusal as a BLOCKED INBOUND, for the comm ledger (VIS-LEDGER #41).

    The mark rides the exception rather than being re-derived from its message text: the
    refusal sites live in `_settle`/`_inject`, neither of which knows the sender or the
    message body, while the only place that knows both is `send`'s outer handler. Matching on
    wording there would couple the ledger to error prose that gets reworded for humans; an
    attribute cannot drift that way. rc 3 also covers plenty of failures that are NOT the
    target's state, so "which exit code" alone cannot answer this either.
    """
    err.bounce_reason = reason  # type: ignore[attr-defined]
    return err


_FROM_STAMP = re.compile(r"^\[from ([^\]]*)\]\s*")


def _pane_attribution(msg: str, attrib: str, *, attribute: bool) -> str:
    """The PANE text for `msg`: always stamped with the RESOLVED sender.

    PANE-STAMP (2026-10-18: the header is never the sender's to edit). This used to skip
    the stamp whenever the body merely STARTED WITH "[", a heuristic for relays that re-send
    already-tagged text. It overmatched in two directions, and the bus row stayed truthful
    both times, so neither was visible from the log:

    * A SUBJECT-STYLE OPENER lost its attribution entirely. "[TT Direct Post MAJOR ...]"
      suppressed the stamp, so the recipient's pane showed NO sender at all — measured live,
      tools-manager -> agent-manager, 2026-10-18T21:51Z.
    * AN AGENT COULD CLAIM TO BE ANYONE. A body opening "[from <human>]" was passed through
      verbatim and the pane presented an agent's message as the human's. Same spoofing class
      as #46 RELAY-ATTR, on the channel agents actually read.

    So the skip is now narrow: pass through ONLY a "[from <name>]" opener whose name matches
    the resolved attribution exactly, which is the relay case it was written for and the only
    one where stamping again would double it. A mismatched claim is REPLACED by the resolved
    one; a non-"[from" bracket is stamped in front of itself.

    The forged claim is not lost, it is just not believed: the BUS row carries the RAW message
    (C1), so the attempt stays on the record while the pane shows who actually sent it.
    """
    return _submittable(_stamped(msg, attrib, attribute=attribute))


def _submittable(text: str) -> str:
    r"""A text ending in a backslash is not submitted by the engine's Enter.

    Claude Code reads `\` + Enter as "insert a newline" (and drops the backslash): the human's dash
    send "restarty ...\" sat unsubmitted in the box for 50 min (rc 5, then every later send was
    refused: the box no longer matched the text cct typed). A trailing space keeps the text and
    makes the Enter a submit.
    """
    return text + " " if text.endswith("\\") else text


def _stamped(msg: str, attrib: str, *, attribute: bool) -> str:
    if not attribute:
        return msg  # the heartbeat supplies its own [heartbeat] prefix
    claim = _FROM_STAMP.match(msg)
    if claim is None:
        return f"[from {attrib}] {_one_header(msg)}"
    if claim.group(1) == attrib:
        return _one_header(msg)  # a relay's own true stamp: never doubled
    body = msg[claim.end() :]
    return f"[from {attrib}] {_one_header(body)}" if body else f"[from {attrib}]"


def _one_header(text: str) -> str:
    """#59: a body LINE that starts with `[from ` would read as a second header on the pane.

    The reader anchors the first line only (`_FROM_STAMP` has no MULTILINE), so a forged
    second line was never believed by cct -- but the agent reading its pane has no such anchor.
    A leading space keeps the text and takes the header shape away; the bus row keeps the raw
    body (C1), so nothing is lost from the record.
    """
    head, nl, rest = text.partition("\n")
    if not nl:
        return text
    fixed = [(" " + ln) if ln.startswith("[from ") else ln for ln in rest.split("\n")]
    return head + "\n" + "\n".join(fixed)


def _compacting(obs: ScrapeObserver | ControlObserver, pane: str | None = None) -> bool:
    """Is the pane mid-compaction? That swallows keystrokes (REVIVE-WAIT): never queued into."""
    # Deliberately the loose test: the prompt row can sit BELOW the compaction line, and a false
    # positive only means we wait as before, while a miss types into a pane that swallows it.
    return "compacting" in _tail(obs.pane_text() if pane is None else pane).lower()


def _screen_hint(cfg: Config, name: str, state: str, pane: str) -> str:
    """What a refusal quotes from the target's screen; nothing for a private target."""
    seen = engines.matched_marker(_tail(pane), state)
    hint = f" [matched: {seen!r}]" if seen else ""
    screen = _tail(pane, 12)  # a dialog is taller than 6 rows
    if state == "blocked" and (why := engines.dialog_title(screen)):
        hint += f" [dialog: {why}]"
    return "" if hint and privacy.hidden(cfg, (name,)) else hint


def _settle(
    cfg: Config,
    world: World,
    name: str,
    engine_name: str,
    obs: ScrapeObserver | ControlObserver,
    jf: str | None,
    m: dict[str, Any] | None,
    *,
    skip_wait: bool = False,
    queue_busy: bool = False,
    stash_pty: bool = False,
    wait_compaction: bool = False,
) -> str:
    """Wait for a READY-AND-EMPTY target.

    Returns on idle; raises on blocked/login/
    timeout/death. skip_wait (fast mode / --high) still refuses blocked
    states — it skips only the idle wait.

    DLG/HTY R1 (attached-client discriminator): a non-empty input line is a
    live HUMAN DRAFT only when a tmux client is ATTACHED — then we wait
    (bounded, even under skip_wait) and fail LOUD, never C-u/Escape/paste.
    DETACHED non-empty input is a stale remnant of a prior half-ingested
    attempt: the SND-16c C-u+retype path stays allowed (exactly-once retry for
    the detached fleet). The queued-messages placeholder is NEITHER: it marks
    claude's mid-turn queue, C-u must never gamble with it — conservative wait
    then loud failure regardless of attachment.

    queue_busy (M18, the default for a claude/codex target) is the narrow half of fast mode: a
    target MID-TURN (cooking) is not waited for, because the engine's own queue takes the line.
    Booting and every blocked state keep their wait/refusal, and so does a human draft.

    wait_compaction (--high): skip_wait still waits out a compaction, which swallows keystrokes.
    """
    prog = _Progress(cfg, obs, jf)
    resume_tried = False
    while True:
        fr = _obs_frame(obs)  # ONE tmux exec for this tick's reads; None = read them singly
        if fr is None:
            _die_if_dead(world, name)
        state = _classify(cfg, m, engine_name, obs, world, name, fr)
        if state in _BLOCK_STATES:
            # AUTO-RESUME on the SEND path (AR-10). A dormant revive parks on the resume
            # picker, and the monitor would clear it at the next sweep — but the use case is
            # "DM a stuck agent and get through NOW", so waiting up to a sweep is the wrong
            # answer. ONE attempt per send: the picker appears once, and a retry loop against
            # a dialog that is not moving is exactly what the liveness rule refuses to do.
            # Every outcome other than 'answered' falls through to the refusal unchanged.
            if (
                state == "blocked"
                and not resume_tried
                and autoresume.answer_resume_picker(cfg, world, name) == "answered"
            ):
                resume_tried = True
                continue
            code, msg = _BLOCK_STATES[state]
            hint = _screen_hint(cfg, name, state, fr.scroll if fr else _pane_or_empty(obs))
            raise _bounced(CctError(f"cct send: {msg}{hint}", code), state)
        if state in ("idle", "idle_bg"):
            # idle_bg = ready prompt, empty input, background task alive. Deliverable: the pane
            # is waiting for input. This is the whole point of the sub-state — before it, such a
            # target was unreachable until its background job ended, which for a gate watcher or
            # a dashboard server is hours.
            # RETURNED, not just acted on: this verdict is the only record of what the pane looked
            # like at typing time, and it is stamped on the bus row as `target_state`.
            return state
        if state == "input_busy":
            # NOTE (#15 c2): no hint check is needed here. classify() already
            # received the cursor+dim verdict, so an engine-painted suggestion
            # resolves to 'idle' and returns above — reaching input_busy means
            # the line holds real input, or the read was undecidable.
            line = engines.input_line_text(engine_name, fr.scroll if fr else obs.pane_text()) or ""
            queued = line.lower() == engines.QUEUE_PLACEHOLDER
            if not queued and (stash_pty or not world.tmux.has_human_client(name)):
                return state  # verified PTY stash, or the detached remnant path (SND-16c)
            if queued and (skip_wait or queue_busy):
                # The placeholder is the ENGINE's hint that its queue is non-empty, not text in the
                # box (a dim one already reads `idle` and is C-u'd over on every send). Waiting for
                # it to clear is waiting for the turn to end, which is exactly what the fast paths
                # exist not to do; typing queues the line behind the others.
                return state
            why = "queued messages pending" if queued else "human draft (attached client)"
            try:
                prog.tick(fr.scroll if fr else None)
            except CctError as e:
                raise _bounced(
                    failed(
                        f"cct send: input line busy — {why} on '{name}'; "
                        f"message NOT typed — retry later"
                    ),
                    "queued-pending" if queued else "human-draft",
                ) from e
            obs.wait_tick()
            continue
        if (
            skip_wait and not (wait_compaction and _compacting(obs, fr.scroll if fr else None))
        ) or (
            queue_busy and state == "cooking" and not _compacting(obs, fr.scroll if fr else None)
        ):
            return state  # inject over busy/booting, verified after — NEVER over input
        prog.tick(fr.scroll if fr else None)  # cooking/booting: wait for the event
        obs.wait_tick()


_TYPED_KEEP = 8  # texts remembered per pane
_TYPED_TTL = 600.0  # seconds a typed text still vouches for an echo in the box
_CHIP_ONLY = re.compile(r"\[(pasted\s*text|image)\s*#\d+[^\]]*\]", re.IGNORECASE)  # box is squashed
_CHIP_WINDOW = 120.0  # seconds a killed sender's collapsed paste is still recognised as ours
_CHIP_MIN_LEN = 200  # a text this long (or multi-line) is collapsed to a chip by the engine
_ECHO_WINDOW = 5.0  # a just-typed text may show painted rows under it for this long


def own_vibe_chip(cfg: Config, name: str, box: str, own: tuple[str, ...] = ()) -> bool:
    """Is `box` a bare vibe "[Pasted N characters]" marker whose count names OUR text?

    P1 2026-12-21 (vibe-humangate-g): a 1279-char cct paste collapsed to a bare
    "[Pasted 1279 characters]" marker whose Enter never submitted, and every chip check keyed
    on claude's "[pasted text" literal — so cct called its OWN paste a foreign human draft for
    20 minutes and refused all mail. The vibe count is EXACT, so it is stronger proof than the
    claude chip's window: N must equal the character (or UTF-8 byte) count of a text cct typed
    here moments ago (the typed journal), parked for this target (an in-flight outbox row —
    the killed sender's replay lives on however long the wedge lasted), or typed by THIS send
    (`own`). A human pasting a byte-identical length is the accepted trade, the same one
    `_clear_own_residue` makes with whole-payload byte equality.
    """
    n = engines.vibe_chip_count(box)
    if n is None:
        return False
    texts = [*own]
    for row in outbox.inflight(cfg, name):
        texts += [str(row.get("text") or ""), str(row.get("pane_text") or "")]
    texts += [x for _, x in _recent_typed(cfg, name)]
    return any(len(t) == n or len(t.encode("utf-8")) == n for t in texts if t)


def _typed_path(cfg: Config, name: str) -> str:
    return os.path.join(cfg.send_stamp_dir, f"{name}.typed")


def _note_typed(cfg: Config, name: str, text: str) -> None:
    """Remember that cct typed `text` into `name` (under the injection lock, before its Enter).

    The box can still SHOW a submitted or half-submitted text of ours when the next sender looks
    (a parallel send, an inbox backlog row, a killed sender's remnant): that echo is proof the text
    is ours, and nothing else is, so every injection leaves a short per-pane record. Best effort.
    """
    path = _typed_path(cfg, name)
    now = time.time()
    keep = [(t, x) for t, x in _recent_typed(cfg, name, now) if x != text][-(_TYPED_KEEP - 1) :]
    with contextlib.suppress(OSError):
        privdirs.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as fh:
            json.dump([*keep, (now, text)], fh)


def _recent_typed(cfg: Config, name: str, now: float | None = None) -> list[tuple[float, str]]:
    now = time.time() if now is None else now
    try:
        with open(_typed_path(cfg, name), encoding="utf-8") as fh:
            rows = json.load(fh)
        return [(float(t), str(x)) for t, x in rows if now - float(t) < _TYPED_TTL]
    except (OSError, ValueError, TypeError):
        return []


def _own_remnant(cfg: Config, name: str, box: str, own: tuple[str, ...]) -> bool:
    """Is the visible box text a remnant of OUR OWN typing (SND-16c's half-ingested paste)?

    Proof, not guess: it is a prefix of (or starts with) a text this send is typing, or a text in
    an in-flight outbox row of this target (a killed sender's remnant, replayed first).
    """
    # a cooked-mode pty echoes the bracketed-paste markers literally (as `_clear_own_residue` reads)
    box = _squash(box).replace("^[[200~", "").replace("^[[201~", "")
    now = time.time()
    texts = [*own]
    for row in outbox.inflight(cfg, name):
        texts += [str(row.get("text") or ""), str(row.get("pane_text") or "")]
    # a prefix of our text (a half-ingested paste)
    if box and any(_squash(t).startswith(box) for t in texts if t):
        return True
    # or the text THIS send is typing followed by what the engine painted under it (a spinner row
    # read as a continuation line): moments old, so no human can have edited it
    if box and any(box.startswith(_squash(t)) for t in own if t):
        return True
    # our own LONG paste collapsed by the engine to a bare "[Pasted text #1 +5 lines]" chip, left by
    # a sender that died before Enter (Fable 4 #7): proven by a long/multi-line text we typed here
    # moments ago; any other chip is a human's
    if _CHIP_ONLY.fullmatch(box) and any(
        now - t < _CHIP_WINDOW and ("\n" in x or len(x) > _CHIP_MIN_LEN)
        for t, x in _recent_typed(cfg, name, now)
    ):
        return True
    # our own paste collapsed by VIBE into a bare "[Pasted N characters]" marker: the count
    # names our text exactly (chars or bytes) — this send's, the typed journal's or an
    # in-flight outbox row's — with no time window (P1 2026-12-21: the marker was called a
    # foreign human draft for 20 min because no reader knew the shape)
    if own_vibe_chip(cfg, name, box, own):
        return True
    # a text cct typed here a moment ago (a parallel send's or a backlog row's echo): EQUAL, and
    # "starts with" (the engine painting a row under it) only within `_ECHO_WINDOW` seconds of the
    # typing. Later, a popped message a human edited (or two popped messages) also starts with it
    # and clearing that deletes their work (Fable 4 #1)
    return bool(box) and any(
        box == _squash(x) or (now - t < _ECHO_WINDOW and box.startswith(_squash(x)))
        for t, x in _recent_typed(cfg, name, now)
        if _squash(x)
    )


def _clear_or_recover_residue(
    cfg: Config,
    world: World,
    name: str,
    engine_name: str,
    deliver: Callable[[str], object],
    own: tuple[str, ...] = (),
) -> None:
    """Clear the input line before typing, but only text PROVEN ours; never discard anything else.

    Visible box text is one of three things (M21c: the pen path DELETED a popped message by
    clearing text nothing proved was ours):
      * a journaled cct payload a human popped back (equal to a queued/popped send for this
        target; read BEFORE any clear): C-e, clear loop, verify empty, claim, tell its sender,
        type it FIRST through `deliver` (the caller's carrier), then the caller's own message;
      * a remnant of our own typing (`_own_remnant`): the SND-16c clear, as before;
      * anything else is unproven: refuse rc 3 human-draft with NO keystroke. A human's draft is
        never cleared, and an unattended pane is not wedged by what a journal can prove.
    An empty or unreadable box takes the unconditional first C-u (SND-16c: an unrendered remnant).
    Text that survives the clear (C-u kills only cursor -> line start) is refused too, so nothing
    is ever typed onto it (M21: a paste glued behind popped text as ONE user row).
    """
    tmux = world.tmux
    pane = tmux.capture_pane(name, scrollback=50)
    box = engines.input_line_text(engine_name, pane) or ""
    present = _draft_present(tmux, name, engine_name, pane)
    found = queuewatch.find_residue(cfg, name, box) if present else []
    if present and not found and not _own_remnant(cfg, name, box, own):
        raise _refused_residue(cfg, world, name)
    if found:
        tmux.run("send-keys", "-t", pane_target(name), "C-e")
    cleared = _clear_input(tmux, name, engine_name)
    # A proven-empty read is what `_draft_present` itself answers False on, so repeating it (a
    # capture plus a cursor read, ~20 ms a send) only matters when the clear stalled.
    if not cleared and _draft_present(
        tmux, name, engine_name, tmux.capture_pane(name, scrollback=50)
    ):
        raise _refused_residue(cfg, world, name)
    boxstuck.clear(cfg, name)
    # ONE box copy is ONE message: identical journaled payloads are duplicates (two identical
    # nudges), so one is typed and the rest are claimed silently (Fable 4 #5).
    for i, (fname, rec) in enumerate(found):
        if not queuewatch.claim_residue(cfg, fname):
            continue  # a lost claim race: the winner delivers
        if i:
            continue
        try:
            deliver(str(rec["payload"]))
        except BaseException:
            queuewatch.restore_residue(cfg, fname, rec)  # the box was cleared: never say delivered
            raise
        defer_unlocked(functools.partial(queuewatch.tell_recovered, cfg, rec))


def _refused_residue(cfg: Config, world: World, name: str) -> CctError:
    """The rc 3 refusal for box text cct cannot prove is its own, PARKED for the next idle.

    M21e 1: a final rc 3 made an unattended pane refuse ALL mail forever. The send is parked in
    the outbox (like the stash path's draft refusal) and replayed when the box is free; the text
    in the box is never cleared. Repeated refusals flag the pane and alert its manager.
    """
    defer_unlocked(lambda: boxstuck.note_refusal(cfg, world, name))  # an alert is a send
    err = _bounced(
        failed(
            f"cct send: input line busy — '{name}' has text in its input box that cct cannot "
            f"prove is its own (a human draft, or a message popped back into the box); it was "
            f"NOT cleared and the message was NOT typed — retry later"
        ),
        "human-draft",
    )
    err.queueable = True  # type: ignore[attr-defined]
    err.park_note = (  # type: ignore[attr-defined]
        f"'{name}' has text in its input box that cct cannot prove is its own, so the message "
        f"is QUEUED (outbox) and is typed at the pane's next idle, once that text is gone; "
        f"nothing was typed now and the text was NOT cleared."
    )
    return err


def _inject(
    cfg: Config,
    world: World,
    name: str,
    engine_name: str,
    text: str,
    between_type_and_enter: Callable[[], None] | None = None,
    own: tuple[str, ...] = (),
) -> None:
    """Type the message: buffer + bracketed paste then Enter (argv-only, never shell).

    `own`: texts the CALLER typed a moment ago (an inbox drain's earlier rows): a line still
    showing one is our own echo, not a stranger's text (`_own_remnant`).

    Runs under the throttle lock. Two human-draft guards bracket the
    keystrokes (HTY R1/R2): before the C-u — an ATTACHED client's non-empty
    input line is a live draft, refuse (the settle-loop check races a human
    typing in the window since); and before the Enter — the input line must
    end with OUR text (wrap-robust visible-tail match), else a human typed
    during the paste window (TOCTOU): no Enter, no C-u, loud failure, the
    merged text stays visible for the human.
    """
    tmux = world.tmux
    if tmux.has_human_client(name) and _draft_present(
        tmux, name, engine_name, tmux.capture_pane(name, scrollback=50)
    ):
        raise failed(
            f"cct send: input line busy — human draft (attached client) on "
            f"'{name}'; message NOT typed — retry later"
        )
    # SND-16c: CLEAR the input line before typing (C-u). A half-ingested earlier attempt (TUI
    # partial-eat) leaves a remnant that a retry would concatenate onto, so clearing first makes
    # the delivered text byte-exact, exactly once. M21: C-u kills only from the cursor to the line
    # START, so text the engine put back (a human popAll: cursor at its head) survives it and a
    # paste lands GLUED in front as ONE user row (7/7 in the M21 bench).
    _clear_or_recover_residue(
        cfg,
        world,
        name,
        engine_name,
        lambda t: _inject(cfg, world, name, engine_name, t),
        (text, *own),
    )
    buf = f"cctsend{os.getpid()}"
    # THE BODY RIDES STDIN (`load-buffer -`), NEVER ARGV (BIG). Measured on tmux 3.4: `set-buffer
    # <text>` is refused with "command too long" from ~20 000 chars (16 000 passes), and the
    # refusal surfaced as rc 3 -- the RETRYABLE class -- for a body that was permanently too
    # big, so every rc-gated retry loop hammered it. load-buffer over stdin took 300 KB without
    # complaint. It also keeps the message text out of `ps`, where argv is readable by every
    # same-host user for the life of the tmux client.
    netoutbox.typing_started()  # the payload's first keystroke: a crash after this is "delivered"
    # ONE tmux exec for both steps (S2): tmux runs a `;` list in one invocation, stdin still feeds
    # load-buffer, and the list aborts at its first error (nothing is pasted from a failed load).
    r = tmux.run(
        "load-buffer", "-b", buf, "-", SEP, "paste-buffer", "-p", "-d", "-b", buf,
        "-t", pane_target(name), stdin=text,
    )  # fmt: skip
    if r.returncode != 0:
        raise failed(f"cct send: tmux load-buffer/paste-buffer failed: {r.stderr.strip()}")
    _note_typed(cfg, name, text)
    if cfg.test_hook("CCT_TEST_SEND_KILL_AFTER") == "type":  # SND-20 hook
        os.kill(os.getpid(), signal.SIGKILL)
    hook_draft = cfg.test_hook("CCT_TEST_INJECT_DRAFT")  # HTY-03 race seam
    if hook_draft:
        tmux.send_literal(name, hook_draft)
    if between_type_and_enter:  # SND-21 death point
        between_type_and_enter()
    from .tmuxctl import await_typed

    await_typed(tmux, name, text, budget=0.15)  # the TUI has ingested it once it shows
    _verify_input_line(tmux, name, engine_name, text)
    _refuse_enter_into_form(tmux, name, engine_name)
    if not tmux.send_enter(name):
        # #32 item 6: the Enter's returncode was DISCARDED, so a tmux refusal here read as
        # success — the caller went on to record the bus entry and report rc 0 for a message
        # still sitting unsubmitted in the input box. A send that could not press Enter has
        # not delivered anything, and must say so rather than inherit the happy path.
        raise failed(
            f"cct send: tmux refused the Enter keystroke on '{name}' — the message was TYPED "
            f"but NOT submitted (it is sitting in the input box, Enter never fired); nothing "
            f"was delivered"
        )
    if cfg.test_hook("CCT_TEST_SEND_KILL_AFTER") == "enter":  # #99 OBX: died with Enter fired
        os.kill(os.getpid(), signal.SIGKILL)


def _refuse_enter_into_form(tmux: Tmux, name: str, engine_name: str) -> None:
    """LAST-MOMENT form check before the tmux path's Enter (review-1216; the pen's twin).

    `_settle` and `_pane_ready` read the pane BEFORE the paste; a turn can open an AskUserQuestion
    or a permission dialog in the gap, and `_verify_input_line` passes on it (a form hides the
    prompt row, so the input line reads None). An Enter then selects the highlighted option: an
    answer nobody chose (P0 2026-12-15). So the pane is read again here, with the detector the send
    path uses. A form: NO Enter, the pasted text stays (a retry clears it as cct's own), rc 2 and
    queueable, so the send parks and is retyped once the form is gone. An unreadable pane does not
    refuse: the pre-paste check passed and a transient read failure must not strand the text.
    """
    try:
        pane = tmux.capture_pane(name)
    except CctError:
        return
    kind = engines.form_open(engine_name, pane)
    if not kind:
        return
    err = _bounced(
        CctError(
            f"cct send: blocked: a '{kind}' form opened on '{name}' while the message was typed "
            f"— Enter NOT pressed, nothing was submitted (the text stays in the pane; a human "
            f"must answer the form)",
            EXIT_BLOCKED,
        ),
        "dialog",
    )
    err.queueable = True  # type: ignore[attr-defined]  # parked, not lost
    err.park_note = (  # type: ignore[attr-defined]
        f"a '{kind}' form opened on '{name}' mid-send, so the message is QUEUED (outbox) and is "
        f"retyped at the pane's next idle; Enter was NOT pressed."
    )
    raise err


def _input_size(tmux: Tmux, name: str, engine_name: str) -> int | None:
    """A SHRINK MEASURE for the clear loop: how much visible content the box holds.

    NOT an emptiness verdict — ``_input_empty`` (#15 c2) owns that, and remains the one
    choke point that decides "clear". This only has to answer a coarser question — "did the
    last C-u make the box smaller?" — so a monotone magnitude suffices, and
    ``engines.input_line_text`` (the prompt-row text plus its in-box continuation rows, box
    chars stripped) already computes exactly one: each C-u kills a line, so its length drops.
    ``None`` = no readable prompt row (busy/booting/unparseable); the loop treats an
    unmeasurable box as "cannot prove progress" and stops, never as empty.
    """
    text = engines.input_line_text(engine_name, tmux.capture_pane(name))
    return None if text is None else len(text)


def _clear_input(tmux: Tmux, name: str, engine_name: str) -> bool:
    """C-u until the box is EMPTY or provably cannot SHRINK — never a fixed press count.

    Returns True when it stopped on a PROVEN-EMPTY read (`_input_empty is True`, the predicate
    `_draft_present` itself defers to), False on a stall: the caller's re-check can then be skipped
    exactly when it could only repeat that read.

    The bound is the draft's OWN size, not a constant. SND-16c sent exactly ONE C-u, which
    kills ONE line. d2 (#37) pressed a fixed 8 times, one per row — but a draft TALLER than 8
    rows still SURVIVED the clear (field-reproduced twice: a manager-pane wedge and a
    resume-race wedge). The next send appended BELOW the remnant,
    verify saw remnant+ours, refused, and the pane sat in a permanent rc6 loop until a human
    cleared it by hand. Any FIXED count has a draft that outruns it — and d2's own lesson is
    that render bounds are DYNAMIC, so a count is the wrong thing to pin.

    So the loop is CONVERGENCE-based: keep pressing while the box provably SHRINKS; stop the
    instant it reads empty, or the instant a press fails to make it smaller (STALL). The bound
    that guarantees termination is the content itself — ``_input_size`` is a non-negative
    integer that must strictly decrease to continue and cannot go below zero, so the loop runs
    at most (initial size + 1) presses and clears a draft of ANY height. THE INVARIANT, pinned
    in place of a count: *this returns only when the input is empty OR another C-u provably
    could not shrink it further.*

    ``_input_empty``'s ``None`` (undecidable) is deliberately NOT treated as empty, so an
    unreadable box keeps us pressing while it still shrinks. It does NOT refuse on the stall:
    if the box will not clear we fall through to the paste exactly as before, and
    ``_verify_input_line`` catches the resulting mismatch as a real contest THERE — where that
    judgement belongs. Adding a refusal here would risk trading #37's false rc6 for a new one.
    Ctrl-C would clear a multiline draft in one keystroke, but on a pane that is mid-turn it
    interrupts the RUN — the operator who used it live had verified the pane was idle first,
    and in-code we cannot.
    """
    prev_size = None
    while True:
        # THE FIRST C-u IS UNCONDITIONAL, and that ordering is load-bearing. SND-16c exists for a
        # partial-eat remnant sitting in the TUI's QUEUE, unrendered: during an echo-off window
        # `_input_empty` reads EMPTY while a remnant waits to concatenate onto our paste, and
        # gating the clear on a rendered read would trust absence-of-evidence. So clear once, THEN
        # keep clearing while the box still provably shrinks.
        tmux.run("send-keys", "-t", pane_target(name), "C-u")
        time.sleep(0.05)  # let the TUI repaint before the reads below
        if _input_empty(tmux, name, engine_name) is True:
            return True  # EMPTY: the box is clear, we are done
        size = _input_size(tmux, name, engine_name)
        if size is None or (prev_size is not None and size >= prev_size):
            return False  # STALL: unmeasurable, or a press that did not shrink it
        prev_size = size


def _pty_inject(
    world: World,
    name: str,
    sock: str,
    text: str,
    *,
    cfg: Config | None = None,
    engine_name: str = "claude",
) -> dict[str, Any]:
    """Use the face's verified hold/stash/restore when a human is attached OR a draft is pending.

    cct-36 (audit O1): an UNATTACHED pane can still hold a human's unsent draft. `typed(clear=)`
    C-u's from the cursor to the line start, so a mid-line cursor left the remainder MERGED into
    the sent message and the rest destroyed with no cache. The stash path verifies, caches and
    restores, and refuses (rc 3 human-draft) rather than guess.
    """
    pending = int(ptyhost.probe(sock).get("human_pending") or 0)
    stashed = False
    ours = cfg is not None and _box_is_ours(cfg, world, name, engine_name, text)  # BEFORE noting
    if cfg is not None:
        _note_typed(cfg, name, text)
    try:
        if pending or world.tmux.has_human_client(name):
            from .ptydraft import send_stashed

            if not ours:  # text cct itself typed is no draft: fall through to the residue path
                stashed = True
                return send_stashed(world, name, sock, text)
        if cfg is not None:
            _pty_residue(cfg, world, name, sock, engine_name, text)
        return ptyhost.typed(sock, text)
    except ptyhost.PenRefusedError as e:
        form = getattr(e, "form_open", "")
        if form and cfg is not None:  # a send waits behind an open form: the dash shows it
            boxstuck.note_held(cfg, world, name, "form-open:" + form)
        if e.reason == "human-pending":
            err = _bounced(e, "human-draft")
            # cct-38: a draft must never BLOCK delivery. The stash path refused only because
            # the capture was not trustworthy (nothing was typed or cleared), so the send is
            # parked in the outbox and delivered once the human's box is idle.
            err.queueable = stashed or bool(form)  # type: ignore[attr-defined]
            raise err from None
        raise


def _box_is_ours(cfg: Config, world: World, name: str, engine_name: str, text: str) -> bool:
    """Is the text sitting in the input box PROVEN to be cct's own (not a human draft)?

    cct typed it moments ago (`_recent_typed`) or it is a journaled payload a popAll put back:
    then the human-draft stash path must not take it for a draft (a manager agent: its own
    un-submitted message, plus a stray 2-byte tracker count, parked 22 sends for 1 h 45); the
    residue path (clear-or-recover) handles it and delivers both.
    """
    with contextlib.suppress(Exception):
        box = engines.input_line_text(engine_name, world.tmux.capture_pane(name, scrollback=50))
        if box and box.lower() != engines.QUEUE_PLACEHOLDER:
            return _own_remnant(cfg, name, box, (text,)) or bool(
                queuewatch.find_residue(cfg, name, box)
            )
    return False


def _pty_residue(
    cfg: Config, world: World, name: str, sock: str, engine_name: str, text: str
) -> None:
    """M21b: the keystroke path's residue guard for a pen-hosted target.

    The pen's own clear counts what a HUMAN typed, so text the engine put back into the box (a
    popAll) is invisible to it and the paste fused onto it, as on the keystroke path. Reached
    only with no human pending or attached: the same clear-or-recover as `_inject`.
    """
    tmux = world.tmux
    if not _draft_present(tmux, name, engine_name, tmux.capture_pane(name, scrollback=50)):
        boxstuck.clear(cfg, name)
        return
    _clear_or_recover_residue(
        cfg, world, name, engine_name, lambda t: ptyhost.typed(sock, t), (text,)
    )


def _pty_deliver(
    world: World,
    name: str,
    sock: str,
    text: str,
    *,
    cfg: Config | None = None,
    engine_name: str = "claude",
) -> None:
    """The same guarded carrier for this send's parked mail and stranded replay."""
    _pty_inject(world, name, sock, text, cfg=cfg, engine_name=engine_name)


def _clear_own_residue(
    tmux: Tmux, name: str, engine_name: str, typed_payload: str, *, attributed: bool
) -> bool:
    """SND-25: after a CONFIRMED delivery, clear OUR OWN payload if it is still in the box.

    THE INCIDENT, reproduced live 2026-10-22 (the --high strand/lockout): one `cct send --high`
    to a cooking claude pane with two clients attached DELIVERED the message -- a real
    transcript row -- AND left a byte-complete copy of the attributed payload sitting in the
    input box, surviving idle. Every later send to that pane then bounced rc 3 human-draft,
    because our own residue is indistinguishable from a draft to `_draft_present`. The pane
    stayed locked out until every client detached and SND-16c's unconditional C-u self-healed
    it. Our own litter wearing a human's clothes.

    BYTE-EQUALITY IS THE ENTIRE SAFETY ARGUMENT, and it is the only reason clearing is
    permissible on a path that otherwise never touches a draft: a human does not type the
    `[from x]` prefix cct typed, and the forged-prefix rewriter makes a collision impossible.
    One differing byte means NOT OURS -- we leave it alone and the rc-6 contest rules apply
    unchanged. This deliberately has no heuristic, no "looks like ours", no prefix match.

    COMPARED IN `_squash`'s DOMAIN rather than raw bytes, because `input_line_text` collapses
    whitespace and strips box characters -- the same normalisation `_verify_input_line` already
    uses to match a typed tail against a wrapped render. A literal byte compare could never
    match a wrapped box and this would silently never fire, which is the worst outcome: a guard
    that cannot trigger reads exactly like a guard that is never needed.

    KNOWN BOUNDARY, stated rather than left to be discovered: a payload longer than the box
    renders comes back PARTIAL, so it is not equal and is left alone. That is the safe
    direction and it is the spec's rule, but it means the longest payloads -- the ones most
    likely to wedge a narrow pane in the first place -- are not self-healed here.

    CONFIRMED ONLY, never QUEUED: the queued placeholder is the ENGINE's own text, and C-u'ing
    it is the one thing this path has always refused.
    """
    if not attributed:
        # NO REWRITER, NO ARGUMENT. An unattributed send is not prefix-less (the beat carries
        # `[heartbeat] <msg>`; --_no-attribution is passed BECAUSE it has one). What licenses a C-u
        # is the FORGED-PREFIX REWRITER, which `_pane_attribution` skips whole on this branch;
        # nothing stands behind `[heartbeat]`. The hazard is most reachable here: the beat body is
        # a short FIXED string (HB-06), exactly what a person types verbatim while debugging
        # heartbeats, and clearing a human's draft wedged a pane for 45 minutes on 2026-10-22. The
        # saved capture_pane per beat is a consequence of the guard being right, not its reason.
        return False
    line = engines.input_line_text(engine_name, tmux.capture_pane(name, scrollback=50))
    if not line:
        # '' is an empty box and None is "cannot see one"; neither is residue, and the
        # difference matters nowhere here because both mean there is nothing of ours to clear.
        return False
    got = _squash(line).removesuffix("^[[201~")
    if got != _squash(typed_payload):
        return False
    _clear_input(tmux, name, engine_name)
    return _input_empty(tmux, name, engine_name) is True


def _verify_input_line(tmux: Tmux, name: str, engine_name: str, text: str) -> None:
    """R2 verify-before-enter (TOCTOU): the visible input line must hold EXACTLY our text.

    M22: it used to need only the TAIL (`endswith`), so a human's text typed between the clear and
    the paste, glued IN FRONT of ours, passed and was submitted as one message. Now the whole
    rendered line must equal our text, or be a contiguous run of it (a box that renders only part
    of a long paste), or our bare collapsed-paste chip; anything with other text in it contests.

    The contest evidence is FOREIGN TEXT: a visible input line that is
    non-empty yet does not end with our message means human keystrokes merged
    into the paste window. No prompt row (None) or an EMPTY line is NOT a
    contest — a TUI that queued the paste in its pty (busy pane) or ingested
    it without rendering (echo-off) shows nothing, and an empty line cannot
    hold a human draft. Wrap-robust: comparison is whitespace-free (the pane
    wraps mid-word). Poll briefly — slow TUI echo must not read as a contest —
    then fail LOUD with the Enter never fired.
    """
    whole = _squash(text)
    deadline = time.monotonic() + 2.0
    while True:
        line = engines.input_line_text(engine_name, tmux.capture_pane(name, scrollback=50))
        # A cooked-mode pty (the dummy engine; never a raw-mode real TUI) echoes
        # the bracketed-paste markers as visible '^[[200~' ... '^[[201~' — artifacts of
        # OUR paste, not human input; ignore them at both ends.
        got = _squash(line).removeprefix("^[[200~").removesuffix("^[[201~")
        if line is None or not got:
            return
        if got in whole:
            # #37: THE PASTE OVERFLOWED THE BOX. On a narrow pane a long message wraps past the
            # rows the box renders, so an exact match CANNOT happen (a 600-char send to an 84-col
            # pane false-refused rc6 and re-wedged on every retry). What is rendered is a
            # contiguous run of OUR OWN text: refusal evidence must be POSITIVE FOREIGN TEXT, never
            # absence-of-proof from an unrendered tail (the #15 c2 rule). ANCHOR-AGNOSTIC: a
            # substring test holds for a top-anchored, cursor-anchored or mid-scrolled viewport
            # alike. ACCEPTED TRADE: a human who wiped the box and typed a contiguous fragment of
            # our message is no longer called a contest, taken over a false REFUSAL on every long
            # send to a narrow pane.
            return
        if _PASTE_PLACEHOLDER_RE.fullmatch(line.strip().lower()):
            return  # our collapsed paste landed (bare placeholder, R2-HOTFIX)
        if engine_name == "opencode" and engines.opencode_chip_names(line, text):
            return  # our collapsed OPENCODE paste landed (a mismatched line count contests)
        n = engines.vibe_chip_count(line)
        if n is not None and (len(text) == n or len(text.encode("utf-8")) == n):
            # our collapsed VIBE paste landed: the marker's exact count names our text
            # (P1 2026-12-21 — a mismatched count is foreign text and still contests below)
            return
        if time.monotonic() >= deadline:
            raise CctError(
                f"cct send: contested input line on '{name}' — human typing "
                f"during the paste window; message NOT delivered (Enter never "
                f"fired, merged text left visible) — retry later",
                EXIT_CONTESTED,
            )
        time.sleep(0.1)


def _popped_text_may_be_in_box(tmux: Tmux, name: str, engine_name: str, text: str) -> bool:
    """After a human popAll: may OUR text be in their input box? Unknown counts as YES.

    popAll mostly happens in an attended pane and where the text went is not verified, so a
    re-send needs PROOF it is not there: a readable input line that does not end with our text.
    An unreadable box (busy engine, no prompt row) or our text on it answers True (report, never
    re-type: the human may submit the popped copy).
    """
    if engines.input_line_text(engine_name, tmux.capture_pane(name, scrollback=50)) is None:
        return True
    return _payload_still_unsubmitted(tmux, name, engine_name, text)


def _payload_still_unsubmitted(tmux: Tmux, name: str, engine_name: str, text: str) -> bool:
    """True iff OUR OWN text is visibly sitting on the input line, UNSUBMITTED.

    This is the licence for the one Enter that cannot duplicate (WAKE-SUBMIT). The evidence is
    POSITIVE and it is ours: a submitted payload leaves the input box, so text still rendered
    there has not run and has not been queued. Same tail comparison as ``_verify_input_line`` —
    whitespace-squashed, last 32 chars, with the cooked-mode paste marker stripped — because the
    two ask the same question at opposite ends of the Enter.

    An empty line or no prompt row answers NO: absence of our text is not proof it was eaten
    (echo-off and a queued paste both render nothing), and acting on absence is the #15 c2 trap.

    ⚠ THE SUFFIX COMPARISON IS SOUND ONLY BECAUSE `_inject` CLEARS THE LINE FIRST (SND-16c's C-u
    kill-line, reviewer-found dependency 2026-10-12). This matches a TAIL, not the whole line, so
    text belonging to someone else FOLLOWED by ours would satisfy it — and the path that would
    build such a line is real: sender A's Enter is eaten while a human is attached, A refuses
    under HTY R1 and leaves its text on the line, the human detaches, sender B injects and sees
    its own text at the end. What makes that unreachable is the unconditional C-u before every
    paste, which no cct-written remnant survives. The day that C-u becomes CONDITIONAL — the
    obvious reason being "do not clobber an attached human's draft" — this check stops being
    sound and must become an equality test or carry its own clear.
    """
    line = engines.input_line_text(engine_name, tmux.capture_pane(name, scrollback=50))
    got = _squash(line).removesuffix("^[[201~")
    return bool(got) and got.endswith(_squash(text)[-32:])


def control_chars(text: str) -> list[str]:
    r"""The C0/DEL characters in `text` other than \t and \n, sorted and de-duplicated."""
    return sorted({c for c in text if (c < " " or c == "\x7f") and c not in "\t\n"})


def refuse_control_chars(text: str, *, what: str = "message") -> None:
    r"""Refuse (usage, rc 1) a body that carries C0/DEL control characters other than \t, \n.

    EVERY BODY, NOT JUST --file. The refusal used to live only in `cct send --file`'s reader,
    with the reason written right there: the body is delivered INSIDE A BRACKETED PASTE
    (`paste-buffer -p`), so an ESC in it can CLOSE THE PASTE EARLY and leave the remainder to
    be interpreted as KEYSTROKES in someone else's pane. Measured on tmux 3.4 with a raw pane:
    a body carrying `\x1b[201~` followed by `\x03` landed the close marker and the Ctrl-C
    unfiltered. A positional `cct send`, `cct broadcast`, the relay hop and a parked
    `--on-wake` row all pasted the raw text, so the one guard protected the one path nobody
    uses for that. A message that can press Enter on a fresh pane, answer a permission dialog
    or interrupt a turn is not a message, and it is refused BEFORE anything is typed.

    \t and \n stay allowed: bracketed paste is exactly what makes a multi-line body safe, and
    multi-line is the feature's main use. C0 and DEL only -- a C1 character requires a
    deliberate multi-byte sequence, and the TUIs treat it as text.
    """
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # argv arrives as surrogateescape'd str: a non-UTF-8 byte is a lone surrogate that cannot
        # be written to tmux's stdin (`load-buffer -`), and the UnicodeEncodeError escaped main()
        # as a traceback AFTER the bus row. Permanent, so usage (rc 1), never retryable (#23).
        raise usage(
            f"cct send: the {what} is not valid UTF-8 text (a byte that is not UTF-8 reached "
            f"argv). Re-send it as UTF-8, or use --file."
        ) from None
    bad = control_chars(text)
    if bad:
        raise usage(
            f"cct send: the {what} contains control characters "
            f"({', '.join(hex(ord(c)) for c in bad)}). The body is pasted into the target's "
            f"pane inside a bracketed paste, where an ESC can end the paste early and the rest "
            f"types as KEYSTROKES. Tabs and newlines are fine; strip everything else."
        )


def _may_inject(entered: bool) -> bool:
    """The ONE 'may I (re)type?' gate — ENTER-AT-MOST-ONCE per send invocation.

    Once Enter has fired, the text is IN THE ENGINE'S INPUT QUEUE and is
    UNRECALLABLE: C-u clears the visible input line, it cannot un-queue a
    submitted message. So every attempt after the first Enter is VERIFY-ONLY —
    never re-type, never re-Enter, never C-u.

    THE BUG THIS KILLS (live, 2026-07-30, two independent repros): a target
    mid-turn whose pane was misclassified idle (marker-less/narrow footer)
    swallowed the typed+Entered message into its queue; the turn-confirm then
    timed out *because a turn was already running*, and each retry re-typed and
    re-Entered — landing the SAME instruction N times. The retype-AFTER-Enter
    was the multiplier; classify's miss alone only delays a message.

    Pre-Enter retyping keeps its original SND-16c scope: a prior INVOCATION's
    half-ingested, never-Entered remnant is cleared by _inject's C-u and
    retyped by the NEXT invocation (HTY-04/05) — 'at most once' is per send
    invocation, which is the unit a caller can reason about.
    """
    return not entered


# #15 outcomes — what actually happened to OUR payload, not how many records
# the target wrote while we watched.
CONFIRMED = "confirmed"  # our text ran as a real message
QUEUED = "queued"  # the target holds it (mid-turn); it has not run yet
REMOVED = "removed"  # it was discarded from the queue and will never run
POPPED = "popped"  # a human popAll took the queue into their input box: neither run nor gone
UNKNOWN = "unknown"  # no evidence either way inside the window
HELD = "held"  # #129: the target's harness holds it for its human; it will not run


class _Ticker:
    """How the verify loop waits between looks (#99): on the kernel's file event, not a sleep.

    A control-channel observer already blocks on the pane's %output stream (event-driven). A
    scrape observer used to sleep one POLL tick; once the transcript exists it now blocks on an
    inotify event for that file instead (fswatch), capped at POLL so a missed event costs one
    tick, never a hang. `mode` is what the ledger records: control | event | poll.
    """

    def __init__(self, obs: ScrapeObserver | ControlObserver) -> None:
        self.obs = obs
        self.watch: fswatch.Watch | None = None
        self.mode = "control" if isinstance(obs, ControlObserver) else "poll"

    def tick(self, jf: str | None) -> None:
        if self.watch is None and jf and isinstance(self.obs, ScrapeObserver):
            self.watch = fswatch.Watch(jf)
            if self.watch.event:
                self.mode = "event"
        if self.watch is not None and self.watch.event:
            self.watch.wait(POLL)
        else:
            self.obs.wait_tick()

    def close(self) -> None:
        if self.watch is not None:
            self.watch.close()


def _refuse_dir_mismatch(cfg: Config, target: str) -> None:
    """#99: a LIVE target this CCT_DIR has no mapping for, that the default state dir DOES know.

    The verify reads the transcript named by the sender's own mapping. A sender whose CCT_DIR
    differs from the one the agent was spawned under finds no mapping, so the receipt can never
    be read: the message lands (0.4 s) and the sender then burns ~26 s of verify ladder to answer
    rc 5 on a perfect delivery. Say so BEFORE typing anything. CCT_SEND_DIRCHECK=off sends anyway.
    """
    if cfg.env.get("CCT_SEND_DIRCHECK", "on").strip().lower() == "off":
        return
    default = os.path.join(cfg.home, ".cct")
    if os.path.realpath(default) == os.path.realpath(cfg.cct_dir):
        return
    env = {k: v for k, v in cfg.env.items() if k not in ("CCT_DIR", "CCT_MAP_DIR")}
    other = Config.from_env({**env, "CCT_DIR": default})
    if mapping_mod.load(other, target):
        raise usage(
            f"cct send: '{target}' is live but unknown in CCT_DIR={cfg.cct_dir} — it lives in "
            f"{default}. The send could not be verified from here (it would burn ~26 s and "
            f"answer rc 5 on a delivered message). Re-run with CCT_DIR={default} (or unset "
            f"CCT_DIR); CCT_SEND_DIRCHECK=off sends anyway."
        )


def _verify_turn(
    cfg: Config,
    world: World,
    name: str,
    obs: ScrapeObserver | ControlObserver,
    jf: str | None,
    payload: str,
    since: float,
    m: dict[str, Any] | None = None,
    best_effort: bool = False,
    ipc: bool = False,
    rows_before: tuple[str, ...] = (),
) -> tuple[str, str | None]:
    """What happened to OUR payload? (the loop is `_verify_loop`; this owns its waiter)."""
    ticker = _Ticker(obs)
    try:
        return _verify_loop(
            cfg,
            world,
            name,
            obs,
            jf,
            payload,
            since,
            m,
            best_effort,
            ipc,
            ticker=ticker,
            rows_before=rows_before,
        )
    finally:
        sendledger.set_verify(ticker.mode)
        ticker.close()


def _codex_rows_before(
    m: dict[str, Any] | None, obs: ScrapeObserver | ControlObserver
) -> tuple[str, ...]:
    """Codex's pending rows BEFORE we type: they were someone else's and cannot vouch for us."""
    if (m or {}).get("engine") != "codex":
        return ()
    return tuple(engines.codex_queued_rows(obs.pane_text()))


def _codex_hold_deadline(
    cfg: Config,
    m: dict[str, Any] | None,
    obs: ScrapeObserver | ControlObserver,
    payload: str,
    since: float,
    rows_before: tuple[str, ...] = (),
) -> float:
    """The queued-grace deadline once codex's pending block holds OUR payload, else 0.0.

    Same grace as a claude queue event: measured from when we started typing, with a short
    polling floor, so a payload that starts running inside the window still earns CONFIRMED.
    """
    if (m or {}).get("engine") != "codex":
        return 0.0
    if not engines.codex_holds(obs.pane_text(), payload, rows_before):
        return 0.0
    spent = max(0.0, time.time() - (since + 1.0))
    return time.monotonic() + max(min(0.5, cfg.send_queued_grace), cfg.send_queued_grace - spent)


def _pane_took_payload(
    cfg: Config,
    m: dict[str, Any] | None,
    obs: ScrapeObserver | ControlObserver,
    world: World,
    name: str,
) -> bool:
    """Best-effort proof from the PANE alone, for a target whose transcript we cannot read.

    The target's OWN engine reads `cooking` (never claude's rules: an opencode cell was judged by
    claude's ladder). Deliberately NOT an echo match: a payload still sitting unsent in the input
    box would echo too, and that is exactly the failure verification exists to catch.
    """
    engine = str((m or {}).get("engine") or "claude")
    return _classify(cfg, m, engine, obs, world, name) == "cooking"


def _verify_loop(
    cfg: Config,
    world: World,
    name: str,
    obs: ScrapeObserver | ControlObserver,
    jf: str | None,
    payload: str,
    since: float,
    m: dict[str, Any] | None = None,
    best_effort: bool = False,
    ipc: bool = False,
    *,
    ticker: _Ticker,
    rows_before: tuple[str, ...] = (),
) -> tuple[str, str | None]:
    """What happened to OUR payload? Returns (outcome, transcript path).

    #15: verification matches CONTENT, never a record count. `user_line_count`
    counted every ``type == "user"`` record, but those are dominated by
    tool_result blocks the target writes while it works — measured 2012 of 2656
    on one live session. That counter therefore tracked the TARGET'S activity,
    which produced BOTH a false positive (rc0 "turn confirmed" for a message
    still sitting in the queue) and a false negative (rc5 for a message that
    had been delivered) within the same hour.

    jf is RE-RESOLVED while it is None: on a fresh session the transcript does
    not exist yet when the send starts, and a path cached as None makes every
    signal below unreadable for the whole send (the fresh-session half of the
    double-deliver class).

    For a transcript-less engine (opencode fresh-fallback: no uuid) the busy
    transition remains the only signal and stays best-effort — it cannot tell
    OUR turn from one already cooking (reviewer F2).
    """
    deadline = time.monotonic() + cfg.send_verify_timeout
    seen = UNKNOWN
    # BUSY-FAST (owner: never block a sender >~10 s): a queue event for OUR payload is the target's
    # own proof it holds the message, so burning the rest of send_verify_timeout is pointless (32 s
    # measured on a mid-turn target). A queued payload can still start running inside the window
    # and upgrade to CONFIRMED, so the proof buys a SHORT bounded grace instead of an immediate
    # return.
    queued_deadline = 0.0
    while time.monotonic() < deadline:
        if jf is None:
            jf = _transcript_file(cfg, m)  # fresh session: the file appears late
            jf = jf or _codex_first_prompt_file(cfg, m, payload)
            jf = jf or _opencode_first_prompt_file(cfg, m, payload, since)
        if jf:
            if transcripts.payload_ran(jf, payload, since):
                return CONFIRMED, jf
            if transcripts.held_events(jf, payload, since, unscoped=ipc):
                # #129: the target's harness HOLDS the line for its human (a session running
                # with permissions bypassed holds unattested cross-session inbound). TERMINAL
                # for this send: no queue record will follow, no turn will start, and a re-send
                # is held the same way -- so it is its own verdict, never the rc 5 "unconfirmed"
                # that every caller reads as delivered. That misreading is the black hole.
                return HELD, jf
            evs = transcripts.queue_events(jf, payload, since)
            if evs:
                _op, _reason = evs[-1][1], evs[-1][2]
                # newest wins: a re-enqueue after a remove means it is queued again. An
                # ABSORBED remove is not a removal at all — the running turn took it.
                if _op == "remove" and _reason == _ABSORBED:
                    seen = QUEUED
                elif _op == "popAll":
                    return POPPED, jf  # terminal: the queue is empty, our text moved elsewhere
                else:
                    seen = REMOVED if _op == "remove" else QUEUED
                if seen == QUEUED and not queued_deadline:
                    # cct-M13: the grace is measured from when we STARTED typing, not from the
                    # first sighting. A long/multi-line send already spent 0.3 s settle + 0.6 s
                    # chip wait inside the paste, and charging the full grace on top made the
                    # queued verdict cost ~3 s. Keep at least a short polling floor.
                    spent = max(0.0, time.time() - (since + 1.0))
                    queued_deadline = time.monotonic() + max(
                        min(0.5, cfg.send_queued_grace), cfg.send_queued_grace - spent
                    )
        elif best_effort and _pane_took_payload(cfg, m, obs, world, name):
            # BEST-EFFORT, and ONLY for a genuinely transcript-less engine (no
            # uuid to resolve a transcript from — opencode fresh-fallback). A
            # claude session whose transcript has merely not appeared YET must
            # NOT confirm on a busy pane: that is the false-positive class this
            # commit exists to kill, and the re-resolve above is what finds the
            # file once the engine writes it.
            return CONFIRMED, jf
        # M18 wave 2.2: codex writes no queue record, so a send to a BUSY codex waited out the
        # whole verify window (27-31 s, always rc 5); its pending-submission block IS the proof.
        held_by_codex = _codex_hold_deadline(cfg, m, obs, payload, since, rows_before)
        seen = QUEUED if held_by_codex else seen
        queued_deadline = queued_deadline or held_by_codex
        if queued_deadline and time.monotonic() >= queued_deadline:
            # `seen`, NOT the literal QUEUED. The grace is a polling window, and the loop
            # recomputes `seen` from the newest queue op each pass, so at expiry it is the CURRENT
            # answer (QUEUED while held, REMOVED once discarded, QUEUED for an ABSORBED remove = a
            # delivery). Returning the literal LOST MESSAGES: send's re-send triggers only on
            # `outcome == REMOVED and _remove_is_terminal(...)` and its QUEUED arm BREAKS the
            # attempt loop, so a removal reported as QUEUED made the re-send unreachable (seen as a
            # vfy-05 "flake"). vfy-15 pins all three verdicts.
            return seen, jf  # proven held, grace spent: do not make the sender wait it out
        _die_if_dead(world, name)
        ticker.tick(jf)
    return seen, jf


def _remove_is_terminal(jf: str, payload: str, since: float) -> bool:
    """TOCTOU NARROWING: is the removal final SO FAR AS A 0.5s RE-READ CAN TELL?

    NOT A PROOF, and the word matters. This sleeps 0.5s, re-reads once, and requires that
    the payload still has not run and that the last queue op for it is a remove. A
    re-enqueue that lands AFTER that window defeats it completely, and then a resend runs
    alongside the original — the duplication EAO exists to prevent.

    The field incident is the evidence that the window is not enough: three proven-terminal
    removals in one send, three copies typed. The docstring used to say "provably gone",
    which is the same class of error as calling the dialog markers "unreachable by
    construction" — a word doing work the code does not do, and the next reader stops
    looking because the comment sounds settled.

    THE FIELD EVIDENCE ARRIVED AND IT WAS NOT A TIMING PROBLEM AT ALL. The removes carried
    `reason=absorbed_mid_turn`: the running turn had CONSUMED the payload. This gate was not
    losing a race, it was reading a DELIVERY as a discard — inverted, not narrow. That is now
    classified above, so the common field case never reaches the timing question.

    What remains IS still a narrowing, and the word stays honest: for an UNCATALOGUED reason
    this is a 0.5s re-read, and a re-enqueue landing after the window still defeats it. So a
    resend on an unknown reason is bounded-risk rather than safe, and `ever_entered` keeps the
    resulting rc honest when it is wrong.
    """
    time.sleep(0.5)
    if transcripts.payload_ran(jf, payload, since):
        return False  # it ran after all
    evs = transcripts.queue_events(jf, payload, since)
    if not evs:
        return False
    op, reason = evs[-1][1], evs[-1][2]
    if reason == _ABSORBED:
        # THE INVERSION THIS EXISTS TO STOP: absorption is the target TAKING the payload.
        # Re-typing here duplicates a delivered message, which is what the field saw twice
        # in one send.
        return False
    return op == "remove"


# ── the send ────────────────────────────────────────────────────────────────


AUTOMATED_SENDERS = ("cct-harness-system", "cct-reaper")  # the names the dash / reaper send under


def _automated_send(msg: str, from_override: str, attribute: bool) -> bool:
    """A message no human or peer wrote: a harness nudge, the reaper ask, a heartbeat tick."""
    beat = not attribute and msg.startswith("[heartbeat] ")
    return from_override in AUTOMATED_SENDERS or beat


def _worker_sender(
    cfg: Config, world: World, parent: str, origin: str, on_wake: bool, attribute: bool
) -> tuple[str, str] | None:
    if not parent:
        return None
    if origin or on_wake or not attribute:
        raise usage(
            "cct send: --as-worker-of cannot combine with --from, --on-wake or "
            "--_no-attribution; verified worker attribution must reach the live pane"
        )
    from .workerid import parent_sender

    return parent_sender(cfg, world, parent)


def behind_claim(cfg: Config, world: World, claim: str, *, tree: str = "") -> str:
    """The session really sending under the name `claim`, or '' when nothing contradicts it.

    This is for a false name of another AGENT. Under an agent `resolved_sender_prov` has already
    dropped a claim to be the human, so `claim` is that agent's own name here. The one human claim
    left is that of a detached process: no tree names it, but an agent runtime's marker says it is
    not the human (a voice front end has proven itself with its token).
    `tree` is what a detached child was told; this process's own tree outranks it.
    """
    from . import provenance as provenance_mod

    real = provenance_mod.tree_name(cfg, world) or ("" if claims_human(cfg, tree) else tree)
    slug, _at, host = claim.partition("@")
    if real:
        return "" if slug == real and host in ("", cfg.host_label) else real
    marked = claims_human(cfg, claim) and agent_runtime_env(cfg.env) and not voice_via_ok(cfg)
    return UNKNOWN_AGENT if marked else ""


def _claimant(
    cfg: Config, world: World, sender: str, prov: str, from_override: str, tree: str | None
) -> str:
    """`behind_claim` for one send; '' for cct's own senders (`tree` None) and proven ones.

    Only the process tree proves here. A VALIDATED name is a claim whose recorded folder fits, and
    the caller chooses where it stands.
    """
    from . import provenance as provenance_mod

    claim = from_override or cfg.env.get("CCT_SEND_ORIGIN", "")
    if not claim and prov == provenance_mod.ENV_ASSERTED:
        claim = sender  # TMUX_PANE is the caller's to set: a name from it is a claim too
    if tree is None or not claim or (prov == provenance_mod.ESTABLISHED and not tree):
        return ""
    return behind_claim(cfg, world, sender, tree=tree)


def _row_sender(cfg: Config, sender: str, prov: str, real: str) -> tuple[str, str]:
    """Who the BUS row names. A relay's claimed origin stays, graded; the human's name does not.

    No relay runs a person's message from inside an agent's session, and the human's own timeline
    (`humanlog`) reads these rows by name.
    """
    from . import provenance as provenance_mod

    if not real or not claims_human(cfg, sender):
        return sender, prov
    return real, provenance_mod.UNKNOWN if real == UNKNOWN_AGENT else prov


def _refuse_misrouted_target(cfg: Config, target: str, kind: str) -> None:
    """Refuse a target that can never be a LOCAL session.

    A malformed remote address, or a human channel: usage/blocked errors, never retryable.
    """
    # A REMOTE ADDRESS REACHING THE LOCAL PATH IS A USAGE ERROR (rc 1), NOT A FAILURE (rc 3): rc 3
    # is the RETRYABLE code, so an rc-gated internal retry would hammer a permanently invalid
    # address forever (O1). The message is the diagnostic, the code the contract (UX-04).
    if ":" in target:  # SND-22 / RES-21 pairing
        host, _, rname = target.partition(":")
        if not host or not rname or ":" in rname:
            raise usage(f"cct send: bad remote address '{target}' (want <host>:<name>)")
        raise usage(
            f"cct send: unknown host '{host}' — no hosts configured "
            f"(remote transport lands with lib/remote; local names "
            f"never contain ':')"
        )
    if "@" in target:  # AT-SEP: the alias refuses HERE too, for the same reason
        # cmd_send routes a remote-addressed target to the ssh transport before
        # this ever runs. Reaching here means an INTERNAL caller (broadcast, a
        # future one) handed us a remote address.
        raise usage(
            f"cct send: '{target}' is a remote address ('@' host separator), "
            f"not a local session — local names never contain '@'"
        )

    target = names.slug(target)
    # CHANNEL-REFUSAL, THE LOAD-BEARING GATE (#44 incident 2026-07-28): the old SND-18 channels->dm
    # fall-through was a SECOND SILENT DOOR into the human feed (`cct broadcast human "<msg>"`
    # delivered with rc 0). A structural guard with a second door is not a guard, so it lives HERE
    # where every caller passes it; cmd_send keeps its own check as a friendlier fast path.
    # "Broadcast to a channel" was never coherent (many sessions vs one human feed); the conscious
    # verb is send-human.
    if target in human_channels(cfg):
        raise CctError(
            f"cct {kind}: '{target}' is a human channel — use: cct send-human \"<msg>\"",
            EXIT_BLOCKED,
        )


def _reaper_keep(
    cfg: Config, world: World, target: str, msg: str, from_override: str, kind: str
) -> int:
    """A session's KEEP reply to the polite reaper: record it, never inject."""
    from . import provenance as provenance_mod

    sender = resolved_sender(cfg, world, from_override)
    if world.mapping(names.slug(sender)) is None:
        # cct-36 (audit O10): a helper process that cannot identify its session resolves to
        # a fallback label. Recording KEEP under it returned rc 0 while the real session
        # stayed reapable -- a lie. Refuse loudly instead.
        raise CctError(
            f"cct send {target}: cannot tell which session '{sender}' is -- KEEP NOT "
            f"recorded. Run it from the session's own shell (or pass --from <session>).",
            EXIT_BLOCKED,
        )
    sendledger.depart(cfg, target, kind)
    rc = reaper.receive(cfg, names.slug(sender), msg)
    log_message(
        cfg,
        sender,
        target,
        "global",
        "normal",
        kind,
        msg,
        party=provenance_mod.tree_name(cfg, world),
    )
    hooks.emit(
        "send",
        sender=sender,
        target=target,
        project="global",
        priority="normal",
        kind=kind,
        msg=msg,
        status="keep",
    )
    return rc


def _refuse_voice_to_private(cfg: Config, target: str, from_override: str) -> None:
    """Refuse a voice front end's send to a private agent, in the words for an unknown one.

    `cct mcp --profile voice` asks first, on ITS host; this is the same rule where the name is
    final, so a relayed send meets it on the host that owns the agent. Before anything else that
    could answer differently for a private agent (archived, dormant, pane-less).
    """
    if not (privacy.private_fleets(cfg) or privacy.undecided(cfg)):
        return
    claim = from_override or cfg.env.get("CCT_SEND_ORIGIN") or ""
    if (" via " in claim or voice_via_ok(cfg)) and privacy.hidden(cfg, (target,), caller=""):
        raise failed(f"cct send: no such agent '{target}'")


def _attrib_base(cfg: Config, from_override: str, resolved: str) -> str:
    """The string the pane stamp (and a parked label) print for the sender.

    An override that names the human must NOT print raw: the identity ladder may have put the
    agent that really sends in its place, and it re-derives a ` via <tag>` label (dropping the
    @host). The resolved label wins there, as for every via-tagged override. Everything else
    keeps the ordinary rule.
    """
    if " via " in from_override or claims_human(cfg, from_override):
        return resolved
    return from_override or resolved


def _park_on_wake(
    cfg: Config,
    world: World,
    target: str,
    m: dict[str, Any] | None,
    msg: str,
    *,
    high: bool,
    kind: str,
    from_override: str,
    tree: str | None = None,
) -> int:
    """``cct send --on-wake`` to a DORMANT target: park the mail, never revive (INB)."""
    # INB: PARK, and return BEFORE every revive-safety refusal below. Those refusals
    # exist to stop an UNSAFE REVIVE (a codex session with no captured id resumes the
    # newest conversation on the box; a mapping with no uuid cannot be resumed at all),
    # and --on-wake never revives — so letting them refuse a park would deny the flag
    # to exactly the dormant sessions it is most useful for.
    if not m:
        raise usage(
            f"cct send --on-wake: '{target}' has no mapping — refusing to park mail "
            f"for a name cct does not know (it would never be drained). Spawn it "
            f"first, or check the name."
        )
    sender_now, prov_now = resolved_sender_prov(cfg, world, from_override)
    # SND-SENTINEL site 1 of 3. A PARK IS A DELIVERY: the mail is accepted and will be
    # drained on wake, so an unknown sender reaching this path must alarm exactly as one
    # reaching the live path does. Leaving it out would make --on-wake the quiet way in.
    alerts.note_unknown_sender(
        cfg,
        world,
        target=target,
        text=msg,
        sender=sender_now,
        provenance=prov_now,
        kind=kind,
    )
    base = _attrib_base(cfg, from_override, sender_now)
    real = _claimant(cfg, world, sender_now, prov_now, from_override, tree)
    if real:
        base = f"{real} (as {base})"
        sender_now, prov_now = _row_sender(cfg, sender_now, prov_now, real)
    label = pane_sender(cfg, base)
    sendledger.depart(cfg, target, kind)
    sendkeys.handed()
    inbox.park(cfg, target, base, msg, from_display=label if label != base else "", party=real)
    log_message(
        cfg,
        sender_now,
        target,
        orgs.project_of_cwd(cfg, os.getcwd()),
        "high" if high else "normal",
        kind,
        msg,
        party=real,
        status=_PARKED,
        target_state="dormant",
        provenance=prov_now,
    )
    sendkeys.saw(sendkeys.PARKED)
    print(
        f"cct send: '{target}' is dormant — PARKED on-wake (not delivered, not "
        f"revived). It will be injected when the agent next wakes, before anything "
        f"else it is told. Queue: {inbox.path(cfg, target)}",
        file=sys.stderr,
    )
    return EXIT_OK


def _revive_serialised(
    cfg: Config, world: World, target: str, m: dict[str, Any] | None, *, from_override: str = ""
) -> dict[str, Any] | None:
    """`_revive_dormant` under the per-name spawn lock: two sends at once wake it only once.

    The wait can last 90 s, in which the target may have been archived, made private, removed or
    given another conversation: all of that is asked again, and the mapping is read again.
    """
    wait = 90.0
    with contextlib.suppress(ValueError):  # CCT_SPAWN_LOCK_WAIT: tests (and a short-fuse host)
        wait = float(
            os.environ.get("CCT_SPAWN_LOCK_WAIT", wait)
        )  # seconds a send waits for a spawn of its target
    with spawnlock.spawn_lock(cfg, target, wait=wait, verb="send"):
        mapping_mod.refuse_archived(cfg, target)
        _refuse_voice_to_private(cfg, target, from_override)
        headless.refuse_private_target(cfg, world, target, from_override)
        now = world.mapping(target)
        if world.has_live(target):  # a rival send woke it while we waited
            return now or m
        return _revive_dormant(cfg, world, target, now)


def _revive_check(target: str, m: dict[str, Any] | None) -> dict[str, Any]:
    """The mapping a dormant target can be resumed from; refuses (never guesses) without one.

    Asked before the send's row is written (a refused send leaves no row that somebody could type
    later) and again under the spawn lock.
    """
    # SND-04/05: auto-resume from mapping uuid ONLY — title-guess stays dead
    if m and not str(m.get("uuid") or "").strip() and (m.get("engine") or "claude") == "codex":
        # CODEX-ID ruling (b): the revive-on-send path, refused for the same reason as
        # resume. No backstop is possible here — the session is DORMANT, so the process that
        # held the descriptor is already gone and the id is unrecoverable from cct's side.
        raise CctError(
            f"cct send: no session id captured for '{target}': cannot revive it safely. "
            f"A codex revive with no id resumes the NEWEST codex conversation on this box, "
            f"which may not be this one. `cct {target} --last` to accept that risk, or "
            f"`cct adopt <uuid> --as {target}` to bind the right conversation.",
            EXIT_USAGE,
        )
    if not m or not m.get("uuid"):
        raise failed(
            f"cct send: '{target}' is not live and has no mapping uuid to "
            f"resume from — refusing to guess (fork hazard). Fix: spawn it "
            f"(cct {target}) or adopt the transcript (cct adopt)."
        )
    # M23 REVIVE: replay the command the agent was started with, not the sender's env. An agent
    # with no recorded command (spawned before this) falls back to the sender's env, said aloud.
    cmd = str(m.get("engine_cmd") or "")
    if cmd and not shutil.which(shlex.split(cmd)[0]):
        raise failed(
            f"cct send: '{target}' is not running and its recorded engine command "
            f"({cmd}) no longer exists: refusing to start a different binary. "
            f"Start it yourself: cct {target}"
        )
    return m


def _revive_dormant(
    cfg: Config, world: World, target: str, m: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Auto-resume a DORMANT send target from its mapping uuid; return its fresh mapping."""
    m = _revive_check(target, m)
    # FORK-COMPACT (reviewer-found, 1d2874c): this built its OWN Resolution from the
    # RAW stored uuid, so `cct send <dormant rolled session>` revived it on the
    # PRE-ROLL file and reported success — the one call site the unit missed, because
    # confining the PERSIST rule to resolve.py quietly confined the RESOLVE with it.
    # _resume_res resolves forward and takes exactly the arguments available here.
    res = _resume_res(cfg, m, target)
    cmd = str(m.get("engine_cmd") or "")
    how = (
        f"with its recorded command: {cmd}"
        if cmd
        else "with THIS shell's engine command (none recorded)"
    )
    print(
        f"cct send: '{target}' was NOT running: REVIVING it (resume {res.uuid}) {how}",
        file=sys.stderr,
    )
    create_session(cfg, world, res, SpawnArgs(detach=True, engine_cmd=cmd))
    return world.mapping(target)


def _drain_backlog_for_send(
    cfg: Config,
    world: World,
    target: str,
    engine_name: str,
    m: dict[str, Any] | None,
    carrier: Callable[[str], Any] | None,
) -> int:
    """Inject the target's parked on-wake backlog ahead of this send's payload (INB); count it.

    Logs the bus row for BOTH halves (delivered and refused) and re-raises a refusal.
    """
    # F5 also covers the SEND path (the human-triggered one): both halves of a drain are logged,
    # the REFUSED half pinned by INB-28 and arm inb-19. Written AFTER drain() returns, i.e. after
    # it released the throttle it holds across read+inject+clear, so it never logs inside that
    # lock.
    drain_project = orgs.project_of_cwd(
        cfg, (m or {}).get("cwd") or os.getcwd()
    )  # same derivation as lifecycle.py's revive drain, so the two rows agree
    try:
        # The backlog rides the SAME carrier (pen, socket, or keystrokes) as the payload
        # that follows it, so the ordering guarantee (parked rows first) holds, and on
        # the socket it holds without a pane the drain could type into mid-turn.
        drained = inbox.drain(cfg, world, target, engine_name, deliver=carrier)
    except CctError as e:
        log_message(
            cfg,
            "cct",
            target,
            drain_project,
            "normal",
            "inbox-drain",
            f"on-wake drain REFUSED for '{target}' on the send path: {e}",
            status="drain-refused",
        )
        raise
    if drained:
        log_message(
            cfg,
            "cct",
            target,
            drain_project,
            "normal",
            "inbox-drain",
            f"delivered {drained} parked on-wake message(s) to '{target}' before a send",
            status="drain-delivered",
        )
        print(
            f"cct send: delivered {drained} parked on-wake message(s) to '{target}' "
            f"before this one",
            file=sys.stderr,
        )
    return drained


def _resolve_transport(
    cfg: Config,
    world: World,
    target: str,
    engine_name: str,
    m: dict[str, Any] | None,
    transport: str | None,
    *,
    resumed: bool,
) -> tuple[str, str, str | None, list[int], str, str | None]:
    """Pick the carrier for one send.

    Returns (pty_mode, pty_ident, pty_sock, pty_roots, ipc_mode, ipc_sock).

    The pen outranks the socket (`auto` = pty > ipc > keystrokes); a `require` that cannot be met
    raises before anything is typed.
    """
    pty_mode = ptyhost.wanted(cfg, m, transport)
    pty_ident = mapping_mod.session_ident(m, target) if pty_mode else ""
    pty_sock = ptyhost.socket_for(cfg, world, target, pty_ident) if pty_mode else None
    if pty_mode == "require" and not (m or {}).get("pty"):
        raise failed(
            f"cct send: pty transport required (CCT_SEND_TRANSPORT=pty) but '{target}' is not a "
            f"pty-host session (spawn it with --pty) — nothing delivered"
        )
    pty_roots = ptyhost.extra_roots(cfg, m, target)  # a pen's engine, reparented after a respawn
    ipc_mode = "" if pty_mode else ipc.wanted(cfg, engines.get(cfg, engine_name), transport)
    ipc_sock = ipc.socket_for(cfg, world, target, pty_roots) if ipc_mode else None
    # `require` on a JUST-REVIVED target is judged after the settle wait below, once the engine
    # has had its boot to bind the socket; refusing here would refuse every revive.
    if ipc_mode == "require" and not ipc_sock and not resumed:
        raise failed(
            f"cct send: ipc transport required (CCT_SEND_TRANSPORT=ipc) but '{target}' exposes "
            f"no cross-session socket (engine {engine_name}; claude >= 2.1.224 binds one under "
            f"{ipc.socket_dir(cfg)}) — nothing delivered"
        )
    return pty_mode, pty_ident, pty_sock, pty_roots, ipc_mode, ipc_sock


def _report_confirmed(target: str, receipt: dict[str, Any] | None, *, best_effort: bool) -> int:
    """The caller-facing verdict of a CONFIRMED send: 0, or rc 5 when the pen disagrees."""
    if receipt and receipt.get("draft_restored") is False:
        print(
            f"cct send: message confirmed; draft restoration needs attention: "
            f"{receipt.get('draft_error')}; cache={receipt.get('draft_cache')}; "
            f"cct draft {target} --restore. DO NOT resend the message.",
            file=sys.stderr,
        )
        return EXIT_UNCONFIRMED
    if receipt and receipt.get("submitted") is False:
        # cct-26: the pen PROVED a "[Pasted text]" chip was still in the input box after its
        # last Enter, yet the transcript shows the payload: the two disagree, so no "turn
        # confirmed" claim. cct-28: an UNREADABLE box (`submitted` None) is not that proof.
        # It used to be rc 5 here too, which reported a message that provably ran (its text
        # is in the target's transcript) as unconfirmed.
        # P1 2026-12-21: the receipt NAMES the stuck marker (claude chip or vibe's
        # "[Pasted N characters]"), so the operator sees what is wedged, not just "a chip".
        # The marker ONLY: a face started before this rule sends the whole input line.
        stuck = engines.paste_marker(str(receipt.get("chip") or ""))
        named = f" ({stuck})" if stuck else ""
        print(
            f"cct: message to '{target}' is in its transcript, but the pen also saw a paste "
            f"marker{named} still in its input box after the last Enter; verify with cct peek "
            f"{target} --full. DO NOT resend blind.",
            file=sys.stderr,
        )
        return EXIT_UNCONFIRMED
    note = " (best-effort verify — transcript-less engine)" if best_effort else " (turn confirmed)"
    print(f"cct: sent to '{target}'{note}", file=sys.stderr)
    return 0


def _await_sockets(
    cfg: Config,
    world: World,
    target: str,
    *,
    ipc_mode: str,
    ipc_sock: str | None,
    pty_mode: str,
    pty_sock: str | None,
    pty_ident: str,
    pty_roots: list[int],
    resumed: bool,
    target_state: str,
) -> tuple[str | None, str | None, str]:
    """The post-settle look for a socket that was not there at the first look.

    Returns (ipc_sock, pty_sock, target_state); raises when a `require` transport never answers.
    """
    if ipc_mode and not ipc_sock and resumed:
        # A JUST-REVIVED engine had no socket when we looked (it binds one while booting),
        # and the settle wait above has now proven the pane ready -- so look once more,
        # briefly, and take the socket if it is there. Deliberately AFTER the wait, not
        # instead of it: the REV-03 rule (fast mode never skips the post-resume wait) stays
        # settle's job, and a booted engine binds within a moment or not at all.
        ipc_sock = ipc.wait_for_socket(cfg, world, target, 2.0, pty_roots)
        if ipc_sock:
            target_state = "ipc"
        elif ipc_mode == "require":
            raise failed(
                f"cct send: ipc transport required (CCT_SEND_TRANSPORT=ipc) but the revived "
                f"'{target}' bound no cross-session socket under {ipc.socket_dir(cfg)} — "
                f"nothing delivered"
            )
    if pty_mode and not pty_sock:
        # The pen's face was not answering when we looked: one short wait AFTER the settle
        # wait (a respawned face is back in ~30 ms; a revived pen is booting), then rc 3.
        # There is NO keystroke fallback for a pty-mapped target (ruling 3, refuse-not-drop):
        # the mapping promised receipts, and typing blind into a pane whose face is down is
        # the very race this unit retires.
        pty_sock = ptyhost.wait_for_socket(cfg, world, target, pty_ident, 2.0)
        if not pty_sock:
            raise failed(
                f"cct send: '{target}' is a pty-host session but its face is not answering "
                f"({ptyhost.sock_path(cfg, pty_ident)}) — nothing delivered, nothing typed; "
                f"retry in a moment (a respawn takes ~30 ms) or `cct restart {target}`"
            )
    return ipc_sock, pty_sock, target_state


HOL_CAP = 600.0  # s (decision D4): the longest a send waits behind a stuck older message


def _waiting_since(row: dict[str, Any], now: float) -> float:
    """When this row began waiting for the pane (a rate-limited row: when it was released)."""
    return max(float(row.get("t") or now), float(row.get("not_before") or 0))


def _known_agent(cfg: Config, world: World, sender: str) -> bool:
    """True iff `sender` is a session we know: mapped here, or listed by the peer it names.

    A relayed `name@host` also arrives from humans, scripts and alerts, so the `@` alone proves
    nothing: the name must be in that host's cached cluster slice (the peer's own session list).
    """
    slug, _at, host = sender.partition("@")
    if not host:
        return bool(world.mapping(slug))
    sl = cluster.read_slice(cfg, host)
    return sl is not None and slug in sl["names"]


def _queue_over_limit(
    cfg: Config,
    world: World,
    target: str,
    ob_id: str,
    *,
    sender: str,
    text: str,
) -> None:
    """Burst cap and loop guard: an AGENT over a limit has this send queued (rc 5), not typed."""
    # counted on who the process tree proves is asking, else the claimed name: `--from victim`
    # must not spend the victim's budget, nor a name that is no agent escape the caller's
    who = privacy.proven_caller(cfg) or sender
    if not _known_agent(cfg, world, who):
        return  # a human, a script, an alert or the harness is never limited
    slot, why = sendcaps.admit(cfg, who, target, text)
    if not slot:
        return
    outbox.park(cfg, target, ob_id, not_before=slot)
    armed = outbox.spawn_watcher(cfg, target)
    err = failed("cct send: rate limited")
    wait = max(1, int(slot - time.time()))
    err.park_note = (  # type: ignore[attr-defined]  # read by _parked_error
        f"{why}, so this message to '{target}' is QUEUED (not dropped) for about {wait}s; "
        f"nothing was typed now. Batch what remains into one message."
    )
    raise _parked_error(err, target, armed=armed)


def _no_overtake(cfg: Config, world: World, target: str, ob_id: str) -> None:
    """W5 / D4: do not type over older messages that are still waiting for this pane.

    Replay has just run: any row of a dead sender that is OLDER than ours and still in flight was
    refused or deferred. Typing ours now would put it ahead of them. So ours is parked behind
    them (rc 5 QUEUED, the watcher types both in order). A head that has waited past HOL_CAP is
    given up on instead (closed `undelivered-final`, the dash and the manager told) so one stuck
    message cannot block the target for ever; ours then goes. The cap counts from when the pane
    came up, if that is later: nothing could be typed into a sleeping agent, so messages that
    waited for its wake are not stuck. A row that is already typed
    (`entered`) is never given up on: it is in its verify window, so ours waits behind it.
    """
    rows = outbox.inflight(cfg, target)
    ids = [r["id"] for r in rows]
    if ob_id not in ids:
        return
    behind = [r for r in rows[: ids.index(ob_id)] if r["id"] != ob_id and outbox.orphaned(r)]
    now = time.time()
    # tmux not saying when the pane came up is no reason to give a message up
    up = (world.tmux.session_created(target) or now) if behind else now

    def _stuck(row: dict[str, Any]) -> bool:
        return now - max(_waiting_since(row, now), up) > HOL_CAP

    # A row another replayer has TYPED (`entered`) is being delivered, not stuck (#1118): never
    # give up on it, however old; ours queues behind it until its verify window gives a verdict.
    typed = [r for r in behind if r.get("state") == outbox.OP_ENTERED]
    for head in behind:
        if head not in typed and _stuck(head):
            _give_up_head(cfg, world, target, head)
    waiting = typed + [r for r in behind if r not in typed and not _stuck(r)]
    if waiting:
        err = failed("cct send: older messages to this pane are still waiting")
        err.queueable = True  # type: ignore[attr-defined]  # parked behind older rows (W5)
        err.park_note = (  # type: ignore[attr-defined]  # W5
            f"{len(waiting)} older message(s) to '{target}' are still waiting for its next idle, "
            f"so this one is QUEUED behind them (first come, first typed; a message stuck for "
            f"{int(HOL_CAP // 60)} min is given up on and flagged)"
        )
        raise err


def _give_up_head(cfg: Config, world: World, target: str, head: dict[str, Any]) -> None:
    """The head-of-line row waited past HOL_CAP: close it, tell the manager and the human."""
    # another process's row: a replay-type close, so a record its caller finished stays finished
    outbox.close(cfg, target, str(head["id"]), "undelivered-final", EXIT_FAILED, replay=True)
    who = str(head.get("from") or "unknown")
    note = (
        f"A message from '{who}' to '{target}' could not be typed for {int(HOL_CAP // 60)} min "
        f"(refused or deferred every time) and was given up on so later messages are not held "
        f"behind it: {str(head.get('text') or '')[:120]!r}. Look with `cct peek {target} --full`; "
        f"re-send it if it still matters."
    )
    print(f"cct send: {note}", file=sys.stderr)
    with contextlib.suppress(Exception):  # the verdict is the close above; telling is best effort
        from . import alerts, boxstuck, items

        items.post(cfg, world, "fyi", note, sender="cct auto-alert", clip=True)
        dest = boxstuck._manager(cfg, target)  # noqa: SLF001 — one manager lookup
        route = alerts._route(cfg, world, dest)  # noqa: SLF001
        if route in ("live", "park", "relay"):
            alerts._deliver(cfg, world, dest, route, f"[cct auto-alert] {note}")  # noqa: SLF001


def _parked_error(e: CctError, target: str, *, armed: bool = False) -> CctError:
    """The rc 5 QUEUED error a queueable refusal becomes: the row stays in the outbox.

    Says what the journal will do, no more: `armed` means a watcher is running for the pane and
    will type the message at its next idle; otherwise the text says plainly that nothing is
    watching and which triggers will replay it.
    """
    when = (
        "a background replayer watches the pane and types it at the next idle"
        if armed
        else "NOT guaranteed soon: no background replayer is running (CCT_OUTBOX_AUTOREPLAY=0 or "
        "it could not start), so it is typed at the next send to the pane, its revive, a "
        "`cct monitor` sweep or the outbox timer"
    )
    return CctError(
        "cct send: "
        + getattr(
            e,
            "park_note",
            f"'{target}' has a human draft that could not be captured safely, so the "
            f"message is QUEUED (outbox) and is typed at the pane's next idle, after "
            f"the human submits or clears their input; nothing was typed now.",
        )
        + f" Replay: {when}. "
        f"DO NOT RETRY: a re-send would duplicate it. Status: cct outbox --name {target} "
        f"(listed as QUEUED)",
        EXIT_UNCONFIRMED,
    )


def _record_refusal(
    cfg: Config,
    e: CctError,
    *,
    sender: str,
    target: str,
    msg: str,
    txn: str,
    ob_id: str,
    real: str = "",
) -> None:
    """Ledger a marked refusal (VIS-LEDGER) and close the journal row with its reason."""
    # VIS-LEDGER (#41): a blocked inbound is invisible to its TARGET — the sender gets an
    # rc, the target gets nothing, and the field case was an agent that "looked dead for
    # 2h and wasn't". Record the bounce HERE because this is the only frame that knows the
    # sender, the target and the body at once; the refusal sites know none of them.
    # Marked refusals only (`_bounced`), so an ordinary failure is not logged as a bounce.
    if getattr(e, "bounce_reason", ""):
        ledger.record_blocked(
            cfg,
            sender=sender,
            target=target,
            reason=e.bounce_reason,  # type: ignore[attr-defined]
            rc=e.exit_code,
            text=msg,
            txn=txn,  # F1b: stamps the leg the CLI's transaction produced
            party=real,
        )
    # OBX: a REFUSAL IS A VERDICT. The caller gets an rc and owns the retry; a journal that
    # also replayed this row would double every retried send. Closed, with the reason.
    reason = getattr(e, "bounce_reason", "") or e.exit_code
    outbox.close(cfg, target, ob_id, f"refused:{reason}", e.exit_code)


def _revive_for_row(
    cfg: Config,
    world: World,
    target: str,
    m: dict[str, Any] | None,
    *,
    from_override: str,
    sender: str,
    msg: str,
    txn: str,
    ob_id: str,
    real: str = "",
) -> dict[str, Any] | None:
    """Wake the target of a send whose row is open; every way out leaves the row truthful.

    A refusal or a failed launch closes it (the caller has its rc and owns the retry). Only an end
    without a verdict (Ctrl-C, a crash, a kill) leaves it in flight, for the next replay on a live
    pane: while this process lives the row is its own, so the revive's own replay skips it.
    """
    answered = False
    try:
        m = _revive_serialised(cfg, world, target, m, from_override=from_override)
        answered = True
    except CctError as e:
        answered = True
        _record_refusal(
            cfg, e, sender=sender, target=target, msg=msg, txn=txn, ob_id=ob_id, real=real
        )
        raise
    finally:
        if not answered:
            outbox.interrupted(cfg, ob_id)
            _say_interrupted(target)
    return m


def _say_interrupted(target: str) -> None:
    """OBX: NO VERDICT (Ctrl-C, a crash), said out loud.

    The row stays in flight on disk and becomes stranded the moment this process is gone; the
    next idle replays it against the transcript. The operator who interrupted is the one who
    would otherwise re-send by hand and double it.
    """
    print(
        f"cct send: interrupted before a verdict — the message to '{target}' is "
        f"journaled in flight and will be replayed (or found delivered) on the target's "
        f"next idle; do not re-send blind (cct outbox --name {target})",
        file=sys.stderr,
    )


def _deliver_confirmed(
    cfg: Config,
    *,
    m: Any,
    target: str,
    ob_id: str,
    pane_text: str,
    sender: str,
    project: str,
    priority: str,
    kind: str,
    msg: str,
    target_state: str,
    typed_ts: str,
    outcome: str,
    prov: Any,
    receipt: dict[str, Any] | None,
    best_effort: bool,
    real: str = "",
) -> int:
    """The tail of a CONFIRMED send (moved out of `send()` unchanged).

    Captures the codex id, closes the journal row, writes the bus row, and returns the
    caller-facing verdict.
    """
    # CODEX-ID daemon-era capture: codex records {session_id, text} per prompt in its own
    # history.jsonl, so the message we JUST injected identifies the session. This is the only
    # place that knows the exact composed payload, and it is the only honest source once a shared
    # app-server daemon owns the rollout file (the open-descriptor scan finds nothing there).
    # One attempt, no polling: if codex has not written the row yet the NEXT send captures it,
    # which costs nothing and keeps send fast.
    codexid.capture_after_send(cfg, m, target, pane_text)
    outbox.close(cfg, target, ob_id, CONFIRMED, EXIT_OK)  # OBX: delivered, nothing left in flight
    # PLG-01: the delivered send's emit, same ctx the bus row carries. status is explicit
    # here ("delivered") where the bus marks it by ABSENCE — a hook reads a positive word,
    # not a missing key. Before the bus row: the row and its hook stay in that order.
    hooks.emit(
        "send",
        sender=sender,
        target=target,
        project=project,
        priority=priority,
        kind=kind,
        msg=msg,
        status="delivered",
        outcome=outcome,
    )
    # SUCCESS hits the bus WITHOUT a status field; the unconfirmed/queued paths above also
    # log, WITH status= (see the `if not delivered` branch). So the absence of `status` is
    # what marks a row as delivered, and a reader that greps the bus by from/to alone cannot
    # tell the two apart — which is exactly how an operator came to report eleven unconfirmed
    # sends as delivered. RAW msg (D2).
    log_message(
        cfg,
        sender,
        target,
        project,
        priority,
        kind,
        msg,
        party=real,
        target_state=target_state,
        typed_ts=typed_ts,
        confirm=outcome,
        provenance=prov,
        receipt=ptyhost.receipt_text(receipt) if receipt else "",
    )
    return _report_confirmed(target, receipt, best_effort=best_effort)


def _sender_and_payload(
    cfg: Config,
    world: World,
    target: str,
    msg: str,
    *,
    worker_identity: tuple[str, str] | None,
    from_override: str,
    kind: str,
    attribute: bool,
    tree: str | None = None,
) -> tuple[str, Any, str, str]:
    """Who is sending, and the exact text that goes into the pane (moved out of `send()`).

    Returns (sender, provenance, attributed payload, the proven sender behind a claim or ''). The
    unknown-sender alarm fires here, on the attempt, before any delivery machinery.
    """
    # #46 RELAY-ATTR: the ORIGIN a relay propagates (--from / CCT_SEND_ORIGIN) is the BUS
    # identity too, not just the pane stamp — a relayed AGENT send must never fall through
    # to the CCT_HUMAN label on the relay host (identity-integrity: the harbour-spoofing
    # class). The [from] pane prefix still rides pane-injection only (C1: bus text = RAW msg).
    sender, prov = worker_identity or resolved_sender_prov(cfg, world, from_override)
    # SND-SENTINEL site 2 of 3, THE MAIN PATH. Fired on the ATTEMPT, before the delivery
    # machinery, for two reasons: the alarm-worthy event is that an unidentified sender reached a
    # pane at all (a send that then fails or wedges is MORE interesting, not less), and a hook
    # placed after delivery would stay silent for exactly the hung sends a storm produces.
    alerts.note_unknown_sender(
        cfg, world, target=target, text=msg, sender=sender, provenance=prov, kind=kind
    )
    attrib = (
        f"worker of {sender} (verified)"
        if worker_identity
        else pane_sender(cfg, _attrib_base(cfg, from_override, sender))
    )
    # THE PANE SAYS WHO IS REALLY TALKING. The bus row grades a claim; the agent reading its pane
    # sees no grade, so a name the process tree contradicts is shown behind the real one. Real name
    # FIRST: every reader of this header takes its first word as the sender.
    real = "" if worker_identity else _claimant(cfg, world, sender, prov, from_override, tree)
    if real:
        attrib = f"{real} (as {from_override or sender})"
        sender, prov = _row_sender(cfg, sender, prov, real)
    pane_text = _pane_attribution(msg, attrib, attribute=attribute)
    return sender, prov, pane_text, real


def _bus_row(
    cfg: Config,
    sender: str,
    target: str,
    project: str,
    priority: str,
    kind: str,
    msg: str,
    status: str,
    typed_ts: str,
    target_state: str,
    outcome: str,
    prov: str,
    receipt: dict[str, Any] | None,
    real: str = "",
) -> None:
    """The one bus row of an undelivered-or-unconfirmed send (shared by both exits)."""
    log_message(
        cfg,
        sender,
        target,
        project,
        priority,
        kind,
        msg,
        party=real,
        status=status,
        typed_ts=typed_ts,
        target_state=target_state,
        confirm=outcome,
        provenance=prov,
        receipt=ptyhost.receipt_text(receipt) if receipt else "",
    )
    # PLG-01: the undelivered-or-unconfirmed send's emit (this is the one shared
    # tail both exits write their bus row through).
    hooks.emit(
        "send",
        sender=sender,
        target=target,
        project=project,
        priority=priority,
        kind=kind,
        msg=msg,
        status=status,
        outcome=outcome,
    )


def _report_undelivered(
    cfg: Config,
    *,
    target: str,
    ob_id: str,
    outcome: str,
    sender: str,
    msg: str,
    kind: str,
    project: str,
    priority: str,
    target_state: str,
    typed_ts: str,
    prov: str,
    receipt: dict[str, Any] | None,
    resumed: bool,
    payload: str = "",
    since: float = 0.0,
    discarded: bool = False,
    real: str = "",
) -> int:
    """Close the journal row, write the bus row and say HELD / QUEUED / UNCONFIRMED (rc 8 / 0 / 5).

    Reached only when no turn was confirmed. HELD and UNCONFIRMED never read as a delivery; QUEUED
    is rc 0 (M18): the target's OWN queue-operation record proves it holds the message, so a
    retrying script has nothing to resend, while the bus row stays status=queued (not a "turn
    started" delivery) and the text still says how to check.
    """
    # #15 taxonomy: say which of the two it actually is, and only claim the
    # queue when the target's own record proves it.
    queued, held, popped = outcome == QUEUED, outcome == HELD, outcome == POPPED
    status = _HELD if held else _POPPED if popped else (_QUEUED if queued else _UNCONFIRMED)
    outbox.close(  # rc as the code below returns it: HELD 8, QUEUED 0 (M18), else 5
        cfg, target, ob_id, status, EXIT_HELD if held else EXIT_OK if queued else EXIT_UNCONFIRMED
    )  # OBX: a verdict, even an unproven one
    _bus_row(
        cfg, sender, target, project, priority, kind, msg, status,
        typed_ts, target_state, outcome, prov, receipt, real,
    )  # fmt: skip
    if (queued or popped) and kind != "alert":  # an alert about a lost message is not watched
        # a later send reports a loss; a POPPED text is also what proves a box's text is ours
        queuewatch.record(cfg, target, payload, since, sender, popped=popped, party=real)
    if held:
        print(
            f"cct send: HELD by '{target}' — the line reached the target's harness over its "
            f"socket, and the harness is HOLDING it for the human: a session running with "
            f"permissions bypassed holds cross-session inbound whose sender did not attest "
            f"a permission mode. Claude has NOT seen it, and a re-send is held the same way "
            f"(not a duplicate, not a delivery). The receiver's human reviews it in that "
            f"pane (cct peek {target} --full shows the hold), or the account's operator sets "
            f'"crossSessionInbound" — cct never changes a target\'s setting. A BUS ROW WAS '
            f"WRITTEN with status={_HELD}: it is NOT a delivery record.",
            file=sys.stderr,
        )
        return EXIT_HELD
    if discarded:  # the LAST attempt ended on a proven discard, with no attempt left to re-type
        print(
            f"cct send: PROVEN DISCARDED by '{target}' — the queued message was removed unrun on "
            f"the last attempt and the attempts ran out before it could be re-typed: nothing was "
            f"delivered and nothing is queued, so re-sending ONCE is safe (check first: cct peek "
            f"{target} --full). A bus row was written with status={_UNCONFIRMED}; it is NOT a "
            f"delivery record. rc {EXIT_UNCONFIRMED}",
            file=sys.stderr,
        )
    elif queued:
        sendkeys.saw(sendkeys.QUEUED)
        print(
            # BF-04b: THE TEXT BENDS TO THE MECHANISM. `cct send` keeps no resident process: it can
            # only act on a discard it proves BEFORE it exits, so the boundary is stated rather
            # than "cct re-sends automatically". The prohibition is SCOPED: "DO NOT RETRY" is true
            # only WHILE the queue holds the payload; after an after-exit discard re-sending is the
            # only remedy.
            f"cct send: DELIVERED-QUEUED to '{target}' — the target's queue holds the "
            f"message RIGHT NOW (it arrived mid-turn) and will run it when the current "
            f"turn ends. DO NOT RETRY BLIND: while the queue holds it, re-sending would "
            f"duplicate it. If the target DISCARDS it instead, cct re-sends only while "
            f"this command is still running and can prove the discard; once this command "
            f"has exited, NOTHING re-sends and a later discard goes unnoticed. So confirm "
            f"a critical send: cct peek {target} --full — and if it never ran, re-sending is "
            f"correct.",
            file=sys.stderr,
        )
    elif popped:
        print(
            f"cct send: POPPED into a human's draft on '{target}' — a human pressed Up in the "
            f"pane, the queue was popped (popAll) and OUR TEXT IS NOW IN THEIR INPUT BOX: it has "
            f"not run. Do NOT re-send blind (the human may submit it, and a copy would "
            f"duplicate); check: cct peek {target} --full. A bus row was written with "
            f"status={_POPPED}; it is NOT a delivery record. rc {EXIT_UNCONFIRMED}",
            file=sys.stderr,
        )
    else:
        print(
            f"cct send: DELIVERED-UNCONFIRMED to '{target}' — the text was typed and "
            f"Enter was pressed, but nothing proves it ran or queued. DO NOT RETRY "
            f"blind: a re-send could duplicate it. Check: cct peek {target} --full — a completed "
            f"turn there is the proof, not the bus. A BUS ROW WAS WRITTEN for this send, "
            f"marked status={_UNCONFIRMED}: it is NOT a delivery record, and anything "
            f"reading the bus by from/to alone will miscount it as one."
            # cct-30: the one case with a KNOWN cause. The pen read the target's input
            # box after its last Enter and our paste chip was still in it. This is the
            # stuck cell itself, so the sentence belongs here: the other chip line below
            # is reached only when a turn was confirmed, which a stuck message never is.
            + (
                f" — the pen saw the message STILL IN THE INPUT BOX as "
                f"{str(receipt.get('chip') or '').strip() or 'a paste chip'} "
                f"after {1 + int(receipt.get('enter_retries') or 0)} Enter(s): it is "
                f"typed but not submitted, and one Enter in that pane sends it"
                if receipt and receipt.get("submitted") is False
                else ""
            )
            # REVIVE-WAIT: name the likeliest cause when we resumed the target
            # ourselves. A revived session can begin an auto-compaction that spans the
            # send and swallows both the payload and the Enter, and the operator has no
            # way to guess that from a bare unconfirmed. Verify-then-resend-ONCE is the
            # standing rc5 discipline; this only says where to look.
            + (
                " — this target was AUTO-RESUMED by this send, and a resumed session "
                "may be compacting: verify in its transcript, then re-send ONCE if absent"
                if resumed
                else ""
            ),
            file=sys.stderr,
        )
    return EXIT_OK if queued else EXIT_UNCONFIRMED


def _gated_body(msg: str | None) -> str:
    """Trim the body and refuse an empty one or one with a control character."""
    msg = msg if msg and msg.strip() else None
    if msg is None:
        raise usage("cct send: empty message (after trim) — refusing to send nothing")
    # THE ONE GATE for the body's bytes, ahead of every path below (live inject, park, revive):
    # a positional send, a broadcast and a relay hop all land here, so a control character can
    # no longer reach a pane through any of them (see refuse_control_chars).
    refuse_control_chars(msg)
    return msg


def _settle_first(
    cfg: Config,
    world: World,
    target: str,
    engine_name: str,
    obs: Any,
    jf: str | None,
    m: dict[str, Any] | None,
    *,
    high: bool,
    ipc_sock: str | None,
    pty_sock: str | None,
    queue_busy: bool,
    skip_wait: bool,
    resumed: bool,
) -> tuple[str, Any]:
    """The first settle-wait (EXACTLY-ONCE LAYER 1); returns (target_state, observer).

    The observer is re-made on the scrape path when the control channel dies mid-settle.
    """

    def _settle_now() -> str:
        # ONE definition for the first attempt and the scrape-path retry, so the two can never
        # drift; `obs` is read at call time, so the retry sees the re-made observer.
        return _settle(
            cfg,
            world,
            target,
            engine_name,
            obs,
            jf,
            m,
            queue_busy=queue_busy,
            skip_wait=(skip_wait or high) and not resumed,
            stash_pty=bool(pty_sock),
            wait_compaction=high,
        )

    try:
        # NO SEND EVER INTERRUPTS (SND-12, incident 2026-12-26). --high used to type Escape into a
        # cooking pane. Claude Code cancels the running tool call on it and tells the agent the
        # USER refused, so the agent stops and waits for a human who never comes (two managers
        # stopped, one for ~20 h). --high now only skips the idle wait: the paste lands mid-turn
        # and the engine queues it, as for --fast. No engine keeps the old key.
        #
        # IPC skips the settle: the idle wait is a way of owning the PANE, and the socket path owns
        # nothing there -- a cooking target queues the line itself (the queue-operation record is
        # then the verdict, exactly as for a typed message that landed mid-turn).
        # ── EXACTLY-ONCE LAYER 1: settle-wait ─────────────────────────────
        # INTENTIONAL-REDUNDANCY (do not delete): refuses to inject into a
        # non-idle pane at all (blocked/cooking/booting), so the common case
        # never needs a retry and we never type into a dialog or a blank
        # booting pane (SND-06/07). The later layers exist for races this
        # one cannot see (post-inject death); this one prevents the bulk.
        target_state = "ipc" if ipc_sock else _settle_now()
    except ControlError:
        # SND-21: control died during settle (pre-injection — always safe
        # to restart the wait on the scrape path; invariant unchanged)
        obs = _to_scrape(cfg, world, target, obs)
        target_state = _settle_now()
    return target_state, obs


def _carrier_for(
    cfg: Config,
    world: World,
    target: str,
    engine_name: str,
    pty_sock: str | None,
    ipc_sock: str | None,
) -> Any:
    """The delivery carrier shared by the backlog drain, the replay and the payload."""
    # The on-wake drain and the outbox replay ride the SAME carrier as the payload that
    # follows them, so "parked rows first" holds on every path: the pen, else the socket,
    # else None = the keystroke paste with every human-draft guard a first send has.
    return (
        functools.partial(_pty_deliver, world, target, pty_sock, cfg=cfg, engine_name=engine_name)
        if pty_sock
        else (functools.partial(ipc.deliver, ipc_sock) if ipc_sock else None)
    )


def _drain_and_replay(
    cfg: Config,
    world: World,
    target: str,
    engine_name: str,
    obs: Any,
    jf: str | None,
    m: dict[str, Any] | None,
    *,
    ob_id: str,
    carrier: Any,
    ipc_sock: str | None,
    pty_sock: str | None,
    target_state: str,
    die: Callable[[str], None],
) -> tuple[str, Any]:
    """Inject the on-wake backlog and replay stranded rows ahead of this send's payload."""
    # INB DRAIN. The on-wake backlog is injected HERE, after _settle proved the pane idle and
    # BEFORE this send's own payload, so a parked update always precedes the message that woke
    # the agent (the detached titler drain could not give that ordering). Keyed on has_mail(),
    # not on `resumed` (a human attach can wake an agent too); the stat() is free on the no-
    # mail path.
    if inbox.has_mail(cfg, target):
        drained = _drain_backlog_for_send(cfg, world, target, engine_name, m, carrier)
        # COR: the backlog was just TYPED, so the agent is cooking on it. Prove the pane
        # idle AGAIN before this send's own payload; typing straight after the drain
        # landed the payload mid-turn, which is the rc 5 / queued verdict by design.
        # PANE PATH ONLY: through the socket the backlog was queued, nothing was typed,
        # and the engine orders the payload itself -- a re-settle there would also
        # overwrite the `ipc` target_state with the pane's verdict (IPC-09's flake).
        if drained and not ipc_sock:
            die("resettle")  # SND-21 probe point: control dies here
            target_state, obs = _retry_on_scrape(
                cfg,
                world,
                target,
                obs,
                lambda o: _settle(
                    cfg, world, target, engine_name, o, jf, m, stash_pty=bool(pty_sock)
                ),
            )

    # #99 OBX REPLAY: THIS send has just proven the pane idle, so it is the "next idle" that
    # rows stranded by a dead sender wait for. They go first, in open order, before this
    # payload (as the on-wake backlog does); our own row is excluded by id. Replay types and
    # VERIFIES, so on the pane path the pane must be proven idle again.
    outbox.supersede_retried(cfg, target, ob_id)  # #1187: a retry of a stranded row
    replayed = outbox.replay(cfg, world, target, engine_name, exclude=ob_id, deliver=carrier)
    if replayed and not ipc_sock:
        die("replay_resettle")  # SND-21 probe point: control dies here (OBX-34)
        target_state, obs = _retry_on_scrape(
            cfg,
            world,
            target,
            obs,
            lambda o: _settle(cfg, world, target, engine_name, o, jf, m, stash_pty=bool(pty_sock)),
        )
    return target_state, obs


def _inject_payload(
    cfg: Config,
    world: World,
    target: str,
    engine_name: str,
    pane_text: str,
    *,
    ob_id: str,
    ipc_sock: str | None,
    pty_sock: str | None,
    die: Callable[[str], None],
) -> dict[str, Any] | None:
    """One injection of the payload (EXACTLY-ONCE LAYER 3); returns the pen's receipt, if any."""
    receipt: dict[str, Any] | None = None
    with throttle(cfg, target=target):  # #99 PR-2: paced against THIS pane only
        _die_if_dead(world, target)
        if ipc_sock:
            # Still under the throttle: the socket serialises nothing across
            # senders, and the target's min-gap is its own pacing contract.
            outbox.mark_entered(cfg, target, ob_id)  # BEFORE the write (OBX)
            ipc.deliver(ipc_sock, pane_text)
        elif pty_sock:
            # PTY: the pen types like a human and answers with a receipt. The
            # journal says `entered` BEFORE the write (the IPC ordering: a death
            # after this point reads as "may have run"). The human-draft guards keep
            # their discriminator inside _pty_inject.
            outbox.mark_entered(cfg, target, ob_id)
            receipt = _pty_inject(
                world, target, pty_sock, pane_text, cfg=cfg, engine_name=engine_name
            )
        else:

            def _about_to_enter() -> None:
                # OBX: the journal says `entered` BEFORE the keystroke, so a death
                # anywhere after this point reads as "may have run" -- the
                # conservative side, which is the only side a replay may trust.
                outbox.mark_entered(cfg, target, ob_id)
                die("after_type_before_enter")

            _inject(
                cfg,
                world,
                target,
                engine_name,
                pane_text,
                between_type_and_enter=_about_to_enter,
            )
    return receipt


def _enter_was_eaten(
    world: World,
    target: str,
    engine_name: str,
    msg: str,
    *,
    entered: bool,
    ipc_sock: str | None,
    re_entered: bool,
    outcome: str,
) -> bool:
    """EXACTLY-ONCE LAYER 5's licence: may the one free Enter be pressed again?"""
    return bool(
        entered
        and not ipc_sock  # IPC pressed no Enter, so none can have been eaten
        and not re_entered
        and outcome not in (QUEUED, POPPED)
        # HTY R1: NEVER while a human client is attached. Our text being at the END of
        # the line does not prove the line is ONLY ours — an attached human may be
        # mid-edit of a draft that happens to end with our payload (we just pasted it
        # into their pane), and an Enter would submit THEIR text. Detached, there is
        # nobody to be mid-edit. Architect's condition on this layer, and it is the same
        # discriminator every other refusal site uses.
        and not world.tmux.has_human_client(target)
        and _payload_still_unsubmitted(world.tmux, target, engine_name, msg)
    )


def _park_queued(cfg: Config, e: CctError, target: str, ob_id: str) -> CctError:
    """A guard refused before any key: re-open the row as parked; returns the error to raise."""
    outbox.unenter(cfg, target, ob_id)
    outbox.park(cfg, target, ob_id)  # `cct outbox` says QUEUED, the word we answer with
    return _parked_error(e, target, armed=outbox.spawn_watcher(cfg, target))


def _unconfirmed_error(
    cfg: Config,
    e: CctError,
    *,
    sender: str,
    target: str,
    high: bool,
    kind: str,
    msg: str,
    typed_ts: str,
    target_state: str,
    outcome: str,
    prov: str,
    real: str = "",
) -> CctError:
    """Write the DELIVERED-UNCONFIRMED bus row; returns the rc 5 error for keystrokes in flight."""
    _bus_row(
        cfg, sender, target, orgs.project_of_cwd(cfg, os.getcwd()),
        "high" if high else "normal", kind, msg, _UNCONFIRMED,
        typed_ts, target_state, outcome, prov, None, real,
    )  # fmt: skip
    return CctError(
        f"{e} -- but keystrokes had already gone into '{target}': the message may be "
        f"delivered. DELIVERED-UNCONFIRMED: DO NOT RETRY blindly (peek: cct peek "
        f"{target} --full; resend ONCE only if it is not there)",
        EXIT_UNCONFIRMED,
    )


def send(  # noqa: C901, PLR0912, PLR0915
    cfg: Config,
    world: World,
    target: str,
    msg: str | None,
    high: bool = False,
    transport: str | None = None,
    kind: str = "send",
    attribute: bool = True,
    from_override: str = "",
    txn: str = "",
    fast: bool = False,
    on_wake: bool = False,
    worker_of: str = "",
    tree: str | None = None,
) -> int:
    """Deliver msg to a live/dormant target with the SND-02 invariant.

    kind is
    the bus record kind (send | broadcast). attribute=False suppresses the
    [from …] pane prefix (heartbeat supplies its own [heartbeat] prefix).
    tree is set by the verbs an agent types (`--_tree`, or "" to look it up): the sender's name is
    then a claim to check. None = cct itself is sending under one of its own labels.
    """
    msg = _gated_body(msg)
    worker_identity = _worker_sender(cfg, world, worker_of, from_override, on_wake, attribute)

    _refuse_misrouted_target(cfg, target, kind)
    if target == reaper.REAPER_TARGET:  # a session's KEEP reply to the polite reaper
        return _reaper_keep(cfg, world, target, msg, from_override, kind)
    names.validate_name(target, what="send target")
    _refuse_voice_to_private(cfg, target, from_override)

    mapping_mod.refuse_archived(cfg, target)
    codexid.backstop(cfg, world, target)  # CODEX-ID lazy backstop while the pane still exists
    m = world.mapping(target)
    if headless.is_headless(m):
        # CALLS: a registered pane-less identity (kind=call) has no pane to type into and
        # nothing to wake — the message is ACCEPTED into its inbox instead of falling through
        # to the revive refusal that used to lose it (sendoutcome logged only the refusal).
        return headless.receive(
            cfg, world, target, msg, kind=kind, high=high, from_override=from_override, tree=tree
        )
    # The call identity never messages a private fleet — checked BEFORE the revive below,
    # because waking a private agent is already contact. Resolves the sender only when the
    # target IS private, so the ordinary send path pays one cached set lookup.
    headless.refuse_private_target(cfg, world, target, from_override)
    if _automated_send(msg, from_override, attribute) and sandboxmodel.is_cell_agent(cfg, m):
        # A harness / reaper / heartbeat message names host paths (`~/Agent/cct`, the fleet-report
        # schema) that a sandboxed cell agent cannot reach: it would ask for them, or stall on a
        # permission dialog. Nothing is typed, nothing is woken; rc 0 so no caller retries it.
        print(
            f"cct send: skipped '{target}': a sandboxed cell agent gets no automated nudges",
            file=sys.stderr,
        )
        return 0
    live = world.has_live(target)
    if live and not m:
        _refuse_dir_mismatch(cfg, target)
    if not live:
        if on_wake:
            namehint.refuse_voice_unknown(cfg, world, "send", target, from_override)
            return _park_on_wake(
                cfg,
                world,
                target,
                m,
                msg,
                high=high,
                kind=kind,
                from_override=from_override,
                tree=tree,
            )
        if m is None:  # a mistyped, half or former name: say which (never deliver to it)
            namehint.unknown(
                cfg,
                world,
                "send",
                target,
                f"cct send: '{target}' is not live and has no mapping uuid to resume from "
                f"— refusing to guess (fork hazard).",
                from_override=from_override,
            )
        _revive_check(target, m)  # the last refusal that needs no wait: a refused send has no row

    sender, prov, pane_text, real = _sender_and_payload(
        cfg,
        world,
        target,
        msg,
        worker_identity=worker_identity,
        from_override=from_override,
        kind=kind,
        attribute=attribute,
        tree=tree,
    )

    # #99 OBX: JOURNAL BEFORE ANYTHING ELSE CAN TAKE TIME. From here the send may wait on the
    # target's spawn lock and its revive (up to 90 s: a sender killed there left no trace), on the
    # settle loop (up to send_total_timeout), on the injection lock, and on the min-gap -- the
    # bench killed ten senders at 15 s and all ten messages vanished, because the only copy of
    # each lived in a process. The row outlives this process; every verdict below closes it, and a
    # sender that dies without a verdict leaves it STRANDED for outbox.replay (next idle). The
    # --on-wake park above never reaches this line: the inbox row IS its durable copy.
    ob_id = outbox.open_row(
        cfg,
        target,
        sender=sender,
        text=msg,
        pane_text=pane_text,
        kind=kind,
        priority="high" if high else "normal",
        provenance=prov,
        party=real,
    )
    resumed = not live  # woken by us or by the rival we waited for: it is booting either way
    if resumed:
        m = _revive_for_row(
            cfg, world, target, m,
            from_override=from_override, sender=sender, msg=msg, txn=txn, ob_id=ob_id, real=real,
        )  # fmt: skip
    engine_name = (m or {}).get("engine") or "claude"
    jf = _transcript_file(cfg, m)
    # IPC: resolve the target's socket ONCE, up front. With a socket the pane is never driven (no
    # settle, paste, Enter or residue clear) and everything from `since` on is shared with the
    # keystroke path. PTY (#112 PR-3): the pen is resolved FIRST and taken first (`auto` = pty >
    # ipc > keystrokes, DESIGN.md §12); the face is VERIFIED (ours, this ident, a pid in the pane's
    # tree). A pty-mapped target whose face is not answering is judged after the settle wait and
    # then REFUSED, never typed blind.
    try:
        pty_mode, pty_ident, pty_sock, pty_roots, ipc_mode, ipc_sock = _resolve_transport(
            cfg, world, target, engine_name, m, transport, resumed=resumed
        )
    except CctError as e:
        # A REFUSAL IS A VERDICT, also this one (a required transport the pane does not have):
        # the row opened above is closed as refused, never left for the replayer to type later.
        _record_refusal(
            cfg, e, sender=sender, target=target, msg=msg, txn=txn, ob_id=ob_id, real=real
        )
        raise
    if kind in ("send", "broadcast") and attribute and not high:
        _queue_over_limit(cfg, world, target, ob_id, sender=sender, text=msg)
    # PR-1 (tmux 3.4 #4980): a pen or ipc target is judged by the receipt + transcript, so it never
    # gets a `tmux -C` client; keystroke targets get one only under CCT_SEND_CONTROL=on.
    obs = make_observer(
        cfg, world, target, "ipc" if ipc_sock else "scrape" if pty_sock else transport
    )
    # SND-21 probe death points (test/fixtures/snd21-transport-probe.md):
    # the control channel dies at a named point; delivery must complete via
    # scrape with EXACTLY-ONCE semantics.
    die_at = cfg.test_hook("CCT_TEST_CONTROL_DIE") or ""

    def _maybe_die(point: str) -> None:
        if die_at == point and isinstance(obs, ControlObserver):
            obs.chan.kill()

    verdict_given = False  # OBX: flipped by every exit that answers the caller
    ever_entered = False  # bound here so the handler below can read it; the loop re-binds it
    typed_ts, outcome, target_state = "", UNKNOWN, ""  # same: the handler's bus row reads them
    # M18: parallel senders to ONE pane land in submit order. The ticket is taken here, as late as
    # the observer exists and as early as the delivery machinery starts, and released at the first
    # injection (the engine's own queue fixes the order from there) or on any exit.
    queue = take_ticket(cfg, target)
    try:
        queue.wait()
        # REVIVE-WAIT: a JUST-RESUMED pane has no verified state, so fast mode's "inject over
        # busy/booting, VERIFIED AFTER" does not hold (the resume may be booting or auto-
        # compacting, which swallows the payload and the Enter). --high forces the skip at the call
        # sites below, so the exemption rides all the way down. BUSY-FAST: the flag and the env
        # mean the same, one predicate reads both; --high still owns the pane and never skips the
        # idle wait.
        skip_wait = (cfg.send_fast or fast) and not high
        # M18: a claude/codex target mid-turn takes the line into its own queue, so by default we
        # do not wait for the turn to end (the engine MERGES queued lines into the running turn as
        # one input, as for a human typing while it works -- not separate turns).
        # CCT_SEND_WAIT_IDLE=1 is the opt-out. A just-resumed pane still waits (REVIVE-WAIT).
        queue_busy = engine_name in ("claude", "codex") and not cfg.send_wait_idle and not resumed
        _maybe_die("before_begin")

        target_state, obs = _settle_first(
            cfg,
            world,
            target,
            engine_name,
            obs,
            jf,
            m,
            high=high,
            ipc_sock=ipc_sock,
            pty_sock=pty_sock,
            queue_busy=queue_busy,
            skip_wait=skip_wait,
            resumed=resumed,
        )
        ipc_sock, pty_sock, target_state = _await_sockets(
            cfg,
            world,
            target,
            ipc_mode=ipc_mode,
            ipc_sock=ipc_sock,
            pty_mode=pty_mode,
            pty_sock=pty_sock,
            pty_ident=pty_ident,
            pty_roots=pty_roots,
            resumed=resumed,
            target_state=target_state,
        )
        # The on-wake drain and the outbox replay ride the SAME carrier as the payload that
        # follows them, so "parked rows first" holds on every path: the pen, else the socket,
        # else None = the keystroke paste with every human-draft guard a first send has.
        carrier = _carrier_for(cfg, world, target, engine_name, pty_sock, ipc_sock)

        target_state, obs = _drain_and_replay(
            cfg,
            world,
            target,
            engine_name,
            obs,
            jf,
            m,
            ob_id=ob_id,
            carrier=carrier,
            ipc_sock=ipc_sock,
            pty_sock=pty_sock,
            target_state=target_state,
            die=_maybe_die,
        )

        _no_overtake(cfg, world, target, ob_id)  # W5: FIFO per target, bounded by the D4 cap
        if pty_sock:
            target_state = "pty"  # the carrier marks the row, as `ipc` does (DESIGN.md §9)
        receipt: dict[str, Any] | None = None  # the pen's receipt, for the bus row (§5)
        since = time.time() - 1.0  # our window: records older than the send are not ours
        rows_before = _codex_rows_before(m, obs)  # review3 #6: rows that were NOT ours
        delivered = False
        entered = False
        # SND/BRC: when we TYPED, as distinct from when this send FINISHED. Stamped at the first
        # injection and never moved by a retry, so the row answers "when did this send start
        # typing" -- the only basis on which injection SPACING can be read. `ts` is written after
        # the attempt loop and obs.close(), i.e. a COMPLETION time, so a spread between two `ts`
        # carries each send's verify duration and can be NEGATIVE.
        typed_ts = ""
        outcome = UNKNOWN
        # RC3-BUT-DELIVERED: `entered` is RESET by the terminal-removal path so the next attempt
        # may re-type, which erases the only memory that keystrokes were ever put in the pane
        # (three removals made three queue-ops behind one "NOT delivered" rc3, and an rc-gated
        # outer retry added a fourth). `ever_entered` is never reset: it answers "could this
        # payload be in flight", a different question from "may we re-type".
        ever_entered = False
        # True from a PROVEN discard (removed / popped without our text) until the next injection:
        # if the attempts run out in between the text is nowhere, which the rc 5 text must say.
        retype_owed = False
        # WAKE-SUBMIT: at most one eaten-Enter retry per send, never reset. `entered` may be
        # reset by the terminal-removal path (it means "may we re-type"); this one means "have
        # we already spent the free Enter", which must not come back.
        re_entered = False
        # transcript-less engine (F2), or one whose store the HOST cannot read (CELL-SEND: an
        # opencode cell keeps its chat in /state/opencode.db inside the container, so a uuid-bearing
        # row still resolves no file and delivery was never confirmed, only rc 5).
        best_effort = jf is None and (
            not opencodeid.can_prove(cfg, m)
            if engine_name == "opencode"
            else not (m or {}).get("uuid") or not transcripts.has_store(engine_name)
        )
        for attempt in range(1, cfg.send_max_attempts + 1):
            # ── EXACTLY-ONCE LAYER 2: top-of-loop content re-check ────────────
            # INTENTIONAL-REDUNDANCY (do not delete): covers the verify-lag race
            # where a PRIOR attempt's turn started but its record flushed only
            # AFTER that attempt's window closed — the cheapest confirmation,
            # taken before any pane read. Content, not a count (#15).
            if entered and jf and transcripts.payload_ran(jf, pane_text, since):
                delivered = True
                break
            # ── EXACTLY-ONCE LAYER 3: the ENTER-AT-MOST-ONCE gate ─────────────
            # Type on the FIRST attempt only — an Entered payload is in the
            # engine's queue and unrecallable, so later attempts are VERIFY-ONLY
            # (the xN duplication class, live 2026-07-30). THE ONE EXCEPTION
            # (#15): a PROVEN-TERMINAL removal means the queued copy is gone and
            # will never run, so exactly one turn still requires re-typing.
            if _may_inject(entered):
                injected = _inject_payload(
                    cfg,
                    world,
                    target,
                    engine_name,
                    pane_text,
                    ob_id=ob_id,
                    ipc_sock=ipc_sock,
                    pty_sock=pty_sock,
                    die=_maybe_die,
                )
                receipt = injected if pty_sock else receipt
                entered = ever_entered = True
                retype_owed = False
                queue.release()
                if not typed_ts:
                    typed_ts = stamp()  # FIRST injection only; a retry must not move it
                _maybe_die("after_enter_before_confirm")

            # EXACTLY-ONCE LAYER 4: verify-then-retry. INTENTIONAL-REDUNDANCY (do not delete): the
            # outcome check that gates success. Retries are VERIFY-ONLY once Enter has fired; a
            # control-channel death mid-verify re-runs on scrape (read-only), so a transport switch
            # never doubles a delivery.
            def _verify(o: Any, jf: str | None = jf) -> tuple[str, str | None]:
                return _verify_turn(
                    cfg,
                    world,
                    target,
                    o,
                    jf,
                    pane_text,
                    since,
                    m,
                    best_effort,
                    ipc=bool(ipc_sock),
                    rows_before=rows_before,
                )

            (outcome, jf), obs = _retry_on_scrape(cfg, world, target, obs, _verify)
            if outcome == CONFIRMED:
                delivered = True
                # SND-25: our own payload can survive in the box after a CONFIRMED delivery and
                # then masquerade as a human draft, locking the pane out of every later send.
                # NOTE WHAT IS PASSED: `pane_text` here is the ATTRIBUTED PAYLOAD (assigned from
                # `_pane_attribution` at the top of this function), NOT a pane capture, despite
                # the name -- `obs.pane_text()` is the capture. Handing the capture in instead
                # would compare the box against itself, match, and clear a real human draft.
                if not ipc_sock and not pty_sock:  # IPC put nothing in the box; the pen owns it
                    _clear_own_residue(
                        world.tmux, target, engine_name, pane_text, attributed=attribute
                    )
                break
            if receipt and receipt.get("draft_restored") is False:
                break  # recovery owns the held stream; no Enter or resend may interleave
            if outcome == QUEUED:
                # BUSY-FAST: the target's own queue record is the verdict, so the remaining
                # attempts would only re-read it. They also must not TOUCH the pane: the
                # placeholder is the engine's, and C-u'ing it is the one thing this path has
                # always refused (the queued-pending refusal exists for exactly that).
                break
            if outcome == HELD:
                break  # #129: held by the target's harness -- nothing to wait for or retype
            if outcome == POPPED:
                # M19c: a human pressing Up in the pane moved the queue into THEIR input box
                # (popAll). If our text is sitting there it must not be re-typed (the human may
                # submit it: a duplicate) -- it is reported, rc 5 and journaled. If it is not in
                # the box nothing holds it, so it is treated like a removal and re-sent.
                if _popped_text_may_be_in_box(world.tmux, target, engine_name, msg):
                    break
                print(
                    f"cct send: '{target}' popped the queued message (popAll) and it is not in "
                    f"the input box — re-sending (nothing ran, so this cannot duplicate)",
                    file=sys.stderr,
                )
                entered = False  # falls through to the loop's own pause, then types again
                retype_owed = True
            # EXACTLY-ONCE LAYER 5: THE ENTER THAT WAS EATEN. WAKE-BY-SEND (measured twice on a
            # dormant session): the Enter is swallowed while the engine paints its resume screen,
            # the payload SITS ON THE INPUT LINE and the sender gets rc 5 DO-NOT-RETRY until a
            # human presses Enter. Pressing Enter again is the one retry that cannot duplicate, and
            # the licence is positive: our own text is still rendered in the box, so it has neither
            # run nor queued. ONCE per send, and never on QUEUED (the target's own record proves
            # the engine holds it).
            if _enter_was_eaten(
                world,
                target,
                engine_name,
                msg,
                entered=entered,
                ipc_sock=ipc_sock,
                re_entered=re_entered,
                outcome=outcome,
            ):
                re_entered = True
                with throttle(cfg, target=target):
                    world.tmux.send_enter(target)
                continue  # verify-only from here: layer 3 still forbids re-typing
            if outcome == REMOVED and jf and _remove_is_terminal(jf, pane_text, since):
                # The target DISCARDED our text — it will never run, so nothing
                # can double: re-type it. Measured live, removals outnumber
                # dequeues nearly 2:1, and the old advice ("queued, do not
                # retry") was simply wrong for that subset.
                print(
                    f"cct send: '{target}' discarded the queued message — re-sending "
                    f"(nothing ran, so this cannot duplicate)",
                    file=sys.stderr,
                )
                entered = False
                retype_owed = True
            if attempt < cfg.send_max_attempts:
                time.sleep(min(1.0, cfg.send_verify_timeout / 2))
        if not delivered and not ever_entered:
            # NOTHING EVER REACHED THE PANE -> genuinely NOT delivered. The test is
            # `ever_entered`, not `entered`: once keystrokes have gone in even once, a copy
            # may be sitting in the target's queue and rc3 would be a LIE that instructs the
            # caller to retry — the fleet's duplicate generator. rc5 DELIVERED-UNCONFIRMED
            # is the honest code for "in flight, unproven", and its own text already says
            # verify-then-resend-ONCE.
            raise failed(
                f"cct send: could not confirm a turn started on '{target}' "
                f"after {cfg.send_max_attempts} attempts — treat as NOT "
                f"delivered (peek: cct peek {target} --full)"
            )
        verdict_given = True  # OBX: the loop ended with an outcome; closed below with it
    except CctError as e:
        if getattr(e, "queueable", False):
            verdict_given = True  # the row stays IN FLIGHT: stranded the moment we exit
            # A guard refused BEFORE any key (the stash proved nothing was typed): the row is
            # `open` again, not `entered` (an entered row with no transcript is never re-typed,
            # and one with a transcript waits out a verify window for text that never was).
            raise _park_queued(cfg, e, target, ob_id) from e
        if (ever_entered or getattr(e, "maybe_typed", False)) and e.exit_code == EXIT_FAILED:
            # W3 (a deadline is not a refusal): the payload may already be in the pane. rc 3
            # says "nothing delivered, retry" and the retry types it twice. rc 5 is the
            # honest word for "in flight, unproven".
            outbox.close(cfg, target, ob_id, _UNCONFIRMED, EXIT_UNCONFIRMED)
            verdict_given = True
            raise _unconfirmed_error(
                cfg,
                e,
                sender=sender,
                real=real,
                target=target,
                high=high,
                kind=kind,
                msg=msg,
                typed_ts=typed_ts,
                target_state=target_state,
                outcome=outcome,
                prov=prov,
            ) from e
        _record_refusal(
            cfg, e, sender=sender, target=target, msg=msg, txn=txn, ob_id=ob_id, real=real
        )
        verdict_given = True
        raise
    finally:
        queue.release()
        obs.close()
        if not verdict_given:
            outbox.interrupted(cfg, ob_id)
            _say_interrupted(target)

    project = orgs.project_of_cwd(cfg, os.getcwd())
    priority = "high" if high else "normal"
    if not delivered:
        return _report_undelivered(
            cfg,
            target=target,
            ob_id=ob_id,
            outcome=outcome,
            sender=sender,
            msg=msg,
            kind=kind,
            project=project,
            priority=priority,
            target_state=target_state,
            typed_ts=typed_ts,
            prov=prov,
            receipt=receipt,
            resumed=resumed,
            payload=pane_text,
            since=since,
            discarded=retype_owed,
            real=real,
        )

    return _deliver_confirmed(
        cfg,
        m=m,
        target=target,
        ob_id=ob_id,
        pane_text=pane_text,
        sender=sender,
        project=project,
        priority=priority,
        kind=kind,
        msg=msg,
        target_state=target_state,
        typed_ts=typed_ts,
        outcome=outcome,
        prov=prov,
        receipt=receipt,
        best_effort=best_effort,
        real=real,
    )


# RMT-11 shape: <session-slug>, optionally @<host label>. The tight charset IS the
# ownership guard — a malformed origin REFUSES (never sanitized, never silently
# re-labeled human): agent identity on the bus is load-bearing for telegram
# routing + fleet analytics (cross-fleet-identifier-ownership law). The SLUG half
# is validated by the ONE RES-23 choke point (names.validate_name — FLT-07c
# forbids a second regex literal); only the @host half has its own charset.
_ORIGIN_HOST_RE = re.compile(r"[A-Za-z0-9._-]+")


def relay_origin(src: str, host_label: str) -> str:
    """The RMT-11 origin one host hop propagates (`--from` on the far side).

    A voice sender ('<human> via <tag>') keeps its tag: the far side re-derives the same label
    from the tagged claim, so the tag crosses the hop as part of the claim the hop already
    authenticates by the same rules as any origin.
    """
    if " via " in src:
        base, tag = src.rsplit(" via ", 1)
        return f"{base} via {tag}" if "@" in base else f"{base}@{host_label} via {tag}"
    return src if "@" in src else f"{src}@{host_label}"


# SND-ATTR-FALLBACK: the identity of a sender that could not identify itself. It is a
# LOW-TRUST label, not a name — reserved in names.RESERVED_NAMES so no session can be
# spawned onto it and impersonate the undecidable case.
UNKNOWN_AGENT = "unknown-agent"


def _split_voice(origin: str) -> tuple[str, str]:
    """`<name>[@host] via <tag>` -> (`<name>[@host]`, tag); any other origin -> (origin, "")."""
    base, via, tag = origin.rpartition(" via ")
    return (base.strip(), tag) if via and VOICE_VIA_RE.fullmatch(tag) else (origin, "")


def _origin_slug_ok(cfg: Config, slug: str, voice: str) -> bool:
    if voice:
        # THE ONE ALLOWANCE the tag buys: the slug may be the human's DISPLAY name
        # (CCT_HUMAN_NAME, e.g. 'Sam') rather than a session slug — validate_name is
        # lowercase-only by design. The allowlist is membership in this host's set of
        # human names, which is a stricter guard, not a looser one. unknown-agent keeps
        # its own DROPPED-not-refused rule, so a tagged relay of it cannot break.
        return slug == UNKNOWN_AGENT or names_human(cfg, slug)
    try:
        names.validate_name(slug, what="send origin")  # THE RES-23 choke point
    except CctError:
        return False
    return True


def _kernel_grade(real: str) -> str:
    """The provenance of a `kernel_agent` answer: never ESTABLISHED.

    It is enough to say "not the human". A caller that stages a tmux server of its own can still
    choose WHICH agent it names, as it can with a plain `--from`.
    """
    from . import provenance as provenance_mod

    return provenance_mod.UNKNOWN if real == UNKNOWN_AGENT else provenance_mod.CLAIMED


def _outside_first(
    ladder: Callable[[Config, World, str], tuple[str, str]],
) -> Callable[..., tuple[str, str]]:
    """The rung above the ladder: an outside session's claim is settled by its token alone.

    A bad one never falls to a lower rung, least of all the human's, unless an agent is above
    (the refusal itself is at the verb's front, :func:`headless.refuse_unproven`). An explicit
    `origin` is cct's own relay.
    """

    @functools.wraps(ladder)
    def resolve(cfg: Config, world: World, origin: str = "") -> tuple[str, str]:
        from . import headless

        claimed = not origin and cfg.env.get(headless.AS_ENV)
        return (headless.sender_prov(cfg) if claimed else None) or ladder(cfg, world, origin)

    return resolve


@_outside_first
def resolved_sender_prov(cfg: Config, world: World, origin: str = "") -> tuple[str, str]:
    """``(sender, provenance)`` for the bus — the identity ladder (#46 RELAY-ATTR).

    Order (architect ruling): resolved ORIGIN (the --from value a relay
    propagates, or CCT_SEND_ORIGIN on the relay hop) -> self_session_id ->
    CCT_HUMAN -> 'human-cli'. CCT_HUMAN only ever labels a GENUINELY bare
    human CLI (no origin, no tmux). CCT_SEND_ORIGIN is deliberately NOT a
    profile key: a pinned origin would mislabel every send from that host —
    identity is per-invocation, so env/argv only.

    SND-ATTR-FALLBACK: the CCT_HUMAN rung is reached only on POSITIVE evidence of
    bareness (SELF_BARE). A self-identification that merely FAILED yields
    UNKNOWN_AGENT. The old ladder could not tell those apart and let an agent stamp
    as the literal human — locally a mislabel, and across a host boundary something
    worse, since this same value becomes the RMT-11 origin and origin is rung 1 on
    arrival: a guess laundered into an authoritative, propagating claim.
    """
    from . import provenance as provenance_mod

    o = (origin or cfg.env.get("CCT_SEND_ORIGIN") or "").strip()
    # P1 voice: an origin may end in ' via <tag>' — the tag a VERIFIED human-voice front end
    # (`cct mcp --profile voice`) carried across a host hop. The tag is validated here, on the
    # receiving side, and only ever names the human.
    o, voice = _split_voice(o)
    if o:
        slug, _at, host = o.partition("@")
        ok = not _at or bool(_ORIGIN_HOST_RE.fullmatch(host))
        if not ok or not _origin_slug_ok(cfg, slug, voice):
            raise usage(
                f"cct: invalid send origin '{o + (f' via {voice}' if voice else '')}' — expected "
                f"<session>[@host] (slug charset; refusing to write an unverifiable bus identity)"
            )
        # AN UNKNOWN-AGENT ORIGIN IS NOT A CLAIM. Leg 2 labels a socket-identified unknown sender
        # `unknown-agent@<host>`, which is a syntactically valid origin: cmd_send's relay would
        # pass it through and the far side would grade it CLAIMED/BRIDGED (a guess laundered into
        # an authoritative claim). Applied to the VALIDATED slug, after the choke point: on the raw
        # spelling `unknown-agent\n@<human>` evaded it. DROPPED, not refused for a well-formed label
        # (a refusal would be a delivery outage across every relay hop): derivation then runs on
        # the far side's own facts, lands UNKNOWN again and the sentinel fires there too.
        if slug == UNKNOWN_AGENT:
            # The voice tag licensed the CLAIM; with the claim dropped it would be a bare
            # env-style assertion this side never verified, so it drops with it.
            o = ""
            voice = ""
    # THE ORDER DEFECT THIS FIXES: the claim used to `return o` RIGHT HERE, so it did not merely
    # outrank the derived identity, it SHORT-CIRCUITED it -- self_session_id was never reached and
    # no comparison was possible. Derivation now runs even when a claim is present, which is what
    # lets a claim be compared against something it must survive.
    sig = provenance_mod.gather(cfg, world, o)
    if sig.ancestry_name and claims_human(cfg, o):
        # AN AGENT NEVER SPEAKS AS THE HUMAN. Nothing sends the human's words from inside an
        # agent's process tree: the dash, an ssh hop and the voice front end have no agent above
        # them. The agent keeps its OWN name (no refusal: the message is still worth having).
        o = voice = ""
    elif claims_human(cfg, o) and (real := provenance_mod.kernel_agent(cfg)):
        return real, _kernel_grade(real)
    elif (
        not origin
        and o
        and sig.ancestry_name
        and o != sig.ancestry_name
        and not provenance_mod.env_claim_stands(cfg, o)
    ):
        o = ""  # an inherited name the process tree contradicts (stale after `cct rename`)
    name, prov = provenance_mod.decide(sig, o)
    if voice:
        # The tag re-attaches to the RESOLVED identity, dropping the @host relay suffix: agents
        # and the bus read 'from <human> via <front end>', the shape the human's own devices
        # already established on the dash. It only ever names the human: `_origin_slug_ok` refused
        # any other tagged claim, and the tag fell with a claim the process tree overruled.
        name = f"{name.partition('@')[0]} via {voice}"
    if name:
        return name, prov
    if (via := voice_via_ok(cfg)) and not sig.ancestry_name:
        # P1 voice, the LOCAL rung: a VERIFIED voice MCP server's verb children carry the
        # marker + token pair in their env (only that server sets the pair, and only after its
        # startup gate checked the token against the secret). An ancestry name outranks the
        # marker — a voice server is never an agent's ancestor, so a pane-resolved identity with
        # the marker in reach is a wire crossing that must not relabel a session.
        return voice_label(cfg, via), provenance_mod.CLAIMED
    if (
        sig.ancestry_verdict == SELF_BARE
        and has_controlling_tty()
        and not agent_runtime_env(cfg.env)
    ):
        # SND-ORIGIN: SELF_BARE alone is NOT evidence of a human: it is equally the signature of an
        # agent-launched DETACHED helper (watcher, retry loop), REPARENTED. 22 rows read as human
        # that way. So two more pieces of positive evidence are required: a controlling terminal,
        # and no agent-runtime marker in the environment. The condition is REPARENTING PLUS THE
        # LOSS OF TMUX, not setsid or nohup (an earlier rung reads TMUX from the env and neither
        # clears it). setsid(1) forks only when it is already a process-group leader, which the
        # invoking shell's JOB CONTROL decides (`set -m`: forks, reparented; `set +m`: no fork, the
        # walk reaches the pane). Never reason from the command name: check the child's ppid.
        # (test_snd_11 scans cct/*.py for shell-exec patterns without stripping comments, so no
        # literal wrapper spelling here.) No "controlling tty that is NOT a tmux pty" condition: a
        # human in their OWN tmux window is a legitimate CCT_HUMAN and rung 2 already claims every
        # cct-managed pane. CCT_HUMAN is earned here, not defaulted ('human-cli' on a host without
        # it). CLAIMED, not ESTABLISHED (architect): on-host human identity is convention, same uid
        # as every agent.
        if real := provenance_mod.kernel_agent(cfg):
            return real, _kernel_grade(real)
        return human_cli(cfg), provenance_mod.CLAIMED
    # UNDECIDABLE. Never CCT_HUMAN: an agent that cannot identify itself is not the human.
    # Routable-but-honest beats true-but-silent (a refusal would be an unbounded messaging outage;
    # a low-trust label lets bus consumers special-case it). LEG 2: carry the FORENSICS the host
    # already has. Provenance stays UNKNOWN and no claim is trusted, but when this invocation has
    # an sshd ancestor whose peer matches exactly one registered host, say which box it came from
    # (the peer address is kernel state, so the sender cannot move it; a multi-match stays bare,
    # see provenance.peer_host).
    peer = provenance_mod.peer_host(cfg)
    return (f"{UNKNOWN_AGENT}@{peer}" if peer else UNKNOWN_AGENT), provenance_mod.UNKNOWN


def resolved_sender(cfg: Config, world: World, origin: str = "") -> str:
    """The sender alone, for callers that do not record provenance.

    ONE implementation with a narrowing adapter, not two ladders: every identity decision stays in
    `resolved_sender_prov`, so the name a caller logs and the provenance a row carries can never
    be computed by different rules.
    """
    return resolved_sender_prov(cfg, world, origin)[0]


# ── dm: human channels (SND-18; HUM section extends) ────────────────────────
def send_human(
    cfg: Config,
    world: World,
    msg: str,
    *,
    high: bool = False,
    fyi: bool = False,
    origin: str = "",
) -> int:
    """SHV-2 (#44 human-send canon): channel-less human delivery, the canonical verb.

    to='human' is the blocking/decision DM feed (the old human-label semantics); --fyi routes
    to='projects' (the FYI feed). Either way the row is mirrored as a typed inbox item (#61).
    The forward contract has NO channel positional — the CLI window-maps legacy positionals
    onto these two labels during the deprecation ramp.
    """
    return _human_deliver(cfg, world, "projects" if fyi else "human", msg, high=high, origin=origin)


def human_channels(cfg: Config) -> set[str]:
    """Every label that means "a human feed": CCT_CHANNELS plus the canonical two.

    ONE membership test for both doors — the CLI's convenience refusal and the
    load-bearing gate in send(). 'human'/'projects' are canonical even where a
    host's CCT_CHANNELS omits them (a relay hop emits them), so a narrower test
    would leave open exactly the gap the refusal exists to close.
    """
    return set(cfg.channels) | {"human", "projects"}


def dm(cfg: Config, world: World, channel: str, msg: str, high: bool = False) -> int:
    """Legacy channel-validated delivery (the internal SND-18 fall-through)."""
    if channel not in cfg.channels:
        raise usage(f"cct dm: unknown channel '{channel}' — valid: {', '.join(cfg.channels)}")
    return _human_deliver(cfg, world, channel, msg, high=high)


def _human_deliver(
    cfg: Config,
    world: World,
    channel: str,
    msg: str,
    high: bool = False,
    origin: str = "",
) -> int:
    """Log a human-feed message as a bus row AND as a typed inbox item (#61)."""
    if not msg or not msg.strip():
        raise usage("cct dm: empty message")
    # #46 RELAY-ATTR: the same identity ladder as send; a relay-hop dm (CCT_SEND_ORIGIN or
    # `--from`) attributes to the origin, never to the relay host's CCT_HUMAN. WIRED rather than
    # refused (unlike --on-wake/--_no-attribution/--fast) because it MEANS something here: both
    # spellings of one intent must agree.
    sender, prov = resolved_sender_prov(cfg, world, origin)
    # SND-SENTINEL site 3 of 3. The human feed is the one surface the human reads directly, so an
    # unidentified sender posting to it is the case the unit was asked for. `kind` is the literal
    # "dm" the row carries, never alerts.ALERT_KIND, so this site is not self-guarding -- it does
    # not need to be, because an alert DM goes out as a SEND to an agent target, not to a channel.
    alerts.note_unknown_sender(
        cfg, world, target=channel, text=msg, sender=sender, provenance=prov, kind="dm"
    )
    real = _claimant(cfg, world, sender, prov, origin, "")  # the card answers to the real poster
    claimed = sender if real else ""
    sender, prov = _row_sender(cfg, sender, prov, real)
    log_message(
        cfg,
        sender,
        channel,
        orgs.project_of_cwd(cfg, os.getcwd()),
        "high" if high else "normal",
        "dm",
        msg,
        party=real,
        provenance=prov,
    )
    # #61: the ONE human channel is the dash Inbox. A human-feed row becomes a typed `fyi` item
    # under the resolved sender (identity already decided above; the item does not re-climb the
    # ladder). The notify hook (CCT_NOTIFY_CMD) and the relay (CCT_DM_RELAY) are gone with it.
    from . import items

    rec = items.post(
        cfg, world, "fyi", msg,
        sender=real or sender, claimed=claimed, high=high, clip=True,
    )  # fmt: skip
    print(f"cct: inbox item {rec['id']} posted", file=sys.stderr)
    print(f"cct: dm logged to '{channel}'", file=sys.stderr)
    return 0
