"""cct top (TOP) — live fleet visualizer (btop/htop-style), §24c.

A refreshing full-terminal dashboard of the whole fleet, distinct from the PICKER (one-shot
select-and-connect). curses (same foundation as PICK), stdlib only, READ-ONLY. State comes
from the monitor's ONE engine marker table (engines.classify) — TOP grows no marker copy
(anti-F2). Non-TTY / --json -> a single machine snapshot and exit (never an animation loop
into a pipe). Any state change (peek/jump) goes through the SAME resolution choke point;
top composes nothing itself.

The row model, filter, age and cwd-tail helpers are reused from the picker.
"""

from __future__ import annotations

import curses
import json
import os
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

from . import inbound, monitor, picker, privacy, remote, transcripts
from . import mapping as mapping_mod
from .errors import EXIT_OK, CctError, failed, usage
from .framed import FrameTmux as _FrameTmux
from .framed import framed_world as _framed

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = ["snapshot", "top"]

# state -> marker (TOP-01). dormant/unmanaged reuse the picker's disk marks; the live states
# come straight from engines.classify's vocabulary (cooking/idle/rate_limited/…).
STATE_MARK = {
    "cooking": "●",
    "idle": "○",
    "rate_limited": "✦",
    "usage_capped": "✗",
    "needs_login": "🔑",
    "blocked": "!",
    "wedged": "⚠",  # #146: idle modal with stale pending inbound; never auto-recovered
    "booting": "◐",
    "dead-pane": "✗",  # #112: the pane's process exited, remain-on-exit kept it on screen
    "dormant": "·",
    "broken": "✗",  # #56: mapping present, transcript gone (the same row `cct ls` calls broken)
    "unmanaged": "◌",
    "unreachable": "⚠",  # a folded remote host that didn't answer (TOP-08)
}
_DEFAULT_INTERVAL = 2.0
_UNMANAGED_EVERY = (
    30.0  # TOPX: the unowned-transcript walk is refreshed on this clock, not per tick
)
_SORTS = ("state", "fleet", "activity", "name")  # TOP-03 sort cycle


def _pane_facts(world: World) -> dict[str, tuple[int, str]]:
    """Every session's FIRST pane as (pid, window_activity) in ONE tmux call (TOPX, #15).

    `list-panes -t` per live session was one tmux spawn per row per tick: at 200 sessions,
    200 spawns every 2 s for a column that one `list-panes -a` answers for the whole server.
    `window_activity` rides the same call: it moves on any output, so a pane whose value is
    unchanged needs no capture (see `_classified`). A session tmux cannot report simply has no
    entry (RSS shows '-'); a missing activity is '' and is never cached on.
    """
    try:
        r = world.tmux.run(
            "list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}\t#{window_activity}"
        )
    except OSError:
        return {}
    out: dict[str, tuple[int, str]] = {}
    for line in r.stdout.splitlines() if r.returncode == 0 else []:
        name, _, rest = line.partition("\t")
        pid, _, act = rest.partition("\t")
        if name and name not in out:  # the first pane wins, as the per-session call's did
            try:
                out[name] = (int(pid), act.strip())
            except ValueError:
                continue
    return out


# A live row whose pane has had NO output since its last classification keeps that state for at most
# this long: pane_dead + capture-pane + cursor + capture -e (4-5 tmux spawns) per idle session per
# tick was the bulk of a tick at 200 sessions. The cap keeps time-driven states (a wedge is "no
# output for N minutes") re-judged.
_CLASSIFY_MAX_AGE = 20.0
# ...and no row is re-read more often than this even when its pane IS moving (a working agent
# repaints its spinner every second, so activity alone never lets it rest); a state change still
# shows within a few seconds.
_CLASSIFY_MIN_AGE = 5.0


def _same_agent(cfg: Config, r: picker.SessionRow, memo: dict[str, tuple[str, str, float]]) -> None:
    """Forget the remembered state of a row whose name now belongs to another agent or run.

    The state is remembered by NAME for up to `_CLASSIFY_MAX_AGE`. A name can change hands
    (rename, `--new`) or its session restart between this snapshot's mapping read and its pane
    read; the pane is then judged with the record read before the change, and without this the
    next ticks would show that verdict on the new agent's row. The row's identity (`uuid`,
    `started_at`, from the batch) is kept beside the state under a key no session name can
    have; when it differs, the state is judged again.
    """
    m = mapping_mod.remembered(cfg, r.name) or {}
    ident = (str(m.get("uuid") or r.uuid), str(m.get("started_at") or ""), 0.0)
    key = "\0" + r.name
    if memo.get(key, ident) != ident:
        memo.pop(r.name, None)
    memo[key] = ident


def _classified(
    cfg: Config,
    world: World,
    name: str,
    act: str,
    memo: dict[str, tuple[str, str, float]] | None,
) -> str:
    """The row's live state, re-read from the pane only when it moved or the memo is old."""
    now = time.monotonic()
    hit = memo.get(name) if memo is not None else None
    if hit and (
        now - hit[2] < _CLASSIFY_MIN_AGE
        or (act and hit[0] == act and now - hit[2] < _CLASSIFY_MAX_AGE)
    ):
        return hit[1]
    state = monitor.classify(cfg, world, name)
    if memo is not None:
        memo[name] = (act, state, now)
    return state


def _rss_kb(pid: int, proc: str = "/proc") -> int | None:
    """Resident set size in KiB: /proc (Linux), else `ps -o rss=` (macOS), else None ('-').

    TOPX (#15): RSS was read from /proc only, so macOS showed '-' for every row. `ps` is
    consulted ONLY where there is no /proc at all; on Linux a dead pid stays None without a
    spawn per row.
    """
    if not pid:
        return None
    try:
        with open(os.path.join(proc, str(pid), "statm")) as fh:
            pages = int(fh.read().split()[1])
        return pages * (os.sysconf("SC_PAGE_SIZE") // 1024)
    except (OSError, ValueError, IndexError):
        pass
    if os.path.isdir(proc):
        return None
    try:
        r = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _prescoped(row: picker.SessionRow, fleet: str, tags: list[str]) -> bool:
    """TOP-03 pre-scope: --fleet exact match and/or --tag (OR) membership."""
    if fleet and row.fleet != fleet:
        return False
    return not (tags and not (set(tags) & set(row.tags)))


def _remote_rows(cfg: Config, hosts: list[str]) -> list[dict[str, Any]]:
    """Fold each host's `cct top --json` into rows tagged with the host (TOP-08).

    A host that doesn't answer (ssh fails / bad JSON / the probe deadline) becomes a single
    'unreachable' row — never blocks: remote.run is BatchMode + ConnectTimeout=3 for the
    connect, keepalives plus the probe deadline for a host that accepts and then stalls.
    """
    out: list[dict[str, Any]] = []
    for host in hosts:
        try:
            r = remote.run(cfg, host, ["top", "--json"], capture=True)
            rows = json.loads(r.stdout) if r.returncode == 0 else None
        except (OSError, ValueError, CctError):
            rows = None
        if not isinstance(rows, list):
            out.append({**_BLANK_ROW, "name": f"({host})", "state": "unreachable", "host": host})
            continue
        out.extend({**_BLANK_ROW, **row, "host": host} for row in rows if isinstance(row, dict))
    return out


_BLANK_ROW: dict[str, Any] = {
    "name": "",
    "kind": "",
    "state": "",
    "engine": "",
    "account": "",
    "fleet": "",
    "tags": [],
    "age": "?",
    "last_activity_epoch": 0.0,
    "cwd": "",
    "pid": 0,
    "rss_kb": None,
    "uuid": "",  # #57 ADDITIVE: the mapping uuid, so transcript-side consumers can join
    "host": "",
}


def snapshot(
    cfg: Config,
    world: World,
    *,
    fleet: str = "",
    tags: list[str] | None = None,
    hosts: list[str] | None = None,
    unmanaged: list[picker.SessionRow] | None = None,
    remote: list[dict[str, Any]] | None = None,
    memo: dict[str, tuple[str, str, float]] | None = None,
    include_unmanaged: bool = True,
) -> list[dict[str, Any]]:
    """One machine snapshot of the fleet, under ONE transcript folder scan (WO-4)."""
    # ... and ONE mapping read: the classifier and the inbound check of each live row take the
    # row's mapping from the batch the roster build already made (two loads per live agent).
    with transcripts.scan_once(cfg), mapping_mod.listing_once(cfg):
        return _snapshot(
            cfg, world, fleet=fleet, tags=tags, hosts=hosts, unmanaged=unmanaged,
            remote=remote, memo=memo, include_unmanaged=include_unmanaged,
        )  # fmt: skip


def _snapshot(
    cfg: Config,
    world: World,
    *,
    fleet: str = "",
    tags: list[str] | None = None,
    hosts: list[str] | None = None,
    unmanaged: list[picker.SessionRow] | None = None,
    remote: list[dict[str, Any]] | None = None,
    memo: dict[str, tuple[str, str, float]] | None = None,
    include_unmanaged: bool = True,
) -> list[dict[str, Any]]:
    """One machine snapshot of the fleet (TOP-09 stable schema).

    The picker's 3-class rows, each with its live state, pane pid and RSS. Bounded work;
    previews are NOT read (TOP-07). `hosts` folds remote `cct top --json` snapshots (TOP-08).
    TOPX (#15): the live loop passes `unmanaged` (its own slower scan) and `remote` (rows a
    background fetcher already holds) so a tick costs one roster read and one tmux call, never
    a 36k-file walk or a serial ssh per host; `--json` and the plain table leave both None.
    `include_unmanaged=False` (the `--json` default) skips the transcript walk and its ~46k
    adoptable rows (15.9 MB, ~3 s CPU on a live store); `--json --full` brings them back.
    """
    if unmanaged is None:
        rows = picker.build_rows(cfg, world, include_unmanaged=include_unmanaged)
    else:
        rows = picker.build_rows(cfg, world, include_unmanaged=False) + list(unmanaged)
    rows = [r for r in rows if _prescoped(r, fleet, tags or [])]
    facts = _pane_facts(world) if any(r.kind == "live" for r in rows) else {}
    framed = _framed(world)  # one answer per tmux question per session, for this snapshot
    if isinstance(framed.tmux, _FrameTmux):
        # Finding 4: every live pane's reads in ONE tmux exec; a row the batch missed (a pane that
        # vanished, which fails the batch) takes its own frame below.
        framed.tmux.prefetch([r.name for r in rows if r.kind == "live"])
    out = []
    for r in rows:
        pid, act = facts.get(r.name, (0, "")) if r.kind == "live" else (0, "")
        if memo is not None and r.kind == "live":
            _same_agent(cfg, r, memo)
        out.append(
            {
                "name": r.name,
                "kind": r.kind,
                "state": _classified(cfg, framed, r.name, act, memo)
                if r.kind == "live"
                else r.kind,
                "engine": r.engine,
                "account": r.account,
                "fleet": r.fleet,
                "tags": list(r.tags),
                "age": r.age,
                # R4, ADDITIVE (TOP-09): the numeric behind `age`. board-dev currently
                # reverse-engineers recency from the rendered string; this is that value.
                "last_activity_epoch": r.recency,
                "cwd": r.cwd,
                "pid": pid,
                "rss_kb": _rss_kb(pid),
                "uuid": r.uuid,
                "host": "",
                **(inbound.detect(cfg, framed, r.name) if r.kind == "live" else {}),
            }
        )
    if remote is not None:
        return out + list(remote)
    return out + (_remote_rows(cfg, hosts) if hosts else [])


class _RemoteFetcher:
    """Remote rows on a daemon thread (TOPX, #15): the screen never waits on ssh.

    `_remote_rows` is a SERIAL ssh per host; inline it stalled every tick for the sum of the
    hosts' round trips, and a wedged host froze the keyboard. The thread refetches every
    `interval`, the loop reads whatever it has, and the header says how old that is.
    """

    def __init__(self, cfg: Config, hosts: list[str], interval: float) -> None:
        self.cfg, self.hosts, self.interval = cfg, list(hosts), interval
        self._lock = threading.Lock()
        self._rows: list[dict[str, Any]] = []
        self.fetched_at = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="cct-top-remote")
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            rows = _remote_rows(self.cfg, self.hosts)
            with self._lock:
                self._rows, self.fetched_at = rows, time.monotonic()
            self._stop.wait(self.interval)

    @property
    def rows(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._rows)

    def stop(self) -> None:
        self._stop.set()


def aggregate(rows: list[dict[str, Any]]) -> str:
    """TOP-03 header: total + counts per state + distinct fleets up."""
    counts: dict[str, int] = {}
    fleets = set()
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
        if r["fleet"]:
            fleets.add(r["fleet"])
    per = "  ".join(f"{STATE_MARK.get(s, '?')}{s} {n}" for s, n in sorted(counts.items()))
    return f"{len(rows)} sessions  {per}  |  {len(fleets)} fleets"


def _recency_of(row: dict[str, Any], now: float) -> float:
    """Epoch of last activity for sorting: the numeric field, else an old peer's rendered age.

    A remote `cct top --json` from an un-upgraded host carries `age` but NOT
    `last_activity_epoch`, and scoring those 0.0 would park every remote row at "oldest".
    Deriving from the rendered string is the old coarse path, kept for exactly that case: it
    buckets (107 buckets for 567 distinct epochs, measured) but it still interleaves.

    `now` IS PASSED IN, read ONCE PER SORT, and that is load-bearing rather than tidiness.
    Reading the clock per row made two old-peer rows with the SAME rendered age differ by
    microseconds (measured: 1.4us), so the first tuple element never tied and AGE-08's name
    tiebreak was UNREACHABLE for exactly the rows this fallback exists to serve. The surviving
    order was reverse key-computation order, i.e. reverse INPUT order: sort_rows([zulu, abel])
    gave [abel, zulu] and sort_rows([abel, zulu]) gave [zulu, abel], while the docstring
    claimed names A->Z. One clock read makes equal rendered ages produce equal epochs, so the
    tiebreak applies (cct-rev-lastact, 2026-10-20).
    """
    v = row.get("last_activity_epoch")
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
        return float(v)
    secs = _age_seconds(row.get("age", ""))
    return 0.0 if secs >= 1 << 62 else now - secs


def _sort_key(row: dict[str, Any], by: str, now: float) -> tuple[Any, ...]:
    """Every sort is ASCENDING (R4). Activity negates its numeric instead of reversing.

    `reverse=True` used to flip the WHOLE tuple, so the name tiebreak ran DESCENDING under
    activity and ascending under every other sort. Negating the one numeric kills the
    inversion rather than special-casing it, and 0.0 (unknown) negates to the largest key, so
    unknown still sorts last.
    """
    if by == "state":
        return (row["state"], row["name"])
    if by == "fleet":
        return (row["fleet"], row["name"])
    if by == "activity":
        return (-_recency_of(row, now), row["name"])  # freshest first, names A->Z
    return (row["name"],)


def _age_seconds(age: str) -> int:
    """Parse a compact d/h/m/s age back to seconds for sorting ('?' -> very old)."""
    if not age or age == "?":
        return 1 << 62
    try:
        n, unit = int(age[:-1]), age[-1]
    except ValueError:
        return 1 << 62
    return n * {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(unit, 1)


def sort_rows(rows: list[dict[str, Any]], by: str) -> list[dict[str, Any]]:
    """TOP-03 sort by state/fleet/activity/name (activity = freshest first). No `reverse=`."""
    now = time.time()  # ONCE per sort, not per row: see `_recency_of`
    return sorted(rows, key=lambda r: _sort_key(r, by, now))


def _rss_col(rss_kb: int | None) -> str:
    if rss_kb is None:
        return "-"  # platform-gated / gone (TOP-04)
    return f"{rss_kb / 1024:.0f}M" if rss_kb >= 1024 else f"{rss_kb}K"


def _fmt_row(row: dict[str, Any], width: int) -> str:
    """One rendered dashboard line (mark + columns), hard-truncated to width (TOP-05)."""
    mark = STATE_MARK.get(row["state"], "○")
    ft = "/".join(x for x in (row["fleet"], ",".join(row["tags"])) if x)
    # Names are unique across hosts: the name column stays plain, the host is its own column
    # (TOP-08; was `host:name`).
    head = f"{mark} {row['name']:<20.20} {row['state']:<11.11} {row['engine']:<7.7}"
    meta = (
        f" {row.get('host') or '':<6.6} {row['account']:<8.8} {ft:<12.12} {row['age']:>4}"
        f" {_rss_col(row['rss_kb']):>5}"
    )
    tail = picker.cwd_tail(row["cwd"], max(0, width - len(head) - len(meta) - 2))
    return f"{head}{meta} {tail}"[:width]


def plain_table(rows: list[dict[str, Any]]) -> str:
    """Non-TTY one-shot table (TOP-01 scriptable snapshot)."""
    lines = [aggregate(rows)]
    lines += [_fmt_row(r, 200) for r in rows]
    return "\n".join(lines)


# ── curses live loop ─────────────────────────────────────────────────────────
def _draw(
    stdscr: curses.window, rows: list[dict[str, Any]], st: dict[str, Any]
) -> list[dict[str, Any]]:
    stdscr.erase()
    _maxy, maxx = stdscr.getmaxyx()
    shown = [r for r in rows if not st["query"] or st["query"].lower() in _hay(r)]
    shown = sort_rows(shown, st["sort"])
    stdscr.addnstr(0, 0, aggregate(shown), maxx - 1)
    hint = f"[sort:{st['sort']}] [/{st['query']}] [s sort] [q quit] refresh {st['interval']:g}s"
    if st.get("remote_note"):
        hint += f" {st['remote_note']}"
    stdscr.addnstr(1, 0, hint, maxx - 1)
    for i, r in enumerate(shown[: max(0, stdscr.getmaxyx()[0] - 3)]):
        stdscr.addnstr(2 + i, 0, _fmt_row(r, maxx - 1), maxx - 1)
    stdscr.refresh()
    return shown


def _hay(row: dict[str, Any]) -> str:
    parts = [row["name"], row.get("host", ""), row["fleet"], " ".join(row["tags"]), row["cwd"]]
    return " ".join(parts).lower()


def _ui(
    stdscr: curses.window, cfg: Config, world: World, interval: float, scope: dict[str, Any]
) -> None:
    """Live-refresh loop (TOP-03/04/05/06).

    Re-snapshot every `interval` and ONLY then (TOPX, #15): a keystroke redraws from the rows
    already held, it never re-snapshots. Each snapshot was a roster read plus a tmux call per
    live session, so typing a filter at 200 sessions spawned hundreds of processes per
    character. Read-only; 's' cycles sort, '/'-type filters, q/Esc quit.
    """
    curses.curs_set(0)
    st: dict[str, Any] = {"query": "", "sort": "state", "interval": interval}
    hosts = list(scope.get("hosts") or [])
    local = {k: v for k, v in scope.items() if k != "hosts"}
    fetcher = _RemoteFetcher(cfg, hosts, interval) if hosts else None
    rows: list[dict[str, Any]] = []
    unmanaged: list[picker.SessionRow] = []
    memo: dict[str, tuple[str, str, float]] = {}
    next_refresh = next_unmanaged = 0.0
    try:
        while True:
            now = time.monotonic()
            if now >= next_refresh:
                if now >= next_unmanaged:  # the 36k-file walk, on its own slower clock
                    unmanaged = picker.unmanaged_rows(cfg)
                    next_unmanaged = now + _UNMANAGED_EVERY
                remote = fetcher.rows if fetcher else None
                rows = snapshot(cfg, world, **local, unmanaged=unmanaged, remote=remote, memo=memo)
                if fetcher:
                    age = now - fetcher.fetched_at
                    st["remote_note"] = (
                        "[remote: fetching…]"
                        if not fetcher.fetched_at
                        else f"[remote {age:.0f}s ago]"
                    )
                next_refresh = now + interval
            _draw(stdscr, rows, st)
            stdscr.timeout(max(1, int((next_refresh - time.monotonic()) * 1000)))
            ch = stdscr.getch()
            if ch == -1:
                continue  # tick elapsed -> refresh (TOP-04 auto-update)
            if ch in (ord("q"), 27):
                return
            if ch == ord("s"):
                st["sort"] = _SORTS[(_SORTS.index(st["sort"]) + 1) % len(_SORTS)]
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                st["query"] = st["query"][:-1]
            elif 32 <= ch < 127:
                st["query"] += chr(ch)
    finally:
        if fetcher:
            fetcher.stop()


def _parse(argv: list[str]) -> dict[str, Any]:
    """Parse `cct top` flags: --json, --interval N, --fleet f, --tag t (repeat)."""
    args: dict[str, Any] = {
        "json": False,
        "interval": _DEFAULT_INTERVAL,
        "fleet": "",
        "tags": [],
        "hosts": [],
        "all": False,
        "full": False,
    }
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--json":
            args["json"] = True
        elif a == "--all":
            args["all"] = True
        elif a == "--full":
            args["full"] = True
        elif a == "--interval" and i + 1 < len(argv):
            try:
                args["interval"] = max(0.2, float(argv[i + 1]))
            except ValueError as e:
                raise usage("cct top: --interval wants a number of seconds") from e
            i += 1
        elif a == "--fleet" and i + 1 < len(argv):
            args["fleet"] = argv[i + 1]
            i += 1
        elif a == "--tag" and i + 1 < len(argv):
            args["tags"].append(argv[i + 1])
            i += 1
        elif a == "--host" and i + 1 < len(argv):
            args["hosts"].append(argv[i + 1])
            i += 1
        else:
            raise usage(
                f"cct top: unknown argument '{a}' "
                "(--json --full --interval --fleet --tag --host --all)"
            )
        i += 1
    return args


def top(cfg: Config, world: World, argv: list[str]) -> int:
    """`cct top`: live dashboard on a TTY; --json / non-TTY -> one snapshot + exit (TOP-01)."""
    args = _parse(argv)
    hosts = remote.list_hosts(cfg) if args["all"] else list(args["hosts"])
    scope = {"fleet": args["fleet"], "tags": args["tags"], "hosts": hosts}
    if args["json"]:
        # LEAN BY DEFAULT: the unmanaged (adoptable transcript) rows were 45.8k of 46.3k rows;
        # every reader filters them out. `--full` is the additive opt-in for the old output.
        rows = snapshot(cfg, world, **scope, include_unmanaged=args["full"])
        rows = [  # an unowned transcript's name is its title
            privacy.blank(cfg, r, ("name",), (r["uuid"],)) if r["kind"] == "unmanaged" else r
            for r in rows
        ]
        print(json.dumps(rows, indent=2))
        return EXIT_OK
    if not picker.interactive(sys.stdin, sys.stdout, os.environ):
        print(plain_table(snapshot(cfg, world, **scope)))
        return EXIT_OK
    try:
        curses.wrapper(_ui, cfg, world, args["interval"], scope)
    except curses.error as e:
        raise failed(
            picker.CURSES_REFUSAL.format(what="cct top", e=e, alt="cct top --json")
        ) from None
    return EXIT_OK
