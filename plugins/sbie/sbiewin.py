"""The Windows-only half of boxd (slice W1): real `SbieApi` and the real named pipe, over ctypes.

Everything here runs ONLY on Windows, so it is excluded from Linux coverage and proven by the human
live probe in the PR body. The decisions live in `sbiebox` / `sbiepipe` and are fully tested against
fakes; these classes only translate to Win32 and SbieDll.dll calls. Sandboxie names used:
SbieApi_EnumBoxes, SbieApi_EnumProcessEx, SbieApi_QueryProcess (exports of SbieDll.dll) and
`Start.exe /box:<b> /terminate` / `delete_sandbox_silent`. Their exact signatures are *verify*
items for the live probe (design 12 marks every Sandboxie behaviour not yet seen live).

RC7 live log (BOXD_RC7_LIVE_TEST_2026-12-17) fixed here: SbieDll 5.73.8 `SbieApi_EnumProcessEx` is
5-arg `(box, all_sessions, session, ULONG *pids, ULONG *count)` with NO count prefix in `pids`, and
every status is checked (`SbieError` = an error reply, never a silent empty list).
"""

from __future__ import annotations

import ntpath
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

from . import sbienames
from .sbiebox import SbieError
from .sbieflow import G_7Z, G_IN
from .sbiepipe import MAX_INSTANCES, create_failure, pipe_name

if TYPE_CHECKING:
    from collections.abc import Callable

# boxd runs under pythonw.exe (no console): every console child (Start.exe, powershell, schtasks,
# tasklist) would open its own console window on the user's screen without this flag. 0 off Windows.
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

__all__ = [
    "WinBoxRunner",
    "WinPipeOps",
    "WinSbieApi",
    "WsbFirstContact",
    "ps_run",
    "ps_run_cmd",
    "win_firewall",
]

SBIE_DLL = r"C:\Program Files\Sandboxie-Plus\SbieDll.dll"
START_EXE = r"C:\Program Files\Sandboxie-Plus\Start.exe"
STATUS_NAME_NOT_FOUND = 0xC000008B  # QueryConf past the last index of a setting
CONF_BUF = 1024  # WCHARs for one setting value
STATUS_INVALID_CID = 0xC000000B  # QueryProcess on a pid that is in no box (or already gone)
TERMINATE_POLLS = 20  # x 0.25 s: how long a /terminate may take to show in the driver
MAX_PIDS = 512  # the driver's enum buffer: count + at most 511 pids
ALL_SESSIONS = 0xFFFFFFFF  # "which_session" = -1: the current one
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED = 0x1000


def check_rc(name: str, rc: int) -> None:
    """Non-zero `SbieApi_*` status -> `SbieError("<name>: 0x<unsigned status>")`."""
    if rc != 0:
        raise SbieError(f"{name}: {rc & 0xFFFFFFFF:#010x}")


class WinSbieApi:
    """`SbieApi` over SbieDll.dll. The driver is the source of truth for who is in which box."""

    def __init__(
        self,
        dll: Any = SBIE_DLL,
        start: str = START_EXE,
        *,
        run: Any = subprocess.run,
        sleep: Any = time.sleep,
    ) -> None:
        """`dll` = SbieDll.dll's path (or a loaded library); `start` = Sandboxie's Start.exe."""
        import ctypes

        self.ct = ctypes
        self.dll = self._load(dll) if isinstance(dll, str) else dll
        self.start, self.run, self.sleep = start, run, sleep

    def _load(self, path: str) -> Any:  # pragma: no cover  # platform-exclusive: WinDLL
        return self.ct.WinDLL(path)

    def boxes(self) -> list[str]:
        """Every box name the driver knows (sbiebox.cell_boxes filters to Cell_NN).

        `SbieApi_EnumBoxes` returns the next index, negative when there is none: no status code.
        """
        ct, out, idx = self.ct, [], -1
        buf = ct.create_unicode_buffer(34)
        while True:
            idx = self.dll.SbieApi_EnumBoxes(idx, buf)
            if idx < 0:
                return out
            out.append(buf.value)

    def conf(self, box: str, setting: str, index: int) -> str | None:
        """The driver's LOADED value of `setting` #`index` in `box` (None past the last one).

        `SbieApi_QueryConf(section, setting, index, out, len)` of SbieDll.dll: what Sandboxie
        parsed, not what the file says (a rejected ini leaves the old config loaded).
        """
        buf = self.ct.create_unicode_buffer(CONF_BUF)
        rc = self.dll.SbieApi_QueryConf(box, setting, index, buf, CONF_BUF * 2) & 0xFFFFFFFF
        if rc == STATUS_NAME_NOT_FOUND:
            return None
        check_rc("SbieApi_QueryConf", rc)
        return buf.value

    def _pids(self, box: str) -> list[int]:
        """The box's pids: 5-arg EnumProcessEx; a non-zero status is a `SbieError`.

        `count` is IN/OUT: the driver reads it as the buffer CAPACITY (RC12 live log: 0 -> 0 pids,
        512 -> 4), so it starts at MAX_PIDS and comes back as the number of pids written.
        """
        ct = self.ct
        arr, count = (ct.c_ulong * MAX_PIDS)(), ct.c_ulong(MAX_PIDS)
        rc = self.dll.SbieApi_EnumProcessEx(box, False, ALL_SESSIONS, arr, ct.byref(count))
        check_rc("SbieApi_EnumProcessEx", rc)
        return list(arr[: min(count.value, MAX_PIDS)])

    def _query(self, pid: int) -> tuple[str, str] | None:
        """`(box, image)` the driver reports for `pid`; None for a pid in no box (or gone)."""
        ct = self.ct
        box, image, sid = (ct.create_unicode_buffer(n) for n in (34, 96, 96))
        sess = ct.c_ulong()
        rc = self.dll.SbieApi_QueryProcess(ct.c_void_p(pid), box, image, sid, ct.byref(sess))
        if rc & 0xFFFFFFFF == STATUS_INVALID_CID:
            return None
        check_rc("SbieApi_QueryProcess", rc)
        return box.value, image.value

    def box_of(self, pid: int) -> str | None:
        """The box the driver puts `pid` in, None for an unboxed (or gone) process."""
        found = self._query(pid)
        return (found[0] or None) if found else None

    def procs(self, box: str) -> list[dict[str, Any]]:
        """`{pid, ppid, image, start}` of the box's process tree, from the driver (not names).

        `start` is the process's creation time (FILETIME): with the pid it names ONE process, so
        a reused pid number is told from the process boxd recorded.
        """
        ppids = self._ppids()
        return [
            {
                "pid": p,
                "ppid": ppids.get(p, 0),
                "image": (self._query(p) or ("", ""))[1],
                "start": self._start(p),
            }
            for p in self._pids(box)
        ]

    def _start(self, pid: int) -> int:  # pragma: no cover  # platform-exclusive: GetProcessTimes
        """The process's creation time (FILETIME ticks); 0 when it cannot be read."""
        from ctypes import wintypes

        k32 = self.ct.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = self.ct.c_void_p
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED, False, pid)
        if not h:
            return 0
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not k32.GetProcessTimes(self.ct.c_void_p(h), *(self.ct.byref(t) for t in times)):
                return 0
            return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        finally:
            k32.CloseHandle(self.ct.c_void_p(h))

    def _ppids(self) -> dict[int, int]:  # pragma: no cover  # platform-exclusive: Toolhelp32
        from ctypes import wintypes

        ct, k32 = self.ct, self.ct.WinDLL("kernel32", use_last_error=True)

        class Entry(ct.Structure):
            _fields_ = (
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("pid", wintypes.DWORD),
                ("heap", ct.c_size_t),
                ("module", wintypes.DWORD),
                ("threads", wintypes.DWORD),
                ("ppid", wintypes.DWORD),
                ("pri", ct.c_long),
                ("flags", wintypes.DWORD),
                ("exe", ct.c_wchar * 260),
            )

        snap = k32.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
        e, out = Entry(), {}
        e.dwSize = ct.sizeof(e)
        ok = k32.Process32FirstW(snap, ct.byref(e))
        while ok:
            out[e.pid] = e.ppid
            ok = k32.Process32NextW(snap, ct.byref(e))
        k32.CloseHandle(snap)
        return out

    def kill_pid(  # pragma: no cover  # platform-exclusive: OpenProcess/TerminateProcess
        self, box: str, pid: int
    ) -> bool:
        """Hold a handle (so the pid cannot be reused), re-check the box, then terminate."""
        k32 = self.ct.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = self.ct.c_void_p
        h = k32.OpenProcess(PROCESS_TERMINATE | PROCESS_QUERY_LIMITED, False, pid)
        if not h:
            return False
        try:
            if self.box_of(pid) != box:
                return False
            return bool(k32.TerminateProcess(self.ct.c_void_p(h), 1))
        finally:
            k32.CloseHandle(self.ct.c_void_p(h))

    def terminate_box(self, box: str) -> list[int]:
        """`Start.exe /box:<box> /terminate`: the whole tree; returns the pids that REALLY went.

        The driver is asked again after the terminate (it is asynchronous, so a short poll): a pid
        still in the box afterwards is not reported as killed.
        """
        before = self._pids(box)
        self.run(
            [self.start, f"/box:{box}", "/terminate"],
            check=False,
            timeout=60,
            creationflags=NO_WINDOW,
        )
        left = set(self._pids(box))
        for _ in range(TERMINATE_POLLS):
            if not left & set(before):
                break
            self.sleep(0.25)
            left = set(self._pids(box))
        return [p for p in before if p not in left]

    def delete_sandbox(self, box: str) -> None:
        """`delete_sandbox_silent`: wipe the box's contents."""
        self.run(
            [self.start, f"/box:{box}", "delete_sandbox_silent"],
            check=False,
            timeout=300,
            creationflags=NO_WINDOW,
        )


class WinPipeOps:  # pragma: no cover  # platform-exclusive: CreateNamedPipeW, Windows only
    """`PipeOps` over CreateNamedPipeW with a protected DACL and PIPE_REJECT_REMOTE_CLIENTS."""

    def __init__(self, sddl: str, name: str | None = None) -> None:
        """`sddl` comes from `sbiepipe.dacl_sddl`; the pipe name is fixed."""
        import ctypes
        from ctypes import wintypes

        assert sys.platform == "win32"  # noqa: S101
        self.ct, self.wt, self.sddl = ctypes, wintypes, sddl
        self.name = name or pipe_name()
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.adv = ctypes.WinDLL("advapi32", use_last_error=True)
        self.k32.CreateNamedPipeW.restype = ctypes.c_void_p

    def create(self, *, first: bool) -> Any:
        """One server instance; `first` = FIRST_PIPE_INSTANCE (name taken -> PipeTaken)."""
        ct = self.ct

        class SA(ct.Structure):
            _fields_ = (
                ("n", self.wt.DWORD),
                ("sd", ct.c_void_p),
                ("inherit", self.wt.BOOL),
            )

        sd = ct.c_void_p()
        if not self.adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self.sddl, 1, ct.byref(sd), None
        ):
            raise OSError(ct.get_last_error(), "bad pipe DACL")
        sa = SA(ct.sizeof(SA), sd, False)
        flags = 0x3 | (0x00080000 if first else 0)  # PIPE_ACCESS_DUPLEX | FIRST_PIPE_INSTANCE
        mode = 0x0 | 0x0 | 0x8  # BYTE | WAIT | PIPE_REJECT_REMOTE_CLIENTS
        h = self.k32.CreateNamedPipeW(
            self.name, flags, mode, MAX_INSTANCES, 65536, 65536, 0, ct.byref(sa)
        )
        self.ct.WinDLL("kernel32").LocalFree(sd)
        if not h or h == ct.c_void_p(-1).value:
            raise create_failure(self.name, ct.get_last_error(), first=first)
        return h

    def wake(self) -> None:
        """Connect once and hang up: an idle ConnectNamedPipe returns (stop file seen)."""
        try:
            open(self.name, "r+b", buffering=0).close()
        except OSError:
            return  # the loop is not waiting on the pipe (a verb is running): it will see the stop

    def accept(self, handle: Any) -> None:
        """ConnectNamedPipe (a client that connected before this call is fine)."""
        if not self.k32.ConnectNamedPipe(self.ct.c_void_p(handle), None) and (
            self.ct.get_last_error() != 535  # ERROR_PIPE_CONNECTED
        ):
            raise OSError(self.ct.get_last_error(), "ConnectNamedPipe")

    def client_pid(self, handle: Any) -> int:
        """GetNamedPipeClientProcessId."""
        pid = self.wt.ULONG()
        if not self.k32.GetNamedPipeClientProcessId(self.ct.c_void_p(handle), self.ct.byref(pid)):
            raise OSError(self.ct.get_last_error(), "GetNamedPipeClientProcessId")
        return int(pid.value)

    def read_line(self, handle: Any, limit: int) -> bytes | None:
        """Read up to the newline; None past `limit` bytes or on EOF."""
        ct, buf, got = self.ct, bytearray(), self.wt.DWORD()
        one = ct.create_string_buffer(1)
        while len(buf) <= limit:
            if (
                not self.k32.ReadFile(ct.c_void_p(handle), one, 1, ct.byref(got), None)
                or not got.value
            ):
                return None
            if one.raw == b"\n":
                return bytes(buf)
            buf += one.raw
        return None

    def write(self, handle: Any, data: bytes) -> None:
        """WriteFile + FlushFileBuffers."""
        wrote = self.wt.DWORD()
        h = self.ct.c_void_p(handle)
        if not self.k32.WriteFile(h, data, len(data), self.ct.byref(wrote), None):
            raise OSError(self.ct.get_last_error(), "WriteFile")
        self.k32.FlushFileBuffers(h)

    def close(self, handle: Any) -> None:
        """DisconnectNamedPipe + CloseHandle."""
        h = self.ct.c_void_p(handle)
        self.k32.DisconnectNamedPipe(h)
        self.k32.CloseHandle(h)


def ps_run(
    script: str, *args: str, timeout: int = 600
) -> tuple[int, str]:  # pragma: no cover  # platform-exclusive
    """Run `powershell -File script args` with no profile; `(exit code, stdout)`."""
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, *args]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        creationflags=NO_WINDOW,
    )
    return res.returncode, res.stdout


def win_firewall(
    spool: str, task: str | None = None, roots: Any = None
) -> Any:  # pragma: no cover  # platform-exclusive
    """A `Firewall` over the spool: the SYSTEM task (`firewall_task`) makes the rule, not boxd."""
    from .sbieflow import SpoolFirewall

    def trigger() -> None:
        code, out = ps_run_cmd(
            ["schtasks", "/run", "/tn", task or sbienames.load().firewall_task], merge_stderr=True
        )
        if code != 0:
            raise OSError(out.strip()[-120:] or f"schtasks exit {code}")

    return SpoolFirewall(spool, trigger, **({"roots": roots} if roots else {}))


def dos_devices() -> dict[str, str]:  # pragma: no cover  # platform-exclusive: QueryDosDeviceW
    r"""NT device name (lower case) -> drive letter, for QueryConf's NT paths."""
    import ctypes
    import string

    k32 = ctypes.WinDLL("kernel32")
    out: dict[str, str] = {}
    buf = ctypes.create_unicode_buffer(520)
    for letter in string.ascii_uppercase:
        if k32.QueryDosDeviceW(f"{letter}:", buf, 520):
            out[buf.value.casefold()] = f"{letter}:"
    return out


def ps_run_cmd(
    cmd: list[str], timeout: int = 60, *, merge_stderr: bool = False
) -> tuple[int, str]:  # pragma: no cover  # platform-exclusive
    """Run a plain command (no shell); `(exit code, stdout)`; `merge_stderr` appends stderr.

    schtasks prints its reason ("The task is disabled", "Access is denied") on stderr (RC12 W2-W).
    """
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        creationflags=NO_WINDOW,
    )
    return res.returncode, res.stdout + (res.stderr if merge_stderr else "")


CMD_UNSAFE = frozenset('"%^&|<>\r\n\x00')


def boxed_capture_cmd(start: str, box: str, argv: list[str], capture: str) -> str:
    """The command STRING: `Start.exe /box:<box> /wait cmd.exe /s /c "<argv> < NUL > <log> 2>&1"`.

    `Popen(list)` runs `list2cmdline`, which turns the literal outer quotes into backslash-quote;
    cmd.exe then exits 1 at once and no log appears (the boxed 7-Zip never ran). So the line is
    built here and handed to `Popen` as a string. `/s` makes cmd strip exactly the outer pair;
    each argument is quoted on its own. Defence in depth (the RPC already validates ids and
    paths): any argument containing `" % ^ & | < >` or a line break is refused.
    """
    for a in (*argv, capture, box):
        if CMD_UNSAFE & set(a):
            raise ValueError(f"unsafe character in boxed command argument: {a!r}")
    head = subprocess.list2cmdline([start, f"/box:{box}", "/wait", "cmd.exe", "/s", "/c"])
    inner = subprocess.list2cmdline(argv)
    return f'{head} "{inner} < NUL > {subprocess.list2cmdline([capture])} 2>&1"'


def boxed_start_cmd(start: str, box: str, argv: list[str], *, wait: bool) -> list[str] | str:
    r"""What `WinBoxRunner` starts: the exe runs with its own folder as the working directory.

    Start.exe gives the boxed process boxd's own cwd, and the real folder may exist only inside
    the box (`D:\CellApps\..` is stored under the box root, so a host `Popen(cwd=)` cannot name
    it). So the line is `Start.exe /box:<box> [/wait] cmd.exe /s /c "start "" /D <dir> [/wait]
    <argv>"`: cmd runs in the box and `start /D` sets the folder there; `start /wait` hands back
    the exe's own exit code. Without a folder in `argv[0]` (`msiexec`), or with a character in
    `CMD_UNSAFE` (installshield's `/v"..."`), the plain list form is kept, as before.
    """
    plain = [start, f"/box:{box}", *(["/wait"] if wait else []), *argv]
    cwd = ntpath.dirname(argv[0]) if argv else ""
    if not cwd or any(CMD_UNSAFE & set(a) for a in (box, *argv)):
        return plain
    head = subprocess.list2cmdline([start, f"/box:{box}", *(["/wait"] if wait else [])])
    inner = subprocess.list2cmdline(["start", "", "/D", cwd, *(["/wait"] if wait else []), *argv])
    return f'{head} cmd.exe /s /c "{inner}"'


class WinBoxRunner:  # pragma: no cover  # platform-exclusive: Start.exe, Windows only
    r"""`Runner` over `Start.exe /box:<box>`; `box_root` is `<roots>\\<box>`."""

    def __init__(self, api: WinSbieApi, start: str = START_EXE, roots: Any = None) -> None:
        """Share the SbieApi so a timeout can terminate the whole box tree.

        `roots` is boxd's `config.json` roots (`Roots`/`RootSets`: the box's own set decides), or a
        plain dir. It has no built-in layout: boxd passes what the config names, and a config that
        names none never gets this far (`ini_problems` refuses the start).
        """
        self.api, self.start, self.roots = api, start, roots

    def box_root(self, box: str) -> str:
        """The box's FileRootPath."""
        top = self.roots if isinstance(self.roots, str) else self.roots.for_box(box).box_root
        return f"{top}\\{box}"

    def run(
        self,
        box: str,
        argv: list[str],
        timeout: int,
        *,
        wait: bool,
        capture: str | None = None,
        tmp: str | None = None,
    ) -> Any:
        """Start `argv` in the box; wait up to `timeout` s (then terminate the tree) or return.

        `tmp`: created first, then TEMP/TMP of the started process (Start.exe hands its own
        environment to the box). The dir sits in the program's own folder, which the box sees and
        writes to copy-on-write: an Inno installer unpacks its helper DLLs there.
        """
        import os

        from .sbieflow import RunResult

        env = None
        if tmp:
            os.makedirs(tmp, exist_ok=True)
            env = {**os.environ, "TEMP": tmp, "TMP": tmp}

        cmd: list[str] | str = boxed_start_cmd(self.start, box, argv, wait=wait)
        if capture is not None:  # console tool: stdin NUL, output to a file in the box
            cmd = boxed_capture_cmd(self.start, box, argv, capture)  # a STRING: see its docstring
        proc = subprocess.Popen(cmd, creationflags=NO_WINDOW, env=env)
        if not wait:
            return RunResult(None, False, self.api._pids(box))  # noqa: SLF001
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.api.terminate_box(box)
            return RunResult(None, True, [])
        return RunResult(code, False, self.api._pids(box))  # noqa: SLF001


class WsbFirstContact:  # pragma: no cover  # platform-exclusive: WindowsSandbox.exe
    """`FirstContact` over Windows Sandbox: one disposable VM per installer, no network."""

    def __init__(
        self,
        work: str | Callable[[], str],
        guest_script: str,
        exe: str = "WindowsSandbox.exe",
        on_pid: Callable[[int], None] | None = None,
    ) -> None:
        """`work` = host dir for per-run folders; `guest_script` = firstcontact.ps1 on the host.

        `on_pid` hears the pid of each sandbox launcher boxd starts (the input guard's ownership).
        """
        self.work, self.guest_script, self.exe, self.on_pid = work, guest_script, exe, on_pid
        self.limit_s = 600  # `Installer` sets it per item (config fc_*); the guest gets limit.txt
        # `work` may be a function: the dir depends on the cell's root set (`<stage>\\_wsb`)

    def run(self, staged: str, exe_rel: str, argv: list[str], nonce: str) -> str | None:  # noqa: ARG002 - part of the FirstContact interface
        """Boot the sandbox, wait up to `limit_s` + 5 min for report.json, then read it."""
        return self._boot(staged, argv, nonce)[0]

    def extract(
        self, staged: str, archive_rel: str, nonce: str, sevenzip_dir: str
    ) -> tuple[str | None, str | None]:
        r"""Unpack the first volume with the pinned 7-Zip (read-only `C:\SevenZip`) to `C:\Out\x`.

        stdin is an empty file so 7-Zip can never prompt; the host gets the report and the tree.
        """
        import os

        guest_argv = [
            G_7Z + "\\7z.exe",
            "x",
            "-y",
            "-bd",
            "-aoa",
            "-oC:\\Out\\x",
            G_IN + "\\" + archive_rel.replace("/", "\\"),
        ]
        text, out = self._boot(staged, guest_argv, nonce, sevenzip=sevenzip_dir, nostdin=True)
        tree = os.path.join(out, "x")
        return text, (tree if text is not None and os.path.isdir(tree) else None)

    def _boot(
        self,
        staged: str,
        argv: list[str],
        nonce: str,
        *,
        sevenzip: str | None = None,
        nostdin: bool = False,
    ) -> tuple[str | None, str]:
        from .sbieflow import wsb_boot

        return wsb_boot(
            _WinWsbOps(self.exe, self.on_pid),
            self.work() if callable(self.work) else self.work,
            self.guest_script,
            staged,
            argv,
            nonce,
            sevenzip=sevenzip,
            nostdin=nostdin,
            limit_s=self.limit_s,
        )


class _WinWsbOps:  # pragma: no cover  # platform-exclusive: tasklist, taskkill, WindowsSandbox.exe
    """`WsbOps` over `tasklist` / `taskkill` and `WindowsSandbox.exe`."""

    def __init__(self, exe: str, on_pid: Callable[[int], None] | None = None) -> None:
        self.exe, self.on_pid = exe, on_pid

    def running(self) -> set[int]:
        """Pids of every sandbox launcher, client and remote-session process."""
        import csv

        from .sbieflow import WSB_IMAGES

        _code, out = ps_run_cmd(["tasklist", "/FO", "CSV", "/NH"])
        rows = [r for r in csv.reader(out.splitlines()) if len(r) > 1]
        return {int(r[1]) for r in rows if r[0].lower() in WSB_IMAGES and r[1].isdigit()}

    def launch(self, wsb: str) -> Any:
        proc = subprocess.Popen([self.exe, wsb])
        if self.on_pid is not None:
            self.on_pid(proc.pid)
        return proc

    def kill(self, pid: int) -> None:
        ps_run_cmd(["taskkill", "/PID", str(pid), "/T", "/F"])

    def sleep(self, seconds: float) -> None:
        import time

        time.sleep(seconds)

    def now(self) -> float:
        import time

        return time.time()
