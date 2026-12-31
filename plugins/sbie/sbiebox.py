"""boxd's skeleton for the Sandboxie wrapper (design section 12, slice W1), testable on Linux.

One JSON line in, one JSON line out. `Boxd.handle(line)` validates against `sbieschema`, refuses
when the user is busy, resolves the box (Cell_NN only, never locked), and runs the verb against
the `SbieApi` interface. Implemented here: status, procs, kill, reset. The rest answer
`not_implemented` until their slice lands.

While any input-sending verb runs (INPUT_VERBS: the GUI verbs of `sbieui.UiVerbs` and the
install/launch flows of `sbieflow.Installer`), `Boxd` wraps the handler in ONE context manager,
`AwPresence.during`: boxd heartbeats its presence into the LOCAL ActivityWatch bench bucket
(config.json `aw`), so the host's AFK watcher does not count boxd's injected input as the user using
the machine. Presence only (never keys, coords or titles); best-effort (AW down never fails an
action); OFF when config.json names no `aw` block.

Windows-only parts stay behind interfaces (TODO markers):
  W1: the named pipe server is `sbiepipe`, the real `SbieApi` and pipe calls are `sbiewin`,
      the wiring is `sbiemain`; everything here runs on Linux against fakes.
  TODO W2: items, install, launch (uses `sbieinstall`)
  W3: ui, act, key, shot are `sbieui.UiVerbs` (passed as `extra`), the busy signals are
      `sbiesignals`; click_xy stays `not_implemented` until W7
  TODO W6: playnite_add
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol

from . import sbiecfg, sbienames, sbieschema
from .sbiebusy import busy_reason, busy_why
from .sbieflow import busy_detail

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from .sbiebusy import Signal
    from .sbieflow import Installer

__all__ = [
    "AW_BEAT_S",
    "AW_PULSE_S",
    "INPUT_VERBS",
    "VERSION",
    "AuditLog",
    "AwPresence",
    "Boxd",
    "FilePlayLocks",
    "PlayLocks",
    "SbieApi",
    "SbieError",
    "aw_post",
    "cell_boxes",
]

VERSION = "0.1"
# never refused by the idle gate: kill is the safety action, procs is read-only
ALWAYS_OK = frozenset({"kill", "procs"})
# served while an install runs (the install can take an hour): read-only status/items/procs and
# the kill safety verb. Every other verb answers `busy` at once; it never queues behind the install.
CONCURRENT_OK = frozenset({"status", "items", "procs", "kill"})
MUTATING = frozenset(
    {"kill", "reset", "install", "launch", "act", "key", "click_xy", "playnite_add"}
)
# the input-sending entry points, wrapped in ONE context manager (`AwPresence.during`): the GUI
# verbs of `sbieui.UiVerbs` (ui/act/key/click_xy: a cell driving a box's windows, which moves the
# host's input clock and so the AFK watcher) and the flows of `sbieflow.Installer` (install
# click-throughs, launches). `shot` is read-only (PrintWindow of one hwnd) and is not listed.
# `playnite_add` (W6) is not listed either: it only writes a Playnite library entry, it never
# injects input — if W6 ever drives Playnite's UI, add it here then.
INPUT_VERBS = frozenset({"ui", "act", "key", "click_xy", "install", "launch"})
# ActivityWatch presence heartbeat (the local aw-server's bench bucket): while boxd runs ANY
# input-sending action or flow, the host's AFK watcher would count boxd's injected input as the user
# using the machine, so boxd reports its own presence instead. Presence ONLY: never keys, coords
# or window titles — the heartbeat data is {agent, task}.
AW_BEAT_S = 30.0  # a heartbeat at least every 30 s while the action runs
AW_PULSE_S = 60.0  # pulsetime: beats this far apart merge into one span on the server
AW_TIMEOUT_S = 2.0  # AW down or slow never blocks or fails an action: short timeout, one audit line
AW_AUDIT_EVERY_S = 60.0  # at most one `aw` audit line per this many seconds (with a count)
AW_TASK_CAP = 80
AW_AGENT_CAP = 40


def aw_post(url: str, path: str, body: dict[str, Any], timeout_s: float) -> None:
    """POST one JSON object to the local aw-server; raises on any failure (the caller decides)."""
    req = urllib.request.Request(  # noqa: S310 -- the config-validated loopback aw-server URL
        url + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 -- loopback only
        resp.read(1)


def _agent_of(req: dict[str, Any]) -> str:
    """The wire-level `agent` of the request (already schema-checked), else ''."""
    agent = req.get("agent")
    return agent[:AW_AGENT_CAP] if isinstance(agent, str) else ""


def _task_of(verb: str, req: dict[str, Any]) -> str:
    """The short presence task: `install <item>`, `launch <relpath>`, else `<verb> <box>`.

    Never the key combo, the click coords, the element or the typed value: presence only.
    """
    if verb == "install" and isinstance(req.get("item"), str):
        return f"install {req['item']}"[:AW_TASK_CAP]
    if verb == "launch" and isinstance(req.get("relpath"), str):
        return f"launch {req['relpath']}"[:AW_TASK_CAP]
    box = req.get("box")
    return f"{verb} {box if isinstance(box, str) else ''}"[:AW_TASK_CAP]


class AwPresence:
    """Heartbeats boxd's presence into the LOCAL ActivityWatch bench bucket during input actions.

    `during(agent, task)` is the ONE context manager every input-sending entry point is wrapped
    in: on enter a daemon thread makes sure the bucket exists (once per process; `type
    app.bench`, client `boxd`, hostname from boxd's config — an existing bucket, answered 304
    or 400, counts as ready) and sends a first heartbeat, then beats every `AW_BEAT_S`
    (<= 30 s, POST time included); on exit (`finally`, whatever the action did) the thread is
    stopped and ONE final heartbeat is sent, so the span ends when the action ends. The enter
    POSTs run on that thread, so an AW hang never delays the action's start.

    Best-effort throughout: every HTTP call has a short timeout, and a failure (AW down or slow)
    is one rate-limited audit line — it never blocks, never fails and never raises into the
    action. The heartbeat data is `{agent, task}` only.
    """

    def __init__(
        self,
        aw: sbiecfg.AwCfg,
        audit: Callable[[dict[str, Any]], None],
        *,
        now: Callable[[], float] = time.time,
        post: Callable[[str, str, dict[str, Any], float], None] = aw_post,
        wait: Callable[[float], bool] | None = None,
    ) -> None:
        """Wire the heartbeater.

        `aw` = the config.json `aw` block; `audit` takes one record. `now`/`post`/`wait` are
        injectable for tests (`wait` defaults to the stop event's wait).
        """
        self.aw, self.audit = aw, audit
        self.now, self.post = now, post
        self._wait = wait
        self._lock = threading.RLock()  # reentrant: _call under _ensure_bucket may _note
        self._created = False
        self._last_note: float | None = None
        self._note_count = 0

    def _note(self, why: str) -> None:
        """One rate-limited audit line for an AW failure; never raises."""
        with self._lock:
            self._note_count += 1
            now = self.now()
            if self._last_note is not None and now - self._last_note < AW_AUDIT_EVERY_S:
                return
            count, self._last_note, self._note_count = self._note_count, now, 0
        rec = {
            "verb": "aw",
            "ok": False,
            "error": "aw_unreachable",
            "reason": why[:120],
            "count": count,
        }
        with contextlib.suppress(Exception):
            self.audit(rec)

    def _call(self, path: str, body: dict[str, Any], *, exists_ok: bool = False) -> bool:
        """One POST; False (and one audit line) on any failure — never raises.

        With `exists_ok`, a 304 (aw-server-rust) or 400 (aw-server-python) answer counts as
        success: on the bucket create that means the bucket is already there, which is ready.
        """
        try:
            self.post(self.aw.url, path, body, AW_TIMEOUT_S)
        except urllib.error.HTTPError as exc:
            if exists_ok and exc.code in (304, 400):
                return True  # the bucket already exists: ready, not an AW failure
            self._note(f"HTTP {exc.code}")
            return False
        except Exception as exc:  # noqa: BLE001 - best-effort: AW down/slow never fails an action
            self._note(type(exc).__name__)
            return False
        return True

    def _ensure_bucket(self) -> None:
        """Create the bench bucket once per process; an existing bucket (304/400) is ready.

        Only a real failure (AW down/slow, another HTTP error) leaves the flag unset, so the
        create is retried on the next action. After a boxd restart with AW up, the bucket
        already exists and the 304/400 answer marks it ready — no bogus `aw_unreachable`.
        """
        with self._lock:
            if self._created:
                return
            self._created = self._call(
                "/api/0/buckets/" + self.aw.bucket,
                {
                    "type": sbiecfg.AW_BUCKET_TYPE,
                    "client": sbiecfg.AW_CLIENT,
                    "hostname": self.aw.host,
                },
                exists_ok=True,
            )

    def _beat(self, agent: str, task: str) -> None:
        """One heartbeat: timestamp now, duration = pulsetime, data {agent, task}."""
        self._call(
            f"/api/0/buckets/{self.aw.bucket}/heartbeat?pulsetime={int(AW_PULSE_S)}",
            {
                "timestamp": datetime.fromtimestamp(self.now(), timezone.utc).isoformat(),
                "duration": AW_PULSE_S,
                "data": {"agent": agent[:AW_AGENT_CAP], "task": task[:AW_TASK_CAP]},
            },
        )

    @contextlib.contextmanager
    def during(self, agent: str, task: str) -> Iterator[None]:
        """Heartbeat the bench bucket while an input-sending action or flow runs.

        The bucket create and the first beat run on the beat thread, not on the caller's: an AW
        hang never delays the action's start. The beat period includes the POST time (the wait
        is `AW_BEAT_S` minus the time since the last beat started), so beat starts stay
        <= 30 s apart. On exit (`finally`, whatever the action did) the thread is stopped and
        ONE final heartbeat is sent, so the span ends when the action ends.
        """
        stop = threading.Event()
        wait = self._wait or stop.wait

        def loop() -> None:
            self._ensure_bucket()
            last = self.now()
            self._beat(agent, task)  # the first beat, at once
            while not wait(max(0.0, AW_BEAT_S - (self.now() - last))):
                last = self.now()
                self._beat(agent, task)

        th = threading.Thread(target=loop, daemon=True, name="boxd-aw-presence")
        th.start()
        try:
            yield
        finally:
            stop.set()
            th.join(AW_TIMEOUT_S + 3.0)
            self._beat(agent, task)  # the final heartbeat: the span ends with the action


class SbieError(Exception):
    """An `SbieApi_*` call answered a non-zero status: never turned into an empty result."""


class SbieApi(Protocol):
    """What boxd needs from Sandboxie.

    The driver is the source of truth for attribution: the box's process tree IS `procs`,
    nothing is attributed by parent pid or name.
    """

    def boxes(self) -> Sequence[str]:
        """Names of the boxes in the pool (Cell_01..08 plus whatever else exists)."""

    def procs(self, box: str) -> Sequence[dict[str, Any]]:
        """`{pid, ppid, image}` for every process the driver says is in `box`."""

    def box_of(self, pid: int) -> str | None:
        """The box the driver attributes `pid` to; None when it is in no box."""

    def kill_pid(self, box: str, pid: int) -> bool:
        """Terminate `pid` only if it is in `box` at this instant (hold the handle, re-check).

        False = the pid is in another box or none (or is gone): nothing was killed.
        """

    def terminate_box(self, box: str) -> Sequence[int]:
        """`Start.exe /box:<box> /terminate`: the whole box, children included; returns the pids."""

    def delete_sandbox(self, box: str) -> None:
        """`delete_sandbox_silent`: wipe the box's contents."""


class PlayLocks(Protocol):
    """Boxes `Lock-CellBox.ps1` marked locked (the user approved their launcher entry)."""

    def locked(self, box: str) -> bool:
        """True when no verb may touch `box` any more."""


class FilePlayLocks:
    """Box locks as marker files: `<dir>/<box>.lock`, written by the admin script Lock-CellBox.ps1.

    boxd (non-admin) can only read the directory. FAIL CLOSED: a directory that cannot be listed
    locks every box, so a deleted or unreadable lock dir never opens a locked box to the cell.
    """

    def __init__(self, directory: str) -> None:
        """Read markers from `directory` (its ACL is admin-write only; the W0 deploy sets it)."""
        self.directory = directory

    def locked(self, box: str) -> bool:
        """True when `box` has a marker, or when the markers cannot be read at all."""
        try:
            return f"{box}.lock" in os.listdir(self.directory)
        except OSError:
            return True


def cell_boxes(names: Sequence[str]) -> list[str]:
    """The pool boxd may ever see: `Cell_NN` only.

    The human's own boxes and every other box are filtered out here, so not even `status`
    or `no_such_box` reveals that they exist.
    """
    never = sbienames.load().never_boxes
    return [n for n in names if sbieschema.BOX.match(n) and n.lower() not in never]


class AuditLog:
    """Append-only JSON-lines log of every request and its outcome (typed text is never logged)."""

    def __init__(self, path: str, clock: Callable[[], float] = time.time) -> None:
        """Log to `path`; `clock` is injectable for tests."""
        self.path = path
        self.clock = clock
        self._lock = threading.Lock()  # pipe instances and the guard write from several threads

    def write(self, rec: dict[str, Any]) -> None:
        """Append one record with a timestamp (one line per call, whole, even across threads)."""
        line = json.dumps({"ts": round(self.clock(), 3), **rec}, sort_keys=True)
        with self._lock, open(self.path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def _fail(error: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": error, **extra}


class Boxd:
    """The dispatcher: `status` is always allowed, every other verb is gated by `signals`."""

    def __init__(
        self,
        api: SbieApi,
        locks: PlayLocks,
        signals: Sequence[Signal],
        audit: Callable[[dict[str, Any]], None],
        *,
        installer: Installer | None = None,
        extra: Mapping[str, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
        deps_path: str | None = None,
        root_sets: list[dict[str, Any]] | None = None,
        protected: Sequence[str] = (),
        presence: AwPresence | None = None,
    ) -> None:
        """Wire the dispatcher to Sandboxie, the box locks, the busy sources and the audit sink.

        `installer` (W2) serves items/install/launch; without it those verbs stay `not_implemented`.
        `extra` maps a verb to its handler (W3's ui/act/key/shot); it runs after the idle gate and
        the box checks, exactly like the built-in verbs.
        `protected` = boxes (config `protected_boxes`) whose `reset` is refused `box_protected`.
        `deps_path` = the admin's `deps.json`; `status` reports it (no path: nothing).
        `root_sets` = the cell ranges with their disk and size bounds (config `roots` as a list);
        `status` shows them so a cell can pick a box for an item. None/empty: nothing is shown.
        `presence` = the ActivityWatch presence heartbeater (config `aw`); None (config unset)
        means the feature is OFF and no input verb talks to ActivityWatch at all.
        """
        self.root_sets = root_sets or []
        self.extra = dict(extra or {})
        self.deps_path = deps_path
        self.api = api
        self.locks = locks
        self.signals = signals
        self.audit = audit
        self.installer = installer
        self.protected = frozenset(protected)
        self.presence = presence
        # verbs outside CONCURRENT_OK (and not install) ran one at a time when the pipe had one
        # instance; with several pipe instances this lock keeps that (UiVerbs, reset, launch)
        self._serial = threading.Lock()

    def handle(self, line: str) -> str:
        """One request line in, one reply line out. Never raises."""
        req, why = sbieschema.check_wire(line)
        if why:
            code = "unsupported_version" if why.startswith("unsupported_version") else "bad_request"
            rep = _fail(code, detail=why)
            self.audit({"verb": "?", "ok": False, "error": code})
        elif not self._intent(req):
            rep = _fail("audit_failed")
        else:
            try:
                rep = self._run(req)
            except SbieError as exc:  # a driver error is an error reply, never an empty list
                rep = _fail("sbie_failed", reason=str(exc)[:80])
            except OSError as exc:  # a staged file vanished (Defender) or a log is unreadable
                rep = _fail("io_failed", reason=type(exc).__name__)
            self._record(req, rep)
        return json.dumps(rep, sort_keys=True)

    def _intent(self, req: dict[str, Any]) -> bool:
        """Log a state-changing verb BEFORE it runs; no audit trail, no action (fail closed)."""
        if req["verb"] not in MUTATING:
            return True
        try:
            self.audit({"verb": req["verb"], "box": req.get("box", ""), "phase": "intent"})
        except OSError:
            return False
        return True

    def _record(self, req: dict[str, Any], rep: dict[str, Any]) -> None:
        rec = {
            "verb": req["verb"],
            "box": req.get("box", ""),
            "ok": rep["ok"],
            "error": rep.get("error", ""),
            "reason": rep.get("reason", ""),
        }
        if isinstance(req.get("item"), str):
            rec["item"] = req["item"][:80]  # install, launch ...: the log always names the item
        brief = rep.get("report")
        if isinstance(brief, dict):  # first_contact_dirty: WHY, and the numbers, in the log too
            keys = ("reason", "timed_out", "exit_code", "elapsed_s", "limit_s")
            rec["first_contact"] = {k: brief.get(k) for k in keys}
        if isinstance(rep.get("first_contact"), str):
            rec["first_contact"] = rep["first_contact"]  # a timeout the user's marker accepted
        if isinstance(rep.get("detail"), str) and rep["detail"]:
            rec["detail"] = rep["detail"][
                :300
            ]  # check_failed / needs_review_ok say why in the log too
        try:
            self.audit(rec)
        except OSError:
            return  # the action is done; the intent line (mutating verbs) is already on disk

    def _run(self, req: dict[str, Any]) -> dict[str, Any]:
        verb = req["verb"]
        reason = busy_reason(self.signals)
        running = self.installer.running() if self.installer else None
        if verb == "status":
            return {
                "ok": True,
                "version": VERSION,
                "busy": reason,
                "boxes": len(cell_boxes(self.api.boxes())),
                **({"root_sets": self.root_sets} if self.root_sets else {}),
                **({"install_running": running} if running else {}),
                **self._deps(),
            }
        if running and verb not in CONCURRENT_OK:  # the install owns boxd: answer, never queue
            return _fail("busy", detail=busy_detail(running))
        if verb == "reset" and req.get("box") in self.protected:
            return _fail("box_protected")  # before anything runs: no terminate, no delete
        if reason and verb not in ALWAYS_OK:
            why = busy_why(self.signals, reason)
            return _fail(
                sbienames.code("user_busy"), reason=reason, **({"detail": why} if why else {})
            )
        if "box" in req:
            refused = self._box_refusal(req["box"])
            if refused:
                return refused
        serial = self._serial if verb not in CONCURRENT_OK and verb != "install" else None
        with serial or contextlib.nullcontext():
            return self._dispatch(req)

    def _dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        verb = req["verb"]
        handler = {
            "procs": self._procs,
            "kill": self._kill,
            "reset": self._reset,
            **self._w2(),
            **self.extra,
        }.get(verb)
        if handler is None:
            return _fail("not_implemented", verb=verb)
        if self.presence is not None and verb in INPUT_VERBS:
            # every input-sending entry point, wrapped in ONE context manager: boxd's presence
            # is heartbeated to the local ActivityWatch bench bucket for the whole action/flow
            with self.presence.during(_agent_of(req), _task_of(verb, req)):
                return handler(req)
        return handler(req)

    def _deps(self) -> dict[str, Any]:
        """`deps` (name -> version) from deps.json, or `deps: None` + a short `deps_error`."""
        if self.deps_path is None:
            return {}
        deps, err = sbiecfg.read_deps(self.deps_path)
        return {"deps": deps, **({"deps_error": err} if err else {})}

    def _box_refusal(self, box: str) -> dict[str, Any] | None:
        if box.lower() in sbienames.load().never_boxes or not sbieschema.BOX.match(box):
            return _fail("box_refused")
        if box not in cell_boxes(self.api.boxes()):
            return _fail("no_such_box")
        if self.locks.locked(box):
            return _fail("play_locked")
        return None

    def _w2(self) -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
        inst = self.installer
        if inst is None:
            return {}
        return {
            "items": lambda _r: inst.items(),
            "install": lambda r: inst.install(r["item"], r["box"], r.get("mode", "auto")),
            "launch": lambda r: inst.launch(r["box"], r["relpath"]),
        }

    def _procs(self, req: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "procs": list(self.api.procs(req["box"]))}

    def _kill(self, req: dict[str, Any]) -> dict[str, Any]:
        box = req["box"]
        pid = req.get("pid")
        if pid is None:
            return {"ok": True, "killed": sorted(self.api.terminate_box(box))}
        if not self.api.kill_pid(box, pid):
            return _fail("foreign_pid")
        return {"ok": True, "killed": [pid]}

    def _reset(self, req: dict[str, Any]) -> dict[str, Any]:
        self.api.terminate_box(req["box"])
        self.api.delete_sandbox(req["box"])
        return {"ok": True}
