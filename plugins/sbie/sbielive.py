r"""What Sandboxie actually LOADED, not what the ini file says (live log of the box 2026-12-17).

Sandboxie rejected a rendered ini (System log `SBIE1405 Configuration file error in line N: syntax
error`), silently kept the last good config (the old D: layout) and boxd's startup check, which
reads the FILE, said 0 problems. So boxd also asks the driver:
`SbieApi_QueryConf(section, setting, index, buffer, len)`, an export of SbieDll.dll (Sandboxie
source, core/dll/sbieapi.c; the same call SbieSvc and Sandboxie-Plus use to read a box's config).
It returns the driver's loaded value for one setting index; a status of
STATUS_RESOURCE_NAME_NOT_FOUND (0xC000008B) means "no such index".

The driver returns NT names (`\Device\HarddiskVolume2\Sandbox\Cell_01`, `\REGISTRY\MACHINE\...`)
where the ini says `C:\Sandbox\Cell_01` / `HKEY_LOCAL_MACHINE\...`: `norm_path` makes both sides
comparable (live test 2026-12-18: three false positives on a clean load).

Everything here takes the query and the event-log reader as arguments: tests use fakes.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any

from . import sbieiso, sbienet
from .sbieroots import Roots, RootsError, RootSets

__all__ = [
    "NOT_LOADED",
    "LogUnavailable",
    "check",
    "live_problems",
    "loaded_values",
    "log_problems",
    "net_problems",
    "norm_path",
    "not_loaded",
    "since_iso",
]

NOT_LOADED = "box_config_not_loaded"
# One Closed key that only the current template has: a stale (old) config lacks it.
PROBE_KEY = sbieiso.SERVICE_KEYS[1]  # ...\ControlSet001\Services\Tailscale
MAX_VALUES = 4096  # setting indexes read per key (an endless fake or a broken driver stops here)

Conf = Callable[[str, str, int], str | None]  # (box, setting, index) -> value, None = past the end
DevMap = dict[str, str]  # lower-case NT device name -> drive, {"\\device\\harddiskvolume2": "C:"}
Run = Callable[[list[str]], tuple[int, str]]

_HIVES = (  # registry root aliases -> the kernel name QueryConf may return
    ("hkey_local_machine\\", "\\registry\\machine\\"),
    ("hklm\\", "\\registry\\machine\\"),
    ("hkey_users\\", "\\registry\\user\\"),
    ("hku\\", "\\registry\\user\\"),
)


class LogUnavailable(Exception):  # noqa: N818 - a "cannot tell" signal, not a failure
    """The System event log could not be read (boxd's token may lack the right)."""


def norm_path(value: str, devmap: DevMap | None = None) -> str:
    r"""One comparable form: lower case, NT device -> drive letter, HKLM/HKU -> `\registry\...`."""
    low = value.strip().casefold()
    for dev, letter in (devmap or {}).items():
        if low == dev or low.startswith(dev + "\\"):
            return letter.casefold() + low[len(dev) :]
    for alias, kernel in _HIVES:
        if low.startswith(alias):
            return kernel + low[len(alias) :]
    return low


def loaded_values(conf: Conf, box: str, setting: str) -> list[str]:
    """Every value the driver holds for `box`/`setting`, in index order."""
    out: list[str] = []
    for idx in range(MAX_VALUES):
        val = conf(box, setting, idx)
        if val is None:
            break
        out.append(val)
    return out


def net_problems(conf: Conf, box: str, exceptions: tuple[sbienet.NetExc, ...]) -> list[str]:
    """The LOADED `AllowNetworkAccess` values: only this box's allowlisted `<exe>,y` may allow.

    `*,n` is not demanded here (the file check does): this only refuses a loaded `...,y` that the
    allowlist does not name for this box, and an expected exception that did not load.
    """
    got = loaded_values(conf, box, "AllowNetworkAccess")
    want = {v.casefold() for v in sbienet.lines_for(box, exceptions)}
    seen = {v.replace(" ,", ",").strip().casefold() for v in got}
    out = [
        f"{box}: loaded AllowNetworkAccess={v} is not an allowlisted network exception"
        for v in got
        if v.replace(" ,", ",").strip().casefold() not in want | {sbienet.BLOCK_ALL, "n"}
    ]
    out.extend(f"{box}: loaded config lacks AllowNetworkAccess={v}" for v in sorted(want - seen))
    return out


def live_problems(
    conf: Conf,
    box: str,
    roots: Roots | RootSets,
    devmap: DevMap | None = None,
    exceptions: tuple[sbienet.NetExc, ...] = (),
) -> list[str]:
    """Differences between the LOADED config of `box` and the rendered one (empty = it matches).

    The expected `FileRootPath` is the one of THIS box's root set; `roots` is required (the block
    boxd read from `config.json`), so a caller cannot fall back to a layout nobody configured.
    """
    try:
        want = roots.for_box(box).box(box)
    except RootsError as exc:
        return [f"{box}: {exc}"]
    got = loaded_values(conf, box, "FileRootPath")
    out = []
    if norm_path(want, devmap) not in {norm_path(v, devmap) for v in got}:
        out.append(f"{box}: loaded FileRootPath={got[0] if got else 'none'} want {want}")
    keys = {norm_path(v) for v in loaded_values(conf, box, "ClosedKeyPath")}
    if norm_path(PROBE_KEY) not in keys:
        out.append(f"{box}: loaded config lacks ClosedKeyPath={PROBE_KEY}")
    wrote = [norm_path(v) for v in loaded_values(conf, box, "WriteKeyPath")]
    if not any(sbieiso.CLASSES_NT.match(v) for v in wrote):
        out.append(f"{box}: loaded config lacks WriteKeyPath=\\REGISTRY\\USER\\<user SID>_Classes")
    return out + net_problems(conf, box, exceptions)


def log_problems(events: list[str]) -> list[str]:
    """`SBIE1405` (Sandboxie rejected its ini) in the given System-log messages."""
    return [f"event log: {m.strip()[:120]}" for m in events if "SBIE1405" in m][:2]


def not_loaded(
    conf: Conf,
    boxes: list[str],
    events: Callable[[], list[str]],
    roots: Roots | RootSets,
    devmap: DevMap | None = None,
    note: Callable[[str], object] = lambda _m: None,
    exceptions: tuple[sbienet.NetExc, ...] = (),
) -> list[str]:
    """Event-log errors first, then the loaded-config diff of each box; empty = fine.

    An unreadable event log is NOT a problem (boxd's token may not read it): `note` gets
    `sbie1405_check_unavailable...` and the QueryConf comparison stands alone.
    """
    try:
        out = log_problems(events())
    except LogUnavailable as exc:
        note(f"sbie1405_check_unavailable: {exc}")
        out = []
    for box in boxes:
        out.extend(live_problems(conf, box, roots, devmap, exceptions))
    return out[:6]


def event_messages(run: Run, since_iso: str) -> list[str]:
    """System-log messages mentioning SBIE1405 since `since_iso` (PowerShell, read-only).

    No events is `[]`; a failed query raises `LogUnavailable`.
    """
    script = (
        f"Get-WinEvent -FilterHashtable @{{LogName='System';StartTime=[datetime]'{since_iso}'}} "
        "-ErrorAction Stop | Where-Object { $_.Message -like '*SBIE1405*' } "
        "| Select-Object -First 3 | ForEach-Object { $_.Message -replace '\\s+',' ' }"
    )
    code, text = run(["powershell", "-NoProfile", "-Command", script])
    if code == 0:
        return text.splitlines()
    if "No events were found" in text:
        return []
    raise LogUnavailable(f"exit {code}")


def since_iso(path: str, now: float, mtime: Callable[[str], float] = os.path.getmtime) -> str:
    """When to start reading the log: the ini's last write (a later fix hides an old SBIE1405)."""
    try:
        when = mtime(path)
    except OSError:
        when = now - 86400  # unreadable ini: look a day back
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(when))


def check(
    api: Any,
    since: str,
    run: Run,
    roots: Roots | RootSets,
    devmap: DevMap | None = None,
    note: Callable[[str], object] = lambda _m: None,
    exceptions: tuple[sbienet.NetExc, ...] = (),
) -> list[str]:
    """Boxd's whole live check: every Cell box the driver knows, plus the System log."""
    from .sbiebox import cell_boxes

    return not_loaded(
        api.conf,
        cell_boxes(api.boxes()),
        lambda: event_messages(run, since),
        roots,
        devmap,
        note,
        exceptions,
    )
