"""boxd's entry point (slice W1): `python -m plugins.sbie.sbiemain` at the user's logon.

Wires the real parts (WinSbieApi, WinPipeOps, FilePlayLocks, AuditLog) to `Boxd` and runs the pipe
loop. The very first act is taking the pipe name (FILE_FLAG_FIRST_PIPE_INSTANCE): that IS the
single-instance lock, so a second copy exits 3 before it audits, starts the input guard or touches a
box. A clean stop needs no verb: the user or an admin creates the stop file (`--stop-file`, default
`stop` in the data dir, newer than boxd's start); boxd finishes the verb in flight and exits 0.
Without `make_gui` (W3's real idle signals and GUI verbs) the gate is `Unwired`: BUSY, so only
`status` works (fail closed). A human running the W1 live probe on an idle box host may pass
`--probe-without-gate`; that is written into the audit log on start and tags every request line.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

from . import sbienames
from .sbiebox import AuditLog, AwPresence, Boxd, FilePlayLocks, SbieError
from .sbiepipe import MAX_INSTANCES, PipeTaken, dacl_sddl, serve

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .sbiebusy import Signal
    from .sbieflow import Installer

__all__ = ["StopWatcher", "Unwired", "ensure_streams", "main", "signals_for"]

SBIE_INI = r"C:\Windows\Sandboxie.ini"


class Unwired:
    """The idle gate before W3: always busy, so nothing but `status` runs."""

    name = "idle_gate_unwired"

    def busy(self) -> bool:
        """Always True (fail closed)."""
        return True


def signals_for(*, probe_without_gate: bool) -> list[Signal]:
    """The busy sources: W3's real ones are not landed: `Unwired` unless a human opted out."""
    return [] if probe_without_gate else [Unwired()]


class StopWatcher:
    """Polls the stop file; a file made after boxd started asks for a clean exit (no new verb)."""

    def __init__(
        self,
        path: str,
        started: float,
        wake: Callable[[], None],
        mtime: Callable[[str], float] = os.path.getmtime,
        interval: float = 1.0,
    ) -> None:
        """`wake` unblocks the idle pipe accept; a file older than `started` is stale."""
        self.path, self.started, self.wake, self.mtime = path, started, wake, mtime
        self.interval = interval
        self.requested = threading.Event()
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="boxd-stop", daemon=True)

    def check(self) -> bool:
        """True (and wake the loop) when a stop file newer than boxd's start exists."""
        try:
            fresh = self.mtime(self.path) >= self.started
        except OSError:
            return False
        if fresh:
            self.requested.set()
            self.wake()
        return fresh

    def _loop(self) -> None:
        while not self._done.wait(self.interval) and not self.check():
            pass

    def start(self) -> None:
        """Begin polling."""
        self._thread.start()

    def close(self) -> None:
        """Stop polling and join."""
        self._done.set()
        self._thread.join(5)


def ensure_streams(log_path: str) -> bool:
    """Give a console-less boxd (`pythonw.exe`: `sys.stdout`/`sys.stderr` are None) a log file.

    The logon task runs pythonw so no console window flashes on the user's screen. Both streams then
    append to `log_path` (line-buffered, so a crash trace is not lost); when the file cannot be
    opened they go to the null device. True when a stream was replaced (a real console is kept).
    """
    missing = [n for n in ("stdout", "stderr") if getattr(sys, n) is None]
    if not missing:
        return False
    try:
        fh = open(log_path, "a", buffering=1, encoding="utf-8", errors="replace")  # noqa: SIM115
    except OSError:
        fh = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    for name in missing:
        setattr(sys, name, fh)
    return True


def _refuse_open_ini(bad: list[str], data: str) -> bool:
    """True (after a stderr line and an audit line) when the Cell box config has problems."""
    if bad:
        why = "; ".join(bad)
        print(f"boxd: box_config_open: {why}", file=sys.stderr)
        rec = {"verb": "start", "ok": False, "error": "box_config_open", "reason": why[:200]}
        AuditLog(os.path.join(data, "audit.log")).write(rec)
    return bool(bad)


def _refuse_not_loaded(bad: list[str], data: str) -> bool:
    """True (after a stderr line and an audit line) when Sandboxie did not LOAD the rendered ini."""
    if bad:
        why = "; ".join(bad)
        print(f"boxd: box_config_not_loaded: {why}", file=sys.stderr)
        rec = {"verb": "start", "ok": False, "error": "box_config_not_loaded", "reason": why[:200]}
        AuditLog(os.path.join(data, "audit.log")).write(rec)
    return bool(bad)


def ini_problems(ini: str, data: str) -> list[str]:
    """The ini must close what THIS `config.json` says (a missing `roots` block is a problem).

    `data` must be the folder the names say, because that is the one the ini closes to the boxes:
    with another one boxd would run on a folder every box can read.
    """
    from . import sbiecfg, sbieiso

    cfg = sbiecfg.load_config(os.path.join(data, "config.json"))
    names = sbienames.load()
    why = [] if names.same_dir(data) else [f"--data is not {names.boxd_dir}"]
    if cfg.roots is None:
        why.append(f"config.json {cfg.roots_error}")
    if cfg.network_exceptions_error:
        why.append(f"config.json {cfg.network_exceptions_error}")
    if cfg.roots is None:  # nothing to check the ini against: boxd refuses to start
        return why
    return why + sbieiso.check_ini_file(
        ini,
        roots=cfg.roots,
        exceptions=cfg.network_exceptions,
        closed=cfg.closed_root_files,
    )


def audit_exceptions(cfg: Any, audit: Callable[[dict[str, Any]], None]) -> None:
    """One audit line per allowlisted internet exception (nothing when there is none)."""
    from . import sbienet

    for rec in sbienet.audit_lines(cfg.network_exceptions):
        audit(rec)


def _load_cfg(data: str) -> Any:
    from . import sbiecfg

    return sbiecfg.load_config(os.path.join(data, "config.json"))


def _why_refused(cfg: Any) -> str:
    """Why boxd does not start on these settings ('' = it does)."""
    why = (
        cfg.input_gate_error
        or cfg.protected_boxes_error
        or cfg.closed_root_files_error
        or cfg.gpu_url_error
    )
    return str(why)


def _config_line(cfg: Any, why: str) -> str:
    """The one stderr line for a refused `config.json` (the gpu_url one names the file itself)."""
    return f"boxd: {why}" if why == cfg.gpu_url_error else f"boxd: config.json: {why}"


def check_config(data: str) -> int:
    """`--check-config`: 0 = the settings boxd refuses to start on are fine, else 2 and one line.

    Reads `config.json` only: no pipe, guard, box or log. A value is never echoed. The ini is
    checked at the start.
    """
    path = os.path.join(data, "config.json")
    try:
        with open(path, encoding="utf-8-sig") as fh:
            readable = isinstance(json.load(fh), dict)
    except (OSError, ValueError):
        readable = False
    if not readable:
        print(f"boxd: config.json is missing or not a JSON object ({path})", file=sys.stderr)
        return 2
    cfg = _load_cfg(data)
    why = _why_refused(cfg)
    if not why and cfg.roots is None:
        why = "the roots block is missing or refused (the start says why)"
    if not why and cfg.gpu_url and not cfg.gpu_url.startswith(("http://", "https://")):
        why = "gpu_url is bad: not an http(s) URL"
    if why:
        print(_config_line(cfg, why), file=sys.stderr)
        return 2
    print("boxd: config.json ok")
    return 0


def _refuse_bad_config(cfg: Any, data: str) -> bool:
    """True (after a stderr line and an audit line) for a `config.json` value that must be right."""
    why = _why_refused(cfg)
    if why:
        print(_config_line(cfg, why), file=sys.stderr)
        rec = {"verb": "start", "ok": False, "error": "bad_config", "reason": why}
        AuditLog(os.path.join(data, "audit.log")).write(rec)
    return bool(why)


def _refusal(cfg: Any, args: Any, check_ini: Callable[[str, str], list[str]] | None) -> int:
    """5 = an open Cell box in the ini, 7 = a bad `config.json`, else 0."""
    if _refuse_bad_config(cfg, args.data):
        return 7
    if check_ini and _refuse_open_ini(check_ini(args.sbie_ini, args.data), args.data):
        return 5
    return 0


def _signals(gui: Any, probe_without_gate: bool) -> Sequence[Any]:
    if gui is None:
        return signals_for(probe_without_gate=probe_without_gate)
    return [] if probe_without_gate else gui.signals


def _open_root_files(closed: tuple[str, ...], top: str = "C:\\") -> int | str:
    r"""How many files in `C:\` a box can read, never their names; "unknown" without a listing."""
    from . import sbieiso

    try:
        with os.scandir(top) as entries:
            return sbieiso.uncovered_root_files([e.name for e in entries if not e.is_dir()], closed)
    except OSError:
        return "unknown"


def _start_record(cfg: Any, probe_without_gate: bool) -> dict[str, Any]:
    """The start audit line; `input_gate: off` is visible when the user's input limit is off."""
    rec: dict[str, Any] = {
        "verb": "start",
        "ok": True,
        "gate": "off" if probe_without_gate else "on",
        "root_files_open": _open_root_files(cfg.closed_root_files),
    }
    if not cfg.input_gate:
        rec["input_gate"] = "off"
    if not cfg.gpu_url:  # no GPU hold signal: cells may drive a box while the GPU is held
        rec["gpu_hold"] = "off (no gpu_url)"
        print("boxd: gpu_url is empty in config.json: the GPU hold signal is off", file=sys.stderr)
    if cfg.protected_boxes:
        rec["protected_boxes"] = list(cfg.protected_boxes)
    rec["first_contact_min"] = [cfg.fc_base_min, cfg.fc_per_gb_min, cfg.fc_cap_min]
    if cfg.fc_error:
        rec["first_contact_error"] = cfg.fc_error[:80]
    if not cfg.quarantine:  # the Sandboxie feature is unconfigured: say so, at every start
        rec["quarantine"] = "unset"
    if cfg.quarantine_error:
        rec["quarantine_error"] = cfg.quarantine_error[:80]
    if cfg.aw is not None:  # ActivityWatch presence heartbeats during input actions: on
        rec["aw_bucket"] = cfg.aw.bucket
    else:
        rec["aw"] = "unset"
    if cfg.aw_error:  # a refused `aw` block: the feature is OFF, said at every start
        rec["aw_error"] = cfg.aw_error[:80]
    return rec


def _args(argv: Sequence[str], data: str) -> argparse.Namespace:
    """The command line; `--allow-sid` is required unless it only checks the config."""
    ap = argparse.ArgumentParser(prog="boxd", description="Sandboxie wrapper daemon (Windows)")
    ap.add_argument("--allow-sid", action="append", help="a SID allowed on the pipe")
    ap.add_argument(
        "--check-config", action="store_true", help="check config.json and exit (0 ok, 2 not)"
    )
    ap.add_argument("--data", default=data, help="dir holding audit.log and locks/")
    ap.add_argument("--stop-file", help="create this file (user/admin only) for a clean stop")
    ap.add_argument("--sbie-ini", default=SBIE_INI, help="Sandboxie.ini to check (read-only)")
    ap.add_argument(
        "--probe-without-gate", action="store_true", help="human live probe: no idle gate"
    )
    args = ap.parse_args(list(argv))
    if not args.check_config and not args.allow_sid:
        ap.error("the following arguments are required: --allow-sid")
    return args


def main(  # noqa: PLR0911
    argv: Sequence[str],
    *,
    make_api: Callable[[], Any],
    make_ops: Callable[[str], Any],
    stop: Callable[[], bool] = lambda: False,
    make_installer: Callable[[Any, str], Installer | None] = lambda _api, _data: None,
    make_gui: Callable[[Any, Any, Callable[[dict[str, Any]], None], bool, str], Any] | None = None,
    check_ini: Callable[[str, str], list[str]] | None = None,
    check_live: Callable[[Any, str, str], list[str]] | None = None,
    instances: int = 1,
) -> int:
    """Parse, wire and serve; 0 = stopped, 3 = the pipe name was taken (second boxd or squatter).

    5 = `box_config_open`: `check_ini(--sbie-ini, --data)` found a Cell box not closed to reads.
    7 = `bad_config`: `config.json` has a non-bool `input_gate`, a bad `protected_boxes` or a bad
    `closed_root_files`, or the file of names is broken (`sbienames`).
    6 = `box_config_not_loaded`: `check_live(api, --sbie-ini, --data)` found that the driver's
    LOADED config differs from the rendered one (Sandboxie rejected the ini and kept the old one).
    `instances` = pipe instances served at once (the real wiring passes `MAX_INSTANCES`).
    """
    try:
        data = sbienames.load().boxd_dir
    except sbienames.NamesError as exc:
        print(f"boxd: {exc}", file=sys.stderr)
        return 7
    args = _args(argv, data)
    if args.check_config:
        return check_config(args.data)
    ensure_streams(os.path.join(args.data, "boxd.log"))  # pythonw has no console streams
    try:
        sddl = dacl_sddl(args.allow_sid)
    except ValueError as exc:
        print(f"boxd: {exc}", file=sys.stderr)
        return 2
    cfg = _load_cfg(args.data)
    refused = _refusal(cfg, args, check_ini)
    if refused:
        return refused
    started = time.time()
    ops = make_ops(sddl)
    try:  # the single-instance lock comes before any audit line, guard or box action
        first = ops.create(first=True)
    except PipeTaken:
        print("boxd: another boxd (or a squatter) owns the pipe", file=sys.stderr)
        return 3
    api = make_api()
    if check_live and _refuse_not_loaded(check_live(api, args.sbie_ini, args.data), args.data):
        return 6
    audit = AuditLog(os.path.join(args.data, "audit.log")).write
    locks = FilePlayLocks(os.path.join(args.data, "locks"))
    gui = make_gui(api, locks, audit, cfg.input_gate, cfg.gpu_url) if make_gui else None
    signals = _signals(gui, args.probe_without_gate)
    boxd = Boxd(
        api,
        locks,
        signals,
        audit,
        installer=make_installer(api, args.data),
        extra=gui.extra if gui else None,
        deps_path=os.path.join(args.data, "deps.json"),
        root_sets=[] if cfg.roots is None else cfg.roots.info(),
        protected=cfg.protected_boxes,
        # config `aw`: the presence heartbeater; unset = the feature is OFF, no traffic
        presence=AwPresence(cfg.aw, audit) if cfg.aw is not None else None,
    )
    audit(_start_record(cfg, args.probe_without_gate))
    audit_exceptions(cfg, audit)
    watcher = StopWatcher(
        args.stop_file or os.path.join(args.data, "stop"),
        started,
        lambda: ops.wake(),  # noqa: PLW0108
    )
    if gui:
        gui.guard.start()  # real user input terminates the session boxes, even between requests
    watcher.start()
    try:
        serve(
            ops,
            boxd,
            api,
            audit,
            lambda: stop() or watcher.requested.is_set(),
            os.getpid(),
            first,
            instances,
        )
    except PipeTaken as exc:  # boxd itself runs inside a box
        audit({"verb": "start", "ok": False, "error": "pipe_taken", "reason": str(exc)[:80]})
        return 3
    except SbieError as exc:  # cannot even tell whether boxd is boxed: do not serve
        audit({"verb": "start", "ok": False, "error": "sbie_failed", "reason": str(exc)[:80]})
        return 4
    finally:
        watcher.close()
        if gui:
            gui.guard.stop()
            gui.worker.close()
    if watcher.requested.is_set():
        audit({"verb": "stop", "ok": True, "reason": "stop_file"})
    return 0


def _real() -> int:  # pragma: no cover  # platform-exclusive: the Windows wiring
    import time

    from . import sbiearch, sbiecfg, sbielive, sbieroots
    from .sbieflow import FileApprovals, Installer, ScriptChecker, sbieinstall_cap
    from .sbiesignals import OwnRunner
    from .sbieui import build_gui
    from .sbiewin import (
        WinBoxRunner,
        WinPipeOps,
        WinSbieApi,
        WsbFirstContact,
        dos_devices,
        ps_run,
        ps_run_cmd,
        win_firewall,
    )
    from .sbiewinui import WinSources, spawn_worker

    guis: list[Any] = []  # make_gui runs before installer: its tracker excuses first contact

    def roots_of(cfg: sbiecfg.BoxdConfig) -> sbieroots.Roots | sbieroots.RootSets:
        """The roots of `config.json`; boxd refused to start already when it names none."""
        if cfg.roots is None:  # defensive-unreachable: ini_problems returned 5 first
            raise sbieroots.RootsError("config.json names no roots block")
        return cfg.roots

    def live_conf(api: Any, ini: str, data: str) -> list[str]:
        cfg = sbiecfg.load_config(os.path.join(data, "config.json"))
        since = sbielive.since_iso(ini, time.time())

        def note(m: str) -> None:
            AuditLog(os.path.join(data, "audit.log")).write(
                {"verb": "start", "ok": True, "note": m[:120]}
            )

        return sbielive.check(
            api,
            since,
            lambda cmd: ps_run_cmd(cmd, 60, merge_stderr=True),
            roots_of(cfg),
            dos_devices(),
            note,
            cfg.network_exceptions,
        )

    def installer(api: Any, data: str) -> Installer:
        check = os.path.join(data, "Check-Untrusted.ps1")
        cfg = sbiecfg.load_config(os.path.join(data, "config.json"))
        roots = roots_of(cfg)  # one set, or one per cell range: `.for_box(cell)` either way
        first = (
            roots.for_box("Cell_01") if isinstance(roots, sbieroots.Roots) else roots.sets[0].roots
        )
        runner = OwnRunner(WinBoxRunner(api, roots=roots), guis[0].own)

        def live_check(
            box: str,
        ) -> list[str]:  # before EACH install: the loaded config, not the file
            since = sbielive.since_iso(SBIE_INI, time.time())
            run = lambda c: ps_run_cmd(c, 60, merge_stderr=True)  # noqa: E731
            events = lambda: sbielive.event_messages(run, since)  # noqa: E731
            return sbielive.not_loaded(
                api.conf, [box], events, roots, dos_devices(), exceptions=cfg.network_exceptions
            )

        first_contact: Any = None  # the excusing wrapper: `.cell` is the box of the run

        def wsb_dir() -> str:  # the work dir of the set of the box the run is for
            return roots.for_box(first_contact.cell or "Cell_01").wsb

        first_contact = guis[0].excuse_first_contact(
            WsbFirstContact(
                wsb_dir, os.path.join(data, "firstcontact.ps1"), on_pid=guis[0].wsb_started
            )
        )
        return Installer(
            live_check=live_check,
            procs=api.procs,
            on_launch=guis[0].launched,
            holding=guis[0].own.running,
            source=cfg.quarantine,  # config.json; '' = not configured, installs refused
            stage_root=first.stage_root,  # a single object: THE stage; sets: asked per box
            checker=ScriptChecker(lambda staged: ps_run(check, staged)),
            approvals=FileApprovals(os.path.join(data, "approved")),
            first_contact=first_contact,
            firewall=win_firewall(os.path.join(data, "spool"), roots=roots),
            runner=runner,
            out_root=first.wsb,
            config=cfg,
            make_unpacker=lambda log: sbiearch.BoxUnpacker(
                runner, cfg.sevenzip_dir + "\\7z.exe", log, sbieinstall_cap()
            ),
        )

    def make_gui(
        api: Any,
        locks: Any,
        audit: Callable[[dict[str, Any]], None],
        input_gate: bool,
        gpu_url: str,
    ) -> Any:
        src = WinSources(gpu_url)
        guis.append(build_gui(src, api, locks, audit, time.time, spawn_worker, input_gate))
        return guis[0]

    return main(
        sys.argv[1:],
        make_api=WinSbieApi,
        make_ops=WinPipeOps,
        make_installer=installer,
        make_gui=make_gui,
        check_ini=ini_problems,
        check_live=live_conf,
        instances=MAX_INSTANCES,
    )


if __name__ == "__main__":  # pragma: no cover  # platform-exclusive
    raise SystemExit(_real())
