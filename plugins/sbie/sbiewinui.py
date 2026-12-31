"""The Windows-only half of the GUI verbs (slice W3): raw readers, window ops, the jailed worker.

Runs ONLY on the Windows box (ctypes), so it is excluded from Linux coverage and proven by the human
live test in the PR body. Every decision (attribution, caps, idle gate, terminate-on-input) is in
`sbieui` / `sbiesignals` / `sbieworker` and tested against fakes; this file only translates to
Win32. By design nothing here can read a screen (no device-context, desktop-window or screen-copy
calls); `send_combo` types only into the foreground window it was told about.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import time
from typing import TYPE_CHECKING, Any

from . import sbienames
from .sbiesignals import gpu_fetch, tick_seconds
from .sbieui import WinInfo, WinScan
from .sbieworker import StderrTail, describe_exit

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["WinOps", "WinSources", "spawn_worker"]

POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
# the three idle-signal files the box host's own tasks write
PAD_FILE = r"\controllers\activity.txt"  # below the data root, like the next two
GOPHER_LOG = r"\controllers\gopher-watch.log"
WORKER_PS1 = r"\boxd\uia-worker.ps1"
SUNSHINE_LOG = r"C:\Program Files\Sunshine\config\sunshine.log"
TAIL_BYTES = 1 << 20  # how much of the end of a log is read
VK = {
    "enter": 0x0D, "esc": 0x1B, "tab": 0x09, "space": 0x20, "backspace": 0x08, "up": 0x26,
    "down": 0x28, "left": 0x25, "right": 0x27, "pageup": 0x21, "pagedown": 0x22, "home": 0x24,
    "end": 0x23, "delete": 0x2E, **{f"f{i}": 0x6F + i for i in range(1, 13)},
}  # fmt: skip
MODS = {"alt": 0x12, "ctrl": 0x11, "shift": 0x10}
KEYEVENTF_KEYUP = 0x2
INPUT_KEYBOARD = 1
CREATE_SUSPENDED = 0x4
CREATE_NO_WINDOW = 0x08000000
PROCESS_QUERY_LIMITED = 0x1000
WM_GETTEXT = 0x000D
SMTO_ABORTIFHUNG = 0x2
MONITOR_DEFAULTTONEAREST = 2
TITLE_CHARS = 256
CLASS_CHARS = 64
TITLE_TIMEOUT_MS = 200  # per window: a busy fullscreen app must not stall the whole list
# The UIA worker runs at MEDIUM integrity as the boxd user (PowerShell cannot start at Low IL:
# CLR FailFast 0x80131623, RC7 finding P) inside a Job object that bounds it (design 12.11).
JOB_KILL_ON_CLOSE = 0x2000
JOB_ACTIVE_PROCESS = 0x8
JOB_PROCESS_MEMORY = 0x100
JOB_JOB_MEMORY = 0x200
JOB_DIE_ON_EXCEPTION = 0x400
JOB_EXTENDED_LIMIT = 9  # JobObjectExtendedLimitInformation
JOB_CPU_RATE = 15  # JobObjectCpuRateControlInformation
CPU_ENABLE_HARD_CAP = 0x1 | 0x4
CPU_RATE = 1200  # percent * 100 of the whole machine: a hard 12% cap
WORKER_MEMORY = 768 << 20  # bytes, per process and per job
# NO UI restrictions at all (RC12 live test, W3-Q): ANY JOB_OBJECT_UILIMIT bit (0x2 read clipboard,
# 0x4 write clipboard, 0x10 display settings, 0x80 exit windows), each alone, isolates the job's
# USER handles from windows outside the job: AutomationElement.FromHandle throws and GetWindowRect
# is FALSE, so every ui is empty and every shot fails. The Job keeps what does not do that.
UI_LIMITS = 0
# the flags of the two job stages (`job_limit_flags`): kill-on-close + memory caps, then no children
JOB_BASE_FLAGS = JOB_KILL_ON_CLOSE | JOB_PROCESS_MEMORY | JOB_JOB_MEMORY | JOB_DIE_ON_EXCEPTION
JOB_FINAL_FLAGS = JOB_BASE_FLAGS | JOB_ACTIVE_PROCESS
HANDSHAKE_S = 20.0  # Add-Type compiles the C# on first start


def job_limit_flags(*, no_children: bool) -> int:
    """The Job's LimitFlags: stage 1 (csc.exe may still run) or stage 2 (no children)."""
    return JOB_FINAL_FLAGS if no_children else JOB_BASE_FLAGS


class WinSources:  # pragma: no cover  # platform-exclusive: user32/kernel32, Windows box only
    """The raw readers behind `sbiesignals` plus the `WinOps`."""

    def __init__(self, gpu_url: str = "") -> None:
        """Load the DLLs; `gpu_url` is `config.json`'s ('' = `gpu` is None, no hold source)."""
        self.ops = WinOps()
        self.gpu = gpu_fetch(gpu_url)

    def tick(self) -> float:
        """GetTickCount64 in seconds: the ONE clock of the input tracker."""
        import ctypes

        k32 = ctypes.WinDLL("kernel32")
        k32.GetTickCount64.restype = ctypes.c_uint64
        return int(k32.GetTickCount64()) / 1000.0

    def raw_input(self) -> float:
        """Last input event (any input, injected or not) on the `tick()` timeline.

        One GetTickCount64 reading against LASTINPUTINFO.dwTime (32-bit, wraps): no wall clock is
        mixed in, so the value only moves when input arrives (RC7 finding E: +-6 ms phantoms).
        """
        import ctypes
        from ctypes import wintypes

        class LastInput(ctypes.Structure):
            _fields_ = (("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD))

        info = LastInput(ctypes.sizeof(LastInput), 0)
        if not ctypes.WinDLL("user32").GetLastInputInfo(ctypes.byref(info)):
            raise OSError("GetLastInputInfo")
        k32 = ctypes.WinDLL("kernel32")
        k32.GetTickCount64.restype = ctypes.c_uint64
        return tick_seconds(int(k32.GetTickCount64()), int(info.dwTime))

    def foreground_pid(self) -> int:
        """Pid owning the foreground window (GetForegroundWindow); 0 on failure."""
        import ctypes
        from ctypes import wintypes

        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.GetForegroundWindow.restype = ctypes.c_void_p
        hwnd = u32.GetForegroundWindow()
        pid = wintypes.DWORD()
        if not hwnd or not u32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid)):
            return 0
        return int(pid.value)

    @staticmethod
    def _tail(path: str) -> tuple[str, bool]:
        """The last `TAIL_BYTES` of a text file and whether that is all of it."""
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - TAIL_BYTES))
            raw = fh.read(TAIL_BYTES)
        return raw.decode("utf-8", "replace"), size <= TAIL_BYTES

    def pad(self) -> tuple[str, float]:
        """Pad-Activity's activity.txt and its mtime (epoch seconds)."""
        with open(sbienames.load().data_root + PAD_FILE, encoding="utf-8") as fh:
            text = fh.read(4096)
        return text, os.path.getmtime(sbienames.load().data_root + PAD_FILE)

    def gopher(self) -> tuple[str, bool]:
        """The tail of gopher-watch.log."""
        return self._tail(sbienames.load().data_root + GOPHER_LOG)

    def sunshine(self) -> tuple[str, bool]:
        """The tail of sunshine.log."""
        return self._tail(SUNSHINE_LOG)

    def procs(self) -> list[tuple[int, int, str]]:
        """Every process as `(pid, ppid, image)` (Toolhelp snapshot)."""
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p

        class Entry(ctypes.Structure):
            _fields_ = (
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("pid", wintypes.DWORD),
                ("heap", ctypes.c_size_t),
                ("module", wintypes.DWORD),
                ("threads", wintypes.DWORD),
                ("ppid", wintypes.DWORD),
                ("pri", ctypes.c_long),
                ("flags", wintypes.DWORD),
                ("exe", ctypes.c_wchar * 260),
            )

        snap = k32.CreateToolhelp32Snapshot(2, 0)
        entry, out = Entry(), []
        entry.dwSize = ctypes.sizeof(entry)
        ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(entry))
        while ok:
            out.append((entry.pid, entry.ppid, entry.exe))
            ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(entry))
        k32.CloseHandle(ctypes.c_void_p(snap))
        return out

    def cmdline(self, pid: int) -> str:
        """The command line of `pid` (NtQueryInformationProcess, class 60); "" when unreadable."""
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            nt = ctypes.WinDLL("ntdll")
            size = wintypes.ULONG(0)
            nt.NtQueryInformationProcess(ctypes.c_void_p(handle), 60, None, 0, ctypes.byref(size))
            if not size.value:
                return ""
            buf = ctypes.create_string_buffer(size.value)
            status = nt.NtQueryInformationProcess(
                ctypes.c_void_p(handle), 60, buf, size.value, ctypes.byref(size)
            )
            if status != 0:
                return ""
            length = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ushort))[0]  # UNICODE_STRING.Length
            ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[1]  # .Buffer (after padding)
            return ctypes.wstring_at(ptr, length // 2) if ptr else ""
        finally:
            k32.CloseHandle(ctypes.c_void_p(handle))


class WinOps:  # pragma: no cover  # platform-exclusive: user32, Windows box only
    """`sbieui.WinOps` over user32 / kernel32."""

    def __init__(self) -> None:
        """Load the DLLs."""
        import ctypes
        from ctypes import wintypes

        self.ct, self.wt = ctypes, wintypes
        self.u32 = ctypes.WinDLL("user32", use_last_error=True)
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k32.OpenProcess.restype = ctypes.c_void_p
        self.u32.GetForegroundWindow.restype = ctypes.c_void_p
        self.u32.MonitorFromWindow.restype = ctypes.c_void_p
        self.u32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p,
            wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
        ]  # fmt: skip

    def owner_pid(self, hwnd: int) -> int | None:
        """The pid owning `hwnd`; None when the window is gone."""
        pid = self.wt.DWORD()
        if not self.u32.IsWindow(self.wt.HWND(hwnd)):
            return None
        if not self.u32.GetWindowThreadProcessId(self.wt.HWND(hwnd), self.ct.byref(pid)):
            return None
        return int(pid.value) or None

    def info(self, hwnd: int) -> WinInfo | None:
        """One visible top-level window; never blocks on it (hung -> `hung`, no title).

        The title is asked with SendMessageTimeout(WM_GETTEXT, SMTO_ABORTIFHUNG, 200 ms), never
        a plain title read (which waits for the owner's message loop), and only when
        IsHungAppWindow is false. A window that does not answer in time counts as hung.
        """
        ct, wt, u32 = self.ct, self.wt, self.u32
        h = wt.HWND(hwnd)
        pid = self.owner_pid(hwnd)
        if not pid or not u32.IsWindowVisible(h):
            return None
        rect = wt.RECT()
        u32.GetWindowRect(h, ct.byref(rect))
        w, ht = rect.right - rect.left, rect.bottom - rect.top
        hung = bool(u32.IsHungAppWindow(h))
        title = ""
        if not hung:
            buf = ct.create_unicode_buffer(TITLE_CHARS)
            got = ct.c_size_t(0)
            if u32.SendMessageTimeoutW(
                h, WM_GETTEXT, TITLE_CHARS, buf, SMTO_ABORTIFHUNG, TITLE_TIMEOUT_MS, ct.byref(got)
            ):
                title = buf.value
            else:
                hung = True
        if not title and (w <= 0 or ht <= 0) and not hung:
            return None  # an invisible-in-practice helper window: no title, no size
        cls = ct.create_unicode_buffer(CLASS_CHARS)
        u32.GetClassNameW(h, cls, CLASS_CHARS)
        return WinInfo(hwnd, pid, title, hung, cls.value, w, ht, self._covers_monitor(h, rect))

    def _covers_monitor(self, h: Any, rect: Any) -> bool:
        """True when the window rect covers its whole monitor (a fullscreen app)."""
        ct, wt, u32 = self.ct, self.wt, self.u32

        class MonitorInfo(ct.Structure):
            _fields_ = (
                ("size", wt.DWORD),
                ("monitor", wt.RECT),
                ("work", wt.RECT),
                ("flags", wt.DWORD),
            )

        mon = u32.MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST)
        mi = MonitorInfo(ct.sizeof(MonitorInfo))
        if not mon or not u32.GetMonitorInfoW(ct.c_void_p(mon), ct.byref(mi)):
            return False
        m = mi.monitor
        return bool(
            rect.left <= m.left and rect.top <= m.top and rect.right >= m.right
            and rect.bottom >= m.bottom
        )  # fmt: skip

    def windows(self, budget_s: float) -> WinScan:
        """Visible top-level windows within `budget_s` seconds (`partial` when it ran out)."""
        ct, wt = self.ct, self.wt
        out: list[WinInfo] = []
        state = {"partial": False}
        deadline = time.monotonic() + budget_s
        proto = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def each(hwnd: Any, _lp: Any) -> bool:
            if time.monotonic() > deadline:
                state["partial"] = True
                return False
            win = self.info(int(hwnd))
            if win is not None:
                out.append(win)
            return True

        self.u32.EnumWindows(proto(each), 0)
        return WinScan(out, state["partial"])

    @contextlib.contextmanager
    def hold(self, pid: int) -> Iterator[bool]:
        """Keep a handle on `pid` open so the pid cannot be recycled while it is checked."""
        h = self.k32.OpenProcess(PROCESS_QUERY_LIMITED, False, pid)
        try:
            yield bool(h)
        finally:
            if h:
                self.k32.CloseHandle(self.ct.c_void_p(h))

    def foreground(self) -> int:
        """GetForegroundWindow."""
        return int(self.u32.GetForegroundWindow() or 0)

    def focus(self, hwnd: int) -> None:
        """Best effort; the gate says the user is away."""
        self.u32.SetForegroundWindow(self.wt.HWND(hwnd))

    def send_combo(self, hwnd: int, combo: str) -> bool:
        """SendInput of `combo`, only if `hwnd` is the foreground window at this very instant."""
        ct, wt = self.ct, self.wt
        *mods, key = combo.split("+")
        codes = [MODS[m] for m in mods] + [VK[key] if key in VK else ord(key.upper())]

        class KbdInput(ct.Structure):
            _fields_ = (
                ("type", wt.DWORD),
                ("align", wt.DWORD),  # INPUT's union starts on an 8-byte boundary (x64)
                ("vk", wt.WORD),
                ("scan", wt.WORD),
                ("flags", wt.DWORD),
                ("time", wt.DWORD),
                ("extra", ct.c_size_t),
                ("pad", ct.c_ubyte * 8),
            )

        events = [KbdInput(INPUT_KEYBOARD, 0, c, 0, 0, 0, 0) for c in codes]
        events += [
            KbdInput(INPUT_KEYBOARD, 0, c, 0, KEYEVENTF_KEYUP, 0, 0) for c in reversed(codes)
        ]
        arr = (KbdInput * len(events))(*events)
        if self.foreground() != hwnd:
            return False
        return bool(self.u32.SendInput(len(events), arr, ct.sizeof(KbdInput)) == len(events))


class _Worker:  # pragma: no cover  # platform-exclusive: wraps the child of `spawn_worker`
    """The worker process plus the Job object that bounds it; `why()` explains a death."""

    def __init__(self, proc: Any, job: Any, tail: Any) -> None:
        """Keep the child, its job handle (closing it kills the job) and its stderr tail."""
        self.proc, self.job, self.tail = proc, job, tail
        self.stdin, self.stdout = proc.stdin, proc.stdout

    def kill(self) -> None:
        """Kill the child, then close the job (kill-on-close takes everything else)."""
        self.proc.kill()
        self._close_job()

    def wait(self, timeout: float | None = None) -> Any:
        """Reap the child."""
        return self.proc.wait(timeout)

    def _close_job(self) -> None:
        import ctypes

        job, self.job = self.job, None
        if job is not None:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(job))

    def why(self) -> str:
        """`exit 0x... : <last stderr line>`."""
        err = self.tail.last_line()
        return describe_exit(self.proc.poll()) + (f": {err}" if err else "")


def _job_types() -> tuple[Any, Any]:  # pragma: no cover  # platform-exclusive
    """The ctypes structs of the Job object calls: (Extended limit info, CPU rate info)."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = (
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        )

    class Extended(ctypes.Structure):
        _fields_ = (
            ("Basic", Basic),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        )

    class Cpu(ctypes.Structure):
        _fields_ = (("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD))

    return Extended, Cpu


def _set_job(job: Any, kind: int, obj: Any) -> None:  # pragma: no cover  # platform-exclusive
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
    ]  # fmt: skip
    if not k32.SetInformationJobObject(job, kind, ctypes.byref(obj), ctypes.sizeof(obj)):
        raise OSError(ctypes.get_last_error(), f"SetInformationJobObject({kind})")


def _make_job() -> Any:  # pragma: no cover  # platform-exclusive: Job objects
    """A Job object: kill-on-close, memory cap, hard CPU cap; deliberately NO UI restrictions."""
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = ctypes.c_void_p
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObject")
    extended, cpu_t = _job_types()
    ext = extended()
    ext.Basic.LimitFlags = job_limit_flags(no_children=False)
    ext.ProcessMemoryLimit = ext.JobMemoryLimit = WORKER_MEMORY
    try:
        _set_job(job, JOB_EXTENDED_LIMIT, ext)
        _set_job(job, JOB_CPU_RATE, cpu_t(CPU_ENABLE_HARD_CAP, CPU_RATE))  # no UI limit: W3-Q
    except OSError:
        k32.CloseHandle(ctypes.c_void_p(job))
        raise
    return job


def _forbid_children(job: Any) -> None:  # pragma: no cover  # platform-exclusive: Job objects
    """Second stage: from now on the job may hold exactly this one process (no child processes).

    Not set at start: Add-Type launches csc.exe once, to compile the C# at the first start.
    """
    extended, _ = _job_types()
    ext = extended()
    ext.Basic.LimitFlags = job_limit_flags(no_children=True)
    ext.Basic.ActiveProcessLimit = 1
    ext.ProcessMemoryLimit = ext.JobMemoryLimit = WORKER_MEMORY
    _set_job(job, JOB_EXTENDED_LIMIT, ext)


def _handshake(worker: Any) -> None:  # pragma: no cover  # platform-exclusive: the live child
    """Send `selftest` and wait for its reply: the C# is compiled by then.

    A worker that dies or stays silent is killed and the error carries why (exit code + stderr).
    """
    import threading

    timer = threading.Timer(HANDSHAKE_S, worker.proc.kill)
    timer.start()
    try:
        worker.stdin.write(b'{"op":"selftest"}\n')
        worker.stdin.flush()
        line = worker.stdout.readline(4096)
    except (OSError, ValueError):
        line = b""
    finally:
        timer.cancel()
    if b'"ok":true' not in line.replace(b" ", b"").lower():
        worker.proc.kill()
        worker.proc.wait(2)
        raise OSError(f"worker did not start ({worker.why()})")


def spawn_worker() -> Any:  # pragma: no cover  # platform-exclusive: Job objects, Windows box only
    """Start the UIA worker: MEDIUM integrity, as the boxd user, inside a bounded Job object.

    Order: create suspended -> assign to the job -> resume -> wait for the `selftest` reply (the
    C# is compiled by then, csc.exe is gone) -> forbid child processes in the job. Any failure on
    the way kills the child and raises with the reason. The child gets no handle of ours
    (`close_fds`), so it cannot reach the boxd pipe.
    """
    import ctypes

    job = _make_job()
    proc = subprocess.Popen(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            sbienames.load().data_root + WORKER_PS1,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
        creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW,
    )
    worker = _Worker(proc, job, StderrTail(proc.stderr))
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = ctypes.c_void_p(int(proc._handle))  # type: ignore[attr-defined]  # noqa: SLF001
        if not k32.AssignProcessToJobObject(ctypes.c_void_p(job), handle):
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject")  # noqa: TRY301
        ctypes.WinDLL("ntdll").NtResumeProcess(handle)
        _handshake(worker)
        _forbid_children(job)
    except BaseException:
        worker.kill()
        raise
    return worker
