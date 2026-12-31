"""W2: the `items` / `install` / `launch` flow, with every outside effect behind an interface.

install = stage (hash) -> Check-Untrusted gate -> detect type -> WINDOWS SANDBOX first contact
-> firewall rules per exe path -> run the silent command in the box -> diff what it wrote outside
its install dir. Only a clean Windows Sandbox result unlocks the Sandboxie run. Each step is a
`Protocol`: tests use fakes, the box uses `sbiewin` (Start.exe, WindowsSandbox.exe, the W0 firewall
helper, Check-Untrusted.ps1).

Isolation, said plainly (no supporter certificate): outbound network is blocked by Windows
Firewall rules per EXACT exe path, which Windows applies to the Sandboxie-visible path AND the copy
under the box root, and which does NOT filter loopback. A boxed process can therefore still reach
localhost services on the box host (streaming host, local web UIs). See the PR body.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import ntpath
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol
from xml.sax.saxutils import escape

from . import sbiearch, sbiecfg, sbieinstall, sbieitems, sbielive, sbienet, sbieroots

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

__all__ = [
    "OK_VERDICTS",
    "WSB_IMAGES",
    "Approvals",
    "Checker",
    "FileApprovals",
    "Firewall",
    "FirstContact",
    "Installer",
    "RunResult",
    "Runner",
    "ScriptChecker",
    "SpoolFirewall",
    "WsbBusy",
    "WsbOps",
    "busy_detail",
    "first_contact_verdict",
    "free_bytes",
    "fw_request_refusal",
    "parse_report",
    "wsb_boot",
    "wsb_config",
]

INSTALL_CAP_S = 30 * 60
G_IN, G_GUEST, G_OUT, G_7Z = "C:\\In", "C:\\Guest", "C:\\Out", "C:\\SevenZip"
LIST_FILES_MAX = 200
SURVIVOR_PATHS_MAX = 20
REASON_MAX = 600
DETAIL_MAX = 900
LIST_KEYS = ("new_services", "new_drivers", "new_tasks", "autoruns")
FC_DEFAULT_S = 10 * 60  # the guest's first-contact limit when boxd sends none (limit.txt)
WSB_MARGIN_S = 5 * 60  # the host waits this much longer than the guest's limit for report.json
WSB_WAIT_S = FC_DEFAULT_S + WSB_MARGIN_S
LAUNCH_SEEN_S = 5.0  # `launch` waits this long for the started exe to show up in the box
LAUNCH_POLL_S = 0.5
FW_WAIT_S = 30.0
# install verdicts that mean it worked; any other answers `ok: false` (verdict + detail stay)
OK_VERDICTS = frozenset(
    {"installed", "installed_postinstall_failed", "manual_started", "needs_reboot"}
)
WIDE_BOMS = {b"\xff\xfe": "utf-16-le", b"\xfe\xff": "utf-16-be"}  # a UTF-16 Inno log
INNO_LOG_MAX = 1 << 20  # the tail of the Inno log boxd reads back
INNO_TAIL = 400  # characters of it shown as a failed install's detail
WSB_IMAGES = ("windowssandbox.exe", "windowssandboxclient.exe", "windowssandboxremotesession.exe")
VERDICT_LINE = re.compile(r"(?:VERDICT:\s*)?(PASS|REVIEW|FAIL)", re.IGNORECASE)
# Check-Untrusted's `  DETECTION: <threat> :: <file>` lines (and the earlier-detection variant)
DETECTION_LINE = re.compile(r"(?:EARLIER )?DETECTION(?: of the missing file)?:\s*(.+?)\s+::\s*(.*)")
DETECTION_NAMES_MAX = 5
FW_BOX = re.compile(r"Cell_([0-9]{2})")
FW_PLAIN = re.compile(r"[A-Za-z0-9._ ()\[\]+,'&!#@%=~\\:-]{1,400}")


def _human() -> str:
    """How operator strings name the human who approves: CCT_HUMAN_NAME, else "the human"."""
    return (os.environ.get("CCT_HUMAN_NAME") or "").strip() or "the human"


class WsbBusy(Exception):  # noqa: N818 - a refusal signal, not an error condition
    """An old Windows Sandbox instance is still up (WSB is single-instance): refuse `wsb_busy`."""


class Checker(Protocol):
    """Check-Untrusted.ps1 over a staged dir."""

    def verdict(self, staged: str) -> tuple[str, str]:
        """`(word, reason)`: word is `PASS`, `REVIEW` or `FAIL` (a crash or odd output is FAIL).

        `reason` is the text the user needs to see: Check-Untrusted's lines before its verdict line,
        or why the checker did not run. Empty when there is nothing to say.
        """


class Approvals(Protocol):
    """The user's OK for a REVIEW item (a marker only a human writes)."""

    def write_review(self, item: str, item_sha256: str, text: str) -> str:
        """Write the reasons to read before OKing; returns the file path (OSError if unwritable)."""

    def approved(self, item: str, item_sha256: str) -> bool:
        """True when the user OKed exactly this item with exactly these files (`manifest_sha`)."""

    def fc_approved(self, item: str, item_sha256: str) -> bool:
        """True when the user accepts a first contact of exactly these files that only timed out."""


class FirstContact(Protocol):
    """The Windows Sandbox step: an unknown installer runs here BEFORE any Sandboxie box."""

    def run(self, staged: str, exe_rel: str, argv: list[str], nonce: str) -> str | None:
        r"""Run `argv` (guest paths: `C:\\In\\...`) in Windows Sandbox; the report JSON or None."""

    def extract(
        self, staged: str, archive_rel: str, nonce: str, sevenzip_dir: str
    ) -> tuple[str | None, str | None]:
        r"""Extract `archive_rel` (first volume) in Windows Sandbox with the pinned 7-Zip.

        The guest sees `staged` as `C:\\In` and `sevenzip_dir` as `C:\\SevenZip`, both read-only.
        Returns `(report JSON, host dir holding the extracted tree)`; `(None, None)` on failure.
        """


class Firewall(Protocol):
    """An in+out block rule per exact exe path, made by the privileged helper (never by boxd)."""

    def block(self, box: str, exe_path: str) -> None:
        """Add the rule (idempotent); raises OSError on any refusal, failure or missing answer."""

    def internet_only(self, box: str, exe_path: str) -> None:
        """For an allowlisted (box, path) only: the block-all becomes LAN/tailnet/loopback-only."""


class WsbOps(Protocol):
    """The host calls `wsb_boot` needs; the box wires `tasklist`/`taskkill`/`WindowsSandbox.exe`."""

    def running(self) -> set[int]:
        """Pids of every WindowsSandbox / WindowsSandboxClient / WindowsSandboxRemoteSession."""

    def launch(self, wsb: str) -> Any:
        """Start `WindowsSandbox.exe <wsb>`; the handle has `terminate()`."""

    def kill(self, pid: int) -> None:
        """Kill one pid (and its children)."""

    def sleep(self, seconds: float) -> None:
        """Wait."""

    def now(self) -> float:
        """Seconds, any epoch."""


@dataclass(frozen=True)
class RunResult:
    """What running a command in a box gave."""

    exit_code: int | None
    timed_out: bool
    pids: list[int]


class Runner(Protocol):
    """`Start.exe /box:<box>` for the real thing."""

    def run(
        self,
        box: str,
        argv: list[str],
        timeout: int,
        *,
        wait: bool,
        capture: str | None = None,
        tmp: str | None = None,
    ) -> RunResult:
        r"""Run `argv` in `box`; on timeout terminate the whole box tree.

        `tmp` (a directory the runner creates first): TEMP and TMP of the started process. Without
        it the process inherits boxd's own environment (an Inno installer extracted its helper DLL
        into `C:\Windows\TEMP` on the box host and could not load it).

        `capture` (a path in the box's view): stdin is NUL and stdout+stderr go to that file, so a
        console tool can neither prompt nor hang on input.
        """

    def box_root(self, box: str) -> str:
        r"""The box's FileRootPath on the host (`<box_root>\\Cell_nn`)."""


def wsb_config(
    host_stage: str,
    host_out: str,
    host_guest: str,
    mem_mb: int = 4096,
    sevenzip: str | None = None,
) -> str:
    r"""The `.wsb` for first contact: no network, no clipboard/audio/video/printer, stage read-only.

    Only the out folder is writable. The guest script is mapped read-only from a SEPARATE folder.
    `sevenzip` (the pinned console dir) is mapped read-only at `C:\SevenZip` for the archive case.
    """

    def folder(host: str, guest: str, ro: bool) -> str:
        return (
            f"<MappedFolder><HostFolder>{escape(host)}</HostFolder>"
            f"<SandboxFolder>{guest}</SandboxFolder><ReadOnly>{str(ro).lower()}</ReadOnly>"
            "</MappedFolder>"
        )

    return (
        "<Configuration><VGpu>Disable</VGpu><Networking>Disable</Networking>"
        "<ClipboardRedirection>Disable</ClipboardRedirection><AudioInput>Disable</AudioInput>"
        "<VideoInput>Disable</VideoInput><PrinterRedirection>Disable</PrinterRedirection>"
        f"<ProtectedClient>Enable</ProtectedClient><MemoryInMB>{mem_mb}</MemoryInMB>"
        f"<MappedFolders>{folder(host_stage, G_IN, True)}"
        f"{folder(host_guest, G_GUEST, True)}{folder(host_out, G_OUT, False)}"
        f"{folder(sevenzip, G_7Z, True) if sevenzip else ''}"
        "</MappedFolders><LogonCommand><Command>powershell -NoProfile -ExecutionPolicy Bypass "
        "-File C:\\Guest\\firstcontact.ps1</Command></LogonCommand></Configuration>"
    )


def _survivor_paths(v: object) -> list[str] | None:
    """Up to 20 guest paths, cleaned; `{}` is PowerShell 5.1's empty list; anything else is None."""
    if v == {}:
        return []
    if not isinstance(v, list) or len(v) > SURVIVOR_PATHS_MAX:
        return None
    return [_clean(x, 260) for x in v] if all(isinstance(x, str) for x in v) else None


def parse_report(text: str | None, nonce: str) -> dict[str, Any] | None:
    r"""Strictly validate the guest report; None for anything off (a bad report is never clean).

    The nonce ties a report to THIS run (no stale or foreign file is read). It does not prove who
    wrote it: the installer runs in the same guest and can read `C:\Guest\nonce.txt`, so a setup
    that knows this scheme can write a clean report itself. First contact is a heuristic against
    generic malware, never a gate against a targeted one (docs/SBIE-ISOLATION.md).
    """
    try:
        rep = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(rep, dict) or rep.get("nonce") != nonce:
        return None
    for key in LIST_KEYS:
        v = rep.get(key)
        if v == {}:  # Windows PowerShell 5.1 writes an empty list as `{}` (RC7 live log J)
            v = rep[key] = []
        if not isinstance(v, list) or len(v) > 100 or not all(isinstance(x, str) for x in v):
            return None
    paths = _survivor_paths(rep.get("survivor_paths", []))
    rep["survivor_paths"] = paths
    counts = [rep.get(k) for k in ("net_attempts", "defender_detections", "survivors")]
    if paths is None or not all(
        isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in counts
    ):
        return None
    code = rep.get("exit_code")
    if (code is not None and not _is_int(code)) or not isinstance(rep.get("timed_out"), bool):
        return None
    return rep if isinstance(rep.get("start_error", ""), str) else None


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _clean(text: str, limit: int = 120) -> str:
    """Printable ASCII only and short: guest and script output shown as `detail`."""
    return re.sub(r"[^\x20-\x7e]", "?", text)[:limit]


def _av_detail(exc: OSError) -> str:
    """Fixed sentence plus the relative file, never the OS text (it names the quarantine dir)."""
    rel = exc.rel if isinstance(exc, sbieitems.StageAvError) else ""
    return _clean("blocked by antivirus while staging" + (f" {rel}" if rel else ""))


def _start_failure(rep: dict[str, Any] | None) -> dict[str, Any] | None:
    """The installer never started in the guest: `exit_code` null without a timeout (log I)."""
    if rep is None or not (
        rep.get("start_failed") is True or (rep["exit_code"] is None and not rep["timed_out"])
    ):
        return None
    return {"ok": False, "error": "start_failed", "detail": _clean(str(rep.get("start_error", "")))}


def _wsb_dirs(root: str, nonce: str) -> tuple[str, str, str]:
    run_dir = os.path.join(root, nonce)
    return run_dir, os.path.join(run_dir, "guest"), os.path.join(run_dir, "out")


def wsb_boot(
    ops: WsbOps,
    work: str,
    guest_script: str,
    staged: str,
    argv: list[str],
    nonce: str,
    *,
    sevenzip: str | None = None,
    nostdin: bool = False,
    limit_s: int = FC_DEFAULT_S,
) -> tuple[str | None, str]:
    r"""One Windows Sandbox run: `(report text or None, host out dir)`.

    Refuses `WsbBusy` while ANY old sandbox process is up. The guest writes the report and just
    ends (no `Stop-Computer`, whose lost-connection dialog blocked the next run, RC7 log K); the
    host then closes every sandbox process that appeared since the launch, report or not.
    `limit_s` = how long the guest lets the installer or extraction run (`C:\Guest\limit.txt`;
    the guest script defaults to 10 min without it); the host waits `limit_s + WSB_MARGIN_S`.
    """
    before = ops.running()
    if before:
        raise WsbBusy(",".join(str(p) for p in sorted(before)))
    run_dir, guest, out = _wsb_dirs(work, nonce)
    os.makedirs(guest)
    os.makedirs(out)
    shutil.copy(guest_script, os.path.join(guest, "firstcontact.ps1"))
    for name, body in (("argv.json", json.dumps(argv)), ("nonce.txt", nonce)):
        with open(os.path.join(guest, name), "w", encoding="utf-8") as fh:
            fh.write(body)
    with open(os.path.join(guest, "limit.txt"), "w", encoding="utf-8") as fh:
        fh.write(str(int(limit_s)))
    if nostdin:
        open(os.path.join(guest, "nostdin"), "w", encoding="utf-8").close()
    wsb = os.path.join(run_dir, "fc.wsb")
    with open(wsb, "w", encoding="utf-8") as fh:
        fh.write(wsb_config(staged, out, guest, sevenzip=sevenzip))
    report = os.path.join(out, "report.json")
    proc = ops.launch(wsb)
    try:
        end = ops.now() + limit_s + WSB_MARGIN_S
        while ops.now() < end and not (os.path.exists(report) and os.path.getsize(report) > 0):
            ops.sleep(5)
        text = None
        if os.path.exists(report):
            with open(report, encoding="utf-8-sig") as fh:
                text = fh.read(65536)
    finally:
        proc.terminate()
        for pid in sorted(ops.running() - before):
            ops.kill(pid)
    return text, out


def first_contact_verdict(rep: dict[str, Any] | None) -> str:
    """`clean` only for a valid report: no timeout, driver, service, task, autorun or detection."""
    if rep is None or rep["timed_out"]:
        return "dirty"
    if any(rep[k] for k in LIST_KEYS) or rep["defender_detections"] or rep["survivors"]:
        return "dirty"
    return "clean"


def dirty_reason(rep: dict[str, Any] | None, out_ok: bool = True) -> str:
    """Which condition made a first contact dirty: the first that trips, in the verdict's order.

    `timed_out` | `no_report` (no valid report, or the extraction left no out dir) | `lists`
    (driver, service, task or autorun) | `defender` | `survivors`; `''` for a clean run.
    """
    if rep is not None and rep["timed_out"]:
        return "timed_out"
    if rep is None or not out_ok:
        return "no_report"
    if any(rep[k] for k in LIST_KEYS):
        return "lists"
    if rep["defender_detections"]:
        return "defender"
    return "survivors" if rep["survivors"] else ""


@dataclass(frozen=True)
class _Tree:
    r"""A tree of files.

    `host` is where boxd reads it, `view` the box's path, `fc` the dir that Windows Sandbox maps
    as `C:\In` for this tree (for the staged item it is `host` itself).
    """

    host: str
    view: str
    fc: str
    # the refusal if the approved staged copy changed (the staged tree only, not box trees)
    recheck: Callable[[], dict[str, Any] | None] = lambda: None


def free_bytes(path: str) -> int:
    """Free bytes on the disk holding `path` (or its nearest existing parent)."""
    while not os.path.exists(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    return shutil.disk_usage(path).free


def busy_detail(running: Mapping[str, str]) -> str:
    """`install <item> into <box> since <time>`: why a verb answers `busy` during an install."""
    return f"install {running['item']} into {running['box']} since {running['since']}"


def _sz(entry: dict[str, object]) -> int:
    size: Any = entry["size"]
    return int(size)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


class Installer:
    """The W2 verbs. One install at a time (`busy`); every refusal is a plain error code."""

    def __init__(
        self,
        *,
        source: str,
        stage_root: str,
        checker: Checker,
        approvals: Approvals,
        first_contact: FirstContact,
        firewall: Firewall,
        runner: Runner,
        out_root: str,
        config: sbiecfg.BoxdConfig | None = None,
        make_unpacker: Callable[[str], sbiearch.Unpacker] | None = None,
        sha_of: Callable[[str], str] = _sha256_file,
        free_of: Callable[[str], int] = free_bytes,
        live_check: Callable[[str], list[str]] | None = None,
        procs: Callable[[str], list[dict[str, Any]]] | None = None,
        on_launch: Callable[[str], None] | None = None,
        holding: Callable[[str], contextlib.AbstractContextManager[None]] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        r"""Wire the flow. `source` = the quarantine dir ('' = unset), `stage_root` = host stage.

        `config` holds the stage cap, the free-space floor and the pinned 7-Zip;
        `make_unpacker(log_dir)` builds the boxed 7-Zip runner (None: archives are refused).
        `live_check(box)` lists how the driver's LOADED config differs from the rendered one
        (sbielive); any difference refuses the install `box_config_not_loaded`.
        `procs(box)` lists `{pid, ppid, image}` of the box; `launch` polls it (with `sleep`/`now`)
        for the started exe; `on_launch(box)` runs just before the start; `holding(box)` is a
        context manager that marks the start (and what it spawns) as boxd's, not the user's own.
        Without `procs` `launch` reports whatever pids the runner saw. `wall` is the clock of
        `running()`'s `since`.
        """
        self.source, self.stage_root, self.out_root = source, stage_root, out_root
        self.checker, self.approvals = checker, approvals
        self.fc, self.fw, self.runner = first_contact, firewall, runner
        self.cfg = config or sbiecfg.BoxdConfig()
        self.make_unpacker = make_unpacker
        self.lock = threading.Lock()
        self.sha_of, self.free_of = sha_of, free_of
        self.live_check = live_check
        self.procs, self.sleep, self.now = procs, sleep, now
        self.on_launch = on_launch
        self.holding = holding or (lambda _box: contextlib.nullcontext())
        self.wall = wall
        # what `running()` shows; guarded by its own lock, because other pipe threads read it
        # (status, the busy answers) while the install thread writes the phase
        self._state_lock = threading.Lock()
        self._running: dict[str, str] | None = None

    def running(self) -> dict[str, str] | None:
        """`{box, item, since, phase}` of the install in flight (a copy), None when idle.

        `phase` is staging (copy, hash, check), first_contact (Windows Sandbox), unpack (7-Zip
        listing and box extraction) or install (the installer run in the box).
        """
        with self._state_lock:
            return dict(self._running) if self._running else None

    def _phase(self, name: str) -> None:
        with self._state_lock:
            if self._running:  # no-op outside an install (a direct call of a step in a test)
                self._running["phase"] = name

    def items(self) -> dict[str, Any]:
        """The `items` verb: `{id, name, size}`; `install` takes the id (refused without a source).

        With root sets each item also says `use_cells` (the cell ranges its size belongs in) and the
        reply lists the sets (`root_sets`: cells, disk, size bounds; never a host path).
        """
        if not self.source:  # no quarantine dir in config.json: not configured, nothing to list
            return {"ok": False, "error": "quarantine_unset"}
        items = sbieitems.list_items(self.source)
        sets = self._sets()
        if sets is None:  # one set (or none at all): nothing to say per cell range
            return {"ok": True, "items": items}
        items = [{**i, "use_cells": sets.use_cells(_sz(i) / sbieroots.GB)} for i in items]
        return {"ok": True, "items": items, "root_sets": sets.info()}

    def _sets(self) -> sbieroots.RootSets | None:
        """The root sets, or None for a one-set config (`Roots`) and one that names no roots."""
        return self.cfg.roots if isinstance(self.cfg.roots, sbieroots.RootSets) else None

    def _roots(self, box: str) -> sbieroots.Roots:
        """The roots of THIS box's set (a single `Roots` covers every box)."""
        roots = self.cfg.roots
        if roots is None:  # boxd refuses to start on such a config (ini_problems)
            raise sbieroots.RootsError(f"{box[:12]}: config.json names no roots")
        return roots.for_box(box)

    def _stage_root(self, box: str) -> str:
        """The stage dir of this box's set; the injected one when `roots` is a single object."""
        return self.stage_root if self._sets() is None else self._roots(box).stage_root

    def install(self, item: str, box: str, mode: str) -> dict[str, Any]:
        """The `install` verb (the caller already checked the box and the idle gate)."""
        if not self.source:  # not configured: no install is attempted, nothing is copied
            return {"ok": False, "error": "quarantine_unset"}
        if sbienet.box_has(box, self.cfg.network_exceptions):
            why = "this box has an internet exception: nothing else may be installed into it"
            return {"ok": False, "error": "box_has_netexc", "detail": why}
        if not self.lock.acquire(blocking=False):
            now = self.running()
            return {"ok": False, "error": "busy", **({"detail": busy_detail(now)} if now else {})}
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.wall()))
        with self._state_lock:
            self._running = {"box": box, "item": item, "since": since, "phase": "staging"}
        try:
            bad = self.live_check(box) if self.live_check else []
            if bad:
                reply = {"ok": False, "error": sbielive.NOT_LOADED, "detail": "; ".join(bad)}
                return self._scrub(reply, box)
            if self._sets() is not None:
                try:
                    self._roots(box)
                except sbieroots.RootsError as exc:  # root sets, and none covers this box
                    return {"ok": False, "error": "no_such_box", "detail": str(exc)}
            return self._scrub(self._install(item, box, mode), box)
        finally:
            with self._state_lock:
                self._running = None
            self.lock.release()

    def _scrub(self, reply: dict[str, Any], box: str) -> dict[str, Any]:
        """No host path in any `detail` (W2b: the real quarantine dir never leaves boxd).

        Replaces the quarantine, stage, out and box roots and any UNC path, whoever wrote the text.
        """
        detail = reply.get("detail")
        if not isinstance(detail, str):
            return reply
        out = self.out_root if self._sets() is None else self._roots(box).wsb
        roots = (self.source, self._stage_root(box), out, self.runner.box_root(box))
        pats = [r"\\\\[^\s'\"]*"]  # any UNC path, as text or JSON-escaped
        for root in filter(None, roots):
            plain = root.replace("/", "\\")
            pats += [
                re.escape(v) + r"[^\s'\"]*"
                for v in {plain, plain.replace("\\", "\\\\"), plain.replace("\\", "/")}
            ]
        pat = "|".join(pats)
        return {**reply, "detail": _clean(re.sub(pat, "<path>", detail), DETAIL_MAX)}

    @staticmethod
    def _fc_marker(item: str, sha: str, rep: dict[str, Any] | None) -> str | None:
        """The marker name the user can create, only when the timeout is the report's ONLY fault."""
        if rep is None or not rep["timed_out"]:
            return None
        if any(rep[k] for k in LIST_KEYS) or rep["defender_detections"] or rep["survivors"]:
            return None
        return f"{item}.{sha}.fc-ok"

    def _fc_gate(
        self, item: str, sha: str, rep: dict[str, Any] | None, seen: bool, t0: float
    ) -> tuple[dict[str, Any] | None, str]:
        """`(refusal, note)`: dirty refuses, unless the user's marker accepts a timeout."""
        if first_contact_verdict(rep) == "clean":
            return None, ""
        marker = self._fc_marker(item, sha, rep)
        if marker is None or not self.approvals.fc_approved(item, sha):
            hint = (
                {"hint": f"only timed_out: {_human()} can approve with marker {marker}"}
                if marker
                else {}
            )
            brief = self._fc_brief(rep, seen, t0, None)
            return {"ok": False, "error": "first_contact_dirty", "report": brief, **hint}, ""
        return None, f"first_contact: timed_out, accepted by {_human()}'s marker {marker}"

    def _fc_brief(
        self, rep: dict[str, Any] | None, seen: bool, t0: float, out_dir: bool | None
    ) -> dict[str, Any]:
        """`_brief` with this run's numbers: the limit the guest got and the seconds it took."""
        limit = int(getattr(self.fc, "limit_s", FC_DEFAULT_S))
        return _brief(
            rep,
            limit_s=limit,
            elapsed_s=max(0, int(self.now() - t0)),
            report_seen=seen,
            out_dir=out_dir,
        )

    def _note_cell(self, box: str) -> None:
        """Tell an excusing first-contact wrapper which cell this run is for."""
        if hasattr(self.fc, "cell"):
            self.fc.cell = box

    def _install(self, ident: str, box: str, mode: str) -> dict[str, Any]:
        staged = self._stage(ident, box)
        if isinstance(staged, dict):
            return staged
        iid, dst, pick, (sha, item_sha), renamed, size, manifest = staged
        recheck = functools.partial(self._recheck, dst, manifest)
        reply = self._run_staged(box, mode, iid, dst, pick, sha, item_sha, size, recheck)
        return {**reply, "renamed": renamed} if renamed else reply

    def _run_staged(  # noqa: PLR0911, PLR0915
        self,
        box: str,
        mode: str,
        iid: str,
        dst: str,
        pick: sbieitems.Pick,
        sha: str,
        item_sha: str,
        size: int,
        recheck: Callable[[], dict[str, Any] | None],
    ) -> dict[str, Any]:
        """Check, unpack and run what `_stage` staged (`size` = the item's bytes, for the limit).

        `sha` = the picked file's sha256 (reported), `item_sha` the whole item's (the OK's).
        """
        skipped = list(pick.skipped)  # the other setups (DLC), relative paths; never the picked one
        gate = self._check(iid, dst, sha, item_sha)
        if gate:
            return gate
        roots = self._roots(box)
        target = f"{roots.apps_root}\\{iid}"
        if hasattr(self.fc, "limit_s"):  # the guest's limit grows with the item (first_contact.ps1)
            self.fc.limit_s = self.cfg.fc_limit_s(size)
        staged = _Tree(dst, f"{roots.stage_root}\\{iid}", dst, recheck)
        got = self._resolve(box, staged, pick, target, 1, sha)
        if isinstance(got, dict):
            return got
        tree, pick, detected = got
        rel_view = pick.rel.replace("/", "\\")
        exe_view = f"{tree.view}\\{rel_view}"
        exe_host = os.path.join(tree.host, *pick.rel.split("/"))
        if tree.fc != tree.host:  # unpacked: the guest's copy must be the very bytes the box has
            sha = self.sha_of(exe_host)
            if sha != self.sha_of(os.path.join(tree.fc, *pick.rel.split("/"))):
                return {"ok": False, "error": "extract_mismatch"}
        kind = "manual" if mode == "manual" else detected
        inno_log = f"{self._roots(box).log_dir(target)}\\{sbieitems.INNO_LOG}"
        argv = sbieinstall.command(kind, exe_view, target, inno_log)
        nonce = secrets.token_hex(8)
        guest = sbieinstall.command(kind, G_IN + "\\" + rel_view, "C:\\Target")
        self._note_cell(box)
        self._phase("first_contact")
        t0 = self.now()
        try:
            text = self.fc.run(tree.fc, pick.rel, guest, nonce)
        except WsbBusy as exc:
            return {"ok": False, "error": "wsb_busy", "detail": _clean(str(exc))}
        rep = parse_report(text, nonce)
        failed = _start_failure(rep)
        if failed:
            return failed
        refusal, fc_note = self._fc_gate(iid, item_sha, rep, text is not None, t0)
        if refusal:
            return refusal
        net = int(rep["net_attempts"]) if rep else 0
        if unblocked := self._block(box, exe_view):
            return unblocked
        root = self.runner.box_root(box)
        self._phase("install")
        before = sbieitems.written_paths(root)
        self._make_log_dir(kind, root, inno_log)
        tmp = f"{target}\\_tmp"
        res = self._run_checked(box, argv, tree, recheck, wait=mode != "manual", tmp=tmp)
        if isinstance(res, dict):
            return res
        outside = sbieitems.outside_dir_diff(before, sbieitems.written_paths(root), target)
        verdict = (
            "manual_started"
            if mode == "manual"
            else sbieitems.classify(
                exit_code=res.exit_code, timed_out=res.timed_out, outside=outside, net=net
            )
        )
        verdict, log, extra = self._inno_verdict(
            kind, root, target, inno_log, verdict, res.exit_code
        )
        failed = {}
        if verdict not in OK_VERDICTS:  # the install did not work: ok:false, verdict + detail stay
            code = "no exit code" if res.exit_code is None else f"exit code {res.exit_code}"
            tail = f" | inno log tail: {_clean(log[-INNO_TAIL:], INNO_TAIL)}" if log else ""
            failed = {
                "error": "install_failed",
                "detail": f"{verdict}: the installer ended with {code}{tail}",
            }
        return {
            **failed,
            **extra,
            **({"first_contact": fc_note} if fc_note else {}),
            "ok": verdict in OK_VERDICTS,
            "verdict": verdict,
            "kind": kind,
            "installer": pick.rel,
            "sha256": sha,
            "exit_code": res.exit_code,
            "pids": res.pids,
            "outside": outside,
            "target": target,
            **({"skipped_installers": skipped} if skipped else {}),
        }

    @staticmethod
    def _recheck(dst: str, manifest: dict[str, dict[str, object]]) -> dict[str, Any] | None:
        """Hash the staged copy again; refuse `staged_changed` when it is not what was OKed."""
        changes = sbieitems.staged_changes(dst, manifest)
        return {"ok": False, "error": "staged_changed", "detail": changes} if changes else None

    def _run_checked(
        self,
        box: str,
        argv: list[str],
        tree: _Tree,
        recheck: Callable[[], dict[str, Any] | None],
        *,
        wait: bool,
        tmp: str,
    ) -> RunResult | dict[str, Any]:
        """Run the installer, but only from files that are still what was checked."""
        if changed := recheck() or self._unpacked_changed(tree):
            return changed
        try:
            return self.runner.run(box, argv, sbieinstall_cap(), wait=wait, tmp=tmp)
        except OSError as exc:  # e.g. the box may not read a 0700 stage folder
            why = f"the box could not run it: {exc.strerror or type(exc).__name__}"
            return {"ok": False, "error": "start_failed", "detail": _clean(why)}

    @staticmethod
    def _unpacked_changed(tree: _Tree) -> dict[str, Any] | None:
        """For an unpacked tree: the box's copy must be what the first contact unpacked."""
        if tree.fc == tree.host:  # the staged item itself: `recheck` covers it
            return None
        changes = sbieitems.unpacked_changes(tree.host, tree.fc)
        return {"ok": False, "error": "extract_mismatch", "detail": changes} if changes else None

    @staticmethod
    def _make_log_dir(kind: str, root: str, view: str) -> None:
        """An Inno setup's `/LOG=` fails on a missing dir: make it (a failure shows as no log)."""
        if kind == "inno":
            with contextlib.suppress(OSError):
                os.makedirs(os.path.dirname(sbiearch.box_host_path(root, view)), exist_ok=True)

    def _inno_verdict(
        self, kind: str, root: str, target: str, view: str, verdict: str, code: int | None
    ) -> tuple[str, str, dict[str, Any]]:
        """`(verdict, log tail, extra reply keys)`: a post-install `[Run]` crash is recovered."""
        log = self._inno_log(root, view) if kind == "inno" else ""
        if verdict != "silent_failed" or not log:
            return verdict, log, {}
        extra = self._postinstall_crash(root, target, log, code)
        return ("installed_postinstall_failed" if extra else verdict), log, extra

    @staticmethod
    def _inno_log(root: str, view: str) -> str:
        """The tail of the Inno log the setup wrote in the box ('' when it wrote none).

        Real Inno logs are UTF-8 with a BOM and CRLF line ends (UTF-16 with a BOM is read too):
        decoded without the BOM and with every line end turned into LF, before any regex.
        """
        try:
            with open(sbiearch.box_host_path(root, view), "rb") as fh:
                head = fh.read(2)
                size = fh.seek(0, os.SEEK_END)
                codec = WIDE_BOMS.get(head)
                start = max(2 if codec else 0, size - INNO_LOG_MAX)
                fh.seek(start - start % 2 if codec else start)
                raw = fh.read()
        except OSError:
            return ""
        text = raw.decode(codec or "utf-8-sig", "replace")
        return text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")

    def _postinstall_crash(
        self, root: str, target: str, log: str, code: int | None
    ) -> dict[str, Any]:
        """A setup that died AFTER its logged successful install, with the program in place.

        `{}` (fail closed) unless the Inno log says the install succeeded (Inno's own log line)
        AND an exe that is not an uninstaller is in the target. Else the warning + files.
        """
        last = sbieitems.inno_postinstall(log)
        if last is None:
            return {}
        try:
            files = sbieitems.scan_installed(sbiearch.box_host_path(root, target))
        except (OSError, StageErrors):
            return {}
        if sbieitems.app_exe(files) is None:
            return {}
        prefix = target.rsplit("\\", 1)[-1]
        rels = sorted(files, key=lambda r: (not r.lower().endswith(".exe"), -_sz(files[r]), r))
        return {
            "warning": _clean(
                f"the setup ended with exit code {code} after its logged successful install; "
                f"last log line: {last}",
                DETAIL_MAX,
            ),
            "files": [f"{prefix}/{r}" for r in rels[:LIST_FILES_MAX]],
            "truncated": len(rels) > LIST_FILES_MAX,
        }

    def _stage(  # noqa: PLR0911
        self, ident: str, box: str
    ) -> (
        tuple[
            str,
            str,
            sbieitems.Pick,
            tuple[str, str],
            list[dict[str, str]],
            int,
            dict[str, dict[str, object]],
        ]
        | dict[str, Any]
    ):
        """Resolve the item, check its size fits the box's disk and the floor, stage + hash it."""
        entry = sbieitems.resolve_item(self.source, ident)
        if entry is None:
            return {"ok": False, "error": "no_such_item"}
        iid = str(entry["id"])
        size = _sz(entry) / sbieroots.GB
        roots = self.cfg.roots  # no block at all: boxd refuses to start, so no rule applies
        wrong = roots.size_refusal(box, size) if roots is not None else None  # BEFORE any copy
        if wrong:
            return {"ok": False, "error": "size_wrong_disk", "detail": wrong}
        stage = self._stage_root(box)
        if self.free_of(stage) - _sz(entry) < self.cfg.min_free:
            return {"ok": False, "error": "disk_low"}  # staging would leave too little on D:
        dst = os.path.join(stage, iid)
        pairs: list[tuple[str, str]] = []
        try:
            manifest = sbieitems.stage(
                os.path.join(self.source, str(entry["dir"])), dst, self.cfg.stage_cap, pairs
            )
            pick = sbieitems.pick_installer(manifest)
        except StageErrors as exc:
            if exc.code == "archive_incomplete":
                return {"ok": False, "error": exc.code}
            return {"ok": False, "error": "stage_refused", "detail": exc.code}
        except sbieitems.StageWriteError as exc:  # the write side failed: not the antivirus
            detail = _clean(f"could not write {exc.rel} ({exc.why})")
            return {"ok": False, "error": "stage_failed", "detail": detail}
        except OSError as exc:  # AV-blocked read mid-copy (RC7 log L): stage() removed its dir
            return {"ok": False, "error": "stage_av_blocked", "detail": _av_detail(exc)}
        if pick is None:
            return {"ok": False, "error": "no_installer"}
        shas = str(manifest[pick.rel]["sha256"]), sbieitems.manifest_sha(manifest)
        return iid, dst, pick, shas, sbieitems.renamed_pairs(pairs), _sz(entry), manifest

    def _resolve(  # noqa: PLR0911
        self, box: str, tree: _Tree, pick: sbieitems.Pick, target: str, level: int, sha: str
    ) -> tuple[_Tree, sbieitems.Pick, str] | dict[str, Any]:
        """Turn `pick` into a runnable `(tree, pick, kind)`, unpacking archives (two passes).

        A dict is the final answer instead: a refusal, or `extracted` for a portable program.
        """
        if pick.kind != "archive":
            head, tail = sbieitems.read_probe(os.path.join(tree.host, *pick.rel.split("/")))
            detected = sbieinstall.detect(head, tail, pick.rel)
            if detected == "archive":  # a non-.exe with the 7z signature: 7-Zip opens it in the box
                pick = sbieitems.Pick(pick.rel, "archive", (pick.rel,))
            elif pick.kind == "fallback" and detected in ("manual", "sfx7z") and level > 1:
                return self._extracted(box, target, tree, sha)  # the largest exe is the program
            else:
                return tree, pick, detected
        if level > 2:  # an archive inside an archive inside an archive: unpacked, not followed
            return self._extracted(box, target, tree, sha)
        got = self._unpack(box, tree, pick, target, level)
        if isinstance(got, dict):
            return got
        tree, files = got
        nxt = self._next(files)
        if isinstance(nxt, dict):
            return nxt
        if nxt is None:
            return self._extracted(box, target, tree, sha, files)
        return self._resolve(box, tree, nxt, target, level + 1, sha)

    @staticmethod
    def _next(files: dict[str, dict[str, object]]) -> sbieitems.Pick | None | dict[str, Any]:
        try:
            return sbieitems.pick_installer(files, portable=True)
        except StageErrors as exc:
            return {"ok": False, "error": exc.code}

    def _sevenzip_refusal(self) -> dict[str, Any] | None:
        """None when the pinned `7z.exe` + `7z.dll` are all there and match the pinned hashes."""
        pins = self.cfg.sevenzip_sha256
        if self.make_unpacker is None or set(pins) != set(sbiecfg.PINNED_FILES):
            return {"ok": False, "error": "sevenzip_untrusted", "detail": "unpinned"}
        for name in sbiecfg.PINNED_FILES:
            try:
                got = self.sha_of(f"{self.cfg.sevenzip_dir}\\{name}")
            except OSError:
                return {"ok": False, "error": "sevenzip_untrusted", "detail": "missing"}
            if got != pins[name]:
                return {"ok": False, "error": "sevenzip_untrusted", "detail": "mismatch"}
        return None

    def _unpack(  # noqa: PLR0911
        self, box: str, tree: _Tree, pick: sbieitems.Pick, target: str, level: int
    ) -> tuple[_Tree, dict[str, dict[str, object]]] | dict[str, Any]:
        """List (password, volumes, size), extract in Windows Sandbox, then extract in the box."""
        refusal = self._sevenzip_refusal()
        if refusal:
            return refusal
        views = [f"{tree.view}\\{v.replace('/', chr(92))}" for v in pick.volumes]
        if not all(sbiearch.safe_arg(v) for v in views):
            return {"ok": False, "error": "archive_odd_name"}
        assert self.make_unpacker is not None  # noqa: S101 - _sevenzip_refusal checked it
        unp = self.make_unpacker(self._roots(box).log_dir(target))
        self._phase("unpack")
        first = f"{tree.view}\\{pick.rel.replace('/', chr(92))}"
        code, text = unp.list(box, first, f"l{level}")
        err, unpacked = sbiearch.parse_listing(code, text)
        if err:
            return {"ok": False, "error": err}
        if unpacked > self.cfg.stage_cap:
            return {"ok": False, "error": "stage_refused", "detail": "too_big"}
        if self.free_of(self._stage_root(box)) - 2 * unpacked < self.cfg.min_free:
            return {"ok": False, "error": "disk_low"}  # the guest copy plus the box copy
        if hasattr(self.fc, "limit_s"):  # the sandbox extracts the UNPACKED bytes, not the archive
            self.fc.limit_s = max(self.fc.limit_s, self.cfg.fc_limit_s(unpacked))
        nonce = secrets.token_hex(8)
        self._note_cell(box)
        self._phase("first_contact")
        t0 = self.now()
        try:
            text_rep, out_dir = self.fc.extract(tree.fc, pick.rel, nonce, self.cfg.sevenzip_dir)
        except WsbBusy as exc:
            return {"ok": False, "error": "wsb_busy", "detail": _clean(str(exc))}
        rep = parse_report(text_rep, nonce)
        failed = _start_failure(rep)
        if failed:
            return failed
        if out_dir is None or first_contact_verdict(rep) != "clean":
            brief = self._fc_brief(rep, text_rep is not None, t0, out_dir is not None)
            return {"ok": False, "error": "first_contact_dirty", "report": brief}
        dest = f"{target}\\_x{level}"
        self._phase("unpack")
        if refused := self._extract(tree, unp, box, first, dest, f"x{level}"):
            return refused
        host = sbiearch.box_host_path(self.runner.box_root(box), dest)
        try:
            files = sbieitems.scan_tree(host)
        except StageErrors as exc:
            return {"ok": False, "error": "stage_refused", "detail": exc.code}
        return _Tree(host, dest, out_dir), files

    @staticmethod
    def _extract(
        tree: _Tree, unp: sbiearch.Unpacker, box: str, first: str, dest: str, tag: str
    ) -> dict[str, Any] | None:
        """Extract in the box, with the staged archive re-hashed on both sides of it."""
        if changed := tree.recheck():  # right before 7-Zip reads it
            return changed
        if unp.extract(box, first, dest, tag) != 0:
            return {"ok": False, "error": "extract_failed"}
        return tree.recheck()  # and after: an `extracted` answer runs nothing later

    def _block(self, box: str, exe_view: str) -> dict[str, Any] | None:
        """Add the per-exe firewall rules; None, or the `firewall_failed` refusal."""
        try:
            for path in self._paths(box, exe_view):
                self.fw.block(box, path)
        except OSError as exc:
            return {"ok": False, "error": "firewall_failed", "detail": _clean(str(exc))}
        return None

    def _extracted(
        self,
        box: str,
        target: str,
        tree: _Tree,
        sha: str,
        files: dict[str, dict[str, object]] | None = None,
    ) -> dict[str, Any]:
        """The portable-program answer: where it is and what is in it, under the install root."""
        if changed := self._unpacked_changed(tree):  # `launch` runs from this tree
            return changed
        if files is None:
            files = sbieitems.scan_installed(tree.host)
        prefix = tree.view[len(self._roots(box).apps_root) + 1 :].replace("\\", "/")
        rels = sorted(files, key=lambda r: (not r.lower().endswith(".exe"), -_sz(files[r]), r))
        return {
            "ok": True,
            "verdict": "extracted",
            "kind": "extracted",
            "sha256": sha,
            "target": target,
            "files": [f"{prefix}/{r}" for r in rels[:LIST_FILES_MAX]],
            "truncated": len(rels) > LIST_FILES_MAX,
        }

    def _check(self, item: str, staged: str, sha: str, item_sha: str) -> dict[str, Any] | None:
        """The Check-Untrusted gate. `check_failed` and `needs_review_ok` ALWAYS say why."""
        try:
            word, reason = self.checker.verdict(staged)
        except (OSError, subprocess.SubprocessError) as exc:
            word, reason = "FAIL", "checker did not run: " + (str(exc) or type(exc).__name__)
        if word == "PASS":
            return None
        if word == "REVIEW":
            if self.approvals.approved(item, item_sha):
                return None
            return {
                "ok": False,
                "error": "needs_review_ok",
                "sha256": sha,
                "item_sha256": item_sha,
                "detail": self._review_detail(item, item_sha, reason),
            }
        return {
            "ok": False,
            "error": "check_failed",
            "detail": _clean(reason or "FAIL", DETAIL_MAX),
        }

    def _review_detail(self, item: str, sha: str, reason: str) -> str:
        """Why a human is needed, the review file, and the marker the user creates to OK it."""
        marker = f"{item}.{sha}.ok"
        try:
            where = f"review file {self.approvals.write_review(item, sha, reason)}"
        except OSError:
            where = "review file not written"
        return _clean(
            f"REVIEW: to approve create marker {marker} | {where} | why: {reason or 'none given'}",
            DETAIL_MAX,
        )

    def _paths(self, box: str, view_path: str) -> list[str]:
        r"""The exe path as the box sees it AND the copy under the box root (`drive\\D\\...`)."""
        root = self.runner.box_root(box).rstrip("\\")
        drive, rest = view_path[0], view_path[3:]
        return [view_path, f"{root}\\drive\\{drive}\\{rest}"]

    def launch(self, box: str, relpath: str) -> dict[str, Any]:  # noqa: PLR0911
        """`launch box relpath`: inside the box's install dir, no reparse points, rule first."""
        root = self.runner.box_root(box)
        try:
            apps = self._roots(box).apps_root
        except sbieroots.RootsError as exc:
            return {"ok": False, "error": "no_such_box", "detail": str(exc)}
        base = os.path.join(root, "drive", apps[0], *apps[3:].split("\\"))
        full = os.path.normpath(os.path.join(base, *relpath.replace("\\", "/").split("/")))
        if not full.startswith(os.path.normpath(base) + os.sep) or not os.path.isfile(full):
            return {"ok": False, "error": "bad_request", "detail": "relpath"}
        for part in _chain(base, full):
            if sbieitems._is_link(part):  # noqa: SLF001
                return {"ok": False, "error": "bad_request", "detail": "reparse_point"}
        view = f"{apps}\\" + relpath.replace("/", "\\")
        allowed = sbienet.find(box, view, self.cfg.network_exceptions)
        if allowed and not self._is_pinned(full, allowed.sha256):
            return {"ok": False, "error": "netexc_changed", "detail": "not the pinned sha256"}
        try:
            for path in self._paths(box, view):
                if allowed:  # the allowlist: internet yes, LAN/tailnet/loopback still blocked
                    self.fw.internet_only(box, path)
                else:
                    self.fw.block(box, path)
        except OSError as exc:
            return self._scrub({"ok": False, "error": "firewall_failed", "detail": str(exc)}, box)
        if self.on_launch is not None:
            self.on_launch(box)  # boxd's own start may move the input clock: one jump is ours
        with self.holding(box):
            res = self.runner.run(box, [view], 0, wait=False)
            if self.procs is None:
                return {"ok": True, "pids": res.pids}
            pids = self._await_exe(box, ntpath.basename(view))
        if pids:
            return {"ok": True, "pids": pids}
        return {"ok": True, "pids": [], "note": "exe not seen in the box within 5 s"}

    def _is_pinned(self, full: str, sha256: str) -> bool:
        """True when the excepted exe still has its pinned content (an unreadable one has not)."""
        try:
            return self.sha_of(full) == sha256
        except OSError:
            return False

    def _await_exe(self, box: str, exe: str) -> list[int]:
        """Pids in the box whose image basename is `exe` (case-insensitive); polls up to 5 s."""
        want = exe.lower()
        end = self.now() + LAUNCH_SEEN_S
        while True:
            try:
                seen = list(self.procs(box))  # type: ignore[misc]
            except Exception:  # noqa: BLE001 - an unreadable box is "not seen yet", never a crash
                seen = []
            pids = [
                int(p["pid"])
                for p in seen
                if ntpath.basename(str(p.get("image", ""))).lower() == want
            ]
            if pids or self.now() >= end:
                return pids
            self.sleep(LAUNCH_POLL_S)


StageErrors = sbieitems.StageError


def sbieinstall_cap() -> int:
    """The install cap in seconds (30 min), then the whole box tree is terminated."""
    return INSTALL_CAP_S


def _brief(
    rep: dict[str, Any] | None,
    *,
    limit_s: int = FC_DEFAULT_S,
    elapsed_s: int = 0,
    report_seen: bool = False,
    out_dir: bool | None = None,
) -> dict[str, Any]:
    """The `report` of a `first_contact_dirty` answer: WHY it was dirty, with the numbers.

    Always `reason`, `timed_out`, `exit_code`, `elapsed_s` (host seconds of the sandbox run),
    `limit_s` (the guest's limit), `report_seen` (a report.json came back, valid or not) and
    `out_dir` (the extraction left its tree; `None` for an installer run, which has none).
    """
    head: dict[str, Any] = {
        "valid": rep is not None,
        "reason": dirty_reason(rep, out_dir is not False),
        "timed_out": None if rep is None else rep["timed_out"],
        "exit_code": None if rep is None else rep["exit_code"],
        "elapsed_s": elapsed_s,
        "limit_s": limit_s,
        "report_seen": report_seen,
        "out_dir": out_dir,
    }
    if rep is None:
        return head
    keys = (*LIST_KEYS, "defender_detections", "survivors", "survivor_paths")
    return {**head, **{k: rep[k] for k in keys}}


def _chain(base: str, full: str) -> list[str]:
    """Every path component from just below `base` down to `full`."""
    rel = os.path.relpath(full, base).split(os.sep)
    return [os.path.join(base, *rel[: i + 1]) for i in range(len(rel))]


class FileApprovals:
    """The user's OK as a marker file `<dir>/<item>.<sha256>.ok` (a human writes it, never boxd).

    `<sha256>` is `sbieitems.manifest_sha` of the staged item: EVERY file of it, so a payload that
    changes beside an unchanged setup.exe needs a new OK. `<item>.<sha256>.fc-ok` accepts a
    first contact whose only fault is a timeout.
    """

    def __init__(self, directory: str) -> None:
        """Read markers from `directory`; an unreadable one approves nothing."""
        self.directory = directory

    def write_review(self, item: str, item_sha256: str, text: str) -> str:
        """Write `<item>.<sha256>.review.txt` for the user (never the `.ok` marker); its path."""
        os.makedirs(self.directory, exist_ok=True)
        path = os.path.join(self.directory, f"{item}.{item_sha256}.review.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        return path

    def approved(self, item: str, item_sha256: str) -> bool:
        """True when this exact item + content hash was OKed."""
        try:
            return f"{item}.{item_sha256}.ok" in os.listdir(self.directory)
        except OSError:
            return False

    def fc_approved(self, item: str, item_sha256: str) -> bool:
        """True when this exact item + content hash has a first-contact marker."""
        try:
            return f"{item}.{item_sha256}.fc-ok" in os.listdir(self.directory)
        except OSError:
            return False


def _detection_lead(lines: list[str]) -> tuple[str, list[str]]:
    r"""`(lead, other lines)`: `defender: <threat> in <file>[, ...]; ...` from DETECTION lines.

    The file is shown as the item the threat sits in: the part before `->` shrinks to its file name
    (`\\srv\share\x.iso->\SETUP.exe` becomes `x.iso->\SETUP.exe`). Empty lead when there is none.
    """
    found: dict[str, list[str]] = {}
    rest = []
    for line in lines:
        m = DETECTION_LINE.fullmatch(line)
        if not m:
            rest.append(line)
            continue
        head, sep, tail = m.group(2).partition("->")
        where = ntpath.basename(head.rstrip("\\"))
        files = found.setdefault(m.group(1), [])
        if where + sep + tail not in files:
            files.append(where + sep + tail)
    parts = [f"{name} in {', '.join(files)}" for name, files in found.items()]
    lead = "; ".join(parts[:DETECTION_NAMES_MAX])
    if len(parts) > DETECTION_NAMES_MAX:
        lead += f"; +{len(parts) - DETECTION_NAMES_MAX} more"
    return ("defender: " + lead if lead else ""), rest


class ScriptChecker:
    """Check-Untrusted.ps1 through an injected runner: the last output line is the verdict."""

    def __init__(self, run: Callable[[str], tuple[int, str]]) -> None:
        """`run(staged)` gives `(exit_code, stdout)`; the box host runs Check-Untrusted.ps1."""
        self.run = run

    def verdict(self, staged: str) -> tuple[str, str]:
        r"""`(word, reason)` from the last line (`VERDICT: PASS` or a bare word).

        The reason is the lines before the verdict line, joined; its TAIL (last ~600 characters)
        is kept, since the findings sit nearest the verdict. It LEADS with the Defender threat
        names (`defender: Trojan:Win32/Pomal!rfn in x.iso->\\SETUP.exe`) when there are any, so
        a long report cannot push them out.
        A crash is `FAIL` with `checker did not run: <error>`; anything else (no output, a PASS
        with a non-zero exit, other text) is `FAIL` with that text as the reason.
        """
        try:
            code, out = self.run(staged)
        except (OSError, subprocess.SubprocessError) as exc:
            return "FAIL", _clean(
                "checker did not run: " + (str(exc) or type(exc).__name__), REASON_MAX
            )
        lines = [x.strip() for x in out.strip().splitlines() if x.strip()]
        last = lines[-1] if lines else ""
        m = VERDICT_LINE.fullmatch(last)
        word = m.group(1).upper() if m else ""
        if m and (word == "FAIL" or code == 0):
            lead, rest = _detection_lead(lines[:-1])
            lead = lead[: REASON_MAX // 2]  # leaves the findings nearest the verdict room
            tail = " | ".join(rest)[-(REASON_MAX - len(lead)) :]
            return word, _clean(" | ".join(x for x in (lead, tail) if x), REASON_MAX)
        if m:
            return "FAIL", _clean(f"exit {code}: {last}", REASON_MAX)
        return "FAIL", _clean(last or f"no output (exit {code})", REASON_MAX)


def fw_request_refusal(
    box: str, exe: str, roots: sbieroots.Roots | sbieroots.RootSets
) -> str | None:
    r"""Why a firewall request is refused, else None. The SYSTEM helper checks the SAME rules.

    The box is `Cell_nn`; the exe is a plain absolute path (no `..`, no `/`, no doubled `\`)
    under `<box_root>\Cell_nn\` (the SAME nn), `<stage_root>\` or `<apps_root>\`. `roots` is
    required: it is the config.json block boxd read, never a built-in layout.
    """
    if not FW_BOX.fullmatch(box):
        return "bad_box"
    if not FW_PLAIN.fullmatch(exe) or ".." in exe.split("\\") or ntpath.normpath(exe) != exe:
        return "bad_path"
    try:
        m = roots.for_box(box).firewall.match(exe)  # THIS box's set only, never the union
    except sbieroots.RootsError:
        return "outside_cell_roots"
    if not m or (m.group(1) and m.group(1).lower() != box.lower()):
        return "outside_cell_roots"
    return None


class SpoolFirewall:
    """`Firewall` over the spool: boxd NEVER calls New-NetFirewallRule (design 12.11).

    It writes `req/req-<id>.json` `{id, box, exe}`, starts the SYSTEM firewall task
    through `trigger`, and waits (bounded) for `res/res-<id>.json` written by that helper. No
    answer, a malformed one, a different id/box/exe or `ok: false` is an `OSError`: fail closed.
    """

    def __init__(
        self,
        spool: str,
        trigger: Callable[[], None],
        *,
        wait_s: float = FW_WAIT_S,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
        new_id: Callable[[], str] = lambda: secrets.token_hex(8),
        roots: sbieroots.Roots | sbieroots.RootSets,
    ) -> None:
        """`spool` holds `req/` (boxd writes) and `res/` (only the helper writes)."""
        self.spool, self.trigger, self.wait_s = spool, trigger, wait_s
        self.sleep, self.now, self.new_id, self.roots = sleep, now, new_id, roots

    def block(self, box: str, exe_path: str) -> None:
        """Ask the helper for the rule and wait for its answer; raises OSError unless it said ok."""
        self._ask(box, exe_path, {})

    def internet_only(self, box: str, exe_path: str) -> None:
        """Ask for `internet_only` (the helper refuses any pair not in ITS OWN allowlist)."""
        self._ask(box, exe_path, {"action": "internet_only"})

    def _ask(self, box: str, exe_path: str, extra: dict[str, str]) -> None:
        why = fw_request_refusal(box, exe_path, self.roots)
        if why:
            raise OSError(why)
        rid = self.new_id()
        req = os.path.join(self.spool, "req", f"req-{rid}.json")
        res = os.path.join(self.spool, "res", f"res-{rid}.json")
        want = {"id": rid, "box": box, "exe": exe_path, **extra}
        with open(req + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(want, fh)
        os.replace(req + ".tmp", req)
        try:
            try:
                self.trigger()
            except (
                OSError
            ) as exc:  # schtasks' own reason (disabled task, access denied), RC12 log W2-W
                raise OSError(_clean("task start: " + str(exc))) from exc
            got = self._wait(res)
        finally:
            _unlink(req)
        if not got.get("ok"):
            raise OSError(_clean("helper: " + str(got.get("detail", "refused"))))
        if any(got.get(k) != v for k, v in want.items()):
            raise OSError("firewall helper answered another request")

    def _wait(self, res: str) -> dict[str, Any]:
        end = self.now() + self.wait_s
        while not os.path.exists(res):
            if self.now() >= end:
                raise OSError("firewall helper gave no answer")
            self.sleep(0.25)
        try:
            with open(res, encoding="utf-8-sig") as fh:
                got = json.loads(fh.read(4096))
        except ValueError as exc:
            raise OSError("firewall helper answer unreadable") from exc
        if not isinstance(got, dict):
            raise OSError("firewall helper answer unreadable")
        return got


def _unlink(path: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)
    with contextlib.suppress(OSError):
        os.unlink(path + ".tmp")
