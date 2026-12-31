"""cct picker (PICK) — interactive session browser for bare `cct` on a TTY.

curses.wrapper (stdlib, mac+linux, no deps) so the terminal is ALWAYS restored, even on
exception. The picker composes NO names of its own: Enter dispatches the selected row
through the SAME choke points as `cct <name>` (resolve→attach/resume) and `cct adopt`
(PICK-04). It is READ-ONLY until Enter (PICK-08): building/filtering/previewing never
writes state.

Pure logic (row model, merge, filter, format, TTY gate, dispatch) is factored out of the
curses loop so it is unit-testable; the loop itself is exercised in a real tmux pane.
"""

from __future__ import annotations

import curses
import os
import sys
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import adopt, transcripts
from . import mapping as mapping_mod
from .errors import EXIT_OK, CctError, failed, usage
from .resolve import World

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .config import Config

__all__ = ["bare_cct", "build_rows", "cwd_tail", "filter_rows", "interactive", "run"]

MARK = {"live": "●", "dormant": "○", "broken": "✗", "unmanaged": "◌"}
_EMPTY_HINT = "no cct sessions yet — start one with `cct <project> dev`  (q to quit)"
_BANNER = "cct — pick a session   [type: filter] [↑↓ move] [Enter open] [Esc quit]"


def _age(epoch: float | str | None) -> str:
    """Epoch seconds -> compact d/h/m/s age; '?' when unknown (0/None/unparsable)."""
    try:
        e = float(epoch or 0)
    except (TypeError, ValueError):
        return "?"
    if e <= 0:
        return "?"
    s = max(0, int(time.time() - e))
    for unit, div in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= div:
            return f"{s // div}{unit}"
    return f"{s}s"


@dataclass
class SessionRow:
    """One browsable session: a live/dormant cct session or an unmanaged transcript."""

    name: str
    kind: str  # live | dormant | broken | unmanaged
    engine: str = ""
    account: str = ""
    fleet: str = ""
    tags: list[str] = field(default_factory=list)
    age: str = ""
    # R4: the NUMERIC key behind `age`. `age` is floor-rounded to one unit for display, and
    # `top`'s activity sort used to re-parse that string, collapsing 567 distinct epochs
    # into 107 buckets and left 538 of 570 rows tied (measured 2026-10-20). Sorting reads this.
    recency: float = 0.0
    cwd: str = ""
    uuid: str = ""
    jf: str = ""  # transcript path (unmanaged); "" for live/dormant (resolved lazily)
    _preview: str | None = field(default=None, repr=False)

    def filter_text(self) -> str:
        """The lowercased haystack PICK-03 filters on: name+fleet+tags+cwd."""
        return " ".join([self.name, self.fleet, " ".join(self.tags), self.cwd]).lower()

    def preview(self, cfg: Config, maxlen: int = 60) -> str:
        """Bounded last-message preview, read lazily (PICK-07) and cached."""
        if self._preview is None:
            jf = self.jf or (transcripts.find_transcript(cfg, self.uuid) if self.uuid else None)
            self._preview = transcripts.last_message_preview(jf, maxlen) if jf else ""
        return self._preview


@dataclass
class Selection:
    """What Enter picked: a name to resolve, or an unmanaged uuid + inline --as name."""

    kind: str
    name: str = ""
    uuid: str = ""
    as_name: str = ""


@dataclass
class _UIState:
    """Typed curses-loop state (a dict would erase the field types under mypy)."""

    rows: list[SessionRow]
    query: str = ""
    cursor: int = 0
    offset: int = 0
    error: str = ""


def mapping_kind(
    cfg: Config,
    name: str,
    *,
    memo: transcripts.Memo = None,
    m: dict[str, Any] | None = None,
) -> str:
    """`dormant` when the mapping's transcript can be located, else `broken` (#56, = ls).

    `m` is the mapping record when the caller already holds it (`build_rows` loads every record
    in one query); None loads this one name, as before.
    """
    if m is None:
        m = mapping_mod.load_listing(cfg, name) or {}
    return "dormant" if transcripts.locate(cfg, m, memo=memo) else "broken"


def _row_from_mapping(
    cfg: Config,
    name: str,
    kind: str,
    *,
    memo: transcripts.Memo = None,
    m: dict[str, Any] | None = None,
) -> SessionRow:
    """One mapped row. Its age is LAST ACTIVITY (R1), not `started_at`.

    `started_at` is when the session was SPAWNED, so a row that had been running for days
    reported its own birthday as its age while `cct ls` -- activity-keyed since LA, 2026-08-19 --
    reported the truth. The two verbs disagreed about who was active: of 485 comparable claude
    rows, 69 disagreed with the dashboard's last-message truth. The ladder is shared with
    `fleet._live_recency` so they cannot drift again.
    """
    if m is None:
        m = mapping_mod.load_listing(cfg, name) or {}
    rec = transcripts.recency_epoch(cfg, m, memo=memo)
    return SessionRow(
        name=name,
        kind=kind,
        engine=m.get("engine") or "claude",
        account=m.get("account") or "",
        fleet=m.get("fleet") or "",
        tags=list(m.get("tags") or []),
        age=_age(rec),
        recency=rec,
        cwd=m.get("cwd") or "",
        uuid=m.get("uuid") or "",
    )


def build_rows(cfg: Config, world: World, *, include_unmanaged: bool = True) -> list[SessionRow]:
    """Merge the 3 classes (PICK-02): ●live, ○dormant, ◌unmanaged.

    Live first, then dormant, then unmanaged (newest); NO previews are read here — those
    are lazy on render (PICK-07). `include_unmanaged=False` skips the unowned-transcript scan
    (TOPX, #15): `cct top` refreshes that class on its own slower clock through
    `unmanaged_rows`, because it is a walk over every unowned jsonl (36k on one box) and
    nothing in it changes between two 2-second ticks.
    """
    transcripts.invalidate_path_index()  # R2: the index's lifetime is ONE roster build
    with transcripts.scan_once(cfg):  # WO-4: one folder scan for every row, not one per miss
        return _build_rows(cfg, world, include_unmanaged=include_unmanaged)


def _build_rows(cfg: Config, world: World, *, include_unmanaged: bool = True) -> list[SessionRow]:
    memo: transcripts.Memo = {}  # one chain walk per uuid for this build, never across builds
    live = set(world.live_names())
    mapped = set(mapping_mod.all_names(cfg))
    # WO-5: every mapping record in ONE read. `cct top --all --json` loaded each mapping with its
    # own query, twice (1,461 `dbmappings.load` calls, 7,310 sqlite statements, 1.0 s); the batch is
    # 25 ms. A name missing from the batch still takes the per-name load below.
    batch = mapping_mod.load_all_listing(cfg)
    rows = [_row_from_mapping(cfg, n, "live", memo=memo, m=batch.get(n)) for n in sorted(live)]
    # #56: ONE classification with `cct ls` (fleet._split_mappings): a mapping whose transcript
    # cannot be located is BROKEN (cannot resume), never a dormant row the picker would offer.
    rows += [
        _row_from_mapping(
            cfg, n, mapping_kind(cfg, n, memo=memo, m=batch.get(n)), memo=memo, m=batch.get(n)
        )
        for n in sorted(mapped - live)
    ]
    if include_unmanaged:
        rows += unmanaged_rows(cfg)
    return rows


def unmanaged_rows(cfg: Config) -> list[SessionRow]:
    """The ◌unmanaged class alone: every transcript no mapping owns, newest first."""
    # UNMANAGED KEEP FILE MTIME BY RULING (R1): 36,036 unowned transcripts are not the
    # who-is-alive roster, the same reasoning LA already applies to adoptables.
    return [
        SessionRow(
            name=e["title"] or "(untitled)",
            kind="unmanaged",
            age=_age(e["mtime"]),
            recency=float(e["mtime"] or 0),
            cwd=e["cwd"],
            uuid=e["uuid"],
            jf=e["jf"],
        )
        for e in adopt.unmanaged_transcripts(cfg, with_preview=False)
    ]


def filter_rows(rows: list[SessionRow], query: str) -> list[SessionRow]:
    """PICK-03 incremental case-insensitive substring across name+fleet+tags+cwd.

    An empty query returns all rows.
    """
    q = query.strip().lower()
    if not q:
        return rows
    return [r for r in rows if q in r.filter_text()]


def cwd_tail(cwd: str, width: int) -> str:
    """Right-most `width` chars of cwd (the informative tail), '…'-prefixed if clipped."""
    if width <= 0 or not cwd:
        return ""
    if len(cwd) <= width:
        return cwd
    return "…" + cwd[-(width - 1) :]


def interactive(stdin: object, stdout: object, env: Mapping[str, str]) -> bool:
    """A usable interactive terminal (PICK-01/PICK-10).

    Both ends must be a TTY and TERM present and not 'dumb' — curses cannot drive a
    dumb/absent terminal, so those fall back to the non-TTY path.
    """
    if not (getattr(stdin, "isatty", bool)() and getattr(stdout, "isatty", bool)()):
        return False
    term = env.get("TERM", "")
    return bool(term) and term != "dumb"


# ── dispatch (PICK-04 / PICK-09) ─────────────────────────────────────────────
def _dispatch(cfg: Config, world: World, sel: Selection) -> int:
    """Send the selection through the EXISTING choke point.

    Identity is re-validated at dispatch (PICK-09): a row whose uuid no longer matches its
    name (killed+recreated / renamed) is stale -> refuse, so we never connect to a wrong
    target.
    """
    if sel.kind in ("live", "dormant"):
        m = world.mapping(sel.name)
        if sel.uuid and (not m or m.get("uuid") != sel.uuid):
            raise failed(
                f"cct: '{sel.name}' changed since the list was drawn "
                f"(killed/renamed) — list refreshed, pick again."
            )
        from . import cli  # deferred: cli imports picker (bare-cct); avoid the cycle

        return cli.cmd_spawn(cfg, [sel.name])  # SAME path as `cct <name>` (attach/resume)
    if sel.kind == "broken":
        raise failed(
            f"cct: '{sel.name}' cannot be opened: its transcript is gone, so there is nothing to"
            f" resume. `cct {sel.name} --new` starts a new conversation under the name."
        )
    return adopt.adopt(cfg, world, sel.uuid, sel.as_name)  # SAME path as `cct adopt`


# ── curses UI ────────────────────────────────────────────────────────────────
def _prompt_as_name(stdscr: curses.window, row: SessionRow) -> str:
    """Inline --as name prompt for adopting an unmanaged row (PICK-04). Empty -> cancel."""
    curses.echo()
    label = f"adopt {row.name} as: "
    try:
        maxy, _ = stdscr.getmaxyx()
        stdscr.move(maxy - 1, 0)
        stdscr.clrtoeol()
        stdscr.addstr(maxy - 1, 0, label)
        stdscr.refresh()
        raw = stdscr.getstr(maxy - 1, len(label), 64)
    finally:
        curses.noecho()
    return raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else str(raw).strip()


def _row_line(row: SessionRow, cfg: Config, width: int) -> str:
    """One rendered list line (mark + columns), hard-truncated to `width` (PICK-10)."""
    tags = ("#" + ",".join(row.tags)) if row.tags else ""
    ft = "/".join(x for x in (row.fleet, tags) if x)
    head = f"{MARK.get(row.kind, '?')} {row.name:<20.20} {row.kind:<9} {row.engine:<7.7}"
    meta = f" {row.account:<8.8} {ft:<14.14} {row.age:>4}"
    tail = cwd_tail(row.cwd, max(0, width - len(head) - len(meta) - 3))
    line = f"{head}{meta}  {tail}"
    prev = row.preview(cfg)
    if prev and len(line) + 3 < width:
        line += f"  «{prev}»"
    return line[:width]


def _draw(stdscr: curses.window, st: _UIState, cfg: Config) -> list[SessionRow]:
    """Render the current frame; return the visible (filtered) rows for key handling."""
    stdscr.erase()
    maxy, maxx = stdscr.getmaxyx()
    shown = filter_rows(st.rows, st.query)
    st.cursor = max(0, min(st.cursor, len(shown) - 1)) if shown else 0
    stdscr.addnstr(0, 0, st.error or _BANNER, maxx - 1)
    stdscr.addnstr(1, 0, f"filter: {st.query}    {len(shown)}/{len(st.rows)}", maxx - 1)
    if not st.rows:
        stdscr.addnstr(3, 0, _EMPTY_HINT, maxx - 1)
        stdscr.refresh()
        return shown
    top, height = 2, max(1, maxy - 3)
    st.offset = max(0, min(st.offset, st.cursor, len(shown) - height))
    st.offset = max(st.offset, st.cursor - height + 1)
    for i in range(st.offset, min(len(shown), st.offset + height)):
        attr = curses.A_REVERSE if i == st.cursor else curses.A_NORMAL
        stdscr.addnstr(top + i - st.offset, 0, _row_line(shown[i], cfg, maxx - 1), maxx - 1, attr)
    stdscr.refresh()
    return shown


def _navigate(st: _UIState, ch: int, shown_len: int) -> None:
    """Apply a navigation/filter keystroke to the state (no I/O)."""
    if ch == curses.KEY_UP:
        st.cursor -= 1
    elif ch == curses.KEY_DOWN:
        st.cursor += 1
    elif ch in (curses.KEY_BACKSPACE, 127, 8):
        st.query, st.cursor = st.query[:-1], 0
    elif 32 <= ch < 127:
        st.query, st.cursor = st.query + chr(ch), 0
    st.cursor = max(0, min(st.cursor, max(0, shown_len - 1)))


def _enter(stdscr: curses.window, st: _UIState, shown: list[SessionRow]) -> Selection | None:
    """Build the Selection for the highlighted row (None if empty list / adopt cancelled)."""
    if not shown:
        return None
    row = shown[max(0, min(st.cursor, len(shown) - 1))]
    if row.kind == "unmanaged":
        as_name = _prompt_as_name(stdscr, row)
        return Selection(kind="unmanaged", uuid=row.uuid, as_name=as_name) if as_name else None
    return Selection(kind=row.kind, name=row.name, uuid=row.uuid)


def _ui(stdscr: curses.window, cfg: Config, rows: list[SessionRow], error: str) -> Selection | None:
    """The event loop. Returns a Selection (Enter) or None (q/Esc/Ctrl-C). Read-only."""
    curses.curs_set(0)
    st = _UIState(rows=rows, error=error)
    while True:
        shown = _draw(stdscr, st, cfg)
        try:
            ch = stdscr.getch()
        except KeyboardInterrupt:  # Ctrl-C -> clean quit (PICK-05)
            return None
        st.error = ""
        # Esc always quits; q only on an empty filter, else "squad" could never be typed
        if ch == 27 or (ch == ord("q") and not st.query):
            return None
        if ch in (curses.KEY_ENTER, 10, 13):
            sel = _enter(stdscr, st, shown)
            if sel is not None:
                return sel
        elif ch != curses.KEY_RESIZE:  # RESIZE just redraws (SIGWINCH reflow, PICK-10)
            _navigate(st, ch, len(shown))


# ── entry points ─────────────────────────────────────────────────────────────
# COR: curses raises on a terminal too small for a line (addnstr past the edge, a resize
# mid-draw); main() only translates CctError/OSError, so this was a traceback with the
# terminal half-restored. One message for both curses UIs.
CURSES_REFUSAL = (
    "{what}: the terminal is too small or unusable for the screen UI ({e}) — widen it, or use"
    " `{alt}`"
)


def run(cfg: Config, world: World) -> int:
    """Curses picker loop: draw → select → dispatch.

    A stale/refused dispatch (PICK-09) shows the error and refreshes the list instead of
    exiting; a successful attach execvp's and never returns here.
    """
    error = ""
    while True:
        rows = build_rows(cfg, world)
        try:
            sel = curses.wrapper(_ui, cfg, rows, error)  # terminal restored on return
        except curses.error as e:
            raise failed(CURSES_REFUSAL.format(what="cct", e=e, alt="cct ls")) from None
        if sel is None:
            return EXIT_OK  # q/Esc/Ctrl-C (PICK-05)
        try:
            return _dispatch(cfg, world, sel)
        except CctError as e:
            error = str(e)  # PICK-09: graceful error + refresh


def bare_cct(cfg: Config) -> int:
    """Bare `cct` -> picker on an interactive TTY, else usage + exit 1 (PICK-01).

    Nothing is spawned on the non-TTY path (kills the rogue bare-cct spawn class in
    scripts/cron).
    """
    if not interactive(sys.stdin, sys.stdout, os.environ):
        raise usage(
            "cct: no session name given and not an interactive terminal. "
            "Spawn with `cct dev` (or `cct <project> dev`); list with `cct ls`."
        )
    return run(cfg, World(cfg))
