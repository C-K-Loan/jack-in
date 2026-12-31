"""An UNEXPECTED pane exit leaves a record (a bench agent's pane once vanished with no trace).

Mechanism: the monitor sweep, not a tmux `pane-died` hook. A hook needs `remain-on-exit` on every
session (cct would then have to bury the dead panes) and a tmux config change on every host; the
sweep already runs on every host and only needs two small files under MON_DIR:

  panes-seen.json   name -> {"ts", "tail"}: who was live at the last sweep, plus the last 20 pane
                    lines captured then (a pane that is gone cannot be read any more, so the text
                    is taken while it is still there; refreshed every TAIL_EVERY_S, so at most
                    that old, and the file is rewritten only when something changed)
  expected-gone/<n> a marker `TmuxCtl.kill_session` drops before it kills: every deliberate exit
                    (cct kill/stop, move, restart, --ttl expiry, the idle reaper) goes through
                    that one call, so a marker means "cct did this". It ends when the name is
                    launched again (`started`), and counts for EXPECT_TTL seconds (or
                    CCT_AUTOREVIVE_MAX_AGE, if longer) at most
  recorded-gone/<n> a marker `record_exit` leaves: this death has its row already. It says nothing
                    about WHY the pane went, so nobody may read it as "stopped on purpose"

A name seen live last sweep and absent now WITHOUT a marker is unexpected: one row in
harness.jsonl and one cct errors row. The exit code is read from the exit launcher's record
(exitwrap) when there is one; without it none is claimed. Never raises: the monitor must not
stop because a note could not be written.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from typing import TYPE_CHECKING, Any

from . import errlog, exitwrap, privacy, privdirs
from .jsonio import append_jsonl, write_json_atomic
from .procutil import read_json_dict

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .config import Config
    from .resolve import World

MASS_MIN = 3  # this many names gone in ONE sweep is one event, not that many separate exits
TAIL_LINES = 20
TAIL_EVERY_S = 300.0  # a pane's tail is re-read at most this often (one capture-pane each)


def _mon_dir(cfg: Any) -> str:
    """MON_DIR of a Config, or of the slim HolderFacts (cct_dir + env) a pty holder carries."""
    d = getattr(cfg, "mon_dir", "")
    if d:
        return str(d)
    return str(getattr(cfg, "env", {}).get("CCT_MON_DIR") or os.path.join(cfg.cct_dir, "monitor"))


def _marker_dir(cfg: Any) -> str:
    return os.path.join(_mon_dir(cfg), "expected-gone")


def _recorded_path(cfg: Any, name: str) -> str:
    return os.path.join(_mon_dir(cfg), "recorded-gone", name)


def recorded(cfg: Any, name: str, source: str = "") -> bool:
    """True when `name`'s death has its row already (and, given `source`, when that wrote it)."""
    try:
        path = _recorded_path(cfg, name)
        with open(path, encoding="utf-8") as fh:
            wrote = fh.read()
        age = time.time() - os.path.getmtime(path)
    except OSError:
        return False
    return age <= _marker_ttl(cfg) and source in ("", wrote)


def _mark_recorded(cfg: Any, name: str, source: str) -> None:
    path = _recorded_path(cfg, name)
    with contextlib.suppress(OSError):
        privdirs.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(source)


def _seen_path(cfg: Config) -> str:
    return os.path.join(_mon_dir(cfg), "panes-seen.json")


def expect(cfg: Any, name: str) -> None:
    """Called just before cct kills `name` on purpose: its disappearance is not a finding."""
    with contextlib.suppress(OSError):
        privdirs.makedirs(_marker_dir(cfg))
        with open(os.path.join(_marker_dir(cfg), name), "w", encoding="utf-8") as fh:
            fh.write(str(time.time()))


def started(cfg: Any, name: str, before: float) -> None:
    """`name` was launched again at `before`: the marker of its LAST end is over.

    Left on disk it made the next real death (a tmux crash) read as this old kill: autorevive and
    the pty holder both skipped the agent and nothing said so. A marker newer than the launch
    belongs to a kill of the new session and stays.
    """
    for path in (os.path.join(_marker_dir(cfg), name), _recorded_path(cfg, name)):
        with contextlib.suppress(OSError):
            if os.path.getmtime(path) <= before:
                os.unlink(path)


HOLD_TTL = 600.0  # a `cct autorevive hold` marker covers a deploy/kill-server this long
# an older kill marker explains no death seen NOW (the oldest snapshot autorevive acts on)
EXPECT_TTL = 600.0


def hold_path(cfg: Any) -> str:
    """The marker `cct autorevive hold` writes (read by the watcher AND by a pty holder)."""
    return os.path.join(cfg.cct_dir, "autorevive.hold")


def deliberate_path(cfg: Any) -> str:
    """Left by the watcher when it CONSUMED a hold: the dead server's id, then a timestamp."""
    return os.path.join(cfg.cct_dir, "autorevive.deliberate")


def deliberate_death(cfg: Any, server_id: str, now: float | None = None) -> bool:
    """True when a hold marker says the tmux server `server_id` was ended ON PURPOSE.

    Never consumes anything (the watcher does that): a pty holder learns of the dead server
    seconds AFTER the watcher consumed the hold, so the watcher leaves a record naming the server
    it was for. An unconsumed hold counts for any server while it is fresh. Stdlib only.
    """
    t = time.time() if now is None else now
    with contextlib.suppress(OSError):
        if 0 <= t - os.path.getmtime(hold_path(cfg)) <= HOLD_TTL:
            return True
    path = deliberate_path(cfg)
    try:
        age = t - os.path.getmtime(path)
        with open(path, encoding="utf-8") as fh:
            held = fh.read().split("\n", 1)[0]
    except OSError:
        return False
    return bool(server_id) and held == server_id and 0 <= age <= HOLD_TTL


def _boot_epoch(now: float, path: str = "/proc/uptime") -> float | None:
    """When the host booted (now minus uptime), or None where /proc/uptime cannot be read."""
    try:
        with open(path, encoding="utf-8") as fh:
            return now - float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _server_info(world: World) -> tuple[int, float] | None:
    """(pid, start epoch) of the tmux server; None when unknown (a fake world has no such call)."""
    fn = getattr(world.tmux, "server_info", None)
    return fn() if callable(fn) else None


def classify_cause(
    last_seen: float, n_gone: int, boot: float | None, server: tuple[int, float] | None
) -> str:
    """Why panes last seen at `last_seen` are gone, as far as the host can tell.

    reboot: the host booted after we last saw them. tmux-restart: the host did not, but the tmux
    server is younger than that sighting (a kill-server or a crashed server took every pane).
    mass: MASS_MIN or more went in one sweep with neither (OOM kill, the pty host, a hook).
    unexpected: a lone exit, the old finding.
    """
    if boot is not None and boot > last_seen:
        return "reboot"
    if server is not None and server[1] > last_seen:
        return "tmux-restart"
    return "mass" if n_gone >= MASS_MIN else "unexpected"


def tail_lines(text: str) -> list[str]:
    """The last TAIL_LINES non-trailing lines of a pane capture."""
    return [ln.rstrip() for ln in text.rstrip().splitlines()][-TAIL_LINES:]


REASON_LINES = 8  # of each source, in a launch-failure message
_ARGV = re.compile(r"(argv=|respawned face #\d+: ).*")  # a command line can carry a brief or a key
_CONTROL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f]")


def launch_reason(cfg: Any, name: str, holder_log: str, since: float) -> str:
    """Why the launch just started for `name` died, for its failure message; "" when nothing says.

    Two records that already exist: the death row the pty holder wrote (the engine's own last
    words) and the holder's log (its exit code, or the holder's own traceback). Command lines are
    left out and token-shaped strings masked: this is printed to a terminal and into agent chats.
    """
    said: list[str] = []
    for line in _last_text(os.path.join(cfg.cct_dir, "harness.jsonl")):
        # a torn or foreign row must never hide the launch error itself
        with contextlib.suppress(ValueError, AttributeError, KeyError, TypeError):
            row = json.loads(line)
            if (row.get("event"), row.get("agent")) == ("pane-gone", name) and row["ts"] >= since:
                said = [ln for ln in row.get("tail") or [] if ln.strip()]
    log: list[str] = []
    with contextlib.suppress(OSError):
        if os.path.getmtime(holder_log) >= since - 1.0:  # coarse file clocks
            log = _last_text(holder_log)
    starts = [i for i, ln in enumerate(log) if " holder pid=" in ln]
    log = [ln for ln in log[starts[-1] if starts else 0 :] if ln.strip()]
    out = ""
    for title, lines in (("the engine's last output", said), (f"pty holder log {holder_log}", log)):
        if lines:
            body = "".join(f"\n    {_safe(ln)}" for ln in lines[-REASON_LINES:])
            out += f"\n  {title}:{body}"
    return out


def _last_text(path: str, limit: int = 65536) -> list[str]:
    """The lines in the last `limit` bytes of `path`; [] when it cannot be read."""
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - limit))
            return fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _safe(line: str) -> str:
    """One printable line: no escapes, no command line, no token."""
    from .payloadgate import TOKEN_SHAPES  # lazy: only a failed launch needs it

    line = _ARGV.sub(r"\1[not shown]", _CONTROL.sub("", line))
    for shape in TOKEN_SHAPES.values():
        line = shape.sub("[redacted]", line)
    return line[:300]


def sweep(cfg: Config, world: World, live: Iterable[str], now: float | None = None) -> list[str]:
    """Compare this sweep's live names with the last one's; returns the names recorded as gone."""
    t = time.time() if now is None else now
    live_set = set(live)
    gone: list[str] = []
    gone_info: dict[str, Any] = {}
    try:
        seen: dict[str, Any] = read_json_dict(_seen_path(cfg)) or {}
        for name, info in seen.items():
            if name in live_set:
                continue
            if _take_markers(cfg, name, gone=True):
                continue
            if world.tmux.has_session(name):  # the list call failed or raced: not gone after all
                continue
            gone.append(name)
            gone_info[name] = info
        if gone:
            _record_all(cfg, world, gone_info, t)
        for name in live_set:  # a restart killed and re-made the name inside one sweep
            _take_markers(cfg, name)
        now_seen: dict[str, Any] = {}
        for n in sorted(live_set):
            old = seen.get(n) or {}
            if privacy.is_private(cfg, n):  # a private agent's pane text is never captured or kept
                now_seen[n] = {"ts": t, "tail": []}
            elif t - float(old.get("ts") or 0) < TAIL_EVERY_S and old.get("tail"):
                now_seen[n] = old  # fresh enough: no tmux call for this pane this sweep
            else:
                now_seen[n] = {
                    "ts": t,
                    "tail": tail_lines(world.tmux.capture_pane(n)) or old.get("tail", []),
                }
        if now_seen != seen:  # write only on change: most sweeps touch no disk at all
            privdirs.makedirs(_mon_dir(cfg))
            write_json_atomic(_seen_path(cfg), now_seen)
    except Exception as e:  # noqa: BLE001 -- the sweep must go on
        errlog.note(cfg, "monitor", "panegone-failed", f"{type(e).__name__}: {e}")
    return gone


def _take_markers(cfg: Config, name: str, *, gone: bool = False) -> bool:
    """Remove `name`'s markers; True when there was one (its absence is explained or recorded).

    The record of a `gone` name's death stays until it is launched again: auto-revive may look
    only after this sweep, and must still see that the engine had died by itself.
    """
    found = gone and os.path.exists(_recorded_path(cfg, name))
    for path in (
        os.path.join(_marker_dir(cfg), name),
        *([] if gone else [_recorded_path(cfg, name)]),
    ):
        with contextlib.suppress(OSError):
            os.unlink(path)
            found = True
    return found


def _record_all(cfg: Config, world: World, gone: dict[str, Any], now: float) -> None:
    """One sweep's vanished panes: one harness row each, but ONE errors row for a shared cause."""
    boot = _boot_epoch(now)
    server = _server_info(world)
    first = min(float(i.get("ts") or 0) for i in gone.values())
    cause = classify_cause(first, len(gone), boot, server)
    if cause == "unexpected":  # the old path: one finding per lone exit
        for name, info in gone.items():
            _record(cfg, name, info, now)
        return
    for name, info in gone.items():
        _record(cfg, name, info, now, cause=cause, errors=False)
    facts = (
        f"host booted {_ts(boot)}; tmux server pid/start "
        + (f"{server[0]}/{_ts(server[1])}" if server else "unknown (no server answers)")
        + f"; last seen {_ts(first)}"
    )
    errlog.note(
        cfg,
        "monitor",
        f"pane-gone-{cause}",
        f"{len(gone)} pane(s) vanished in one sweep, cause={cause} ({facts}): "
        + ", ".join(sorted(gone)),
        names=sorted(gone),
        cause=cause,
    )


def _ts(epoch: float | None) -> str:
    if epoch is None:
        return "unknown"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


def is_expected(cfg: Any, name: str) -> bool:
    """True when cct itself is taking `name` down."""
    try:
        age = time.time() - os.path.getmtime(os.path.join(_marker_dir(cfg), name))
    except OSError:
        return False
    return age <= _marker_ttl(cfg)


def _marker_ttl(cfg: Any) -> float:
    with contextlib.suppress(ValueError):  # autorevive may act on older snapshots than ours
        return max(EXPECT_TTL, float(cfg.env.get("CCT_AUTOREVIVE_MAX_AGE") or 0))
    return EXPECT_TTL


def _hide_text(cfg: Any, name: str, ident: str) -> bool:
    """Must the screen text of dead agent `name` stay out of the record (a private fleet)?

    `privacy.is_private` decides. It needs a Config; a pty holder carries only HolderFacts, so one
    is built from its env. A holder also knows the name its face attached with, which a rename
    leaves behind: when `ident` (the session's stable id) is not that name's, the agent is looked
    up by it. With a private fleet on this host, or while the list of them is lost, an agent nobody
    can place is hidden, and so is one whose lookup fails: a lost traceback can be had again,
    leaked text cannot be taken back.
    """
    from . import mapping
    from .config import Config

    try:
        if not isinstance(cfg, Config):
            cfg = Config.from_env({**cfg.env, "CCT_DIR": cfg.cct_dir})
        if not (privacy.private_fleets(cfg) or privacy.undecided(cfg)):
            return False
        m = mapping.load_listing(cfg, name)
        if m and (not ident or mapping.session_ident(m, name) == ident):
            return privacy.is_private(cfg, name)
        known = mapping.load_all_listing(cfg) if ident else {}
        mine = [n for n, row in known.items() if mapping.session_ident(row, n) == ident]
        return not mine or any(privacy.is_private(cfg, n) for n in mine)
    except Exception:  # noqa: BLE001 -- unknown is private here; the death is still recorded
        return True


def record_exit(
    cfg: Any,
    name: str,
    *,
    tail: list[str],
    exit_code: int | None = None,
    source: str = "sweep",
    last_seen: Any = None,
    now: float | None = None,
    cause: str = "unexpected",
    errors: bool = True,
    ident: str = "",
) -> None:
    """One death = one `harness.jsonl` row + one errors row; never raises into the caller.

    For a private fleet's agent both rows keep the reason, the exit code and how many screen lines
    there were (`tail_hidden`), never the lines: this is the one door to both files.

    The pty holder calls this the moment its engine dies (exit code and the pane text, traceback
    included); it then leaves a "recorded" marker, so the later sweep, which finds the name gone,
    writes nothing a second time. NOT the marker of a cct kill: when the monitor's sweep was first
    to notice a tmux crash, that made auto-revive read every agent as killed on purpose.
    """
    try:
        t = time.time() if now is None else now
        host = getattr(cfg, "host_label", "") or ""
        hidden = len(tail) if tail and _hide_text(cfg, name, ident) else 0
        if hidden:
            tail = []
        # `agent`, not `name`: ttl.timeboxed() reads every `name` there as a time-boxed agent
        append_jsonl(
            os.path.join(cfg.cct_dir, "harness.jsonl"),
            {
                "ts": t,
                "event": "pane-gone",
                "agent": name,
                "host": host,
                "last_seen": last_seen,
                "exit_code": exit_code,
                "source": source,
                "cause": cause,
                "tail": tail,
                **({"tail_hidden": hidden} if hidden else {}),
            },
        )
        code = "" if exit_code is None else f" (engine exit code {exit_code})"
        if errors:  # a mass cause writes ONE errors row for the sweep instead (_record_all)
            errlog.note(
                cfg,
                "monitor",
                "pane-gone-unexpected",
                f"{name}: pane vanished with no cct kill/stop/move/ttl behind it{code}; "
                + (
                    f"{hidden} screen line(s) not kept ({privacy.STUB})"
                    if hidden
                    else "last lines: " + " | ".join(tail)
                ),
                name=name,
                source=source,
            )
        _mark_recorded(cfg, name, source)
        if exit_code != 0:  # 0 is a clean /exit, not a crash
            from . import userhooks  # lazy: the pty holder stays small until an engine dies

            userhooks.crashed(cfg, name)  # CCT_HOOK_STATE (unset: nothing runs)
    except Exception as e:  # noqa: BLE001 -- recording a death must not break what saw it
        errlog.note(cfg, "monitor", "panegone-failed", f"{type(e).__name__}: {e}")


def _record(
    cfg: Config,
    name: str,
    info: dict[str, Any],
    now: float,
    *,
    cause: str = "unexpected",
    errors: bool = True,
) -> None:
    rec = exitwrap.read(cfg.cct_dir, name)
    code = rec.get("code")
    record_exit(
        cfg,
        name,
        tail=[str(x) for x in (info.get("tail") or [])],
        exit_code=code if isinstance(code, int) else None,
        source="sweep" if rec.get("signal") is None else f"sweep signal={rec['signal']}",
        last_seen=info.get("ts"),
        now=now,
        cause=cause,
        errors=errors,
    )


def _nonblank(text: str) -> str:
    """`text` without its empty rows: a dead pane's last screen is mostly padding."""
    return "\n".join(ln for ln in text.splitlines() if ln.strip())


def bury(cfg: Config, world: World, name: str) -> bool:
    """Remove a container cell's DEAD pane after recording why it died; True when one was buried.

    A cell pane is kept after its engine exits (`remain-on-exit`, set at launch), so the exit
    status, the signal and the last screen survive instead of vanishing with the tmux session.
    tmux (3.x) clears the screen when it paints "Pane is dead", pushing what the engine last
    printed into the history: the cause is read from there (`capture-pane -S`), not the screen.
    The caller is about to resume the conversation, which needs the name free. A pty-supervised
    session is left alone: its holder respawns the face itself (#112).
    """
    from . import mapping as mapping_mod

    if not world.tmux.has_session(name) or not world.tmux.pane_dead(name):
        return False
    if (mapping_mod.load_listing(cfg, name) or {}).get("pty"):
        return False
    # the launcher's own record first (exitwrap): tmux 3.4 sometimes leaves pane_dead_status empty
    rec = exitwrap.read(cfg.cct_dir, name)
    status = world.tmux.display(name, "#{pane_dead_status}")
    signal = world.tmux.display(name, "#{pane_dead_signal}")
    code = rec.get("code")
    if rec.get("signal") is not None:
        signal = str(rec["signal"])
    record_exit(
        cfg,
        name,
        tail=[]
        if privacy.is_private(cfg, name)
        else tail_lines(_nonblank(world.tmux.capture_pane(name, scrollback=200))),
        exit_code=code if isinstance(code, int) else int(status) if status.isdigit() else None,
        source=f"dead-pane signal={signal}" if signal.isdigit() else "dead-pane",
    )
    world.tmux.kill_session(name)
    return True
