"""The real busy sources of the idle gate (design 12.1 + 12.8 MUST 1/4), behind injectable readers.

Each class is a `sbiebusy.Signal`. The Windows side (`sbiewinui.WinSources`) supplies the raw
readers (GetLastInputInfo, three small file reads, the process list, one HTTP GET); every
decision, parse and fail-closed rule lives here and is tested on Linux against fakes:
  * a reader that raises or answers something unparseable is BUSY (`busy_reason` turns the raise
    into `<name>_unknown`; a parse failure raises on purpose);
  * input that boxd itself injected is never the user's;
  * the three file shapes (Pad activity.txt, gopher-watch.log, sunshine.log) are the REAL ones
    captured in the RC7 live test (docs/tasks/BOXD_RC7_LIVE_TEST_2026-12-17.md).
"""

from __future__ import annotations

import contextlib
import json
import ntpath
import re
import time
import urllib.request
from typing import TYPE_CHECKING, Any

from .sbiebusy import IDLE_MIN_S
from .sbieschema import BOX

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    # a file read: its text and whether that text is the WHOLE file (False = only the tail)
    TailRead = Callable[[], tuple[str, bool]]

__all__ = [
    "GOPHER_IGNORED_APPS",
    "INJECT_AFTER_S",
    "INJECT_BEFORE_S",
    "JITTER_S",
    "PAD_DEADZONE",
    "WSB_BOX",
    "CachedSignal",
    "ExcusedFirstContact",
    "GopherSignal",
    "GpuHoldSignal",
    "InputSignal",
    "InputTracker",
    "PadSignal",
    "PlayniteAppSignal",
    "SunshineSignal",
    "build_signals",
    "tick_seconds",
]

# an OS input timestamp this close to one of boxd's own SendInput bursts is boxd's, not the user's
INJECT_BEFORE_S = 0.05
INJECT_AFTER_S = 0.15
# two raw timestamps closer than this are the same input event (clock quantisation / read jitter)
JITTER_S = 0.025
# input-time jumps this soon after boxd's own launch (Start.exe, a Windows Sandbox start) are the
# launch's (an app's fullscreen switch, the touch keyboard, the RDP client) WHILE the box owns the
# foreground window; a jump with any other window in front, or later than this, is the user's
LAUNCH_GRACE_S = 20.0
# the `foreground_owner` name of boxd's own Windows Sandbox session (the only non-Cell_NN box)
WSB_BOX = "windowssandbox"
# pad axes (-1..1, printed "0.00") at or below this are stick noise, not movement
PAD_DEADZONE = 0.10
PLAYNITE_IMAGES = frozenset({"playnite.desktopapp.exe", "playnite.fullscreenapp.exe"})
# helpers Playnite itself runs: they are not a launched program
PLAYNITE_HELPERS = PLAYNITE_IMAGES | {"cefsharp.browsersubprocess.exe", "playnite.exe"}


def tick_seconds(tick64_ms: int, last_input_dw_ms: int) -> float:
    """Last input time on the GetTickCount64 timeline (seconds), from ONE tick reading.

    `LASTINPUTINFO.dwTime` is a 32-bit GetTickCount value that wraps every 49.7 days, so the age is
    the wrapped difference of the low 32 bits of the SAME tick64 reading. The result stays constant
    while no input arrives (no wall clock is involved: that was the +-6 ms jitter of the RC7 test).
    """
    age_ms = ((tick64_ms & 0xFFFFFFFF) - last_input_dw_ms) & 0xFFFFFFFF
    return (tick64_ms - age_ms) / 1000.0


class InputTracker:
    """Last REAL input time. `raw()` is the OS's last-input time (any input, boxd's own too).

    boxd brackets each SendInput burst with `injecting()`; a raw change inside such a window is
    boxd's. A raw change outside every window is the user's. The first poll counts as user input
    (we cannot know better, and the gate then waits the full idle time: fail closed). A change of
    at most `JITTER_S` is read jitter, not input (RC7 live test: the old mixed-clock reader moved
    +-6 ms per call with no input and tripped the guard every few minutes).
    """

    def __init__(self, raw: Callable[[], float], clock: Callable[[], float]) -> None:
        """`raw` and `clock` MUST be one clock (Windows: GetTickCount64, see `tick_seconds`)."""
        self.raw, self.clock = raw, clock
        self._last_raw: float | None = None
        self.last_real: float = float("-inf")
        self._windows: list[list[float]] = []
        self._excuses: list[_Excuse] = []
        self._launches: list[tuple[float, str]] = []  # (start time, box boxd launched into)
        self.on_grace: Callable[[dict[str, Any]], None] | None = None
        # who owns the foreground window right now: a box name, `windowssandbox`, or None
        self.foreground_owner: Callable[[], str | None] | None = None

    def launched(self, box: str) -> None:
        """Boxd just started something in `box` (a `Cell_NN`, or `windowssandbox`): arm the grace.

        For `LAUNCH_GRACE_S` after it, EVERY input-time jump is ignored while the foreground window
        belongs to EXACTLY that box (an app's fullscreen switch makes several). A jump with a window
        of anything else in front (the user's own box, another Cell box, no box), or after it,
        is the user's as always. Each ignored jump gets an `input_grace` audit record (box, seconds
        since launch).
        """
        self._launches.append((self.clock(), box))

    def _grace(self, r: float) -> bool:
        """True when the jump `r` is the launch's: inside a window AND the box is in front."""
        near = [(t, b) for t, b in self._launches if t <= r <= t + LAUNCH_GRACE_S]
        if not near or self.foreground_owner is None:
            return False
        try:
            owner = self.foreground_owner()
        except Exception:  # noqa: BLE001 - fail closed: an unreadable foreground is the user's
            return False
        # only a box boxd launched into: never the user's own boxes
        if not owner or not (owner == WSB_BOX or BOX.match(owner)):
            return False
        near = [(t, b) for t, b in near if b == owner]
        if not near:
            return False
        if self.on_grace is not None:
            rec = {
                "verb": "input_grace",
                "ok": True,
                "reason": "launch",
                "box": owner,
                "since_launch_s": round(r - max(t for t, _ in near), 1),
            }
            with contextlib.suppress(Exception):  # an audit failure never looks like a busy user
                self.on_grace(rec)
        return True

    def _audit_excuse(self, e: _Excuse, r: float) -> None:
        """One `input_grace` record for a jump an excuse with a reason took as boxd's."""
        if e.reason is None or self.on_grace is None:
            return
        rec = {
            "verb": "input_grace",
            "ok": True,
            "reason": e.reason,
            "box": e.cell or WSB_BOX,
            "since_launch_s": round(r - e.start, 1),
        }
        with contextlib.suppress(Exception):  # an audit failure never looks like a busy user
            self.on_grace(rec)

    def injecting(self) -> _Injection:
        """Context manager around one input-producing action of boxd (SendInput, a UIA act)."""
        return _Injection(self)

    def excusing(
        self, who: Callable[[], bool], reason: str | None = None, cell: str | None = None
    ) -> _Excuse:
        """Context manager around a long run of boxd's own whose helper process makes input.

        Inside it a raw change counts as boxd's ONLY when `who()` is true at the moment of the
        poll (first contact: a Windows Sandbox window is the foreground window). When `who()` is
        false or raises, the change is the user's as always. Bounded to the `with` block plus the
        usual `INJECT_AFTER_S` slack. With a `reason`, each jump the block excuses gets an
        `input_grace` audit record carrying it (and the `cell` the run is for).

        A jump whose grace was decided when it was seen stays graced: it never moves
        `last_real`, so it never arms the 15-minute busy gate. A jump seen only AFTER the block
        closed (nobody polled meanwhile) that falls inside the block, when the box was in front
        at some poll of it, is the box's too; seen with another window in front, it is the user's.
        """
        return _Excuse(self, who, reason, cell)

    def poll(self) -> float:
        """Read the OS timestamp, classify any change, return the last real input time."""
        r = self.raw()
        for e in self._excuses:
            if e.end == float("inf"):
                e.sample()  # the box in front at any poll of the block grades a late-seen jump
        if self._last_raw is None or abs(r - self._last_raw) > JITTER_S:
            first = self._last_raw is None
            self._last_raw = r
            ours = any(a - INJECT_BEFORE_S <= r <= b + INJECT_AFTER_S for a, b in self._windows)
            if not ours:
                hit = [e for e in self._excuses if e.covers(r)]
                ours = bool(hit)
                for e in hit:
                    self._audit_excuse(e, r)
            if (first or not ours) and (first or not self._grace(r)):
                self.last_real = r
        horizon = self.clock() - 60.0
        self._windows = [w for w in self._windows if w[1] >= horizon]
        self._excuses = [e for e in self._excuses if e.end >= horizon]
        self._launches = [x for x in self._launches if x[0] >= horizon]
        return self.last_real

    def idle_seconds(self) -> float:
        """Seconds since the user's last real input."""
        return self.clock() - self.poll()


class _Injection:
    def __init__(self, tracker: InputTracker) -> None:
        self.t = tracker
        self.w: list[float] = []

    def __enter__(self) -> None:
        now = self.t.clock()
        self.w = [now, now]
        self.t._windows.append(self.w)  # noqa: SLF001

    def __exit__(self, *exc: object) -> None:
        self.w[1] = self.t.clock()


class _Excuse:
    """One `excusing()` block: open (end = inf) until `__exit__` closes it."""

    def __init__(
        self,
        tracker: InputTracker,
        who: Callable[[], bool],
        reason: str | None,
        cell: str | None = None,
    ) -> None:
        self.t, self.who, self.reason, self.cell = tracker, who, reason, cell
        self.start, self.end = 0.0, float("inf")
        self.was_ours = False  # the box was in front at some poll inside the block
        self.closing = False  # `__exit__` is taking its last look

    def covers(self, r: float) -> bool:
        """True when the raw time `r` falls in this block and `who()` says it is boxd's helper."""
        if not self.start - INJECT_BEFORE_S <= r <= self.end + INJECT_AFTER_S:
            return False
        if (self.closing or self.end != float("inf")) and self.was_ours and r <= self.t.clock():
            return True  # seen late: decided by what the box was doing during the block
        return self.sample()

    def sample(self) -> bool:
        """Is the box in front right now (an unreadable foreground says no); remembers a yes."""
        try:
            ours = bool(self.who())
        except Exception:  # noqa: BLE001 - fail closed: an unreadable foreground is the user's
            return False
        self.was_ours = self.was_ours or ours
        return ours

    def __enter__(self) -> None:
        self.start = self.t.clock()
        self.t._excuses.append(self)  # noqa: SLF001

    def __exit__(self, *exc: object) -> None:
        self.closing = True
        with contextlib.suppress(Exception):  # classify what is pending while still open
            self.t.poll()
        self.end = self.t.clock()


class ExcusedFirstContact:
    """A `sbieflow.FirstContact` whose Windows Sandbox runs are excused in the input tracker.

    Each Windows Sandbox run moves GetLastInputInfo with nobody at the PC (RC12 W2-T: 9 times; the
    RDP client of the sandbox syncs keyboard state / activates its window), which killed the Cell
    boxes and held the gate busy for 15 min. While a run that boxd itself started is in flight,
    input seen while a Windows Sandbox window is the FOREGROUND window is the sandbox's; input
    seen while anything else is foreground is still the user's. `who` says which.
    """

    def __init__(self, inner: Any, tracker: InputTracker, who: Callable[[], bool]) -> None:
        """`inner` is the real `FirstContact`."""
        self.inner, self.tracker, self.who = inner, tracker, who
        self.cell: str | None = None  # the cell the run is for (the Installer sets it)

    @property
    def limit_s(self) -> int:
        """The inner run's limit (AttributeError when the inner has none, as `hasattr` expects)."""
        return self.inner.limit_s  # type: ignore[no-any-return]

    @limit_s.setter
    def limit_s(self, value: int) -> None:
        """The Installer scales the limit per item: it must reach the real `WsbFirstContact`."""
        self.inner.limit_s = value

    def run(self, staged: str, exe_rel: str, argv: list[str], nonce: str) -> str | None:
        """`FirstContact.run`, excused for its whole duration (the run is bounded to 15 min)."""
        self.tracker.launched(WSB_BOX)
        with self.tracker.excusing(self.who, "wsb_foreground", self.cell):
            return self.inner.run(staged, exe_rel, argv, nonce)  # type: ignore[no-any-return]

    def extract(
        self, staged: str, archive_rel: str, nonce: str, sevenzip_dir: str
    ) -> tuple[str | None, str | None]:
        """`FirstContact.extract`, excused the same way."""
        self.tracker.launched(WSB_BOX)
        with self.tracker.excusing(self.who, "wsb_foreground", self.cell):
            return self.inner.extract(staged, archive_rel, nonce, sevenzip_dir)  # type: ignore[no-any-return]


class InputSignal:
    """Keyboard/mouse in the last `min_s` seconds (15 min)."""

    name = "input"

    def __init__(self, tracker: InputTracker, min_s: float = IDLE_MIN_S) -> None:
        """Busy while the last real input is younger than `min_s`."""
        self.tracker, self.min_s = tracker, min_s

    def busy(self) -> bool:
        """True when the user touched keyboard or mouse recently; raises if the OS cannot answer."""
        return self.tracker.idle_seconds() < self.min_s


def pad_active(text: str) -> bool:
    """True when any pad line shows a stick or button off neutral.

    Real shape (RC7): one line per present pad `<HID instance id | XI:n | WM:vid:pid>|lx|ly|rx|ry|
    buttons`, axes -1..1 printed like `0.00`, buttons an int, no timestamp. No line = no pad
    present = nothing active. A line that does not parse raises (the caller is then busy).
    """
    active = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split("|")
        if len(parts) != 6 or not parts[0]:
            raise ValueError("bad pad line")
        axes = [float(p) for p in parts[1:5]]
        buttons = int(parts[5])
        if any(abs(a) > PAD_DEADZONE for a in axes) or buttons != 0:
            active = True
    return active


class PadSignal:
    r"""Pad activity from `<data root>\controllers\activity.txt` (the host's own pad task).

    The task rewrites the file whenever a pad state changes, with no timestamp inside: the file's
    mtime IS the activity time. Busy = rewritten within the idle window AND the state shows
    movement or buttons. `read()` returns `(text, mtime)` (epoch seconds); a missing or unreadable
    file raises (busy as `pad_unknown`).
    """

    name = "pad"

    def __init__(
        self,
        read: Callable[[], tuple[str, float]],
        now: Callable[[], float],
        window_s: float = IDLE_MIN_S,
    ) -> None:
        """`now` is the wall clock `read`'s mtime is on."""
        self.read, self.now, self.window_s = read, now, window_s

    def busy(self) -> bool:
        """True while a real pad moved or was pressed within the window; bad shapes raise."""
        text, mtime = self.read()
        active = pad_active(text)  # parse first: a garbled file is unknown even when it is old
        return active and self.now() - mtime < self.window_s


_GOPHER = re.compile(r"gopher -> (ON|OFF) \(manualOff=(\w+), game=(.*)\)[ \t\r]*$", re.MULTILINE)
# the foreground exe under D:\CellApps or D:\Sandbox\Cell_nn shows up as `game=cell <exe>`: when
# boxd drives a box app that app is foreground: counting it would lock boxd out of its session
GOPHER_IGNORED_APPS = ("cell ",)


class GopherSignal:
    """Gopher-Watch reporting busy, from the LAST `gopher -> ON|OFF (...)` line of its log.

    Real shape (RC7), one line per change:
    `2026-12-16T23:37:50 gopher -> OFF (manualOff=False, game=fullscreen(state 2))`.
    `game=` is empty when idle (else e.g. `proc retroarch`). There is no state file.
    `read()` returns `(tail_of_gopher-watch.log, whole_file)`; no such line raises.
    """

    name = "gopher"

    def __init__(self, read: TailRead) -> None:
        """`read` returns the log's tail."""
        self.read = read

    def busy(self) -> bool:
        """True while the last line names a program (not boxd's own `cell` foreground)."""
        text, _whole = self.read()
        found = _GOPHER.findall(text)
        if not found:
            raise ValueError("no gopher line")
        app = found[-1][2].strip()
        return bool(app) and not app.startswith(GOPHER_IGNORED_APPS)


# A boxed helper script of Playnite's own aw-playnite.ps1 hook: it sits (alive for the whole
# session) below Playnite and is not a launched program.
HOOK_SHELLS = frozenset({"powershell.exe", "pwsh.exe"})
HOOK_SCRIPT = "aw-playnite.ps1"
# Sandboxie's own processes inside a box (SandboxieRpcSs, SandboxieDcomLaunch, SandboxieCrypto ...)
SBIE_SERVICE_PREFIX = "sandboxie"


class PlayniteAppSignal:
    """Playnite launched something: any process below a Playnite app that is not its own helper.

    `procs()` returns `(pid, ppid, image)` triples. No Playnite running = idle. A Playnite
    helper is a Playnite image, or the `aw-playnite.ps1` hook (a powershell/pwsh whose command
    line names that script, and anything below it): the hook outlives a boxed program that Playnite
    never sees stop. `cmdline(pid)` gives the command line ("" when unreadable, which counts as
    a program). Processes inside Cell boxes are launched by boxd (Start.exe), never below Playnite;
    `CellPlaySignal` covers those.
    """

    name = "app"

    def __init__(
        self,
        procs: Callable[[], Iterable[tuple[int, int, str]]],
        cmdline: Callable[[int], str] | None = None,
    ) -> None:
        """`procs` lists every process on the PC; `cmdline` reads one process's command line."""
        self.procs = procs
        self.cmdline = cmdline
        self.why = ""  # the pid + image that made the last answer busy

    def _hook(self, pid: int, image: str) -> bool:
        """True for the aw-playnite.ps1 hook shell."""
        return (
            self.cmdline is not None
            and image in HOOK_SHELLS
            and HOOK_SCRIPT in self.cmdline(pid).lower()
        )

    def busy(self) -> bool:
        """True when some process has a Playnite app among its ancestors and is not a helper."""
        self.why = ""
        table = {pid: (ppid, image.lower()) for pid, ppid, image in self.procs()}
        hooks: dict[int, bool] = {}

        def is_hook(pid: int) -> bool:
            if pid not in hooks:
                hooks[pid] = self._hook(pid, table[pid][1])
            return hooks[pid]

        for pid in table:
            if table[pid][1] in PLAYNITE_HELPERS or is_hook(pid):
                continue
            seen = {pid}
            cur = table[pid][0]
            while cur in table and cur not in seen:
                seen.add(cur)
                if table[cur][1] in PLAYNITE_IMAGES:
                    self.why = f"pid {pid} {table[pid][1]} below Playnite pid {cur}"
                    return True
                if is_hook(cur):
                    break
                cur = table[cur][0]
        return False


_GONE = object()  # not a start time: a pid that was not there before
INSTALL_SEEN_S = 5.0  # a no-wait run waits this long for its process to show up in the box
INSTALL_POLL_S = 0.5


class BoxdOwn:
    """The processes boxd itself started in the Cell boxes (they are not the user's own).

    boxd holds a box as its own while it starts or runs something there (`running`: a launch, an
    install, an unpack); whatever is new in the box afterwards is its too.
    `procs_of(box)` lists `{pid, ppid, image}` of one box.
    """

    def __init__(self, procs_of: Callable[[str], Iterable[dict[str, Any]]]) -> None:
        """`procs_of` is the driver's per-box process list."""
        self.procs_of = procs_of
        self.mine: set[int] = set()
        self.active: dict[str, int] = {}
        # a manual install's process tree: pid -> start time (a reused pid has another start)
        self.installs: dict[int, Any] = {}

    def _pids(self, box: str) -> set[int]:
        try:
            return {int(p["pid"]) for p in self.procs_of(box)}
        except Exception:  # noqa: BLE001 - an unreadable box: nothing to record
            return set()

    @contextlib.contextmanager
    def running(self, box: str) -> Iterator[None]:
        """Boxd runs something in `box`: it is boxd's meanwhile, and what is new after is too."""
        before = self._pids(box)
        self.active[box] = self.active.get(box, 0) + 1
        try:
            yield
        finally:
            self.active[box] -= 1
            self.mine |= self._pids(box) - before

    def keep(self, alive: set[int]) -> None:
        """Forget dead pids, so a reused pid number is not mistaken for boxd's."""
        self.mine &= alive
        self.installs = {p: t for p, t in self.installs.items() if p in alive}

    def starts(self, box: str) -> dict[int, Any]:
        """`pid -> start time` of the box's processes ({} when unreadable)."""
        try:
            return {int(p["pid"]): p.get("start") for p in self.procs_of(box)}
        except Exception:  # noqa: BLE001 - an unreadable box: nothing to record
            return {}

    def install_started(self, box: str, before: dict[int, Any]) -> bool:
        """Record what is new in `box` since `before` as the install's roots; True when any."""
        new = {p: t for p, t in self.starts(box).items() if before.get(p, _GONE) != t}
        self.installs.update(new)
        return bool(new)


class OwnRunner:
    """A `Runner` that tells `BoxdOwn` about every run that waits (install, unpack)."""

    def __init__(
        self,
        inner: Any,
        own: BoxdOwn,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Wrap `inner`; `sleep` paces the wait for a no-wait run's process to appear."""
        self.inner, self.own, self.sleep = inner, own, sleep

    def box_root(self, box: str) -> str:
        """The box's FileRootPath."""
        return str(self.inner.box_root(box))

    def run(self, box: str, argv: list[str], timeout: int, *, wait: bool, **kw: Any) -> Any:
        """`inner.run`; a run that waits holds the box as boxd's meanwhile.

        A run that does not wait (`install --manual`) leaves a process tree behind: its roots
        (pid + start time) are recorded as boxd's, and everything below them follows.
        """
        if not wait:
            before = self.own.starts(box)
            res = self.inner.run(box, argv, timeout, wait=wait, **kw)
            for _ in range(int(INSTALL_SEEN_S / INSTALL_POLL_S)):
                if self.own.install_started(box, before):
                    break
                self.sleep(INSTALL_POLL_S)
            return res
        with self.own.running(box):
            return self.inner.run(box, argv, timeout, wait=wait, **kw)


class CellPlaySignal:
    """The user is running a boxed program: a process alive in a Cell box that boxd did not start.

    A user's boxed program runs under Sandboxie: `PlayniteAppSignal` never sees it. Sandboxie's own
    service processes, boxd's launches (`BoxdOwn`) and everything below them do not count. A box
    boxd is running something in right now is skipped.
    """

    name = "app"

    def __init__(
        self,
        boxes: Callable[[], Iterable[str]],
        procs_of: Callable[[str], Iterable[dict[str, Any]]],
        own: BoxdOwn,
    ) -> None:
        """`boxes` names the Cell boxes, `procs_of(box)` lists one, `own` is boxd's own set."""
        self.boxes, self.procs_of, self.own = boxes, procs_of, own
        self.why = ""  # the box, pid and image that made the last answer busy

    def busy(self) -> bool:
        """True when a foreign, non-service process lives in some Cell box (a raise = unknown)."""
        alive: set[int] = set()
        self.why = ""
        for box in self.boxes():
            rows = list(self.procs_of(box))
            alive.update(int(p["pid"]) for p in rows)
            if self.own.active.get(box):
                continue
            parent = {int(p["pid"]): int(p["ppid"]) for p in rows}
            start = {int(p["pid"]): p.get("start") for p in rows}
            for p in rows:
                pid, image = int(p["pid"]), ntpath.basename(str(p["image"]))
                if image.lower().startswith(SBIE_SERVICE_PREFIX):
                    continue
                if not self._mine(pid, parent, start) and not self.why:
                    self.why = f"{box}: pid {pid} {image} is not boxd's"
        self.own.keep(alive)
        return bool(self.why)

    def _mine(self, pid: int, parent: dict[int, int], start: dict[int, Any]) -> bool:
        """True when `pid` or an ancestor is boxd's; the chain is remembered as boxd's.

        An install's process counts only while its start time is the recorded one: another start
        under the same pid is a reused number (unknown = the user's).
        """
        chain: list[int] = []
        cur = pid
        while cur not in chain:
            if cur in self.own.mine:
                self.own.mine.update(chain)
                return True
            if cur in self.own.installs:
                if self.own.installs[cur] == start[cur]:
                    self.own.installs.update({c: start[c] for c in chain})
                    return True
                del self.own.installs[cur]  # a reused pid: not the install's
            if cur not in parent:
                return False
            chain.append(cur)
            cur = parent[cur]
        return False


_SUNSHINE = re.compile(
    r"New streaming session started|CLIENT (CONNECTED|DISCONNECTED)", re.IGNORECASE
)


class SunshineSignal:
    """A Sunshine/Moonlight stream is live, from `sunshine.log` (the last event wins).

    Real markers (RC7): `Info: New streaming session started [active sessions: 1]`,
    `Info: CLIENT CONNECTED`, `Info: CLIENT DISCONNECTED`. The RTSP port is NOT a marker: each RTSP
    request opens a new short TCP connection and the stream itself is UDP. `read()` returns
    `(tail_of_sunshine.log, whole_file)`; a tail with no event in it is unknown (raises), a whole
    file with none means no stream yet.
    """

    name = "stream"

    def __init__(self, read: TailRead) -> None:
        """`read` returns the log's tail."""
        self.read = read

    def busy(self) -> bool:
        """True when the last connection event is a start or a connect."""
        text, whole = self.read()
        last = None
        for m in _SUNSHINE.finditer(text):
            last = m
        if last is None:
            if not whole:
                raise ValueError("no stream event in the log tail")
            return False
        return (last.group(1) or "").upper() != "DISCONNECTED"


def gpu_fetch(
    url: str, open_url: Callable[..., Any] = urllib.request.urlopen
) -> Callable[[], dict[str, Any]] | None:
    """One GET of the GPU state at `url` (`config.json` `gpu_url`); None when no URL is set.

    A set value that is not an http(s) URL raises at every call, so the signal counts as busy.
    """
    if not url:
        return None

    def get() -> dict[str, Any]:
        if not url.startswith(("http://", "https://")):
            raise ValueError("gpu_url is not an http(s) URL")
        with open_url(url, timeout=5) as resp:
            obj = json.loads(resp.read(1 << 20))
        if not isinstance(obj, dict):
            raise TypeError("not an object")
        return obj

    return get


class GpuHoldSignal:
    """The GPU register says HOLD (the user is using the GPU) or the box is not on Windows."""

    name = "hold"

    def __init__(self, fetch: Callable[[], dict[str, Any]]) -> None:
        """`fetch` is one GET of the GPU state URL, parsed."""
        self.fetch = fetch

    def busy(self) -> bool:
        """True on HOLD, or when the state says the OS is not windows; a bad shape raises."""
        st = self.fetch()
        os_name = st["gpu"]["os"]
        if not isinstance(os_name, str):
            raise TypeError("gpu.os is not a string")
        return bool(st.get("hold")) or os_name != "windows"


class CachedSignal:
    """Wrap a slow signal: a clean answer is reused for `ttl_s`; a raise is never cached."""

    def __init__(self, inner: Any, ttl_s: float, clock: Callable[[], float]) -> None:
        """`inner` is any Signal."""
        self.inner, self.ttl_s, self.clock = inner, ttl_s, clock
        self.name = inner.name
        self.why = ""
        self._at = float("-inf")
        self._val = True

    def busy(self) -> bool:
        """The inner answer, at most `ttl_s` old."""
        now = self.clock()
        if now - self._at >= self.ttl_s:
            self._val = self.inner.busy()
            self.why = getattr(self.inner, "why", "")
            self._at = now
        return self._val


def build_signals(
    tracker: InputTracker,
    clock: Callable[[], float],
    *,
    pad: Callable[[], tuple[str, float]],
    gopher: TailRead,
    procs: Callable[[], Iterable[tuple[int, int, str]]],
    sunshine: TailRead,
    gpu: Callable[[], dict[str, Any]] | None,
    wall: Callable[[], float],
    input_gate: bool = True,
    cmdline: Callable[[int], str] | None = None,
    cells: CellPlaySignal | None = None,
) -> Sequence[Any]:
    """All six sources of 12.8 MUST 1, cheapest first; the slow ones are cached for 10 s.

    `gpu=None` (no `gpu_url` in config.json) leaves out the GPU hold source.

    `input_gate=False` (config.json, the owner's choice) leaves out the input source only.
    `cmdline` lets the `app` source tell the aw-playnite.ps1 hook apart; `cells` adds a
    second `app` source: the user running a boxed program (cached like the others).

    `clock` is the cache clock; `wall` is epoch time (the pad file's mtime is on it).
    """
    first: list[Any] = [InputSignal(tracker)] if input_gate else []
    return [
        *first,
        CachedSignal(PadSignal(pad, wall), 2.0, clock),
        CachedSignal(GopherSignal(gopher), 10.0, clock),
        CachedSignal(PlayniteAppSignal(procs, cmdline), 10.0, clock),
        *([CachedSignal(cells, 10.0, clock)] if cells else []),
        CachedSignal(SunshineSignal(sunshine), 10.0, clock),
        *([CachedSignal(GpuHoldSignal(gpu), 10.0, clock)] if gpu else []),
    ]
