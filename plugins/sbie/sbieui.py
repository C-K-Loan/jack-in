"""The GUI verbs of boxd (slice W3): `ui`, `act`, `key`, `shot`, plus terminate-on-input.

Design 12.2-12.4, testable on Linux against fakes. Two untrusted parties are handled here:
  * the BOXED APP, whose UIA provider can answer with huge, deep, slow or crafted data: the
    worker (a separate Low-IL process, `sbieworker`) parses it and boxd re-clamps and re-sanitises
    EVERYTHING the worker says (node/depth/length caps, injection-safe text, key-shaped text
    redacted, password values masked);
  * the CELL, which names hwnds and element ids: every hwnd and every element is re-attributed to
    the session box through the Sandboxie driver at action time, with a handle held open on the
    pid so it cannot be reused. A window of Explorer, Playnite, Sunshine's local web UI
    or anything else outside the named box is refused (`foreign_window`) and never touched.
Nothing here can capture a screen or desktop DC: the only pixels come from the worker's
PrintWindow of ONE attributed hwnd.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import dataclasses
import re
import secrets
import struct
import threading
import time
import unicodedata
from collections import deque
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from . import sbieschema
from .sbiebox import cell_boxes
from .sbieflow import WSB_IMAGES
from .sbiesignals import (
    BoxdOwn,
    CellPlaySignal,
    ExcusedFirstContact,
    InputTracker,
    build_signals,
)
from .sbieworker import WorkerClient, WorkerError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .sbieworker import Proc

__all__ = [
    "MAX_DEPTH",
    "MAX_NODES",
    "MAX_PNG",
    "VERBS",
    "Gui",
    "InputAbort",
    "InputGuard",
    "UiVerbs",
    "WinInfo",
    "WinOps",
    "WinScan",
    "clean_text",
    "make_terminator",
    "valid_png",
]

VERBS = ("ui", "act", "key", "shot")
MAX_DEPTH = 8
MAX_NODES = 400
MAX_WINDOWS = 8
MAX_SCAN = 256  # windows looked at per `ui` (a hostile app can open thousands)
MAX_PIDS = 16  # distinct pids attributed per `ui` (hosted content)
NAME_CAP = 120
ID_CAP = 64
MAX_PNG = 1 << 20
MAX_W, MAX_H = 1280, 800
UIA_TIMEOUT_S = 6.0
UI_BUDGET_S = (
    15.0  # one `ui` answers inside this, with a partial list, however busy the windows are
)
UI_MIN_CALL_S = 1.0  # less budget than this left: the rest of the windows are listed unread
SCAN_BUDGET_S = 2.0  # the window enumeration (titles are asked with a short timeout) stops here
FULLSCREEN_NOTE = (
    "fullscreen window: an exclusive-fullscreen app can give a black capture; "
    "try windowed or borderless mode"
)
ACT_TIMEOUT_S = 4.0
# UIA patterns that synthesize input on classic Win32 controls (RC12 W3-R: ExpandCollapse on
# Notepad's File menu moves GetLastInputInfo through the MSAA proxy); set_text (ValuePattern)
# measurably does not, so it stays outside the excuse and real input during it still trips
QUIET_ACTIONS = frozenset({"set_text"})
RATES = {"ui": (2, 1.0), "act": (4, 1.0), "key": (4, 1.0), "shot": (2, 1.0)}
ACT_DETAILS = frozenset(
    {"no_pattern", "disabled", "gone", "pid_mismatch", "password_field", "failed", "hung"}
)
# what to do instead, per (action, detail): the cell's model reads this (RC7: Notepad's text area
# is a Document without ValuePattern; a menu bar item has no Invoke)
ACT_HINTS = {
    ("set_text", "no_pattern"): (
        "no ValuePattern here (a Document or rich text area): set_text only works on Edit "
        "controls; click it with act select/invoke, then drive it with the key verb"
    ),
    ("invoke", "no_pattern"): (
        "no InvokePattern: try act expand, toggle or select, or the key verb (enter)"
    ),
    ("toggle", "no_pattern"): "no TogglePattern: try act invoke or select",
    ("select", "no_pattern"): "no SelectionItemPattern: try act invoke",
    ("expand", "no_pattern"): "not expandable: try act invoke",
    ("collapse", "no_pattern"): "not expandable: try the key verb (esc)",
}
_TYPE = re.compile(r"^[A-Za-z]{1,24}$")
_RID = re.compile(r"^[0-9][0-9.-]{0,63}$")
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_DROP = frozenset(
    {"Cf", "Cs", "Co", "Cn"}
)  # format (bidi, zero-width), surrogate, private, unassigned


class WinInfo(NamedTuple):
    """One top-level window as `WinOps.windows` reports it (never blocks on the window)."""

    hwnd: int
    pid: int
    title: str
    hung: bool = (
        False  # IsHungAppWindow, or the title question timed out: UIA/PrintWindow would block
    )
    cls: str = ""  # window class (`UnityWndClass` for Unity apps)
    w: int = 0
    h: int = 0
    fullscreen: bool = (
        False  # covers its monitor: PrintWindow of an exclusive-fullscreen app is black
    )


class WinScan(NamedTuple):
    """The result of one enumeration: the windows and whether the time budget cut it short."""

    windows: Sequence[WinInfo]
    partial: bool = False


class InputAbort(Exception):  # noqa: N818 - a signal, not an error to show
    """Real user input arrived while an action was in flight; the session boxes are already gone."""


class WinOps(Protocol):
    """The parent-side Windows calls (`sbiewinui.WinOps`); none of them can read a screen."""

    def windows(self, budget_s: float) -> WinScan:
        """Visible top-level windows within `budget_s` s; a hung one gets `hung` and no title."""

    def info(self, hwnd: int) -> WinInfo | None:
        """The same description for one window; None when it is gone or invisible."""

    def owner_pid(self, hwnd: int) -> int | None:
        """GetWindowThreadProcessId; None for a dead or invalid hwnd."""

    def hold(self, pid: int) -> contextlib.AbstractContextManager[bool]:
        """Keep a process handle open (the pid cannot be reused); yields False if it cannot."""

    def foreground(self) -> int:
        """GetForegroundWindow."""

    def focus(self, hwnd: int) -> None:
        """Best-effort SetForegroundWindow (the gate says the user is away)."""

    def send_combo(self, hwnd: int, combo: str) -> bool:
        """SendInput of one enum combo; False (nothing sent) unless `hwnd` is foreground NOW."""


class Worker(Protocol):
    """`sbieworker.WorkerClient`."""

    def call(self, req: dict[str, Any], timeout_s: float | None = None) -> dict[str, Any]:
        """One request line, one reply object."""


def clean_text(value: Any, cap: int = NAME_CAP) -> str:
    """Text from a hostile app made safe to hand on as quoted data.

    No control, format (bidi override, zero-width), surrogate or private characters, runs of
    whitespace collapsed, key-shaped and long-token runs redacted, hard length cap.
    """
    if not isinstance(value, str):
        return ""
    out = []
    for ch in value[: cap * 4]:
        cat = unicodedata.category(ch)
        if cat in _DROP:
            continue
        out.append(" " if cat in ("Cc", "Zl", "Zp") or ch.isspace() else ch)
    text = " ".join("".join(out).split())
    text = sbieschema.LONG_RUN.sub("[redacted]", sbieschema.KEY_SHAPE.sub("[redacted]", text))
    return text if len(text) <= cap else text[: cap - 1] + "…"


def valid_png(b64: Any) -> tuple[bytes, int, int] | None:
    """`(png, w, h)` when `b64` is a PNG within the size caps whose header says so, else None."""
    if not isinstance(b64, str) or len(b64) > MAX_PNG * 4 // 3 + 8:
        return None
    try:
        data = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(data) > MAX_PNG or len(data) < 33 or data[:8] != _PNG_SIG or data[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", data[16:24])
    if not (1 <= w <= MAX_W and 1 <= h <= MAX_H):
        return None
    return data, w, h


AUDIT_EVERY_S = 60.0  # at most one `input_abort` audit line per this many seconds (with a count)


def make_terminator(
    api: Any,
    locks: Any,
    audit: Callable[[dict[str, Any]], None],
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[], None]:
    """`kill_all`: terminate every unlocked Cell box that has processes, then log it.

    boxd only acts when it is DRIVING a box: a box with no process (nothing installed, launched or
    driven in it) is left alone and nothing is recorded, so a busy user with no box in use pays no
    `Start.exe` and no audit line (R2D-1: 4-5 of each per second). A box whose process list cannot
    be read counts as occupied (fail closed). The audit line is rate-limited: one per
    `AUDIT_EVERY_S`, carrying `count` = the triggers it stands for.
    """
    state: dict[str, Any] = {"last": None, "count": 0}

    def occupied(box: str) -> bool:
        try:
            return bool(api.procs(box))
        except Exception:  # noqa: BLE001 - fail closed
            return True

    def kill_all() -> None:
        gone: list[str] = []
        for box in api.boxes():
            if not sbieschema.BOX.match(box) or locks.locked(box) or not occupied(box):
                continue
            with contextlib.suppress(Exception):  # keep killing the others
                api.terminate_box(box)
                gone.append(box)
        if not gone:
            return  # nothing was driven: nothing to record
        state["count"] += 1
        now = clock()
        if state["last"] is not None and now - state["last"] < AUDIT_EVERY_S:
            return
        rec = {"verb": "input_abort", "ok": True, "boxes": gone, "count": state["count"]}
        state["last"], state["count"] = now, 0
        with contextlib.suppress(Exception):
            audit(rec)

    return kill_all


class InputGuard:
    """Terminate-on-input: any REAL input after the last look kills the session's boxes.

    `tick()` is called by a background thread (`start`) and, cooperatively, by `check()` between
    the steps of an action. A tracker that cannot answer counts as input (fail closed).
    """

    def __init__(
        self, tracker: InputTracker, kill_all: Callable[[], None], enabled: bool = True
    ) -> None:
        """Baseline = the input time right now. `enabled=False`: input never kills anything."""
        self.tracker, self.kill_all, self.enabled = tracker, kill_all, enabled
        self.lock = threading.Lock()
        self.trips = 0
        self.seen = tracker.poll()
        self._stop = threading.Event()

    def tick(self) -> bool:
        """Look at the input clock; True (and the boxes are killed) when the user did something."""
        if not self.enabled:
            return False
        with self.lock:
            try:
                real = self.tracker.poll()
            except Exception:  # noqa: BLE001 - fail closed
                real = float("inf")
            if real <= self.seen:
                return False
            self.seen = real if real != float("inf") else self.seen
            self.trips += 1
        self.kill_all()
        return True

    def arm(self) -> int:
        """Token for one in-flight action."""
        return self.trips

    def check(self, token: int) -> None:
        """Raise `InputAbort` when input arrived since `arm()` (looks right now, too)."""
        self.tick()
        if self.trips != token:
            raise InputAbort

    def start(self, interval_s: float = 0.2) -> threading.Thread:
        """Watch in a daemon thread until `stop()`."""

        def loop() -> None:
            while not self._stop.wait(interval_s):
                self.tick()

        th = threading.Thread(target=loop, daemon=True, name="boxd-input-guard")
        th.start()
        return th

    def stop(self) -> None:
        """End the watcher thread."""
        self._stop.set()


class UiVerbs:
    """`handle(req)` for ui, act, key, shot.

    The caller (`Boxd`) already ran the idle gate and the
    box checks (Cell_NN, in the pool, not locked).
    """

    def __init__(
        self,
        api: Any,
        ops: WinOps,
        worker: Worker,
        guard: InputGuard,
        clock: Callable[[], float],
    ) -> None:
        """Wire the driver (attribution), the Windows ops, the worker and the input guard."""
        self.api, self.ops, self.worker, self.guard, self.clock = api, ops, worker, guard, clock
        self.nonce = secrets.token_hex(3)
        self.seq = 0
        self.elements: dict[str, tuple[int, int, int, str]] = {}  # id -> hwnd, wpid, epid, rid
        self.calls: dict[str, deque[float]] = {v: deque() for v in VERBS}

    def handle(self, req: dict[str, Any]) -> dict[str, Any]:
        """Run one GUI verb; never raises."""
        verb = req["verb"]
        if not self._rate_ok(verb):
            return _fail("rate_limited")
        try:
            return {"ui": self._ui, "act": self._act, "key": self._key, "shot": self._shot}[verb](
                req
            )
        except InputAbort:
            return _fail("input_abort")
        except WorkerError as exc:
            extra = {"why": clean_text(exc.why)} if exc.why else {}
            return _fail("worker_failed", detail=exc.code, **extra)

    def _rate_ok(self, verb: str) -> bool:
        n, per = RATES[verb]
        now, q = self.clock(), self.calls[verb]
        while q and now - q[0] >= per:
            q.popleft()
        if len(q) >= n:
            return False
        q.append(now)
        return True

    # --- attribution ---------------------------------------------------------------------
    def _pid_in_box(self, stack: contextlib.ExitStack, box: str, pid: int | None) -> bool:
        """True when the driver puts `pid` in `box`; the handle stays held until `stack` closes."""
        if pid is None:
            return False
        if not stack.enter_context(self.ops.hold(pid)):
            return False
        return bool(self.api.box_of(pid) == box)

    def _own_window(self, stack: contextlib.ExitStack, box: str, hwnd: int) -> int | None:
        pid = self.ops.owner_pid(hwnd)
        return pid if self._pid_in_box(stack, box, pid) else None

    # --- ui --------------------------------------------------------------------------------
    def _ui(self, req: dict[str, Any]) -> dict[str, Any]:
        box = req["box"]
        with contextlib.ExitStack() as stack:
            t0 = self.clock()
            scan = self.ops.windows(SCAN_BUDGET_S)
            partial = scan.partial
            targets: list[WinInfo] = []
            for win in list(scan.windows)[:MAX_SCAN]:
                if len(targets) >= MAX_WINDOWS:
                    break
                if "hwnd" in req and win.hwnd != req["hwnd"]:
                    continue
                if self._pid_in_box(stack, box, win.pid):
                    targets.append(win)
            if "hwnd" in req and not targets:
                # the named hwnd is not a visible window of this box: refuse (never "best effort")
                return _fail("foreign_window")
            token = self.guard.arm()
            budget = MAX_NODES
            self.seq += 1
            self.elements = {}
            pids: dict[int, bool] = {win.pid: True for win in targets}
            out, truncated = [], False
            fg = self.ops.foreground()
            for win in targets:
                self.guard.check(token)
                entry: dict[str, Any] = {
                    "hwnd": win.hwnd,
                    "title": clean_text(win.title),
                    "class": clean_text(win.cls, ID_CAP),
                    "foreground": win.hwnd == fg,
                    "elements": [],
                }
                rep, why = self._read(win, budget, UI_BUDGET_S - (self.clock() - t0))
                if rep is None:
                    if why == "hung":
                        entry["hung"] = True
                    else:
                        entry["unread"] = why
                        partial = True
                else:
                    self.guard.check(token)
                    nodes, cut = self._nodes(stack, box, win.hwnd, win.pid, rep, budget, pids)
                    budget -= len(nodes)
                    truncated = truncated or cut or budget <= 0
                    entry["elements"] = nodes
                out.append(entry)
                if budget <= 0:
                    break
            rep_out: dict[str, Any] = {"ok": True, "windows": out, "truncated": truncated}
            if partial:
                rep_out["partial"] = True
            return rep_out

    def _read(self, win: WinInfo, budget: int, left: float) -> tuple[dict[str, Any] | None, str]:
        """One window's tree from the worker, or `(None, why)`: hung, budget or timeout."""
        if win.hung:
            return None, "hung"  # UIA on a hung window blocks: it is listed, never walked
        if left < UI_MIN_CALL_S:
            return None, "budget"
        req = {"op": "tree", "hwnd": win.hwnd, "max_depth": MAX_DEPTH, "max_nodes": budget}
        try:
            return self.worker.call(req, min(UIA_TIMEOUT_S, left)), ""
        except WorkerError as exc:
            if exc.code != "timeout":
                raise
            return None, "timeout"  # a busy window: the other windows still answer

    def _nodes(
        self,
        stack: contextlib.ExitStack,
        box: str,
        hwnd: int,
        wpid: int,
        rep: dict[str, Any],
        budget: int,
        pids: dict[int, bool],
    ) -> tuple[list[dict[str, Any]], bool]:
        """Clamp the worker's flat preorder list into safe elements; True = something was cut."""
        raw = rep.get("nodes")
        if rep.get("ok") is not True or not isinstance(raw, list):
            return [], True
        cut = rep.get("truncated") is True or len(raw) > budget
        kept: dict[int, str] = {}
        out: list[dict[str, Any]] = []
        for idx, nd in enumerate(raw[:budget]):
            if not isinstance(nd, dict):
                cut = True
                continue
            depth, epid, rid = nd.get("depth"), nd.get("pid"), nd.get("rid")
            if (
                not isinstance(depth, int)
                or isinstance(depth, bool)
                or not 0 <= depth <= MAX_DEPTH
                or not isinstance(epid, int)
                or isinstance(epid, bool)
                or not isinstance(rid, str)
                or not _RID.fullmatch(rid)
            ):
                cut = True
                continue
            if epid not in pids:
                pids[epid] = len(pids) < MAX_PIDS and self._pid_in_box(stack, box, epid)
            if not pids[epid]:  # hosted content from a process outside the box
                cut = True
                continue
            eid = f"e{self.nonce}{self.seq}-{len(self.elements)}"
            self.elements[eid] = (hwnd, wpid, epid, rid)
            kept[idx] = eid
            par = nd.get("parent")
            out.append(
                self._element(eid, nd, depth, kept.get(par, "") if isinstance(par, int) else "")
            )
        return out, cut

    @staticmethod
    def _element(eid: str, nd: dict[str, Any], depth: int, parent: str) -> dict[str, Any]:
        kind = nd.get("type")
        value = nd.get("value")
        if nd.get("password") is True:
            value = "***"
        return {
            "id": eid,
            "parent": parent,
            "depth": depth,
            "type": kind if isinstance(kind, str) and _TYPE.fullmatch(kind) else "Unknown",
            "name": clean_text(nd.get("name")),
            "auto_id": clean_text(nd.get("auto_id"), ID_CAP),
            "enabled": nd.get("enabled") is True,
            "value": None if value is None else clean_text(value),
        }

    # --- act -------------------------------------------------------------------------------
    def _act(self, req: dict[str, Any]) -> dict[str, Any]:
        box = req["box"]
        found = self.elements.get(req["element"])
        if found is None:
            return _fail("no_such_element")
        hwnd, wpid, epid, rid = found
        with contextlib.ExitStack() as stack:
            if (
                self.ops.owner_pid(hwnd) != wpid
                or not self._pid_in_box(stack, box, wpid)
                or not self._pid_in_box(stack, box, epid)
            ):
                return _fail("foreign_window")
            token = self.guard.arm()
            self.guard.check(token)
            msg: dict[str, Any] = {
                "op": "act",
                "hwnd": hwnd,
                "rid": rid,
                "pid": epid,
                "action": req["action"],
            }
            if "value" in req:
                msg["value"] = req["value"]
            if req["action"] in QUIET_ACTIONS:
                rep = self.worker.call(msg, ACT_TIMEOUT_S)
            else:  # boxd's own UIA act may inject input: excuse exactly this call (RC12 W3-R)
                with self.guard.tracker.injecting():
                    rep = self.worker.call(msg, ACT_TIMEOUT_S)
            self.guard.check(token)
        if rep.get("ok") is True:
            return {"ok": True, **({"pending": True} if rep.get("pending") is True else {})}
        detail = rep.get("error")
        detail = detail if detail in ACT_DETAILS else "unknown"
        hint = ACT_HINTS.get((req["action"], detail))
        return _fail("act_failed", detail=detail, **({"hint": hint} if hint else {}))

    # --- key -------------------------------------------------------------------------------
    def _key(self, req: dict[str, Any]) -> dict[str, Any]:
        box, hwnd = req["box"], req["hwnd"]
        with contextlib.ExitStack() as stack:
            if self._own_window(stack, box, hwnd) is None:
                return _fail("foreign_window")
            token = self.guard.arm()
            self.guard.check(token)
            if self.ops.foreground() != hwnd:
                self.ops.focus(hwnd)
            with self.guard.tracker.injecting():
                sent = self.ops.send_combo(hwnd, req["combo"])
            self.guard.check(token)
        return {"ok": True} if sent else _fail("not_foreground")

    # --- shot ------------------------------------------------------------------------------
    def _shot(self, req: dict[str, Any]) -> dict[str, Any]:
        box, hwnd = req["box"], req["hwnd"]
        with contextlib.ExitStack() as stack:
            if self._own_window(stack, box, hwnd) is None:
                return _fail("foreign_window")
            info = self.ops.info(hwnd)
            if info is not None and info.hung:
                return _fail("window_hung")  # PrintWindow of a hung window blocks: say so, at once
            note = {"note": FULLSCREEN_NOTE} if info is not None and info.fullscreen else {}
            token = self.guard.arm()
            self.guard.check(token)
            rep = self.worker.call(
                {"op": "shot", "hwnd": hwnd, "max_w": MAX_W, "max_h": MAX_H}, UIA_TIMEOUT_S
            )
            self.guard.check(token)
        if rep.get("ok") is not True:
            return _fail("worker_failed", detail="no_image", **note)
        png = valid_png(rep.get("png"))
        if png is None:
            return _fail("worker_failed", detail="bad_image", **note)
        return {"ok": True, "w": png[1], "h": png[2], "png": rep["png"], **note}


def _fail(error: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": error, **extra}


# the images of a first-contact Windows Sandbox window: the client, the remote session, or a
# vmconnect of our own session
WSB_OWNER_IMAGES = (*WSB_IMAGES, "vmconnect.exe")


class WsbOwn:
    """Which processes are the Windows Sandbox boxd itself started (never one by name alone).

    `started(pid)` records the launcher pid boxd got from `Popen`. A process is boxd's when it is
    a sandbox image AND that pid or a descendant of it (the client the launcher starts, a
    vmconnect under it); the ppid stays in the table after the launcher exits, so a client whose
    launcher is gone still resolves. A `WindowsSandbox*` process the user (or anything else) started
    has no such ancestor and is not ours.
    """

    def __init__(self, procs: Callable[[], list[tuple[int, int, str]]]) -> None:
        self.procs = procs
        self.roots: set[int] = set()
        self.mine: set[int] = set()

    def started(self, pid: int) -> None:
        """Boxd just launched the sandbox launcher `pid`; forget the previous run's pids."""
        self.roots, self.mine = {pid}, {pid}

    def owns(self, pid: int) -> bool:
        """True when `pid` is a sandbox image under a launcher boxd started."""
        if not pid or not self.roots:
            return False
        rows = self.procs()
        parent = {p: pp for p, pp, _ in rows}
        image = {p: img.lower() for p, _, img in rows}
        for p in parent:
            chain: list[int] = []
            cur = p
            while cur and cur not in chain and len(chain) < 32:
                chain.append(cur)
                if cur in self.mine:
                    self.mine.update(chain)
                    break
                cur = parent.get(cur, 0)
        return pid in self.mine and image.get(pid, "") in WSB_OWNER_IMAGES


@dataclasses.dataclass
class Gui:
    """Everything W3 adds to boxd: the real idle signals, the GUI verb handlers, the input guard."""

    signals: Sequence[Any]
    extra: dict[str, Callable[[dict[str, Any]], dict[str, Any]]]
    guard: InputGuard
    worker: WorkerClient
    excuse_first_contact: Callable[[Any], Any]
    launched: Callable[[str], None]  # arm the 20 s input grace for the box boxd launched into
    wsb_started: Callable[[int], None]  # boxd started a Windows Sandbox launcher with this pid
    own: BoxdOwn  # the processes boxd started in the Cell boxes (not the user's own)


def build_gui(
    src: Any,
    api: Any,
    locks: Any,
    audit: Callable[[dict[str, Any]], None],
    clock: Callable[[], float],
    spawn: Callable[[], Proc],
    input_gate: bool = True,
) -> Gui:
    """Wire the sources into signals, verbs and the guard.

    `src` is `sbiewinui.WinSources` (tick, raw_input, pad, gopher, procs, cmdline, sunshine, gpu,
    ops); `spawn` starts the worker.
    """
    tracker = InputTracker(src.raw_input, src.tick)  # one clock: GetTickCount64 on both sides
    tracker.on_grace = audit
    wsb = WsbOwn(src.procs)

    def foreground_owner() -> str | None:
        """The box whose process owns the foreground window; `windowssandbox` for a WSB window."""
        pid = src.foreground_pid()
        if wsb.owns(pid):
            return "windowssandbox"
        return api.box_of(pid) if pid else None

    tracker.foreground_owner = foreground_owner
    own = BoxdOwn(api.procs)
    signals = build_signals(
        tracker,
        clock,
        pad=src.pad,
        gopher=src.gopher,
        procs=src.procs,
        sunshine=src.sunshine,
        gpu=src.gpu,
        wall=clock,
        input_gate=input_gate,
        cmdline=src.cmdline,
        cells=CellPlaySignal(lambda: cell_boxes(api.boxes()), api.procs, own),
    )
    guard = InputGuard(tracker, make_terminator(api, locks, audit, clock), input_gate)
    worker = WorkerClient(spawn)
    verbs = UiVerbs(api, src.ops, worker, guard, clock)

    def wsb_is_foreground() -> bool:
        return wsb.owns(src.foreground_pid())

    def excuse(first_contact: Any) -> ExcusedFirstContact:
        return ExcusedFirstContact(first_contact, tracker, wsb_is_foreground)

    extra: dict[str, Callable[[dict[str, Any]], dict[str, Any]]]
    extra = dict.fromkeys(VERBS, verbs.handle)
    return Gui(signals, extra, guard, worker, excuse, tracker.launched, wsb.started, own)
