"""monitor / classify / nudge / title-drift + idle reaper (TEST_SPEC §9+10).

Classification goes through the ONE engine marker table (engines.classify) —
monitor grows NO copy of marker knowledge (REVIEW item 4: the three-copy drift
is the disease being cured). All monitor state lives under MON_DIR (MON-12).
Cooldowns/thresholds are guarded against backward clock jumps (X-08): elapsed
is clamped to >=0 so a rewound clock never fire-storms or deadlocks.
"""

from __future__ import annotations

import contextlib
import fnmatch
import os
import sqlite3
import sys
import time
from typing import TYPE_CHECKING, Any

from . import (
    apierr,
    autoresume,
    boxstuck,
    codexid,
    codexstart,
    engines,
    errlog,
    panegone,
    privdirs,
    reaper,
    registry,
    shadow,
    streaming,
    transcripts,
)
from . import budget as budget_mod
from . import mapping as mapping_mod
from . import names as names_mod
from .bus import log_message
from .errors import CctError, failed
from .procutil import pid_alive as _pid_alive
from .rename import rename_session, set_title
from .throttle import throttle

if TYPE_CHECKING:
    from collections.abc import Callable, Collection
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = [
    "DEFAULT_PROTECT",
    "DEFAULT_REAP_AFTER",
    "DRIFT_STABLE_SECS",
    "LOGIN_COOLDOWN",
    "NUDGE_COOLDOWN",
    "check_title_drift",
    "classify",
    "engine_of",
    "idle_report",
    "is_grid",
    "monitor_pass",
    "reap_block",
    "reap_due",
    "reap_ok",
    "run",
]

# reaper gate defaults
DEFAULT_REAP_AFTER = 14400  # 4h
DEFAULT_PROTECT: tuple[str, ...] = ()  # public default empty; profile sets its list
NUDGE_COOLDOWN = 180
LOGIN_COOLDOWN = 1800  # 30 min
DRIFT_STABLE_SECS = 25


def is_grid(name: str) -> bool:
    """True for grid viewer sessions (excluded everywhere, MON-10/C4)."""
    return name.endswith("-grid")  # MON-10 / C4: viewers, excluded everywhere


def _elapsed(now: float, last: float) -> float:
    """Clamped elapsed seconds (X-08).

    A backward clock jump reads as 0 (not-due), never negative — no firestorm,
    no deadlock.
    """
    return max(0.0, now - last)


# ── state files (MON_DIR only) ──────────────────────────────────────────────
def _state_path(cfg: Config, name: str, ext: str) -> str:
    return os.path.join(cfg.mon_dir, f"{name}.{ext}")


def _read_int(path: str, default: int = 0) -> int:
    try:
        with open(path) as fh:
            return int(fh.read().strip() or default)
    except (OSError, ValueError):
        return default


def _write(path: str, text: str | int) -> None:
    privdirs.makedirs(os.path.dirname(path))
    with open(path, "w") as fh:
        fh.write(str(text))


def _rm(path: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)


# ── classification (via the ONE table) ──────────────────────────────────────
def classify(cfg: Config, world: World, name: str) -> str:
    """Classify a live session's state (see `classify_with_pane`)."""
    return classify_with_pane(cfg, world, name)[0]


def classify_with_pane(cfg: Config, world: World, name: str) -> tuple[str, str | None]:
    """`(state, visible pane)` of a live session; the pane is None when it was never read.

    Empty/uncapturable pane -> dormant (MON-01). Everything else routes through
    engines.classify (bottom-row precedence, MON-02) — no marker knowledge lives
    here. Error states pass the SAME stale-pane time-gate the send path uses
    (transcripts.time_gate_error): a replayed pre-start error is history —
    which also kills the replayed-401 false-alarm DM class.

    The dead flag, the cursor, the plain and the SGR capture ride ONE tmux exec (`Tmux.frame`,
    the read `cct send` and `cct top` already take): 1 spawn per session instead of 3, which
    is what made a sweep over 100+ agents cost seconds of CPU at load 30. A tmux that cannot
    give a frame (or a double without one) falls back to the three separate reads.
    """
    frame_fn = getattr(world.tmux, "frame", None)
    fr = frame_fn(name) if frame_fn else None
    if fr.dead if fr else world.tmux.pane_dead(name):
        # #112: a pane whose process EXITED but was kept on screen (remain-on-exit: a crashed
        # pty-host face awaiting its holder's respawn, or a respawn storm the holder gave up
        # on). The screen still shows the last prompt, so the text ladder below would read it
        # as idle and `who`/`ls` would paint a dead agent as working. Checked BEFORE the
        # capture: it is a property of the pane, not of what is painted on it.
        return "dead-pane", None
    pane = fr.plain if fr else world.tmux.capture_pane(name)
    if not pane.strip():
        return "dormant", pane
    tail = "\n".join([ln for ln in pane.splitlines() if ln.strip()][-6:])
    m = mapping_mod.load_listing(cfg, name) or {}
    eng = m.get("engine") or "claude"
    # #15: the cursor decides whether the input row is really empty (a painted
    # hint with the cursor at the start is not a draft).
    if fr:
        empty = engines.input_is_empty(eng, fr.plain, fr.cursor, fr.esc)
    else:
        from .messaging import _input_empty

        empty = _input_empty(world.tmux, name, eng)
    raw = streaming.promote(world.tmux, name, eng, engines.classify(eng, tail, input_empty=empty))
    state = transcripts.time_gate_error(cfg, m, eng, raw, tail)
    # after the gate: a replayed error re-reads the same six rows, which do not show a form either
    state = engines.on_screen(eng, pane, state, empty)
    # the wrapped error row can reach above the 6-row tail
    if eng == "codex" and codexstart.model_error(pane):
        state = "blocked"
    from . import wedge

    wedged = wedge.detect(cfg, world, name, pane=pane, state=state, m=m)
    return ("wedged" if wedged else state), pane


def engine_of(cfg: Config, name: str) -> str:
    """Engine recorded for a session, defaulting to 'claude'."""
    return (mapping_mod.load_listing(cfg, name) or {}).get("engine") or "claude"


# ── title-drift heal (MON-08/09) ────────────────────────────────────────────
def _latest_title(cfg: Config, m: dict[str, Any]) -> str:
    """The title in the session's CURRENT file (TRL: a rolled session titles the terminal one)."""
    jf = transcripts.locate(cfg, m)
    if not jf:
        return ""
    title, _sid, _cwd = transcripts.scan_transcript(jf)
    return title or ""


def _valid_name(title: str) -> bool:
    try:
        names_mod.validate_name(title)
    except CctError:
        return False
    return True


def check_title_drift(  # noqa: PLR0911 guard-ladder of early returns reads clearer than nesting
    cfg: Config, world: World, name: str, now: float, *, reg_index: registry.RegIndex | None = None
) -> None:
    """Reconcile a bare in-TUI /rename after 2 STABLE passes.

    Collision -> skip+warn (never clobber). claude engine only.

    #50-B (plan D3): DEMOTED to a COSMETIC name refresh. The heal still runs
    through rename_session, but under identity v2 that is a one-field `name`
    write on a uuid-keyed record — linkage (cct_uuid, engine uuid, registry
    session_id) can no longer break, whichever side renames first. #46's
    "either side converges within one monitor pass" acceptance inherits here.
    """
    if engine_of(cfg, name) != "claude":
        return
    registry.heal_from_mapping(cfg, name, index=reg_index)  # RSM-16 reconcile pass
    m = mapping_mod.load_listing(cfg, name) or {}
    uuid = m.get("uuid")
    if not uuid:
        return
    title = _latest_title(cfg, m)
    obs = _state_path(cfg, name, "title")
    if not title or title == name or not _valid_name(title):
        # a title that is no valid session name ("cct-architect (2)": the old title plus the
        # " (N)" a collision adds) is never a rename target: the check would refuse it anyway
        _rm(obs)
        return
    # stability gate: same drifting title on two consecutive passes, >= stable secs
    if os.path.exists(obs):
        try:
            with open(obs) as fh:
                ts_s, _, prev_title = fh.read().partition("\t")
            prev_ts = float(ts_s or 0)
        except (OSError, ValueError):
            prev_ts, prev_title = 0.0, ""
        if prev_title != title:
            _write(obs, f"{now}\t{title}")
            return
        if _elapsed(now, prev_ts) < DRIFT_STABLE_SECS:
            return
    else:
        _write(obs, f"{now}\t{title}")
        return
    former = str(m.get("former_name") or "")
    if former and title == former:
        # RNI-02 (incident 2026-08-19/20): the MAPPING is right and the TITLE is
        # STALE — a cct rename moved every surface but the in-TUI title, or a
        # respawn restored the old title from carried context. Healing that by
        # renaming the mapping BACK is what lost USER his history: `cct <newname>`
        # then matched nothing and verbatim-created a blank impostor. So heal the
        # surface that is actually wrong. Only the IMMEDIATELY previous name is
        # protected (former_name is overwritten by the next rename); to make the
        # old name real again, `cct rename` it — that updates the intent, and a
        # bare /rename back to it can no longer be told apart from the incident.
        set_title(cfg, world, name, m.get("engine") or "claude")
        _write(obs, f"{now}\t{title}")  # re-arm the stability gate: re-issue at most 1/window
        print(
            f"  ↳ stale-title '{name}': the pane still says '{title}' (its FORMER "
            f"name) — re-issued /rename '{name}'; mapping KEPT",
            file=sys.stderr,
        )
        return
    # collision guard
    if world.has_live(title):
        print(
            f"  ↳ title-drift '{name}' → '{title}' SKIPPED (target is a live "
            f"session — manual rename needed)",
            file=sys.stderr,
        )
        return
    if mapping_mod.exists(cfg, title):
        print(
            f"  ↳ title-drift '{name}' → '{title}' SKIPPED (mapping exists "
            f"for target — manual review)",
            file=sys.stderr,
        )
        return
    try:
        rename_session(cfg, world, name, title, send_tui=False)  # title already NEW
    except Exception as e:  # noqa: BLE001 — heal must never crash the pass
        from . import errlog

        errlog.note(
            cfg,
            "monitor",
            "title-drift rename failed",
            f"{name} -> {title}: {e}",
            throttle_s=3600.0,
            key=name,
        )
        print(f"  ↳ title-drift '{name}' → '{title}' rename FAILED: {e}", file=sys.stderr)
        return
    _rm(obs)
    log_message(
        cfg,
        "cct-monitor",
        "cct",
        "global",
        "normal",
        "rename",
        f"self-heal: '{name}' → '{title}' (customTitle drift; tmux+mapping+registry reconciled)",
    )
    print(f"  ↳ SELF-HEALED title-drift '{name}' → '{title}'", file=sys.stderr)


# ── reaper gates (RP-01..08) ────────────────────────────────────────────────
def reap_due(activity_epoch: float | None, now: float, after: float) -> bool:
    """Pure boundary gate (RP-07): idle strictly longer than `after`."""
    if activity_epoch is None:
        return False
    return _elapsed(now, activity_epoch) > after


def reap_block(cfg: Config, world: World, name: str, protect: Collection[str]) -> str | None:
    """Why `name` must not be reaped (a short human reason), or None when it may be.

    protect list (names or patterns), attached-client, engine==claude, uuid present, no LIVE
    heartbeat, no open fleet-report needs-human item. Conservative order, cheap first.
    """
    if any(fnmatch.fnmatchcase(name, p) for p in protect):  # RP-05: whole name, never a substring
        return "on the protect list"
    if world.tmux.is_attached(name):  # RP-11: human watching
        return "a client is attached"
    m = mapping_mod.load_listing(cfg, name) or {}
    if (m.get("engine") or "claude") != "claude":  # RP-02/03
        return "not a claude session"
    if not m.get("uuid"):  # RP-04
        return "no uuid (not resumable)"
    hb = os.path.join(cfg.hb_dir, name + ".json")  # RP-06
    if os.path.isfile(hb):
        from .jsonio import read_json

        pid = (read_json(hb) or {}).get("pid", 0)
        if isinstance(pid, int) and pid > 0 and _pid_alive(pid):
            return "live heartbeat"
    return reaper.needs_human_block(cfg, name)


def reap_ok(cfg: Config, world: World, name: str, protect: Collection[str]) -> bool:
    """The non-time gates: True when `reap_block` finds no reason to spare the session."""
    return reap_block(cfg, world, name, protect) is None


def idle_report(
    cfg: Config,
    world: World,
    days: float,
    protect: Collection[str] = (),
    now: float | None = None,
) -> list[dict[str, Any]]:
    """cct-43: live sessions idle for at least `days` days, oldest first. Read-only, types nothing.

    Each row: name, idle (seconds), `state` (what the reaper will do next: `would-ask`,
    `asked`, `kept` or `spared`) and `why` (the spare reason, the KEEP end, or the ask time).
    """
    now = time.time() if now is None else now
    rows: list[dict[str, Any]] = []
    for name in world.tmux.list_session_names():
        act = world.tmux.window_activity(name)
        if is_grid(name) or act is None:
            continue
        idle = _elapsed(now, act)
        if idle < days * 86400:
            continue
        st = reaper.load(cfg, name)
        why = reap_block(cfg, world, name, protect)
        state, note = "would-ask", ""
        if why is not None:
            state, note = "spared", why
        elif st["keep_until"] > now:
            state, note = "kept", f"KEEP holds for {reaper.human_age(st['keep_until'] - now)}"
        elif st["asked"] is not None:
            state, note = "asked", f"asked {reaper.human_age(now - st['asked'])} ago"
        rows.append({"name": name, "idle": int(idle), "state": state, "why": note})
    return sorted(rows, key=lambda r: -r["idle"])


# ── one pass ────────────────────────────────────────────────────────────────
def _replay_stranded(cfg: Config, world: World, name: str, eng: str, out: TextIO) -> None:
    """#99 OBX: replay sends whose sender died, on a pane the sweep has just read as idle.

    The monitor is the journal's third "next idle", and the only one that needs no sender and
    no revive: a stranded row on a target nobody messages again would otherwise wait forever.
    A stat() per idle session when the journal is empty; a refusal is printed, never raised,
    so one row cannot stop the sweep.
    """
    from . import outbox

    if not outbox.has_rows(cfg, name):
        return
    try:
        for _msg_id, verdict in outbox.replay(cfg, world, name, eng, out=out):
            print(f"  ↳ outbox replay '{name}': {verdict}", file=out)
    except CctError as e:
        print(f"  ↳ outbox replay REFUSED '{name}': {e}", file=out)


# States in which parked mail is worth a visit: a ready prompt, or a box with text in it (a stuck
# pane is `input_busy`, and the replay's own readiness check refuses what is not ours to clear).
_PARKED_STATES = ("idle", "idle_bg", "input_busy")


def _visit_parked(cfg: Config, world: World, name: str, eng: str, state: str, out: TextIO) -> None:
    """The journal's and the stuck-box flag's visit to one pane (the sweep and the tick)."""
    if state in _PARKED_STATES:
        _replay_stranded(cfg, world, name, eng, out)  # #99 OBX: a "next idle"
        boxstuck.heal(cfg, world, name, eng)  # Fable 4 #8 + M22 A: the flag follows the box


def watch_pass(cfg: Config, world: World, name: str, out: TextIO | None = None) -> bool:
    """One visit of the parked-row watcher: replay if the pane is idle; False = the pane is gone."""
    out = sys.stderr if out is None else out
    if name not in set(world.tmux.list_session_names()):
        return False
    _visit_parked(cfg, world, name, engine_of(cfg, name), classify(cfg, world, name), out)
    return True


def parked_tick(cfg: Config, world: World, out: TextIO | None = None) -> int:
    """M22 A: the periodic trigger parked mail waits for, on hosts that run no `cct monitor`.

    Mail parked behind box text was replayed only by the NEXT SEND (which hits the same guard) or
    by the monitor sweep, and the sweep only visited `idle` panes, so a stuck pane (`input_busy`)
    was never visited either: no replay, no age-based flag, no alert. This visits every pane that
    has a journal file or a stuck-box record, once per call; a stat of two directories when there
    are none. Returns how many panes it visited.
    """
    out = sys.stderr if out is None else out
    from . import outbox

    _heartbeat_notices(cfg, world)  # before the early return: a dead beater parks no mail
    names = sorted(set(outbox.targets(cfg)) | set(boxstuck.flagged_names(cfg)))
    if not names:
        return 0
    live = set(world.tmux.list_session_names())
    visited = 0
    for name in names:
        if name not in live:
            continue
        visited += 1
        _visit_parked(cfg, world, name, engine_of(cfg, name), classify(cfg, world, name), out)
    return visited


def _heartbeat_notices(cfg: Config, world: World) -> None:
    """Tell owners about dead or stuck heartbeats; a failure never stops the pass it rides on."""
    with errlog.swallow(cfg, "monitor", "heartbeat notice pass failed"):
        from . import heartbeat

        heartbeat.notice_dead(cfg, world)


def _net_replay(cfg: Config, out: TextIO) -> None:
    """cct-15: deliver cross-host messages queued while a link was down, once per sweep.

    A directory scan when nothing is queued; an unreachable host costs one ssh timeout and
    leaves its rows queued for the next sweep.
    """
    from . import netoutbox, remote

    remote.revive_retriers(cfg)  # orphaned rows (their sender died) get a retrier again
    for host in netoutbox.pending_hosts(cfg):
        remote.replay(cfg, host, out)


def _ttl_sweep(cfg: Config, world: World, out: TextIO) -> None:
    """Reap expired TTL records; a failure is printed, never raised (the sweep goes on)."""
    from . import ttl

    ttl.sweep(cfg, world, out)


def _db_sweep(cfg: Config, out: TextIO) -> None:
    """#122: the sweep is a drain point for queued DB ops and a pull trigger for a stale replica.

    Once per sweep, after the sessions. Nothing here raises: a primary that is down leaves the
    rows pending and the replica as it was, and says so on `out`; the next sweep tries again.
    """
    from . import db, dbalerts, dbq

    if not db.enabled(cfg):
        return
    try:
        n = dbq.drain(cfg, out=out)
        if n:
            print(f"  ↳ db: drained {n} queued op(s) to the primary", file=out)
        if db.is_primary(cfg):  # a dead Litestream replica must be told, not just shown by status
            age, why = db.litestream_health(cfg)
            dbalerts.litestream(cfg, age, db.LITESTREAM_STALE_S, why)
        age = db.replica_age(cfg)
        if not db.is_primary(cfg) and (age is None or age > cfg.db_ttl):
            meta = db.pull(cfg, out=out)
            print(f"  ↳ db: replica refreshed to seq {meta['seq']}", file=out)
    except (CctError, sqlite3.Error, OSError) as e:
        # a locked or full database raises these unwrapped; they must not end the whole sweep
        print(f"  ↳ db: {e}", file=out)


def _kill_if_unmoved(cfg: Config, world: World, name: str, act: float | None, now: float) -> bool:
    """Kill `name` unless a KEEP arrived (W2) or its activity moved since the idle proof (B10).

    That proof is a few tmux reads old (reap_block: attach check, mapping, heartbeat, needs-human).
    A send that proved the pane idle and typed meanwhile moved the stamp: take the injection lock,
    re-read it, and spare a pane that moved rather than kill it between the send's settle and its
    verify.
    """
    # lock-only: a kill is not a message: it only must not interleave with an injection
    with throttle(cfg, gap=False), reaper.hold_unless_kept(cfg, name, now) as unkept:
        if not unkept or world.tmux.window_activity(name) != act:
            return False
        return bool(world.tmux.kill_session(name))


def _reap_stage(
    cfg: Config,
    world: World,
    name: str,
    reap: str,
    after: float,
    protect: Collection[str],
    now: float,
    out: TextIO,
    ask_window: float | None,
    results: dict[str, str],
    budget: list[int],
    clock: Callable[[], float],
) -> None:
    """Reap (or, when polite, ask then reap) one IDLE session. `idle_bg` never gets here."""
    act = world.tmux.window_activity(name)
    due = reap_due(act, now, after)
    # reap_due(None, …) is False, so act is a real epoch whenever due (the `or now` is an
    # unreachable type-narrowing fallback: _elapsed(now, now) == 0).
    iage = int(_elapsed(now, act or now))
    polite = ask_window is not None
    verdict = "reap"
    if polite:
        # An outstanding ask outlives the idle gate: the ask itself restarts the pane's activity.
        verdict = reaper.decide(cfg, name, act, now, due=due, window=ask_window or 0.0)
    elif not due:
        return
    if verdict in ("skip", "defer"):
        if verdict == "defer" and reap == "dry":
            print(f"  ↳ keep '{name}': KEEP deferral active", file=out)
        return
    why = reap_block(cfg, world, name, protect)
    if why is not None:
        if reap == "dry":
            print(f"  ↳ spared '{name}' (idle {reaper.human_age(iage)}): {why}", file=out)
        return
    if verdict == "wait":
        if reap == "dry":
            print(f"  ↳ asked '{name}': awaiting KEEP", file=out)
        return
    if verdict == "ask":
        _ask(cfg, world, name, reap, iage, ask_window or 0.0, clock, out, budget)
        return
    if reap != "on":  # dry: print, kill NOTHING
        print(f"  ↳ would-reap '{name}' (idle {iage // 3600}h, engine=claude, uuid✓)", file=out)
        return
    killed = _kill_if_unmoved(cfg, world, name, act, now)
    if killed:
        from . import status as status_mod  # local: status imports lifecycle

        _m = mapping_mod.load_listing(cfg, name) or {}
        status_mod.drop(cfg, name, str(_m.get("uuid") or ""))  # GRW
        log_message(
            cfg,
            "cct-monitor",
            name,
            "global",
            "normal",
            "reap",
            f"idle {iage}s → reaped to free RAM (auto-resumes on next message)",
        )
        print(f"  ↳ REAPED '{name}' (idle {iage // 3600}h) — resumes on send", file=out)
        results[name] = "reaped"


def _self_ask_stage(
    cfg: Config,
    world: World,
    name: str,
    reap: str,
    after: float,
    protect: Collection[str],
    now: float,
    out: TextIO,
    budget: list[int],
) -> None:
    """Self-deallocate mode: ASK a long-idle agent once per idle stretch; never kill anyone.

    The same guards as the reaper (attached client, live heartbeat, open needs-human item, ...);
    managers are asked too. `reap == "on"` sends, anything else only prints who would be asked.
    """
    act = world.tmux.window_activity(name)
    if (
        not reap_due(act, now, after)
        or not reaper.self_ask_due(cfg, name, now, after)
        or reaper.load(cfg, name)["keep_until"] > now  # answered KEEP (the text offers it): later
    ):
        return
    iage = int(_elapsed(now, act or now))
    why = reap_block(cfg, world, name, protect)
    if why is not None:
        if reap != "on":
            print(f"  ↳ spared '{name}' (idle {reaper.human_age(iage)}): {why}", file=out)
        return
    if budget[0] <= 0:
        print(f"  ↳ ask postponed '{name}' (per-sweep ask cap reached)", file=out)
        return
    budget[0] -= 1
    if reap != "on":
        print(
            f"  ↳ would-ask '{name}' to deallocate itself (idle {reaper.human_age(iage)})", file=out
        )
        return
    from . import messaging

    try:
        rc = messaging.send(
            cfg, world, name, reaper.self_ask_text(name, iage), from_override=reaper.ASK_SENDER
        )
    except CctError as e:
        if "died mid-send" not in str(e) or world.tmux.has_session(name):
            from . import errlog

            errlog.note(cfg, "monitor", "reaper ask not delivered", f"{name}: {e}")
            print(f"  ↳ ask FAILED '{name}': {e}", file=out)
            return
        # The text itself tells the agent to `cct kill` itself, and it did, while send was still
        # verifying: its pane is gone. That is the ask WORKING (2026-12-08: delta-marketing and
        # tracker, reported "FAILED" and left to be asked again), not a failure.
        slept = True
        rc = 0
    else:
        slept = False
        if rc not in (0, 5):  # 5 = typed, unproven: do not ask again every sweep
            print(
                f"  ↳ ask NOT DELIVERED '{name}' (send rc {rc}): asking again next sweep", file=out
            )
            return
    reaper.mark_asked(cfg, name, now, iage)
    log_message(
        cfg,
        "cct-monitor",
        name,
        "global",
        "normal",
        "reap-ask",
        f"idle {iage}s → asked to deallocate itself "
        + ("(it went to sleep as asked)" if slept else f"(send rc {rc})"),
    )
    print(f"  ↳ ASKED '{name}' (idle {reaper.human_age(iage)}) to deallocate itself", file=out)


def _ask(
    cfg: Config,
    world: World,
    name: str,
    reap: str,
    iage: int,
    window: float,
    clock: Callable[[], float],
    out: TextIO,
    budget: list[int],
) -> None:
    """Send the "can I reap you?" question (live mode) or list who would get it (dry).

    Each ask costs the session one model turn, so a sweep asks at most `budget[0]` sessions;
    the rest stay due and are asked on a later sweep.
    """
    if budget[0] <= 0:
        print(f"  ↳ ask postponed '{name}' (per-sweep ask cap reached)", file=out)
        return
    budget[0] -= 1
    if reap != "on":
        print(
            f"  ↳ would-ask '{name}' (idle {reaper.human_age(iage)}, KEEP window "
            f"{reaper.human_age(window)}): all guards clear",
            file=out,
        )
        return
    from . import messaging

    try:
        rc = messaging.send(
            cfg, world, name, reaper.ask_text(iage, window), from_override=reaper.ASK_SENDER
        )
    except CctError as e:  # an unreachable pane is asked again next sweep, never reaped unasked
        from . import errlog

        errlog.note(cfg, "monitor", "reaper ask not delivered", f"{name}: {e}")
        print(f"  ↳ ask FAILED '{name}': {e}", file=out)
        return
    if rc != 0:
        # cct-28: send REPORTS most non-deliveries by rc, it does not raise them. rc 8 is a
        # harness holding the line for its human ("Claude has NOT seen it"), rc 5 is typed
        # but unproven. Marking either as asked reaped a session 15 minutes after a question
        # it never saw. Only a confirmed turn starts the KEEP window; anything else is asked
        # again next sweep.
        print(f"  ↳ ask NOT CONFIRMED '{name}' (send rc {rc}): asking again next sweep", file=out)
        return
    # Stamped NOW, not with the sweep's start: a slow sweep ate the reply grace, so the ask's own
    # answer read as real work and the session was asked again forever, never reaped.
    reaper.mark_asked(cfg, name, clock(), iage)
    print(f"  ↳ ASKED '{name}' (idle {reaper.human_age(iage)}) — reaping if no KEEP", file=out)


def _preview_reap(
    cfg: Config,
    world: World,
    name: str,
    after: float,
    protect: Collection[str],
    now: float,
    out: TextIO,
) -> None:
    """`--dry`: say whether the reaper would act on an idle session; touches nothing."""
    act = world.tmux.window_activity(name)
    if not reap_due(act, now, after):
        return
    why = reap_block(cfg, world, name, protect)
    idle = reaper.human_age(_elapsed(now, act or now))
    print(f"  ↳ {'spared' if why else 'would act on'} '{name}' (idle {idle})"
          f"{': ' + why if why else ''}", file=out)  # fmt: skip


def _preview_ttl(cfg: Config, now: float, out: TextIO) -> None:
    """`--dry`: list the expired TTL records the sweep WOULD reap; reaps none."""
    from . import ttl

    for rec in ttl.expired(cfg, now):
        print(f"  ↳ would reap (ttl expired) '{rec['name']}'", file=out)


def monitor_pass(  # noqa: C901, PLR0912, PLR0915 one sequential sweep; splitting the per-session body would scatter shared state
    cfg: Config,
    world: World,
    *,
    auto: bool = False,
    reap: str = "dry",
    after: float | None = None,
    protect: Collection[str] = (),
    now: float | None = None,
    out: TextIO | None = None,
    ask_window: float | None = None,
    ask_max: int = reaper.DEFAULT_ASK_MAX,
    preview: bool = False,
) -> dict[str, str]:
    """Run one monitor sweep (classify/nudge/title-drift/reap) over live sessions.

    `preview` (`cct monitor --dry`) only PRINTS: it classifies and says who the reaper would ask,
    and writes, sends, renames and kills nothing (no ttl reap, no outbox replay, no title heal,
    no nudge, no DB drain, no cache refresh).

    `ask_window` turns the polite reaper on: a due session is first ASKED (see reaper.py) and
    reaped only after that many seconds without a KEEP. None keeps the legacy immediate reap.
    """
    out = sys.stderr if out is None else out
    started = time.time() if now is None else now
    clock: Callable[[], float] = time.time if now is None else lambda: started
    now = started
    after = DEFAULT_REAP_AFTER if after is None else after
    nudged = False
    results: dict[str, str] = {}
    budget = [ask_max]
    # ONE registry index per sweep (review B6): every title-drift heal below reads it instead
    # of re-globbing and re-parsing every repo registry per session.
    reg_index = registry.registry_index(cfg)
    live_names = world.tmux.list_session_names()
    if not preview:
        panegone.sweep(cfg, world, live_names, now)  # an unexpected pane exit leaves a record
        _heartbeat_notices(cfg, world)
    sweep = shadow.begin(cfg)  # #77: the state graph beside the glyph classifier (default OFF)
    for name in live_names:
        if is_grid(name):  # MON-10
            continue
        if not preview:
            codexid.backstop(cfg, world, name)  # CODEX-ID lazy backstop, once per sweep per session
            check_title_drift(cfg, world, name, now, reg_index=reg_index)
        state = classify(cfg, world, name)
        if preview:
            print(f"  {name:<26} {state}", file=out)
            if state == "idle" and reap != "off":
                _preview_reap(cfg, world, name, after, protect, now, out)
            results[name] = state
            continue
        shadow.observe(sweep, world, name, engine_of(cfg, name), state, now)  # never raises
        if ask_window is not None and reap != "off":
            reaper.note_human(cfg, world, name)  # a person looking in cancels an outstanding ask
        if state in ("blocked", "wedged"):
            # AUTO-RESUME (MON-11): a dormant revive lands on the resume picker and sits
            # there. Stale on-wake mail can overlay `blocked` with `wedged`; the health
            # warning must not suppress the existing picker handler. It re-reads the pane and
            # returns 'not-a-picker' for every OTHER dialog, which is most of them.
            outcome = autoresume.answer_resume_picker(cfg, world, name)
            if outcome == "answered":
                print(
                    f"  ↳ auto-resume '{name}': answered the resume picker "
                    f"with {cfg.auto_resume.upper()} context",
                    file=sys.stderr,
                )
            elif outcome == "unverified":
                print(
                    f"  ↳ auto-resume '{name}': the selection never landed on the "
                    f"{cfg.auto_resume} row — NOTHING confirmed, dialog left up for a human",
                    file=sys.stderr,
                )
        results[name] = state
        eng = engine_of(cfg, name)
        _visit_parked(cfg, world, name, eng, state, out)  # #99 OBX + Fable 4 #8 + M22 A
        if auto:
            did = apierr.visit(cfg, world, name, eng, state, now)  # idle after an API Error
            if did:
                print(f"  ↳ api-error '{name}': {did}", file=out)
        mark = {
            "cooking": "●",
            "rate_limited": "✦",
            "usage_capped": "✗",
            "needs_login": "🔑",
            "blocked": "!",
            "wedged": "⚠",
            "input_busy": "⌨",  # DLG: prompt row carries queued/half-typed text
            "dormant": "·",
        }.get(state, "○")
        print(f"  {mark} {name:<26} {state}", file=out)

        # needs_login -> one dm, 30min cooldown, reset on recovery (MON-06)
        login_f = _state_path(cfg, name, "login")
        if state == "needs_login":
            if _elapsed(now, _read_int(login_f)) >= LOGIN_COOLDOWN:
                log_message(
                    cfg,
                    "cct-monitor",
                    "human",
                    "global",
                    "high",
                    "dm",
                    f"🚨🔑 LOGIN NEEDED — '{name}' hit API 401 (auth "
                    f"expired). Attach: cct {name}  then run /login",
                )
                _write(login_f, int(now))
                print(f"  ↳ ALERT: DM'd human channel — '{name}' needs /login", file=out)
        else:
            _rm(login_f)  # recovery resets alert

        # rate_limited counter (>=2 consecutive passes before a nudge)
        cnt_f = _state_path(cfg, name, "cnt")
        if state == "rate_limited":
            cnt = _read_int(cnt_f) + 1
            _write(cnt_f, cnt)
        else:
            _write(cnt_f, 0)
            cnt = 0

        # nudge: auto only, claude only, >=2 passes, one/pass fleet-wide,
        # cooldown; usage_capped/needs_login NEVER nudged (MON-03/04/05/07)
        if auto and state == "rate_limited" and cnt >= 2 and not nudged and eng == "claude":
            last_f = _state_path(cfg, name, "last")
            if _elapsed(now, _read_int(last_f)) >= NUDGE_COOLDOWN:
                # HTY R3: the nudge types keystrokes too — an ATTACHED client's
                # non-empty input line is a live human draft; refuse, no keys.
                from .messaging import _draft_present

                if world.tmux.has_human_client(name) and _draft_present(
                    world.tmux, name, eng, world.tmux.capture_pane(name)
                ):
                    print(
                        f"  ↳ nudge REFUSED '{name}': human draft on the input "
                        f"line (attached client) — no keystrokes",
                        file=out,
                    )
                else:
                    with throttle(cfg, target=name):
                        world.tmux.send_literal(
                            name,
                            "[cct] You got rate-limited; it has cleared — continue your last step.",
                        )
                        time.sleep(0.3)
                        world.tmux.send_enter(name)
                    _write(last_f, int(now))
                    _write(cnt_f, 0)
                    nudged = True
                    print(f"  ↳ auto-recover: nudged '{name}'", file=out)

        # NOT under `auto`: --auto also turns on the rate-limit keystroke recovery, and the prod
        # sweep (`cct monitor --once`) runs without it. CCT_AUTOCOMPACT_TOKENS is the opt-in.
        _autocompact(cfg, world, name, eng, state, out)

        # reaper stage — RP gates
        if state == "idle" and reap != "off":
            if reaper.self_mode(cfg):
                _self_ask_stage(cfg, world, name, reap, after, protect, now, out, budget)
            else:
                _reap_stage(
                    cfg,
                    world,
                    name,
                    reap,
                    after,
                    protect,
                    now,
                    out,
                    ask_window,
                    results,
                    budget,
                    clock,
                )
    if preview:
        _preview_ttl(cfg, now, out)
        return results
    shadow.finish(sweep)  # #77: fold this sweep's counters into stats.json
    _db_sweep(cfg, out)  # #122: queue drain + stale-replica pull, once per sweep
    with contextlib.suppress(Exception):  # TAB's remote-names cache, kept fresh on idle hosts
        from . import remotels

        remotels.refresh_names_if_stale(cfg)
    _ttl_sweep(cfg, world, out)  # cct-ident: expired test/sandbox agents die here
    budget_mod.sweep(cfg, out, now)  # cct-45: % quota warnings, at most every 30 min
    _net_replay(cfg, out)  # cct-15: cross-host sends queued during a link drop
    return results


def autocompact_limit(cfg: Config) -> int:
    """CCT_AUTOCOMPACT_TOKENS as a positive int, else 0 (the policy is OFF: unset, 0, junk)."""
    raw = (cfg.env.get("CCT_AUTOCOMPACT_TOKENS") or "").strip()
    return int(raw) if raw.isdigit() else 0


def _autocompact(cfg: Config, world: World, name: str, eng: str, state: str, out: TextIO) -> None:
    """CCT_AUTOCOMPACT_TOKENS policy (default OFF): `cct compact` an IDLE agent over the limit.

    Once per idle stretch (a marker file set when it fires, cleared the moment the agent is not
    idle), claude only, never while busy or a draft is open (idle means an empty input line, and
    `compact_local` re-checks before typing). The size is the transcript's last usage, which
    reads as unknown right after a compaction, so a slow summary cannot fire twice either.
    """
    limit = autocompact_limit(cfg)
    if not limit:
        return
    marker = _state_path(cfg, name, "autocompact")
    if state not in ("idle", "idle_bg"):
        _rm(marker)  # the idle stretch is over: the next one may compact again
        return
    if eng != "claude" or os.path.exists(marker):
        return
    tokens = transcripts.context_tokens(
        transcripts.locate(cfg, mapping_mod.load_listing(cfg, name))
    )
    if not tokens or tokens < limit:
        return
    from . import compact

    try:
        rc = compact.compact_local(cfg, world, name, timeout=0, origin="cct-monitor")
    except CctError as e:  # refused (a draft appeared, not idle any more): retry next sweep
        print(f"  ↳ autocompact '{name}': {e}", file=out)
        return
    if rc in (0, 5):
        _write(marker, int(time.time()))
        print(f"  ↳ autocompact '{name}': {tokens} tokens >= {limit}: /compact typed", file=out)


def _acquire_monitor_lock(cfg: Config) -> TextIO:
    """MON-13: a single monitor instance at a time.

    A second concurrent monitor refuses (non-blocking flock on
    MON_DIR/monitor.lock). Returns the held file handle (keep it open for the
    process lifetime); raises on contention.
    """
    import fcntl

    privdirs.makedirs(cfg.mon_dir)
    # SIM115: the lock handle must outlive this call (held for the process
    # lifetime); a plain `with` would release the lock immediately.
    fh = open(os.path.join(cfg.mon_dir, "monitor.lock"), "a")  # noqa: SIM115
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise failed(
            "cct monitor: another monitor is already running "
            "(MON_DIR/monitor.lock held) — refusing a second instance "
            "(would race on nudge/reap state)"
        ) from None
    return fh


def run(
    cfg: Config,
    world: World,
    *,
    auto: bool = False,
    once: bool = False,
    interval: float = 30,
    reap: str | None = None,
    after: float | None = None,
    protect: Collection[str] | None = None,
) -> int:
    """Run the monitor loop (or a single pass when `once`). Returns an exit code."""
    # Reap resolution (RP-08b + the CFG-05 amendment): CCT_REAP=off is the SOLE
    # exception to CLI>env precedence — the env kill-switch ALWAYS wins over an
    # explicit --reap, so an operator can slam the brake fleet-wide. Every other
    # var stays strict CFG-05 (flag > env).
    flag_reap = reap  # "on" if --reap given, "dry" if --dry, else None
    preview = flag_reap == "dry"  # --dry: print only, side-effect free (CCT_REAP=dry is not this)
    env_reap = cfg.env.get("CCT_REAP")  # dry|on|off or None
    if flag_reap == "dry" and env_reap != "off":
        reap, env_reap = "dry", "dry"  # --dry previews: it beats an env CCT_REAP=on
    elif env_reap == "off":
        if flag_reap == "on":
            print("cct monitor: reaper disabled: CCT_REAP=off overrides --reap", file=sys.stderr)
        reap = "off"
    else:
        reap = flag_reap or env_reap or "dry"
    if after is None:
        default_after = reaper.DEFAULT_SELF_AFTER if reaper.self_mode(cfg) else DEFAULT_REAP_AFTER
        after = float(cfg.env.get("CCT_REAP_AFTER", default_after))
    if protect is None:
        protect = tuple((cfg.env.get("CCT_REAP_PROTECT", "") or "").split())
    ask_window: float | None = None
    if cfg.env.get("CCT_REAP_ASK") != "off":  # polite by default
        ask_window = float(cfg.env.get("CCT_REAP_ASK_WINDOW") or reaper.DEFAULT_ASK_WINDOW)
    ask_max = int(cfg.env.get("CCT_REAP_ASK_MAX") or reaper.DEFAULT_ASK_MAX)
    privdirs.makedirs(cfg.mon_dir)
    lock = _acquire_monitor_lock(cfg)  # MON-13 (held for lifetime)
    # CCT_TEST_MON_NOW: test seam for deterministic drift/cooldown timing (X-08
    # tests real clock jumps against this same code path). Gated by CCT_TEST_MODE.
    now_override = cfg.test_hook("CCT_TEST_MON_NOW")
    now = float(now_override) if now_override else None
    if once:
        monitor_pass(
            cfg,
            world,
            auto=auto,
            reap=reap,
            after=after,
            protect=protect,
            now=now,
            ask_window=ask_window,
            ask_max=ask_max,
            preview=preview,
        )
        lock.close()
        return 0
    print(f"cct monitor: every {interval}s (auto={int(auto)}). Ctrl-C to stop.", file=sys.stderr)
    while True:
        monitor_pass(
            cfg,
            world,
            auto=auto,
            reap=reap,
            after=after,
            protect=protect,
            ask_window=ask_window,
            ask_max=ask_max,
            preview=preview,
        )
        time.sleep(interval)
