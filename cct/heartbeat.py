"""cct heartbeat: a detached child re-runs `cct send <self> "[heartbeat] <msg>"` every interval.

The long-lived beater only sleeps and spawns: every beat (`_hb-beat`) and the expiry
(`_hb-expire`) is a FRESH cct process, so a deploy between two beats cannot break the next one
with an ImportError against the modules the beater loaded days ago.

No row is ever lost: before one is removed or replaced its bytes are copied to
`<hb_dir>/archive/`, and only its owner stops it. A beater that died, or whose beats do not get
through, shows in `--list`/`status` and its owner gets one notice (`notice_dead`).

It stops when the duration elapses (HB). HB-06: the message is NEVER interpolated into a
shell string. The child gets an ARGV vector, so `$(...)`, backticks, `;` and quotes arrive as
one literal token. Beats go through normal `cct send` (throttle and [heartbeat] prefix,
HB-08); start_new_session=True lets the child survive its caller (HB-05).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

from . import errlog, mapping, names, privdirs
from .errors import EXIT_FAILED, EXIT_UNCONFIRMED, CctError, failed, usage
from .jsonio import read_json, write_json_atomic
from .lifecycle import _spawn_detached, helper_argv, self_session_name
from .procutil import pid_alive as _pid_alive

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = [
    "beat",
    "expire",
    "hb_loop",
    "hb_status",
    "list_all",
    "notice_dead",
    "parse_dur",
    "start",
    "status_report",
    "stop",
]

_DUR = re.compile(r"^(\d+)([smh]?)$")
_MULT = {"s": 1, "m": 60, "h": 3600, "": 1}


def parse_dur(s: str) -> int:
    """Ns/Nm/Nh or bare seconds -> int seconds; usage() on anything else (HB-04)."""
    m = _DUR.fullmatch(s or "")
    if not m:
        raise usage(
            f"cct heartbeat: bad interval/duration '{s}' "
            f"(want Ns/Nm/Nh or a bare number of seconds)"
        )
    return int(m.group(1)) * _MULT[m.group(2)]


def _state(cfg: Config, name: str) -> str:
    return os.path.join(cfg.hb_dir, name + ".json")


# Self-check nudge (2026-12-06): a heartbeat nobody answers keeps waking its agent for nothing.
# The beater counts consecutive ticks per agent (<hb_dir>/<name>.ticks); a real message to the
# agent (note_inbound) or a re-armed heartbeat resets it. At the threshold, and every threshold
# ticks after, the tick text says so. Tunable without code: CCT_HB_NUDGE_TICKS (default 20),
# CCT_HB_NUDGE_TICKS_FABLE (default 10), kill switch CCT_HB_SELFCHECK=off.
NUDGE_TICKS = 20
NUDGE_TICKS_FABLE = 10


def _ticks_path(cfg: Config, name: str) -> str:
    return os.path.join(cfg.hb_dir, name + ".ticks")


def selfcheck_on(cfg: Config) -> bool:
    return (cfg.env.get("CCT_HB_SELFCHECK") or "").strip().lower() != "off"


def read_ticks(cfg: Config, name: str) -> int:
    try:
        with open(_ticks_path(cfg, name), encoding="utf-8") as fh:
            return max(0, int(fh.read().strip()))
    except (OSError, ValueError):
        return 0


def reset_ticks(cfg: Config, name: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(_ticks_path(cfg, name))


def note_inbound(cfg: Config, name: str) -> None:
    """A real (non-heartbeat) message reached `name`: the owner is being talked to, count anew."""
    reset_ticks(cfg, name)


def _int_cfg(cfg: Config, key: str, default: int) -> int:
    raw = (cfg.env.get(key) or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else default


def nudge_threshold(cfg: Config, name: str) -> int:
    """20 ticks, 10 for an agent on Fable (model from the mapping, same source as @model)."""
    model = str((mapping.load_listing(cfg, name) or {}).get("model") or "")
    if "fable" in model.lower():
        return _int_cfg(cfg, "CCT_HB_NUDGE_TICKS_FABLE", NUDGE_TICKS_FABLE)
    return _int_cfg(cfg, "CCT_HB_NUDGE_TICKS", NUDGE_TICKS)


def nudge_text(n: int) -> str:
    return (
        f"You've had {n} heartbeat ticks in a row. If there is nothing to do, make the period "
        "longer (`cct heartbeat <interval> <duration> <message>`, which replaces this one) or "
        "remove the heartbeat (`cct heartbeat --stop`). If you're not sure, ask your manager. "
        "If you are a manager, decide yourself. If you can only move on with an update from "
        "the human, remove the heartbeat (`cct heartbeat --stop`)."
    )


def count_tick(cfg: Config, name: str) -> str:
    """Record one tick for `name`; the nudge sentence when it is due, else ''."""
    if not selfcheck_on(cfg):
        return ""
    n = read_ticks(cfg, name) + 1
    with contextlib.suppress(OSError):
        write_json_atomic(_ticks_path(cfg, name), n)
    return nudge_text(n) if n % nudge_threshold(cfg, name) == 0 else ""


def _row_names(cfg: Config) -> list[str]:
    """Names of every row in hb_dir, in filename order (the orphans/ subdirectory is no row)."""
    try:
        return [f[:-5] for f in sorted(os.listdir(cfg.hb_dir)) if f.endswith(".json")]
    except OSError:
        return []


def _read_state(path: str) -> Any:
    """Read an hb state file with VER-03 forward-refuse (baseline/missing never refuses)."""
    st = read_json(path)
    if isinstance(st, dict):
        from . import schema

        schema.check(st, "heartbeat")
    return st


def _classify(cfg: Config, name: str) -> tuple[str, dict[str, Any] | None]:
    """Structural heartbeat state (HB-STATUS): ``(kind, state)``.

    kind ∈ live | expired | stale | none | newer:
    - live    = state present, not a tombstone, beater pid alive.
    - expired = a TOMBSTONE (``expired_at`` set) left by a clean duration-expiry.
    - stale   = state present, no tombstone, beater pid DEAD (crash / kill).
    - none    = no state file (never armed for this name).
    - newer   = state written by a newer cct (VER-03 forward-refuse) — caller skips.
    """
    try:
        st = _read_state(_state(cfg, name))
    except CctError:
        return "newer", None
    if not isinstance(st, dict):
        return "none", None
    if st.get("expired_at"):
        return "expired", st
    if _pid_alive(st.get("pid", 0)):
        return "live", st
    return "stale", st


def _fmt_ts(epoch: int) -> str:
    """Epoch seconds -> local wall-clock stamp for status/expiry display."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch)) if epoch else "?"


def _tok_path(cfg: Config, pid: int) -> str:
    """Per-pid identity file the beater self-registers: ``{hb_dir}/<pid>.tok``."""
    return os.path.join(cfg.hb_dir, f"{pid}.tok")


HB_OURS = "ours"  # the .tok PROVES this pid is the beater we launched
HB_GONE = "gone"  # the .tok DISPROVES it: ours exited, the pid may be anyone's now
HB_UNKNOWN = "unknown"  # no readable .tok: neither provable nor disprovable


def _hb_verdict(cfg: Config, pid: int, token: str) -> str:
    """What ``{hb_dir}/<pid>.tok`` says about <pid>: HB_OURS / HB_GONE / HB_UNKNOWN.

    THREE-VALUED ON PURPOSE (HBI). The old pair of predicates answered two different
    questions — "is this provably ours" and "could the row even carry proof" — and the gap
    between them swallowed a whole state: a row WITH a token whose ``.tok`` is merely ABSENT
    read as DISPROVEN. That is true when the pid is dead or recycled; it is the OPPOSITE of
    the truth while our own beater is still starting, because the beater flocks its ``.tok``
    only after its interpreter boots (measured 73-114 ms bare, 163-361 ms under the gate's
    coverage instrumentation). Absence proves nothing in either direction, so it gets its own
    verdict instead of borrowing the one that happens to be adjacent.

    HB_OURS needs BOTH: the file's CONTENT is our recorded token, and its flock is HELD by a
    live process. A crashed beater's file lingers but the OS drops the lock, so a pid recycled
    onto an unrelated process reads as acquirable and is spared: cct never signals a process
    it does not own. A file plus flock, not /proc/<pid>/environ, because macOS cannot read
    another process's environ (M1).
    """
    try:
        with open(_tok_path(cfg, pid)) as fh:
            if fh.read() != token:
                return HB_GONE  # different/blank token -> not this session's beater
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return HB_OURS  # lock held by a live process == our beater is still alive
            fcntl.flock(fh, fcntl.LOCK_UN)
            return HB_GONE  # acquired -> writer is DEAD -> stale, spare the (recycled?) pid
    except OSError:
        return HB_UNKNOWN  # absent/unreadable -> may be OUR beater mid-startup, may be a stranger


def _row_pid(st: object) -> int:
    """The usable pid this state row records, or 0 (non-dict, missing, non-int, <= 0)."""
    pid = st.get("pid") if isinstance(st, dict) else None
    return pid if isinstance(pid, int) and pid > 0 else 0


def _row_verdict(cfg: Config, st: object) -> str:
    """What we can prove about the pid THIS ROW records (see ``_hb_verdict``).

    A row with no usable pid or no usable token is HB_UNKNOWN rather than HB_GONE: a pre-M1a
    beater of ours has no ``.tok`` either, so there is nothing to check it against.
    """
    pid = _row_pid(st)
    if not pid:
        return HB_UNKNOWN
    token = st.get("hb_token") if isinstance(st, dict) else None
    if not (isinstance(token, str) and token):
        return HB_UNKNOWN
    return _hb_verdict(cfg, pid, token)


def _hb_kill_target(cfg: Config, st: object) -> int | None:
    """The pid to SIGTERM for this state blob, or None when nothing of OURS is provably running.

    None for a non-dict state, an unusable pid or token, or a ``.tok`` that no longer proves a
    live beater of ours.
    """
    return _row_pid(st) or None if _row_verdict(cfg, st) == HB_OURS else None


KILLED = "killed"  # identity matched -> SIGTERM sent, the loop is handled
ALREADY_DEAD = "already-dead"  # nothing of ours is running -> safe to clear
UNMANAGED = "unmanaged"  # a LIVE pid we cannot prove is ours -> neither killed nor clearable


def _orphan_path(cfg: Config, name: str) -> str:
    """Where an UNMANAGED beater is recorded: ``{hb_dir}/orphans/<name>.json``.

    A SUBDIRECTORY on purpose: hb_dir is enumerated by ``.endswith(".json")``, so a sibling
    ``<name>.orphan.json`` would list as a phantom row and later be swept as stale.
    """
    return os.path.join(cfg.hb_dir, "orphans", f"{name}.json")


def _identity_undecidable(cfg: Config, st: object) -> bool:
    """True iff this row's pid cannot be ATTRIBUTED — neither proven ours nor disproven.

    KEYED ON THE VERDICT, not on whether the row carries a token (HBI). The old version read
    "no token" as the only undecidable case, which made "token recorded + pid alive + ``.tok``
    absent" DISPROVEN. That shape has TWO preimages and they call for the same action:
      (A) the pid was recycled onto a stranger — spare it, and the row is clearable;
      (B) our own beater is alive and has not armed yet (or its best-effort registration
          failed) — spare it, and the row is NOT clearable, because clearing it leaves a live
          beater with no record anywhere.
    Nothing on disk separates them, so the safe action is the intersection: never signal, never
    erase. A DISPROVEN row (``.tok`` present and acquirable, or holding someone else's token)
    stays clearable — that boundary is the whole point and is pinned by HB-17.
    """
    return _row_verdict(cfg, st) == HB_UNKNOWN


def _tok_is_ours(cfg: Config, pid: int, st: object) -> bool:
    """True iff ``{hb_dir}/<pid>.tok`` holds OUR recorded token: the only tok we may delete.

    The ``.tok`` namespace is fleet-shared and keyed by pid, so the file at our recorded pid
    may belong to a LIVE stranger the OS recycled that pid onto; deleting it would strip their
    identity. CONTENT only, no flock check: a crashed beater's file is still ours to GC.
    """
    token = st.get("hb_token") if isinstance(st, dict) else None
    if not (isinstance(token, str) and token):
        return False  # no recorded token -> nothing at that path can be proven ours
    try:
        with open(_tok_path(cfg, pid)) as fh:
            return fh.read() == token
    except OSError:
        return False  # already gone (the beater's own cleanup won the race) -> nothing to do


def _archive(cfg: Config, path: str, name: str) -> None:
    """Copy `path` (a row or orphan record) into `<hb_dir>/archive/` before it loses its bytes.

    A missing file is nothing to keep. Any other failure RAISES: the caller has not yet stopped,
    removed or replaced anything, and must not.
    """
    try:
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except FileNotFoundError:
            return  # only the SOURCE may be missing: a vanished destination is a failed copy
        try:
            started = int(json.loads(data)["started_at"])
        except (ValueError, KeyError, TypeError):
            started = 0  # a damaged or foreign file is still kept, byte for byte
        folder = os.path.join(cfg.hb_dir, "archive")
        privdirs.makedirs(folder)
        dest = os.path.join(folder, f"{name}-{started}-{os.urandom(4).hex()}.json")
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with open(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
    except OSError as e:
        raise failed(
            f"cct heartbeat: could not archive {path} ({e}); nothing was stopped or replaced"
        ) from None


def _kill_existing(cfg: Config, name: str) -> tuple[str, int | None]:
    """Stop this session's beater. Returns (outcome, unmanaged_pid).

    The state row is unlinked ONLY when its owner is provably gone. A live pid we cannot
    attribute (UNMANAGED, see ``_identity_undecidable``) keeps its row and gets an orphan
    marker: wiping the row would erase the only evidence that something is still running. A
    row whose token DISPROVES our beater is clearable (ALREADY_DEAD). The row is archived FIRST:
    a failed copy raises with the old beater still running.
    """
    _archive(cfg, _state(cfg, name), name)
    st = _read_state(_state(cfg, name))
    pid = _hb_kill_target(cfg, st)
    recorded = st.get("pid") if isinstance(st, dict) else None
    orphan: int | None = None
    if pid is not None:
        with contextlib.suppress(ProcessLookupError):  # backstop: pid dies post-match
            os.kill(pid, 15)  # SIGTERM only after identity match — never a recycled pid
        outcome = KILLED
    elif _pid_alive(_row_pid(st)) and _identity_undecidable(cfg, st):
        # An unattributable LIVE pid: a beater of ours (pre-M1a, or started and not yet armed)
        # or a foreign process on a recycled pid. Nothing on disk separates them, so we neither
        # signal it nor pretend it is gone. (_pid_alive reads EPERM as not-alive: an EPERM pid
        # is another user's process, i.e. ours already exited.)
        outcome, orphan = UNMANAGED, recorded
    else:
        outcome = ALREADY_DEAD
    # GC a SIGKILL-orphaned .tok so a recycled pid can never match a stale file. Gated on
    # OWNERSHIP, not on the outcome (see _tok_is_ours).
    if isinstance(recorded, int) and recorded > 0 and _tok_is_ours(cfg, recorded, st):
        with contextlib.suppress(OSError):
            os.unlink(_tok_path(cfg, recorded))
    if outcome is UNMANAGED:
        # A SEPARATE marker: start() overwrites the state row for its new beater moments later.
        privdirs.makedirs(os.path.dirname(_orphan_path(cfg, name)))
        _archive(cfg, _orphan_path(cfg, name), f"orphan-{name}")
        with contextlib.suppress(OSError):
            write_json_atomic(
                _orphan_path(cfg, name),
                {
                    "pid": recorded,
                    "name": name,
                    "observed": int(time.time()),
                    "reason": "identity-undecidable",
                },
            )
    else:
        with contextlib.suppress(OSError):
            os.unlink(_state(cfg, name))
    return outcome, orphan


def _await_arm(
    cfg: Config,
    pid: int,
    token: str,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Block until ``{hb_dir}/<pid>.tok`` proves the child armed. False if the bound expired.

    THE ROW MUST MEAN ARMED (HBI). ``start()`` used to write the state row immediately after
    ``Popen``, while the child flocks its ``.tok`` only after its interpreter boots — measured
    73-114 ms bare and 163-361 ms under the gate's coverage instrumentation, with the window
    OPEN at the row write in 20 of 20 trials. A replacement landing inside it could not
    attribute the pid it had just recorded itself.

    Bound <= 0 disables the wait and restores the legacy immediate write: the rollback lever
    (``CCT_HB_ARM_WAIT=0``), which is why "disabled" returns True rather than "not armed".
    ``now``/``sleep`` are injectable so the expiry arc gets a synthetic driver instead of a
    real-clock race (TEST_SPEC's standing law, _await_ssh_ready's shape).
    """
    if cfg.hb_arm_wait <= 0:
        return True
    deadline = now() + cfg.hb_arm_wait
    while True:
        if _hb_verdict(cfg, pid, token) == HB_OURS:
            return True
        if now() >= deadline:
            return False
        sleep(0.005)


def start(cfg: Config, world: World, msg: str, interval_raw: str, duration_raw: str) -> int:
    """Launch the detached beater for THIS session (HB-03: one per session)."""
    self_nm = self_session_name(cfg, world)
    if not self_nm:
        raise usage(
            "cct heartbeat: not inside tmux (self target unknown) — "
            "run it from within the session you want to kick"
        )
    if not msg or not msg.strip():
        raise usage("cct heartbeat: message required")
    interval = parse_dur(interval_raw)
    duration = parse_dur(duration_raw)
    if interval < 1 or duration < interval:
        raise usage("cct heartbeat: need interval >= 1s AND duration >= interval")

    outcome, orphan_pid = _kill_existing(cfg, self_nm)  # HB-03: one per session, replace
    if outcome is UNMANAGED:
        # Proceed rather than refuse: refusing would wedge heartbeats forever behind a row
        # that may point at an unrelated process. A loud, recorded double-beat is recoverable.
        print(
            f"cct heartbeat: WARNING — pid {orphan_pid} on '{self_nm}' is still running and cct "
            f"cannot tell whose it is: a beater of ours that never registered its identity, OR "
            f"an unrelated process the OS recycled that pid onto. It was NOT killed. Starting a "
            f"new beater anyway — there "
            f"may now be TWO. VERIFY BEFORE KILLING (`ps -p {orphan_pid} -o pid,etime,args`): "
            f"cct cannot attribute this pid, so do not kill it on cct's word. Recorded in "
            f"{_orphan_path(cfg, self_nm)}",
            file=sys.stderr,
        )
    privdirs.makedirs(cfg.hb_dir)
    reset_ticks(cfg, self_nm)  # re-set / changed heartbeat: count anew
    start_ts = int(time.time())
    # Identity token (pid-reuse guard): handed to the child in its environ and recorded in the
    # state file; the beater writes it to {hb_dir}/<pid>.tok under a held flock (M1).
    token = f"{self_nm}:{start_ts}:{os.urandom(4).hex()}"
    child_env = cfg.child_env()
    child_env["CCT_HB_TOKEN"] = token
    # R4: the beater outlives renames, so it is addressed by identity. Empty when the session
    # has no record: the loop then falls back to the argv name.
    hb_map = mapping.load_listing(cfg, self_nm) or {}
    ident = str(hb_map.get("cct_uuid") or "")
    child_env["CCT_HB_IDENT"] = ident
    # ARGV-vector child (HB-06): the message is a positional arg, never a shell
    # token. start_new_session -> survives the caller (HB-05).
    child = _spawn_detached(
        [
            *helper_argv(),
            "_hb-loop",
            "--cct-dir",
            cfg.cct_dir,
            self_nm,
            str(interval),
            str(start_ts + duration),
            msg,
        ],
        child_env,
    )
    if not _await_arm(cfg, child.pid, token):
        # Proceed, loudly: the beater may yet arm, and refusing would wedge heartbeats behind a
        # child we cannot see. Said out loud because the row is then NOT proof of an armed
        # beater, and the next replacement will refuse to clear it while that pid is alive.
        print(
            f"cct heartbeat: WARNING — the beater (pid {child.pid}) did not register its "
            f"identity within {cfg.hb_arm_wait:g}s. It may still be starting, or its identity "
            f"file could not be written. Starting anyway; until it registers, cct cannot prove "
            f"that pid is ours, so a replacement will neither kill it nor clear its row.",
            file=sys.stderr,
        )
    from . import schema

    write_json_atomic(
        _state(cfg, self_nm),
        schema.stamp(
            {
                "pid": child.pid,
                "hb_token": token,
                "message": msg,
                "interval_s": interval,
                "duration_s": duration,
                "started_at": start_ts,
                "beats": 1,  # its beater stamps the .tok on each good beat
                "cct_uuid": ident,  # a new agent under this name is not told about this one
            },
            "heartbeat",  # VER-02: no-op at baseline (byte-identical state file)
        ),
    )
    print(
        f"cct heartbeat: '{self_nm}' kicks every {interval}s for {duration}s (pid={child.pid})",
        file=sys.stderr,
    )
    return 0


def _register_hb_token(cfg: Config) -> Any:
    """Beater writes its CCT_HB_TOKEN to ``{hb_dir}/<pid>.tok`` and holds an flock on it for life.

    A killer proves we are live by finding the lock un-acquirable (``_hb_verdict`` == HB_OURS).
    Returns the held handle (keep it open), or None if registration failed: best-effort, the
    beater then simply is not individually identity-guarded.
    """
    token = os.environ.get("CCT_HB_TOKEN", "")
    if not token:
        return None
    with contextlib.suppress(OSError):
        privdirs.makedirs(cfg.hb_dir)
        # SIM115 suppressed: the handle must OUTLIVE this call (the flock is held for life).
        fh = open(_tok_path(cfg, os.getpid()), "w")  # noqa: SIM115
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held until the process dies
        fh.write(token)
        fh.flush()
        return fh
    return None


def _unregister_hb_token(fh: Any, path: str) -> None:
    """Beater removes its own ``.tok`` on exit (SIGTERM/normal); releases the lock (M1)."""
    if fh is None:
        return
    with contextlib.suppress(OSError):
        os.unlink(path)
    with contextlib.suppress(OSError):
        fh.close()  # releases the flock (the OS also does this on process death)


def _current_name(cfg: Config, ident: str, fallback: str) -> str:
    """The session's name RIGHT NOW, resolved from its identity (R4).

    The beater outlives renames; addressing by the name it was launched with made every beat
    after a rename exit 3 while the status bar kept counting down. Resolved per beat from the
    stable id; no record (legacy row) falls back to the argv name, never an error.
    """
    if not ident:
        return fallback
    from . import ids as ids_mod
    from .errors import CctError

    try:
        rec = ids_mod.load_record(cfg, ident)
    except CctError:
        # F2: a record written by a NEWER cct raises (VER-03). The beater runs for hours and
        # may straddle a deploy, so it must not die here: treat it as can't-resolve.
        return fallback
    return str((rec or {}).get("name") or "") or fallback


def _step(cfg: Config, verb: str, *args: str) -> int | None:
    """One hidden verb in a FRESH cct process; its rc, or None when it could not be started."""
    try:
        return subprocess.run(
            [*helper_argv(), verb, "--cct-dir", cfg.cct_dir, *args],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=cfg.child_env(),
        ).returncode
    except OSError:
        return None  # a deploy is moving the launcher: the next beat tries again


def hb_loop(
    cfg: Config,
    world: World,  # noqa: ARG001 — CLI handler signature symmetry (cfg, world, …)
    name: str,
    interval: int,
    end_ts: int,
    msg: str,
) -> int:
    """Hidden `_hb-loop` body: the detached beater. It only sleeps and spawns.

    NO IMPORT may happen here after the first sleep: the checkout changes under this process.
    """
    interval, end_ts = int(interval), int(end_ts)
    tok_fh = _register_hb_token(cfg)  # M1: file+flock identity, replaces the environ read
    try:
        while True:
            time.sleep(interval)
            if time.time() >= end_ts:
                break
            rc = _step(cfg, "_hb-beat", name, msg)
            if rc in (0, EXIT_UNCONFIRMED) and tok_fh is not None:
                with contextlib.suppress(OSError):
                    os.utime(tok_fh.fileno())  # the last good beat; never a row rewrite
        _step(cfg, "_hb-expire", name, str(os.getpid()))
    finally:
        _unregister_hb_token(tok_fh, _tok_path(cfg, os.getpid()))
    return 0


def beat(cfg: Config, world: World, name: str, msg: str) -> int:
    """Hidden `_hb-beat`: ONE tick. rc is `cct send`'s.

    The send goes through `cmd_send --_no-attribution`, which types only into the caller's own
    session; a caller the tree places elsewhere is refused before its tick is counted.
    """
    from . import provenance

    # R4: address by identity, not by name. --_no-attribution (PST/F-HB): the beat carries its
    # own "[heartbeat]" prefix, and "[from <beater>]" in front of it would be noise and a lie.
    cur = _current_name(cfg, os.environ.get("CCT_HB_IDENT", ""), name)
    real = provenance.tree_name(cfg, world)
    if real and real != names.slug(cur):
        raise usage(f"cct _hb-beat: refused: this process runs in '{real}', not '{cur}'")
    nudge = count_tick(cfg, cur)
    body = f"[heartbeat] {msg}"
    rc = subprocess.run(  # argv vector — body never touches a shell
        [*helper_argv(), "send", "--_no-attribution", cur, f"{body} {nudge}" if nudge else body],
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=cfg.child_env(),
    ).returncode
    if rc not in (0, EXIT_UNCONFIRMED):  # 5 = typed, unproven: not an error here
        errlog.note(
            cfg, "heartbeat", "beat send failed", f"rc {rc} to {cur}", throttle_s=3600, key=cur
        )
    return rc


def expire(cfg: Config, name: str, pid: int) -> int:
    """Hidden `_hb-expire`: the beater's clean end. Only for the beater itself.

    A pid in argv proves nothing (every row shows it), so the caller must BE that process's child
    and hold the row's token.
    """
    token = os.environ.get("CCT_HB_TOKEN", "")
    # HB-STATUS: under the name the session answers to NOW, or the tombstone resurrects the dead one
    cur = _current_name(cfg, os.environ.get("CCT_HB_IDENT", ""), name)
    st = read_json(_state(cfg, cur))
    if pid != os.getppid() or not token or not isinstance(st, dict) or st.get("hb_token") != token:
        raise usage("cct _hb-expire: refused: only a heartbeat's own beater may expire it")
    _write_tombstone(cfg, cur, pid=pid, token=token)
    return 0


def _row_is_ours(base: dict[str, Any], pid: int, token: str) -> bool:
    """True iff this row records THIS beater: same pid, and same token when we have one.

    Pid equality is exact rather than merely suggestive: we are the writer, so we are alive,
    and no other live process holds our pid. The token is defence in depth for a row written
    by a different cct; a pid-only check would preserve the property, which is why the token
    half is stated here rather than separately armed.
    """
    if base.get("pid") != pid:
        return False
    return not token or base.get("hb_token") == token


def _write_tombstone(cfg: Config, name: str, pid: int = 0, token: str = "") -> None:
    """Replace a cleanly-expired heartbeat's live state with a TOMBSTONE (HB-STATUS).

    Keeps the config + started_at, drops pid/token, stamps ``expired_at``, so status and
    --list show 'expired at <ts>' instead of a row that vanished. Best-effort.

    OWNERSHIP IS CHECKED FIRST (HBI). Without it, a beater that outlived a replacement stamped
    ``expired_at`` over the REPLACEMENT's live row and dropped its pid and token: --list read
    "exprd ... pid=-" while that beater was kicking, and ``--stop`` reported success, unlinked
    the row and left it running with no record anywhere. A tombstone is a statement about OUR
    OWN run ending, so it may only overwrite our own row — and with no row at all there is
    nothing of ours to tombstone, so nothing is minted.
    """
    from . import schema

    base = read_json(_state(cfg, name))
    base = base if isinstance(base, dict) else {}
    if not _row_is_ours(base, pid, token):
        return  # someone else's row (or none): never clobber what we do not own
    try:
        _archive(cfg, _state(cfg, name), name)  # the tombstone drops pid and token
    except CctError as e:
        errlog.note(cfg, "heartbeat", "expired row not archived, left as it is", str(e))
        return
    tomb = {
        "message": base.get("message", ""),
        "interval_s": base.get("interval_s"),
        "duration_s": base.get("duration_s"),
        "started_at": base.get("started_at"),
        "expired_at": int(time.time()),
    }
    with contextlib.suppress(OSError):
        write_json_atomic(_state(cfg, name), schema.stamp(tomb, "heartbeat"))


def _last_beat(cfg: Config, st: dict[str, Any]) -> int:
    """Epoch of the last good beat: the mtime of OUR .tok, never older than the start."""
    started = int(st.get("started_at", 0) or 0)
    pid = _row_pid(st)
    if pid and _tok_is_ours(cfg, pid, st):
        with contextlib.suppress(OSError):
            return max(started, int(os.stat(_tok_path(cfg, pid)).st_mtime))
    return started


def _health(cfg: Config, kind: str, st: dict[str, Any], now: float) -> str:
    """'gone' (no beater), 'late' (beater runs, beats do not get through) or ''.

    A display and notice verdict only: the reaper and `_hb-status` stay on the pid.
    """
    if kind == "stale" or (kind == "live" and _row_verdict(cfg, st) == HB_GONE):
        return "gone"
    if kind != "live" or st.get("beats") != 1:  # an older beater stamps nothing
        return ""
    end = int(st.get("started_at", 0) or 0) + int(st.get("duration_s", 0) or 0)
    # one beat may itself wait the whole settle timeout inside `cct send`
    limit = max(2 * int(st.get("interval_s", 0) or 0), 60) + cfg.send_settle_timeout
    return "late" if now < end and now - _last_beat(cfg, st) > limit else ""


def _claim(path: str, text: str = "") -> bool:
    """Create `path` exclusively; False when another pass already has."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with open(fd, "w") as fh:
        fh.write(text)
    return True


def _seen_twice(mark: str, last: int, gap: int) -> bool:
    """True once the SAME stall (same last good beat) was already seen `gap` seconds ago.

    A laptop that just woke has old beats on every row until each beater's sleep ends.
    """
    try:
        with open(mark) as fh:
            same = fh.read().strip() == str(last)
        age = time.time() - os.stat(mark).st_mtime
    except OSError:
        same, age = False, 0.0
    if not same:
        write_json_atomic(mark, last)
    return same and age >= gap


def _notice_one(cfg: Config, world: World, name: str) -> None:
    """Tell the OWNER of one dead or stuck beater: once per beater and state."""
    from . import alerts

    kind, st = _classify(cfg, name)
    if st is None or kind not in ("live", "stale") or st.get("beats") != 1:
        return
    now = time.time()
    interval = int(st.get("interval_s", 0) or 0)
    state = _health(cfg, kind, st, now)
    rand = str(st.get("hb_token") or "").rsplit(":", 1)[-1]
    over = now >= int(st.get("started_at", 0) or 0) + int(st.get("duration_s", 0) or 0)
    if not state or over or not re.fullmatch(r"[0-9a-f]+", rand):
        return
    # a row's name is only a file name, and a host part would relay (which can wake a remote
    # agent): validate_name refuses it
    names.validate_name(name, what="heartbeat owner")
    owner = str((mapping.load_listing(cfg, name) or {}).get("cct_uuid") or "")
    if owner != str(st.get("cct_uuid") or ""):
        return  # a new agent under an old name
    folder = os.path.join(cfg.hb_dir, "notices")
    privdirs.makedirs(folder)
    last = _last_beat(cfg, st)
    mark = os.path.join(folder, f"{rand}.late")
    if state == "late" and not _seen_twice(mark, last, max(interval, 60)):
        return
    route = alerts._route(cfg, world, name)  # noqa: SLF001 — one route table
    if route not in ("live", "park") or not _claim(os.path.join(folder, f"{rand}.{state}.sent")):
        return
    what = "its beater is gone" if state == "gone" else "its beats do not get through"
    text = (
        f"Your heartbeat (every {_hb_fmt(interval)}) is not running: {what}; last good beat "
        f"{_fmt_ts(last)}. Check `cct heartbeat status`, then arm it again (`cct heartbeat "
        f"<message> <interval> <duration>`) or remove it (`cct heartbeat --stop`)."
    )
    rc = alerts._deliver(cfg, world, name, route, text)  # noqa: SLF001
    if rc not in (0, EXIT_UNCONFIRMED):
        errlog.note(cfg, "heartbeat", "stale notice not delivered", f"rc {rc} to {name}")


def notice_dead(cfg: Config, world: World) -> None:
    """One sweep over the rows (monitor pass and the parked tick): notify, never change a row."""
    for name in _row_names(cfg):
        with errlog.swallow(cfg, "heartbeat", "checking a heartbeat for a notice failed"):
            _notice_one(cfg, world, name)


def stop(cfg: Config, world: World) -> int:
    """Stop the heartbeat of THIS session, proven by its process tree. No other row is touched."""
    self_nm = self_session_name(cfg, world)
    if not self_nm:
        raise usage("cct heartbeat --stop: not inside tmux (no self target)")
    if not os.path.isfile(_state(cfg, self_nm)):
        print(f"cct heartbeat: no active heartbeat on '{self_nm}'", file=sys.stderr)
        return 0
    outcome, orphan_pid = _kill_existing(cfg, self_nm)
    if outcome is UNMANAGED:
        # It did NOT stop, so rc 0 would be a success we never verified: EXIT_FAILED.
        print(
            f"cct heartbeat: could NOT stop '{self_nm}' — pid {orphan_pid} is still running and "
            f"cct cannot tell whose it is: a beater of ours that never registered its identity, "
            f"OR an unrelated process the OS recycled that pid onto. NOT killed, and the row was "
            f"NOT cleared. VERIFY BEFORE "
            f"KILLING (`ps -p {orphan_pid} -o pid,etime,args`): cct cannot attribute this pid, so "
            f"do not kill it on cct's word. Recorded in {_orphan_path(cfg, self_nm)}",
            file=sys.stderr,
        )
        return EXIT_FAILED
    print(f"cct heartbeat: stopped on '{self_nm}'", file=sys.stderr)
    return 0


def _list_row(name: str, kind: str, st: dict[str, Any], ticks: int = 0, health: str = "") -> str:
    """One `--list` row (HB-STATUS): live/late/expired/stale tag + config + REMAINING."""
    iv, dur = st.get("interval_s", "?"), st.get("duration_s", "?")
    if kind == "live" and health != "gone":
        started = int(st.get("started_at", 0) or 0)
        rem = max(0, started + int(st.get("duration_s", 0) or 0) - int(time.time()))
        tag, remaining = "●late " if health == "late" else "●live ", _hb_fmt(rem)
    elif kind == "expired":
        tag, remaining = "○exprd", "expired"
    else:  # stale
        tag, remaining = "○stale", "stale"
    pid = st.get("pid")
    return (
        f"  {tag}  {name:<30}  every {iv}s for {dur}s  remaining={remaining}  "
        f"pid={pid or '-'}  ticks={ticks}"
    )


def list_all(
    cfg: Config,
    world: World,  # noqa: ARG001 — CLI handler signature symmetry (cfg, world, …)
    out: TextIO | None = None,
) -> int:
    """List every recorded heartbeat: live/expired/stale + config + REMAINING (HB-STATUS)."""
    out = sys.stdout if out is None else out
    found = False
    for name in _row_names(cfg):
        kind, st = _classify(cfg, name)
        if kind == "newer":
            print(f"cct heartbeat: skipping '{name}' — newer schema (upgrade cct)", file=sys.stderr)
            continue
        if kind == "none":
            continue
        found = True
        health = _health(cfg, kind, st or {}, time.time())
        print(_list_row(name, kind, st or {}, read_ticks(cfg, name), health), file=out)
    if not found:
        print("cct heartbeat: no active heartbeats", file=sys.stderr)
    return 0


def status_report(
    cfg: Config,
    world: World,
    name: str | None = None,
    out: TextIO | None = None,
) -> int:
    """`cct heartbeat status [name]` (HB-STATUS): a human STATE line plus a scriptable rc.

    Default target = this session. rc 0 live, rc 1 stale, late or expired (the text says which),
    rc 2 none (never armed). Distinct from the internal ``_hb-status`` tmux byte-contract.
    """
    out = sys.stdout if out is None else out
    target = name or self_session_name(cfg, world)
    if not target:
        raise usage("cct heartbeat status: not inside tmux — pass a <name>")
    kind, st = _classify(cfg, target)
    if kind == "newer":
        print(f"cct heartbeat: '{target}' — newer schema (upgrade cct)", file=out)
        return 1
    if kind == "none":
        print(f"cct heartbeat: '{target}' — no heartbeat (never armed)", file=out)
        return 2
    st = st or {}  # live/expired/stale always carry a state dict (narrows for mypy)
    iv = int(st.get("interval_s", 0) or 0)
    dur = int(st.get("duration_s", 0) or 0)
    if kind == "expired":
        print(
            f"○ {target}  EXPIRED at {_fmt_ts(int(st.get('expired_at', 0) or 0))}  "
            f"(was: every {_hb_fmt(iv)} for {_hb_fmt(dur)})",
            file=out,
        )
        return 1
    health = _health(cfg, kind, st, time.time())
    if health == "gone":
        print(
            f"○ {target}  STALE — beater gone (pid {st.get('pid')}), no clean expiry; the row "
            f"stays until its own session re-arms or stops it",
            file=out,
        )
        return 1
    if health == "late":
        print(
            f"● {target}  LATE — beats do not get through; last good beat "
            f"{_fmt_ts(_last_beat(cfg, st))}",
            file=out,
        )
        return 1
    started = int(st.get("started_at", 0) or 0)
    now = int(time.time())
    nxt = iv - ((now - started) % iv) if iv > 0 else 0
    rem = max(0, started + dur - now)
    expires = _fmt_ts(started + dur) if dur > 0 else "never"
    print(
        f"● {target}  next beat in {_hb_fmt(nxt)}  remaining {_hb_fmt(rem)}  expires {expires}"
        f"  ticks {read_ticks(cfg, target)}",
        file=out,
    )
    return 0


def _hb_fmt(s: int) -> str:
    """Duration seconds -> compact string, byte-matching cct1's _hb-status fmt (TMX-03).

    >=1h exact -> `Xh`; >=1h -> `XhYm`; >=1m exact -> `Xm`; >=1m -> `XmYs`; else `Xs`.
    """
    s = int(s)
    if s >= 3600 and s % 3600 == 0:
        return f"{s // 3600}h"
    if s >= 3600:
        return f"{s // 3600}h{(s % 3600) // 60}m"
    if s >= 60 and s % 60 == 0:
        return f"{s // 60}m"
    if s >= 60:
        return f"{s // 60}m{s % 60}s"
    return f"{s}s"


def hb_status(
    cfg: Config,
    world: World,  # noqa: ARG001 — CLI handler signature symmetry (cfg, world, …)
    name: str,
    out: TextIO | None = None,
) -> int:
    """_hb-status <name>: the tmux status-bar contract (HB-07 / TMX-03).

    Prints `♥ <to-next-beat> ↻<interval> · <total-remaining>` for a LIVE heartbeat (the tail
    is omitted when nothing remains) and nothing otherwise. ~/.tmux.conf reads this every
    status-interval, so the FORMAT is a contract and byte-matches the monolith's fmt().
    """
    out = sys.stdout if out is None else out
    try:
        st = _read_state(_state(cfg, name))
    except CctError:
        return 0  # newer hb state -> the tmux status line prints nothing, never a traceback
    if not isinstance(st, dict) or not _pid_alive(st.get("pid", 0)):
        return 0
    started = int(st.get("started_at", 0) or 0)
    dur = int(st.get("duration_s", 0) or 0)
    iv = int(st.get("interval_s", 0) or 0)
    now = int(time.time())
    if dur > 0 and now >= started + dur:  # expired
        return 0
    nxt = iv - ((now - started) % iv) if iv > 0 else 0  # live countdown to the NEXT beat
    rem = started + dur - now if dur > 0 else 0  # total time until the whole HB expires
    tail = f" · {_hb_fmt(rem)}" if rem > 0 else ""
    print(f"♥ {_hb_fmt(nxt)} ↻{_hb_fmt(iv)}{tail}", file=out)
    return 0
