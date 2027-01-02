"""Verified PTY draft transactions. The face owns the hold, cache and completion.

Screen text alone cannot recover hidden paste chips, history or arbitrary editing.
Only an exact UTF-8 tracker/screen match permits clearing. Failures retain the
private cache and hold; `draft --restore` retries restoration without sending.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import math
import os
import re
import sys
import time
from typing import Any

from . import boxstuck, engines
from .errors import CctError
from .jsonio import read_json, write_json_atomic
from .throttle import defer_unlocked
from .tmuxctl import Tmux, pane_target

# cct-26: terminal MOUSE reports (SGR 1006 and legacy X10) are never keystrokes. A hold
# that kept them grew ~5 KB while kitty streamed motion reports and froze the pane.
_MOUSE = re.compile(rb"\x1b\[<\d+;\d+;\d+[Mm]|\x1b\[M[\x00-\xff]{3}")
_MOUSE_PARTIAL = re.compile(rb"\x1b(?:\[(?:<[\d;]*|M[\x00-\xff]{0,2})?)?\Z")


TMUX_BACKOFF = 3.0
CLEAR_RETRY = 0.5  # cct-38: a screen-captured draft is re-cleared this often until it is gone
CLEAR_TRIES = 12  # seconds a failed/hung tmux read is not retried inside the face loop


def split_mouse(data: bytes) -> tuple[bytes, bytes]:
    """(keystrokes, carry): mouse reports removed; an unfinished report tail is carried."""
    data = _MOUSE.sub(b"", data)
    m = _MOUSE_PARTIAL.search(data)
    if m:
        return data[: m.start()], data[m.start() :]
    return data, b""


_ENTER = re.compile(rb"[\r\n]")


def safe_replay(held: bytes) -> tuple[bytes, bytes]:
    """(replay, dropped): held keystrokes are replayed up to, never including, an Enter.

    cct-28: one Enter used to discard EVERYTHING typed during the hold, so a failed send ate
    a whole sentence because it ended in Enter. What was typed before the first Enter is
    ordinary text and goes back to the box; the Enter and whatever followed it stay out (the
    box may hold an unsubmitted message, and an auto-pressed Enter would submit it).
    """
    m = _ENTER.search(held)
    if m is None:
        return held, b""
    return held[: m.start()], held[m.start() :]


def screen(tmux: Any, name: str, engine: str) -> str | None:
    """The same visible-pane/cursor/dim sensor used by `cct draft` and send."""
    pane = tmux.capture_pane(name)
    empty = engines.input_is_empty(engine, pane, tmux.cursor(name), tmux.capture_pane_esc(name))
    if empty is True:
        return ""
    if empty is None:
        return None
    return engines.input_line_text(engine, pane)


def same_text(screen_text: str | None, typed: str) -> bool:
    """The rendered input line vs the exact bytes: equal up to LAYOUT whitespace.

    The screen reader squashes runs of spaces and joins wrapped rows with one space (a long
    token the TUI wraps mid-word gains one), so a long or double-spaced draft never matched the
    tracker byte-for-byte and every send over it was refused. The bytes stay the truth for the
    restore; the screen only has to show the same characters.
    """
    if screen_text is None:
        return False
    return "".join(screen_text.split()) == "".join(typed.split())


def empty_authoritative(
    text: str | None, probe: dict[str, Any], *, quiet: float = 0.0, stale: float = 0.0
) -> bool:
    """A proven empty prompt supersedes stale counts, never an unfinished protocol.

    One exception, measured live (nova report 2026-12-03): a paste/escape the tracker never saw
    finish (`human_incomplete`) keeps a ghost "draft" for ever over a box that IS empty, and
    that refused every send to the pane. With `stale` set, an empty screen supersedes it too once
    the human has typed nothing for `quiet >= stale` seconds (a paste in progress paints the box
    at once, so an empty box that long is not one).
    """
    if text != "":
        return False
    return not probe.get("human_incomplete") or (stale > 0 and quiet >= stale)


def diagnostic(probe: dict[str, Any]) -> str:
    """Which buffer holds something, as byte counts and flags: NEVER what a human typed.

    This text leaves the pane (the bus, errors.jsonl, the next sender's stderr), and a draft can
    be anything, a pasted token included. So no bytes, hex, prefix or hash of a buffer goes in;
    the bytes stay on the face's private socket and in the 0600 draft cache.
    """
    return (
        f"pty compose: {probe.get('human_pending', '?')} byte(s), "
        f"exact={bool(probe.get('human_exact'))}, "
        f"protocol: {len(str(probe.get('human_protocol_hex', ''))) // 2} byte(s), "
        f"screen: {len(str(probe.get('screen_hex', ''))) // 2} byte(s); "
        f"pty stash: {probe.get('draft_bytes', 0)} byte(s); "
        f"pty hold: {probe.get('held_bytes', 0)} byte(s)"
    )


def _draft_idle(cfg: Any) -> float:
    """Seconds a human's exact draft must sit untouched before a send goes AROUND an unreadable box.

    CCT_PTY_DRAFT_IDLE; default 600 (10 min). A bad value falls back to the default.
    """
    try:
        return max(0.0, float(cfg.env.get("CCT_PTY_DRAFT_IDLE", "600")))
    except ValueError:
        return 600.0


def _stale_quiet(cfg: Any) -> float:
    """Seconds of human silence after which an empty box outranks an unfinished tracker (0 = never).

    CCT_PTY_STALE_QUIET; default 3. A bad value disables the rule (the pre-fix behaviour).
    """
    try:
        return max(0.0, float(cfg.env.get("CCT_PTY_STALE_QUIET", "3")))
    except ValueError:
        return 0.0


def _new_park_path(path: str) -> str:
    """A parked name nothing holds yet, reserved 0600: an earlier stash is never overwritten."""
    base = f"{path}.parked-{int(time.time())}"
    dest, n = base, 1
    while not _reserve(dest):
        n += 1
        dest = f"{base}-{n}"
    return dest


def _reserve(path: str) -> bool:
    """Create `path` empty and 0600; False when something holds the name already."""
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return False
    return True


def _drop_reserved(path: str) -> None:
    """Remove a name just reserved and never written: it held nothing, so no history goes."""
    with contextlib.suppress(OSError):
        if not os.path.getsize(path):
            os.unlink(path)


def _write_private(path: str, obj: dict[str, Any]) -> None:
    """A draft record on disk is 0600 whatever the umask says."""
    write_json_atomic(path, obj)
    os.chmod(path, 0o600)


def _park_order(path: str) -> tuple[int, int]:
    """(seconds, counter) out of a parked name."""
    seconds, _, n = path.rpartition(".parked-")[2].partition("-")
    return int(seconds), int(n or 1)


def parked_stashes(path: str) -> list[str]:
    """The set-aside stashes of the cache at `path`, newest first.

    Ones already taken back are not listed.
    """
    folder, head = os.path.dirname(path), os.path.basename(path) + ".parked-"
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    found = [
        os.path.join(folder, n)
        for n in names
        if n.startswith(head) and re.fullmatch(r"\d+(-\d+)?", n[len(head) :])
    ]
    return sorted((p for p in found if _holds_bytes(p)), key=_park_order, reverse=True)


def _holds_bytes(path: str) -> bool:
    """False for an empty name, a dangling link, or a file gone since the listing."""
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


class Stash:
    """One face-owned transaction; all engine writes still go through its bounded lane."""

    def __init__(self, face: Any) -> None:
        """Bind the face and reload an unfinished private cache, without replaying it."""
        self.face = face
        self.path = os.path.join(face.cfg.pty_dir, face.args.ident + ".draft.json")
        self.saved = read_json(self.path) or {}
        self.carry = b""
        # cct-28: a cache reloaded by a NEW face process has no transaction behind it (the
        # face that ran it is gone), so a hold it still claims is released on the first tick,
        # not after another full cap of a dead keyboard.
        self.hold_until = time.monotonic()
        if self.saved and self.saved.get("launch") != face.args.launch:
            # cct-26: a cache from another launch must never re-arm a hold. Park it.
            dest = _new_park_path(self.path)
            try:
                os.replace(self.path, dest)
            except OSError:
                _drop_reserved(dest)
                raise
            self.saved = {}
        self.conn: Any = None
        self.message = ""
        self.receipt: dict[str, Any] | None = None
        self.mark = 0
        self.deadline = 0.0
        self.output = False
        self.empty_seen = False
        # cct-36 (audit j): this runs INSIDE the face's only loop, so a hung tmux server must
        # not hold the pump (and with it the hold cap) for the 30 s subprocess default.
        cfg = face.cfg
        self.tmux = Tmux(dataclasses.replace(cfg, tmux_timeout=min(cfg.tmux_timeout or 1.0, 1.0)))
        self.tmux_down_until = 0.0

    @property
    def active(self) -> bool:
        """Whether an unfinished draft cache exists (recovery information)."""
        return bool(self.saved)

    @property
    def holding(self) -> bool:
        """Whether human input is held RIGHT NOW (a released failed cache is not a hold)."""
        return bool(self.saved) and not self.saved.get("released")

    def notify(self, text: str) -> None:
        """One visible line for the human (tmux status message); never fatal."""
        with contextlib.suppress(CctError, OSError):
            to = pane_target(str(self.saved.get("name") or ""))
            self.tmux.run("display-message", "-t", to, text)

    def persist(self, phase: str) -> None:
        """Fsync the saved draft and held keys before changing the engine."""
        self.saved["phase"] = phase
        _write_private(self.path, self.saved)

    def hold(self, lane: Any, data: bytes) -> None:
        """Intercept bytes BEFORE the next pump write; persist, then remove from lane."""
        if not self.holding:
            self.face.tracker.feed(data)
            return
        del lane.buf[-len(data) :]
        kept, self.carry = split_mouse(self.carry + data)
        if not kept:
            return  # mouse reports: dropped, never held and never counted toward the hwm
        held = bytes.fromhex(self.saved.get("held", "")) + kept
        self.saved["held"] = held.hex()
        self.persist(self.saved["phase"])
        lane.paused = len(held) >= lane.hwm

    def info(self) -> dict[str, Any]:
        """Read-only recovery information for probe and refusal diagnostics."""
        if not self.active:
            return {}
        return {
            "draft_cache": self.path,
            "draft_phase": self.saved["phase"],
            "draft_bytes": len(self.saved.get("draft", "")) // 2,
            "held_bytes": len(self.saved.get("held", "")) // 2,
            "draft_hex": self.saved.get("draft", "")[:64],
            "held_hex": self.saved.get("held", "")[:64],
        }

    def start(  # noqa: PLR0911 one refusal per reason, flat on purpose
        self, conn: Any, req: dict[str, Any], *, restore: bool = False
    ) -> bool:
        """Acquire the input hold, or refuse before changing the engine."""
        f, lane = self.face, self.face.to_engine
        if self.conn is not None or f.inject is not None or lane.buf:
            return self.refuse(conn, "input-busy")
        if restore:
            if not self.active:
                why = self._take_back()
                if why:
                    return self.refuse(conn, why)
            if not self.active or self.saved.get("launch") != f.args.launch:
                return self.refuse(conn, "no matching draft cache")
            if self.saved.get("failure_phase", self.saved["phase"]) in ("releasing", "restoring"):
                return self.refuse(conn, "interrupted write; inspect cached bytes before recovery")
        else:
            kind = self._form_open(str(req.get("engine") or "claude"))
            if kind:  # a question is open: nothing is typed, parked over, or delivered into it
                self.face.record_draft("draft-form", f"send held: a '{kind}' form is open")
                return self.refuse(conn, "form-open:" + kind)
            why = self._park_stale() if self.active else ""
            if why:
                return self.refuse(conn, why)
            if not isinstance(req.get("text"), str) or not req["text"]:
                return self.refuse(conn, "no-text")
            self.saved = {
                "launch": f.args.launch,
                "name": f.session,
                "engine": str(req.get("engine") or "claude"),
                "draft": f.tracker.raw.hex(),
                "held": "",
            }
            self.persist("capture")
        self.conn = conn
        conn.setblocking(False)
        self.message = "" if restore else req["text"]
        self.receipt = None
        self.empty_seen = False
        self.screen_seen: str | None = None
        self.screen_mode = False
        self.blind = False  # the box is unreadable: the exact tracker bytes are the only truth
        self.clear_tries = 0
        self.clear_at = 0.0
        cap = self.face.cfg.pty_hold_max
        self.deadline = time.monotonic() + cap
        self.hold_until = time.monotonic() + cap
        self.carry = b""
        self.saved.pop("released", None)
        if restore:
            self.persist("recover")
        self.notify(f"cct: your keyboard is held while a message is sent (max {cap:g}s)")
        return True

    def _form_open(self, engine: str) -> str:
        """The open form's kind, '' when none. Unsure (tmux unreadable) counts as open: hold."""
        try:
            pane = self.tmux.capture_pane(self.face.session)
        except CctError:
            return "unreadable"
        return engines.form_open(engine, pane)

    def _park_stale(self) -> str:
        """Set the old stash aside so it blocks no send; '' when done, else why it still stands.

        Nothing is deleted. A stash with nothing to restore, or whose file is gone (only the
        memory of it is left: nothing could ever retire that one), goes at once. One that still
        holds bytes goes CCT_PTY_STASH_STALE (60 s) after its failure; `draft` names it and
        `draft --restore` takes it back. A transaction that is running or holding is never touched.
        """
        if self.conn is not None or self.holding:
            return "input-busy"
        sizes = [len(self.saved.get(k, "")) // 2 for k in ("draft", "held", "dropped")]
        try:
            os.stat(self.path)
            missing = False
        except FileNotFoundError:
            missing = True
        except OSError as e:
            return f"draft recovery pending: cache cannot be read ({e.strerror})"
        dest = ""
        try:
            if not missing and any(sizes):
                failed = self.saved.get("failed_at")
                # none yet, or ahead of a clock that was set back: the clock starts now
                if not isinstance(failed, (int, float)) or failed > time.time():
                    failed = self.saved["failed_at"] = time.time()
                    self.persist(self.saved["phase"])
                if time.time() - failed < self._stale_after():
                    return "draft recovery pending"
            dest = _new_park_path(self.path)
            if missing:  # written first, forgotten after
                _write_private(dest, self.saved)
            else:
                os.chmod(self.path, 0o600)
                os.replace(self.path, dest)
        except OSError as e:
            if dest:
                _drop_reserved(dest)
            return f"draft recovery pending: cache cannot be set aside ({e.strerror})"
        self.saved = {}
        self.face.record_draft(
            "draft-park",
            f"stale stash parked: bytes={sizes[0]} held={sizes[1]} dropped={sizes[2]} "
            f"file={'missing' if missing else 'present'}",
        )
        return ""

    def _stale_after(self) -> float:
        """CCT_PTY_STASH_STALE; default 60, and a bad value is the default (never "for ever")."""
        try:
            after = float(self.face.cfg.env.get("CCT_PTY_STASH_STALE", "60"))
        except ValueError:
            return 60.0
        return max(0.0, after) if math.isfinite(after) else 60.0

    def _take_back(self) -> str:
        """Make the newest set-aside draft of THIS launch the active stash again, for --restore.

        '' when there is none or it was taken, else why it may not be. The parked file is kept.
        """
        for path in parked_stashes(self.path):
            rec = read_json(path)
            if not isinstance(rec, dict) or rec.get("launch") != self.face.args.launch:
                continue
            if not rec.get("draft"):
                continue
            if rec.get("failure_phase", rec.get("phase")) in ("releasing", "restoring"):
                return "interrupted write; inspect cached bytes before recovery"
            try:
                _write_private(self.path, rec)
                os.replace(path, path + ".taken")
            except OSError as e:
                return f"set-aside draft cannot be taken back ({e.strerror})"
            self.saved = rec
            return ""
        return ""

    def refuse(self, conn: Any, reason: str) -> bool:
        """Return an explicit pre-injection refusal."""
        from .ptyhost import _send_json

        _send_json(
            conn, {"ok": False, "reason": reason, **self.face.tracker.snapshot(), **self.info()}
        )
        return False

    def audit(self, action: str, verified: bool) -> None:
        """Log counts and verification without logging the draft content."""
        self.face.record_draft(
            "draft-" + action,
            f"draft {action}: bytes={len(self.saved['draft']) // 2} "
            f"held={len(self.saved['held']) // 2} verified={'yes' if verified else 'no'}",
        )

    def finish(self, error: str = "", *, answered: bool = False) -> None:
        """Answer the client; preserve cached bytes and the hold on failure."""
        from .ptyhost import _send_json

        rep = self.receipt or {
            "ok": not bool(error) or bool(self.saved.get("entered")),
            "reason": error,
        }
        if error:
            self.saved["error"] = error
            self.saved["failure_phase"] = self.saved["phase"]
            self.face.inject = None
            self.persist("failed")
            self.audit("restore", False)
            self.abandon()
            rep = {
                **rep,
                "draft_restored": False,
                "draft_error": error,
                **self.face.tracker.snapshot(),
                **self.info(),
            }
        else:
            rep = {**rep, "draft_restored": True}
            self.face.to_engine.paused = False
            with contextlib.suppress(FileNotFoundError):  # gone already: the stash ends anyway
                os.unlink(self.path)
            self.saved = {}
        if not answered:
            _send_json(self.conn, rep)
        self.conn.close()
        self.conn = None
        if error and not any(self.saved.get(k) for k in ("draft", "held", "dropped")):
            self._park_stale()  # a failure over an empty box leaves nothing that may block

    def abandon(self) -> None:
        """Release the keyboard after a failed transaction; NEVER auto-submit held keys.

        Mouse reports were already dropped. Held keystrokes replay only when they contain no
        Enter; otherwise they are discarded into the cache (`dropped`) for `cct draft`.
        """
        held = bytes.fromhex(self.saved.get("held", "")) + self.carry
        self.carry = b""
        replay, dropped = safe_replay(held)
        lane = self.face.to_engine
        if replay:
            self.face.tracker.feed(replay)
            lane.queue(replay)
        lane.paused = False
        self.saved["held"] = ""
        if dropped:
            self.saved["dropped"] = dropped.hex()
        self.saved["released"] = True
        self.saved["failed_at"] = time.time()
        self.persist(self.saved["phase"])
        self.notify(
            "cct: keyboard released; message did not verify. Your draft is cached: "
            f"cct draft {self.saved.get('name')} --restore"
        )

    def _read(self) -> str | None:
        if time.monotonic() < self.tmux_down_until:
            return None  # a tmux that just timed out is not asked again for a few seconds
        try:
            return screen(self.tmux, self.saved["name"], self.saved["engine"])
        except CctError:
            self.tmux_down_until = time.monotonic() + TMUX_BACKOFF
            return None

    def tick(self) -> None:  # noqa: C901, PLR0912
        """Advance only after both the write barrier and the screen evidence agree."""
        if self.conn is None:
            if self.holding and time.monotonic() > self.hold_until:
                self.saved["failure_phase"] = self.saved["phase"]
                self.saved["error"] = "hold cap exceeded"
                self.abandon()  # an orphaned hold never outlives its cap
            return
        f, lane = self.face, self.face.to_engine
        phase = self.saved["phase"]
        raw = bytes.fromhex(self.saved["draft"])
        try:
            text = raw.decode("utf-8")
        except UnicodeError:
            self.finish("draft is not complete UTF-8")
            return
        if lane.broken or time.monotonic() > min(self.deadline, self.hold_until):
            self.finish(f"{phase} did not verify; draft and held input remain cached")
            return
        if lane.written < self.mark:
            return
        receipt = self.receipt
        if phase == "sending" and receipt is None:
            return  # the pen is still typing: nothing on the screen can advance this phase
        if phase == "sending" and receipt is not None and receipt.get("submitted") is False:
            # cct-28: the pen PROVED the message is still in the box and gave up. Waiting out
            # the rest of the cap changes nothing except how long the keyboard stays dead.
            self.finish("message is still in the input box as a paste chip (Enter not taken)")
            return
        current = self._read()
        if phase == "capture":
            self._capture(current, text)
        elif phase == "clearing" and current != "" and self.screen_mode:
            self._reclear(current)
        elif phase == "clearing" and (current == "" or (self.blind and current is None)):
            self.saved["entered"] = True
            self.persist("sending")
            self.output = False
            # The ordinary pen machinery supplies the usual kernel/echo receipt.
            if not f.inject_stashed(self.conn, self.message):
                # cct-36 (audit h): the pen refused AND already answered the client; a second
                # reply 10 s later (and a held keyboard meanwhile) is exactly what this stops.
                self.finish(
                    "the pen refused the message after the draft was cleared", answered=True
                )
        elif phase == "sending" and receipt is not None:
            if not receipt.get("queued") and self.output and (current == "" or self.blind):
                self._restore(raw)
        elif phase == "recover":
            self._recover(current, text, raw)
        elif phase == "restoring" and (self.blind or same_text(current, text)):
            f.tracker.restore_bytes(raw)
            self.audit("restore", True)
            self._release()
        elif phase == "releasing":
            self.finish()

    def _capture(self, current: str | None, text: str) -> None:
        f = self.face
        probe = f.tracker.snapshot()
        stale = _stale_quiet(f.cfg)
        quiet = time.time() - f.tracker.last_ts
        ghost = bool(probe["human_incomplete"])
        if empty_authoritative(current, probe, quiet=quiet, stale=stale) and (
            f.tracker.pending or not f.tracker.exact or ghost
        ):
            if not self.empty_seen:
                self.empty_seen = True
                return  # require a second fresh screen after the human-input write barrier
            self.audit("reconcile", True)
            self.saved["stale_compose"] = self.saved["draft"]
            self.saved["draft"] = ""
            self.persist("capture")
            f.tracker.reset()  # the empty screen outranks a ghost parse
            text = ""
        else:
            self.empty_seen = False
        if not f.tracker.snapshot()["human_exact"] and self._adopt_screen(current):
            return
        if current is None and self._blind_ok(probe, text, quiet):
            self.blind = True  # unreadable screen + exact bytes + idle human: go around the draft
            self.audit("stash", False)
            self.persist("clearing")
            self.mark = f.to_engine.queue(b"\x15" * f.tracker.clear_count())
            f.tracker.clear()
            return
        if (
            not f.tracker.snapshot()["human_exact"]
            or not same_text(current, text)
            or "[pasted text" in text.lower()
            or "[image #" in text.lower()
            or engines.vibe_chip_visible(text)  # vibe's collapsed-paste marker, same class
        ):
            # Nothing changed in the engine: releasing queued input is safe.
            self.audit("stash", False)
            seen = "unreadable" if current is None else "empty" if current == "" else "text"
            wait = self._idle_wait(probe, text, quiet) if current is None else ""
            f.record_draft(  # WHY it refused (no content): the nova case had an empty box
                "draft-refuse",
                f"draft refused: exact={probe['human_exact']} "
                f"incomplete={probe['human_incomplete']} pending={probe['human_pending']} "
                f"screen={seen} quiet={quiet:.0f}s",
            )
            self.receipt = {
                "ok": False,
                "reason": wait or "draft capture disagrees with screen",
                "screen_hex": (current or "").encode("utf-8").hex(),
                **f.tracker.snapshot(),
            }
            self._release()
            return
        self.audit("stash", True)
        self.persist("clearing")
        self.mark = f.to_engine.queue(b"\x15" * f.tracker.clear_count())
        f.tracker.clear()

    def _blind_ok(self, probe: dict[str, Any], text: str, quiet: float) -> bool:
        """An UNREADABLE box over an exact, complete, plain-text draft the human left alone.

        The tracker's bytes are exact (nothing it could not follow), so the screen adds nothing
        but a refusal that never ends (nova-research: parked 1.3 h). Only after the human has
        been idle CCT_PTY_DRAFT_IDLE s, never over a paste chip, never with a form open.
        """
        low = text.lower()
        return bool(
            probe["human_exact"]
            and not probe["human_incomplete"]
            and "[pasted text" not in low
            and "[image #" not in low
            and not engines.vibe_chip_visible(low)  # never blind-clear a collapsed paste
            and quiet >= _draft_idle(self.face.cfg)
            and not self._form_open(self.saved["engine"])
        )

    def _idle_wait(self, probe: dict[str, Any], text: str, quiet: float) -> str:
        """The refusal the SENDER reads when only the idle wait stands in the way, else ''."""
        need = _draft_idle(self.face.cfg)
        if probe["human_exact"] and not probe["human_incomplete"] and quiet < need:
            return (
                f"human draft held ({len(text)} chars, screen unreadable): delivers after "
                f"{need:g}s idle, idle {quiet:.0f}s"
            )
        return ""

    def _adopt_screen(self, current: str | None) -> bool:
        """cct-38: an arrow-edited draft is captured from the STABLE screen, not the tracker.

        The tracker lost the cursor, so its bytes are not the box; the rendered input line is.
        Trusted only while the human is not mid-sequence, the line is readable, shows no
        chip/placeholder, and two consecutive reads agree. True = handled this tick (waiting
        for the second read, or the clear has started); False = not trustworthy, refuse.
        """
        f = self.face
        low = (current or "").lower()
        if (
            not current
            or f.tracker.snapshot()["human_incomplete"]
            or "[pasted text" in low
            or "[image #" in low
            or engines.vibe_chip_visible(low)  # a marker is not the draft's content either
            or low == engines.QUEUE_PLACEHOLDER
        ):
            return False
        if self.screen_seen != current:
            self.screen_seen = current
            return True  # a second identical read of the box is required before trusting it
        self.audit("screen", True)
        self.saved["back"] = self._cursor_back(current)
        self.saved["tracker_draft"] = self.saved["draft"]
        self.saved["draft"] = current.encode("utf-8").hex()
        self.screen_mode = True
        self.persist("clearing")
        # End first: C-u only kills to the START of the line, and the cursor may be mid-line.
        self.mark = f.to_engine.queue(b"\x05\x15")
        self.clear_at = time.monotonic()
        f.tracker.clear()
        return True

    def _cursor_back(self, text: str) -> int:
        """Characters right of the human's cursor (so the restore can put it back), else 0."""
        try:
            return engines.input_cursor_back(
                self.saved["engine"],
                self.tmux.capture_pane(self.saved["name"]),
                self.tmux.cursor(self.saved["name"]),
                text,
            )
        except CctError:
            return 0

    def _reclear(self, current: str | None) -> None:
        """Keep killing lines while the screen still shows the draft (rows are not countable)."""
        now = time.monotonic()
        if current is None or now - self.clear_at < CLEAR_RETRY or self.clear_tries >= CLEAR_TRIES:
            return
        self.clear_tries += 1
        self.clear_at = now
        self.mark = self.face.to_engine.queue(b"\x15")

    def _recover(self, current: str | None, text: str, raw: bytes) -> None:
        if current == text:
            self.audit("restore", True)
            self._release()
        elif current == "":
            self._restore(raw)
        else:
            self.finish("recovery screen is neither empty nor the saved draft; nothing typed")

    def _restore(self, raw: bytes) -> None:
        # Verified screen text contains no terminal controls. Retype its bytes directly:
        # bracketed paste can collapse the restored draft into an unverifiable paste chip.
        self.persist("restoring")
        self.mark = self.face.to_engine.queue(raw) if raw else self.face.to_engine.written
        self.deadline = time.monotonic() + self.face.cfg.pty_hold_max

    def _release(self) -> None:
        held = bytes.fromhex(self.saved["held"])
        # cct-36 (audit g): from here the held keys live in the lane buffer. Leaving them in the
        # cache let a failure in this phase replay them a SECOND time (abandon reads the cache).
        self.saved["held"] = ""
        # cct-38 follow-up: the cursor goes back where the human left it (Left x N) BEFORE their
        # held keys, which belong at that position.
        held = b"\x1b[D" * int(self.saved.pop("back", 0) or 0) + held
        self.persist("releasing")
        self.face.tracker.feed(held)
        self.mark = self.face.to_engine.queue(held)
        self.face.to_engine.paused = True


def send_stashed(world: Any, name: str, sock: str, text: str) -> dict[str, Any]:
    """The send carrier: an explicit refusal is rc3; a lost reply is uncertain, rc5."""
    from . import mapping, netoutbox, ptyhost

    m = mapping.load(world.cfg, name) or {}
    netoutbox.typing_started()
    try:
        rep = ptyhost.request(
            sock,
            {"op": "draft-send", "text": text, "engine": m.get("engine") or "claude"},
            timeout=35,
        )
    except CctError:
        # A face may have accepted Enter before the client connection was lost.
        rep = {
            "ok": True,
            "written": 0,
            "queued": 1,
            "draft_restored": False,
            "draft_error": "PTY transaction reply lost; delivery uncertain",
            "draft_cache": "inspect cct draft " + name,
        }
    if not rep.get("ok"):
        # The refusal parks every later send behind this draft: count it as a check so the
        # stuck-box escalation (flag, manager alert, dash item after 5 min) sees pty panes too.
        # It was only wired into the tmux path (cct-master: 22 sends parked, nobody told).
        defer_unlocked(functools.partial(boxstuck.note_refusal, world.cfg, world, name))
        defer_unlocked(
            functools.partial(
                boxstuck.note_held, world.cfg, world, name, str(rep.get("reason") or "")
            )
        )
        raise ptyhost.PenRefusedError(
            f"cct send: human draft capture refused on '{name}': {rep.get('reason')}; "
            f"{diagnostic(rep)}; message NOT typed; cache={rep.get('draft_cache', 'none')}",
            "human-pending",
        )
    boxstuck.held_clear(world.cfg, name)  # delivered: the incident (if any) is over
    if rep.get("draft_restored") is False:
        print(
            f"cct send: draft restoration incomplete: {rep.get('draft_error')}; "
            f"cache={rep.get('draft_cache')}. The human's keyboard is RELEASED (a failed "
            f"transaction lets go at once and no hold outlives its cap); what they typed up "
            f"to an Enter went back to the box, the rest is cached. Inspect cct draft {name}; "
            f"cct draft {name} --restore retries restoration. Do not resend the message blind.",
            file=sys.stderr,
        )
    return rep


def inspect(world: Any, name: str, engine: str) -> tuple[dict[str, Any], str | None]:
    """Shared read-only draft definition; never report EMPTY on a PTY disagreement."""
    from . import mapping, ptyhost

    text = screen(world.tmux, name, engine)
    if not hasattr(world, "cfg"):  # lightweight callers may provide only a pane
        return {}, text
    m = mapping.load(world.cfg, name) or {}
    if not m.get("pty"):
        return {}, text
    sock = ptyhost.socket_for(world.cfg, world, name, mapping.session_ident(m, name))
    if not sock:
        return {"unavailable": True}, text
    return ptyhost.probe(sock), text
